"""Institutional discovery, published PMC files and official bulk metadata queries."""

import asyncio
import re
import sys
import time
import xml.etree.ElementTree as ET
from collections import defaultdict
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup
from playwright.async_api import Error, async_playwright

from . import voice as v
from .voice_proxy import Library, PLATFORM
from .voice_recovery import article_urls, distinct, full_article, now, openalex_urls, pooled, print_verdict, similarity
from pathlib import Path
from .voice_recovery_browser import DENIAL_TEXT, DENIED_PUBLISHERS, KNOWN_PROXY_DENIALS, SUFFIX, browser_pdf

PMC_BUCKET="https://pmc-oa-opendata.s3.amazonaws.com/"


def check_prints(sweep):
    invalid=[]
    for row in sweep.targets:
        e=sweep.history[row["itemKey"]]
        if sweep.won(row) and e.get("acquisition")=="CAPTURE_PRINT":
            p=Path(e["path"])
            if print_verdict(p.read_bytes(),row)!="PASS_MATCH":
                invalid.append((row,e,p))
    bad_keys={r["itemKey"] for r,_,_ in invalid}
    kept_paths={e.get("path") for k,e in sweep.history.items()
                if k not in bad_keys and e["status"] in v.SUCCESS}
    stage=v.location(sweep.cfg["staging_dir"]).resolve()
    for row,e,p in invalid:
        audit=sweep.audit(row)
        detail=audit["routes"].setdefault("B",{})
        detail["result"]="rejected_print_preview"
        audit.pop("winner",None)
        rejected=str(p)
        if (str(p) not in kept_paths and p.resolve().parent==stage and p.name.endswith("_print.pdf")
                and p.exists() and v.digest(p)==e["sha256"]):
            dest=(stage/"_quarantine"/p.name).resolve()
            if stage in dest.parents and not dest.exists():
                dest.parent.mkdir(exist_ok=True)
                p.rename(dest)
                rejected=str(dest)
        sweep.by_hash.pop(e["sha256"],None)
        note=dict(itemKey=row["itemKey"],title=row["title"],year=row["year"],doi=row["doi"],ts=now(),
                  status=audit["origin"],failure="REJECTED_PRINT_PREVIEW",source=e["source"],
                  path=None,sha256=None,size=0,rejected_capture=rejected,attempts=[],origin=audit["origin"])
        v.append_ledger(sweep.voice["ledger"],note)
        sweep.history[row["itemKey"]]=note
    if invalid:
        print("Rejected print previews:",len(invalid),flush=True)
        sweep.flush(True)

async def pmc_files(sweep,row,*,replace_print=False):
    audit=sweep.audit(row)
    if not sweep.needs_native(row,replace_print):
        return
    info=audit["routes"].get("Europe PMC",{})
    if "distribution" in info:
        if replace_print:
            links=[url for e in info["distribution"] for url in e.get("pdfs",[])]
            await sweep.download(row,links,"Europe PMC","PMC Open Data",replace_print=True)
        return
    slot=sweep.cache[row["itemKey"]]
    refs=[(slot.get("ids") or {}).get("pmcid"),*info.get("readers",[]),*info.get("urls",[])]
    for result in slot.get("resolvers",{}).values():
        refs.extend(result.get("urls",[]))
    ids=distinct(m[0].upper() for ref in refs if ref for m in [re.search(r"PMC\d+",ref,re.I)] if m)
    if not ids:
        return
    info["distribution"]=[]
    for pmcid in ids:
        code,body,_,_,error=await sweep.web.request(PMC_BUCKET,
            {"list-type":"2","prefix":pmcid+".","max-keys":"1000"},metadata=True)
        entry=dict(pmcid=pmcid,http=code,error=error,ts=now(),pdfs=[])
        info["distribution"].append(entry)
        if error:
            continue
        keys=[n.text or "" for n in ET.fromstring(body).findall(".//{*}Key")]
        candidates=sorted((k for k in keys if re.fullmatch(pmcid+r"\.\d+/"+pmcid+r"\.\d+\.pdf",k)),
                          key=lambda k:int(k.split(".")[1].split("/")[0]),reverse=True)
        entry["pdfs"]=[PMC_BUCKET+k for k in candidates]
        if await sweep.download(row,entry["pdfs"],"Europe PMC","PMC Open Data",replace_print=replace_print):
            return
    sweep.flush()


async def enrich(sweep,rows):
    async def one(row):
        if not row["doi"]:
            return
        slot=sweep.cache[row["itemKey"]]
        refs=slot["resolvers"]
        for name in ("OpenAlex","Unpaywall","OpenAIRE"):
            prior=refs.get(name)
            if prior and prior.get("result")!="service_error":
                continue
            record=await sweep.shared(("enrich",name,row["doi"]),lambda:sweep.resolver(name,row["doi"],slot))
            refs[name]=record
            if not sweep.won(row):
                await sweep.download(row,record["urls"],"C",name)
        sweep.flush()
    await pooled(rows,one)


