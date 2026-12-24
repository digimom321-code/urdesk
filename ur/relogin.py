"""DT-1 · 자동 재로그인 루프 v0 — kmou·dbpia·kiss.

nlk는 제외(SSO 동적 폼 — 사람 개입 유지, USAGE §6.3). pwm은 별도 경로(범위 밖).

트리거 규칙(v0):
  sessions.json 마지막 상태가 LOGIN_NEEDED이고 사유가 CANCELLED가 아니며
  permission_expires 기한 내일 때만 래더를 실행한다. 기한이 지났으면 자동
  처리하지 않고 HUMAN_REQUIRED 판정만 원장에 남긴다(트레이 알람은 기존
  세션 점검 경로가 계속 담당한다). permission_expires가 없으면 래더를
  허용한다(과소제한 — 반복 LOGIN_NEEDED가 실질 만료 신호).

원장 규약(DT-1): 재로그인 시도·결과마다 site_ledger 행 1건, 모든 행에
  actor="DT-1"을 남겨 Clone 대리 사후 보고(C2 2단)에서 행 수를 추적한다.
  세션 점검 자체가 기록하는 표준 login 행(siteauth.ensure_session)은
  DT-1 소유가 아니므로 집계에서 제외한다.

보안: 자격은 Windows 자격 증명 관리자(WinVault, URDesk.<site_key>)에서만
  읽는다. 값·계정명을 콘솔·원장에 출력하지 않는다. 403 등 접근 거부가
  확인되면 결과를 기록하고 전체 실행을 즉시 중단한다(DENIED 정지).
"""
import argparse
import re
import threading
import time
from datetime import date, datetime

from . import sitefiles as files
from .credstore import NeedsCredential, accounts, get_cred
from .siteauth import ensure_session, marker, page_for, site_slot

ACTOR = "DT-1"
DECISION_LADDER = "AUTO_TRIGGER"
LADDERS = {"kmou_library": "CREDENTIAL_GENERIC", "dbpia": "CREDENTIAL_GENERIC", "kiss": "KISS_MODAL"}
TARGETS = tuple(LADDERS)
CANCEL_FREE = "CANCELLED"
DENY_REASONS = frozenset({"ACCESS_DENIED", "RATE_LIMIT"})
DATE_FIELDS = "permission_expires"

# KISS: 숨김 모달(#modalLogin)을 여는 트리거 후보. 실측 2026-12-19에
# "사람이 로그인 링크를 눌러 모달을 연다"까지만 확인됐고 트리거 셀렉터는
# 미확정이므로, 관용 선택자 목록을 순서대로 시도한다(전부 KISS 출처 한정).
MODAL_TRIGGERS = (
    "a[href='#modalLogin']",
    "[data-target='#modalLogin']",
    "[data-bs-target='#modalLogin']",
    "[onclick*='modalLogin' i]",
    "a[href*='modalLogin' i]",
    "li.login a", "a.login", "#gnb a.login",
)


class StopRun(RuntimeError):
    """403 등 접근 거부 — 기록 후 전체 실행 중단."""


def as_date(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip())


def permission_days_left(site):
    expires = site.get(DATE_FIELDS)
    if not expires:
        return None
    return (as_date(expires) - date.today()).days


def decide(key, site=None):
    """(결정, 사유) — RUN은 래더 실행, HUMAN은 사람 배지, SKIP은 대상 아님."""
    site = site or files.sites().get(key)
    if not site:
        return "SKIP", "UNREGISTERED"
    left = permission_days_left(site)
    if left is not None and left < 0:
        return "HUMAN", "PERMISSION_EXPIRED"
    last = files.sessions().get(key, {})
    status = last.get("status")
    reason = last.get("reason")
    if status == "LOGIN_NEEDED" and reason != CANCEL_FREE:
        return "RUN", reason or "UNKNOWN_REASON"
    return "SKIP", f"{status or 'NO_RECORD'}" + (f"/{reason}" if reason else "")


def _deny(state, reason):
    if state == "LOGIN_NEEDED" and reason in DENY_REASONS:
        return True
    if state in ("DENIED", "RATE_LIMIT"):
        return True
    return False


