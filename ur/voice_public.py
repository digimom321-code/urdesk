"""Shared state, verification and public HTTP/browser access for the F–I collection."""

import asyncio
import hashlib
import json
import re
import time
from collections import Counter
from datetime import datetime, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
from playwright.async_api import Error as BrowserError

from . import voice as v
from .paths import LIBRARY_HOST, PROXY_HOST
from .voice_outlink import accept as accept_file, visit
from .voice_recovery import LIMIT, now, public


WAVE = "public_FGHI_v1"
LANES = "FGHI"
HELD = {"SECURED", "DUPLICATE", "SECURED_PREPRINT"}
ARCHIVE = "https://scholar.archive.org"


def similarity(title, other):
    a, b = v.normalized(title or ""), v.normalized(other or "")
    return SequenceMatcher(None, a, b, autojunk=False).ratio() if a and b else 0.0


def safe_url(url):
    url = public(url)
    host = (urlsplit(url).hostname or "").casefold()
    if any(host == suffix or host.endswith("." + suffix) for suffix in ("lbox.kr", LIBRARY_HOST, PROXY_HOST)):
        return ""
    return url


def logurl(url):
    # Signed download URLs can contain transient credentials. Keep the stable origin and path.
    parts = urlsplit(url)
    if parts.hostname == "mfr.osf.io" and parts.path == "/export":
        source = parse_qs(parts.query).get("url", [""])[0]
        guid = re.fullmatch(r"https://osf\.io/download/([a-z0-9]+)/\?direct&mode=render", source)
        if guid:
            return "https://mfr.osf.io/export?" + urlencode({"url":source, "format":"pdf"})
    return url.split("?", 1)[0].split("#", 1)[0]


def deferred_pdfs(record):
    return [ev for ev in record.get("new_lane_evidence", {}).get("G", {}).get("pdfs", [])
            if ev.get("cdp_after") and "cdp_http" not in ev]


def author_retry(evidence, title, indexed=None):
    author = evidence.get("I", {})
    if author.get("deferred_landings") or (author.get("outcome") == "no_article_landing" and not author.get("search_version")):
        return True
    if any(p.get("outcome") == "no_public_download" and "cta_checked" not in p for p in author.get("landings", [])):
        return True
    if author.get("outcome") in {"no_article_landing", "no_public_copy"}:
        if indexed and indexed.get("results") and not author.get("used_public_index"):
            return True
        if not author.get("used_g_landings"):
            from .voice_public_search import previous_search_landings
            return bool(previous_search_landings(evidence, title))
    return False


