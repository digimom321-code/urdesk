import re
from typing import Optional, Tuple

def route(url: str) -> Optional[Tuple[str, str]]:
    """(method_hint, transformed_url)"""
    parsed = re.match(r"^https?://([^/?#]+)(/[^?#]*)?", url)
    if not parsed:
        return None
    host = parsed.group(1).lower()
    path = parsed.group(2) or "/"
    if host.endswith(("reddit.com", "old.reddit.com")):
        if "/comments/" in path:
            return ("GET", url.rstrip("/") + ".json")
        m = re.match(r"^(/(?:r)/[^/]+)/?$", path)
        if m:
            return ("GET", f"https://{host}{m.group(1)}.json?limit=100")
        return ("GET", url + ".json" if not url.endswith(".json") else url)
    if host == "news.ycombinator.com":
        m = re.search(r"[?&]id=(\d+)", url)
        if m:
            return ("GET", f"https://hn.algolia.com/api/v1/items/{m.group(1)}")
        return None
    if host.endswith("github.com"):
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 2:
            owner, repo = parts[0], parts[1]
            if len(parts) == 2:
                return ("GET", f"https://api.github.com/repos/{owner}/{repo}")
            if len(parts) >= 4 and parts[2] == "blob":
                rest = "/".join(parts[3:])
                return ("GET", f"https://raw.githubusercontent.com/{owner}/{repo}/{rest}")
        return None
    if host.endswith("arxiv.org"):
        m = re.search(r"/abs/([^/#?]+)", url)
        if m:
            ident = m.group(1)
            return ("GET", f"http://export.arxiv.org/api/query?id_list={ident}")
        return None
    if "pubmed.ncbi.nlm.nih.gov" in host:
        m = re.search(r"/(\d+)", url)
        if m:
            pmid = m.group(1)
            return ("GET",
                    "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pubmed"
                    f"&id={pmid}&rettype=abstract&retmode=xml")
        return None
    if "@" in path:
        handle = path.split("@")[1].split("/")[0]
        base = f"https://{host}"
        return ("GET", f"{base}/api/v1/accounts/lookup?acct={handle}")
    if host.endswith("t.me"):
        ch = path.lstrip("/").rstrip("/")
        if ch:
            return ("GET", f"https://t.me/s/{ch}")
        return None
    if path.count("/") >= 2 and path.startswith("/wiki/"):
        title = path[len("/wiki/"):]
        return ("GET", f"https://{host}/w/index.php?title={title}&action=raw")
    if "verb=" in url.lower():
        return ("GET", url)
    if url.lower().endswith(".json"):
        return ("GET", url)
    return None
