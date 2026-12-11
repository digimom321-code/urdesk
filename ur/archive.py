import re
from dataclasses import dataclass
from typing import Optional
import httpx

from .errors import Blocked

@dataclass
class ArchiveResult:
    url: str
    status_code: int
    content: bytes
    headers: dict
    snapshot_at: str
    source: str

def _cdx_first(ts_url: str, ts_field: str) -> Optional[tuple]:
    m = re.match(r"^.*\[(\d+)\]$|^(\d+)$", "")
    return None

async def fetch(url: str) -> ArchiveResult | None:
    headers = {"Accept": "application/json;q=0.9, text/plain;q=0.8, */*;q=0.7"}
    timeout = httpx.Timeout(20.0, read=20.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as cli:
        try:
            cdx_url = (
                "https://web.archive.org/cdx/search/cdx?url="
                + httpx.QueryParams({"url": url}) .get("url")
                + "&output=json&filter=statuscode:200&limit=-3"
            )
            r = await cli.get(cdx_url, headers=headers)
            if r.status_code == 200 and r.text.startswith("["):
                arr = r.json()
                if len(arr) >= 2:
                    row = arr[-1]
                    ts = row[1]
                    snap = f"https://web.archive.org/web/{ts}id_/{url}"
                    rr = await cli.get(snap)
                    if rr.status_code == 200 and len(rr.content) >= 500:
                        return ArchiveResult(
                            url=str(rr.url),
                            status_code=rr.status_code,
                            content=rr.content,
                            headers=dict(rr.headers),
                            snapshot_at=ts,
                            source="cdx",
                        )
        except Exception:
            pass
        try:
            r = await cli.get("https://archive.org/wayback/available",
                              params={"url": url})
            if r.status_code == 200:
                js = r.json()
                snap_js = (js or {}).get("archived_snapshots", {}).get("closest") or {}
                if snap_js.get("url") and snap_js.get("timestamp"):
                    ts = snap_js["timestamp"]
                    rr = await cli.get(snap_js["url"])
                    if rr.status_code == 200 and len(rr.content) >= 500:
                        return ArchiveResult(str(rr.url), rr.status_code, rr.content,
                                             dict(rr.headers), ts, "wayback-available")
        except Exception:
            pass
        try:
            r = await cli.get(f"https://timetravel.mementoweb.org/api/json/{url}",
                              headers=headers)
            if r.status_code == 200:
                js = r.json()
                memento_uri = js.get("closest") or js.get("closest_snapshot") or \
                              ((js.get("mementos") or {}).get("closest") or {}).get("uri")
                ts = str(((js.get("mementos") or {}).get("datetime")) or js.get("datetime") or "")
                if memento_uri:
                    rr = await cli.get(memento_uri)
                    if rr.status_code == 200 and len(rr.content) >= 500:
                        return ArchiveResult(str(rr.url), rr.status_code, rr.content,
                                             dict(rr.headers), ts, "timetravel")
        except Exception:
            pass
    return None
