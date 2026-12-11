"""Collect URDesk PDFs through approved library proxy routes."""
import asyncio
import base64
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error, async_playwright

from . import voice as v
from .voice_resume import PLATFORM
from .paths import LIBRARY_HOST, PROXY_HOST

ROUTES = {
    "www.sciencedirect.com": "www-sciencedirect-com",
    "pubs.aip.org": "pubs-aip-org",
    "journals.sagepub.com": "journals-sagepub-com",
    "academic.oup.com": "academic-oup-com",
    "royalsocietypublishing.org": "royalsocietypublishing-org",
    "www.cell.com": "www-cell-com",
    "onlinelibrary.wiley.com": "onlinelibrary-wiley-com",
    "link.springer.com": "link-springer-com",
    "www.tandfonline.com": "www-tandfonline-com",
    "ieeexplore.ieee.org": "ieeexplore-ieee-org",
}
SUFFIX = "." + PROXY_HOST
PUBLISHER_HOSTS = {"AIP": "pubs.aip.org", "SAGE": "journals.sagepub.com",
                   "RoyalSociety": "royalsocietypublishing.org", "OUP": "academic.oup.com"}
ORDER = ["pubs.aip.org", "www.sciencedirect.com", "www.cell.com", "journals.sagepub.com",
         "royalsocietypublishing.org", "academic.oup.com", "link.springer.com",
         "onlinelibrary.wiley.com", "www.tandfonline.com", "ieeexplore.ieee.org"]


def urls_for(row, cfg, cache, meta, previous):
    routes = {host: value["host"] for host, value in cfg.get("proxy_matrix", {}).items()} or {
        host: prefix + SUFFIX for host, prefix in ROUTES.items()}
    lane, adapter = v.proxy_target(row, cfg, meta)
    work = cache if isinstance(cache, dict) else {}
    locations = [work.get("primary_location"), work.get("best_oa_location"), *(work.get("locations") or [])]
    urls = [url for location in locations if location for url in
            (location.get("pdf_url"), location.get("landing_page_url")) if url]
    urls += [meta.get("url"), previous.get("source")]
    for url in urls:
        if not url:
            continue
        parts = urlsplit(url)
        host = parts.hostname
        if host in {"www.jvoice.org", "linkinghub.elsevier.com", "www.cell.com", "www.sciencedirect.com"}:
            rules = cfg.get("voice_sources", {})
            pii = re.search(rules.get("elsevier_pii", r"S\d{4}-?\d{3}[\dX]\(?\d{2}\)?-?\d{5}-?[\dX]"), parts.path, re.I)
            if pii and host != "www.cell.com":
                token = re.sub(r"[^A-Za-z0-9]", "", pii[0]).upper()
                article = rules.get("sciencedirect_article", "/science/article/pii/{pii}").format(pii=token)
                pdf = cfg.get("outlink_bridge",{}).get("sciencedirect_pdf",article+"/pdf").format(pii=token)
                return "www.sciencedirect.com", "https://" + routes["www.sciencedirect.com"] + pdf
        if host in routes:
            return host, urlunsplit(("https", routes[host], parts.path, parts.query, ""))
    if adapter:
        netloc = urlsplit(adapter).hostname
        return next((host for host, name in routes.items() if name == netloc), ""), adapter
    if lane in PUBLISHER_HOSTS and lane != "OUP":
        host = PUBLISHER_HOSTS[lane]
        doi = quote(row["doi"], safe="/")
        path = f"/doi/pdf/{doi}" if lane != "AIP" else f"/doi/{doi}"
        return host, f"https://{routes[host]}{path}"
    return None, None


