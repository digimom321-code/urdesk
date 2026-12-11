"""Public preprint repositories. All accepted versions retain preprint status."""

import asyncio
import copy
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from .voice_public import logurl, similarity
from .voice_recovery import distinct


def short_title(title):
    words = re.findall(r"[^\W_]+(?:['’][^\W_]+)?", title)
    return " ".join(words[:7])


ATOM = "{http://www.w3.org/2005/Atom}"
OPENSEARCH = "{http://a9.com/-/spec/opensearch/1.1/}"


async def receive(access, row, audit, name, url, landing):
    primary = next((p for p in audit["sources"][name].get("primary_files", []) if p["landing"] == landing), {})
    expected = primary.get("sha256") if primary.get("name", "").lower().endswith(".pdf") else None
    won = await access.pdf(row, url, "H", audit, "preprint", sha=expected)
    if won:
        won.update(resolver=name, source_landing=logurl(landing))
        if urlsplit(url).hostname == "mfr.osf.io":
            won.update(preprint_rendition="OSF MFR", source_url=logurl(url))
    return won


async def arxiv_index(access):
    rows = access.journal.pending("H")
    output = {}
    for start in range(0, len(rows), 6):
        group = rows[start:start+6]
        phrases = []
        for row in group:
            phrases.append(row["title"].replace('"', ' ').replace("\n", " "))
            head = short_title(row["title"])
            if len(head.split()) >= 6:
                phrases.append(head)
        clauses = list(dict.fromkeys('ti:"' + phrase + '"' for phrase in phrases))
        query = " OR ".join(clauses)
        entries, total, offset = [], 1, 0
        http, error = 0, ""
        while offset < total:
            await access.pace("arXiv API", 3.1)
            http, data, _, error = await access.get("https://export.arxiv.org/api/query",
                params={"search_query":query,"start":offset,"max_results":100}, timeout=35)
            if error:
                break
            try:
                feed = ET.fromstring(data)
                if not feed.tag.endswith("feed"):
                    raise ValueError("not_atom")
                total = int(feed.findtext(OPENSEARCH+"totalResults") or 0)
                page = feed.findall(ATOM+"entry")
                for item in page:
                    title = " ".join((item.findtext(ATOM+"title") or "").split())
                    ident = (item.findtext(ATOM+"id") or "").replace("http://", "https://", 1)
                    if title.casefold() == "error" or "/api/errors" in ident:
                        error = "arxiv_query_error"
                        break
                    link = next((a.get("href") for a in item.findall(ATOM+"link")
                                 if a.get("type")=="application/pdf" or a.get("title")=="pdf"), "")
                    if not link and "/abs/" in ident:
                        link = ident.replace("/abs/","/pdf/")
                    entries.append((title, link, ident))
                if error or not page:
                    break
                offset += len(page)
            except (ET.ParseError, ValueError):
                error = "invalid_atom"
                break
        for row in group:
            matches = [(t, u, ident) for t, u, ident in entries if similarity(t,row["title"]) > .92]
            output[row["itemKey"]] = ({"http":http, "error":error,"group_size":len(group),
                                       "group_hits":len(entries),"exact_title_matches":len(matches)}, matches)
    return output


