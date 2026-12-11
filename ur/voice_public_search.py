"""Use public search results and author-posted download links through the user's CDP browser."""

import asyncio
import base64
import copy
import random
import re
import time
from collections import Counter
from email.utils import parsedate_to_datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error as BrowserError

from .voice_public import logurl, safe_url, similarity
from .voice_outlink import collect_download
from .voice_recovery import distinct


ENGINES = {
    "DDG": ("https://html.duckduckgo.com/html/", "a.result__a"),
    "Bing": ("https://www.bing.com/search", "li.b_algo h2 a"),
}
PLATFORMS = ("researchgate.net", "academia.edu")
CHALLENGE = re.compile(r"unusual traffic|one last step|verify you are human|verify (?:that )?you are a human|"
                       r"confirm this search was made by a human|bots use duckduckgo|captcha challenge|"
                       r"로봇이 아닌지|사람인지 확인|비정상적인 트래픽|마지막 단계|아래.{0,18}확인", re.I)


def unwrap(url, base):
    url = urljoin(base, url)
    parts = urlsplit(url)
    params = parse_qs(parts.query)
    if parts.hostname in {"duckduckgo.com","html.duckduckgo.com"} and "uddg" in params:
        url = params["uddg"][0]
    elif parts.hostname in {"www.bing.com","bing.com"} and parts.path == "/ck/a":
        target = params.get("u", [""])[0]
        if target.startswith("a1"):
            try:
                url = base64.urlsafe_b64decode(target[2:] + "===").decode()
            except (ValueError, UnicodeError):
                return ""
        else:
            url = target
    return safe_url(url)


async def search(access, query, audit, select):
    loop = asyncio.get_running_loop()
    if not hasattr(access, "ddg_resume"):
        access.ddg_resume = 0
    audit["query"], audit["search"] = query, []
    seen = set()
    for name, (base, selector) in ENGINES.items():
        if name == "DDG" and loop.time() < access.ddg_resume:
            audit["search"].append({"engine":name, "outcome":"recent_challenge_fallback"})
            continue
        url = base + "?" + urlencode({"q":query})
        code, html, final, err = await access.page(url, timeout=14000, settle=name=="Bing")
        soup = BeautifulSoup(html, "html.parser")
        links = []
        for anchor in soup.select(selector)[:10]:
            dest = unwrap(anchor.get("href",""), final) if anchor.get("href") else ""
            if dest:
                links.append((dest, anchor.get_text(" ",strip=True)))
        captcha = (code in (202,403,429) or soup.select_one("#challenge-form, #anomaly-modal, #b_captcha") is not None
                   or (not links and CHALLENGE.search(soup.get_text(" ",strip=True)[:2300])))
        outcome = "challenge" if captcha else err or ("results" if links else "no_results")
        audit["search"].append({"engine":name,"http":code,"outcome":outcome,
                                "top":[logurl(u) for u, _ in links]})
        if captcha and name == "DDG":
            access.ddg_resume = loop.time() + 150
        for dest, label in links:
            if dest not in seen and select(dest):
                seen.add(dest)
                yield dest, label
        if name == "Bing" and (captcha or err or code >= 500):
            audit["limited"] = True


async def author_search(access, query, row, audit):
    yielded = set()
    async for url,label in search(access,query,audit,article_landing):
        yielded.add(url)
        yield url,label
    # Both primary engines have already been queried. Use the publicly displayed citation URL.
    short = " ".join(re.findall(r"[\w'-]+",row["title"])[:3])
    broad = f'(site:researchgate.net OR site:academia.edu) {audit["author"]} {row["year"]} "{short}"'
    code,html,_,err = await access.page("https://search.brave.com/search?"+urlencode({"q":broad}),
                                        timeout=14000,settle=True)
    soup = BeautifulSoup(html,"html.parser")
    hits = []
    for div in soup.select("div.snippet[data-type=web]")[:10]:
        cite = div.select_one("cite")
        if not cite:
            continue
        display = re.sub(r"\s+", "", cite.get_text()).replace("›", "/")
        parts = urlsplit(display)
        site = platform(display)
        if site == "researchgate.net" and (m:=re.search(r"/publication/(\d+)",parts.path)):
            url = "https://www.researchgate.net/publication/"+m[1]
        elif site == "academia.edu" and (m:=re.search(r"/(\d+)(?:/|$)",parts.path)):
            url = "https://www.academia.edu/"+m[1]
        else:
            continue
        label = div.select_one("a.l1 [title]")
        label = label["title"] if label else div.get_text(" ",strip=True)
        hits.append((url,label))
    blocked = code in (403,429) or CHALLENGE.search(soup.get_text(" ",strip=True)[:1200])
    audit["search"].append({"engine":"Brave","http":code,"query":broad,
        "outcome":"challenge" if blocked else err or ("results" if hits else "no_article_result"),
        "top":[u for u,_ in hits]})
    if blocked or err:
        audit["limited"] = True
    for url,label in hits:
        if url not in yielded:
            yield url,label


