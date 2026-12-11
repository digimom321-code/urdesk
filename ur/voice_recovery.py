"""Recover URDesk full text with per-item evidence for independent routes."""

import argparse
import asyncio
import gzip
import hashlib
import ipaddress
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from difflib import SequenceMatcher
from html import unescape
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import aiohttp
from bs4 import BeautifulSoup

from . import voice as v
from .paths import PROXY_HOST


CACHE = "state/oa_cache.json"
FIELD = "automatic_recovery"
NAMES = ("OpenAlex", "Unpaywall", "Semantic Scholar", "CORE", "OpenAIRE")
ISCA = "https://www.isca-archive.org/"
ISCA_JOURNAL = re.compile(r"interspeech|icslp|speech\s*prosody|eurospeech|european conference on speech", re.I)
CONFERENCE = re.compile(r"conference|workshop|symposium|conference proceedings|학술대회", re.I)
LIMIT = 100 * 1024 * 1024
VALID = {"PASS_MATCH", "SAVE_AS_DUP", "SECURED", "DUPLICATE", "SECURED_PREPRINT"}


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def public(url, base=""):
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        parts = urlsplit(urljoin(base, unescape(url.strip())))
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme not in ("https", "http") or not host or parts.username or parts.password
                or "." not in host or host.endswith((".local", ".localhost", ".internal", "." + PROXY_HOST))
                or host in {PROXY_HOST, "localhost"} or parts.port not in (None, 80, 443)):
            return ""
        try:
            if not ipaddress.ip_address(host).is_global:
                return ""
        except ValueError:
            pass
        return urlunsplit(("https", host, parts.path or "/", parts.query, ""))
    except ValueError:
        return ""


def distinct(values):
    return list(dict.fromkeys(value for value in values if value))


def article_urls(values):
    return distinct(url for value in values if (url := public(value))
                    and urlsplit(url).hostname not in {"doi.org", "dx.doi.org", "pubmed.ncbi.nlm.nih.gov"})


def document_links(soup, url, settings=None):
    return distinct(public(link) for link in v.published_pdf_links(soup,url,settings))


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def openalex_urls(work):
    locations = [work.get("best_oa_location"), *(work.get("locations") or []), work.get("primary_location")]
    locations = [loc for loc in locations if isinstance(loc, dict)]
    return article_urls([loc.get("pdf_url") for loc in locations]
                        + [loc.get("landing_page_url") for loc in locations if loc.get("is_oa")]
                        + [(work.get("open_access") or {}).get("oa_url")]
                        + [loc.get("landing_page_url") for loc in locations
                           if (loc.get("source") or {}).get("type") == "repository"])


def openaire_urls(payload):
    results = (payload["response"].get("results") or {}).get("result")
    links = []
    for result in as_list(results):
        work = result["metadata"]["oaf:entity"]["oaf:result"]
        for instance in as_list((work.get("children") or {}).get("instance")):
            access = (instance.get("accessright") or {}).get("@classid", "")
            if access.upper() in {"CLOSED", "RESTRICTED", "EMBARGO"}:
                continue
            for key in ("url", "webresource"):
                for field in as_list(instance.get(key)):
                    if isinstance(field, dict):
                        val = field.get("$") or field.get("url")
                        if isinstance(val, dict):
                            val = val.get("$")
                        links.append(val)
                    else:
                        links.append(field)
    return article_urls(links)


