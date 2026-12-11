import re
from typing import Tuple
from bs4 import BeautifulSoup

_LOGIN_MARKERS = [
    "로그인 후", "회원만 볼 수", "sign in to continue",
    "subscribe to read", "구독자 전용", "유료회원",
]
_EMPTY_MARKERS = ["결과가 없습니다", "검색 결과가 없습니다", "no results", "not found", "no posts"]
_RATE_MARKERS = ["ANOMALY_TEMPORARY_BLOCK", "이용량이 많아", "too many requests", "rate limit exceeded"]
_SHELL_MARKERS = [("lbox", 'data-viewer-type="paragraph"'), ("lbox", "lbox-pdp-main-container")]


def _tag_strip(body: str) -> str:
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def check(body: str, content_type: str) -> Tuple[bool, str]:
    ct = (content_type or "").lower()
    if "json" in ct:
        return False, ""
    txt = (body or "")
    low = txt.lower()
    for m in _LOGIN_MARKERS:
        if m in txt or m in low:
            return True, f"login-marker:{m}"
    for m in _EMPTY_MARKERS:
        if m in txt or m in low:
            return True, f"empty-marker:{m}"
    for m in _RATE_MARKERS:
        if m.lower() in low:
            return True, f"rate-marker:{m}"
    for site, need in _SHELL_MARKERS:
        if site in low and need not in txt:
            return True, f"shell-missing:{need}"
    plain = _tag_strip(txt)
    if len(plain) < 500:
        return True, "too-short-body"
    links = len(BeautifulSoup(txt, "html.parser").find_all("a"))
    if links and len(plain) / links > 1200 and len(plain) < 3000:
        return True, "sparse-link-density"
    return False, ""
