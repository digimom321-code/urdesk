import asyncio, os, json
from datetime import datetime, timezone

try:
    import redis.asyncio as aioredis
except Exception:
    aioredis = None

from .fetch import Fetcher
from .browserpool import BrowserPool
from .guard import Guard
from .budget import Budget
from .proxy_pool import ProxyPool
from .metrics import Metrics
from .solver import Solver
from .warc import write as warc_write
from .provenance import Provenance, now_iso
from .store_sql import conn as db_conn
from .tiers import Tier

STREAM = "ur:jobs"


class Worker:
    def __init__(self, consumer: str = "worker-1"):
        self.redis = None
        if aioredis is not None:
            url = os.environ.get("REDIS_URL")
            if url:
                try:
                    self.redis = aioredis.from_url(url, decode_responses=True)
                except Exception:
                    self.redis = None
        self.consumer = consumer
        self.guard = Guard()
        self.pool = BrowserPool(self.guard)
        self.budget = Budget("default")
        self.metrics = Metrics()
        self.solver = Solver(self.pool, self.budget)
        self.proxies = ProxyPool()
        self.fetcher = Fetcher(self.guard, self.pool, self.budget,
                               solver=self.solver if self.solver.enabled else None,
                               proxy_pool=self.proxies, metrics=self.metrics)

    async def run_once(self, job: dict) -> dict:
        url = job.get("url", "")
        max_tier = int(job.get("max_tier", Tier.MANUAL))
        try:
            res = await self.fetcher.escalate(url, max_tier=max_tier)
        except Exception as exc:
            return {"ok": False, "error": repr(exc)}
        wr = warc_write(url, res["status"], res["body"], res["content_type"],
                        res["tier"], res.get("proxy"),
                        job_id=job.get("job_id", "default"))
        prov = Provenance(requested_url=url, final_url=res["url"], tier=res["tier"],
                          status=res["status"], sha256=wr["sha256"], warc_path=wr["warc"],
                          parser_version="ur-v1", proxy=res.get("proxy"),
                          fetched_at=now_iso(), tier_reached=res["tier"])
        c = db_conn()
        try:
            c.execute("INSERT OR REPLACE INTO page VALUES (" +
                      ",".join("?" * 18) + ")",
                      (prov.sha256, url, wr["warc"], prov.tier, prov.freshness,
                       prov.requested_url, prov.final_url, prov.status,
                       prov.parser_version, prov.proxy, prov.proxy_asn,
                       prov.published_at, prov.snapshot_at, prov.fetched_at,
                       prov.blocked_by, prov.tier_reached, prov.notes, None))
            c.commit()
        finally:
            c.close()
        return {"ok": True, "sha256": wr["sha256"], "warc": wr["warc"]}

    async def consume_forever(self):
        if not self.redis:
            raise RuntimeError("redis disabled")
        while True:
            msgs = await self.redis.xreadgroup("g1", self.consumer,
                                               {STREAM: ">"}, count=1, block=5000)
            if not msgs:
                continue
            _, items = msgs[0]
            for mid, data in items:
                await self.run_once(data)
                await self.redis.xack(STREAM, "g1", mid)