class Client:
    def __init__(self, session, workers=20):
        self.session = session
        self.gate = asyncio.Semaphore(v.positive_int(workers))
        self.locks = defaultdict(asyncio.Lock)
        self.next_at = defaultdict(float)
        self.backoff = defaultdict(float)
        self.traffic = Counter()

    async def pace(self, host, interval):
        async with self.locks[host]:
            delay = self.next_at[host] - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            self.next_at[host] = time.monotonic() + interval

    async def request(self, url, params=None, *, metadata=False, interval=0, headers=None, max_bytes=LIMIT):
        url = public(url)
        for _ in range(9):
            if not url:
                return 0, b"", "", "", "invalid_or_proxy_url"
            host = urlsplit(url).hostname
            if self.backoff[host] - time.monotonic() > 6:
                return 0,b"","",url,"deferred_retry_after"
            if self.backoff[host] > time.monotonic():
                await asyncio.sleep(max(0,self.backoff[host]-time.monotonic()))
            if host in {"www.isca-archive.org", "isca-archive.org"}:
                interval = max(interval, 3.0)
            await self.pace(host, interval)
            try:
                async with self.gate, self.session.get(
                    url, params=params, headers=headers, ssl=None if metadata else False,
                    allow_redirects=False, timeout=aiohttp.ClientTimeout(total=30)
                ) as response:
                    self.traffic[host] += 1
                    code = response.status
                    if host == "api.core.ac.uk" and response.headers.get("x-ratelimit-remaining") == "0":
                        stamp=response.headers.get("x-ratelimit-retry-after","")
                        try:
                            reset=datetime.fromisoformat(stamp).timestamp()
                        except ValueError:
                            reset=0
                        self.backoff[host]=max(self.backoff[host],time.monotonic()+max(0,reset-time.time()))
                    if code in (301, 302, 303, 307, 308) and response.headers.get("Location"):
                        url = public(response.headers["Location"], url)
                        params, headers = None, None
                        continue
                    content_type = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
                    if code == 429:
                        wait = response.headers.get("Retry-After", "")
                        if wait.isdecimal():
                            self.backoff[host] = max(self.backoff[host], time.monotonic() + int(wait))
                    if code != 200:
                        return code, b"", content_type, url, f"HTTP_{code}"
                    data = bytearray()
                    limit = min(4 * 1024 * 1024, max_bytes) if "html" in content_type else max_bytes
                    async for chunk in response.content.iter_chunked(65536):
                        data.extend(chunk)
                        if len(data) > limit:
                            if "html" in content_type:
                                break
                            return code, b"", content_type, url, "too_large"
                    return code, bytes(data), content_type, url, ""
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                self.traffic[host] += 1
                return 0, b"", "", url, type(exc).__name__
        return 0, b"", "", url, "redirect_limit"

    async def json(self, url, params=None, **kwargs):
        code, data, _, _, error = await self.request(url, params, metadata=True, **kwargs)
        if code == 200 and not error:
            try:
                return code, json.loads(data), ""
            except (UnicodeError, ValueError):
                error = "invalid_json"
        return code, {}, error