async def psyarxiv(access, row):
    base = "https://api.osf.io/v2/providers/preprints/psyarxiv/preprints/"
    q = short_title(row["title"])
    opts = {"filter[title]":q, "page[size]":100}
    identifier = re.fullmatch(r"10\.31234/osf\.io/([a-z0-9]+(?:_v\d+)?)",row["doi"],re.I)
    if identifier:
        base = "https://api.osf.io/v2/preprints/" + identifier[1] + "/"
        opts = None
    ev = {"query":q, "hits":0}
    matches, doi_candidates = [], []
    while base:
        await access.pace("OSF API", .7)
        code, obj, _, err = await access.json(base, params=opts)
        ev.update(http=code,error=err)
        if err:
            break
        raw = obj.get("data", [])
        page = [raw] if isinstance(raw,dict) else raw
        ev["hits"] += len(page)
        for item in page:
            title = item["attributes"].get("title") or ""
            if similarity(title,row["title"]) <= .92 or item["attributes"].get("withdrawal_date"):
                continue
            links = item.get("links") or {}
            if identifier and item["id"].casefold() != identifier[1].casefold() and "_v" in identifier[1]:
                continue
            ident = links.get("html") or "https://osf.io/preprints/psyarxiv/" + item["id"] + "/"
            primary = item.get("relationships", {}).get("primary_file", {}).get("data") or {}
            if primary.get("id"):
                fc, info, _, fe = await access.json("https://api.osf.io/v2/files/" + primary["id"] + "/")
                ev["primary_file_http"] = fc
                stored = info.get("data", {})
                attr, file_links = stored.get("attributes", {}), stored.get("links", {})
                name = attr.get("name", "")
                checksum = (attr.get("extra", {}).get("hashes") or {}).get("sha256")
                ev.setdefault("primary_files", []).append(dict(landing=ident, id=primary["id"], name=name,
                                                              sha256=checksum, metadata_title=title))
                download = file_links.get("download")
                render = urlsplit(file_links.get("render") or "")
                if name.lower().endswith((".doc", ".docx")) and render.hostname == "mfr.osf.io":
                    public_file = parse_qs(render.query).get("url", [""])[0]
                    if public_file:
                        export = "https://mfr.osf.io/export?" + urlencode({"url":public_file, "format":"pdf"})
                        matches.append((title, export, ident))
                elif download:
                    matches.append((title, download, ident))
            matches.append((title, ident.rstrip("/") + "/download", ident))
        base, opts = (obj.get("links") or {}).get("next"), None
        if not base and not matches and not identifier and "registry_http" not in ev:
            await access.pace("Crossref preprints",.22)
            rc, indexed, _, re_err = await access.json("https://api.crossref.org/works",
                params={"filter":"prefix:10.31234","query.title":row["title"],"rows":6,"select":"DOI,title"})
            ev["registry_http"], ev["registry_error"] = rc, re_err
            for record in indexed.get("message", {}).get("items", []):
                name = (record.get("title") or [""])[0]
                hit = re.fullmatch(r"10\.31234/osf\.io/([a-z0-9_]+)",record.get("DOI",""),re.I)
                if hit and similarity(name,row["title"]) > .92:
                    doi_candidates.append("https://api.osf.io/v2/preprints/"+hit[1]+"/")
        if matches:
            break
        if not base and doi_candidates:
            base = doi_candidates.pop(0)
    return ev, matches


async def biorxiv(access, row):
    # The DOI registry supports title search. Confirm each match with bioRxiv's own version API.
    q = row["title"]
    await access.pace("Crossref preprints",.22)
    code, obj, _, err = await access.json("https://api.crossref.org/works",
        params={"filter":"type:posted-content,prefix:10.1101,prefix:10.64898","query.title":q,
                "rows":8,"select":"DOI,title"})
    candidates = obj.get("message", {}).get("items", [])
    ev = {"http":code,"error":err,"hits":len(candidates)}
    if err:
        return await bio_europepmc(access, row, ev)
    return ev, await bio_versions(access, row, candidates, ev)


async def bio_europepmc(access, row, previous):
    title = row["title"].replace('"', ' ')
    params = {"query":'SRC:PPR AND TITLE:"' + title + '"',"pageSize":20,"format":"json","resultType":"core"}
    await access.pace("Europe PMC preprint", .4)
    code, obj, _, err = await access.json("https://www.ebi.ac.uk/europepmc/webservices/rest/search",
                                         params=params, timeout=28)
    hits = obj.get("resultList",{}).get("result",[])
    ev = {"http":code,"error":err,"hits":len(hits),"index":"Europe PMC","prior_lookup":previous}
    candidates = []
    public_urls = []
    for e in hits:
        label = BeautifulSoup(e.get("title") or "", "html.parser").get_text(" ",strip=True)
        doi = e.get("doi") or ""
        if similarity(label,title) > .92 and (e.get("bookOrReportDetails",{}).get("publisher") or "").casefold()=="biorxiv":
            candidates.append({"DOI":doi,"title":[label]})
            for field in e.get("fullTextUrlList",{}).get("fullTextUrl",[]):
                if field.get("documentStyle")=="pdf" and field.get("url"):
                    public_urls.append((label,field["url"],"https://doi.org/"+doi))
    matches = await bio_versions(access,row,candidates,ev)
    return ev, matches + public_urls


async def bio_versions(access, row, candidates, ev):
    q = row["title"]
    matches = []
    for rec in candidates:
        title = (rec.get("title") or [""])[0]
        doi = rec.get("DOI", "")
        if not doi.startswith(("10.1101/", "10.64898/")) or similarity(title, q) <= .92:
            continue
        bc, body, _, be = await access.json("https://api.biorxiv.org/details/biorxiv/" + quote(doi, safe="/"))
        ev.setdefault("bioRxiv_records", []).append({"doi":doi, "http":bc, "error":be})
        for ver in reversed(body.get("collection") or []):
            title = BeautifulSoup(ver.get("title") or "", "html.parser").get_text(" ",strip=True)
            if similarity(title, q) > .92 and str(ver.get("server","biorxiv")).casefold()=="biorxiv":
                ident = "https://www.biorxiv.org/content/" + doi + "v" + str(ver["version"])
                matches.append((title, ident + ".full.pdf", ident))
                break
    return matches