class Library:
    def __init__(self, context, cfg):
        self.context = context
        self.cfg = cfg
        self.lock = asyncio.Lock()
        self.generation = 0

    async def check(self, generation=None):
        async with self.lock:
            if generation is not None and self.generation != generation:
                return
            page = await self.context.new_page()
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
                            await page.goto(PLATFORM, wait_until="domcontentloaded", timeout=30000)
                self.generation += 1
            finally:
                await page.close()

    async def get(self, url, referer=None):
        generation = self.generation
        for _ in range(2):
            response = await self.context.request.get(url, headers={"Referer": referer} if referer else None, timeout=30000)
            try:
                source = response.url
                if urlsplit(source).hostname == LIBRARY_HOST and "/login" in source:
                    await self.check(generation)
                    continue
                return response.status, await response.body(), response.headers.get("content-type", ""), source
            finally:
                await response.dispose()
        return 0, b"", "", url

    async def pdf(self, url):
        try:
            response = await self.get(url)
            code, body, content_type, source = response
            if code != 200 or "html" not in content_type or not urlsplit(source).hostname.endswith(SUFFIX):
                return response
            soup = BeautifulSoup(body, "html.parser")
            for node in soup.select('meta[name="citation_pdf_url"][content], a[href]'):
                link = node.get("content") or node.get("href")
                if not node.get("content") and not re.search(r"(?:/pdf(?:[/?.]|$)|\.pdf(?:\?|$))", link, re.I):
                    continue
                target = urljoin(source, link)
                if (target == url or target == source or urlsplit(target).scheme != "https"
                        or urlsplit(target).hostname != urlsplit(source).hostname):
                    continue
                return await self.get(target, referer=source)
            return response
        except Error:
            return 0, b"", "", url


    async def visible_pdf(self, landing, fallback):
        page = await self.context.new_page()
        try:
            response = await page.goto(landing, wait_until="domcontentloaded", timeout=20000)
            if response is None or response.status != 200 or urlsplit(page.url).hostname != urlsplit(landing).hostname:
                return fallback
            link = page.get_by_role("link", name=re.compile(r"^(?:download pdf|view pdf|pdf)$", re.I)).first
            if not await link.is_visible():
                return fallback
            href = await link.get_attribute("href")
            target = urljoin(page.url, href) if href else ""
            if urlsplit(target).scheme != "https" or urlsplit(target).hostname != urlsplit(page.url).hostname:
                return fallback
            result = await page.evaluate("""async url => {
                const response = await fetch(url, {credentials: 'include', referrer: location.href,
                    signal: AbortSignal.timeout(20000)});
                const type = response.headers.get('content-type') || '';
                let bytes = '';
                if (response.ok && type.split(';')[0].toLowerCase() === 'application/pdf') {
                    const buffer = new Uint8Array(await response.arrayBuffer());
                    if (buffer.length <= 100 * 1024 * 1024) {
                        for (let i = 0; i < buffer.length; i += 8192)
                            bytes += String.fromCharCode(...buffer.subarray(i, i + 8192));
                    }
                }
                return [response.status, btoa(bytes), type, response.url];
            }""", target)
            code, data, content_type, source = result
            return code, base64.b64decode(data), content_type, source
        except Error:
            return fallback
        finally:
            await page.close()


