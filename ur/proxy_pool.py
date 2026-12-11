import os, itertools, random
from collections import defaultdict
from urllib.parse import urlparse

from .errors import Blocked


class ProxyPool:
    def __init__(self, gateways_env: str | None = None):
        self.gateways = [g.strip() for g in
                         (gateways_env or os.environ.get("PROXY_GATEWAYS", "")).split(",") if g.strip()]
        self.enabled = bool(self.gateways)
        self._sessions: dict[str, str] = {}
        self._fails: dict[str, int] = defaultdict(int)
        self._rot: itertools.count = itertools.count()

    def _pick_gateway(self) -> str | None:
        if not self.gateways:
            return None
        return self.gateways[next(self._rot) % len(self.gateways)]

    def _session(self, domain: str) -> str:
        sess = self._sessions.get(domain)
        if not sess:
            h = hashlib.md5(domain.encode()).hexdigest()[:8]
            sess = f"ur-{h}-{random.randint(1000,9999)}"
            self._sessions[domain] = sess
        return sess

    async def pick(self, domain: str, preferred_asn: str | None = None) -> str | None:
        gw = self._pick_gateway()
        if not gw:
            return None
        sess = self._session(domain)
        return gw.replace("{session}", sess)

    def report(self, domain: str, ok: bool):
        if ok:
            self._fails[domain] = 0
            return
        self._fails[domain] += 1
        if self._fails[domain] >= 3:
            h = hashlib.md5(domain.encode()).hexdigest()[:8]
            self._sessions[domain] = f"ur-{h}-{random.randint(1000,9999)}"
            self._fails[domain] = 0


import hashlib
