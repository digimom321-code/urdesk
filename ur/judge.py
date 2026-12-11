"""응답 판정 — 마커 기반. 호스트별 확장 가능.

판정값: PASS / RATE / MAINT / CAPTCHA / LOGIN / SHELL / EMPTY
RATE·MAINT·SHELL·EMPTY 는 재시도 가능(retryable), 나머지는 사람이 봐야 한다.
"""
from __future__ import annotations
import json, pathlib, re
from dataclasses import dataclass

from bs4 import BeautifulSoup

HOME = pathlib.Path.home() / ".ur"
USER_MARKERS = HOME / "markers.json"

DEFAULTS = {
    "RATE": ["ANOMALY", "요청이 너무 많", "잠시 후 다시", "Too Many Requests", "429"],
    "MAINT": ["서비스 이용에 불편을 드려", "작업이 완료되어", "정상화 될 수 있도록",
              "점검 중입니다", "maintenance", "일시적으로 사용할 수 없"],
    "CAPTCHA": ["captcha", "자동입력 방지", "로봇이 아닙니다", "Turnstile", "보안문자"],
    "LOGIN": ["비밀번호를 입력", "로그인이 필요", "로그인 후 이용"],
}
RETRYABLE = {"RATE", "MAINT", "SHELL", "EMPTY"}
MIN_BODY = 40
# 기본 한국어 문구는 활용 어미 앞에서 끊긴다 (예: "로그인이 필요합니다").
KOREAN_PHRASES = {m for markers in DEFAULTS.values() for m in markers if not m.isascii()}


@dataclass
class Judgement:
    verdict: str
    reason: str
    retryable: bool
    marker: str | None = None

    @property
    def ok(self) -> bool:
        return self.verdict == "PASS"

    def __str__(self) -> str:
        m = f" [{self.marker}]" if self.marker else ""
        return f"{self.verdict}:{self.reason}{m}"


def _markers(host: str | None) -> dict[str, list[str]]:
    out = {k: list(v) for k, v in DEFAULTS.items()}
    if host == "lbox.kr":
        out["RATE"].insert(0, "ANOMALY_TEMPORARY_BLOCK")
    try:
        extra = json.loads(USER_MARKERS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if isinstance(extra, dict):
        # "*"는 모든 호스트가 공유하는 마커다.
        for key in ("*", host):
            group = extra.get(key)
            if isinstance(group, dict):
                for category, markers in group.items():
                    if category in out and isinstance(markers, list):
                        out[category].extend(m for m in markers if isinstance(m, str) and m)
    return out


def _is_problem_json(content_type: str) -> bool:
    return content_type.partition(";")[0].strip().lower() == "application/problem+json"


async def page_source(page, response) -> str:
    if response is not None and _is_problem_json(response.headers.get("content-type", "")):
        return await response.text()
    return await page.content()


def _problem_429(data: str) -> bool:
    try:
        problem = json.loads(data)
    except (ValueError, RecursionError):
        return False
    return isinstance(problem, dict) and problem.get("status") == 429


def _rate_429(html: str) -> bool:
    if "429" not in html:
        return False
    if html.lstrip().startswith("{"):
        return _problem_429(html)
    if "<" not in html:
        return False
    soup = BeautifulSoup(html, "lxml")
    title = soup.head and soup.head.find("title", recursive=False)
    if title and re.search(r"\b429\b", title.get_text()):
        return True
    return any(_is_problem_json(script["type"]) and _problem_429(script.string or "")
               for script in soup.find_all("script", type=True))


def _matches(html: str, marker: str, category: str) -> bool:
    if category == "RATE" and marker == "429":
        return _rate_429(html)
    if marker not in html:
        return False
    left = r"(?<!\w)" if re.match(r"\w", marker[0]) else ""
    suffix = r"[가-힣]*" if marker in KOREAN_PHRASES else ""
    right = r"(?!\w)" if re.match(r"\w", marker[-1]) else ""
    return re.search(left + re.escape(marker) + suffix + right, html) is not None


def classify(html: str, body_len: int, need_root: str | None = None,
             host: str | None = None) -> Judgement:
    if body_len < MIN_BODY:
        if _rate_429(html):
            return Judgement("RATE", "marker hit", True, "429")
        return Judgement("EMPTY", f"body {body_len}", True)
    mk = _markers(host)
    for cat in ("RATE", "MAINT", "CAPTCHA"):
        for m in mk.get(cat, []):
            if _matches(html, m, cat):
                return Judgement(cat, "marker hit", cat in RETRYABLE, m)
    logins = [m for m in dict.fromkeys(mk["LOGIN"]) if _matches(html, m, "LOGIN")]
    if len(logins) >= 2:
        return Judgement("LOGIN", "login wall", False, logins[0])
    if need_root and need_root not in html:
        return Judgement("SHELL", f"root {need_root} 없음", True)
    return Judgement("PASS", "본문 확인", False)
