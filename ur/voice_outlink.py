"""Collect publisher-provided PDFs through the signed-in registered library session."""

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

import aiohttp
from playwright.async_api import Error, TimeoutError as BrowserTimeout, async_playwright

from . import voice as v
from .paths import LIBRARY_HOST
from .voice_proxy import Library
from .voice_recovery import CACHE, FIELD, LIMIT, similarity


STATE = "state/voice_outlink_bridge.json"
GROUPS = ("Elsevier", "OUP", "RoyalSociety")
WALL = re.compile(r"verify (?:you are|that you are) human|checking your browser|access denied|access to this page has been denied", re.I)
AUTH = re.compile(r"authorized access|institutional sign.in|you do not have access|access through your institution|sign in (?:through|via) your institution|log in to (?:access|read)|purchase.*(?:access|article)", re.I)


def save_state(state):
    v.write(STATE, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


async def forbid_excluded(route):
    if prohibited(route.request.url):
        await route.abort()
    else:
        await route.continue_()


def needs_reader_retry(result):
    if result.get("reason")=="inline_pdf_bytes_unavailable":
        return not result.get("pdf_reader")
    if (result.get("reason")=="no_verified_pdf_response" and not result.get("catalogue")
            and not result.get("abstract_checked") and any(e["http"]==200 and "/science/article/abs/pii/" in e["url"]
            for e in result.get("events",[]))):
        return True
    if result.get("published_link_checked"):
        return False
    events=result.get("events",[])
    landings={e["url"] for e in events if e["stage"]=="article" and e["http"]==200}
    denied={e["url"] for e in events if e["http"] in (401,403,429)}
    if not landings or landings & denied:
        return False
    if result.get("reason")=="outlink_access_denied":
        return not any(e["stage"]=="published_pdf" for e in events)
    return (not denied and result.get("reason") in {"permission_required","no_verified_pdf_response"}
            and not result.get("catalogue") and
            any("/article-abstract/" in e["url"] for e in events if e["http"]==200))


def resume_time(result):
    events = [event for event in result["events"] if event.get("http")==429]
    header = (events[-1].get("retry_after") or "").strip() if events else ""
    end = datetime.fromisoformat(result.get("finished") or result["ts"])
    if header.isdecimal():
        return end+timedelta(seconds=int(header))
    if header:
        try:
            return parsedate_to_datetime(header)
        except (ValueError,TypeError,OverflowError):
            pass
    return end+timedelta(minutes=10 if result.get("rate_retry") else 2)


def pending_items(cohort,results):
    return [key for key in cohort if key not in results or needs_reader_retry(results[key]) or
            results[key].get("reason")=="HTTP_429"]


def report_state(cfg,state,domains):
    from .voice_recovery_report import write_bridge_reports
    pending = pending_items(state["cohort"],state["results"])
    scheduling={g:dict(resume_after=t,
                       limited_since_success=state.get("limited_since_success",{}).get(g,0),
                       pending=sum(domains[k]==g for k in pending))
                for g,t in state.get("resume_after",{}).items()}
    checks=dict(state["domain_checks"])
    for group,summary in list(checks.items()):
        match=re.search(r" · 대표 (\w+) ", summary)
        if not match:
            continue
        key=match[1]
        current=state["results"].get(key,{})
        if (current.get("outcome")=="verified"
                and (current.get("previous_attempt") or {}).get("reason")=="inline_pdf_bytes_unavailable"):
            checks[group]=summary.split(" · 대표 ")[0]+f" · 대표 {key} 원본 PDF 검증 완료 (초기 뷰어 수신 오류 후 재시도)"
    return write_bridge_reports(cfg,domains,state["results"],as_of=stamp(),
                                domain_checks=checks,scheduling=scheduling)


async def collect(cfg, state, rows, latest, cache, meta,ready_groups):
    from .voice_bridge_links import proxy_host

    cohort = state["cohort"]
    results = state["results"]
    pending = pending_items(cohort,results)
    if not pending:
        return
    vault = v.VaultIndex(cfg)
    by_hash = {r["sha256"]: r["path"] for r in latest.values()
               if r.get("status") in v.SECURED_STATES | {"DUPLICATE"} and r.get("sha256") and r.get("path")}
    stage = v.location(cfg["staging_dir"])
    stage.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as pw, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        browser = await pw.chromium.connect_over_cdp("http://127.0.0.1:9222", timeout=6000)
        context = browser.contexts[0]
        library = Library(context, cfg)
        await library.check()
        state["login_checked"] = stamp()
        save_state(state)
        with TemporaryDirectory(dir=stage, prefix=".outlink-") as tmp:
            for group in GROUPS:
                if group not in ready_groups:
                    continue
                keys = [key for key in pending if cohort[key]["group"] == group]
                if not keys:
                    continue
                paused=state.get("resume_after",{}).get(group)
                if paused and datetime.fromisoformat(paused)>datetime.now().astimezone():
                    print(f"{group}: HTTP 429 · 다음 확인 {paused}",flush=True)
                    continue
                keys.sort(key=lambda k: (cohort[k]["basis"]!="individual_proxy_403",
                                         not bool(cache.get(k,{}).get(FIELD,{}).get("routes",{}).get("A",{}).get("catalogue",{}).get("detail"))))
                if group not in state["domain_checks"]:
                    page = await context.new_page()
                    try:
                        await page.route("**/*", forbid_excluded)
                        response = await page.goto("https://"+proxy_host(cfg,group),wait_until="domcontentloaded",timeout=25000)
                        code = response.status if response else None
                        state["domain_checks"][group] = f"HTTP {code} · {await page.title()}"
                        save_state(state)
                    finally:
                        await page.close()
                first = not any(cohort[k]["group"]==group for k in results)
                had_pdf = any(cohort[k]["group"]==group and r["outcome"]=="verified" for k,r in results.items())
                for key in keys:
                    old = latest[key]
                    row = dict(rows[key], doi=(old.get("doi") or rows[key]["doi"] or "").lower())
                    result = dict(attempted=False, outcome="pending", basis=cohort[key]["basis"], events=[], ts=stamp(),
                                  pdf_reader="browser_response", published_link_checked=True, abstract_checked=True)
                    if key in results:
                        result["previous_attempt"] = results[key]
                        if results[key].get("reason")=="HTTP_429":
                            result["rate_retry"]=True
                    obs = None
                    for tab_try in range(2):
                        page = await context.new_page()
                        try:
                            await page.route("**/*", forbid_excluded)
                            _, obs = await run_item(page,row,group,cache.get(key,{}),meta.get(key,{}),old,
                                                    cfg,http,Path(tmp),result,library,first)
                        except (Error,TimeoutError) as exc:
                            if not browser.is_connected():
                                raise
                            if page.is_closed() and not tab_try and not any(e.get("http") in (401,403,429) for e in result["events"]):
                                result["closed_tab_retry"]=True
                                await asyncio.sleep(3)
                                continue
                            result.update(outcome="failed", reason=type(exc).__name__)
                        finally:
                            if not page.is_closed():
                                await page.close()
                        break
                    details = accept(row,obs,result,cfg,vault,by_hash) if obs and obs.data else None
                    result["finished"]=stamp()
                    limited=any(e.get("http")==429 for e in result["events"])
                    if limited:
                        state.setdefault("resume_after",{})[group]=resume_time(result).isoformat()
                        incident=next((e for e in result["events"] if e.get("http")==429),{})
                        if incident.get("publisher_code") and "contact our support" in incident.get("rate_limit_message","").lower():
                            state.setdefault("limited_since_success",{})[group]=state.get("limited_since_success",{}).get(group,0)+1
                    else:
                        state.get("resume_after",{}).pop(group,None)
                        if result["outcome"]=="verified":
                            state.get("limited_since_success",{}).pop(group,None)
                    entry = dict(old, itemKey=key, doi=row["doi"], ts=stamp(),
                                 bridge_wave=state["started"], bridge_result=result)
                    if details:
                        entry.update(details)
                        entry.pop("failure",None)
                    if result["attempted"]:
                        entry["attempted_lanes"] = list(dict.fromkeys([*(old.get("attempted_lanes") or []),"outlink_bridge"]))
                    if first:
                        event = result["events"][-1] if result["events"] else {}
                        state["domain_checks"][group] += f" · 대표 {key} {result['outcome']} ({event.get('http') or result.get('reason','')})"
                    if result["outcome"]=="verified" and not had_pdf:
                        state["domain_checks"][group] += f" · 첫 PDF {key} {entry['status']}"
                        had_pdf = True
                    v.append_ledger(cfg["voice"]["ledger"],entry)
                    latest[key] = entry
                    results[key] = result
                    save_state(state)
                    if first or len(results)%15==0 or details or key==keys[-1]:
                        print(f"[{len(results)}/{len(cohort)}] {group} {key} {result['outcome']} {result.get('reason','')} "
                              f"verified={sum(r['outcome']=='verified' for r in results.values())}",flush=True)
                    first = False
                    if limited:
                        print(f"{group}: HTTP 429 · 다음 확인 {state['resume_after'][group]}",flush=True)
                        break
                    if key!=keys[-1] or group!=GROUPS[-1]:
                        await asyncio.sleep(5 if group=="Elsevier" else 2)


def main():
    from .voice_bridge_cohort import bridge_cohort_audit

    cfg = v.config()
    voice = cfg["voice"]
    with v.acquisition_lock(cfg):
        queue = {row["itemKey"]:row for row in v.read_queue(voice["queue"])}
        with v.location(voice["ledger"]).open(encoding="utf-8") as stream:
            records = [json.loads(line) for line in stream if line.strip()]
        latest = {r["itemKey"]:r for r in records if r.get("event") is None and r.get("itemKey") and r.get("status")}
        cache = v.read_json(CACHE,{})
        meta = v.read_json(v.location(voice["queue"]).with_suffix(".metadata.json"),{})
        state = v.read_json(STATE,dict(started=stamp(),domain_checks={},results={}))
        if "cohort" not in state:
            state["cohort"],state["excluded"] = bridge_cohort_audit(queue, records, cache)
        for key in state["cohort"]:
            entry = latest[key]
            if entry.get("bridge_wave")==state["started"] and entry.get("bridge_result"):
                state["results"][key] = entry["bridge_result"]
            elif key in state["results"]:
                raise RuntimeError(f"원장과 회차 결과 불일치 {key}")
        save_state(state)
        domains = {key:spec["group"] for key,spec in state["cohort"].items()}
        while True:
            work={domains[k] for k in pending_items(state["cohort"],state["results"]) if domains[k] in GROUPS}
            ready=[]
            deadlines=[]
            for group in work:
                # Multiple independent server-directed waits with no further PDF constitute an ongoing host limit.
                if state.get("limited_since_success",{}).get(group,0)>=3:
                    continue
                deadline=state.get("resume_after",{}).get(group)
                delay=(datetime.fromisoformat(deadline)-datetime.now().astimezone()).total_seconds() if deadline else 0
                if delay>0:
                    deadlines.append(delay)
                else:
                    ready.append(group)
            if not ready:
                if deadlines:
                    time.sleep(min(60,min(deadlines)+1))
                    continue
                break
            asyncio.run(collect(cfg,state,queue,latest,cache,meta,ready))
            if pending_items(state["cohort"],state["results"]):
                report_state(cfg,state,domains)
        summary=report_state(cfg,state,domains)
        print(json.dumps(summary,ensure_ascii=False,default=dict),flush=True)
        return int(bool(summary["remaining"] or summary["bridge_remaining"]))


def stamp():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def display_url(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme,p.hostname or "",p.path,"","")) if p.hostname else ""