def ladder_generic(key, stop, fresh=False):
    """kmou·dbpia — siteauth 일반 경로 재사용.

    ensure_session(manual_wait=0)은 세션 확인 실패 시 등록된 셀렉터로
    자격 로그인(CREDENTIAL_LOGIN)까지 진행하고, 배너·수동 대기 없이
    즉시 종료한다. 내부의 마커 확인이 곧 세션 재점검 판정이다.
    fresh=True면 임시 브라우저 컨텍스트(쿠키 미영속)로 콜드스타트
    재로그인을 시뮬레이션한다 — 저장 세션과 세션 캐시를 건드리지 않고
    자격·폼 경로를 실제로 검증한다(실측용).
    """
    return ensure_session(key, manual_wait=0, stop=stop, fresh=fresh)


def ladder_kiss(key, stop, fresh=False):
    """kiss — 모달 오픈 1단계 + 기존 셀렉터(#loginId/#loginPwd/.btn_main).

    모달이 숨김 상태로 렌더되므로 트리거 클릭 → 모달 표시 대기 후
    자격 입력 → 제출 → '(D-' 마커 대기. 성공 판정은 별도 세션 점검
    재실행(run_one의 ensure_session)이 맡는다. fresh=True면 임시
    컨텍스트로 로그아웃 상태를 만들어 모달 경로를 온전히 검증한다.
    """
    site = files.sites()[key]
    state, reason = "LOGIN_NEEDED", "MODAL_TRIGGER_NOT_FOUND"
    try:
        page_ctx = page_for(key, site, fresh=fresh)
        with site_slot(key, site, stop), page_ctx as page:
            page.goto(site["login_url"], wait_until="domcontentloaded")
            trigger = None
            for selector in MODAL_TRIGGERS:
                if stop.is_set():
                    return "UNKNOWN", CANCEL_FREE
                try:
                    located = page.locator(selector)
                    if located.count() and located.first.is_visible():
                        trigger = located.first
                        break
                except Exception:
                    continue
            if trigger is None:
                try:
                    fallback = page.get_by_role("link", name=re.compile("login", re.I)).first
                    if fallback.count() and fallback.is_visible():
                        trigger = fallback
                except Exception:
                    trigger = None
            if trigger is None:
                return state, reason
            trigger.click()
            page.locator("#modalLogin").wait_for(state="visible", timeout=5000)
            user, password = get_cred(key)
            page.locator("#loginId").fill(user)
            page.locator("#loginPwd").fill(password)
            page.locator("#modalLogin button.btn_main").click()
            state, reason = "LOGIN_NEEDED", "MARKER_MISSING"
            limit = time.monotonic() + 10
            while time.monotonic() < limit and not stop.is_set():
                if marker(page, site):
                    return "LOGGED_IN", "CREDENTIAL_LOGIN"
                page.wait_for_timeout(400)
    except NeedsCredential:
        return "LOGIN_NEEDED", "CREDENTIAL_OR_FORM_NEEDED"
    except Exception as exc:  # BrowserError·Timeout·OSError 등 — 사유는 유형명만
        if stop.is_set():
            return "UNKNOWN", CANCEL_FREE
        return "UNKNOWN", "LADDER_ERROR_" + type(exc).__name__
    return state, reason


LADDERS_FN = {"CREDENTIAL_GENERIC": ladder_generic, "KISS_MODAL": ladder_kiss}


