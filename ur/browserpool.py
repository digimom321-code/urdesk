import asyncio, random, os
from pathlib import Path
from urllib.parse import urlparse

try:
    from camoufox.sync_api import Camoufox as SyncCamoufox
except Exception:
    SyncCamoufox = None

try:
    from camoufox.async_api import AsyncCamoufox
except Exception:
    AsyncCamoufox = None


class Resp:
    def __init__(self, url="", status_code=200, content=b"", headers=None):
        self.url = url
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}


class BrowserPool:
    def __init__(self, guard):
        self.guard = guard
        conc = int(os.environ.get("BROWSER_CONCURRENCY", "3") or 3)
        self.sem = asyncio.Semaphore(conc)
        self._ctxs: dict[str, object] = {}
        self._pages: dict[str, object] = {}
        self.last_page = None

    async def _ctx(self, domain, proxy=None):
        if domain in self._ctxs:
            return self._ctxs[domain]
        ua_os = random.choice(["windows", "macos"])
        uddir = Path.home() / ".ur" / "profiles" / domain
        uddir.mkdir(parents=True, exist_ok=True)
        for _lk in ("lock", "parent.lock", ".parentlock"):
            _f = uddir / _lk
            if _f.exists():
                try:
                    _f.unlink()
                except Exception:
                    pass
        kwargs = dict(headless=True, humanize=True, os=ua_os, locale="ko-KR",
                      geoip=bool(proxy), persistent_context=True,
                      user_data_dir=str(uddir),
                      ignore_https_errors=os.environ.get("IGNORE_HTTPS", "1") == "1")
        if proxy:
            kwargs["proxy"] = proxy
        ctx_cm = AsyncCamoufox(**kwargs)
        br = await ctx_cm.__aenter__()
        self._ctxs[domain] = (ctx_cm, br)
        return self._ctxs[domain]

    async def _ensure_page(self, domain):
        cm_br = await self._ctx(domain)
        br = cm_br[1]
        key = domain
        if key in self._pages:
            return self._pages[key]
        page = await br.new_page()
        self._pages[key] = page
        return page

    async def fetch(self, url, proxy=None, domain="", captcha=False):
        if not domain:
            domain = urlparse(url).netloc.replace("www.", "")
        page = await self._ensure_page(domain)
        async with self.sem:
            await page.goto(url, wait_until="domcontentloaded")
            try:
                await page.wait_for_load_state("networkidle")
            except Exception:
                pass
            if captcha:
                solver_kwargs = {"page": page, "url": url}
                solver = getattr(self, "_solver", None)
                if solver:
                    await solver.solve(**solver_kwargs)
            html = await page.content()
            self.last_page = page
        return Resp(url=str(page.url), status_code=200, content=html.encode(), headers={})

    async def page(self, domain, proxy=None):
        return await self._ensure_page(domain)

    async def close(self, domain):
        page = self._pages.pop(domain, None)
        if page is not None:
            try:
                await page.close()
            except Exception:
                pass
        item = self._ctxs.pop(domain, None)
        if item is not None:
            cm, br = item
            try:
                await br.close()
            except Exception:
                pass
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                pass

    async def close_all(self):
        for d in list(self._ctxs.keys()):
            await self.close(d)

    async def snapshot(self, domain):
        cm_br = await self._ctx(domain)
        br = cm_br[1]
        if hasattr(br, "storage_state"):
            try:
                path = Path.home() / ".ur" / "snapshots" / f"{domain}.json"
                path.parent.mkdir(parents=True, exist_ok=True)
                await br.storage_state(path=str(path))
            except Exception:
                pass


class _NullGuard:
    async def acquire(self, domain):
        return None

    def success(self, domain):
        pass

    def failure(self, domain):
        pass


POOL = BrowserPool(_NullGuard())
