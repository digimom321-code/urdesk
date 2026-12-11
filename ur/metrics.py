import asyncio
import httpx

from .tiers import Tier


class Metrics:
    def __init__(self):
        self.obs: list[dict] = []
        self.esc: list[dict] = []

    def observe(self, url: str, tier, status, dt: float, blocked: bool):
        self.obs.append(dict(url=url, tier=int(tier), status=status,
                             dt=round(dt, 3), blocked=blocked))

    def escalate(self, url: str, tier, detail: str):
        self.esc.append(dict(url=url, tier=int(tier), detail=detail))

    def block_rate(self, domain: str) -> float:
        n = sum(1 for o in self.obs if domain in o.get("url", ""))
        if not n:
            return 0.0
        return sum(1 for o in self.obs if o.get("blocked") and domain in o.get("url", "")) / n

    def snapshot(self) -> dict:
        return {"observations": list(self.obs), "escalations": list(self.esc)}
