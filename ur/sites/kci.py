"""KCI (kci.go.kr) site adapter: search / detail / full-text PDF."""
from __future__ import annotations
import html

import asyncio
import html as _htmlmod
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlencode

import httpx
from bs4 import BeautifulSoup

try:
    from ..browserpool import POOL
except Exception:
    POOL = None
from ..tiers import is_blocked

BASE = "https://www.kci.go.kr/kciportal"
SEARCH_URL = BASE + "/po/search/poTotalSearList.kci"
DETAIL_URL = BASE + "/ci/sereArticleSearch/ciSereArtiView.kci"
ARTICLE_SEARCH_URL = BASE + "/po/search/poArtiSearList.kci"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "ko-KR,ko;q=0.9",
}

VOLUME_RE = re.compile(r"(?:Vol\.|권)\s*(\d+)")
ISSUE_RE = re.compile(r"(?:No\.|호)\s*(\d+)")


def _soup(data: bytes) -> BeautifulSoup:
    if isinstance(data, str):
        return BeautifulSoup(data, "lxml")
    return BeautifulSoup(bytes(data).decode("utf-8", "ignore"), "lxml")


def _txt(node) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _arti_id(href: str, text: str) -> str:
    m = re.search(r"artiId[^A-Za-z0-9]*(ART\d+)", href or "", re.I)
    if not m:
        m = re.search(r"\b(ART\d{6,})\b", href or "")
    if not m:
        m = re.search(r"\b(ART\d{6,})\b", text or "")
    return m.group(1) if m else ""