class Sweep:
    def __init__(self, cfg, web, email):
        self.cfg = cfg
        self.web = web
        self.email = email
        self.voice = cfg["voice"]
        self.rows = v.read_queue(self.voice["queue"])
        self.history = v.ledger_rows(self.voice["ledger"])
        self.cache = v.read_json(CACHE, {})
        self.meta = v.read_json(v.location(self.voice["queue"]).with_suffix(".metadata.json"), {})
        self.vault = v.VaultIndex(cfg)
        self.by_hash = {}
        self.lookups = {}
        self.targets = []
        self.last_write = time.monotonic()
        for row in self.rows:
            key = row["itemKey"]
            entry = self.history[key]
            if entry["status"] in VALID and entry.get("sha256"):
                self.by_hash[entry["sha256"]] = entry["path"]
            row["doi"] = (entry.get("doi") or row["doi"]).strip().lower()
            slot = self.cache.get(key)
            if not isinstance(slot, dict):
                slot = self.cache[key] = {}
            if FIELD in slot or entry["status"] in {"NEED_HUMAN","NO_IDENT","FAILED_FINAL"} or entry.get("recovery"):
                audit = slot.setdefault(FIELD, {"origin": entry.get("origin", entry["status"]),
                    "previous_failure": entry.get("failure"), "started": now(), "routes": {},
                    "downloads": [], "readers": []})
                slot.setdefault("resolvers", {})
                row["doi"] = audit.get("doi") or row["doi"]
                self.targets.append(row)

    def audit(self, row):
        return self.cache[row["itemKey"]][FIELD]

    def won(self, row):
        return self.history[row["itemKey"]]["status"] in VALID

    def flush(self, force=False):
        if force or time.monotonic() - self.last_write > 12:
            v.write(CACHE, json.dumps(self.cache, ensure_ascii=False, separators=(",", ":")))
            self.last_write = time.monotonic()

    async def shared(self, key, call):
        if key not in self.lookups:
            self.lookups[key] = asyncio.create_task(call())
        return await self.lookups[key]

    def needs_native(self, row, replace_print):
        return not self.won(row) or (replace_print and self.history[row["itemKey"]].get("acquisition")=="CAPTURE_PRINT")

    def save(self, row, lane, resolver, data, source, *, printed=False, replace_print=False):
        if not self.needs_native(row,replace_print):
            return False
        verdict = v.pdf_verdict(data, row) if not printed else print_verdict(data, row)
        if verdict != "PASS_MATCH":
            return False
        sha = hashlib.sha256(data).hexdigest()
        path = self.by_hash.get(sha)
        if path and Path(path).is_file() and v.digest(Path(path)) == sha:
            detail = dict(status="DUPLICATE", size=len(data), sha256=sha, path=path, source=source)
        elif printed:
            existing = self.vault.match(len(data), sha)
            if existing:
                detail = dict(status="DUPLICATE", path=str(existing))
            else:
                stage = v.location(self.cfg["staging_dir"])
                name = f"{v.prefix(row['title'])}_{row['year']}_{row['itemKey']}_print.pdf"
                target = stage / name
                if target.exists() and v.digest(target) != sha:
                    name = name[:-4] + "_" + sha[:10] + ".pdf"
                    target = stage / name
                path = target if target.exists() else v.store(stage, name, data)
                detail = dict(status="SECURED", path=str(path))
            detail.update(size=len(data), sha256=sha, source=source)
        else:
            detail = v.classify_download((200,data,"application/pdf",source), row, self.cfg, self.vault)
            detail["status"] = "DUPLICATE" if detail["status"] == "SAVE_AS_DUP" else "SECURED"
        if v.digest(Path(detail["path"])) != sha:
            raise OSError("저장 파일 SHA-256 불일치")
        audit = self.audit(row)
        entry = dict(itemKey=row["itemKey"], doi=row["doi"], title=row["title"], year=row["year"],
                     lane=lane, resolver=resolver, acquisition="CAPTURE_PRINT" if printed else "PASS_MATCH",
                     recovery=True, origin=audit["origin"], ts=now(), attempts=[], **detail)
        previous=self.history[row["itemKey"]]
        if replace_print and previous.get("acquisition")=="CAPTURE_PRINT":
            entry["alternate_capture"]={k:previous[k] for k in ("path","sha256","source")}
            audit["native_replaced_print"]=True
        v.append_ledger(self.voice["ledger"], entry)
        self.history[row["itemKey"]] = entry
        self.by_hash[sha] = detail["path"]
        audit["winner"] = {"lane":lane,"resolver":resolver,"status":entry["status"],"acquisition":entry["acquisition"]}
        self.flush()
        return True

    async def download(self, row, urls, lane, resolver, *, replace_print=False):
        audit = self.audit(row)
        seen = {e["url"] for e in audit["downloads"] if e.get("error") not in ("TimeoutError","ServerTimeoutError")
                and e.get("http") not in (0, 429, 502, 503, 504)}
        for url in article_urls(urls):
            if not self.needs_native(row,replace_print):
                return True
            if url in seen:
                continue
            queue = [(url, False)]
            for target, followup in queue:
                if target in seen:
                    continue
                seen.add(target)
                code, data, ctype, final, error = await self.web.request(target)
                event = dict(lane=lane, resolver=resolver, url=target, final=final, http=code,
                             content_type=ctype, ts=now(), metadata_link=followup)
                audit["downloads"].append(event)
                if not self.needs_native(row,replace_print):
                    event["superseded"]=True
                    return True
                if error:
                    event["error"] = error
                elif data.startswith(b"%PDF"):
                    if self.save(row, lane, resolver, data, final,replace_print=replace_print):
                        event["verified"] = True
                        return True
                    event["error"] = v.pdf_verdict(data,row)
                elif "html" in ctype or data.lstrip().startswith(b"<"):
                    soup = BeautifulSoup(data, "html.parser")
                    links = document_links(soup, final, self.cfg.get("voice_sources"))
                    event["pdf_links"] = len(links)
                    if not followup:
                        selected = next((link for link in links if link not in seen and link != final), None)
                        if selected:
                            queue.append((selected, True))
                    if full_article(soup) and final not in audit["readers"]:
                        audit["readers"].append(final)
                else:
                    event["error"] = "FAILED_CONTENT"
        return not self.needs_native(row,replace_print)

    async def doi_metadata(self, name, doi, interval=None):
        settings = self.cfg["oa_resolvers"][name]
        url = settings["url"].format(doi=quote(doi, safe="/"))
        params = {
            key: value.format(doi=doi, email=self.email) if isinstance(value, str) else value
            for key, value in settings.get("params", {}).items()
        }
        if interval is None:
            interval = settings["interval_seconds"]
        return await self.web.json(url, params or None, interval=interval)

    async def resolver(self, name, doi, slot):
        result = dict(resolver=name, queried=now(), urls=[])
        code, body, error = 200, {}, ""
        if name == "OpenAlex" and "locations" in slot:
            body = slot
            result["cache_hit"] = True
        else:
            code, body, error = await self.doi_metadata(name, doi)
        result["http"] = code
        if code == 404:
            result["result"] = "not_indexed"
        elif error:
            result.update(result="service_error", error=error)
        else:
            try:
                if name == "OpenAlex":
                    urls = openalex_urls(body)
                elif name == "Unpaywall":
                    locs = list(body.get("oa_locations") or [])
                    urls = article_urls([l.get("url_for_pdf") for l in locs]
                                        + [l.get("url_for_landing_page") or l.get("url") for l in locs])
                elif name == "Semantic Scholar":
                    urls = article_urls([(body.get("openAccessPdf") or {}).get("url")])
                elif name == "CORE":
                    works = [w for w in body["results"] if v.doi_in(w.get("doi") or "") == doi]
                    urls = article_urls([w.get("downloadUrl") for w in works]
                                        + [u for w in works for u in w.get("sourceFulltextUrls") or []])
                else:
                    urls = openaire_urls(body)
                result.update(urls=urls, result="urls" if urls else "no_pdf_url")
            except (TypeError, KeyError, AttributeError, ValueError):
                result.update(result="service_error",error="unexpected_metadata")
        return result

    async def open_routes(self, row):
        if self.won(row) or not row["doi"]:
            return
        audit, slot = self.audit(row), self.cache[row["itemKey"]]
        refs = slot["resolvers"]
        for name in NAMES:
            if self.won(row):
                break
            if name not in refs:
                refs[name] = await self.shared(("resolver",name,row["doi"]),
                    lambda: self.resolver(name,row["doi"],slot))
            audit["routes"]["C"] = {"sources":list(refs), "evidence":"OA metadata", "ts":now()}
            if await self.download(row, refs[name]["urls"], "C", name):
                break
        self.flush()

    async def crossref(self, row):
        doi = row["doi"]
        audit = self.audit(row)
        if not doi or self.won(row):
            return
        if "Crossref" not in audit["routes"]:
            url = "https://api.crossref.org/works/"+quote(doi,safe="/")
            code, j, error = await self.shared(("crossref",doi),lambda:self.web.json(url, interval=0.10))
            work = j.get("message",{}) if isinstance(j,dict) else {}
            resource = public((work.get("resource") or {}).get("primary",{}).get("URL"))
            links=article_urls(x.get("URL") for x in (work.get("link") or [])
                               if x.get("content-type") in ("application/pdf","unspecified","text/xml","text/html"))
            audit["routes"]["Crossref"] = dict(http=code,error=error,landing=resource,urls=links,
                                                kind="publisher_fulltext_links", ts=now())
        info = audit["routes"]["Crossref"]
        await self.download(row,info["urls"],"Crossref","Crossref")
        self.flush()

    async def pmc(self, row):
        audit = self.audit(row)
        if self.won(row):
            return
        if "Europe PMC" not in audit["routes"]:
            query = 'DOI:"'+row["doi"]+'"' if row["doi"] else 'TITLE:"'+row["title"].replace('"',' ')+'"'
            params = {"query":query,"format":"json","resultType":"core","pageSize":3}
            code, j, error = await self.shared(("epmc",query),lambda:self.web.json(
                "https://www.ebi.ac.uk/europepmc/webservices/rest/search",params,interval=0.08))
            urls, readers = [], []
            for rec in (j.get("resultList") or {}).get("result",[]):
                if row["doi"] and v.doi_in(rec.get("doi")) != row["doi"]:
                    continue
                if not row["doi"] and v.normalized(rec.get("title","").rstrip(".")) != v.normalized(row["title"]):
                    continue
                pmcid = rec.get("pmcid")
                if pmcid and rec.get("inEPMC") == "Y":
                    urls.append("https://europepmc.org/articles/"+pmcid+"?pdf=render")
                    readers.append("https://europepmc.org/articles/"+pmcid)
                for link in (rec.get("fullTextUrlList") or {}).get("fullTextUrl",[]):
                    if link.get("availabilityCode") in ("OA","F") and link.get("documentStyle","").lower()=="pdf":
                        urls.append(link.get("url"))
            audit["routes"]["Europe PMC"] = dict(http=code,error=error,urls=article_urls(urls),
                    readers=readers,kind="archive_fulltext_search",ts=now())
        info=audit["routes"]["Europe PMC"]
        await self.download(row,info["urls"],"Europe PMC","Europe PMC")
        self.flush()