async def batches(sweep,name):
    jobs=defaultdict(list)
    for row in sweep.targets:
        refs=sweep.cache[row["itemKey"]]["resolvers"]
        if row["doi"] and (name not in refs or refs[name].get("result")=="service_error"):
            jobs[row["doi"]].append(row)
    dois=sorted(jobs)
    width=70 if name=="CORE" else 100
    settings=sweep.cfg["oa_resolvers"][name]
    endpoint=settings["url"] if name=="CORE" else settings["batch_url"]
    host=urlsplit(endpoint).hostname
    for start in range(0,len(dois),width):
        group=dois[start:start+width]
        hits=defaultdict(list)
        for attempt in range(2):
            if name=="CORE":
                delay=sweep.web.backoff[host]-time.monotonic()
                if delay>0:
                    if delay>660:
                        return
                    await asyncio.sleep(delay+1)
                query=" OR ".join('doi:"'+doi.replace('"','')+'"' for doi in group)
                code,j,error=await sweep.web.json(endpoint,
                                                  {"q":query,"limit":100},interval=1)
                if not error:
                    results=j.get("results",[])
                    if int(j.get("totalHits",0))>len(results):
                        error="incomplete_batch"
                    for w in results:
                        doi=v.doi_in(w.get("doi") or "")
                        if doi in jobs:
                            hits[doi].extend([w.get("downloadUrl"),*(w.get("sourceFulltextUrls") or [])])
            else:
                try:
                    async with sweep.web.gate, sweep.web.session.post(endpoint,
                        params={"fields":"openAccessPdf,externalIds"},json={"ids":["DOI:"+d for d in group]},
                        timeout=aiohttp.ClientTimeout(total=25)) as resp:
                        code=resp.status
                        error="" if code==200 else f"HTTP_{code}"
                        if not error:
                            vals=await resp.json()
                            if not isinstance(vals,list) or len(vals)!=len(group):
                                error="incomplete_batch"
                            else:
                                for doi,w in zip(group,vals):
                                    if w is not None:
                                        hits[doi].append((w.get("openAccessPdf") or {}).get("url"))
                        retry=resp.headers.get("Retry-After","")
                except (aiohttp.ClientError,TimeoutError,ValueError) as exc:
                    code,error,retry=0,type(exc).__name__,""
            if code!=429 or attempt:
                break
            if name!="CORE":
                wait=int(retry) if retry.isdecimal() else 8
                if wait>600:
                    break
                await asyncio.sleep(wait)
        async def apply(doi):
            urls=article_urls(hits[doi])
            for row in jobs[doi]:
                refs=sweep.cache[row["itemKey"]]["resolvers"]
                prev=refs.get(name,{})
                record=dict(resolver=name,queried=now(),http=code,method="DOI batch",urls=urls,error=error,
                            result="service_error" if error else "urls" if urls else "no_pdf_url")
                if prev:
                    record["previous"]={"http":prev.get("http"),"result":prev.get("result"),"error":prev.get("error")}
                refs[name]=record
                if not sweep.won(row) and urls:
                    await sweep.download(row,urls,"C",name)
        await pooled(group,apply,12)
        print(f"{name} DOI batch {start+len(group)}/{len(dois)} HTTP {code}",file=sys.stderr,flush=True)
        sweep.flush(True)
        if code==429 and name=="CORE":
            break