class Journal:
    def __init__(self, cfg):
        self.cfg = cfg
        self.rows = v.read_queue(cfg["voice"]["queue"])
        self.history, self.baseline = {}, {}
        with v.location(cfg["voice"]["ledger"]).open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    entry = json.loads(line)
                    self.history[entry["itemKey"]] = entry
                    if entry.get("wave") != WAVE:
                        self.baseline[entry["itemKey"]] = entry
        self.bridge = v.read_json("state/voice_outlink_bridge.json", {})["results"]
        self.targets = [r for r in self.rows if self.baseline[r["itemKey"]]["status"] == "UNSOLVED"]
        for row in self.rows:
            old = self.history[row["itemKey"]]
            if not re.search(r"(?:_v|/v)\d+$", row["doi"], re.I):
                row["doi"] = old.get("confirmed_doi") or self.baseline[row["itemKey"]].get("doi") or row["doi"]
        self.by_hash = {e["sha256"]: e["path"] for e in self.history.values()
                        if e.get("status") in HELD and e.get("sha256") and e.get("path")}
        self.stage = v.location(cfg["staging_dir"]).resolve(strict=True)
        self.vault = v.VaultIndex(cfg)
        # Include interrupted or otherwise unjournalled staged files in byte-level duplicate checks.
        for p in self.stage.glob("*.pdf"):
            if str(p) not in self.by_hash.values():
                self.by_hash.setdefault(v.digest(p), str(p))
        self.cache = v.read_json("state/oa_cache.json", {})
        self.author_index = v.read_json("state/voice_author_serp.json", {})

    def pending(self, lane):
        rows = []
        for row in self.targets:
            old = self.history[row["itemKey"]]
            if old["status"] in HELD:
                continue
            done = old.get("new_lane_evidence", {})
            if lane in ("H", "I") and deferred_pdfs(old):
                continue
            resume_author = lane == "I" and author_retry(done, row["title"], self.author_index.get(row["itemKey"]))
            retry_identifier = lane == "F" and row["doi"] and done.get("F", {}).get("query") != row["doi"]
            if lane not in done or resume_author or retry_identifier:
                if any(prev not in done for prev in LANES[:LANES.index(lane)]):
                    raise RuntimeError(f"{row['itemKey']} requires an earlier lane")
                rows.append(row)
        return rows

    def commit(self, row, lane, audit, won=None):
        key = row["itemKey"]
        old = self.history[key]
        evidence = dict(old.get("new_lane_evidence", {}))
        evidence[lane] = dict(audit, ts=now())
        lanes = list(dict.fromkeys([*old.get("attempted_lanes", []), lane]))
        entry = dict(itemKey=key, doi=row["doi"], title=row["title"], year=row["year"],
                     wave=WAVE, status="UNSOLVED", ts=now(), origin=old.get("origin", "UNSOLVED"),
                     path=None, size=0, sha256=None, source=None, attempted_lanes=lanes,
                     new_lane_evidence=evidence, bridge_cohort=key in self.bridge)
        if old.get("confirmed_doi"):
            entry["confirmed_doi"] = old["confirmed_doi"]
        if old.get("file_review"):
            entry["file_review"] = old["file_review"]
        if won:
            entry.update(won)
        elif "I" in evidence and not evidence["I"].get("deferred_landings") and not deferred_pdfs(entry):
            entry["reason_code"] = final_reason(self, row, evidence)
        v.append_ledger(self.cfg["voice"]["ledger"], entry)
        self.history[key] = entry

    def verified(self, row, data, url, lane, version, evidence, expected_sha=None):
        if not data.startswith(b"%PDF"):
            return None
        if expected_sha:
            evidence["source_sha256_matched"] = hashlib.sha256(data).hexdigest().lower() == expected_sha.lower()
            if not evidence["source_sha256_matched"]:
                evidence["verdict"] = "ARCHIVE_HASH_MISMATCH"
                return None
        verdict, preprint = self.identity(row, data, url, version, evidence)
        evidence["verdict"] = verdict
        if verdict != "PASS_MATCH":
            return None
        probe = SimpleNamespace(data=data, url=url, kind="original_pdf")
        check = {}
        won = accept_file(row, probe, check, self.cfg, self.vault, self.by_hash, allow_skia=True)
        if not won:
            evidence["verdict"] = check["reason"]
            return None
        original = won["status"]
        won.update(lane=lane, source=lane, source_url=logurl(url), resolver=lane,
                   version="preprint" if preprint else evidence.get("document_version", version), file_disposition=original)
        if evidence.get("title_note"):
            won["title_note"] = evidence["title_note"]
        if preprint:
            won["status"] = "SECURED_PREPRINT"
        evidence["verdict"] = "PASS_MATCH"
        return won

    def identity(self, row, data, url, version, evidence):
        verdict = v.pdf_verdict(data, dict(row, doi=""), allow_skia=True)
        if verdict != "PASS_MATCH":
            if verdict == "FAIL_MATCH" and version == "preprint" and evidence.get("source_sha256_matched"):
                with v.pymupdf.open(stream=data, filetype="pdf") as doc:
                    first_terms = set(re.findall(r"\w+", doc[0].get_text().casefold()))
                title_terms = {t for t in re.findall(r"\w+", row["title"].casefold()) if len(t) >= 4}
                evidence["first_page_title_tokens"] = [len(title_terms & first_terms), len(title_terms)]
            return verdict, False
        with v.pymupdf.open(stream=data, filetype="pdf") as doc:
            page = doc[0]
            first, ordered = page.get_text(), page.get_text(sort=True)
            pages, width, height = doc.page_count, page.rect.width, page.rect.height
            producer = (doc.metadata.get("producer") or "") + " " + (doc.metadata.get("creator") or "")
            short_text = " ".join(p.get_text() for p in doc) if pages <= 3 else first
        evidence["pages"] = pages
        doi = row["doi"].casefold()
        title = v.normalized(row["title"])
        header = " ".join(ordered.split())
        prefix = header[:1600]
        doi_pattern = r"\s*".join(map(re.escape, doi)) + r"(?![\w/-]|\.\w)"
        own_doi = bool(doi and any(re.search(doi_pattern, t, re.I) for t in [first, ordered]))
        preprint = (version == "preprint" or doi.startswith(("10.31234/", "10.31219/", "10.48550/arxiv.",
                        "10.1101/", "10.64898/", "10.21203/"))
                    or bool(re.search(r"(?:bioRxiv|medRxiv) preprint|arXiv:\s*\d{4}\.\d+|"
                        r"this (?:article|manuscript) is a preprint|preprint (?:submitted to|posted)",
                                      prefix, re.I)))
        if preprint and header.casefold().startswith("no evidence for") and not row["title"].casefold().startswith("no evidence"):
            evidence["title_note"] = "저장소 서지 제목 앞에 PDF는 ‘No Evidence for’를 붙임"
        if not preprint and re.search(r"\bauthor manuscript\b|\baccepted (?:manuscript|version)\b|"
                                      r"final version accepted for publication",prefix,re.I):
            evidence["document_version"] = "accepted_manuscript"
        # Reading order differs between multi-column PDFs and the embedded content stream.
        if not any(title in v.normalized(t) for t in [first, ordered]):
            if not own_doi:
                lines = [s.strip() for s in ordered.splitlines() if s.strip()][:36]
                windows = (" ".join(lines[i:i+n]) for i in range(len(lines)) for n in range(1, 6))
                if max((similarity(row["title"], t) for t in windows), default=0) <= .92:
                    return "FAIL_MATCH", preprint
        leaf = urlsplit(url).path.rsplit("/",1)[-1]
        if re.search(r"(?:^|[_\-.])cv(?:[0-9_\-.]|$)|curriculum[_ -]?vitae", leaf, re.I) or re.search(
                r"curriculum vit[æa]e?\b|curriculum vitae", prefix[:210], re.I):
            return "bibliography_or_cv", preprint
        if pages == 1 and max(width, height) >= 1500:
            return "poster_not_article", preprint
        if pages > 1 and width > height and re.search(r"powerpoint|beamer|keynote", producer, re.I):
            return "slides_not_article", preprint
        if preprint and re.search(r"contents lists available at ScienceDirect|©.{0,50}Elsevier",header[:1200],re.I):
            if doi.startswith(("10.31234/","10.31219/")) and not own_doi:
                return "different_publication_version", preprint
        label = re.compile(r"\b(?:cumulative contents|table of contents|supplement(?:al|ary) (?:material|information|data)\b|"
                           r"correction to\s*:|corrigendum to\b|erratum (?:to|for)\b)", re.I)
        section = label.search(prefix[:370])
        if section and title not in v.normalized(prefix[:section.start()]) and not label.search(row["title"]):
            return "different_publication_version", preprint
        offsets = [v.normalized(t).find(title) for t in (first, ordered)]
        if all(offset < 0 or offset > 1450 for offset in offsets) and max(offsets) >= 0 and not own_doi:
            return "not_article_title", preprint
        if own_doi:
            return "PASS_MATCH", preprint
        if re.search(r"\b(?:European Patent Office|United States Patent|Europäisches Patentamt)\b", prefix, re.I
                     ) and doi and row.get("journal"):
            return "patent_not_article", preprint
        if not preprint:
            other_dois = re.findall(r"(?:doi\s*[:=]\s*|doi\.org/)(10\.\d{4,9}/[^\s<>]+)", prefix, re.I)
            if doi and other_dois and all(x.casefold().rstrip(").,;") != doi for x in other_dois):
                return "different_publication_doi", preprint
            bib = self.cache.get(row["itemKey"], {}).get("biblio") or {}
            single_abstract = (re.search(r"supplement|^s\d", str(bib.get("issue") or ""), re.I)
                               and bib.get("first_page") and bib.get("first_page") == bib.get("last_page"))
            if single_abstract:
                if pages > 3:
                    return "different_publication_version", preprint
                inv = self.cache.get(row["itemKey"], {}).get("abstract_inverted_index") or {}
                sequence = sorted((i,word) for word,positions in inv.items() for i in positions)
                expected = re.findall(r"\w+"," ".join(w for _,w in sequence).casefold())
                if len(expected) >= 30:
                    observed = re.findall(r"\w+",short_text.casefold())
                    matcher = SequenceMatcher(None,expected,observed,autojunk=False)
                    coverage = sum(block.size for block in matcher.get_matching_blocks()) / len(expected)
                    evidence["abstract_coverage"] = round(coverage,4)
                    if coverage < .8:
                        return "different_publication_version", preprint
                    evidence["document_version"] = "meeting_abstract"
            if doi.startswith("10.1121/") and "acoustical society of america" in row.get("journal","").casefold():
                if re.search(r"(?:journal of speech (?:and hearing|language)|proceedings of meetings on acoustics|"
                             r"VOQUAL'|interspeech\s+\d{4})", prefix, re.I):
                    return "different_publication_version", preprint
        return "PASS_MATCH", preprint


