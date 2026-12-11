import asyncio, os, time, uuid
from pathlib import Path
from urllib.parse import urlparse
from .browserpool import POOL

DL = Path.home() / ".ur" / "downloads"
SESS: dict[str, dict] = {}
MAX_TXT = 8000


def _dom(url: str) -> str:
    return urlparse(url).netloc.replace("www.", "")


async def _txt(page, limit=MAX_TXT) -> str:
    try:
        t = await page.eval_on_selector_all("body", "e => e[0] ? e[0].innerText : ''")
    except Exception:
        t = ""
    return t[:limit]


async def _inputs(page, limit=60):
    try:
        rows = await page.eval_on_selector_all(
            "input, textarea, select",
            "els => els.map(e => [e.tagName.toLowerCase(), e.type || '', e.name || '', e.id || '', e.placeholder || '', e.offsetParent ? 'v' : 'h'])")
    except Exception:
        return []
    return [{"tag": t, "type": ty, "name": n, "id": i, "ph": ph, "visible": v == "v",
             "selector": (f"#{i}" if i else (f"[name='{n}']" if n else f"{t}:visible"))}
            for t, ty, n, i, ph, v in rows[:limit]]


async def _links(page, limit=200):
    try:
        rows = await page.eval_on_selector_all(
            "a", "els => els.map(e => [e.innerText.trim(), e.getAttribute('href')])")
    except Exception:
        return []
    out = []
    for t, h in rows:
        if h and not h.startswith("javascript"):
            out.append({"text": (t or "")[:80], "href": h})
        if len(out) >= limit:
            break
    return out


async def open_session(url: str, headed: bool = False) -> dict:
    dom = _dom(url)
    page = await POOL.page(dom)
    r = await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    await asyncio.sleep(1.5)
    sid = uuid.uuid4().hex[:10]
    SESS[sid] = {"page": page, "dom": dom, "created": time.time()}
    return {"ok": True, "session_id": sid, "url": page.url,
            "status": r.status if r else None,
            "text": await _txt(page, 2000),
            "links": (await _links(page, 40)),
            "inputs": await _inputs(page)}


async def read(session_id: str, limit: int = MAX_TXT) -> dict:
    s = SESS[session_id]
    return {"ok": True, "url": s["page"].url,
            "text": await _txt(s["page"], limit),
            "links": await _links(s["page"], 120),
            "inputs": await _inputs(s["page"])}


async def click(session_id: str, target: str) -> dict:
    p = SESS[session_id]["page"]
    err = ""
    for sel in (target, f"text={target}", f"a:has-text('{target}')", f"button:has-text('{target}')"):
        try:
            await p.click(sel, timeout=5000)
            await asyncio.sleep(1.5)
            return {"ok": True, "url": p.url, "text": await _txt(p, 2500)}
        except Exception as e:
            err = str(e)[:80]
    return {"ok": False, "error": err, "url": p.url}


async def fill(session_id: str, selector: str, value: str) -> dict:
    p = SESS[session_id]["page"]
    await p.fill(selector, value)
    return {"ok": True, "selector": selector}


async def press(session_id: str, key: str) -> dict:
    p = SESS[session_id]["page"]
    await p.keyboard.press(key)
    await asyncio.sleep(1.5)
    return {"ok": True, "url": p.url, "text": await _txt(p, 2500)}


async def shot(session_id: str) -> dict:
    p = SESS[session_id]["page"]
    DL.mkdir(parents=True, exist_ok=True)
    path = DL / f"shot_{session_id}_{int(time.time())}.png"
    await p.screenshot(path=str(path), full_page=False)
    return {"ok": True, "path": str(path)}


async def download(session_id: str, target: str) -> dict:
    p = SESS[session_id]["page"]
    DL.mkdir(parents=True, exist_ok=True)
    async with p.expect_download(timeout=30000) as info:
        if target:
            sel = target
            if not any(c in target for c in (".", "#", "[", ":", ">")):
                sel = f'a:has-text("{target}") >> nth=0'
            try:
                await p.click(sel, timeout=10000)
            except Exception:
                await p.click(f'text={target}', timeout=10000)
        else:
            await p.keyboard.press("Enter")
    d = await info.value
    path = DL / (d.suggested_filename or f"file_{int(time.time())}")
    await d.save_as(str(path))
    return {"ok": True, "path": str(path), "size": path.stat().st_size}


async def close(session_id: str, keep_browser: bool = True) -> dict:
    s = SESS.pop(session_id, None)
    if not s:
        return {"ok": False, "error": "no session"}
    if not keep_browser:
        await POOL.close(s["dom"])
    return {"ok": True}


def listing() -> dict:
    return {"ok": True, "sessions": [
        {"session_id": k, "url": v["page"].url, "age_s": int(time.time() - v["created"])}
        for k, v in SESS.items()]}
