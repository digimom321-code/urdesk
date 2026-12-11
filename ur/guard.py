import asyncio, time
from collections import defaultdict

from .errors import Deferred

class Guard:
    def __init__(self, rate: float = 0.6, burst: int = 3):
        self.rate = rate
        self.burst = burst
        self._tokens: dict[str, float] = {}
        self._ts: dict[str, float] = {}
        self._open: dict[str, float] = {}
        self._streak: dict[str, int] = defaultdict(int)
        self.asn_pref: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def acquire(self, domain: str):
        until = self._open.get(domain)
        if until:
            if time.monotonic() < until:
                raise Deferred(f"{domain} circuit open")
            self._open.pop(domain, None)
        async with self._lock:
            now = time.monotonic()
            tok = self._tokens.get(domain, float(self.burst))
            prev = self._ts.get(domain, now)
            tok = min(float(self.burst), tok + max(0.0, (now - prev) * self.rate))
            if tok < 1.0:
                wait = (1.0 - tok) / self.rate
                self._tokens[domain], self._ts[domain] = tok, now
            else:
                self._tokens[domain], self._ts[domain] = tok - 1.0, now
                wait = 0.0
        if wait:
            await asyncio.sleep(wait)

    def success(self, domain: str):
        self._streak[domain] = 0

    def failure(self, domain: str):
        self._streak[domain] += 1
        if self._streak[domain] >= 3:
            self._open[domain] = time.monotonic() + 600
            self._streak[domain] = 0

    def remember_asn(self, domain: str, asn: str):
        self.asn_pref[domain] = asn