def prohibited(url):
    host = (urlsplit(url).hostname or "").lower()
    return (host=="aip.org" or host.endswith(".aip.org") or "aip-org.libproxy." in host
            or host.endswith("scitation.org") or "scitation-org.libproxy." in host or host=="lbox.kr" or host.endswith(".lbox.kr"))


class Visit:
    def __init__(self):
        self.data = None
        self.url = ""
        self.code = None
        self.kind = ""
        self.text = ""
        self.error = ""
        self.retry_after = ""

    def blocked(self):
        return self.code in (401,403,429) or bool(WALL.search(self.text[:1200]))

    def permission(self):
        text=self.text[:2500]
        path=urlsplit(self.url).path.lower().rstrip("/")
        return (self.code==401 or path.endswith(("/login","/signin")) or
                "/science/article/abs/pii/" in path or bool(AUTH.search(text)))


async def collect_download(download, download_dir, obs):
    """Keep the temporary file private to this visit, including parallel tabs."""
    with TemporaryDirectory(dir=download_dir) as scratch:
        path = Path(scratch) / "received.pdf"
        await asyncio.wait_for(download.save_as(str(path)), timeout=65)
        if path.stat().st_size > LIMIT:
            obs.error = "download_too_large"
        else:
            obs.data = path.read_bytes()
            obs.kind = "chrome_download"


