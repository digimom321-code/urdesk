import argparse, asyncio, json, os, uuid

from .fetch import Fetcher
from .browserpool import BrowserPool
from .guard import Guard
from .budget import Budget
from .proxy_pool import ProxyPool
from .metrics import Metrics
from .solver import Solver
from .search import fanout
from .warc import write as warc_write
from .tiers import Tier


async def _run(args) -> dict:
    guard = Guard()
    pool = BrowserPool(guard)
    budget = Budget(uuid.uuid4().hex,
                    max_proxy_gb=args.max_proxy_gb,
                    max_captcha_usd=args.max_captcha_usd)
    proxies = ProxyPool()
    metrics = Metrics()
    solver = Solver(pool, budget)
    fetcher = Fetcher(guard, pool, budget,
                      solver=solver if solver.enabled else None,
                      proxy_pool=proxies, metrics=metrics)
    urls = args.urls
    if not urls and args.query:
        urls = await fanout(args.query, args.limit or 5)
    if not urls:
        urls = []
    out = []
    for u in urls:
        entry = {"url": u}
        try:
            res = await fetcher.escalate(u, max_tier=Tier(args.max_tier))
            wr = warc_write(u, res["status"], res["body"], res["content_type"],
                            res["tier"], res.get("proxy"), job_id="cli")
            entry.update(ok=True, sha256=wr["sha256"], warc=wr["warc"],
                         status=res["status"], tier=res["tier"],
                         content_type=res["content_type"],
                         preview=res["body"][:400].decode(errors="replace"))
        except Exception as exc:
            entry.update(ok=False, error=repr(exc))
        out.append(entry)
    return {"query": args.query, "urls": out}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ur")
    ap.add_argument("urls", nargs="*", help="explicit urls to crawl")
    ap.add_argument("-q", "--query", default="")
    ap.add_argument("-l", "--limit", type=int, default=10)
    ap.add_argument("-t", "--max-tier", type=int, default=int(Tier.MANUAL))
    ap.add_argument("--max-proxy-gb", type=float, default=2.0)
    ap.add_argument("--max-captcha-usd", type=float, default=1.0)
    args = ap.parse_args(argv)
    out = asyncio.run(_run(args))
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
