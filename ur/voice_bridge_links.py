"""Resolve item-specific publisher links advertised by the catalogue or publisher."""

import re
from html import unescape
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from .paths import LIBRARY_HOST as LIBRARY


PUBLIC_HOSTS = {
    "Elsevier": {"www.sciencedirect.com", "sciencedirect.com", "linkinghub.elsevier.com",
                 "api.elsevier.com", "www.jvoice.org", "www.cell.com"},
    "OUP": {"academic.oup.com"},
    "RoyalSociety": {"royalsocietypublishing.org", "www.royalsocietypublishing.org"},
}



def proxy_host(cfg, group):
    return cfg["outlink_bridge"]["proxy_hosts"][group]


def web_parts(url):
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(unescape(url.strip()))
        if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.port not in (80, 443, None)
                or "\\" in parts.netloc):
            return None
        return parts
    except ValueError:
        return None


def normalize_pii(cfg, value):
    """Accept a PII or an Elsevier title URL carrying the PII, never a numeric PMID."""
    if not isinstance(value, str):
        return ""
    pattern = cfg["voice_sources"]["elsevier_pii"]
    legacy_pattern = cfg["outlink_bridge"]["legacy_elsevier_pii"]
    parts = web_parts(value)
    if parts:
        if parts.hostname not in PUBLIC_HOSTS["Elsevier"] | {proxy_host(cfg, "Elsevier")}:
            return ""
        # Inspect path components and explicit PII query parameters, not arbitrary values.
        candidates = unquote(parts.path).split("/")
        for key, vals in parse_qs(parts.query).items():
            if key.casefold() == "pii":
                candidates.extend(vals)
    else:
        candidates = [unquote(value.strip())]
    for candidate in candidates:
        token = re.sub(r"^(?:PII[:=]|1-s2\.0-)", "", candidate, flags=re.I)
        token = re.sub(r"-main\.pdf$", "", token, flags=re.I)
        if re.fullmatch(pattern, token, re.I) or re.fullmatch(legacy_pattern, token, re.I):
            return re.sub(r"[-()]", "", token).upper()
    return ""


def catalogue_url(cfg, query):
    bridge = cfg["outlink_bridge"]
    return bridge["catalogue"] + "?" + urlencode(dict(bridge["search_params"], q=query))


def build_outlink(cfg, dbid, an, target_url):
    """Assemble the EDS clink, encoding its entire target URL as one query value."""
    bridge = cfg["outlink_bridge"]
    params = dict(bridge["clink_params"])
    params.update(zip(bridge["clink_item_parameters"], (dbid, an), strict=True))
    params["text"] = bridge["clink_text"]
    params[bridge["clink_target_parameter"]] = target_url
    return bridge["clink"] + "?" + urlencode(params, quote_via=quote)


def eds_identifiers(detail_url, cfg=None):
    parts = web_parts(urljoin("https://" + LIBRARY, detail_url or ""))
    if not parts or parts.hostname != LIBRARY:
        return None
    pattern = (cfg or {}).get("outlink_bridge", {}).get("detail_path_regex", r"/eds/detail/([A-Za-z0-9.-]+)_([A-Za-z0-9_.-]+)")
    match = re.fullmatch(pattern, unquote(parts.path).rstrip("/"))
    return match.groups() if match else None


def proxy_article_url(cfg, group, url):
    """Map a publisher URL onto its same publisher's verified proxy."""
    parts = web_parts(url)
    if not parts or group not in PUBLIC_HOSTS:
        return ""
    expected = proxy_host(cfg, group)
    if group == "Elsevier" and parts.hostname not in {expected, "www.sciencedirect.com", "sciencedirect.com"}:
        pii = normalize_pii(cfg, url)
        return ("https://" + expected + cfg["voice_sources"]["sciencedirect_article"].format(pii=pii)) if pii else ""
    if parts.hostname not in PUBLIC_HOSTS[group] | {expected} or parts.path in {"", "/"}:
        return ""
    return urlunsplit(("https", expected, parts.path, parts.query, ""))


def metadata_sources(slot, meta, previous, crossref):
    audit = slot.get("automatic_recovery", {})
    stored = audit.get("routes", {}).get("Crossref", {})
    urls = [stored.get("landing"), *(stored.get("urls") or [])]
    work = crossref.get("message", crossref)
    urls.append(((work.get("resource") or {}).get("primary") or {}).get("URL"))
    urls.extend(link.get("URL") for link in work.get("link") or [] if isinstance(link, dict))
    urls.extend([meta.get("url"), previous.get("source"), previous.get("previous_source")])
    locations = [slot.get("primary_location"), slot.get("best_oa_location"), *(slot.get("locations") or [])]
    for loc in locations:
        if isinstance(loc, dict):
            urls.extend([loc.get("landing_page_url"), loc.get("pdf_url")])
    return [url for url in urls if isinstance(url, str) and url]


