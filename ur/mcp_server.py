import asyncio, hashlib, json, os, time
from functools import wraps
from typing import Any, Callable

from mcp.server.mcpserver import MCPServer as FastMCP

from .fetch import Fetcher
from .browserpool import BrowserPool
from .guard import Guard
from .budget import Budget
from .proxy_pool import ProxyPool
from .metrics import Metrics
from .solver import Solver
from .search import fanout
from .warc import replay
from .softfail import check as soft_fail
from . import session
from .tiers import Tier

mcp = FastMCP("unlimited-researcher")

_mem: dict[str, bytes] = {}
_sess: dict[str, dict] = {}

_guard = Guard()
_pool = BrowserPool(_guard)
_budget = Budget("mcp-default")
_proxies = ProxyPool()
_metrics = Metrics()
_solver = Solver(_pool, _budget)
_fetcher = Fetcher(_guard, _pool, _budget,
                   solver=_solver if _solver.enabled else None,
                   proxy_pool=_proxies, metrics=_metrics)


def _safe(fn: Callable) -> Callable:
    @wraps(fn)
    async def inner(*a, **kw):
        try:
            return await fn(*a, **kw)
        except Exception as exc:
            return {"ok": False, "error": repr(exc)}
    return inner


@mcp.tool(name="health")
@_safe
async def health() -> dict:
    return {"ok": True, "service": "ur-mcp"}


@mcp.tool(name="search")
@_safe
async def search(q: str, n: int = 10) -> dict:
    return {"ok": True, "urls": await fanout(q, n)}


@mcp.tool(name="probe")
@_safe
async def probe(url: str, max_tier: int = int(Tier.MANUAL)) -> dict:
    res = await _fetcher.escalate(url, max_tier=Tier(max_tier))
    return {"ok": not res.get("blocked"), "tier": res["tier"],
            "status": res["status"], "content_type": res["content_type"],
            "soft_fail": res.get("soft_fail", "")}


@mcp.tool(name="fetch_page")
@_safe
async def fetch_page(url: str, max_tier: int = int(Tier.MANUAL),
                     mode: str = "compact") -> dict:
    res = await _fetcher.escalate(url, max_tier=Tier(max_tier))
    body = res.get("body", b"")
    if isinstance(body, str):
        body = body.encode()
    sha = hashlib.sha256(body).hexdigest()
    _mem[sha] = body
    sf, why = soft_fail(res.get("body", b"").decode(errors="replace"),
                        res.get("content_type", ""))
    if sf and res.get("tier", 0) < 5:
        try:
            res2 = await _fetcher.escalate(url, max_tier=Tier.BROWSER)
            body = res2.get("body", b"")
            if isinstance(body, str):
                body = body.encode()
            sha = hashlib.sha256(body).hexdigest()
            _mem[sha] = body
            res = res2
        except Exception as exc:
            pass
    needs_human = res.get("tier", 0) >= 5 and res.get("blocked")
    sid = hashlib.sha256(url.encode()).hexdigest()[:16]
    if needs_human:
        _sess[sid] = dict(url=url, ts=time.time())
    return {"ok": not res.get("blocked"), "meta": dict(
        requested=url, final_url=res.get("url", ""), tier=res.get("tier"),
        status=res.get("status"), content_type=res.get("content_type")),
        "sha256": sha,
        "preview": body[:4000].decode(errors="replace"),
        "needs_human": needs_human, "session_id": sid if needs_human else None}


@mcp.tool(name="fetch_many")
@_safe
async def fetch_many(urls: list[str], concurrency: int = 3,
                     deadline_s: float = 45.0) -> dict:
    sem = asyncio.Semaphore(concurrency)
    results: list[dict] = []

    async def one(u: str):
        async with sem:
            try:
                return await fetch_page(url=u)
            except Exception as exc:
                return {"ok": False, "url": u, "error": repr(exc)}

    results = await asyncio.gather(*(one(u) for u in urls))
    return {"ok": True, "results": results}


@mcp.tool(name="replay")
@_safe
async def replay_tool(sha256: str) -> dict:
    data = _mem.get(sha256)
    if data is None:
        return {"ok": False, "error": "sha-not-found"}
    return {"ok": True, "sha256": sha256, "size": len(data),
            "preview": data[:4000].decode(errors="replace")}


@mcp.tool(name="sessions")
@_safe
async def sessions() -> dict:
    return {"ok": True, "sessions": list(_sess.keys())}


@mcp.tool(name="resume")
@_safe
async def resume(session_id: str) -> dict:
    s = _sess.get(session_id)
    if not s:
        return {"ok": False, "error": "no-session"}
    s["ts"] = time.time()
    return {"ok": True, "session_id": session_id, "info": s}


@mcp.tool(name="abort")
@_safe
async def abort(session_id: str) -> dict:
    _sess.pop(session_id, None)
    return {"ok": True, "session_id": session_id, "removed": True}


@mcp.tool(name="budget")
@_safe
async def budget() -> dict:
    return {"ok": True, "proxy_gb": _budget.proxy_gb, "usd": _budget.usd}


@mcp.tool(name="browser_open")
@_safe
async def browser_open(url: str) -> dict:
    return await session.open_session(url)


@mcp.tool(name="browser_read")
@_safe
async def browser_read(session_id: str, limit: int = 8000) -> dict:
    return await session.read(session_id, limit)


@mcp.tool(name="browser_click")
@_safe
async def browser_click(session_id: str, target: str) -> dict:
    return await session.click(session_id, target)


@mcp.tool(name="browser_fill")
@_safe
async def browser_fill(session_id: str, selector: str, value: str) -> dict:
    return await session.fill(session_id, selector, value)


@mcp.tool(name="browser_press")
@_safe
async def browser_press(session_id: str, key: str) -> dict:
    return await session.press(session_id, key)


@mcp.tool(name="browser_screenshot")
@_safe
async def browser_screenshot(session_id: str) -> dict:
    return await session.shot(session_id)


@mcp.tool(name="browser_download")
@_safe
async def browser_download(session_id: str, target: str = "") -> dict:
    return await session.download(session_id, target)


@mcp.tool(name="browser_close")
@_safe
async def browser_close(session_id: str) -> dict:
    return await session.close(session_id)


@mcp.tool(name="browser_sessions")
@_safe
async def browser_sessions() -> dict:
    return session.listing()


if __name__ == "__main__":
    mcp.run()
