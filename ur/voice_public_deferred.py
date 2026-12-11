"""Finish queued CDP PDF checks when the server's Retry-After time has elapsed."""

import asyncio
import copy
import time
from datetime import datetime
from urllib.parse import urlsplit

import aiohttp
from playwright.async_api import async_playwright

from . import voice as v
from .voice_public import Access, HELD, Journal, deferred_pdfs, run_lane
from .voice_public_search import collect_g, collect_i, preprint_url
from .voice_public_preprint import repair_index


async def finish(cfg):
    journal = Journal(cfg)
    retry_search = set()
    for row in journal.targets:
        old = journal.history[row["itemKey"]]
        ev = old.get("new_lane_evidence",{}).get("G",{})
        if (old["status"] not in HELD and ev and not ev.get("settled_serp") and not ev.get("pdfs")
                and any(s["engine"]=="Bing" and s["outcome"]=="no_results" for s in ev.get("search",[]))):
            retry_search.add(row["itemKey"])
    if retry_search:
        await run_lane(cfg,"G",collect_g,selected_keys=retry_search)
    await repair_index(cfg)
    journal = Journal(cfg)
    due = [(row, deferred_pdfs(journal.history[row["itemKey"]])) for row in journal.targets
           if journal.history[row["itemKey"]]["status"] not in HELD]
    due = [(r,p) for r,p in due if p]
    print(f"G deferred CDP eligible={len(due)}", flush=True)
    if not due:
        return
    due.sort(key=lambda item:min(p["cdp_after"] for p in item[1]))
    deadline = min(p["cdp_after"] for _,events in due for p in events)
    print("G CDP retry after",datetime.fromtimestamp(deadline).astimezone().isoformat(timespec="seconds"), flush=True)
    if deadline - time.time() > 120:
        # Ready records can finish author search while the rate-limited records wait for their G check.
        await run_lane(cfg, "I", collect_i)
        journal = Journal(cfg)
    async with async_playwright() as pw, aiohttp.ClientSession(trust_env=True) as session:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222",timeout=8000)
        access = Access(session,browser.contexts[0],journal)
        for row, _ in due:
            old = journal.history[row["itemKey"]]
            audit = copy.deepcopy(old["new_lane_evidence"]["G"])
            won = None
            for ev in audit["pdfs"]:
                if not ev.get("cdp_after") or "cdp_http" in ev:
                    continue
                host = urlsplit(ev["url"]).hostname
                # A later response from this host can extend the same service window.
                await asyncio.sleep(max(0, max(ev["cdp_after"],access.retry_at.get(host,0)) - time.time()))
                await access.pace(host,2.1)
                version = "preprint" if preprint_url(ev["url"]) else "article"
                won = await access.browser_pdf(row,ev["url"],"G",version,ev)
                if won:
                    break
            journal.commit(row,"G",audit,won)
            print("G CDP",row["itemKey"],won["status"] if won else "checked",flush=True)


if __name__ == "__main__":
    cfg = v.config()
    with v.acquisition_lock(cfg):
        asyncio.run(finish(cfg))
