"""LBOX 수집기.

  index    공개 목록 수집 (로그인 불필요)
  zotero   Zotero 항목 JSON 내보내기 (수집 규칙 적용)
  discover 로그인 세션으로 본문 API 탐색
"""
from __future__ import annotations

import json
import re
import sys

from curl_cffi import requests as creq

from ..tiers import is_blocked

BASE = "https://lbox.kr/book/list"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
COLLECTION = "주석·실무서"

FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,(".*?")\]\)', re.S)

CHO = "g kk n d tt r m b pp s ss  ng j jj ch k t p h".split()
JUNG = "a ae ya yae eo e yeo ye o wa wae oe yo u weo we wi yu eu yi i".split()
JONG = "_ g kk gs n nj nh d l lg lm lb ls lt lp lh m b bs s ss ng j ch k t p h".split()


def romanize(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if 0xAC00 <= o <= 0xD7A3:
            i = o - 0xAC00
            out.append(CHO[i // 588] + JUNG[(i % 588) // 28] + JONG[i % 28].strip("_"))
        elif ch.isalnum() and o < 128:
            out.append(ch.lower())
    return re.sub(r"[^a-z0-9]", "", "".join(out))


def _unescape(html: str) -> str:
    parts = []
    for m in FLIGHT.finditer(html):
        try:
            parts.append(json.loads(m.group(1)))
        except Exception:
            continue
    return "".join(parts)


def _payload(blob: str) -> dict | None:
    i = blob.find("5b:{")
    if i < 0:
        return None
    start = blob.find("{", i)
    depth, j = start, start
    depth = 0
    while j < len(blob):
        c = blob[j]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(blob[start:j + 1])
                except Exception:
                    return None
        j += 1
    return None


def fetch_index() -> list[dict]:
    r = creq.get(BASE, impersonate="chrome", timeout=40,
                 headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9"})
    if is_blocked(r.status_code, r.content, r.headers.get("content-type", "")):
        raise RuntimeError(f"blocked {r.status_code}")
    data = _payload(_unescape(r.text))
    if not data:
        raise RuntimeError("payload not found")

    out = []
    for group in data.get("list", []):
        for s in group.get("scholars", []):
            out.append({
                "id": s["id"],
                "title": s["name"],
                "doc_type": s["type"],
                "lbox_only": s.get("lboxOnly", False),
                "authors": s.get("authors", []),
                "publisher": s.get("publisherName", ""),
                "published": s.get("publishedDate", ""),
                "edition": s.get("edition") or "",
                "category": group.get("categoryName", ""),
                "volumes": [v["name"] for v in s.get("volumes", [])],
                "url": f"https://lbox.kr/book/{s['id']}",
            })
    return out


def _keys(records: list[dict]) -> dict[int, str]:
    seen: dict[str, int] = {}
    out: dict[int, str] = {}
    for r in records:
        stem = (romanize(r["authors"][0]) if r["authors"] else "anon")
        stem += r["published"][:4] if r["published"] else "nd"
        n = seen.get(stem, 0)
        seen[stem] = n + 1
        out[r["id"]] = stem + chr(ord("a") + n)
    return out


def _note(r: dict) -> str:
    bits = ["LBOX 수집 기준 서지."]
    if r["published"]:
        bits.append(f"발행일은 LBOX 게시일({r['published']}).")
    if r["lbox_only"]:
        bits.append("LBOX Only — 구독 계정 필요.")
    if r["volumes"]:
        bits.append("권: " + " / ".join(r["volumes"]))
    bits.append(f"수집 {r['_collected']}.")
    return " ".join(bits)


def to_zotero(records: list[dict], collected_at: str) -> list[dict]:
    keys = _keys(records)
    items = []
    for r in records:
        r["_collected"] = collected_at
        items.append({
            "itemType": "book",
            "title": r["title"],
            "creators": [{"creatorType": "author", "firstName": "",
                          "lastName": a} for a in r["authors"]],
            "publisher": r["publisher"],
            "date": r["published"],
            "language": "ko",
            "libraryCatalog": "LBOX",
            "url": r["url"],
            "edition": r["edition"],
            "numVolumes": str(len(r["volumes"])) if r["volumes"] else "",
            "extra": f"Citation Key: {keys[r['id']]}",
            "tags": [{"tag": "실무서" if r["doc_type"] == "PRACTICAL" else "주석서"}],
            "collections": [COLLECTION],
            "notes": [{"note": _note(r)}],
        })
    return items


def to_ris(records: list[dict]) -> str:
    keys = _keys(records)
    lines = []
    for r in records:
        lines += ["TY  - BOOK", f"TI  - {r['title']}"]
        lines += [f"AU  - {a}" for a in r["authors"]]
        if r["publisher"]:
            lines.append(f"PB  - {r['publisher']}")
        if r["published"]:
            lines += [f"PY  - {r['published'][:4]}", f"DA  - {r['published']}"]
        if r["edition"]:
            lines.append(f"ET  - {r['edition']}")
        lines += [f"UR  - {r['url']}", "LA  - ko",
                  "DB  - LBOX", f"ID  - {keys[r['id']]}",
                  f"N1  - 분류: {r['category']}", "ER  - ", ""]
    return "\n".join(lines)


async def discover(book_url: str, seconds: int = 60) -> None:
    """로그인 세션으로 책을 열어 내부 요청을 기록한다."""
    import asyncio

    from ..browserpool import POOL

    page = await POOL.page("lbox.kr")
    log = []
    skip = re.compile(r"\.(js|css|woff2?|png|jpe?g|svg|webp|ico)(\?|$)", re.I)

    async def on_resp(resp):
        req = resp.request
        if req.resource_type not in ("xhr", "fetch") or skip.search(resp.url):
            return
        try:
            body = await resp.text()
        except Exception:
            body = ""
        log.append({"url": resp.url, "method": req.method, "status": resp.status,
                    "len": len(body), "post": (req.post_data or "")[:600],
                    "sample": body[:600]})
        print(f"[{resp.status}] {req.method} {resp.url} ({len(body)}b)")

    page.on("response", lambda r: asyncio.create_task(on_resp(r)))

    await page.goto("https://lbox.kr/sign-in", wait_until="domcontentloaded")
    print(">>> 로그인 안 되어 있으면 창에서 로그인하세요.")
    for _ in range(180):
        await asyncio.sleep(1)
        if "sign-in" not in page.url:
            break
    await asyncio.sleep(2)
    await page.goto(book_url, wait_until="domcontentloaded")
    await asyncio.sleep(6)
    print(f">>> 스크롤하고 목차를 클릭하세요. {seconds}초 뒤 저장합니다.")
    await asyncio.sleep(seconds)

    open("lbox_api_log.json", "w", encoding="utf-8").write(
        json.dumps(log, ensure_ascii=False, indent=2))
    print(f">>> lbox_api_log.json ({len(log)}건)")


def main(argv: list[str]) -> int:
    import argparse
    import datetime as dt

    ap = argparse.ArgumentParser(prog="lbox")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index")
    p_idx.add_argument("--out", default="lbox_index.json")

    p_z = sub.add_parser("zotero")
    p_z.add_argument("--in", dest="src", default="lbox_index.json")
    p_z.add_argument("--out", default="lbox_zotero.json")
    p_z.add_argument("--ris", default=None)
    p_z.add_argument("--skip-existing", default=None)

    p_d = sub.add_parser("discover")
    p_d.add_argument("url")
    p_d.add_argument("--seconds", type=int, default=60)

    a = ap.parse_args(argv)

    if a.cmd == "discover":
        import asyncio
        asyncio.run(discover(a.url, a.seconds))
        return 0

    if a.cmd == "index":
        recs = fetch_index()
        json.dump(recs, open(a.out, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        print(f"{len(recs)}건 → {a.out} (LBOX Only {sum(r['lbox_only'] for r in recs)}건)")
        return 0

    recs = json.load(open(a.src, encoding="utf-8"))
    if a.skip_existing:
        have = {l.strip() for l in open(a.skip_existing, encoding="utf-8") if l.strip()}
        before = len(recs)
        recs = [r for r in recs if r["url"] not in have]
        print(f"기존 {before - len(recs)}건 제외")

    stamp = dt.date.today().isoformat()
    json.dump(to_zotero(recs, stamp), open(a.out, "w", encoding="utf-8"),
              ensure_ascii=False, indent=2)
    print(f"Zotero 항목 {len(recs)}건 → {a.out}")
    if a.ris:
        open(a.ris, "w", encoding="utf-8").write(to_ris(recs))
        print(f"RIS → {a.ris}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))