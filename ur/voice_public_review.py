"""Reconcile this wave's fetched files and canonical identifiers without changing prior ledger rows."""

import re
from pathlib import Path

import requests

from . import voice as v
from .voice_public import HELD, LANES, WAVE, Journal, author_retry, deferred_pdfs, final_reason, similarity
from .voice_recovery import now


def resolve_identifier(row):
    doi = row["doi"]
    if doi and not ("(sici)" in doi and "<" not in doi):
        return ""
    try:
        response = requests.get("https://api.crossref.org/works",
            params={"query.title":row["title"],"rows":4,"select":"DOI,title,published"},timeout=16)
        response.raise_for_status()
        records = response.json()["message"]["items"]
    except (requests.RequestException, ValueError, KeyError):
        return ""
    for work in records:
        title = (work.get("title") or [""])[0]
        date = work.get("published", {}).get("date-parts", [[]])[0]
        ident = work.get("DOI") or ""
        if (similarity(row["title"],title) > .97 and date and str(date[0]) == row["year"]
                and (not doi or ident.casefold().startswith(doi.casefold()))):
            return ident.casefold()
    return ""


def review(cfg):
    journal = Journal(cfg)
    corrected = 0
    for row in journal.targets:
        key = row["itemKey"]
        original = journal.history[key]
        if original.get("wave") != WAVE:
            continue
        entry = dict(original)
        confirmed = entry.get("confirmed_doi") or resolve_identifier(row)
        if confirmed:
            row["doi"] = confirmed
            entry["confirmed_doi"] = confirmed
        previous_doi = entry.get("doi") or ""
        repeat = None
        if entry["status"] in HELD:
            path = Path(entry["path"])
            if not path.is_file() or v.digest(path) != entry["sha256"]:
                raise ValueError(f"파일 재검증 실패 {key}")
            proof = {}
            verdict, preprint = journal.identity(row, path.read_bytes(), entry.get("source_url",""),
                                                 entry.get("version","article"), proof)
            if verdict != "PASS_MATCH":
                repeat = entry["lane"]
                item = dict(lane=repeat, verdict=verdict, sha256=entry["sha256"], source_url=entry["source_url"],
                            old_path=str(path), disposition=entry.get("file_disposition"), ts=now())
                entry["file_review"] = [*entry.get("file_review", []), item]
                for field in ("source_url","resolver","acquisition","version","file_disposition","lane","reason_code"):
                    entry.pop(field,None)
                entry.update(status="UNSOLVED",path=None,size=0,sha256=None,source=None)
            elif preprint and entry["status"] != "SECURED_PREPRINT":
                entry.update(status="SECURED_PREPRINT",version="preprint")
            if verdict == "PASS_MATCH":
                if proof.get("document_version") and not preprint:
                    entry["version"] = proof["document_version"]
                if "title_note" in proof:
                    entry["title_note"] = proof["title_note"]
                if "abstract_coverage" in proof:
                    entry["abstract_coverage"] = proof["abstract_coverage"]
        elif previous_doi != row["doi"]:
            repeat = "F"
        if repeat and previous_doi != row["doi"]:
            repeat = "F"
        if entry["status"] == "UNSOLVED" and entry.get("file_review"):
            for item in entry["file_review"]:
                sha = item["sha256"]
                prior = Path(item["old_path"]).resolve()
                archived = journal.stage / "_quarantine" / (sha + ".pdf")
                path = archived if archived.is_file() else prior
                if not path.is_file() or v.digest(path) != sha:
                    continue
                data = path.read_bytes()
                proof = {}
                check, pre = journal.identity(row, data, item["source_url"], "article", proof)
                if check != "PASS_MATCH":
                    continue
                if path == archived and prior.parent == journal.stage and not prior.exists():
                    path.rename(prior)
                    path = prior
                if item["disposition"] == "SECURED" and path.parent != journal.stage:
                    continue
                if item["disposition"] == "DUPLICATE" and path.parent == archived.parent:
                    continue
                which = item["lane"]
                ev = dict(entry.get("new_lane_evidence", {}))
                if any(ch not in ev for ch in LANES[:LANES.index(which)]):
                    continue
                ev = {k:x for k,x in ev.items() if LANES.index(k)<=LANES.index(which)}
                log = dict(ev.get(which, {}))
                log["retained_pdf_rechecked"] = dict(proof, url=item["source_url"], sha256=sha)
                log["ts"] = now()
                ev[which] = log
                entry.update(status="SECURED_PREPRINT" if pre else item["disposition"], lane=which, source=which,
                             resolver=which, source_url=item["source_url"], path=str(path), sha256=sha,
                             size=len(data), acquisition="PASS_MATCH", file_disposition=item["disposition"],
                             version="preprint" if pre else "article", new_lane_evidence=ev)
                repeat = None
                break
        if not repeat and entry["status"] == "UNSOLVED":
            skips = [p["url"] for p in entry.get("new_lane_evidence",{}).get("G",{}).get("pdfs",[])
                     if (p.get("http")==429 and not p.get("cdp_after") and "cdp_http" not in p)
                     or p.get("verdict")=="FAIL_RENDER"]
            if skips:
                entry["pending_public_pdf_retry"] = list(dict.fromkeys(skips))
                repeat = "G"
        if repeat:
            ev = entry.get("new_lane_evidence", {})
            rerun = set(LANES[LANES.index(repeat):])
            entry["new_lane_evidence"] = {lane:value for lane,value in ev.items() if lane not in rerun}
            entry["attempted_lanes"] = [lane for lane in entry.get("attempted_lanes",[]) if lane not in rerun]
        elif entry["status"] == "UNSOLVED":
            ev = entry.get("new_lane_evidence", {})
            if (all(lane in ev for lane in LANES) and not deferred_pdfs(entry)
                    and not author_retry(ev, row["title"], journal.author_index.get(key))):
                entry["reason_code"] = final_reason(journal, row, ev)
        entry["doi"] = row["doi"]
        if entry != original:
            entry["ts"] = now()
            v.append_ledger(cfg["voice"]["ledger"],entry)
            journal.history[key] = entry
            corrected += 1
            print(key, entry["status"], "recheck=" + str(repeat), flush=True)
    retained = {Path(e["path"]).resolve() for records in (journal.baseline, journal.history)
                for e in records.values() if e.get("path") and e["status"] in HELD}
    for entry in journal.history.values():
        for item in entry.get("file_review", []):
            p = Path(item["old_path"]).resolve()
            if (item["disposition"] != "SECURED" or p.parent != journal.stage or p in retained
                    or not p.is_file() or v.digest(p) != item["sha256"]):
                continue
            dest = journal.stage / "_quarantine" / (item["sha256"] + ".pdf")
            dest.parent.mkdir(exist_ok=True)
            if not dest.exists():
                p.rename(dest)
    print(f"review appends={corrected}",flush=True)


if __name__ == "__main__":
    cfg = v.config()
    with v.acquisition_lock(cfg):
        review(cfg)
