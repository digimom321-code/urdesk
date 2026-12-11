"""Use published links and printable full articles in the signed-in Chrome session."""

import asyncio
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import Error, async_playwright

from . import voice as v
from .paths import LIBRARY_HOST
from .voice_proxy import Library, SUFFIX
from .voice_recovery import FIELD, LIMIT, distinct, document_links, full_article, now, public


KNOWN_PROXY_DENIALS = {"pubs-aip-org", "www-sciencedirect-com", "academic-oup-com",
                       "royalsocietypublishing-org", "www-cell-com"}
DENIED_PUBLISHERS = {"pubs.aip.org","asa.scitation.org","link.aip.org","www.sciencedirect.com",
                     "www.jvoice.org","linkinghub.elsevier.com","academic.oup.com","www.cell.com",
                     "royalsocietypublishing.org"}
LIBRARY_LANDINGS = {
    "TF": ("www-tandfonline-com", "/doi/full/"),
    "Springer": ("link-springer-com", "/article/"),
    "Wiley": ("onlinelibrary-wiley-com", "/doi/"),
    "SAGE": ("journals-sagepub-com", "/doi/"),
}
DENIAL_TEXT = re.compile(r"verify (?:that )?you are human|checking your browser|access denied|captcha|human verification", re.I)


def browser_target(sweep,row):
    old=sweep.history[row["itemKey"]]
    audit=sweep.audit(row)
    pub=v.publisher(row,sweep.cfg)
    doi=quote(row["doi"],safe="/")
    candidates=[]
    if pub in LIBRARY_LANDINGS and doi:
        name,path=LIBRARY_LANDINGS[pub]
        candidates.append("https://"+name+SUFFIX+path+doi)
    # Already denied publisher routes don't qualify as browser download candidates.
    denied={e["url"] for e in audit["downloads"] if e.get("http") in (401,403,429)}
    denied_hosts={urlsplit(u).hostname for u in denied}
    if old.get("failure") in ("FAIL_HTTP_403","PROXY_PROBE_FAILED"):
        denied_hosts.add(urlsplit(old.get("source") or "").hostname)
    candidates.extend(audit["readers"])
    for e in audit["downloads"]:
        if e.get("http")==200 and "html" in e.get("content_type","") and not e.get("metadata_link"):
            candidates.append(e["final"])
    cr=audit["routes"].get("Crossref",{})
    candidates.extend([cr.get("landing"),sweep.meta.get(row["itemKey"],{}).get("url")])
    for url in distinct(candidates):
        parts=urlsplit(url)
        host=parts.hostname or ""
        if host in denied_hosts or host in DENIED_PUBLISHERS or host in {"doi.org","dx.doi.org","pubmed.ncbi.nlm.nih.gov"}:
            continue
        if host.endswith(SUFFIX) and host.removesuffix(SUFFIX) not in KNOWN_PROXY_DENIALS:
            return url
        if public(url) and host and not host.endswith(SUFFIX):
            return public(url)
    return ""


def usable_target(url):
    parts=urlsplit(url)
    return parts.scheme=="https" and (public(url) or (parts.hostname or "").endswith(SUFFIX) and
          parts.hostname.removesuffix(SUFFIX) not in KNOWN_PROXY_DENIALS)


async def fetch_visible(page,url):
    """Normal same-origin retrieval from the article that advertises the link."""
    if urlsplit(url).netloc != urlsplit(page.url).netloc:
        return None
    return await page.evaluate("""async (url) => {
      const response = await fetch(url, {credentials:"same-origin", signal:AbortSignal.timeout(20000)});
      const type = response.headers.get("content-type") || "";
      if (!response.ok || !type.toLowerCase().includes("pdf"))
        return [response.status, type, null, response.url];
      const blob = await response.blob();
      if (blob.size > 104857600) return [response.status, type, null, response.url];
      const data = await new Promise((ok,fail) => {
        const reader = new FileReader();
        reader.onload = () => ok(reader.result.split(",")[1]);
        reader.onerror = fail; reader.readAsDataURL(blob);
      });
      return [response.status,type,data,response.url];
    }""",url)