async def repair_index(cfg):
    import aiohttp
    from playwright.async_api import async_playwright
    from .voice_public import Access, Journal, HELD
    j = Journal(cfg)
    def needs_retry(name, evidence):
        return bool(evidence.get("error") or (name == "PsyArXiv" and (evidence.get("registry_error") or
            ("primary_file_http" in evidence and not evidence.get("primary_files")))))
    rows = [r for r in j.targets for e in [j.history[r["itemKey"]]] if e["status"] not in HELD
            and any(needs_retry(n,s) for n,s in e.get("new_lane_evidence",{}).get("H",{}).get("sources",{}).items())]
    if not rows:
        return
    print("H retry metadata sources",len(rows),flush=True)
    async with async_playwright() as pw, aiohttp.ClientSession(trust_env=True) as session:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222",timeout=8000)
        access = Access(session,browser.contexts[0],j)
        slots = asyncio.Semaphore(7)
        async def fix(row):
            async with slots:
                old = j.history[row["itemKey"]]
                audit = copy.deepcopy(old["new_lane_evidence"]["H"])
                won = None
                for name in ("PsyArXiv","bioRxiv","lingBuzz"):
                    before = audit["sources"][name]
                    if not needs_retry(name,before):
                        continue
                    if name == "bioRxiv" and before.get("index") != "Europe PMC":
                        ev,matches = await bio_europepmc(access,row,before)
                    else:
                        method = {"PsyArXiv":psyarxiv, "bioRxiv":biorxiv,"lingBuzz":lingbuzz}[name]
                        ev,matches = await method(access,row)
                        ev["prior_lookup"] = {k:v for k,v in before.items() if k not in ("prior_lookup","ts")}
                    audit["sources"][name] = ev
                    for label,url,ident in matches:
                        if row["doi"].startswith("10.31234/osf.io/") and name != "PsyArXiv":
                            continue
                        audit.setdefault("matches",[]).append({"repository":name,"title":label,
                             "similarity":round(similarity(label,row["title"]),5),"landing":logurl(ident)})
                        won = await receive(access,row,audit,name,url,ident)
                        if won:
                            break
                    if won:
                        break
                audit["limited"] = any(s.get("error") for s in audit["sources"].values())
                j.commit(row,"H",audit,won)
        async with asyncio.TaskGroup() as tg:
            for row in rows:
                tg.create_task(fix(row))


async def lingbuzz(access, row):
    q = short_title(row["title"])
    await access.pace("lingBuzz", .45)
    code, data, final, err = await access.get("https://lingbuzz.net/lingbuzz/_search", params={"q":q})
    soup = BeautifulSoup(data, "html.parser")
    ev = {"http":code,"error":err,"query":q,"hits":0}
    matches = []
    for a in soup.select("a[href]"):
        target = urljoin(final, a["href"])
        if not re.fullmatch(r"/lingbuzz/\d+/?",urlsplit(target).path):
            continue
        ev["hits"] += 1
        title = a.get_text(" ",strip=True)
        if similarity(title,row["title"]) <= .92:
            continue
        pc, raw, landing, pe = await access.get(target)
        ev["landing_http"] = pc
        page = BeautifulSoup(raw, "html.parser")
        links = [urljoin(landing, a["href"]) for a in page.select("a[href*='/current.pdf']")]
        for link in distinct(links):
            matches.append((title, link, target))
    return ev, matches


async def collect(access, row):
    if not hasattr(access, "arxiv_cache"):
        access.arxiv_cache = asyncio.create_task(arxiv_index(access))
    audit = {"sources":{}, "threshold":0.92, "pdfs":[]}
    other = await asyncio.gather(psyarxiv(access,row), biorxiv(access,row), lingbuzz(access,row))
    arxiv = (await access.arxiv_cache)[row["itemKey"]]
    seen = set()
    candidates = []
    for source, (ev, hits) in zip(("arXiv","PsyArXiv","bioRxiv","lingBuzz"), (arxiv, *other), strict=True):
        audit["sources"][source] = ev
        if ev.get("error"):
            audit["limited"] = True
        for title, url, ident in hits:
            if row["doi"].startswith("10.31234/osf.io/") and source != "PsyArXiv":
                continue
            ratio = similarity(title, row["title"])
            if ratio > .92 and url and url not in seen:
                seen.add(url)
                candidates.append((source,title,url,ident,ratio))
    for source,title,url,ident,ratio in candidates:
        audit.setdefault("matches", []).append({"repository":source, "title":title,
                                    "similarity":round(ratio, 5), "landing":logurl(ident)})
        won = await receive(access,row,audit,source,url,ident)
        if won:
            return audit, won
    return audit, None
