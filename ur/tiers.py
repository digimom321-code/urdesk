from enum import IntEnum
import re

class Tier(IntEnum):
    PLAIN = 0
    IMPERSONATE = 1
    FEED = 2
    READER = 3
    ARCHIVE = 4
    BROWSER = 5
    SOLVER = 6
    CAPTCHA = 7
    MANUAL = 8

_STATUS_BLOCKED = {401, 403, 407, 429, 451} | set(range(500, 600))
_MARKERS = [
    b"Just a moment", b"cf-chl", b"px-captcha", b"datadome",
    b"Access Denied", b"Enable JavaScript", b"captcha-delivery",
    b"__cf_chl", b"challenge-platform",
]

def is_blocked(status: int, body: bytes, content_type: str = "") -> bool:
    if status >= 400 or status in _STATUS_BLOCKED:
        return True
    low = (body or b"").lower()
    if any(m.lower() in low for m in _MARKERS):
        return True
    if status != 200:
        return False
    ct = (content_type or "").lower()
    stripped_len = len(re.sub(rb"\s+", b"", body or b""))
    if "json" in ct or "xml" in ct or "rss" in ct:
        return stripped_len < 32
    if "markdown" in ct or ct.startswith("text/"):
        return len(body or b"") < 400
    if "html" in ct:
        return len(body or b"") < 2048 and b"<" not in (body or b"")
    return False