async def browser_pdf(page,row,sweep,detail):
    import base64
    selector=sweep.cfg.get("voice_sources",{}).get("pdf_controls",
        "a[href*='.pdf'],a.download-pdf,a.article__pdfLink,.c-pdf-download__link,button[aria-label*='PDF' i],a[href*='/pdf']")
    controls=page.locator(selector)
    title=page.get_by_role("link",name=re.compile(r"^(?:download(?: full.text)? pdf|view pdf|pdf)$",re.I))
    for group in (controls,title):
        for i in range(min(await group.count(),8)):
            link=group.nth(i)
            if not await link.is_visible() or not await link.is_enabled():
                continue
            href=await link.get_attribute("href")
            if href in ("#",""):
                continue
            target=urljoin(page.url,href) if href else ""
            if href and not usable_target(target):
                continue
            label=(await link.inner_text()).strip()[:100]
            if re.search(r"buy|purchase|subscribe|supplement|preview",label,re.I):
                continue
            detail["control"]=label or await link.get_attribute("aria-label") or "PDF link"
            if target:
                detail["pdf_target"]=target
            # Observe the normal click. A response also covers inline PDF viewers.
            loop=asyncio.get_running_loop()
            downloaded=loop.create_future()
            pdf_response=loop.create_future()
            def on_download(download):
                if not downloaded.done():
                    downloaded.set_result(download)
            def on_response(response):
                if (not pdf_response.done() and target and response.url==target
                        and response.status in (401,403,429)):
                    pdf_response.set_result(response)
                elif not pdf_response.done() and "application/pdf" in response.headers.get("content-type","").lower():
                    if usable_target(response.url) and (not target or urlsplit(response.url).netloc==urlsplit(target).netloc):
                        pdf_response.set_result(response)
            page.on("download",on_download)
            page.on("response",on_response)
            try:
                await link.click(timeout=5000,no_wait_after=True)
                ready,_=await asyncio.wait((downloaded,pdf_response),timeout=4,return_when=asyncio.FIRST_COMPLETED)
                if downloaded in ready:
                    download=downloaded.result()
                    with TemporaryDirectory(prefix="voice-pdf-") as folder:
                        tmp=Path(folder)/"article.pdf"
                        await asyncio.wait_for(download.save_as(str(tmp)),timeout=30)
                        if tmp.stat().st_size<=LIMIT:
                            detail["pdf_http"]="browser_download"
                            return sweep.save(row,"A","browser download",tmp.read_bytes(),download.url)
                if pdf_response in ready:
                    resp=pdf_response.result()
                    detail["pdf_http"]=resp.status
                    if resp.status in (401,403,429):
                        return False
                    if resp.status==200:
                        data=await asyncio.wait_for(resp.body(),timeout=20)
                        if len(data)<=LIMIT:
                            return sweep.save(row,"A","browser PDF",data,resp.url)
                if target and urlsplit(page.url).netloc==urlsplit(target).netloc:
                    result=await fetch_visible(page,target)
                    if result:
                        code,_,data,source=result
                        detail["pdf_http"]=code
                        if data:
                            return sweep.save(row,"A","browser PDF",base64.b64decode(data),source)
                return False
            finally:
                page.remove_listener("download",on_download)
                page.remove_listener("response",on_response)
    return False


async def browser_article(sweep,ctx,library,row,limits):
    audit=sweep.audit(row)
    if sweep.won(row) or "A" in audit["routes"]:
        return
    url=browser_target(sweep,row)
    if not url:
        audit["routes"]["A"]={"performed":False,"result":"no_eligible_landing","ts":now()}
        return
    base=time.monotonic()
    detail={"url":url,"performed":False,"ts":now()}
    page=await ctx.new_page()
    popups=[]
    page.on("popup",lambda p:popups.append(p))
    try:
        generation=library.generation
        detail["performed"]=True
        resp=await page.goto(url,wait_until="domcontentloaded",timeout=18000)
        if (urlsplit(page.url).hostname==LIBRARY_HOST and "/login" in urlsplit(page.url).path):
            await library.check(generation)
            resp=await page.goto(url,wait_until="domcontentloaded",timeout=18000)
        detail.update(http=resp.status if resp else 0,landing=page.url)
        if not resp or resp.status not in (200,206):
            detail["result"]="http_failure"
            return
        body=await page.locator("body").inner_text(timeout=5000)
        if DENIAL_TEXT.search(body[:2500]) and len(body)<5500:
            detail["result"]="access_challenge"
            return
        if "access through your institution" in body.lower() or "sign in via your institution" in body.lower():
            official=page.get_by_role("link",name=re.compile(r"sign in via your institution|access through your institution",re.I)).and_(
                page.locator(f'a[href^="https://{LIBRARY_HOST}/"]'))
            if await official.count() and await official.first.is_visible():
                await official.first.click(timeout=4000)
                await library.check(generation)
                await page.goto(url,wait_until="domcontentloaded",timeout=15000)
        soup=BeautifulSoup(await page.content(),"html.parser")
        is_full=full_article(soup)
        if is_full and page.url not in audit["readers"]:
            audit["readers"].append(page.url)
        found=await browser_pdf(page,row,sweep,detail)
        detail["result"]="verified" if found else "full_html" if is_full else "no_verified_pdf"
        if not found and not detail.get("control"):
            for link in document_links(soup,detail["landing"])[:1]:
                if link==detail["landing"] or any(x["url"]==link for x in audit["downloads"]):
                    continue
                if not any(term in body.lower() for term in ("buy article pdf","purchase this article","buy access")):
                    if await sweep.download(row,[link],"A","article citation metadata"):
                        detail["result"]="verified"
    except (Error,TimeoutError) as exc:
        detail["result"]=type(exc).__name__
    finally:
        audit["routes"]["A"]=detail
        for p in popups:
            if not p.is_closed():
                await p.close()
        await page.close()
        sweep.flush()
        if limits:
            await asyncio.sleep(max(0,2.0-(time.monotonic()-base)))


