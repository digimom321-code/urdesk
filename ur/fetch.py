import time
import httpx

from .softfail import check as soft_fail
from .tiers import Tier, is_blocked
from .errors import Blocked, Exhausted, BudgetExceeded, Deferred
from .feeds import route as feed_route
from . import reader, archive
from .canon import canonical, domain_of


class Fetcher:
    PAID = {Tier.BROWSER, Tier.SOLVER, Tier.CAPTCHA, Tier.MANUAL}

    def __init__(self, guard, pool, budget, solver=None,
                 proxy_pool=None, metrics=None):
        self.guard = guard
        self.pool = pool
        self.budget = budget
        self.solver = solver
        self.proxy_pool = proxy_pool
        self.metrics = metrics or _NullMetrics()
        self.session = httpx.AsyncClient(timeout=httpx.Timeout(25.0), follow_redirects=True)

    async def _proxy(self, domain: str, tier):
        if tier <= Tier.FEED:
            return None
        if self.proxy_pool:
            return await self.proxy_pool.pick(domain)
        return None

    def _accept(self, url: str, tier, r, proxy=None) -> dict:
        status = int(getattr(r, "status_code", 200) or 200)
        body = getattr(r, "content", b"")
        if isinstance(body, str):
            body = body.encode()
        ct = ""
        hdrs = getattr(r, "headers", {}) or {}
        ct = hdrs.get("content-type", "") if hasattr(hdrs, "get") else (hdrs.get("Content-Type", "") if hasattr(hdrs, "get") else "")
        blocked = is_blocked(status, body, ct)
        sf_reason = ""
        try:
            _hd = " ".join(f"{k}:{v}" for k, v in (hdrs.items() if hasattr(hdrs, 'items') else []))
            if "cf_clearance" in _hd:
                sf_reason = ""
        except Exception:
            pass
        if not blocked:
            try:
                _txt = body.decode("utf-8", "replace") if isinstance(body, (bytes, bytearray)) else str(body)
                _sf, sf_reason = soft_fail(_txt, ct)
                if _sf:
                    blocked = True
            except Exception:
                pass
        if proxy and hasattr(self.budget, "add_bytes"):
            import asyncio
            try:
                asyncio.get_event_loop().run_until_complete(self.budget.add_bytes(len(body)))
            except RuntimeError:
                asyncio.ensure_future(self.budget.add_bytes(len(body)))
        return dict(url=url, tier=int(tier), status=status, content_type=ct, soft_fail=sf_reason,
                    body=body, headers=dict(hdrs) if not isinstance(hdrs, dict) else hdrs,
                    blocked=blocked, proxy=proxy)

    async def get(self, url: str, tier, domain: str) -> dict:
        if tier == Tier.PLAIN:
            r = await self.session.get(url)
            return self._accept(url, tier, r)
        if tier == Tier.IMPERSONATE:
            from curl_cffi import requests as creq
            kw = {}
            proxy = await self._proxy(domain, tier)
            if proxy:
                kw["proxies"] = {"http": proxy, "https": proxy}
            r = creq.get(url, impersonate=random_fingerprint(), timeout=25, **kw)
            class _R:
                status_code = r.status_code
                content = r.content
                headers = dict(r.headers)
            return self._accept(url, tier, _R, proxy)
        if tier == Tier.FEED:
            routed = feed_route(url)
            if not routed:
                raise Blocked(0, "no-feed-route")
            r = await self.session.get(routed[1])
            return self._accept(routed[1], tier, r)
        if tier == Tier.READER:
            got = await reader.fetch(url)
            if not got:
                raise Blocked(0, "reader-fail")
            class _R:
                status_code = got.status_code
                content = got.content.encode()
                headers = dict(got.headers)
            return self._accept(url, tier, _R)
        if tier == Tier.ARCHIVE:
            got = await archive.fetch(url)
            if not got:
                raise Blocked(0, "archive-fail")
            class _R:
                status_code = got.status_code
                content = got.content
                headers = dict(got.headers)
            return self._accept(url, tier, _R)
        if tier == Tier.BROWSER:
            proxy = await self._proxy(domain, tier)
            r = await self.pool.fetch(url, proxy=proxy, domain=domain)
            return self._accept(url, tier, r, proxy)
        if tier == Tier.SOLVER:
            proxy = await self._proxy(domain, tier)
            r = await self.pool.fetch(url, proxy=proxy, domain=domain, captcha=True)
            return self._accept(url, tier, r, proxy)
        if tier == Tier.CAPTCHA:
            if not self.solver:
                raise Blocked(0, "no-solver")
            proxy = await self._proxy(domain, tier)
            r = await self.solver.fetch(url, proxy=proxy, domain=domain)
            if hasattr(self.solver, "cost_usd") and self.solver.cost_usd:
                await self.budget.add_usd(self.solver.cost_usd)
                self.solver.cost_usd = 0.0
            return self._accept(url, tier, r, proxy)
        raise Exhausted(f"tier {tier} unsupported")

    async def escalate(self, url: str, max_tier=Tier.MANUAL) -> dict:
        dom = domain_of(canonical(url))
        await self.guard.acquire(dom)
        last_detail = ""
        last_res = None
        top = min(int(max_tier), int(Tier.CAPTCHA))
        for tier in range(0, top + 1):
            try:
                await self.budget.check(tier in self.PAID)
                res = await self.get(url, Tier(tier), dom)
                last_res = res
                if not res.get("blocked"):
                    self.guard.success(dom)
                    return res
                last_detail = f"blocked:{res['status']}"
                self.metrics.observe(url, tier, res["status"], 0.0, True)
            except (Deferred, BudgetExceeded):
                raise
            except (Blocked, TimeoutError, OSError) as exc:
                last_detail = repr(exc)
                if self.metrics:
                    self.metrics.escalate(url, tier, last_detail)
            except Exception as exc:
                last_detail = repr(exc)
                if self.metrics:
                    self.metrics.escalate(url, tier, last_detail)
        self.guard.failure(dom)
        if last_res is not None:
            return last_res
        raise Exhausted(last_detail or "all tiers exhausted")


def random_fingerprint():
    from .tiers import Tier
    import random
    fps = ["chrome124", "chrome120", "safari17_0", "firefox133"]
    return random.choice(fps)


class _NullMetrics:
    def observe(self, *a, **kw): pass
    def escalate(self, *a, **kw): pass
    def block_rate(self, *a, **kw): return 0.0
    def snapshot(self): return {}