def pdf_link(url):
    parts = urlsplit(unquote(url))
    return parts.path.lower().rstrip("/").endswith(".pdf") or bool(
        re.search(r"(?:^|[=&/])[^&]*\.pdf(?:$|[&#])", parts.query, re.I))


def preprint_url(url):
    parts = urlsplit(url)
    return (parts.hostname in {"arxiv.org","export.arxiv.org","psyarxiv.com","lingbuzz.net","ling.auf.net"}
            or bool(re.search(r"(?:biorxiv|medrxiv|researchsquare)\.", parts.hostname or ""))
            or "/preprints/" in parts.path)


async def collect_g(access, row):
    await access.pace("SERP item", random.uniform(2.05, 2.8))
    audit = {"pdfs":[], "settled_serp":True}
    query = '"' + row["title"].replace('"', ' ') + '" filetype:pdf'
    old = access.journal.history[row["itemKey"]]
    audit["query"] = query
    audit["search"] = []
    for url in old.get("pending_public_pdf_retry", []):
        won = await access.pdf(row,url,"G",audit,"preprint" if preprint_url(url) else "article")
        if won:
            audit["resumed_from"] = "prior_SERP_direct_link"
            return audit,won
    async for url, _ in search(access, query, audit, pdf_link):
        version = "preprint" if preprint_url(url) else "article"
        won = await access.pdf(row, url, "G", audit, version)
        if won:
            return audit, won
    return audit, None


def platform(url):
    host = (urlsplit(url).hostname or "").lower()
    return next((p for p in PLATFORMS if host == p or host.endswith("." + p)), "")


def article_landing(url):
    parts = urlsplit(url)
    site = platform(url)
    if site == "researchgate.net":
        return bool(re.search(r"/publication/\d+|/profile/[^/]+/publication/", parts.path, re.I))
    if site == "academia.edu":
        return bool(re.search(r"/(?:download/)?\d+(?:/|$)", parts.path))
    return False


def previous_search_landings(evidence, title):
    """Map matching publication slugs already displayed by G to their public author pages."""
    g = evidence.get("G", {})
    urls = [u for result in g.get("search", []) for u in result.get("top", [])]
    urls.extend(p["url"] for p in g.get("pdfs", []) if p.get("url"))
    found = {}
    for url in urls:
        site = platform(url)
        path = unquote(urlsplit(url).path)
        if site == "researchgate.net":
            match = re.search(r"/publication/(\d+)_([^/]+)", path, re.I)
            base = "https://www.researchgate.net/publication/"
        elif site == "academia.edu":
            match = re.search(r"/(\d+)/([^/]+)", path)
            base = "https://www.academia.edu/"
        else:
            continue
        if match:
            label = match[2].replace("_", " ").removesuffix(".pdf")
            if similarity(label, title) > .82:
                found.setdefault(base + match[1], label)
    return list(found.items())


async def first_author(access, row):
    key = row["itemKey"]
    slot = access.journal.cache.get(key, {})
    for entry in slot.get("authorships") or []:
        name = (entry.get("author") or {}).get("display_name")
        if name:
            return name
    evidence = access.journal.history[key].get("new_lane_evidence", {}).get("F", {})
    name = evidence.get("first_author") or slot.get("automatic_recovery", {}).get("routes", {}).get("E", {}).get("author")
    if name:
        return name
    if row.get("doi"):
        _, data, _, _ = await access.json("https://api.crossref.org/works/" + row["doi"])
        for person in data.get("message", {}).get("author") or []:
            if person.get("family") or person.get("name"):
                return " ".join(filter(None, (person.get("given"), person.get("family")))) or person["name"]
    return ""


