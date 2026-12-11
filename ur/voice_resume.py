"""Resume the URDesk queue with an authenticated library session."""
import asyncio
import json
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from http.cookies import SimpleCookie
from urllib.parse import quote, urlsplit

import aiohttp
from playwright.async_api import Error, async_playwright
from yarl import URL

from . import voice as v
from .paths import LIBRARY_HOST as HOME, PROXY_HOST as PROXY

PLATFORM = f"https://{HOME}/"
WARMUP = f"https://www-dbpia-co-kr.{PROXY}/"
MAX_PDF = 100 * 1024 * 1024


class Session:
    def __init__(self, browser, jar, cfg):
        self.browser = browser.contexts[0]
        self.jar = jar
        self.cfg = cfg
        self.lock = asyncio.Lock()
        self.generation = 0

    async def refresh(self, generation=None):
        async with self.lock:
            if generation is not None and self.generation != generation:
                return
            page = await self.browser.new_page()
            try:
                await page.goto(PLATFORM, wait_until="domcontentloaded", timeout=30000)
                if "LOGOUT" not in await page.locator("body").inner_text():
                    settings = self.cfg["login"]
                    from .siteauth import fill_library_field
                    try:
                        await page.goto(settings["url"], wait_until="domcontentloaded", timeout=30000)
                        await fill_library_field(page, settings["id_selector"], "id", settings["site_key"])
                        await fill_library_field(page, settings["password_selector"], "pw", settings["site_key"])
                        await page.locator(settings["submit_selector"]).click(timeout=10000)
                        await page.get_by_text("LOGOUT", exact=True).first.wait_for(timeout=15000)
                    except (Error, RuntimeError):
                        pass
                    if "LOGOUT" not in await page.locator("body").inner_text():
                        print("LOGIN_NEEDED: 화면에서 로그인 필요", file=sys.stderr, flush=True)
                        while "LOGOUT" not in await page.locator("body").inner_text():
                            await asyncio.sleep(2)
                            try:
                                await page.goto(PLATFORM, wait_until="domcontentloaded", timeout=15000)
                            except Error:
                                continue
                try:
                    await page.goto(WARMUP, wait_until="domcontentloaded", timeout=15000)
                except Error:
                    pass
                cdp = await self.browser.new_cdp_session(page)
                try:
                    cookies = (await cdp.send("Storage.getCookies"))["cookies"]
                finally:
                    await cdp.detach()
                self.jar.clear()
                for item in cookies:
                    domain = item["domain"]
                    host = domain.lstrip(".")
                    if host not in {HOME, PROXY} and not host.endswith("." + PROXY):
                        continue
                    cookie = SimpleCookie()
                    cookie[item["name"]] = item["value"]
                    morsel = cookie[item["name"]]
                    if domain.startswith("."):
                        morsel["domain"] = domain
                    morsel["path"] = item["path"]
                    morsel["secure"] = item["secure"]
                    self.jar.update_cookies(cookie, URL.build(scheme="https", host=host))
                self.generation += 1
            finally:
                await page.close()


def host(url):
    return urlsplit(url or "").hostname or ""


class Download:
    def __init__(self, cfg, vault):
        self.cfg = cfg
        self.vault = vault
        self.stats = defaultdict(Counter)
        self.streak = Counter()
        self.until = {}

    async def try_pdf(self, http, row, urls, auth=None):
        attempts = []
        url = urls[0]
        domain = host(url)
        for attempt in range(2):
            if self.until.get(domain, 0) > time.monotonic():
                return dict(status="NEED_HUMAN", source=url, failure="DOMAIN_403_SKIP"), attempts
            generation = auth.generation if auth else None
            try:
                async with http.get(url) as response:
                    status, source = response.status, str(response.url)
                    if auth and (host(source) == HOME or
                                 re.search(r"/(?:login|signin|_Lib_)(?:/|$)", response.url.path, re.I)):
                        await auth.refresh(generation)
                        detail = dict(status="FAILED_TECH", source=url, failure="LOGIN_REFRESH")
                        continue
                    label = f"FAIL_HTTP_{status}"
                    attempts.append({"domain": domain, "status": status})
                    bucket = self.stats[domain]
                    bucket["requests"] += 1
                    if status == 403:
                        bucket["403"] += 1
                        self.streak[domain] += 1
                        if self.streak[domain] in (10, 50):
                            print(f"WARN {domain}: HTTP 403 x{self.streak[domain]}", file=sys.stderr, flush=True)
                        if self.streak[domain] == 50:
                            self.until[domain] = time.monotonic() + 600
                    else:
                        self.streak[domain] = 0
                    if status == 200 and response.content_type == "application/pdf":
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            data.extend(chunk)
                            if len(data) > MAX_PDF:
                                break
                        if len(data) <= MAX_PDF:
                            detail = v.classify_download((status, bytes(data), response.content_type, source),
                                                         row, self.cfg, self.vault)
                            if detail["status"] in v.SUCCESS:
                                return detail, attempts
                            detail["failure"] = detail.pop("status")
                        else:
                            detail = dict(source=source, failure="FAILED_CONTENT")
                    else:
                        detail = dict(source=source, failure="FAILED_CONTENT" if status == 200 else label)
            except (aiohttp.ClientError, TimeoutError):
                detail = dict(source=url, failure="FAIL_HTTP_0")
                self.stats[domain]["requests"] += 1
                attempts.append({"domain": domain, "status": 0})
            if attempt == 0 and len(urls) > 1 and detail["failure"] not in {"FAIL_HTTP_403", "FAIL_HTTP_429"}:
                url = urls[1]
                domain = host(url)
        detail["status"] = "FAILED_TECH"
        return detail, attempts