def final_reason(journal, row, evidence):
    events = [x for ev in evidence.values() for x in ev.get("pdfs", [])]
    verdicts = {e.get("verdict") for e in events}
    verdicts.update(p.get("verdict") for p in journal.history[row["itemKey"]].get("file_review", []))
    if "component_doi_mismatch" in verdicts:
        return "COMPONENT_MISMATCH"
    if {"different_publication_doi", "different_publication_version", "bibliography_or_cv",
        "poster_not_article", "slides_not_article", "patent_not_article", "not_article_title"} & verdicts:
        return "PUBLICATION_MISMATCH"
    if "FAIL_MATCH" in verdicts:
        return "TITLE_MISMATCH"
    if {"FAIL_FORMAT", "FAIL_RENDER", "ARCHIVE_HASH_MISMATCH"} & verdicts:
        return "INVALID_PDF"
    bridge = journal.bridge.get(row["itemKey"], {})
    prior = journal.cfg["unsolved_reasons"]["legacy"].get(bridge.get("reason"))
    if prior:
        return prior
    if (any(p.get("http") in (401, 403) or p.get("cdp_http") in (401, 403) or p.get("cdp_permission") for p in events) or
            any(p.get("outcome") == "access_or_login_required" for p in evidence.get("I", {}).get("landings", []))):
        return "ACCESS_DENIED"
    if not row["title"] and not row["doi"]:
        return "NO_IDENTIFIER"
    if (any(e.get("limited") for e in evidence.values()) or any(p.get("http") == 429 or p.get("cdp_http") == 429 for p in events)
            or any(p.get("outcome") == "rate_limited" for p in evidence.get("I", {}).get("landings", []))):
        return "SOURCE_UNAVAILABLE"
    if any(p.get("http") in (404, 410) for p in events):
        return "NOT_FOUND"
    return "NO_VERIFIED_PDF"