async def author_page(access, row, url, audit):
    record = {"url":logurl(url)}
    audit.setdefault("landings", []).append(record)
    if pdf_link(url):
        return [url], None
    async with access.tabs:
        pg = await access.tab()
        try:
            response = await pg.goto(url, wait_until="domcontentloaded", timeout=15000)
            record["http"] = response.status if response else 0
            txt = (await pg.locator("body").inner_text(timeout=4000))[:2300]
            if record["http"] == 429:
                record["outcome"] = "rate_limited"
                header = response.headers.get("retry-after", "")
                if header:
                    try:
                        until = time.time() + int(header) if header.isdecimal() else parsedate_to_datetime(header).timestamp()
                    except (TypeError, ValueError, OverflowError):
                        until = 0
                    if until > time.time():
                        access.author_rate_limits[platform(url)] = until
                        record["retry_after_time"] = until
                return [], None
            if record["http"] in (401,403) or CHALLENGE.search(txt) or re.search(r"/(?:log-?in|sign-?in)(?:/|$)", urlsplit(pg.url).path):
                record["outcome"] = "access_or_login_required"
                return [], None
            sels = ("a[data-cta*='download' i], button[data-cta*='download' i], [data-download-url], "
                    "a[href*='.pdf' i], a[href*='/download/' i], a[download], meta[name='citation_pdf_url' i]")
            try:
                await pg.locator(sels).first.wait_for(state="attached",timeout=3500)
            except BrowserError:
                pass
            links = await pg.locator(sels).evaluate_all(
                "(aa) => aa.map(a=>a.href || a.content || a.dataset.downloadUrl || a.dataset.href).filter(Boolean)")
            record["outcome"] = "download_link" if links else "no_public_download"
            links = distinct(safe_url(urljoin(pg.url, u)) for u in links if not re.search(r"/(?:login|signup|join|request[_-]full)",u,re.I))
            if links:
                return links, None
            download_label = re.compile(r"\bdownload\s+(?:free\s+PDF|full[- ]text(?:\s+PDF)?|PDF|paper)\s*$", re.I)
            button = pg.get_by_role("button", name=download_label).first
            if not await button.is_visible():
                button = pg.get_by_role("link", name=download_label).first
            record["cta_checked"] = True
            if await button.is_visible():
                try:
                    async with pg.expect_download(timeout=4500) as wait:
                        await button.click(timeout=3000)
                    download = await wait.value
                except BrowserError:
                    dialog = pg.get_by_role("dialog").first
                    prompt = await dialog.inner_text(timeout=1200) if await dialog.is_visible() else ""
                    login = re.search(r"sign up|log in|sign in|continue with (?:google|facebook|apple|email)|create (?:a |an )?account",prompt,re.I)
                    record["outcome"] = "access_or_login_required" if login else "download_action_no_file"
                    return [], None
                if safe_url(download.url):
                    obs = SimpleNamespace(data=None, kind="", error="")
                    await collect_download(download,str(access.journal.stage),obs)
                    if obs.data:
                        proof = {"url":logurl(download.url), "cdp_kind":obs.kind}
                        audit["pdfs"].append(proof)
                        won = access.journal.verified(row,obs.data,download.url,"I","author_copy",proof)
                        return [], won
            return [], None
        except BrowserError as exc:
            record["outcome"] = type(exc).__name__
            return [], None
        finally:
            await pg.close()


