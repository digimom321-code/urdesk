import os

class Budget:
    def __init__(self, job_id: str, max_proxy_gb: float = 2.0, max_captcha_usd: float = 1.0):
        self.job_id = job_id
        self.max_proxy_gb = max_proxy_gb
        self.max_captcha_usd = max_captcha_usd
        self._bytes = 0
        self._usd = 0.0
        self._redis = None
        url = os.environ.get("REDIS_URL")
        if url:
            try:
                import redis.asyncio as aioredis
                self._redis = aioredis.from_url(url, decode_responses=True)
            except Exception:
                self._redis = None

    async def add_bytes(self, n: int):
        self._bytes += n
        if self._redis:
            try: await self._redis.incrby(f"ur:budget:{self.job_id}:bytes", n)
            except Exception: pass

    async def add_usd(self, usd: float):
        self._usd += usd
        if self._redis:
            try: await self._redis.incrbyfloat(f"ur:budget:{self.job_id}:usd", usd)
            except Exception: pass

    @property
    def proxy_gb(self) -> float:
        return self._bytes / 1e9

    @property
    def usd(self) -> float:
        return self._usd

    async def check(self, need_paid: bool = False):
        if self.proxy_gb > self.max_proxy_gb or (need_paid and self.usd > self.max_captcha_usd):
            raise BudgetExceeded("budget exceeded")