async def library_search(sweep,ctx,lib,row):
    audit=sweep.audit(row)
    a=audit["routes"].setdefault("A",{})
    if sweep.won(row) or "catalogue" in a:
        return
    url=PLATFORM+"searchTotal/result?"+urlencode({"st":"KWRD","si":"TOTAL","q":row["title"],"x":0,"y":0})
    record={"url":url,"ts":now(),"performed":False}
    a["catalogue"]=record
    pg=await ctx.new_page()
    start=time.monotonic()
    try:
        generation=lib.generation
        record["performed"]=True
        resp=await pg.goto(url,wait_until="domcontentloaded",timeout=14000)
        if urlsplit(pg.url).path=="/login":
            await lib.check(generation)
            resp=await pg.goto(url,wait_until="domcontentloaded",timeout=12000)
        record["http"]=resp.status if resp else 0
        if not resp or resp.status!=200:
            return
        links=pg.locator("a[href*='/eds/detail/']")
        try:
            await links.first.wait_for(state="attached",timeout=4500)
        except Error:
            record["result"]="no_matching_detail_displayed"
            return
        hits=await links.evaluate_all("(links)=>links.map(a=>[a.href,a.innerText])")
        selected=next((u for u,t in hits if similarity(t,row["title"])>.90),"")
        record["hits"]=len(hits)
        if not selected:
            record["result"]="no_title_match"
            return
        record["detail"]=selected
        resp=await pg.goto(selected,wait_until="domcontentloaded",timeout=12000)
        if not resp or resp.status!=200:
            record["result"]="detail_unavailable"
            return
        listing=pg.locator("a[href*='/auth/outlink']")
        options=await listing.evaluate_all("(links)=>links.map(a=>[a.href,a.innerText])")
        for outlink,label in options:
            if not re.search(r"full.?text|open access|PDF|원문",label,re.I) or re.search(
                    r"복사|구입|신청|loan|request|ordering|patent|USPTO",label,re.I):
                continue
            target=parse_qs(urlsplit(outlink).query).get("targetUrl",[""])[0]
            h=urlsplit(target).hostname or ""
            if (h in DENIED_PUBLISHERS or h.removesuffix(SUFFIX) in KNOWN_PROXY_DENIALS or
                    h in {"doi.org","dx.doi.org","widgets.ebscohost.com","ppubs.uspto.gov"}):
                continue
            record["offered_host"]=h
            if not h:
                continue
            resp=await pg.goto(outlink,wait_until="domcontentloaded",timeout=15000)
            record["outlink_http"]=resp.status if resp else 0
            if not resp or resp.status!=200:
                continue
            if "application/pdf" in resp.headers.get("content-type","").lower():
                data=await asyncio.wait_for(resp.body(),timeout=20)
                if len(data)<=LIMIT and sweep.save(row,"A","library catalogue",data,resp.url):
                    record["result"]="verified"
                    return
            body=await pg.locator("body").inner_text(timeout=4000)
            if DENIAL_TEXT.search(body[:1500]) and len(body)<5500:
                record["result"]="access_challenge"
                return
            if full_article(BeautifulSoup(await pg.content(),"html.parser")) and pg.url not in audit["readers"]:
                audit["readers"].append(pg.url)
            if await browser_pdf(pg,row,sweep,record):
                record["result"]="verified"
                return
        record["result"]="no_verified_fulltext"
    except (Error,TimeoutError) as exc:
        record["result"]=type(exc).__name__
    finally:
        await pg.close()
        sweep.flush()
        await asyncio.sleep(max(0,2-(time.monotonic()-start)))


async def catalogue(sweep):
    from .voice_recovery_browser import render_article
    async with async_playwright() as p:
        browser=await p.chromium.connect_over_cdp("http://127.0.0.1:9222",timeout=5000)
        ctx=browser.contexts[0]
        lib=Library(ctx,sweep.cfg)
        await lib.check()
        pending=[r for r in sweep.targets if not sweep.won(r) and
                 not sweep.audit(r)["routes"].get("A",{}).get("performed")]
        done=0
        async def one(row):
            nonlocal done
            await library_search(sweep,ctx,lib,row)
            done+=1
            if done%25==0:
                print(f"Library catalogue {done}/{len(pending)}",flush=True)
        await pooled(pending,one,2)
        pilots={}
        for row in sweep.targets:
            info=sweep.audit(row)["routes"].get("B",{})
            if info.get("journal_pilot"):
                pilots[row["journal"]]=info.get("result")=="CAPTURE_PRINT"
        for row in sweep.targets:
            a=sweep.audit(row)
            if (sweep.won(row) or not a["readers"] or "B" in a["routes"]
                    or pilots.get(row["journal"]) is False):
                continue
            pilot=row["journal"] not in pilots
            success=await render_article(sweep,ctx,row)
            if pilot:
                a["routes"]["B"]["journal_pilot"]=True
                pilots[row["journal"]]=success