PREVIEW = re.compile(r"preview of subscription content|buy (?:this |the )?article PDF|purchase this article to "
                     r"(?:access|read)|access to this article requires|subscribe to (?:read|access) the full",
                     re.I)


def full_article(soup):
    root = soup.select_one("article, main, #article-body, .article-body, .article__body, .fulltext")
    if not root or PREVIEW.search(root.get_text(" ",strip=True)):
        return False
    def body_element(node):
        for parent in node.parents:
            if parent is root:
                break
            if parent.name in ("nav","footer","aside","li"):
                return False
            ident = str(parent.get("id",""))+" "+" ".join(parent.get("class") or [])
            if re.search(r"abstract|bibliograph|references|related-articles|article-metrics",ident,re.I):
                return False
        return True
    headings = " ".join(h.get_text(" ",strip=True).lower() for h in root.select("h2,h3,h4") if body_element(h))
    paragraphs = [p.get_text(" ",strip=True) for p in root.select("p") if len(p.get_text(strip=True))>=65 and body_element(p)]
    return (len(paragraphs)>=8 and sum(map(len,paragraphs))>=4500
            and sum(bool(re.search(r"\b"+word+r"\b",headings)) for word in
                    ("method","methods","results","discussion","conclusion","conclusions","references","introduction"))>=3)


