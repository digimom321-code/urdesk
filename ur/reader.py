import os
from dataclasses import dataclass
import httpx

from .errors import Blocked

@dataclass
class ReaderResult:
    url: str
    status_code: int
    content: str
    headers: dict

async def fetch(url: str) -> ReaderResult | None:
    headers = {
        "X-Return-Format": "markdown",
        "Accept": "text/html,text/plain,*/*",
    }
    key = os.environ.get("JINA_KEY")
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
            resp = await cli.get(f"https://r.jina.ai/{url}", headers=headers)
            txt = resp.text.strip()
            if resp.status_code == 200 and len(txt) >= 400:
                return ReaderResult(url=str(resp.url), status_code=resp.status_code,
                                    content=txt, headers=dict(resp.headers))
    except Exception:
        pass
    base = os.environ.get("READER_SELF_BASE")
    if base:
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
                resp = await cli.post(base.rstrip("/") + "/", json={"url": url})
                txt = resp.text.strip()
                if resp.status_code == 200 and len(txt) >= 400:
                    return ReaderResult(url=url, status_code=resp.status_code,
                                        content=txt, headers=dict(resp.headers))
        except Exception:
            pass
    return None