async def intercept_inline(page, excluded=prohibited):
    """Read this tab's original successful PDF response before Chrome opens its viewer."""
    import base64

    session = await page.context.new_cdp_session(page)
    tree = await session.send("Page.getFrameTree")
    main = tree["frameTree"]["frame"]["id"]
    bodies = {}
    started = asyncio.get_running_loop().create_future()

    async def paused(event):
        request_id = event["requestId"]
        try:
            url = event["request"]["url"]
            if event.get("frameId") != main or event.get("responseStatusCode") != 200 or excluded(url):
                return
            headers = {h["name"].lower(): h["value"] for h in event.get("responseHeaders", [])}
            if headers.get("content-type", "").split(";")[0].strip().lower() != "application/pdf":
                return
            if "attachment" in headers.get("content-disposition", "").lower():
                return
            length = headers.get("content-length", "")
            if length.isdecimal() and int(length) > LIMIT:
                return
            if not started.done():
                started.set_result(url)
            payload = await asyncio.wait_for(session.send("Fetch.getResponseBody", {"requestId": request_id}), 60)
            data = base64.b64decode(payload["body"]) if payload["base64Encoded"] else payload["body"].encode("latin-1")
            if data.startswith(b"%PDF") and len(data) <= LIMIT:
                bodies[url] = data
        except (Error, TimeoutError, ValueError):
            pass
        finally:
            try:
                await session.send("Fetch.continueRequest", {"requestId": request_id})
            except Error:
                pass

    session.on("Fetch.requestPaused", paused)
    await session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document", "requestStage": "Response"}]})
    return session, bodies, started


