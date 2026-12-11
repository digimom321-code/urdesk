"""Identify unresolved items affected by the earlier publisher proxy gates."""

import re
from collections import defaultdict
from datetime import datetime
from urllib.parse import urlsplit

from .paths import PROXY_HOST


_PROXIES = {
    f"www-sciencedirect-com.{PROXY_HOST}": "Elsevier",
    f"academic-oup-com.{PROXY_HOST}": "OUP",
    f"royalsocietypublishing-org.{PROXY_HOST}": "RoyalSociety",
}
_LANDINGS = {
    "www.sciencedirect.com": "Elsevier", "www.jvoice.org": "Elsevier",
    "linkinghub.elsevier.com": "Elsevier", "www.cell.com": "Elsevier",
    "academic.oup.com": "OUP", "royalsocietypublishing.org": "RoyalSociety",
}
_OTHER_OLD_LANES = {
    "pubs.aip.org", "journals.sagepub.com", "onlinelibrary.wiley.com",
    "link.springer.com", "www.tandfonline.com", "ieeexplore.ieee.org",
}
_OTHER_ELSEVIER = {
    "www.thelancet.com", "www.diabetesresearchclinicalpractice.com",
    "www.academicpedsjnl.net",
}
_PII = re.compile(r"S\d{4}-?\d{3}[\dX]\(?\d{2}\)?-?\d{5}-?[\dX]", re.I)


def _host(url):
    try:
        return (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""


def _doi_group(doi):
    if doi.startswith(("10.1016/", "10.1006/")):
        return "Elsevier"
    if doi.startswith("10.1093/"):
        return "OUP"
    if doi.startswith("10.1098/"):
        return "RoyalSociety"
    return None


def _denials(entries):
    for entry in entries:
        if (entry.get("failure") or entry.get("status")) == "FAIL_HTTP_403":
            yield _host(entry.get("source"))
        for attempt in entry.get("attempts", []):
            if attempt.get("status") == 403:
                yield (attempt.get("domain") or _host(attempt.get("url"))).lower()


def _prior_url_lane(row, slot, previous):
    """Replay the URL precedence that populated the previous gated proxy lanes."""
    locations = [slot.get("primary_location"), slot.get("best_oa_location"), *(slot.get("locations") or [])]
    urls = [url for loc in locations if isinstance(loc, dict)
            for url in (loc.get("pdf_url"), loc.get("landing_page_url")) if url]
    urls.extend([row.get("url"), previous.get("source")])
    for url in urls:
        host = _host(url)
        if host in _OTHER_OLD_LANES:
            return None, None
        if host in {"www.jvoice.org", "linkinghub.elsevier.com"} and not _PII.search(urlsplit(url).path):
            continue
        if host in _LANDINGS:
            return _LANDINGS[host], host
    # This publisher had a DOI template even for items without a cached landing.
    if (row.get("doi") or "").lower().startswith("10.1098/"):
        return "RoyalSociety", "royalsocietypublishing.org"
    return None, None


def _histories(records):
    result = defaultdict(list)
    if isinstance(records, dict):
        for key, rows in records.items():
            result[key].extend(rows if isinstance(rows, (list, tuple)) else [rows])
    else:
        for record in records:
            if record.get("itemKey") and not record.get("event"):
                result[record["itemKey"]].append(record)
    return result


def bridge_cohort_audit(rows, records, cache):
    """Classify queue rows from chronological ledger records and keyed OA cache entries.

    Return (eligible, weaker). Only eligible rows belong to this collection pass.
    The weaker map preserves counts for direct publisher denials and publisher identity.
    """
    histories = _histories(records)
    denied_groups = set()
    probe_dates = []
    for entries in histories.values():
        for entry in entries:
            if not entry.get("proxy_probe") or not entry.get("ts"):
                continue
            for host in _denials([entry]):
                group = _PROXIES.get(host)
                if group:
                    denied_groups.add(group)
                    probe_dates.append(datetime.fromisoformat(entry["ts"]))
    start = min(probe_dates) if probe_dates else None
    selected, weaker = {}, {}
    queue = rows.values() if isinstance(rows, dict) else rows
    for row in queue:
        key = row["itemKey"]
        entries = histories.get(key, [])
        if not entries or entries[-1].get("status") != "UNSOLVED":
            continue
        doi = (entries[-1].get("doi") or row.get("doi") or "").lower()
        slot = cache.get(key) or {}
        loc = (slot.get("primary_location") or {}).get("source") or {}
        org = (loc.get("host_organization_name") or "").lower()
        if doi.startswith(("10.1121/", "10.1063/")) or "aip publishing" in org:
            continue
        denials = set(_denials(entries))
        group = next((group for host, group in _PROXIES.items() if host in denials), None)
        if group:
            selected[key] = dict(group=group, basis="individual_proxy_403")
            continue
        inherited = next((_PROXIES.get(_host(e.get("source"))) for e in entries
                          if e.get("failure") == "PROXY_PROBE_FAILED" and _host(e.get("source")) in _PROXIES), None)
        if inherited:
            selected[key] = dict(group=inherited, basis="inherited_proxy_probe_403")
            continue
        before = [e for e in entries if e.get("ts") and start and datetime.fromisoformat(e["ts"]) < start]
        previous = before[-1] if before else {}
        if previous.get("status") in {"FAILED_FINAL", "NEED_HUMAN"}:
            lane, host = _prior_url_lane(dict(row, doi=doi), slot, previous)
            if lane and lane in denied_groups:
                basis = "cell_lane_sciencedirect_fallback" if host == "www.cell.com" else "prior_proxy_lane_gated"
                selected[key] = dict(group=lane, basis=basis)
                continue
        routes = (slot.get("automatic_recovery") or {}).get("routes") or entries[-1].get("route_evidence") or {}
        host = _host((routes.get("Crossref") or {}).get("landing"))
        group = _LANDINGS.get(host)
        prior_gate = any(e.get("status") == "NEED_HUMAN" and e.get("source") == group for e in before)
        missed_landing = (routes.get("A") or {}).get("result") == "no_eligible_landing"
        if group and group in denied_groups and (prior_gate or missed_landing):
            basis = "publisher_gate_with_crossref_landing" if prior_gate else "denied_landing_with_crossref"
            selected[key] = dict(group=group, basis=basis)
            continue
        group = group or _doi_group(doi)
        if group:
            matched = any(_LANDINGS.get(h) == group or (group == "Elsevier" and h in _OTHER_ELSEVIER) for h in denials)
            weaker[key] = dict(group=group, basis="publisher_direct_403_only" if matched else "publisher_only")
    return selected, weaker


def bridge_cohort(rows, records, cache):
    return bridge_cohort_audit(rows, records, cache)[0]
