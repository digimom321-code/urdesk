from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

_DROP = {"utm_source","utm_medium","utm_campaign","utm_term","utm_content",
         "utm_id","utm_referrer","fbclid","gclid","ref","spm"}

def canonical(url: str) -> str:
    s = urlsplit(url.strip())
    host = s.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    q = [(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True) if k.lower() not in _DROP]
    path = s.path.rstrip("/")
    return urlunsplit((s.scheme, host, path, urlencode(q), ""))

def domain_of(url: str) -> str:
    h = urlsplit(url.strip()).netloc.lower()
    return h[4:] if h.startswith("www.") else h
