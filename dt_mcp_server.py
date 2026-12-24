"""DT 도구층(digital-twin) — 2개 도구만 stdio로 노출한다. [트랙2 DT-2]

기존 4층 패턴(ur_mcp_server.py)과 같은 배치·방식을 따른다.
  dt_login     — DT-1 래더(ur/relogin.py) 재사용. 재발명 금지.
                 계정 설정 변경성 요청은 실행하지 않고 보고 반환(C2 규약).
                 DENIED·RATE_LIMIT는 기록 후 정지 플래그로 반환.
  dt_sessions  — 4사이트(kmou·nlk·dbpia·kiss) 세션 상태 요약.
                 상태·마커·권한 만료일만 반환. 자격 값·계정명 일절 없음.

보안(DT-1 검증 규칙 이식): 자격은 get_cred(WinVault, URDesk.<site_key>)
  경로만 사용하며 값·계정명을 어떤 반환에도 포함하지 않는다.
도구명 비겹침: dt_ 접두어(council_* · ur 4종(status·harvest·attach_check·
  voice_report) · urscope 3종과 교집합 없음 — tests: dt2_overlap_test.py).
"""
import logging
import os
import sys
import threading
from contextlib import redirect_stdout
from datetime import datetime
from typing import Annotated, Any

# FastMCP otherwise reads the launching client's working-directory .env file.
os.environ["FASTMCP_ENV_FILE"] = os.devnull
logging.basicConfig(stream=sys.stderr, level=logging.INFO)

from fastmcp import FastMCP
from pydantic import Field

from ur import relogin
from ur import sitefiles as files
from ur.credstore import NeedsCredential, accounts


mcp = FastMCP("URDesk-DT")

# dt_sessions가 요약하는 4사이트(nlk는 사람 관리 — 표시만 하고 자동 처리 없음)
SUMMARY_SITES = ("kmou_library", "nlk", "dbpia", "kiss")


def _now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def sessions() -> dict[str, Any]:
    """4사이트 세션 상태 요약 — 값·계정명 없이 상태·마커·만료일만."""
    registry = files.sites()
    state = files.sessions()
    sites: dict[str, Any] = {}
    for key in SUMMARY_SITES:
        site = registry.get(key)
        last = state.get(key, {})
        row: dict[str, Any] = {
            "status": last.get("status", "UNCONFIRMED"),
            "reason": last.get("reason"),
            "checked_at": last.get("checked_at"),
        }
        if site:
            row["marker"] = site.get("success_marker") or "(기본 마커 세트)"
            row["permission_expires"] = site.get(relogin.DATE_FIELDS)
            row["permission_days_left"] = relogin.permission_days_left(site)
        row["managed_by"] = "human" if key == "nlk" else (
            "DT-1" if key in relogin.TARGETS else "out-of-scope")
        sites[key] = row
    return {"generated_at": _now(), "sites": sites,
            "note": "상태·마커·만료일만 포함 — 자격 값·계정명은 반환하지 않는다."}


def login(site_key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")],
          force: Annotated[bool, Field(default=False)]) -> dict[str, Any]:
    """DT-1 래더 1회 실행(트리거 판정 포함). 재발명 없이 relogin.run_one 재사용.

    force=True는 DT-1의 승인된 --force 실측 선례와 같은 의미다 — 임시
    브라우저 컨텍스트(쿠키 미영속)로 자격 로그인 경로를 운동시키고 저장
    세션·세션 캐시는 건드리지 않는다(DT-1 2026-12-25 실측과 동일).
    """
    key = files.site_key(site_key)  # 형식 위반은 ValueError → FastMCP가 오류로 보고
    registry = files.sites()
    if key not in registry:
        return {"executed": False, "category": "REPORT_ONLY", "site": key,
                "report": "미등록 사이트 — 계정 관리(사이트 등록)가 먼저 필요하다. 실행하지 않았다."}
    if key not in relogin.TARGETS:
        return {"executed": False, "category": "REPORT_ONLY", "site": key,
                "report": "DT 래더 대상(kmou·dbpia·kiss)이 아니므로 실행하지 않았다. "
                          "nlk는 사람 관리, 그 외 사이트는 별도 등록·설계가 필요하다."}
    if key not in accounts():
        return {"executed": False, "category": "REPORT_ONLY", "site": key,
                "report": "자격 증명 미등록(Windows 자격 증명 관리자 URDesk.%s 없음) — "
                          "계정 관리에서 등록 후 재시도할 것. 실행하지 않았다." % key}
    # run_one은 진행 로그를 stdout에 인쇄한다 — MCP stdio 프로토콜 보호를 위해 stderr로 우회.
    with redirect_stdout(sys.stderr):
        outcome = relogin.run_one(key, stop=threading.Event(), force=force)
    result: dict[str, Any] = {"executed": True, "site": key, **outcome}
    if outcome.get("denied"):
        result["stopped"] = ("접근 거부(%s/%s) — site_ledger에 기록했고 DT 래더를 정지한다. "
                             "이용 조건 확인은 사람 몫이다." % (outcome.get("status"), outcome.get("reason")))
    return result


@mcp.tool(annotations={"readOnlyHint": True})
def dt_sessions() -> dict[str, Any]:
    """Summarise 4-site session status, markers and permission expiry — no secrets."""
    return sessions()


@mcp.tool
def dt_login(site_key: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")],
             force: Annotated[bool, Field(default=False)] = False) -> dict[str, Any]:
    """Run the DT-1 relogin ladder for kmou/dbpia/kiss once, honouring trigger guards.

    force=true runs a fresh-context credential drill (stored sessions untouched),
    mirroring the approved DT-1 --force rehearsal semantics.
    """
    return login(site_key, force)


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