class Access:
    def __init__(self, session, context, journal):
        self.session, self.context, self.journal = session, context, journal
        self.tabs = asyncio.Semaphore(5)
        self.replay_slots = asyncio.Semaphore(3)
        self.next_request = {}
        self.gates = {}
        self.retry_at = {}
        for record in journal.history.values():
            for ev in deferred_pdfs(record):
                host = urlsplit(ev["url"]).hostname
                self.retry_at[host] = max(self.retry_at.get(host, 0), ev["cdp_after"])

    async def tab(self):
        pg = await self.context.new_page()
        async def public_request(route):
            u = route.request.url
            if urlsplit(u).scheme in ("http","https") and not safe_url(u):
                await route.abort()
            else:
                await route.continue_()
        await pg.route("**/*", public_request)
        return pg

    async def pace(self, name, interval):
        async with self.gates.setdefault(name, asyncio.Lock()):
            loop = asyncio.get_running_loop()
            await asyncio.sleep(max(0, self.next_request.get(name, 0) - loop.time()))
            self.next_request[name] = loop.time() + interval

    async def get(self, url, *, params=None, timeout=18, pdf=False, max_bytes=None):
        cap = max_bytes or (LIMIT if pdf else 6 * 1024 * 1024)
        for _ in range(8):
            url = safe_url(url)
            if not url:
                return 0, b"", "", "excluded_url"
            try:
                async with self.session.get(url, params=params, allow_redirects=False,
                        ssl=False if pdf else None, timeout=aiohttp.ClientTimeout(total=timeout)) as res:
                    final = str(res.url)
                    if res.status in (301, 302, 303, 307, 308) and res.headers.get("Location"):
                        from urllib.parse import urljoin
                        url, params = urljoin(final, res.headers["Location"]), None
                        continue
                    if res.status != 200:
                        if res.status == 429:
                            value = res.headers.get("Retry-After", "")
                            try:
                                delay = int(value) if value.isdecimal() else (
                                    parsedate_to_datetime(value)-datetime.now(timezone.utc)).total_seconds()
                            except (TypeError, ValueError, OverflowError):
                                delay = 3
                            self.retry_at[urlsplit(final).hostname] = time.time() + max(0, delay)
                        return res.status, b"", final, f"HTTP_{res.status}"
                    payload = bytearray()
                    async for chunk in res.content.iter_chunked(65536):
                        payload.extend(chunk)
                        if len(payload) > cap:
                            return res.status, b"", final, "too_large"
                    return res.status, bytes(payload), final, ""
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                return 0, b"", url, type(exc).__name__
        return 0, b"", url, "redirect_limit"

    async def json(self, url, **kwargs):
        host = urlsplit(url).hostname
        if host in {"api.crossref.org","api.osf.io"}:
            async with self.gates.setdefault("metadata-serial-"+host, asyncio.Lock()):
                await self.pace("metadata-interval-"+host, 1.15)
                code, data, final, error = await self.get(url, **kwargs)
        else:
            code, data, final, error = await self.get(url, **kwargs)
        if not error:
            try:
                return code, json.loads(data), final, ""
            except (ValueError, UnicodeError):
                error = "invalid_json"
        return code, {}, final, error

    async def page(self, url, *, timeout=17000, settle=False):
        if not safe_url(url):
            return 0, "", "", "excluded_url"
        async with self.tabs:
            page = await self.tab()
            try:
                response = await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                if settle:
                    # Bing replaces preliminary results with a challenge after its initial DOM loads.
                    await asyncio.sleep(1.35)
                return (response.status if response else 0), await page.content(), page.url, ""
            except BrowserError as exc:
                return 0, "", url, type(exc).__name__
            finally:
                await page.close()

    async def pdf(self, row, url, lane, audit, version="article", sha=None, browser=True):
        if not safe_url(url):
            return None
        ev = {"url": logurl(url)}
        audit.setdefault("pdfs", []).append(ev)
        until = self.retry_at.get(urlsplit(url).hostname, 0)
        if lane == "G" and until > time.time():
            ev.update(http=None, error="prior_retry_after", cdp_after=until)
            return None
        code, data, final, error = await self.get(url, pdf=True, timeout=40)
        ev.update(http=code, error=error)
        if data.startswith(b"%PDF"):
            return self.journal.verified(row, data, final, lane, version, ev, sha)
        if not browser or code in (404, 410) or (code == 429 and lane != "G"):
            return None
        if code == 429:
            until = self.retry_at.get(urlsplit(final).hostname, 0)
            if until - time.time() > 5:
                ev["cdp_after"] = until
                return None
            await asyncio.sleep(max(0, until - time.time()))
        return await self.browser_pdf(row, url, lane, version, ev, sha)

    async def browser_pdf(self, row, url, lane, version, ev, sha=None):
        async with self.tabs:
            tab = await self.tab()
            try:
                obs = await visit(tab, url, str(self.journal.stage), excluded=lambda u: not safe_url(u))
            finally:
                await tab.close()
        ev.update(cdp_http=obs.code, cdp_error=obs.error, cdp_kind=obs.kind)
        if not obs.data and obs.permission():
            ev["cdp_permission"] = True
        if obs.data:
            return self.journal.verified(row, obs.data, obs.url, lane, version, ev, sha)
        return None


