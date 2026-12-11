import asyncio, os, re
from urllib.parse import unquote

CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
             "AppleWebKit/537.36 (KHTML, like Gecko) "
             "Chrome/131.0.0.0 Safari/537.36")
import httpx
from bs4 import BeautifulSoup
from xml.etree import ElementTree

from .canon import canonical


async def _searx(q: str, cli: httpx.AsyncClient) -> list:
    base = os.environ.get("SEARX_BASE", "")
    if not base:
        return []
    try:
        r = await cli.get(base.rstrip("/") + "/search", params={"q": q, "format": "json"})
        if r.status_code != 200:
            return []
        js = r.json()
        return [it.get("url") for it in js.get("results", []) if it.get("url")]
    except Exception:
        return []


async def _bing_rss(q: str, cli: httpx.AsyncClient) -> list:
    try:
        r = await cli.get("https://www.bing.com/search", params={"q": q, "format": "rss"},
                          headers={"User-Agent": CHROME_UA})
        if r.status_code != 200:
            return []
        root = ElementTree.fromstring(r.content)
        items = root.findall(".//item")
        out = []
        for it in items:
            lnk = it.find("link")
            if lnk is not None and (lnk.text or "").strip():
                out.append(lnk.text.strip())
        return out
    except Exception:
        return []


async def _ddg_html(q: str, cli: httpx.AsyncClient) -> list:
    try:
        r = await cli.get("https://html.duckduckgo.com/html/", params={"q": q},
                          headers={"User-Agent": CHROME_UA})
        if r.status_code != 200:
            return []
        soup = BeautifulSoup(r.text, "html.parser")
        out = []
        for a in soup.select("a.result__a"):
            href = a.get("href") or ""
            if href.startswith("//duckduckgo.com/l/?uddg=") or "uddg=" in href:
                qs = href.split("uddg=", 1)[1]
                href = re.split("&amp;|&", qs)[0]
                href = unquote(href)
            if href.startswith("//"):
                href = "https:" + href
            if href.startswith("http"):
                out.append(href)
        return out
    except Exception:
        return []


async def _hn_algolia(q: str, cli: httpx.AsyncClient) -> list:
    try:
        r = await cli.get("https://hn.algolia.com/api/v1/search", params={"query": q,
                                                                         "hitsPerPage": 20})
        if r.status_code != 200:
            return []
        return [h.get("url") for h in r.json().get("hits", []) if h.get("url")]
    except Exception:
        return []


async def fanout(q: str, n: int = 10) -> list:
    seen: set = set()
    results: list = []
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
            lists = await asyncio.gather(
                _ddg_html(q, cli), _bing_rss(q, cli),
                _searx(q, cli), _hn_algolia(q, cli),
                return_exceptions=True)
    except Exception:
        lists = []
    valid_lists = [lst for lst in lists if isinstance(lst, list)]
    idx = 0
    while len(results) < max(1, n) and any(idx < len(l) for l in valid_lists):
        for lst in valid_lists:
            if idx >= len(lst):
                continue
            u = lst[idx]
            if not isinstance(u, str) or not u.startswith("http"):
                continue
            c = canonical(u)
            if c in seen:
                continue
            seen.add(c)
            results.append(u)
            if len(results) >= max(1, n):
                break
        idx += 1
    return results