async def collect_inline(response, obs, bodies):
    size = response.headers.get("content-length", "")
    if size.isdecimal() and int(size) > LIMIT:
        obs.error = "download_too_large"
        return
    data = bodies.get(response.url)
    if data is None:
        try:
            data = await asyncio.wait_for(response.body(), timeout=15)
        except (Error, TimeoutError):
            data = b""
    if data.startswith(b"%PDF") and len(data) <= LIMIT:
        obs.kind, obs.data = "inline_pdf", data
    elif len(data) > LIMIT:
        obs.error = "download_too_large"
    else:
        obs.error = "inline_pdf_bytes_unavailable"


async def wait_download(manager):
    async with manager as event:
        return await event.value


async def visit(page, url, download_dir, *, allow_download=True, excluded=prohibited):
    """Accept this tab's download or its main document's PDF, tracking redirects."""
    obs = Visit()
    obs.url = url
    if excluded(url):
        obs.error = "excluded_host"
        return obs
    loop = asyncio.get_running_loop()
    pdf, denied = loop.create_future(), loop.create_future()
    documents = {}

    def received(response):
        request = response.request
        if not request.is_navigation_request() or response.frame != page.main_frame:
            return
        obs.url, obs.code = response.url, response.status
        if response.status == 429:
            obs.retry_after = response.headers.get("retry-after","")
        documents[response.url] = response
        mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if response.status in (200, 206) and mime == "application/pdf" and not pdf.done():
            pdf.set_result(response)
        if response.status >= 400 and not denied.done():
            denied.set_result(None)

    async def read_text():
        if page.is_closed() or page.url.split("#")[0] != obs.url.split("#")[0]:
            return ""
        try:
            return await page.locator("body").inner_text(timeout=1000)
        except Error:
            return ""

    session, bodies, started = await intercept_inline(page, excluded)
    page.on("response", received)
    # expect_download installs its listener synchronously, before the navigation.
    download = (asyncio.create_task(wait_download(page.expect_download(timeout=35000)))
                if allow_download else None)
    watchers = [pdf, denied] + ([download] if download else [])
    try:
        aborted = False
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=23000)
            if response and not documents:
                received(response)
        except Error as exc:
            aborted = any(reason in str(exc) for reason in ("Download is starting", "net::ERR_ABORTED"))
            if not aborted:
                obs.error = type(exc).__name__
        if not pdf.done() and not denied.done() and not (download and download.done()):
            obs.text = await read_text()
            auto = "authorized access" in obs.text.casefold() or not obs.text.strip()
            await asyncio.wait([*watchers, started], timeout=5.2 if auto or aborted else .2,
                               return_when=asyncio.FIRST_COMPLETED)
        if started.done() and not pdf.done() and not denied.done():
            await asyncio.wait(watchers, timeout=65, return_when=asyncio.FIRST_COMPLETED)
        if pdf.done() and download and not download.done():
            # Attachments may announce the response a moment before the download.
            disposition = pdf.result().headers.get("content-disposition", "").lower()
            await asyncio.wait([download], timeout=2 if "attachment" in disposition else .2)
        if download and download.done():
            attachment = download.result()
            obs.url = attachment.url
            matched = documents.get(obs.url)
            obs.code = matched.status if matched else None
            if not excluded(obs.url) and not (obs.code and obs.code >= 400):
                await collect_download(attachment, download_dir, obs)
        elif pdf.done() and not denied.done():
            response = pdf.result()
            obs.code, obs.url = response.status, response.url
            await collect_inline(response, obs, bodies)
        if obs.data is None:
            obs.text = await read_text()
        else:
            obs.error, obs.text = "", ""
        return obs
    except (Error, TimeoutError, OSError) as exc:
        obs.error = type(exc).__name__
        return obs
    finally:
        page.remove_listener("response", received)
        if download:
            download.cancel()
            await asyncio.gather(download, return_exceptions=True)
        for future in (pdf, denied, started):
            if not future.done():
                future.cancel()
        try:
            await session.detach()
        except Error:
            pass