def print_verdict(data,row):
    try:
        with v.pymupdf.open(stream=data,filetype="pdf") as doc:
            if doc.page_count<2 or doc.needs_pass:
                return "FAIL_FORMAT"
            first=doc[0].get_text()
            body=" ".join(p.get_text() for p in doc)
            if len(body)<4500 or PREVIEW.search(" ".join(body.split())):
                return "FAIL_SHORT"
            return "PASS_MATCH" if v.normalized(row["title"]) in v.normalized(first) else "FAIL_MATCH"
    except (RuntimeError,ValueError):
        return "FAIL_FORMAT"


def similarity(a,b):
    return SequenceMatcher(None,v.normalized(unescape(a or "")),v.normalized(unescape(b or "")),
                           autojunk=False).ratio()


async def identify(sweep,row):
    audit=sweep.audit(row)
    if audit["origin"]!="NO_IDENT" or "E" in audit["routes"]:
        return
    cfg=sweep.cfg
    group=v.read_json(sweep.voice["group_id_state"],{})["group_id"]
    item_url=f"{cfg['zotero']['local']}/groups/{group}/items/{row['itemKey']}"
    async with sweep.web.session.get(item_url,timeout=aiohttp.ClientTimeout(total=10)) as response:
        response.raise_for_status()
        item=(await response.json(content_type=None))["data"]
    authors=[x.get("lastName") or x.get("name") for x in item.get("creators",[]) if x.get("creatorType")=="author"]
    author=next((x for x in authors if x),"")
    title=row["title"]
    cleaned=" ".join(re.findall(r"[\w-]+",title))
    (oc, oj, oe), (cc, cj, ce)=await asyncio.gather(
        sweep.web.json(cfg["openalex_search"],{"filter":"title.search:"+cleaned,"per-page":5}),
        sweep.web.json("https://api.crossref.org/works",{"query.title":title,"query.author":author,"rows":3}))
    matches=[]
    for work in oj.get("results",[]):
        names=" ".join((x.get("author") or {}).get("display_name","") for x in work.get("authorships",[]))
        score=similarity(work.get("display_name"),title)
        if score>.9 and (not author or v.normalized(author) in v.normalized(names)):
            matches.append((score,v.doi_in(work.get("doi"))))
    first=next(iter(cj.get("message",{}).get("items",[])),{})
    cr_title=next(iter(first.get("title") or []),"")
    cr_score=similarity(cr_title,title)
    if cr_score>.9:
        matches.append((cr_score,v.doi_in(first.get("DOI"))))
    found=next((doi for score,doi in sorted(matches,reverse=True) if doi),"")
    audit["routes"]["E"]=dict(ts=now(),openalex=oc,crossref=cc,errors=[e for e in (oe,ce) if e],
                               author=author,top_crossref_similarity=round(cr_score,4),doi=found)
    if found:
        row["doi"]=audit["doi"]=found
    else:
        refs=sweep.cache[row["itemKey"]]["resolvers"]
        for name,url,params in [
            ("Semantic Scholar",cfg["oa_resolvers"]["Semantic Scholar"]["search_url"],
             {"query":title,"limit":4,"fields":"title,openAccessPdf,externalIds"}),
            ("CORE",cfg["oa_resolvers"]["CORE"]["url"],{"q":'title:"'+cleaned+'"',"limit":4})]:
            code,j,error=await sweep.web.json(url,params,interval=.5)
            candidates=[]
            for w in (j.get("data") or j.get("results") or []):
                if similarity(w.get("title"),title)>.9:
                    candidates += [w.get("downloadUrl"),(w.get("openAccessPdf") or {}).get("url")]
            refs[name]=dict(resolver=name,http=code,queried=now(),by_title=True,urls=article_urls(candidates),
                            result="service_error" if error else "urls" if any(candidates) else "no_pdf_url",error=error)
            if await sweep.download(row,refs[name]["urls"],"C",name):
                break
        audit["routes"]["C"]=dict(sources=list(refs),evidence="title lookup",ts=now())