async def collect_i(access, row):
    audit = {"pdfs":[], "search_version":2}
    author = await first_author(access,row)
    audit["author"] = author
    if not hasattr(access, "profile_failures"):
        access.profile_failures = Counter()
        access.author_rate_limits = {}
        for record in access.journal.history.values():
            old = record.get("new_lane_evidence", {}).get("I", {})
            stale_sites = {platform(p["url"]) for p in old.get("landings", [])
                           if p.get("outcome") == "no_public_download" and "cta_checked" not in p}
            for scope in old.get("failed_profiles", []):
                if scope.rsplit("@", 1)[-1] not in stale_sites:
                    access.profile_failures[scope] += 1
    if not author:
        audit["outcome"] = "author_unavailable"
        return audit, None
    if all(access.profile_failures[author.casefold()+"@"+s] >= 2 for s in PLATFORMS):
        audit["outcome"] = "two_prior_profile_failures"
        return audit, None
    await access.pace("SERP item",random.uniform(2.05,2.8))
    words = " ".join(re.findall(r"[\w'-]+",row["title"])[:6])
    query = f'(site:researchgate.net OR site:academia.edu) {author} {row["year"]} "{words}"'
    evidence = access.journal.history[row["itemKey"]].get("new_lane_evidence",{})
    previous = evidence.get("I",{})
    prior_landings = previous_search_landings(evidence, row["title"]) if not previous.get("used_g_landings") else []
    indexed = access.journal.author_index.get(row["itemKey"], {})
    extra = [(p["url"], p["label"]) for p in indexed.get("results", []) if article_landing(p["url"])] if not previous.get("used_public_index") else []
    controls = [p for p in previous.get("landings", []) if p.get("outcome") == "no_public_download" and "cta_checked" not in p]
    if previous.get("deferred_landings") or controls:
        audit = copy.deepcopy(previous)
        audit["search_version"] = 2
        queued = audit.pop("deferred_landings", [])
        if controls:
            audit["prior_download_controls"] = controls
            audit["landings"] = [p for p in audit["landings"] if p not in controls]
            retry_sites = {platform(p["url"]) for p in controls}
            audit["failed_profiles"] = [s for s in audit.get("failed_profiles", []) if s.rsplit("@",1)[-1] not in retry_sites]
            queued.extend({"url":p["url"],"label":row["title"]} for p in controls)
        async def stored_results():
            for item in queued:
                yield item["url"], item["label"]
        results = stored_results()
    elif previous.get("search_version") and previous.get("search") and (prior_landings or extra):
        audit = copy.deepcopy(previous)
        results = None
    else:
        results = author_search(access, query, row, audit)
    async def candidates():
        if results is not None:
            async for result in results:
                yield result
        if prior_landings:
            audit["g_publication_pages"] = [u for u, _ in prior_landings]
        audit["used_g_landings"] = True
        if indexed:
            audit["used_public_index"] = True
            audit["supplemental_query"] = indexed["query"]
            audit["indexed_publication_pages"] = [p["url"] for p in indexed.get("results", [])]
        for result in [*prior_landings, *extra]:
            yield result
    seen = {p["url"] for p in audit.get("landings", [])}
    async for url, label in candidates():
        if url in seen:
            continue
        seen.add(url)
        site = platform(url)
        scope = author.casefold() + "@" + site
        if access.profile_failures[scope] >= 2:
            continue
        # Count a failure against the named author's profile only on a matching paper.
        title_terms = set(re.findall(r"\w{4,}",row["title"].casefold()))
        hit_terms = set(re.findall(r"\w{4,}",(label+" "+unquote(url).replace("_"," ")).casefold()))
        if title_terms and len(title_terms & hit_terms) < min(3, len(title_terms)):
            continue
        if access.author_rate_limits.get(site,0) > time.time():
            audit.setdefault("rate_limited_pages", []).append({"url":logurl(url),"until":access.author_rate_limits[site]})
            audit["limited"] = True
            continue
        until = access.retry_at.get(urlsplit(url).hostname,0)
        if until > time.time():
            audit.setdefault("deferred_landings", []).append({"url":logurl(url),"label":label,"after":until})
            continue
        downloads, won = await author_page(access,row,url,audit)
        if won:
            audit["outcome"] = "verified"
            return audit, won
        for download in downloads:
            won = await access.pdf(row, download, "I", audit, "author_copy")
            if won:
                audit["outcome"] = "verified"
                return audit, won
        failed = audit.setdefault("failed_profiles", [])
        if scope not in failed:
            failed.append(scope)
            access.profile_failures[scope] += 1
    audit["outcome"] = ("pending_retry_after" if audit.get("deferred_landings") else
                        "no_public_copy" if audit.get("landings") else
                        "service_retry_after_skip" if audit.get("rate_limited_pages") else "no_article_landing")
    return audit, None