def note_event(result,stage,obs):
    event = dict(stage=stage,url=display_url(obs.url),http=obs.code,response=obs.kind or obs.error or "page")
    if obs.code==429:
        event["retry_after"]=obs.retry_after
        message=" ".join(obs.text.split())
        event["rate_limit_message"]=re.split(r"Reference number|IP Address|User Agent|Timestamp",message,
                                              maxsplit=1,flags=re.I)[0][:240]
        incident=re.search(r"\bCPE\d{5}\b",message)
        if incident:
            event["publisher_code"]=incident[0]
    result["events"].append(event)


async def catalogue_link(page,row,group,slot,cfg):
    catalogue = await page.context.new_page()
    try:
        await catalogue.route("**/*", forbid_excluded)
        return await find_catalogue_link(catalogue,row,group,slot,cfg)
    finally:
        await catalogue.close()


async def find_catalogue_link(page,row,group,slot,cfg):
    from .voice_bridge_links import catalogue_url, select_outlink
    cat=slot.get(FIELD,{}).get("routes",{}).get("A",{}).get("catalogue",{})
    detail=cat.get("detail","")
    if not detail:
        url=catalogue_url(cfg,row["title"])
        await page.goto(url,wait_until="domcontentloaded",timeout=20000)
        rules=cfg["outlink_bridge"]
        links=page.locator(rules.get("detail_selector","a[href*='/eds/detail/']"))
        try:
            await links.first.wait_for(state="attached",timeout=6000)
        except BrowserTimeout:
            return "", "catalogue_no_match"
        hits=await links.evaluate_all("(links)=>links.map(a=>[a.href,a.innerText])")
        detail=next((u for u,t in hits if similarity(t,row["title"])>rules.get("detail_title_threshold",.90)),"")
    if urlsplit(detail).hostname!=LIBRARY_HOST or not urlsplit(detail).path.startswith("/eds/detail/"):
        return "", "catalogue_no_match"
    response=await page.goto(detail,wait_until="domcontentloaded",timeout=20000)
    if not response or response.status!=200:
        return "", "catalogue_detail_unavailable"
    links=await page.locator("a[href*='/auth/outlink']").evaluate_all("(as)=>as.map(a=>a.href)")
    link=select_outlink(cfg,group,detail,links,row["doi"])
    return link, "catalogue_fulltext" if link else "no_catalogue_fulltext"


