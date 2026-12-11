"""Internet Archive Scholar, Fatcat and item-level PDF captures."""

import asyncio
import re
from urllib.parse import quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from .voice_public import ARCHIVE, logurl, similarity
from .voice_recovery import distinct


def replay(url):
    if not isinstance(url, str):
        return ""
    url = url.replace("http://web.archive.org/", "https://web.archive.org/", 1)
    parts = urlsplit(url)
    if parts.hostname == "web.archive.org":
        return re.sub(r"(/web/\d{4,14})(?:[a-z]{1,3}_)?/(?=https?:)", r"\1id_/", url)
    if parts.hostname == "archive.org" and parts.path.startswith("/download/"):
        return url
    return ""


def archive_files(files, captures):
    found = {}
    for entry in files:
        if entry.get("mimetype") not in (None, "", "application/pdf", "application/octet-stream"):
            continue
        for loc in entry.get("urls") or []:
            target = replay(loc.get("url"))
            if target:
                found[target] = entry.get("sha256")
    for capture in captures:
        entries = (capture.get("cdx") or [])
        if isinstance(entries, dict):
            entries = [entries]
        for e in entries:
            if e.get("mimetype") == "application/pdf" and e.get("url") and e.get("timestamp"):
                url = f"https://web.archive.org/web/{e['timestamp']}id_/{e['url']}"
                found.setdefault(url, None)
    return found


async def v2(access, row, audit):
    base = ARCHIVE + "/api/fatcat/v2/release/"
    code, release, _, err = await access.json(base + "lookup", params={"id_type":"doi","id_value":row["doi"]})
    audit["fatcat_v2"] = {"http":code, "error":err}
    if not release.get("id"):
        return {}
    ident = release["id"]
    audit["fatcat_v2"]["release"] = ident
    author = next((c for c in release.get("contribs", []) if c.get("role") == "author"), {})
    audit["first_author"] = author.get("raw_name") or author.get("surname") or ""
    audit["version"] = "preprint" if release.get("release_stage") in {"submitted", "draft"} else "article"
    fs, ws = await asyncio.gather(access.json(base + ident + "/files"), access.json(base + ident + "/webcaptures"))
    files, captures = fs[1].get("items", []), ws[1].get("items", [])
    audit["fatcat_v2"].update(files=len(files), webcaptures=len(captures),
                               files_http=fs[0], captures_http=ws[0])
    if fs[3] or ws[3]:
        audit["limited"] = True
    return archive_files(files, captures)


async def browser_lookup(access, row, audit):
    urls = []
    if row["doi"]:
        urls.append(ARCHIVE + "/fatcat/release/lookup?" + urlencode({"doi":row["doi"]}))
    urls.append(ARCHIVE + "/search?" + urlencode({"q":'"' + row["title"] + '"'}))
    found = {}
    audit["browser"] = []
    for u in urls:
        code, html, final, err = await access.page(u)
        soup = BeautifulSoup(html, "html.parser")
        detail = "/fatcat/release/" in urlsplit(final).path
        title = soup.select_one("h1")
        rec = {"http":code, "url":logurl(final), "error":err}
        audit["browser"].append(rec)
        if code in (403, 429) or "/verify" in final or err:
            rec["outcome"] = "challenge" if "/verify" in final or code in (403, 429) else err
            audit["limited"] = True
            continue
        if detail and title:
            rec["title_similarity"] = round(similarity(title.get_text(" ", strip=True), row["title"]), 4)
        # The final PDF title check applies even when Scholar returns related works.
        for a in soup.select("a[href]"):
            target = replay(urljoin(final, a["href"]))
            if target:
                found.setdefault(target, None)
        rec["archived_links"] = len(found)
        if found:
            break
    return found


async def available(access, row, audit):
    slot = access.journal.cache.get(row["itemKey"], {})
    routes = slot.get("automatic_recovery", {}).get("routes", {})
    cr = routes.get("Crossref", {})
    hints = list(cr.get("urls") or [])
    for location in [slot.get("best_oa_location"), *(slot.get("locations") or [])]:
        if isinstance(location, dict) and location.get("pdf_url"):
            hints.append(location["pdf_url"])
    hints = distinct(x for x in hints if isinstance(x, str) and x.startswith(("http://","https://"))
                     and re.search(r"\.pdf\b|/pdf(?:/|direct)|pdfft|application/pdf", x, re.I))
    audit["wayback_available"] = []
    found = {}
    for original in hints[:4]:
        code, obj, _, err = await access.json("https://archive.org/wayback/available",
                                              params={"url":original}, timeout=14)
        snapshot = (obj.get("archived_snapshots") or {}).get("closest") or {}
        target = replay(snapshot.get("url"))
        audit["wayback_available"].append({"original":logurl(original), "http":code, "error":err,
                                          "timestamp":snapshot.get("timestamp")})
        if target and snapshot.get("available") and str(snapshot.get("status")) == "200":
            found[target] = None
    return found


async def ia_items(access, row, audit):
    title = row["title"].replace('"', ' ')
    q = f'mediatype:texts AND title:"{title}"'
    code, obj, _, err = await access.json("https://archive.org/advancedsearch.php",
        params={"q":q, "fl[]":"identifier,title", "rows":5, "output":"json"})
    docs = obj.get("response", {}).get("docs", [])
    audit["ia_search"] = {"http":code,"hits":len(docs),"error":err}
    found = {}
    for d in docs:
        if not isinstance(d.get("title"), str) or similarity(d["title"], title) <= .92:
            continue
        ident = quote(d["identifier"], safe="")
        mc, meta, _, me = await access.json("https://archive.org/metadata/" + ident)
        audit["ia_search"].setdefault("items", []).append({"id":ident,"http":mc,"error":me})
        if str(meta.get("is_dark", "")).casefold() == "true" or str(meta.get("metadata", {}).get("access-restricted-item", "")).casefold() == "true":
            continue
        files = sorted(meta.get("files", []), key=lambda f: f.get("source") != "original")
        for f in files:
            name = f.get("name", "")
            if name.lower().endswith(".pdf") and str(f.get("private", "")).lower() != "true":
                found["https://archive.org/download/" + ident + "/" + quote(name)] = f.get("sha256")
    return found


async def collect(access, row):
    audit = {"query":row["doi"] or row["title"], "pdfs":[]}
    seen = set()

    async def try_files(files):
        for url, sha in files.items():
            if url in seen:
                continue
            seen.add(url)
            async with access.replay_slots:
                won = await access.pdf(row, url, "F", audit, audit.get("version","article"), sha)
            if won:
                return won
        return None

    if row["doi"]:
        code, obj, _, err = await access.json("https://api.fatcat.wiki/v0/release/lookup",
                   params={"doi":row["doi"], "expand":"files,webcaptures"}, timeout=4)
        audit["fatcat_v0"] = {"http":code,"error":err}
        if won := await try_files(archive_files(obj.get("files") or [], obj.get("webcaptures") or [])):
            return audit, won
        if won := await try_files(await v2(access, row, audit)):
            return audit, won
    if won := await try_files(await browser_lookup(access, row, audit)):
        return audit, won
    extra, captures = await asyncio.gather(ia_items(access, row, audit), available(access, row, audit))
    return audit, await try_files(dict(extra, **captures))