async def established_retry(cfg):
    voice = cfg["voice"]
    rows = v.read_queue(voice["queue"])
    history = v.ledger_rows(voice["ledger"])
    stage = v.location(cfg["staging_dir"])
    vault = v.VaultIndex(cfg)
    stats = defaultdict(Counter)
    started = time.monotonic()
    groups = {
        "link-springer-com": "/article/",
        "www-tandfonline-com": "/doi/full/",
        "onlinelibrary-wiley-com": "/doi/full/",
    }
    pending = defaultdict(list)
    for row in rows:
        old = history.get(row["itemKey"], {})
        if (old.get("status") != "FAILED_FINAL" or old.get("failure") != "FAILED_CONTENT"
                or old.get("proxy_probe") is not None):
            continue
        host = urlsplit(old.get("source") or "").hostname or ""
        name = host.removesuffix(SUFFIX)
        if name in groups and host.endswith(SUFFIX):
            row["doi"] = old.get("doi") or row["doi"]
            landing = f"https://{host}{groups[name]}{quote(row['doi'], safe='/')}"
            pending[host].append((row, landing, old["source"]))
    async with async_playwright() as p:
        browser = await p.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=5000)
        library = Library(browser.contexts[0], cfg)
        await library.check()

        async def process(host, jobs):
            guard = asyncio.Semaphore(2)
            async def item(row, landing, original):
                async with guard:
                    response = await library.visible_pdf(landing, None)
                    bucket = stats[host]
                    bucket["checked"] += 1
                    if response is None:
                        detail = dict(status="FAILED_FINAL", failure="NO_VISIBLE_PDF_LINK", source=landing,
                                      size=0, path=None, sha256=None)
                        attempts = []
                    else:
                        code, _, content_type, source = response
                        pdf = code == 200 and content_type.split(";")[0].strip().lower() == "application/pdf"
                        bucket["pdf"] += pdf
                        detail = v.classify_download(response, row, cfg, vault) if pdf else {
                            "status": "FAILED_CONTENT" if code == 200 else f"FAIL_HTTP_{code}", "source": source}
                        if detail["status"] in v.SUCCESS:
                            bucket[detail["status"]] += 1
                        else:
                            detail.update(failure=detail["status"], status="FAILED_FINAL")
                        attempts = [{"domain": urlsplit(source).hostname, "status": code}]
                    key = row["itemKey"]
                    entry = dict(itemKey=key, doi=row["doi"], title=row["title"], year=row["year"],
                                 landing_checked=landing, previous_source=original, attempts=attempts,
                                 ts=datetime.now().astimezone().isoformat(), **detail)
                    v.append_ledger(voice["ledger"], entry)
                    history[key] = entry
            await asyncio.gather(*(item(*job) for job in jobs))
        await asyncio.gather(*(process(host, jobs) for host, jobs in pending.items()))
    report = v.location(voice["report"])
    text = report.read_text(encoding="utf-8")
    lines = ["", "### 기존 프록시 HTML 응답 후속 확인", "",
             f"- 경과 {(time.monotonic()-started)/60:.1f}분",
             "- 출판사 논문 화면에서 PDF 링크가 보이는 경우에만 같은 출판사 프록시로 PDF를 요청했습니다.",
             "", "| 프록시 호스트 | 논문 화면 확인 | PDF 응답 | 회수 |", "|---|---:|---:|---:|"]
    for host, bucket in sorted(stats.items()):
        lines.append(f"| {host} | {bucket['checked']} | {bucket['pdf']} | "
                     f"{bucket['PASS_MATCH'] + bucket['SAVE_AS_DUP']} |")
    v.write(report, text.rstrip() + "\n" + "\n".join(lines) + "\n")
    print(dict(stats), flush=True)