async def lookup(http, row, cfg, cache, rate):
    key = row["itemKey"]
    doi = row["doi"]
    cached = cache.get(key, cache.get(doi))
    if cached is not None:
        return cached
    url = cfg["openalex"].format(doi=quote(doi, safe="/")) if doi else cfg["openalex_search"]
    params = None if doi else {"filter": f"title.search:{row['title']}", "per-page": 5}
    for _ in range(2 if doi else 1):
        try:
            async with rate['lock']:
                delay = rate['next'] - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                rate['next'] = time.monotonic() + 0.115
            async with http.get(url, params=params) as response:
                if response.status == 429:
                    retry_after = response.headers.get("Retry-After", "1")
                    if retry_after.isdecimal():
                        rate["next"] = max(rate["next"], time.monotonic() + int(retry_after))
                    continue
                if response.status == 404:
                    work = {}
                else:
                    response.raise_for_status()
                    work = await response.json()
            if not doi:
                work = next((work for work in work.get("results", [])
                             if v.normalized(work.get("display_name") or "") == v.normalized(row["title"])
                             and (not row["year"] or row["year"] == str(work.get("publication_year")))
                             and v.doi_in(work.get("doi"))), {})
            cache[key] = work
            return work
        except (aiohttp.ClientError, TimeoutError, ValueError):
            continue
    return None


def historic_stats(entries):
    stats = defaultdict(Counter)
    for entry in entries:
        if "attempts" in entry:
            for event in entry["attempts"]:
                bucket = stats[event["domain"]]
                bucket["requests"] += 1
                bucket["403"] += event["status"] == 403
        else:
            domain = host(entry.get("source") or entry.get("retry_url"))
            failure = entry.get("failure") or entry.get("status", "")
            if domain and (failure.startswith("FAIL_HTTP_") or failure in v.SUCCESS
                           or failure in {"FAIL_HTML", "FAIL_FORMAT", "FAIL_MATCH"}):
                stats[domain]["requests"] += 1
                stats[domain]["403"] += failure == "FAIL_HTTP_403"
    return stats