async def article_meta(http,doi):
    try:
        async with http.get("https://api.crossref.org/works/"+quote(doi,safe="/")) as resp:
            if resp.status==200:
                return (await resp.json())["message"]
    except (aiohttp.ClientError,TimeoutError,KeyError,ValueError):
        pass
    return {}


async def search_sd(page,row,cfg):
    from .voice_bridge_links import proxy_host
    url="https://"+proxy_host(cfg,"Elsevier")+"/search?"+urlencode({"qs":row["doi"] or row["title"]})
    resp=await page.goto(url,wait_until="domcontentloaded",timeout=20000)
    if not resp or resp.status!=200:
        return ""
    links=page.locator("a[href*='/science/article/pii/']")
    try:
        await links.first.wait_for(state="attached",timeout=4000)
    except BrowserTimeout:
        return ""
    hits=await links.evaluate_all("(as)=>as.map(a=>[a.href,a.innerText])")
    return next((url for url,title in hits if similarity(title,row["title"])>.90),"")


async def page_pdf_links(page,cfg,group):
    from .voice_bridge_links import advertised_pdf
    if not page.url.startswith("https://"):
        return []
    tags=await page.locator(cfg["outlink_bridge"]["pdf_metadata"]).evaluate_all(
        "(xs)=>xs.map(x=>x.content || x.href)")
    links=await page.locator(cfg["outlink_bridge"]["pdf_links"]).evaluate_all(
        "(xs)=>xs.filter(x=>x.getClientRects().length).map(x=>x.href)")
    labelled=page.get_by_role("link",name=re.compile(r"^(?:view |download )?PDF$",re.I))
    links.extend(await labelled.evaluate_all("(xs)=>xs.map(x=>x.href).filter(Boolean)"))
    return advertised_pdf(cfg,group,page.url,tags,links)


