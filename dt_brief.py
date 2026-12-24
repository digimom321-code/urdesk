"""agy 야간 서기 최소판 — 아침 브리핑 1장. [트랙2 DT-2]

기능 1개: 지정 시점(기본 직전 12시간)의 원장·세션·알람 기록을 읽어
브리핑을 stdout 1회 출력한다.

권한: 읽기+보고만 — 쓰기 0(파일 생성·수정·로그 없음) · 판정권 없음.
  판단 대신 "관찰/확인 필요"로 통보하고 결정은 사람·각 트랙이 한다.
원장 접촉 범위: voice_ledger는 읽기만(합의부 B 실측 쓰기 무접촉).

agy 호출 방식(계정 공유 규칙):
  agy는 MultiAI 시스템에서 council 회차와 계정을 공유하는 서기 기능이다.
  ★ council 회차 진행 중에는 agy 세션 사용 금지(동시 세션 락) —
    agy 단독 호출만 허용되고, 락 규칙은 urdesk-locks와 별개의
    MultiAI 계정 세션 규칙이다.
실행: python dt_brief.py [--hours 12]
  (스케줄러 등록은 별도 승인 칸 — 현재는 수동 실행만.)
"""
import argparse
import json
import re
import threading
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
SITE_LEDGER = STATE / "site_ledger.jsonl"
VOICE_LEDGER = STATE / "voice_ledger.jsonl"
SESSIONS = STATE / "sessions.json"
TRAY_LOG = ROOT / "out" / "tray" / "tray.log"

# 알람성 사이트 상태 — 1차 필터 대상(판정 아님, 통보 대상)
ALARM_STATUSES = ("LOGIN_NEEDED", "DENIED", "RATE_LIMIT", "UNKNOWN", "HUMAN_REQUIRED")
ALARM_TRAY_PATTERNS = re.compile(
    r"SESSION_LOGIN_NEEDED|SESSION_UNKNOWN|WORKER_FAIL|NOTIFICATION_UNAVAILABLE|LOGIN_BLOCK|"
    r"DASHBOARD_PORT_UNAVAILABLE")
# voice 원장의 이상 관찰 대상 — FAILED 계열 급증을 잡는 1차 필터
VOICE_FAILED_PREFIX = "FAILED_"
VOICE_FAILED_RATE_NOTE = 0.3  # 새 확정 행 중 FAILED 비율이 이 값을 넘으면 관찰 표시


def parse_ts(text):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def window_from(hours):
    aware = datetime.now().astimezone()
    return aware - timedelta(hours=hours), aware


def read_jsonl(path):
    if not path.is_file():
        return []
    rows = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                rows.append({"_parse_error": True})
    return rows


def in_window(ts, begin, end):
    stamp = parse_ts(ts)
    return stamp is not None and begin <= stamp <= end


def site_section(begin, end):
    rows = read_jsonl(SITE_LEDGER)
    recent = [r for r in rows if in_window(r.get("time"), begin, end)]
    alarms = [r for r in recent if r.get("status") in ALARM_STATUSES
              and r.get("reason") not in ("CANCELLED",)]
    dt_rows = [r for r in recent if r.get("actor") == "DT-1"]
    operations = Counter(r.get("operation", "?") for r in recent)
    statuses = Counter(r.get("status", "?") for r in recent)
    return {"recent_count": len(recent), "operations": dict(operations),
            "statuses": dict(statuses), "alarms": alarms[-8:],
            "dt1_rows": len(dt_rows)}


def tray_section(begin, end):
    if not TRAY_LOG.is_file():
        return {"available": False, "hits": []}
    hits = []
    with TRAY_LOG.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            stamp = parse_ts(line[:25])
            if stamp is None or not (begin <= stamp <= end):
                continue
            if ALARM_TRAY_PATTERNS.search(line):
                hits.append(line.rstrip())
    return {"available": True, "hits": hits[-10:], "hit_count": len(hits)}


def voice_section(begin, end):
    rows = read_jsonl(VOICE_LEDGER)
    recent = [r for r in rows if in_window(r.get("ts") or r.get("time"), begin, end)]
    statuses = Counter(str(r.get("status", "?")) for r in recent)
    origins = Counter(str(r.get("origin", "?")) for r in recent)
    finalized = {k: v for k, v in statuses.items() if k != "DISCOVER"}
    failed = sum(v for k, v in finalized.items() if k.startswith(VOICE_FAILED_PREFIX))
    notes = []
    if finalized:
        rate = failed / sum(finalized.values())
        if rate >= VOICE_FAILED_RATE_NOTE:
            notes.append(f"관찰·확인 필요 — FAILED 비율 {rate:.0%}(기준 {VOICE_FAILED_RATE_NOTE:.0%} 초과)")
    last_ts = max((parse_ts(r.get("ts") or r.get("time")) for r in rows), default=None)
    if last_ts is None or last_ts < end - timedelta(hours=24):
        notes.append("관찰·확인 필요 — 최근 24시간 원장 행 없음(파이프라인 정지 가능성)")
    return {"recent_count": len(recent), "statuses": dict(statuses.most_common()),
            "origins": dict(origins.most_common()), "notes": notes}


def sessions_section():
    if not SESSIONS.is_file():
        return {}
    data = json.loads(SESSIONS.read_text(encoding="utf-8"))
    return {k: f'{v.get("status")}/{v.get("reason")} @{str(v.get("checked_at"))[:16]}'
            for k, v in data.items()}


def build(hours):
    begin, end = window_from(hours)
    lines = [f"# agy 아침 브리핑 — {end:%Y-%m-%d %H:%M} 기준, 최근 {hours}시간",
             "", "## 사이트 세션(마지막 점검)"]
    lines += [f"- {key}: {state}" for key, state in sorted(sessions_section().items())]
    site = site_section(begin, end)
    lines += ["", f"## site_ledger — 최근 {site['recent_count']}행 "
               f"(작업 {site['operations']} · 상태 {site['statuses']})"]
    lines += [f"- DT-1 소속 행: {site['dt1_rows']}건"]
    if site["alarms"]:
        lines.append("- 알람 후보(1차 필터 — 판정 아님):")
        lines += [f"  - {a.get('time', '')[:19]} {a.get('site')} {a.get('operation')} "
                  f"{a.get('status')}/{a.get('reason')}" for a in site["alarms"]]
    else:
        lines.append("- 알람 후보 없음")
    tray = tray_section(begin, end)
    lines += ["", f"## 트레이 로그 — {'있음' if tray['available'] else '없음'}"
              f" · 알람 패턴 {tray['hit_count']}회"]
    lines += [f"  - {h}" for h in tray["hits"]]
    voice = voice_section(begin, end)
    lines += ["", f"## voice_ledger(읽기만) — 최근 {voice['recent_count']}행"]
    lines += [f"- 상태: {voice['statuses']}", f"- 출처: {voice['origins']}"]
    lines += [f"- {note}" for note in voice["notes"]]
    lines += ["", "---",
              "agy는 읽기+보고만 수행했다(쓰기 0 · 판정권 없음 — 위 '관찰' 항목의 결정은 사람·각 트랙 몫)."]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description="agy 야간 서기 — 아침 브리핑(읽기 전용)")
    parser.add_argument("--hours", type=float, default=12.0,
                        help="브리핑 대상 구간(시간, 기본 12)")
    args = parser.parse_args(argv)
    print(build(args.hours))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
