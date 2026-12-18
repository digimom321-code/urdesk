"""Read-only Zotero enumeration and staged full-text collection."""

import asyncio
import csv
import hashlib
import io
import json
import os
import sys
import re
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext, redirect_stdout
from datetime import datetime
from pathlib import Path
from threading import Lock
from urllib.parse import quote, urljoin, urlsplit

import pymupdf
import requests
import yaml

from .paths import ROOT, config_path
FIELDS = ("itemKey", "doi", "title", "year", "journal", "status")
DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"?#]+", re.I)
ATTACHMENTS = {"attachment", "note", "annotation"}


def config(*, bootstrap=True):
    return yaml.safe_load(config_path(bootstrap=bootstrap).read_text(encoding="utf-8"))


def location(value):
    return ROOT / value


def write(path, value):
    path = location(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    temporary.replace(path)


def read_json(path, default):
    path = location(path)
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


@contextmanager
def acquisition_lock(cfg):
    """Serialize filenames and the journal across CLI runs."""
    path = location(cfg["voice"]["ledger"]).with_name("voice_requests.lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("다른 원문 수집 명령이 실행 중입니다") from error
        yield


def positive_int(value):
    number = int(value)
    if number < 1:
        raise ValueError("양의 정수가 필요합니다")
    return number


def doi_in(value):
    match = DOI.search(value or "")
    return match[0].rstrip(".,;)]}").lower() if match else ""


def normalized(value):
    return "".join(c for c in unicodedata.normalize("NFKC", value).casefold() if c.isalnum())


def prefix(title):
    title = re.sub(r'[\s<>:"/\\|?*\x00-\x1f+]', "", title)
    return title[:20].strip(".") or "Untitled"


def paged(session, url, headers):
    rows = []
    while True:
        for attempt in range(3):
            response = None
            try:
                response = session.get(url, headers=headers, params={"limit": 100, "start": len(rows)}, timeout=10)
                response.raise_for_status()
                page = response.json()
                if not isinstance(page, list):
                    raise ValueError("Zotero 응답이 목록 형식이 아닙니다")
                break
            except (requests.RequestException, ValueError) as error:
                if attempt == 2:
                    code = response.status_code if response is not None else type(error).__name__
                    raise RuntimeError(f"Zotero 조회 3회 실패 ({code})") from error
        rows.extend(page)
        total = response.headers.get("Total-Results")
        if total is not None:
            if len(rows) >= int(total):
                return rows
            if not page:
                raise RuntimeError("Zotero 페이지가 전체 항목 수에 도달하기 전에 비었습니다")
        elif len(page) < 100 and "next" not in response.links:
            return rows


def zotero_inventory(cfg):
    settings = cfg["zotero"]
    voice = cfg["voice"]
    key = os.environ.get("ZOTERO_API_KEY")
    user = os.environ.get("ZOTERO_LIBRARY_ID")
    with requests.Session() as session:
        backends = [(settings["local"], "0", {})]
        if key and user:
            backends.insert(0, (settings["web"], user, {"Zotero-API-Key": key}))
        for base, user_id, headers in backends:
            try:
                groups = paged(session, f"{base}/users/{user_id}/groups", headers)
                matches = [g["data"]["id"] for g in groups if g["data"]["name"] == voice["group_name"]]
                if len(matches) != 1:
                    raise RuntimeError(f"{voice['group_name']} 그룹 일치 {len(matches)}개")
                group_id = matches[0]
                group_url = f"{base}/groups/{group_id}"
                collections = paged(session, f"{group_url}/collections", headers)
                if not collections:
                    raise RuntimeError("Zotero 그룹 컬렉션이 비었습니다")
                items = {}
                for collection in collections:
                    for item in paged(session, f"{group_url}/collections/{collection['key']}/items/top", headers):
                        data = item["data"]
                        if data["itemType"] not in ATTACHMENTS:
                            items[item["key"]] = data
                return group_id, base, collections, items
            except RuntimeError:
                if base == settings["local"]:
                    raise
    raise RuntimeError("Zotero 그룹을 열 수 없습니다")


def enumerate_voice(cfg, options):
    group, backend, collections, items = zotero_inventory(cfg)
    stage = location(cfg["staging_dir"])
    existing = set()
    for file in stage.glob("*.pdf"):
        with file.open("rb") as stream:
            if stream.read(4) == b"%PDF":
                existing.add(normalized(file.stem))
    rows = []
    for key, item in items.items():
        doi = next(filter(None, (doi_in(item.get(field)) for field in ("DOI", "url", "extra"))), "")
        title = item.get("title", "").strip()
        match = re.search(r"\b(?:18|19|20)\d{2}\b", item.get("date", ""))
        year = match[0] if match else ""
        journal = next((item.get(field) for field in ("publicationTitle", "proceedingsTitle", "bookTitle", "publisher") if item.get(field)), "")
        stem = normalized(f"{prefix(title)}_{year}")
        status = "have_doi" if doi else "no_doi" if title else "no_ident"
        if title and (stem in existing or normalized(f"{title}_{year}") in existing):
            status = "HAVE_FILE"
        rows.append(dict(itemKey=key, doi=doi, title=title, year=year, journal=journal,
                         status=status, itemType=item["itemType"], url=item.get("url", "")))
    info = dict(group_id=group, backend=backend, collections=len(collections), total=len(rows))
    voice = cfg["voice"]
    counts = Counter(row["status"] for row in rows)
    remaining = len(rows) - counts["HAVE_FILE"] - counts["no_ident"]
    if options.get("dry_run"):
        sample = rows[:options.get("limit") or 5]
        report = voice["smoke"]
        contents = [f"# Voiceanalysis 열람 스모크", "", f"- 그룹 {group} · API {backend}",
                    f"- 컬렉션 {len(collections)}개 · 고유 서지 {len(rows)}건 · 표본 {len(sample)}건",
                    f"- 분류 {format_counts(counts)}", "", "| Zotero 키 | 유형 | DOI | 연도 | 상태 | 제목 | 저널 |",
                    "|---|---|---|---|---|---|---|"]
        for row in sample:
            contents.append("| " + " | ".join(cell(row[k]) for k in
                            ("itemKey", "itemType", "doi", "year", "status", "title", "journal")) + " |")
        write(report, "\n".join(contents) + "\n")
        return result(report, remaining, 0, counts=counts, sample=sample, **info)
    write(voice["group_id_state"], json.dumps(info, indent=2) + "\n")
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=FIELDS, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    write(voice["queue"], "\ufeff" + buffer.getvalue())
    write(location(voice["queue"]).with_suffix(".metadata.json"),
          json.dumps({row["itemKey"]: {k: row[k] for k in ("url", "itemType")} for row in rows}, ensure_ascii=False))
    return result(voice["queue"], remaining, 0, counts=counts, **info)


def result(report, remaining, exit_code, **details):
    return dict(report=str(location(report)), remaining=remaining, exit=exit_code, **details)


def cell(value):
    return str(value).replace("|", r"\|").replace("\n", " ").replace("\r", " ")


def format_counts(counts):
    return ", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "0"


def read_queue(path):
    with location(path).open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    seen = set()
    for line, row in enumerate(rows, start=2):
        row["title"] = (row.get("title") or row.get("제목") or "").strip()
        row["year"] = (row.get("year") or row.get("연도") or "").strip()
        row["journal"] = (row.get("journal") or "").strip()
        row["doi"] = doi_in(row.get("doi"))
        if not row["doi"] and not row["title"] and row.get("status") != "no_ident":
            raise ValueError(f"CSV {line}행에 DOI와 제목이 모두 없습니다")
        key = (row.get("itemKey") or "").strip() or hashlib.sha256(
            (row["doi"] or row["title"]).encode()).hexdigest()[:16]
        if key in seen:
            raise ValueError(f"CSV {line}행의 itemKey가 중복됩니다")
        if re.search(r'[<>:"/\\|?*\x00-\x1f]', key + row["year"]):
            raise ValueError(f"CSV {line}행의 itemKey 또는 연도에 파일명 금지 문자가 있습니다")
        seen.add(key)
        row["itemKey"] = key
        row["status"] = row.get("status") or ("have_doi" if row["doi"] else "no_doi")
    return rows


def ledger_events(path):
    path = location(path)
    if path.exists():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)


def ledger_rows(path):
    return {entry["itemKey"]: entry for entry in ledger_events(path)}


def append_ledger(path, entry):
    path = location(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps(entry, ensure_ascii=False) + "\n")
        output.flush()
        os.fsync(output.fileno())


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class VaultIndex:
    def __init__(self, cfg):
        self.roots = [location(root) for root in cfg["dup_scan_roots"]]
        self.paths = None

    def match(self, size, sha):
        if self.paths is None:
            self.paths = defaultdict(list)
            for root in self.roots:
                if not root.is_dir():
                    raise OSError(f"중복 대조 루트에 접근할 수 없습니다: {root}")
                for folder, _, files in os.walk(root, onerror=self.scan_error):
                    for name in files:
                        path = Path(folder) / name
                        self.paths[path.stat().st_size].append(path)
        for path in self.paths[size]:
            if digest(path) == sha:
                return path
        return None

    @staticmethod
    def scan_error(error):
        raise error


class PauseCollection(RuntimeError):
    pass


class Proxy:
    def __init__(self, cfg, stack):
        self.cfg, self.stack = cfg, stack
        self.context = None
        self.authenticated = False
        self.failures = 0

    def connect(self):
        from .siteauth import page_for
        from .sitefiles import sites
        self.site_key = (self.cfg.get("login") or {}).get("site_key") or "kmou_library"
        site = sites().get(self.site_key)
        if not site:
            raise PauseCollection("LOGIN_NEEDED: 등록한 사이트 키를 확인하세요")
        self.auth_page = self.stack.enter_context(page_for(self.site_key, site))
        self.context = self.auth_page.context

    def authenticate(self):
        from .siteauth import ensure_session
        if self.authenticated:
            return True
        if self.context is None:
            self.connect()
        result = ensure_session("kmou_library", page=self.auth_page, manual_wait=0)
        self.authenticated = result["status"] == "LOGGED_IN"
        if not self.authenticated:
            self.failures = 3
        return self.authenticated

    def get(self, url):
        from playwright.sync_api import Error

        while True:
            if not self.authenticate():
                if self.failures >= 3:
                    raise PauseCollection("LOGIN_BLOCK: ??? 3? ?? ??")
                continue
            try:
                response = self.context.request.get(url, timeout=20000)
                try:
                    final = response.url
                    if re.search(r"/(?:login|signin|_Lib_)", urlsplit(final).path, re.I):
                        self.authenticated = False
                        self.failures += 1
                        if self.failures >= 3:
                            raise PauseCollection("LOGIN_BLOCK: ??? ??? 3? ?? ??")
                        continue
                    self.failures = 0
                    return response.status, response.body(), response.headers.get("content-type", ""), final
                finally:
                    response.dispose()
            except Error:
                return 0, b"", "", url


def library_credentials(settings):
    from .credstore import get_cred
    return get_cred("kmou_library")


def openalex(row, cfg, session):
    doi = row["doi"]
    url = cfg["openalex"].format(doi=quote(doi, safe="/")) if doi else cfg["openalex_search"]
    params = {"filter": f"title.search:{row['title']}", "per-page": 5} if not doi else None
    try:
        response = session.get(url, params=params, timeout=12)
        if response.status_code == 404:
            return {}
        response.raise_for_status()
        data = response.json()
    except (requests.RequestException, ValueError) as error:
        raise PauseCollection(f"OpenAlex 조회 중단 ({type(error).__name__})") from error
    if doi:
        return data
    for work in data["results"]:
        title = work.get("display_name") or ""
        year = str(work.get("publication_year") or "")
        if normalized(title) == normalized(row["title"]) and (not row["year"] or row["year"] == year):
            if found := doi_in(work.get("doi")):
                row["doi"] = found
                return work
    return {}


def candidate_urls(work):
    values = []
    for name in ("primary_location", "best_oa_location"):
        loc = work.get(name) or {}
        if loc.get("is_oa"):
            values.append(loc.get("pdf_url"))
    values.append((work.get("open_access") or {}).get("oa_url"))
    return list(dict.fromkeys(value for value in values if value and urlsplit(value).scheme == "https"))


def published_pdf_links(soup, landing, settings=None):
    selector = (settings or {}).get("pdf_metadata",
        "meta[name='citation_pdf_url' i][content], link[rel~='alternate' i][type='application/pdf' i][href]")
    hrefs = [tag.get("content") or tag.get("href") for tag in soup.select(selector)]
    for tag in soup.select("a[href]"):
        href = tag["href"]
        label = " ".join(tag.stripped_strings).strip().casefold()
        # 라벨이 표준 문구가 아니어도 경로가 .pdf로 끝나면 원문 링크다(쿼리 포함).
        if urlsplit(href).path.lower().endswith(".pdf") or label in {"pdf", "download pdf",
                "view pdf", "download full text", "full text (pdf)"}:
            hrefs.append(href)
    return list(dict.fromkeys(urljoin(landing, href.strip()) for href in hrefs if href and href.strip()))


def publisher(row, cfg):
    for lane in cfg["lanes"]["priority"]:
        adapter = cfg["adapters"].get(lane)
        if adapter and row["doi"].startswith(tuple(adapter["prefix"])):
            return lane
    for name in cfg["publishers_need_human"]:
        if row["doi"].startswith(tuple(cfg["publisher_prefixes"][name])):
            return name
    return None


def direct_pdf(url, session):
    for _ in range(6):
        try:
            with session.get(url, timeout=20, allow_redirects=False, stream=True) as response:
                if response.is_redirect:
                    from urllib.parse import urljoin
                    url = urljoin(url, response.headers["Location"])
                    if urlsplit(url).scheme != "https":
                        return 0, b"", "", url
                    continue
                data = bytearray()
                if response.ok:
                    for chunk in response.iter_content(65536):
                        data.extend(chunk)
                        if len(data) > 100 * 1024 * 1024:
                            return 0, b"", "", url
                return response.status_code, bytes(data), response.headers.get("Content-Type", ""), url
        except requests.RequestException:
            return 0, b"", "", url
    return 0, b"", "", url


def pdf_verdict(data, row, *, allow_skia=False):
    if not data.startswith(b"%PDF"):
        return "FAIL_FORMAT"
    try:
        with pymupdf.open(stream=data, filetype="pdf") as document:
            if document.page_count == 0 or document.needs_pass:
                return "FAIL_FORMAT"
            if not allow_skia and "skia" in (document.metadata.get("producer") or "").casefold():
                return "FAIL_RENDER"
            body = document[0].get_text()
    except (RuntimeError, ValueError, IndexError):
        return "FAIL_FORMAT"
    doi = row["doi"]
    if doi and doi in re.sub(r"\s+", "", body.casefold()):
        return "PASS_MATCH"
    title = normalized(row["title"])
    if len(title) >= 8 and title in normalized(body):
        return "PASS_MATCH"
    words = {token for token in re.findall(r"\w+", row["title"].casefold()) if len(token) >= 4}
    found = set(re.findall(r"\w+", body.casefold()))
    if len(words) >= 4 and len(words & found) / len(words) >= 0.8:
        return "PASS_MATCH"
    return "FAIL_MATCH"


def store(stage, name, data):
    stage.mkdir(parents=True, exist_ok=True)
    path = stage / name
    stream = path.open("xb")
    try:
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


def classify_download(response, row, cfg, vault):
    code, data, content_type, source = response
    if not 200 <= code < 300:
        return dict(status=f"FAIL_HTTP_{code}", source=source)
    status = pdf_verdict(data, row)
    entry = dict(status=status, source=source, size=len(data))
    sha = hashlib.sha256(data).hexdigest()
    stage = location(cfg["staging_dir"])
    stem = f"{prefix(row['title'])}_{row['year']}"
    if status == "PASS_MATCH":
        entry["sha256"] = sha
        path = vault.match(len(data), sha)
        if path:
            entry.update(status="SAVE_AS_DUP", path=str(path))
        else:
            name = f"{stem}.pdf"
            target = stage / name
            if target.exists() and digest(target) != sha:
                name = f"{stem}_{row['itemKey']}.pdf"
                target = stage / name
            path = target if target.exists() and digest(target) == sha else store(stage, name, data)
            if digest(path) != sha:
                raise OSError(f"저장 후 SHA-256 검증 실패: {path}")
            entry["path"] = str(path)
    elif data and ("html" in content_type.casefold() or data.lstrip().startswith(b"<")) and not data.startswith(b"%PDF"):
        filename = f"{stem}_{row['itemKey']}_{sha[:12]}.html"
        target = stage / filename
        entry.update(status="FAIL_HTML", sha256=sha,
                     path=str(target if target.exists() and digest(target) == sha else store(stage, filename, data)))
    return entry


SECURED_STATES = {"SECURED", "SECUREDKNOWN"}
ATTACHABLE = SECURED_STATES | {"PASS_MATCH"}
HELD_STATES = SECURED_STATES | {"DUPLICATE", "SECURED_PREPRINT"}
SUCCESS = HELD_STATES | {"PASS_MATCH", "SAVE_AS_DUP", "HAVE_FILE"}
TERMINAL = SUCCESS | {"NEED_HUMAN", "NO_IDENT", "FAILED_FINAL", "UNSOLVED"}


def oa_candidates(row, cfg, session, cache):
    key = row["itemKey"]
    cached = cache.get(key, cache.get(row["doi"]))
    if cached is None:
        lookups = 2 if row["doi"] else 1
        for attempt in range(lookups):
            try:
                return candidate_urls(openalex(row, cfg, session)), None
            except LookupError as error:
                if attempt == lookups - 1:
                    return [], str(error)
    if isinstance(cached, dict):
        row["doi"] = doi_in(cached.get("doi")) or row["doi"]
        return candidate_urls(cached), None
    return [cached] if isinstance(cached, str) else cached, None


def proxy_target(row, cfg, metadata):
    lane = publisher(row, cfg)
    if lane in cfg["adapters"]:
        template = cfg["adapters"][lane]["url"]
        arnumber = re.search(r"(?:/document/|[?&]arnumber=)(\d+)", metadata.get("url", ""))
        if "{arnumber}" not in template or arnumber:
            return lane, template.format(doi=quote(row["doi"], safe="/"), arnumber=arnumber[1] if arnumber else "")
        return lane, None
    return lane, None


def try_pdf(url, fetch, row, cfg, vault, alternate=None, save_lock=None):
    for attempt in range(2):
        response = fetch(url)
        with save_lock if save_lock is not None else nullcontext():
            detail = classify_download(response, row, cfg, vault)
        if detail["status"] in SUCCESS:
            return detail
        if attempt == 0 and alternate and detail["status"] not in {"FAIL_HTTP_403", "FAIL_HTTP_429"}:
            url = alternate
    return detail


def collect_oa(row, previous, cfg, cache, vault, save_lock):
    if previous.get("status") in {"OA_DONE", "FAILED_TECH"}:
        row["doi"] = previous.get("doi") or row["doi"]
        return previous.get("oa_urls", []), previous.get("lookup_error"), None
    with requests.Session() as session:
        urls, lookup_error = oa_candidates(row, cfg, session, cache)
        detail = None
        if urls:
            detail = try_pdf(urls[0], lambda url: direct_pdf(url, session), row, cfg, vault,
                             urls[1] if len(urls) > 1 else None, save_lock)
        return urls, lookup_error, detail


def oa_lane(pending, history, cfg, cache, vault, deadline=None, stop=None):
    save_lock = Lock()
    rows = iter(pending)
    with ThreadPoolExecutor(max_workers=4) as executor:
        jobs = {}

        def submit_next():
            if (stop and stop.is_set()) or (deadline is not None and time.monotonic() >= deadline):
                return
            row = next(rows, None)
            if row is None:
                return
            previous = history.get(row["itemKey"], {})
            job = executor.submit(collect_oa, row, previous, cfg, cache, vault, save_lock)
            jobs[job] = row, previous

        for _ in range(4):
            submit_next()
        while jobs:
            completed, _ = wait(jobs, return_when=FIRST_COMPLETED)
            for job in completed:
                row, previous = jobs.pop(job)
                yield row, previous, *job.result()
                submit_next()


def current_status(row, history, stage):
    entry = history.get(row["itemKey"])
    if entry and entry["status"] in (TERMINAL | {"no_ident"}):
        if entry["status"] in SUCCESS - {"HAVE_FILE"}:
            file = location(entry["path"])
            if not file.is_file() or digest(file) != entry["sha256"]:
                return None
        return "NO_IDENT" if entry["status"] == "no_ident" else entry["status"]
    if row["status"] == "HAVE_FILE":
        stem = normalized(f"{prefix(row['title'])}_{row['year']}")
        full = normalized(f"{row['title']}_{row['year']}")
        if any(normalized(file.stem) in (stem, full) for file in stage.glob("*.pdf")):
            return "HAVE_FILE"
    return "NO_IDENT" if row["status"] == "no_ident" else None


def collection_report(report, rows, statuses, history, elapsed, reason):
    counts = Counter(statuses.values())
    remaining = len(rows) - len(statuses)
    lines = ["# Voiceanalysis 원문 PDF 수집", "", f"- 전체 {len(rows)}건",
             f"- 소요시간 {elapsed / 60:.1f}분", f"- 종료 사유 {reason}",
             "", "| 상태 | 건수 |", "|---|---:|"]
    states = ("PASS_MATCH", "SAVE_AS_DUP", "HAVE_FILE", "NO_IDENT", "NEED_HUMAN", "FAILED_FINAL")
    for status in (*states, *(s for s in ("SECURED","SECUREDKNOWN","DUPLICATE","SECURED_PREPRINT","UNSOLVED") if counts[s])):
        lines.append(f"| {status} | {counts[status]} |")
    lines.extend([f"| REMAINING | {remaining} |", "",
                  "| Zotero 키 | 상태 | 출처 | 실물 |", "|---|---|---|---|"])
    for key, entry in history.items():
        lines.append("| " + " | ".join(cell(item) for item in (
            key, statuses.get(key, entry["status"]), entry.get("source") or "", entry.get("path") or "")) + " |")
    write(report, "\n".join(lines) + "\n")
    return counts, remaining


def collect(cfg, options, queue=None):
    voice = cfg["voice"]
    queue_path = queue or voice["queue"]
    report = "out/litfetch/QUEUE.md" if queue else voice["report"]
    dry = options.get("dry_run", False)
    if dry:
        path = Path(report)
        report = str(path.with_name(f"{path.stem}_DRY_RUN.md"))
    ledger = "state/lit_queue_ledger.jsonl" if queue else voice["ledger"]
    if not queue and not location(queue_path).exists():
        enumerate_voice(cfg, {})
    rows = read_queue(queue_path)
    if queue:
        for row in rows:
            row["title"] = row.get("title") or row.get("제목") or ""
            row["year"] = row.get("year") or row.get("연도") or ""
            row["doi"] = doi_in(row.get("doi"))
            if not row["doi"] and not row["title"]:
                raise ValueError("문헌 큐 행에 DOI와 제목이 모두 없습니다")
            row["itemKey"] = row.get("itemKey") or hashlib.sha256(
                (row["doi"] or row["title"]).encode()).hexdigest()[:16]
            row.setdefault("status", "have_doi" if row["doi"] else "no_doi")
    meta = read_json(location(queue_path).with_suffix(".metadata.json"), {})
    by_key = {row["itemKey"]: row for row in rows}
    history = {key: entry for key, entry in ledger_rows(ledger).items() if key in by_key}
    start = time.monotonic()
    stage = location(cfg["staging_dir"])
    statuses = {}
    reason = "??? ?? ??"
    exit_code = 0
    examined = 0
    cache = read_json("state/oa_cache.json", {}) if not queue else {}
    deadline = options.get("deadline")
    stop = options.get("stop_event")

    def check_budget():
        if stop and stop.is_set():
            raise PauseCollection("STOP_REQUESTED")
        if deadline is not None and time.monotonic() >= deadline and len(statuses) < len(rows):
            raise PauseCollection("BUDGET_EXHAUSTED")

    def record(row, detail):
        nonlocal examined
        key = row["itemKey"]
        entry = dict(itemKey=key, doi=row["doi"], title=row["title"], year=row["year"],
                     ts=datetime.now().astimezone().isoformat(), **detail)
        append_ledger(ledger, entry)
        history[key] = entry
        if entry["status"] in TERMINAL:
            statuses[key] = entry["status"]
            examined += 1
            if examined % 50 == 0:
                passed = sum(status in SUCCESS for status in statuses.values())
                print(f"[{len(statuses)}/{len(rows)}] passed={passed} failed={len(statuses)-passed} "
                      f"remain={len(rows)-len(statuses)} elapsed={(time.monotonic()-start)/60:.1f}m",
                      file=sys.stderr, flush=True)

    try:
        statuses = {row["itemKey"]: status for row in rows if (status := current_status(row, history, stage))}
        pending = [row for row in rows if row["itemKey"] not in statuses]
        if dry:
            reason = "?? ??? ??"
        else:
            with ExitStack() as stack:
                session = stack.enter_context(requests.Session())
                proxy = Proxy(cfg, stack)
                vault = VaultIndex(cfg)
                lanes = defaultdict(list)
                replay = []
                check_budget()
                oa = oa_lane(pending, history, cfg, cache, vault, deadline, stop)
                stack.callback(oa.close)
                for row, previous, urls, lookup_error, detail in oa:
                    lane, target = proxy_target(row, cfg, meta.get(row["itemKey"], {}))
                    if previous.get("status") == "FAILED_TECH":
                        replay.append((row, previous.get("retry_url"), previous.get("proxy", False), urls, lookup_error))
                        continue
                    if detail is not None:
                        if detail["status"] in SUCCESS:
                            record(row, detail)
                            continue
                        record(row, dict(status="FAILED_TECH", source=detail.get("source"),
                                         retry_url=target or urls[0], proxy=bool(target), oa_urls=urls,
                                         failure=detail["status"]))
                        replay.append((row, target or urls[0], bool(target), urls, None))
                        continue
                    if target:
                        if previous.get("status") != "OA_DONE":
                            record(row, dict(status="OA_DONE", lookup_error=lookup_error))
                        lanes[lane].append((row, target))
                    elif not row["doi"] and not lookup_error:
                        record(row, dict(status="NO_IDENT", source="OpenAlex ?? ??"))
                    elif lookup_error and row["doi"] and not lane:
                        record(row, dict(status="FAILED_TECH", source=lookup_error, lookup_error=lookup_error))
                        replay.append((row, None, False, [], lookup_error))
                    else:
                        record(row, dict(status="NEED_HUMAN" if row["doi"] else "NO_IDENT",
                                         source=lane or lookup_error or "?? ?? ?? ??"))

                check_budget()
                ordered_lanes = [iter(lanes[lane]) for lane in cfg["lanes"]["priority"]]
                while ordered_lanes:
                    active = []
                    for items in ordered_lanes:
                        item = next(items, None)
                        if item is None:
                            continue
                        check_budget()
                        active.append(items)
                        row, target = item
                        detail = try_pdf(target, proxy.get, row, cfg, vault)
                        if detail["status"] in SUCCESS:
                            record(row, detail)
                        else:
                            record(row, dict(status="FAILED_TECH", source=detail.get("source"),
                                             retry_url=target, proxy=True, failure=detail["status"]))
                            replay.append((row, target, True, [], None))
                    ordered_lanes = active

                for row, target, use_proxy, urls, lookup_error in replay:
                    check_budget()
                    if lookup_error:
                        urls, lookup_error = oa_candidates(row, cfg, session, cache)
                        target = urls[0] if urls else None
                    if target:
                        fetch = proxy.get if use_proxy else lambda url: direct_pdf(url, session)
                        detail = try_pdf(target, fetch, row, cfg, vault)
                    else:
                        detail = dict(status="NEED_HUMAN" if not lookup_error else "FAILED_FINAL",
                                      source=lookup_error or "?? ?? ?? ??")
                    if detail["status"] not in TERMINAL:
                        detail.update(failure=detail["status"], status="FAILED_FINAL")
                    record(row, detail)
    except PauseCollection as error:
        reason, exit_code = str(error), 2
    except KeyboardInterrupt:
        reason, exit_code = "??? ??", 130
    except (OSError, RuntimeError, ValueError) as error:
        reason, exit_code = f"{type(error).__name__}: {error}", 1
    counts, remaining = collection_report(report, rows, statuses, history, time.monotonic() - start, reason)
    unresolved = remaining or any(counts[status] for status in ("NO_IDENT", "NEED_HUMAN", "FAILED_FINAL"))
    return result(report, remaining, exit_code or (2 if unresolved and not dry else 0),
                  counts=counts, examined=examined, reason=reason)


def run(options):
    cfg = config()
    if options.get("recover"):
        from .voice_recovery import main_async
        code = 0 if options.get("dry_run") else asyncio.run(main_async("all"))
        rows = read_queue(cfg["voice"]["queue"])
        records = ledger_rows(cfg["voice"]["ledger"])
        counts = Counter(records.get(row["itemKey"], {}).get("status", "PENDING") for row in rows)
        remaining = len(rows) - sum(counts[s] for s in HELD_STATES | {"UNSOLVED"})
        return result(cfg["voice"]["report"], remaining, code, counts=counts)
    if options["dry_run"] and options["enumerate"]:
        return enumerate_voice(cfg, options)
    with acquisition_lock(cfg):
        if options.get("collect") and not options.get("dry_run") and location(cfg["voice"]["report"]).with_name("HANDOFF_NOTE.md").exists():
            rows=read_queue(cfg["voice"]["queue"])
            history=ledger_rows(cfg["voice"]["ledger"])
            statuses=Counter(current_status(row,history,location(cfg["staging_dir"])) for row in rows)
            if rows and set(statuses) <= HELD_STATES | {"UNSOLVED"}:
                return result(cfg["voice"]["report"],0,0,counts=statuses)
        return enumerate_voice(cfg, options) if options["enumerate"] else collect(cfg, options)


def lit(options):
    cfg = config()
    with acquisition_lock(cfg):
        return collect(cfg, options, options["queue"])


def attach(options):
    check_only = options.get("check_only", False)
    cfg = config(bootstrap=not check_only)
    voice = cfg["voice"]
    records = ledger_rows(voice["ledger"])
    candidates = [entry for entry in records.values() if entry["status"] in ATTACHABLE]
    report = "out/voice/ATTACH_DRY_RUN.md"
    lines = ["# Linked-file 첨부 오프라인 검토", "", "| Zotero 키 | 판정 | staging 경로 |", "|---|---|---|"]
    failed = 0
    invalid = []
    for entry in candidates:
        path = location(entry["path"])
        valid = path.is_file() and digest(path) == entry["sha256"]
        failed += not valid
        if not valid:
            invalid.append(entry["itemKey"])
        lines.append(f"| {entry['itemKey']} | {'PENDING' if valid else 'FAIL'} | {cell(path)} |")
    if check_only:
        # Every verified file joins the offline attachment review queue.
        verified = len(candidates) - failed
        return dict(dry_run=True, checked=len(candidates), verified=verified, failed=invalid, pending_review=verified)
    lines.append("\nPENDING은 서고 심사와 정본 경로 확정 대기입니다.")
    write(report, "\n".join(lines) + "\n")
    return result(report, len(candidates), 1 if failed else (2 if candidates else 0), verified=len(candidates) - failed)


def library(options):
    import lib_fetch

    async def acquire(cfg):
        stage = location(cfg["staging_dir"])
        saved = {}
        vault = VaultIndex(cfg)
        async with lib_fetch.open_ctx() as (page, _):
            await lib_fetch.login(page)
            for node in options["an"]:
                if not re.fullmatch(r"NODE\d+", node, re.I):
                    saved[node] = "FAIL_NODE"
                    continue
                url = await lib_fetch.full_text_url(page, "edspia", f"edspia.{node.upper()}")
                data, _ = await lib_fetch.viewer_pdf(page, url, 35) if url else (None, None)
                if not data or not data.startswith(b"%PDF"):
                    saved[node] = "FAIL_FORMAT"
                    continue
                sha = hashlib.sha256(data).hexdigest()
                existing = vault.match(len(data), sha)
                if not existing:
                    name = f"{node.upper()}.pdf"
                    path = stage / name
                    existing = path if path.exists() and digest(path) == sha else store(stage, name, data)
                saved[node] = str(existing)
        return saved

    cfg = config()
    report = "out/lib/UR_CLI.md"
    with acquisition_lock(cfg), redirect_stdout(io.StringIO()):
        saved = asyncio.run(acquire(cfg))
    remaining = sum(value.startswith("FAIL") for value in saved.values())
    write(report, "# DBpia 원문 수집\n\n" + "\n".join(f"- {node} · {value}" for node, value in saved.items()) + "\n")
    return result(report, remaining, 2 if remaining else 0)


def error_result(action, error):
    report = {"voice": "out/voice/VOICE_ALL.md", "lit": "out/litfetch/QUEUE.md",
              "attach": "out/voice/ATTACH_DRY_RUN.md", "lib": "out/lib/UR_CLI.md"}[action]
    if action == "voice" and location(report).exists():
        report = "out/voice/VOICE_ERROR.md"
    write(report, f"# 실행 실패\n\n- {type(error).__name__} · {error}\n- REMAINING 미확인\n")
    return result(report, None, 1)