async def conferences(sweep):
    from playwright.async_api import Error, async_playwright

    def conference(row):
        return (ISCA_JOURNAL.search(row["journal"]) or CONFERENCE.search(row["journal"]) or
                sweep.meta.get(row["itemKey"],{}).get("itemType")=="conferencePaper")
    pending=[r for r in sweep.targets if not sweep.won(r) and conference(r) and "D" not in sweep.audit(r)["routes"]]
    isca=[r for r in pending if ISCA_JOURNAL.search(r["journal"])]
    other=[r for r in pending if not ISCA_JOURNAL.search(r["journal"])]
    if not pending:
        return

    async def isca_archive():
        if not isca:
            return
        rules=sweep.cfg.get("voice_sources",{})
        archive=rules.get("isca_archive",ISCA)
        table=rules.get("isca_table","#paper_table")
        index=None
        page=None
        async with async_playwright() as playwright:
            try:
                browser=await playwright.chromium.connect_over_cdp("http://127.0.0.1:9222",timeout=4000)
                page=await browser.contexts[0].new_page()
                await page.goto(archive,wait_until="domcontentloaded",timeout=30000)
                await page.wait_for_function("t => window.jQuery && jQuery.fn.dataTable && jQuery.fn.dataTable.isDataTable(t) && jQuery(t).DataTable().rows().count() > 0",arg=table,timeout=45000)
            except Error:
                if page:
                    await page.close()
                page=None
            try:
                for row in isca:
                    if sweep.won(row):
                        continue
                    prefix=" ".join(re.findall(r"[\w'-]+",row["title"])[:5])
                    landing=""
                    method="ISCA search form"
                    if page:
                        try:
                            search=page.locator(rules.get("isca_search","input[type='search']")).first
                            await search.fill(prefix,timeout=4000)
                            await page.wait_for_function("([t,q]) => jQuery(t).DataTable().search() === q",arg=[table,prefix],timeout=3000)
                            anchors=await page.locator(rules.get("isca_results","#paper_table tbody a[href]")).evaluate_all(
                                "(links) => links.map(x=>[x.href,x.innerText.split('\\n')[0]])")
                            landing=next((u for u,t in anchors if similarity(t,row["title"])>rules.get("isca_title_threshold",.94)),"")
                        except Error:
                            pass
                    if not landing:
                        method="ISCA search index"
                        if index is None:
                            code,index,error=await sweep.web.json(urljoin(archive,rules.get("isca_index","papers_table.txt")))
                            if error or not isinstance(index,list):
                                index=[]
                        words=v.normalized(prefix)
                        for record in index:
                            if len(record)<6 or (row["year"] and str(record[3])!=row["year"]):
                                continue
                            if words in v.normalized(record[1]) and similarity(record[1],row["title"])>rules.get("isca_title_threshold",.94):
                                conf=record[2].lower()
                                pattern=rules.get("isca_paper","{conference}_{year}/{stem}_{conference}.pdf")
                                pdf_path=pattern.format(conference=conf,year=record[3],stem=record[5])
                                landing=urljoin(archive,pdf_path.removesuffix(".pdf")+".html")
                                break
                    audit=sweep.audit(row)
                    audit["routes"]["D"]=dict(repository="ISCA",method=method,query=prefix,landing=landing,ts=now())
                    if landing:
                        path=urlsplit(landing)
                        urls=[landing]
                        if path.path.lower().endswith(".html"):
                            urls.append(path._replace(path=path.path[:-5]+".pdf").geturl())
                        await sweep.download(row,urls,"D","ISCA")
                    sweep.flush()
            finally:
                if page:
                    await page.close()

    async def acl_archive():
        if not other:
            return
        rules=sweep.cfg.get("voice_sources",{})
        code,data,_,source,error=await sweep.web.request(rules.get("acl_index","https://aclanthology.org/anthology.bib.gz"),metadata=True)
        records=[]
        if not error:
            raw=gzip.decompress(data) if data.startswith(b"\x1f\x8b") else data
            for block in raw.decode("utf-8",errors="replace").split("\n@"):
                title=re.search(r'(?mi)^\s*title\s*=\s*["{](.*?)["}]\s*,?\s*$',block)
                url=re.search(r'(?mi)^\s*url\s*=\s*["{](https://aclanthology\.org/[^"}]+)["}]',block)
                if title and url:
                    records.append((v.normalized(title[1]),url[1]))
        for row in other:
            if sweep.won(row):
                continue
            prefix=" ".join(row["title"].split()[:5])
            first=v.normalized(prefix)
            found=next((u for t,u in records if first in t and similarity(t,row["title"])>rules.get("acl_title_threshold",.93)),"")
            sweep.audit(row)["routes"]["D"]=dict(repository="ACL Anthology",query=prefix,landing=found,
                catalog=source,http=code,error=error,ts=now())
            if found:
                pdf=rules.get("acl_pdf","{landing}.pdf").format(landing=found.rstrip("/"))
                await sweep.download(row,[pdf,found],"D","ACL Anthology")
            sweep.flush()
    await asyncio.gather(isca_archive(),acl_archive())