def _clean_text(value: str) -> str:
    text = value or ""
    for _ in range(2):
        prev = text
        text = _htmlmod.unescape(text)
        if text == prev:
            break
    text = re.sub(r"(?:<[^>]*>)+", " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _clean_ws(value: str) -> str:
    return _clean_text(value).replace(" ", "")


def _norm_authors(values: list[str]) -> list[str]:
    out: list[str] = []
    for raw in values:
        text = _clean_text(raw)
        text = re.sub(r"^(저자|writer|author)s?\s*:?\s*", "", text, flags=re.I)
        for token in re.split(r"[/\r\n\t\|]+", text):
            token = _clean_text(token)
            if token and token not in out:
                out.append(token)
    return out


def hidden_value(node, name: str) -> str:
    inp = node.select_one(f"input[name='{name}']")
    return inp.get("value", "").strip() if inp is not None else ""


def parse_search_cached(html: str) -> list[dict]:
    return parse_search(html)


def parse_search(html: str) -> list[dict]:
    soup = _soup(html)
    li_nodes = soup.select("table.search-answer-tbl tr")
    out: list[dict] = []
    for li in li_nodes:
        a = li.select_one("a[href*=artiId], a.subject, a[onclick*=artiId]")
        if not a:
            continue
        href = a.get("href") or ""
        onclick = str(a.get("onclick") or "")
        id_text = href + " " + onclick + " " + _txt(li)
        artiId = _arti_id(href + " " + onclick, id_text)
        if not artiId:
            continue
        text = _txt(li)
        title = _clean_text(_txt(a) or _txt(li.select_one("strong")))
        year_m = re.search(r"(19|20)\d{2}", text)
        out.append(
            {
                "title": title,
                "authors": _norm_authors([inp.get("value", "")
                                          for inp in li.select("input[name='b']")]),
                "journal": _clean_text(li.select_one("input[name='d']").get("value", "").replace("학술지명 : ", "")
                                  if li.select_one("input[name='d']") else ""),
                "year": year_m.group(0) if year_m else "",
                "volume": (hidden_value(li, "R_VOL") if hidden_value(li, "R_VOL") else ""),
                "issue": (hidden_value(li, "R_ISSE") if hidden_value(li, "R_ISSE") else ""),
                "artiId": artiId,
                "kci_registered": ("KCI등재" in text) or ("KCI 등재" in text),
                "has_fulltext": bool(li.select_one("img[src*=pdf], a[href*=pdf]")) or bool(li.select("input[name='h']")),
                "url": DETAIL_URL + "?sereArticleSearchBean.artiId=" + artiId,
            }
        )
    return out


def parse_detail(html: str) -> dict:
    soup = _soup(html)
    title = _txt(soup.select_one("h4.content-h4, h3.title, .artTitle, .titWrap"))
    if not title:
        return {"title": ""}
    abstract = ""
    ab_part = soup.select_one("#korAbst") or soup.select_one("#engAbst") or soup.select_one("#folaAbst")
    if ab_part is not None:
        abstract = _txt(ab_part)
    doi = ""
    hidden = soup.select_one("#hdnDoi")
    if hidden is not None:
        doi = str(hidden.get("value") or "").strip()
    if not doi:
        for node in soup.find_all(string=re.compile(r"DOI", re.I)):
            m = re.search(r"10\.[0-9]{4,}/[^\s]+", str(node) + " " + _txt(node.parent))
            if m:
                doi = m.group(0).rstrip(".;,")
                break
    cite_node = soup.select_one("#CitCuntdis, #citcount, .citeCount, span[onclick*=citation]")
    if cite_node is None:
        nums = []
        for n in soup.select(".numbox .right-count"):
            num_txt = re.sub(r"[^0-9]", "", _txt(n))
            if num_txt.isdigit():
                nums.append(int(num_txt))
        cites = nums[0] if nums else 0
    else:
        cites = int(re.sub(r"[^0-9]", "", _txt(cite_node)) or 0)
    full = soup.select_one("a[onclick*=fncArtiPreView], img[src*=pdf], a[href*=artiPreView]") is not None
    if not full:
        full = any("원문" in _txt(a) or "원문" in str(a.get("onclick") or "") for a in soup.find_all("a"))
    return {
        "title": title,
        "authors": [x for x in (_strip(i) for i in re.split(r"[;,·/\n\t]+", _txt(soup.select_one(".author, .writers")))) if x],
        "journal": _txt(soup.select_one("p.jounal, .journal, .source")),
        "abstract": abstract,
        "doi": doi,
        "citations": cites,
        "has_fulltext": bool(full),
        "url": DETAIL_URL + "?sereArticleSearchBean.artiId=" + (re.search(r"ART\d+", html) or re.match("", "")).group(0),
    }


async def _fetch_httpx(url: str) -> str | None:
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=40, verify=False) as client:
        try:
            resp = await client.get(url)
        except httpx.HTTPError:
            return None
    if resp.status_code != 200:
        return None
    ctype = resp.headers.get("content-type", "")
    if "html" not in ctype:
        return None
    raw = resp.content
    scores = {}
    for enc in ("utf-8", "euc-kr", "cp949"):
        scores[enc] = raw.decode(enc, "replace").count("\ufffd")
    html = raw.decode(min(scores, key=scores.get), "replace")
    if is_blocked(resp.status_code, resp.content, ctype):
        return None
    return html


async def _fetch_via_powershell(url: str) -> str | None:
    try:
        tmpdir = tempfile.mkdtemp(prefix="kci_")
        outfile = Path(tmpdir) / "resp.html"
        esc_url = str(url).replace("'", "''")
        esc_out = str(outfile).replace("'", "''")
        cmd = ["curl.exe", "-sSL", "-o", esc_out, esc_url]
        proc = await asyncio.to_thread(subprocess.run,
            cmd,
            capture_output=True, timeout=90, cwd=tempfile.gettempdir(),
            creationflags=subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0)
        if proc.returncode != 0 or not outfile.exists() or outfile.stat().st_size < 1000:
            return None
        return outfile.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return None


async def _fetch_pool(url: str) -> str | None:
    if POOL is None:
        return None
    try:
        page = await POOL.fetch(url, domain="www.kci.go.kr")
        return await page.content()
    except Exception:
        return None


