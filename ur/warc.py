import gzip, hashlib, io, os
from pathlib import Path
from datetime import datetime, timezone

try:
    from warcio.warcwriter import WARCWriter
    from warcio.archiveiterator import ArchiveIterator
except Exception:
    WARCWriter = None
    ArchiveIterator = None


def _dir() -> Path:
    d = Path(os.environ.get("WARC_DIR", "~/.ur/warc")).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def write(url: str, status: int, body: bytes, content_type: str,
          tier: int, proxy: str | None, job_id: str = "") -> dict:
    if isinstance(body, str):
        body = body.encode()
    sha = hashlib.sha256(body).hexdigest()
    path = _dir() / f"{job_id or 'adhoc'}-{sha[:12]}.warc.gz"
    payload = io.BytesIO()
    if WARCWriter:
        w = WARCWriter(payload, gzip=True)
        rec = w.create_warc_record(url, "response",
                                   payload=io.BytesIO(body),
                                   warc_headers_dict={
                                       "X-UR-Tier": str(tier),
                                       "X-UR-Proxy": proxy or "",
                                       "X-UR-SHA256": sha,
                                       "Content-Type": content_type or "application/octet-stream",
                                   },
                                   http_headers=_mk_headers(status, body, content_type))
        w.write_record(rec)
    else:
        gz = gzip.GzipFile(fileobj=payload, mode="wb")
        gz.write(b"WARC/1.0\r\n")
        gz.write(f"WARC-Type: response\r\nWARC-Target-URI: {url}\r\n".encode())
        gz.write(f"X-UR-Tier: {tier}\r\nX-UR-Proxy: {proxy or ''}\r\nX-UR-SHA256: {sha}\r\n".encode())
        gz.write(f"Content-Type: {content_type}\r\n\r\n".encode())
        gz.write(body)
        gz.close()
    with open(path, "ab") as fh:
        fh.write(payload.getvalue())
    return {"sha256": sha, "warc": str(path)}


def _mk_headers(status: int, body: bytes, content_type: str):
    try:
        from warcio.statusandheaders import StatusAndHeaders
        return StatusAndHeaders(f"{status} OK", [("Content-Type", content_type or ""),
                                                ("Content-Length", str(len(body)))],
                                protocol="HTTP/1.0")
    except Exception:
        return None


def replay(path: str, sha: str) -> bytes | None:
    try:
        raw = open(path, "rb").read()
    except Exception:
        return None
    try:
        for rec in ArchiveIterator(io.BytesIO(raw)):
            if rec.http_headers:
                st = rec.http_headers.get_statuscode()
                if st == "200":
                    hdrs = rec.rec_headers.get_header("X-UR-SHA256")
                    if hdrs == sha:
                        return rec.content_stream().read()
            elif rec.rec_headers.get_header("X-UR-SHA256") == sha:
                return rec.content_stream().read()
    except Exception:
        pass
    return None