async def run_public(sweep):
    for row in sweep.targets:
        if not sweep.won(row) and sweep.audit(row)["origin"]=="NO_IDENT":
            await identify(sweep,row)
    done=0
    async def one(row):
        nonlocal done
        if not sweep.won(row):
            await sweep.open_routes(row)
        if not sweep.won(row):
            await sweep.pmc(row)
        if not sweep.won(row):
            await sweep.crossref(row)
        done+=1
        if done%25==0 or done==len(sweep.targets):
            winners=sum(sweep.won(r) for r in sweep.targets)
            print(f"OA {done}/{len(sweep.targets)} recovered={winners}",file=sys.stderr,flush=True)
    # File access and PyMuPDF operations remain in the one event loop.
    await asyncio.gather(conferences(sweep),pooled(sweep.targets,one,sweep.cfg["oa_workers"]))


async def pooled(rows, fn, workers=20):
    todo = iter(rows)
    async def worker():
        for row in todo:
            await fn(row)
    await asyncio.gather(*(worker() for _ in range(v.positive_int(workers))))


async def main_async(phase):
    cfg=v.config()
    unpaywall=cfg["oa_resolvers"]["Unpaywall"]
    email=os.environ.get(unpaywall["email_env"]) or unpaywall.get("email","")
    with v.acquisition_lock(cfg):
        async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as session:
            sweep=Sweep(cfg,Client(session,cfg["oa_workers"]),email)
            try:
                if phase=="all" and all(sweep.history[r["itemKey"]]["status"] in {"SECURED","DUPLICATE","SECURED_PREPRINT","UNSOLVED"} for r in sweep.rows):
                    from . import voice_recovery_report
                    return voice_recovery_report.finalize(sweep)
                if not email and phase in ("public","supplement","finish","all"):
                    raise ValueError(f"Set {unpaywall['email_env']} or oa_resolvers.Unpaywall.email for the public sweep")
                if phase=="all":
                    from . import voice_recovery_browser
                    await asyncio.gather(voice_recovery_browser.run(sweep),run_public(sweep))
                elif phase=="public":
                    await run_public(sweep)
                elif phase=="browser":
                    from . import voice_recovery_browser
                    await voice_recovery_browser.run(sweep)
                if phase in ("supplement","all"):
                    from . import voice_recovery_supplement
                    await voice_recovery_supplement.run(sweep)
                if phase in ("finish","all"):
                    from . import voice_recovery_supplement
                    await voice_recovery_supplement.last_checks(sweep)
                if phase in ("finalize","finish","all"):
                    from . import voice_recovery_report
                    return voice_recovery_report.finalize(sweep)
            finally:
                sweep.flush(True)
    return 0


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("phase",choices=("public","browser","supplement","finish","finalize","all"))
    raise SystemExit(asyncio.run(main_async(parser.parse_args().phase)))
