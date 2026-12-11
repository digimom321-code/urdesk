import base64, json, os, re, subprocess, time
from pathlib import Path
import httpx

from .detect import page_signals
from .browserpool import Resp


_INJECT_JS = {
    "turnstile": "window.turnstile.getResponse && turnstile.getResponse()",
    "hcaptcha": "window.hcaptcha && hcaptcha.getResponse()",
    "recaptcha-v2": "window.grecaptcha && grecaptcha.getResponse()",
}


class Solver:
    def __init__(self, pool, budget):
        self.pool = pool
        self.budget = budget
        self.provider = os.environ.get("SOLVER_PROVIDER", "")
        self.api_key = os.environ.get("SOLVER_API_KEY", "")

    @property
    def enabled(self) -> bool:
        return bool(self.provider and self.api_key)

    async def solve(self, page, url: str, kind: str, sitekey: str) -> str:
        resp = await self._call_provider(kind, sitekey, url)
        await self.inject(page, kind, resp)
        return resp

    async def _call_provider(self, kind: str, sitekey: str, page_url: str) -> str:
        body = dict(provider=self.provider, key=self.api_key,
                    sitekey=sitekey, pageurl=page_url)
        timeout = httpx.Timeout(120.0)
        async with httpx.AsyncClient(timeout=timeout) as cli:
            if self.provider.lower() == "capsolver":
                r = await cli.post("https://api.capsolver.com/createTask", json=body)
                js = r.json()
                return js.get("solution", {}).get("token", "")
            r = await cli.post("https://api.2captcha.com/in.php", data=body)
            tid = r.text.strip()
            for _ in range(60):
                await httpx.client_sleep(5)
                rr = await cli.post("https://api.2captcha.com/res.php", data={
                    "provider": self.provider, "key": self.api_key, "action": "get", "id": tid})
                if "|" in rr.text:
                    return rr.text.split("|", 1)[1]
                if "CAPCHA_NOT_READY" in rr.text:
                    continue
        return ""

    OCR_CLI = os.environ.get("URDESK_OCR_CLI")

    async def image_captcha(self, page) -> bool:
        if not self.OCR_CLI:
            return False
        try:
            await page.wait_for_timeout(1500)
            src = await page.eval_on_selector_all(
                "img",
                "els => { for (const e of els) { if (e.width >= 100 && e.height >= 30 && e.width <= 400) return e.src; } return ''; }")
            if not src:
                return False
            inp = await page.eval_on_selector_all(
                "input",
                "els => { for (const e of els) { const k = (e.id + ' ' + e.name).toLowerCase(); const vis = e.offsetParent !== null; if (vis && ['text','search','tel'].includes(e.type) && (k.includes('captcha') || k.includes('code'))) return '#' + (e.id || e.name); } for (const e of els) { const k = (e.id + ' ' + e.name).toLowerCase(); if (e.offsetParent !== null && e.type === 'text' && k.includes('captcha')) return '#' + (e.id || e.name); } return ''; }")
            if not inp:
                return False
            if src.startswith("data:"):
                raw = base64.b64decode(src.split(",", 1)[1])
            else:
                raw = await (await page.request.get(src)).body()
            d = Path.home() / ".ur" / "captcha"
            d.mkdir(parents=True, exist_ok=True)
            png = d / f"cap_{int(time.time() * 1000)}.png"
            png.write_bytes(raw)
            r = await __import__("asyncio").to_thread(
                subprocess.run,
                ["node", str(self.OCR_CLI), "ocr", str(png), "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            text = (json.loads(r.stdout).get("text") or "").strip()
            clean = re.sub(r"[^0-9A-Za-z]", "", text)
            if not clean:
                return False
            await page.fill(inp, clean)
            await page.eval_on_selector_all(
                "input[type=submit], button",
                "els => { for (const e of els) { if ((e.value || e.innerText || '').match(/submit|확인|입력/i) || e.type === 'submit') { e.click(); return; } } if (els[0]) els[0].click(); }")
            await page.wait_for_timeout(2500)
            body = await page.eval_on_selector_all("body", "e => e[0] ? e[0].innerText : ''")
            self.cost_usd = getattr(self, "cost_usd", 0.0)
            return bool(re.search(r"correct|success|통과|일치", body, re.I))
        except Exception:
            return False

    async def fetch(self, url: str, proxy=None, domain=""):
        page = await self.pool.page(domain, proxy=proxy)
        try:
            await page.goto(url, wait_until="domcontentloaded")
        except Exception:
            pass
        if await self.image_captcha(page):
            html = await page.content()
            return Resp(url=str(getattr(page, "url", url)), status_code=200,
                        content=html.encode(), headers={})
        sig = page_signals(await page.content())
        kind, sitekey = sig.get("kind"), sig.get("sitekey")
        if sitekey and self.enabled:
            await self.solve(page, url, kind, sitekey)
        html = await page.content()
        self.cost_usd = self.cost_usd if hasattr(self, "cost_usd") else 0.0
        return Resp(url=str(getattr(page, "url", url)), status_code=200,
                    content=html.encode(), headers={})

    async def inject(self, page, kind: str, token: str):
        js = _INJECT_JS.get(kind)
        if js:
            try:
                await page.evaluate(js.replace("getResponse()", f"getResponse('{token}')"))
            except Exception:
                pass