async def run_lane(cfg, lane, collector, *, selected_keys=None):
    from playwright.async_api import async_playwright

    journal = Journal(cfg)
    rows = (journal.pending(lane) if selected_keys is None else
            [r for r in journal.targets if r["itemKey"] in selected_keys and journal.history[r["itemKey"]]["status"] not in HELD])
    print(f"{lane} eligible={len(rows)} unique_cohort={len(journal.targets)}", flush=True)
    if not rows:
        return
    async with async_playwright() as pw, aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=35), trust_env=True,
            headers={"User-Agent":"URDesk/1.0 (bibliographic retrieval; academic research)"}) as session:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=6000)
        access = Access(session, browser.contexts[0], journal)
        counts = Counter()
        queue = asyncio.Queue()
        for row in rows:
            queue.put_nowait(row)

        async def worker():
            while not queue.empty():
                row = queue.get_nowait()
                audit, won = await collector(access, row)
                journal.commit(row, lane, audit, won)
                counts["done"] += 1
                counts[won["status"] if won else "miss"] += 1
                if counts["done"] % 20 == 0 or counts["done"] == len(rows):
                    print(f"{lane} {counts['done']}/{len(rows)} file={counts['SECURED']} "
                          f"dup={counts['DUPLICATE']} preprint={counts['SECURED_PREPRINT']}", flush=True)
        async with asyncio.TaskGroup() as tg:
            for _ in range(min({"F":20, "G":5, "H":8, "I":4}[lane], len(rows))):
                tg.create_task(worker())


def main():
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane", choices=LANES)
    lane = parser.parse_args().lane
    if lane == "F":
        from .voice_public_archive import collect
    elif lane == "H":
        from .voice_public_preprint import collect
    else:
        from .voice_public_search import collect_g, collect_i
        collect = collect_g if lane == "G" else collect_i
    cfg = v.config()
    with v.acquisition_lock(cfg):
        if lane == "H":
            from .voice_public_archive import collect as archive
            from .voice_public_search import collect_g
            from .voice_public_review import review
            review(cfg)
            asyncio.run(run_lane(cfg, "F", archive))
            asyncio.run(run_lane(cfg, "G", collect_g))
        asyncio.run(run_lane(cfg, lane, collect))
        if lane == "H":
            from .voice_public_preprint import repair_index
            asyncio.run(repair_index(cfg))


if __name__ == "__main__":
    main()