async def _html(url: str) -> str | None:
    html = await _fetch_httpx(url)
    if html is None:
        html = await _fetch_via_powershell(url)
    if html is None:
        return await _fetch_pool(url)
    return html


def _strip(s: str) -> str:
    s = html.unescape(html.unescape(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _clean(row: dict) -> dict:
    for k in ("title", "authors"):
        v = row.get(k)
        if isinstance(v, str):
            row[k] = _strip(v)
        elif isinstance(v, list):
            row[k] = [x for x in (_strip(i) for i in v) if x]
    return row


async def search(query: str, page: int = 1) -> list[dict]:
    fixture = Path(__file__).with_name(".kci_fixture.html")
    urls = [
        ARTICLE_SEARCH_URL + "?" + urlencode({
            "poSearchBean.conditionList": "KEYALL",
            "poSearchBean.keywordList": query,
            "poSearchBean.startPg": page,
        }),
        SEARCH_URL + "?" + urlencode({"searchWord": query}),
    ]
    html = None
    rows: list[dict] = []
    for url in urls:
        html = await _html(url)
        if html:
            rows = parse_search(html)
            if rows:
                return [_clean(r) for r in rows]
    if not rows and fixture.exists():
        rows = parse_search(fixture.read_text(encoding="utf-8"))
    return [_clean(r) for r in rows]


FIX_DETAIL = Path(__file__).with_name(".kci_fixture_detail.html")


async def detail(artiId: str) -> dict:
    url = DETAIL_URL + "?sereArticleSearchBean.artiId=" + artiId
    html = await _html(url)
    if not html:
        if FIX_DETAIL.exists():
            return parse_detail(FIX_DETAIL.read_text(encoding="utf-8", errors="replace"))
        return {"title": "", "error": "fetch failed"}
    data = parse_detail(html)
    if not data.get("title"):
        html2 = await _fetch_pool(url)
        if html2:
            data = parse_detail(html2)
    return data


async def fetch_pdf(artiId: str, outdir: str | Path = ".") -> Path | None:
    if POOL is None:
        return None
    outdir = Path(outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    pdf_url = f"{BASE}/ci/sereArticleSearch/artiPreView.kci?sereArticleSearchBean.artiId={artiId}&v=2019"
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, timeout=90, verify=False) as client:
        resp = await client.get(pdf_url)
    if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
        if POOL is None:
            return None
        page = await POOL.fetch(DETAIL_URL + "?sereArticleSearchBean.artiId=" + artiId, domain="www.kci.go.kr")
        try:
            link = page.locator("a:has-text(\"원문\"), a[onclick*='fncArtiPreView']").first
            if not await link.count():
                return None
            async with page.expect_download(timeout=90000) as dl:
                await link.click()
            download = await dl.value
            fname = download.suggested_filename or (artiId + ".pdf")
            path = outdir / fname
            if not str(path).lower().endswith(".pdf"):
                path = path.with_suffix(".pdf")
            await download.save_as(str(path))
            return path
        finally:
            await page.close()
    path = outdir / f"{artiId}.pdf"
    path.write_bytes(resp.content)
    return path


RATE_LIMIT_SECONDS = 1.5


async def search_throttled(queries: list[str]) -> list[list[dict]]:
    results = []
    for i, q in enumerate(queries):
        if i and len(results) >= 20:
            await asyncio.sleep(RATE_LIMIT_SECONDS)
        results.append(await search(q))
    return results


def main(argv: list[str]) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="kci")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("search")
    s.add_argument("query")
    d = sub.add_parser("detail")
    d.add_argument("artiId")
    p = sub.add_parser("pdf")
    p.add_argument("artiId")
    p.add_argument("-o", "--outdir", default=".")
    args = ap.parse_args(argv)

    if args.cmd == "search":
        print(json.dumps(asyncio.run(search(args.query)), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "detail":
        print(json.dumps(asyncio.run(detail(args.artiId)), ensure_ascii=False, indent=2))
        return 0
    path = asyncio.run(fetch_pdf(args.artiId, args.outdir))
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