def run_one(key, stop, force=False):
    site = files.sites().get(key)
    decision, why = decide(key, site)
    ladder = LADDERS.get(key, "CREDENTIAL_GENERIC")
    if decision == "SKIP" and force:
        decision, why = "RUN", "FORCED_TEST"
    if decision == "SKIP":
        print(f"[DT-1] {key}: SKIP ({why})", flush=True)
        return {"site": key, "decision": "SKIP", "why": why}
    if decision == "HUMAN":
        entry = files.record(key, "relogin_decision", DECISION_LADDER, "HUMAN_REQUIRED",
                             reason=why, actor=ACTOR)
        print(f"[DT-1] {key}: HUMAN_REQUIRED ({why}) — 자동 처리 안 함, 사람 갱신 필요", flush=True)
        return {"site": key, "decision": "HUMAN", "why": why, "row_time": entry["time"]}
    # RUN — 시도 행 → 래더 → 결과 행(성공 판정은 세션 점검 결과 그 자체)
    # FORCED_TEST는 임시 컨텍스트(fresh)로 자격 경로를 실측한다 — 저장 세션 불변.
    fresh = why == "FORCED_TEST"
    files.record(key, "relogin_attempt", ladder, "STARTED", reason=why, actor=ACTOR)
    print(f"[DT-1] {key}: RUN (trigger={why}, ladder={ladder}{' ,fresh' if fresh else ''})", flush=True)
    if ladder == "CREDENTIAL_GENERIC":
        result = ladder_generic(key, stop, fresh=fresh)
        state, reason = result["status"], result["reason"]
        judged = state  # ensure_session의 마커 판정 = 세션 점검 결과
    else:
        ladder_state, ladder_reason = ladder_kiss(key, stop, fresh=False)
        check = ensure_session(key, manual_wait=0, stop=stop)  # 세션 점검 재실행
        judged = check["status"]
        state, reason = judged, check["reason"]
        print(f"[DT-1] {key}: ladder stage status={ladder_state} reason={ladder_reason}", flush=True)
        state, reason = judged, check["reason"]
        print(f"[DT-1] {key}: ladder stage status={ladder_state} reason={ladder_reason}", flush=True)
    if ladder == "CREDENTIAL_GENERIC":
        entry = files.record(key, "relogin_result", ladder, state, reason=reason, actor=ACTOR)
    else:
        entry = files.record(key, "relogin_result", ladder, state, reason=reason, actor=ACTOR,
                             ladder_status=ladder_state, ladder_reason=ladder_reason)
    print(f"[DT-1] {key}: RESULT status={state} reason={reason} judged={judged}", flush=True)
    outcome = {"site": key, "decision": "RUN", "ladder": ladder,
               "status": state, "reason": reason, "row_time": entry["time"]}
    if _deny(state, reason):
        outcome["denied"] = True
    return outcome


def main(argv=None):
    parser = argparse.ArgumentParser(description="DT-1 자동 재로그인 루프 v0")
    parser.add_argument("mode", nargs="?", choices=("plan", "run"), default="plan")
    parser.add_argument("--only", help="이 사이트 키만 처리", default=None)
    parser.add_argument("--force", help="LOGIN_NEEDED 트리거를 생략하고 래더 실측을 강제한다"
                                        "(임시 컨텍스트 — 저장 세션 불변)", action="store_true")
    args = parser.parse_args(argv)
    targets = TARGETS if not args.only else (args.only,)
    registry = files.sites()
    registered = accounts()  # 키 존재만 확인 — 값·계정명은 출력하지 않는다
    stop = threading.Event()
    summary = []
    for key in targets:
        if key not in registry:
            print(f"[DT-1] {key}: UNREGISTERED — 건너뜀", flush=True)
            summary.append({"site": key, "decision": "SKIP", "why": "UNREGISTERED"})
            continue
        if args.mode == "plan":
            decision, why = decide(key, registry[key])
            cred = "cred-ready" if key in registered else "cred-missing"
            print(f"[DT-1] {key}: plan -> {decision} ({why}) [{cred}]", flush=True)
            summary.append({"site": key, "decision": decision, "why": why, "cred": cred})
            continue
        try:
            summary.append(run_one(key, stop, force=args.force))
        except StopRun:
            print("[DT-1] 접근 거부(DENIED) — 남은 사이트 실행을 중단합니다.", flush=True)
            break
        except KeyboardInterrupt:
            stop.set()
            print("[DT-1] 중단 요청 — 현재 사이트까지 정리", flush=True)
            break
    return report(summary)


def count_dt1_rows():
    pattern = '"actor": "%s"' % ACTOR
    legacy = '"actor":"%s"' % ACTOR
    rows = 0
    for line in files.SITE_LEDGER.read_text(encoding="utf-8").splitlines():
        if pattern in line or legacy in line:
            rows += 1
    return rows


def report(summary):
    dt_rows = count_dt1_rows()
    print("---", flush=True)
    for item in summary:
        print(f"[DT-1] {item['site']}: {item.get('decision')} "
              f"status={item.get('status', '-')} reason={item.get('why') or item.get('reason', '-')}",
              flush=True)
    print(f"[DT-1] site_ledger DT-1 소속 행 누계: {dt_rows}건", flush=True)
    return 0