async def run(cfg):
    voice = cfg["voice"]
    hosts = list(cfg.get("proxy_matrix", {})) or ORDER
    ledger = voice["ledger"]
    history = v.ledger_rows(ledger)
    queue = v.read_queue(voice["queue"])
    cache = v.read_json("state/oa_cache.json", {})
    meta = v.read_json(v.location(voice["queue"]).with_suffix(".metadata.json"), {})
    stage = v.location(cfg["staging_dir"])
    vault = v.VaultIndex(cfg)
    lanes = defaultdict(list)
    outcome = defaultdict(Counter)
    probes = {}
    start = time.monotonic()
    try:
        for row in queue:
            old = history.get(row["itemKey"], {})
            if old.get("status") not in {"NEED_HUMAN", "FAILED_FINAL"}:
                continue
            row["doi"] = old.get("doi") or row["doi"]
            host, url = urls_for(row, cfg, cache.get(row["itemKey"]), meta.get(row["itemKey"], {}), old)
            if host and url:
                lanes[host].append((row, url))

        def record(row, response, domain, probe=False):
            key = row["itemKey"]
            code, data, content_type, source = response
            old = history[key]
            detail = v.classify_download(response, row, cfg, vault) if (
                code == 200 and content_type.split(";")[0].strip().lower() == "application/pdf") else {}
            if detail.get("status") not in v.SUCCESS:
                failure = detail.get("status") or ("FAILED_CONTENT" if code == 200 else f"FAIL_HTTP_{code}")
                detail = dict(status=old["status"], failure=failure, source=source, size=0, path=None, sha256=None)
            outcome[domain]["attempted"] += 1
            outcome[domain]["pdf"] += (code == 200 and content_type.split(";")[0].strip().lower() == "application/pdf")
            outcome[domain][detail["status"]] += 1
            entry = dict(itemKey=key, doi=row["doi"], title=row["title"], year=row["year"],
                         ts=datetime.now().astimezone().isoformat(),
                         proxy_probe=probe, attempts=[{"domain": urlsplit(source).hostname or domain, "status": code}],
                         **detail)
            v.append_ledger(ledger, entry)
            history[key] = entry

        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=5000)
            library = Library(browser.contexts[0], cfg)
            await library.check()
            chosen = {}
            for host in hosts:
                if not lanes[host]:
                    continue
                row, url = min(lanes[host], key=lambda item: not bool(re.search(r"/(?:article-pdf|pdf)(?:/|$)|\.pdf", item[1])))
                chosen[host] = (row, url)

            async def probe(host, row, url):
                response = await library.pdf(url)
                code, _, content_type, _ = response
                passed = code == 200 and content_type.split(";")[0].strip().lower() == "application/pdf"
                probes[host] = (row["itemKey"], code, content_type, passed)
                print(f"PROBE {host} {row['itemKey']} {code} {content_type} pass={passed}", flush=True)
                record(row, response, host, probe=True)

            await asyncio.gather(*(probe(host, row, url) for host, (row, url) in chosen.items()))
            for host in hosts:
                if host not in chosen or not probes[host][3]:
                    continue
                limit = asyncio.Semaphore(2)
                async def acquire(row, url):
                    async with limit:
                        record(row, await library.pdf(url), host)
                await asyncio.gather(*(acquire(row, url) for row, url in lanes[host]
                                       if row["itemKey"] != probes[host][0]))
    finally:
        counts = Counter(v.current_status(row, history, stage) for row in queue)
        report = v.location(voice["report"])
        previous = report.read_text(encoding="utf-8")
        base = previous.split("\n## 기관 프록시 재수집", 1)[0].rstrip()
        latest = ["", "## 기관 프록시 재수집", "",
                  f"- 경과 {(time.monotonic()-start)/60:.1f}분",
                  f"- 최종 PASS_MATCH {counts['PASS_MATCH']}건 · SAVE_AS_DUP {counts['SAVE_AS_DUP']}건 · "
                  f"NEED_HUMAN {counts['NEED_HUMAN']}건 · FAILED_FINAL {counts['FAILED_FINAL']}건 · REMAINING {counts[None]}",
                  "", "| 출판사 직접 도메인 | 기관 프록시 호스트 | 후보 | 대표 키 | HTTP | Content-Type | 상세 시도 | PDF 응답률 | 회수 |",
                  "|---|---|---:|---|---:|---|---:|---:|---:|"]
        for host in hosts:
            key, code, content_type, _ = probes.get(host, ("—", "—", "—", False))
            stats = outcome[host]
            attempted = stats["attempted"]
            ratio = f"{stats['pdf']/attempted:.1%}" if attempted else "—"
            recovered = stats["PASS_MATCH"] + stats["SAVE_AS_DUP"]
            proxy = cfg["proxy_matrix"][host]["host"] if cfg.get("proxy_matrix") else ROUTES[host]+SUFFIX
            latest.append(f"| {host} | {proxy} | {len(lanes[host])} | {key} | {code} | "
                          f"{v.cell(content_type) or '—'} | {attempted} | {ratio} | {recovered} |")
        for status in v.TERMINAL | {"REMAINING"}:
            count = counts[None] if status == "REMAINING" else counts[status]
            base = re.sub(rf"(?m)^\| {status} \| \d+ \|$", f"| {status} | {count} |", base, count=1)
        v.write(report, base + "\n" + "\n".join(latest) + "\n")
        print(f"REMAINING={counts[None]} {dict(counts)}", flush=True)


if __name__ == "__main__":
    config = v.config()
    with v.acquisition_lock(config):
        asyncio.run(established_retry(config) if "--retry-content" in sys.argv else run(config))