async def related_version(sweep,row):
    """Search bibliographically for an alternative version after the DOI routes."""
    audit=sweep.audit(row)
    routes=audit["routes"]
    if sweep.won(row) or "E" in routes or not row["doi"]:
        return
    a=routes.get("A",{})
    if (a.get("performed") or a.get("catalogue",{}).get("performed")) and ("D" in routes or
            routes.get("B",{}).get("performed")) and "C" in routes:
        return
    slot=sweep.cache[row["itemKey"]]
    names=[(x.get("author") or {}).get("display_name") for x in (slot.get("authorships") or [])]
    author=next((n.split()[-1] for n in names if n),"")
    if not author:
        group=v.read_json(sweep.voice["group_id_state"],{})["group_id"]
        u=f"{sweep.cfg['zotero']['local']}/groups/{group}/items/{row['itemKey']}"
        for attempt in range(3):
            try:
                async with sweep.web.session.get(u,timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    resp.raise_for_status()
                    authors=(await resp.json(content_type=None))["data"]["creators"]
                author=next((a.get("lastName") or a.get("name") for a in authors if a.get("creatorType")=="author"),"") or ""
                break
            except (aiohttp.ClientError,TimeoutError,KeyError,ValueError):
                if attempt==2:
                    raise
    title=row["title"]
    cleaned=" ".join(re.findall(r"[\w-]+",title))
    cp={"query.title":title,"rows":4}
    if author:
        cp["query.author"]=author
    (oc,oj,oe),(cc,cj,ce)=await asyncio.gather(
        sweep.web.json(sweep.cfg["openalex_search"],{"filter":"title.search:"+cleaned,"per-page":5},interval=.13),
        sweep.web.json("https://api.crossref.org/works",cp,interval=.10))
    candidates=[]
    urls=[]
    for w in oj.get("results",[]):
        names=" ".join((a.get("author") or {}).get("display_name","") for a in w.get("authorships",[]))
        if similarity(w.get("display_name"),title)>.90 and (not author or v.normalized(author) in v.normalized(names)):
            candidates.append(v.doi_in(w.get("doi")))
            urls.extend(openalex_urls(w))
    for w in cj.get("message",{}).get("items",[]):
        names=" ".join(a.get("family") or a.get("name") or "" for a in w.get("author",[]))
        if similarity(next(iter(w.get("title") or []),""),title)>.90 and (not author or v.normalized(author) in v.normalized(names)):
            candidates.append(v.doi_in(w.get("DOI")))
            urls.extend(link.get("URL") for link in w.get("link",[]) if link.get("content-type")=="application/pdf")
            for rel in ("has-preprint","is-preprint-of","has-version","is-version-of"):
                candidates.extend(v.doi_in(ref.get("id")) for ref in w.get("relation",{}).get(rel,[])
                                  if ref.get("id-type")=="doi")
    alternate=[doi for doi in distinct(candidates) if doi!=row["doi"]]
    for doi in alternate:
        code,data,error=await sweep.doi_metadata("Unpaywall",doi,interval=.08)
        if not error:
            for loc in data.get("oa_locations") or []:
                urls.extend([loc.get("url_for_pdf"),loc.get("url_for_landing_page")])
    urls=article_urls(urls)
    routes["E"]=dict(mode="alternate version by title and author",ts=now(),query=title,author=author,
                     openalex=oc,crossref=cc,errors=[x for x in (oe,ce) if x],alternate_dois=alternate,urls=urls)
    await sweep.download(row,urls,"E","alternate version search")
    sweep.flush()


async def run(sweep):
    check_prints(sweep)
    await asyncio.gather(catalogue(sweep),pooled(sweep.targets,lambda r:pmc_files(sweep,r),8),
                         enrich(sweep,sweep.targets),batches(sweep,"Semantic Scholar"),batches(sweep,"CORE"),
                         pooled(sweep.targets,lambda r:related_version(sweep,r),12))


async def prefer_originals(sweep):
    async def one(row):
        if sweep.history[row["itemKey"]].get("acquisition")!="CAPTURE_PRINT":
            return
        await pmc_files(sweep,row,replace_print=True)
        for name,record in sweep.cache[row["itemKey"]]["resolvers"].items():
            if sweep.history[row["itemKey"]].get("acquisition")!="CAPTURE_PRINT":
                break
            await sweep.download(row,record.get("urls",[]),"C",name,replace_print=True)
    await pooled(sweep.targets,one,10)


async def last_checks(sweep):
    # Retry the small residue after the service's bulk request window.
    await batches(sweep,"Semantic Scholar")
    for row in sweep.targets:
        if row["doi"] or sweep.won(row):
            continue
        refs=sweep.cache[row["itemKey"]]["resolvers"]
        prev=refs.get("Semantic Scholar",{})
        if prev.get("result")!="service_error":
            continue
        code,j,error=await sweep.web.json(sweep.cfg["oa_resolvers"]["Semantic Scholar"]["search_url"],
                       {"query":row["title"],"fields":"title,openAccessPdf,externalIds","limit":4},interval=1)
        urls=article_urls((w.get("openAccessPdf") or {}).get("url") for w in j.get("data",[])
                          if similarity(w.get("title"),row["title"])>.90)
        refs["Semantic Scholar"]=dict(resolver="Semantic Scholar",http=code,error=error,by_title=True,urls=urls,
                        queried=now(),result="service_error" if error else "urls" if urls else "no_pdf_url")
        await sweep.download(row,urls,"C","Semantic Scholar")
    await prefer_originals(sweep)
    for row in sweep.targets:
        refs=sweep.cache[row["itemKey"]]["resolvers"]
        if refs:
            sweep.audit(row)["routes"].setdefault("C",{"ts":now(),"evidence":"OA metadata"})["sources"]=list(refs)
    sweep.flush(True)