async def run(cfg):
    voice = cfg["voice"]
    ledger = voice["ledger"]
    rows = v.read_queue(voice["queue"])
    meta = v.read_json(v.location(voice["queue"]).with_suffix(".metadata.json"), {})
    history = v.ledger_rows(ledger)
    stage = v.location(cfg["staging_dir"])
    cache_path = "state/oa_cache.json"
    cache = v.read_json(cache_path, {})
    statuses = {row["itemKey"]: state for row in rows
                if (state := v.current_status(row, history, stage)) in v.SUCCESS
                or (state in v.TERMINAL and row["itemKey"] in cache)}
    pending = [row for row in rows if row["itemKey"] not in statuses]
    for row in pending:
        row["doi"] = history.get(row["itemKey"], {}).get("doi") or row["doi"]
    downloader = Download(cfg, v.VaultIndex(cfg))
    limiter = asyncio.Semaphore(12)
    rate = {"lock": asyncio.Lock(), "next": 0.0}
    started = time.monotonic()
    examined = 0
    proxies = []
    replay = []
    lane_order = {lane: i for i, lane in enumerate(cfg["lanes"]["priority"])}

    def record(row, detail, attempts=()):
        nonlocal examined
        key = row["itemKey"]
        entry = dict(itemKey=key, doi=row["doi"], title=row["title"], year=row["year"],
                     ts=datetime.now().astimezone().isoformat(), attempts=list(attempts), **detail)
        v.append_ledger(ledger, entry)
        history[key] = entry
        if entry["status"] in v.TERMINAL:
            statuses[key] = entry["status"]
            examined += 1
            if examined % 25 == 0:
                passed = sum(value in v.SUCCESS for value in statuses.values())
                print(f"[{passed}/{len(rows)}] fail={len(statuses)-passed} "
                      f"remain={len(rows)-len(statuses)} elapsed={(time.monotonic()-started)/60:.1f}m",
                      file=sys.stderr, flush=True)

    async def oa(row, http):
        async with limiter:
            previous = history.get(row["itemKey"], {})
            lane, target = v.proxy_target(row, cfg, meta.get(row["itemKey"], {}))
            if previous.get("status") == "RESUME_OA_DONE":
                detail, attempts, urls = previous.get("detail"), [], previous["oa_urls"]
            else:
                work = await lookup(http, row, cfg, cache, rate)
                if isinstance(work, dict):
                    row["doi"] = v.doi_in(work.get("doi")) or row["doi"]
                    urls = v.candidate_urls(work)
                elif isinstance(work, list):
                    urls = work
                elif isinstance(work, str):
                    urls = [work]
                else:
                    urls = []
                lane, target = v.proxy_target(row, cfg, meta.get(row["itemKey"], {}))
                if work is None:
                    record(row, dict(status="LOOKUP_PENDING", source="OpenAlex", failure="OPENALEX_UNAVAILABLE"))
                    return
                detail, attempts = await downloader.try_pdf(http, row, urls) if urls else (None, [])
                if detail and detail["status"] in v.SUCCESS:
                    record(row, detail, attempts)
                    return
                if not row["doi"]:
                    record(row, dict(status="NO_IDENT", source="OpenAlex title.search"), attempts)
                    return
                if not detail and target and previous.get("attempts") and previous.get("status") in {"NEED_HUMAN", "FAILED_FINAL"}:
                    prior = {key: previous[key] for key in ("status", "source", "failure") if key in previous}
                    record(row, prior)
                    return
                if not detail and not target:
                    record(row, dict(status="NEED_HUMAN", source=lane or "OpenAlex"), attempts)
                    return
                record(row, dict(status="RESUME_OA_DONE", detail=detail, oa_urls=urls), attempts)
            if target:
                proxies.append((lane, row, target))
            elif detail:
                replay.append((row, detail))

    async def proxy(row, url, http, auth):
        async with limiter:
            detail, attempts = await downloader.try_pdf(http, row, [url], auth)
            if detail["status"] not in v.SUCCESS:
                detail["status"] = ("NEED_HUMAN" if detail.get("failure") in
                                    {"FAIL_HTTP_403", "DOMAIN_403_SKIP"} else "FAILED_FINAL")
            record(row, detail, attempts)

    reason = "대기열 처리 완료"
    error = None
    try:
        timeout = aiohttp.ClientTimeout(total=30)
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=5000)
            jar = aiohttp.CookieJar()
            auth = Session(browser, jar, cfg)
            await auth.refresh()
            async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as public:
                async def oa_row(row):
                    await oa(row, public)
                await asyncio.gather(*(oa_row(row) for row in pending))
            v.write(cache_path, json.dumps(cache, ensure_ascii=False))
            async with aiohttp.ClientSession(timeout=timeout, cookie_jar=jar) as private:
                for lane in lane_order:
                    await asyncio.gather(*(proxy(row, url, private, auth)
                                           for name, row, url in proxies if name == lane))
            for row, detail in replay:
                detail["status"] = ("NEED_HUMAN" if detail.get("failure") in
                                    {"FAIL_HTTP_403", "DOMAIN_403_SKIP"} else "FAILED_FINAL")
                record(row, detail)
    except (Error, OSError, RuntimeError, ValueError) as exc:
        error = exc
        reason = f"{type(exc).__name__}: {exc}"
    elapsed = time.monotonic() - started
    counts, remaining = v.collection_report(voice["report"], rows, statuses, history, elapsed,
                                            reason)
    entries = [json.loads(line) for line in v.location(ledger).read_text(encoding="utf-8").splitlines() if line.strip()]
    stats = historic_stats(entries)
    journals = Counter(row["journal"] or "(저널 미기재)" for row in rows
                       if statuses.get(row["itemKey"]) == "NEED_HUMAN")
    requests = sum(bucket["requests"] for bucket in downloader.stats.values())
    extra = ["", "## 도메인별 HTTP 403", "",
             f"이번 회차 원문 HTTP {requests}회 · {requests/max(elapsed, 1):.2f} RPS",
             "", "| 도메인 | 누적 관측 건수 | HTTP 403 | 비율 |", "|---|---:|---:|---:|"]
    for domain, bucket in sorted(stats.items(), key=lambda item: (-item[1]["403"], item[0])):
        total = bucket["requests"]
        extra.append(f"| {v.cell(domain)} | {total} | {bucket['403']} | {bucket['403']/total:.1%} |")
    extra.extend(["", "## 강화 레인", "", "실행 0건 · 브라우저 지문을 바꾼 재요청은 사용하지 않았습니다.",
                  "", "## NEED_HUMAN 저널별 건수", "", "| 저널 | 건수 |", "|---|---:|"])
    extra.extend(f"| {v.cell(journal)} | {count} |" for journal, count in journals.most_common())
    report = v.location(voice["report"])
    v.write(report, report.read_text(encoding="utf-8") + "\n".join(extra) + "\n")
    print(f"REMAINING={remaining}\nREPORT {report}", flush=True)
    print(dict(counts), flush=True)
    code = 1 if error else 2 if remaining or any(counts[s] for s in ("FAILED_FINAL", "NEED_HUMAN", "NO_IDENT")) else 0
    print(f"EXIT {code}", flush=True)
    return code


def main():
    cfg = v.config()
    with v.acquisition_lock(cfg):
        return asyncio.run(run(cfg))


if __name__ == "__main__":
    raise SystemExit(main())