async def run_item(page,row,group,slot,meta,old,cfg,http,download_dir,result,library,first=False):
    from .voice_bridge_links import publisher_targets,proxy_host
    landing,pdf=publisher_targets(cfg,group,row["doi"],slot,meta,old)
    if (not pdf if group=="Elsevier" else not landing):
        work=await article_meta(http,row["doi"])
        landing,pdf=publisher_targets(cfg,group,row["doi"],slot,meta,old,crossref=work)
    if group=="Elsevier" and not pdf:
        real=await search_sd(page,row,cfg)
        result["sd_search"]=bool(real)
        if real:
            landing,pdf=publisher_targets(cfg,group,row["doi"],slot,{"url":real},old)
    target=pdf if group=="Elsevier" else (landing or pdf)
    prior=(result.get("previous_attempt") or {}).get("events",[])
    replayed=any(e["stage"]=="eds_outlink" and e.get("http") in (401,403,429) for e in prior)
    if first and slot.get(FIELD,{}).get("routes",{}).get("A",{}).get("catalogue",{}).get("detail"):
        link,reason=await catalogue_link(page,row,group,slot,cfg)
        result["catalogue"]=reason
        if link:
            replayed=True
            result["outlink_used"]=True
            bridge=await visit(page,link,download_dir)
            note_event(result,"eds_outlink",bridge)
            if bridge.data:
                result["attempted"]=True
                return result,bridge
            if bridge.blocked() and urlsplit(bridge.url).hostname==proxy_host(cfg,group):
                result.update(attempted=True,outcome="blocked",reason="outlink_access_denied")
                return result,None
    for _ in range(2):
        if target:
            result["attempted"]=True
            obs=await visit(page,target,download_dir)
            note_event(result,"article_pdf" if group=="Elsevier" else "article",obs)
        else:
            obs=Visit()
        if obs.data:
            return result,obs
        if obs.blocked() and obs.code!=401:
            result.update(outcome="blocked",reason=f"HTTP_{obs.code}" if obs.code in (403,429) else "access_challenge")
            return result,None
        # An item-specific, library-issued link can establish an institutional entitlement.
        links=await page_pdf_links(page,cfg,group) if obs.code==200 else []
        if not replayed and (not target or (obs.permission() and not links)):
            if urlsplit(obs.url).hostname==LIBRARY_HOST and "login" in urlsplit(obs.url).path.casefold():
                await library.check()
            link,reason=await catalogue_link(page,row,group,slot,cfg)
            result["catalogue"]=reason
            if link:
                replayed=True
                result.update(attempted=True,outlink_used=True)
                obs=await visit(page,link,download_dir)
                note_event(result,"eds_outlink",obs)
                if obs.data:
                    return result,obs
                if obs.blocked() or obs.code==401:
                    result.update(outcome="blocked",reason="outlink_access_denied")
                    return result,None
                if group=="Elsevier" and pdf:
                    target=pdf
                    continue
                links=await page_pdf_links(page,cfg,group) if obs.code==200 else []
            elif not target:
                result["reason"]="article_identifier_unavailable"
                return result,None
        if obs.code and obs.code>=400:
            result.update(outcome="failed",reason=f"HTTP_{obs.code}")
            return result,None
        if not page.url.startswith("https://"):
            break
        link=next((u for u in links if u and u!=target and not prohibited(u)),"")
        if link:
            result["attempted"]=True
            response=await visit(page,link,download_dir)
            note_event(result,"published_pdf",response)
            if response.data:
                return result,response
            obs=response
            if group in {"RoyalSociety", "OUP"} and restricted_article(obs):
                if not replayed and "catalogue" not in result:
                    bridge_url, reason = await catalogue_link(page, row, group, slot, cfg)
                    result["catalogue"] = reason
                    if bridge_url:
                        result["outlink_used"] = True
                        obs = await visit(page, bridge_url, download_dir)
                        note_event(result, "eds_outlink", obs)
                        if obs.data:
                            return result, obs
                        if obs.code == 200 and not obs.blocked() and not restricted_article(obs):
                            advertised = await page_pdf_links(page, cfg, group)
                            fresh = next((u for u in advertised if u not in {link, response.url} and not prohibited(u)), "")
                            if fresh:
                                obs = await visit(page, fresh, download_dir)
                                note_event(result, "published_pdf", obs)
                                if obs.data:
                                    return result, obs
                if restricted_article(obs):
                    result.update(outcome="blocked", reason="permission_required")
                    return result, None
        result.update(outcome="blocked" if obs.blocked() or obs.permission() else "failed",
                      reason=(f"HTTP_{obs.code}" if obs.code in (401,403,429) else
                              "permission_required" if obs.permission() else
                              "access_challenge" if obs.blocked() else obs.error or "no_verified_pdf_response"))
        return result,None
    result.update(outcome="failed" if result["attempted"] else "missing",reason="no_pdf")
    return result,None