def publisher_targets(cfg, group, doi, slot, meta, previous, crossref=None):
    """Return a landing and any known PDF endpoint, both on the verified proxy."""
    doi = (doi or "").strip().lower()
    if group not in PUBLIC_HOSTS:
        return "", ""
    crossref = crossref or {}
    work = crossref.get("message", crossref)
    if work.get("DOI") and work["DOI"].lower() != doi:
        crossref, work = {}, {}
    urls = metadata_sources(slot or {}, meta or {}, previous or {}, crossref)
    bridge = cfg["outlink_bridge"]
    base = "https://" + proxy_host(cfg, group)
    if group == "Elsevier":
        alt = work.get("alternative-id") or []
        alternatives = alt if isinstance(alt, list) else [alt]
        routes = (slot or {}).get("automatic_recovery", {}).get("routes", {})
        detail = routes.get("A", {}).get("catalogue", {}).get("detail")
        ids = eds_identifiers(detail, cfg)
        catalogue_pii = ids[1] if ids and ids[0] == "edselp" else ""
        for source in [*alternatives, *urls, catalogue_pii]:
            pii = normalize_pii(cfg, source)
            if pii:
                return (base + cfg["voice_sources"]["sciencedirect_article"].format(pii=pii),
                        base + bridge["sciencedirect_pdf"].format(pii=pii))
        return "", ""
    landing = pdf = ""
    for url in urls:
        mapped = proxy_article_url(cfg, group, url)
        if not mapped:
            continue
        path = unquote(urlsplit(mapped).path).lower()
        # A component DOI can share all but its final path components with the parent article.
        if group == "RoyalSociety" and doi.count("/") > 1 and doi not in path:
            continue
        if pdf_path(path):
            pdf = pdf or mapped
        else:
            landing = landing or mapped
    if not landing and doi:
        encoded = quote(doi, safe="/")
        if group == "RoyalSociety" and doi.startswith("10.1098/"):
            landing = base + bridge["rs_lookup"].format(doi=encoded)
        elif group == "OUP" and (match := re.match(r"10\.1093/([a-z0-9_-]+)/", doi)):
            landing = base + bridge["oup_lookup"].format(journal=match[1], doi=encoded)
    return landing, pdf


def pdf_path(path):
    path = path.lower()
    return any(part in path for part in ("/article-pdf/", "/doi/pdf/", "/content/pdf/")) or path.endswith((".pdf", "/pdfft"))


def advertised_pdf(cfg, group, landing_url, metadata_hrefs, visible_hrefs=()):
    """Use same-publisher metadata and visible article PDF links in publisher order."""
    links = []
    for href in [*metadata_hrefs, *visible_hrefs]:
        if not isinstance(href, str) or not href.strip() or href.lstrip().startswith("#"):
            continue
        mapped = proxy_article_url(cfg, group, urljoin(landing_url, href))
        if mapped and mapped not in links:
            links.append(mapped)
    return links


def select_outlink(cfg, group, detail_url, links, doi=""):
    """Select an EDS-provided full-text clink for the selected bibliographic record."""
    ids = eds_identifiers(detail_url, cfg)
    if not ids or group not in PUBLIC_HOSTS:
        return ""
    bridge = cfg["outlink_bridge"]
    endpoint = urlsplit(bridge["clink"])
    expected = dict(bridge["clink_params"])
    expected.update(zip(bridge["clink_item_parameters"], ids))
    for href in links:
        if not isinstance(href, str) or not href:
            continue
        full = urljoin(urljoin("https://" + LIBRARY, detail_url), unescape(href))
        parts = web_parts(full)
        if not parts or (parts.scheme, parts.hostname, parts.path) != (endpoint.scheme, endpoint.hostname, endpoint.path):
            continue
        params = parse_qs(parts.query)
        if any(params.get(key) != [value] for key, value in expected.items()):
            continue
        targets = params.get(bridge["clink_target_parameter"], [])
        target = web_parts(targets[0]) if len(targets) == 1 else None
        if not target or target.path in {"", "/"}:
            continue
        label = " ".join(params.get("text", []))
        if re.search(r"loan|request|ordering|purchase|document delivery|복사|구입|신청", label, re.I):
            continue
        if target.hostname in PUBLIC_HOSTS[group] | {proxy_host(cfg, group)}:
            return full
        if doi and target.hostname in {"doi.org", "dx.doi.org"} and unquote(target.path[1:]).lower() == doi.lower():
            return full
    return ""