async def render_article(sweep,ctx,row):
    audit=sweep.audit(row)
    readers=distinct(audit["readers"]+audit["routes"].get("Europe PMC",{}).get("readers",[]))
    detail={"ts":now(),"performed":False,"visits":[]}
    audit["routes"]["B"]=detail
    page=await ctx.new_page()
    try:
        for url in readers:
            if not usable_target(url):
                continue
            detail["performed"]=True
            visit={"url":url}
            detail["visits"].append(visit)
            try:
                resp=await page.goto(url,wait_until="domcontentloaded",timeout=20000)
                visit["http"]=resp.status if resp else 0
                if not resp or resp.status!=200:
                    continue
                await page.wait_for_timeout(3000)
                if DENIAL_TEXT.search((await page.locator("body").inner_text(timeout=4000))[:400]):
                    continue
                # Capture the visible, complete article. Abstract and purchase screens do not qualify.
                root=BeautifulSoup(await page.content(),"html.parser")
                good=full_article(root)
                if not good:
                    for frame in page.frames[1:]:
                        if urlsplit(frame.url).netloc==urlsplit(page.url).netloc and full_article(
                                BeautifulSoup(await frame.content(),"html.parser")):
                            good=True
                            break
                if not good:
                    visit["result"]="no_full_article"
                    continue
                for selector in (".cc-dismiss",".onetrust-close-btn-handler"):
                    buttons=page.locator(selector)
                    if await buttons.count() and await buttons.first.is_visible():
                        await buttons.first.click(timeout=2500)
                data=await asyncio.wait_for(page.pdf(print_background=True,format="A4",prefer_css_page_size=True),timeout=30)
                if sweep.save(row,"B","browser print",data,page.url,printed=True):
                    detail["result"]="CAPTURE_PRINT"
                    return True
                visit["result"]="print_validation_failed"
            except (Error,TimeoutError) as exc:
                visit["result"]=type(exc).__name__
        detail["result"]="no_verified_print"
        return False
    finally:
        await page.close()
        sweep.flush()


async def run(sweep):
    from .voice_recovery import pooled
    async with async_playwright() as playwright:
        browser=await playwright.chromium.connect_over_cdp("http://127.0.0.1:9222",timeout=6000)
        ctx=browser.contexts[0]
        library=Library(ctx,sweep.cfg)
        await library.check()
        done=0
        async def one(row):
            nonlocal done
            await browser_article(sweep,ctx,library,row,True)
            done+=1
            if done%25==0:
                print(f"Browser {done}/{len(sweep.targets)}",flush=True)
        await pooled(sweep.targets,one,2)
        journals=defaultdict(list)
        for row in sweep.targets:
            if not sweep.won(row) and (sweep.audit(row)["readers"] or
                    sweep.audit(row)["routes"].get("Europe PMC",{}).get("readers")):
                journals[row["journal"]].append(row)
        for group in journals.values():
            first,*rest=sorted(group,key=lambda r:not bool(sweep.audit(r)["readers"]))
            existing=sweep.audit(first)["routes"].get("B")
            if existing:
                passed=existing.get("result")=="CAPTURE_PRINT"
            else:
                passed=await render_article(sweep,ctx,first)
                sweep.audit(first)["routes"]["B"]["journal_pilot"]=True
            if passed:
                await pooled([row for row in rest if "B" not in sweep.audit(row)["routes"]],
                             lambda row:render_article(sweep,ctx,row),2)