def restricted_article(obs):
    """A publisher returned an abstract or subscription page to a successful PDF request."""
    if obs.code != 200 or obs.blocked() or obs.data:
        return False
    path = urlsplit(obs.url).path.casefold().split("/")
    subscription = re.search(
        r"\b(?:subscription (?:is )?required|(?:requires?|need) (?:an? )?(?:active )?subscription|"
        r"subscribe to (?:read|access|view)|access (?:is )?restricted to subscribers)\b",
        obs.text[:2500], re.I,
    )
    return "article-abstract" in path or obs.permission() or bool(subscription)


def accept(row,obs,result,cfg,vault,by_hash,*,allow_skia=False):
    data = obs.data or b""
    verdict = v.pdf_verdict(data, row, allow_skia=allow_skia)
    doi = (row.get("doi") or "").strip().casefold()
    if verdict == "PASS_MATCH" and doi.startswith("10.1098/"):
        component = r"/(?:v\d+/)?(?:review|response|decision)\d*"
        parent = re.sub(component + "$", "", doi)
        with v.pymupdf.open(stream=data, filetype="pdf") as doc:
            first_page = doc[0].get_text().casefold()
        # A review can repeat its parent title and DOI. Distinguish review1 from review10 as well.
        doi_pattern = r"\s*".join(map(re.escape, doi))
        if parent != doi:
            if not re.search(r"(?<![\w])" + doi_pattern + r"(?![\w/-]|\.\w)", first_page):
                verdict = "component_doi_mismatch"
        elif re.search(doi_pattern + r"\s*" + component, first_page):
            verdict = "component_doi_mismatch"
    if verdict != "PASS_MATCH":
        result.update(outcome="failed", reason=verdict)
        return None

    sha = hashlib.sha256(data).hexdigest()
    existing = by_hash.get(sha)
    path = Path(existing) if existing else None
    if not path or not path.is_file() or v.digest(path) != sha:
        path = vault.match(len(data), sha)
    status = "DUPLICATE"
    if path is None:
        stage = v.location(cfg["staging_dir"]).resolve(strict=True)
        stem = f"{v.prefix(row['title'])}_{v.prefix(str(row.get('year') or 'n.d.'))}"
        key = v.prefix(row["itemKey"])
        names = (f"{stem}.pdf", f"{stem}_{key}.pdf", f"{stem}_{key}_{sha}.pdf")
        for name in names:
            try:
                path = v.store(stage, name, data)
            except FileExistsError:
                candidate = stage / name
                if not candidate.is_file() or v.digest(candidate) != sha:
                    continue
                path = candidate
            else:
                status = "SECURED"
            break
        else:
            raise FileExistsError(f"기존 임시 파일과 이름 충돌 {row['itemKey']} {sha}")
    if v.digest(path) != sha:
        raise OSError("저장 파일 해시 불일치")
    by_hash[sha] = str(path)
    result.update(outcome="verified", reason=obs.kind, status=status)
    return dict(status=status, path=str(path), size=len(data), sha256=sha, source="outlink_bridge",
                source_url=display_url(obs.url), acquisition="PASS_MATCH", lane="outlink_bridge",
                resolver="outlink_bridge")


if __name__ == "__main__":
    raise SystemExit(main())
