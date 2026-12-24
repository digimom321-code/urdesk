"""Dictionary-based commands shared by URDesk and the stdio service."""

import math
import re
import time
from collections import Counter
from pathlib import Path

from . import hoststate, voice
from .paths import ROOT, config_path


def harvest(options):
    minutes = options["budget_minutes"]
    if isinstance(minutes, bool) or not math.isfinite(minutes) or minutes <= 0:
        raise ValueError("budget_minutes must be a finite positive number")
    opts = {"dry_run": options.get("dry_run", False), "deadline": time.monotonic() + minutes * 60}
    if "stop_event" in options:
        opts["stop_event"] = options["stop_event"]
    cfg = voice.config(bootstrap=False)
    name = options["queue"]
    voice_queue = voice.location(cfg["voice"]["queue"]).resolve()
    if name == "voice":
        path = voice_queue
    elif name == "lit":
        if not cfg.get("lit", {}).get("queue"):
            raise ValueError("Set lit.queue in ur_config.yaml or supply an absolute CSV path")
        path = voice.location(cfg["lit"]["queue"])
    else:
        path = Path(name)
        if not path.is_absolute() or path.suffix.casefold() != ".csv":
            raise ValueError("queue must be 'lit', 'voice', or an absolute CSV path")
    path = path.resolve(strict=True)
    if not path.is_file():
        raise ValueError(f"Queue is not a file: {path}")
    if path == voice_queue:
        return voice.run(dict(opts, collect=True, enumerate=False))
    return voice.lit(dict(opts, queue=str(path)))


def attach_check(options):
    if options.get("dry_run", True) is not True:
        raise ValueError("attach_check requires dry_run=true")
    if options.get("item_key") or options.get("doi"):
        return attach_lookup(options.get("item_key"), options.get("doi"))
    return voice.attach({"dry_run": True, "offline": True, "check_only": True})


def attach_lookup(item_key=None, doi=None):
    """개별 문헌 보유 조회 — 검증대장(합의부 Lv1)의 합계 한계 보완(2026-12-24 지적).
       원장 최신 행에서 itemKey·DOI로 찾아 voice.attach와 동일 기준
       (파일 존재 + SHA-256 일치)으로 실물을 검증한다. 쓰기 없음(읽기만)."""
    records = voice.ledger_rows(voice.location(voice.config(bootstrap=False)["voice"]["ledger"]))
    doi_norm = voice.doi_in(doi) if doi else ""
    matches = []
    for key, entry in records.items():
        if item_key and key != item_key:
            continue
        if doi_norm:
            entry_doi = voice.doi_in(entry.get("doi") or "")
            if entry_doi != doi_norm:
                continue
        if not item_key and not doi_norm:
            continue
        path = voice.location(entry["path"]) if entry.get("path") else None
        held = bool(path and path.is_file())
        verified = bool(held and entry.get("sha256") and voice.digest(path) == entry["sha256"])
        matches.append(dict(itemKey=key, doi=entry.get("doi") or "", title=entry.get("title") or "",
                            status=entry.get("status"), held=held, verified=verified,
                            path=str(path) if held else (str(path) if path else ""),
                            sha256=entry.get("sha256") or ""))
    if item_key and not matches and doi is None:
        return dict(lookup=True, itemKey=item_key, found=False,
                    note="원장에 해당 itemKey의 최신 행이 없다.")
    if not matches:
        return dict(lookup=True, found=False,
                    note="원장에서 조건에 맞는 보유 기록을 찾지 못했다(미보유 또는 미등록).")
    return dict(lookup=True, found=True, count=len(matches), matches=matches)


def ledger_summary(path, key):
    path = voice.location(path)
    last = {}
    events = 0
    for event in voice.ledger_events(path):
        last[event[key]] = event["status"]
        events += 1
    return {"path": str(path), "exists": path.is_file(), "events": events,
            "items": len(last), "counts": dict(sorted(Counter(last.values()).items()))}, last


def voice_summary(queue, ledger):
    rows = voice.read_queue(queue) if queue.is_file() else []
    voice_log, last = ledger_summary(ledger, "itemKey")
    counts = Counter(last.get(row["itemKey"], "PENDING") for row in rows)
    summary = {"queue": str(queue), "total": len(rows), "counts": dict(sorted(counts.items())),
               "held": sum(counts[k] for k in voice.SUCCESS),
               "remaining": sum(n for k, n in counts.items() if k not in voice.TERMINAL)}
    return summary, voice_log


def demo_sessions(directory):
    directory = Path(directory).expanduser().resolve()
    if (directory / ".publishing").exists():
        raise ValueError("데모 생성이 끝난 후 다시 열어 주세요.")
    sessions = voice.read_json(directory / "sessions.json", None)
    if not sessions or not isinstance(sessions, dict) or not all(
        isinstance(site, dict) and isinstance(site.get("display_name"), str)
        and site.get("status") in ("LOGGED_IN", "LOGIN_NEEDED", "UNKNOWN")
        for site in sessions.values()
    ):
        raise ValueError("데모 사이트 정보가 없습니다. python tools/make_demo_state.py를 실행하세요.")
    return sessions


def status(options=None):
    state_dir = (options or {}).get("state_dir")
    if state_dir is not None:
        # A demo snapshot is self-contained, including its site display names.
        directory = Path(state_dir).expanduser().resolve()
        queue = directory / "voice_queue.csv"
        ledger = directory / "voice_ledger.jsonl"
        if not queue.is_file() or not ledger.is_file():
            raise ValueError("데모 큐와 원장이 없습니다. python tools/make_demo_state.py를 실행하세요.")
        sessions = demo_sessions(directory)
        summary, voice_log = voice_summary(queue, ledger)
        return {"root": str(directory), "demo": True, "voice": summary,
                "ledgers": {"voice": voice_log}, "sessions": sessions}

    cfg = voice.config(bootstrap=False)
    summary, voice_log = voice_summary(voice.location(cfg["voice"]["queue"]), cfg["voice"]["ledger"])
    lit_log, _ = ledger_summary("state/lit_queue_ledger.jsonl", "itemKey")
    legacy_lit, _ = ledger_summary("state/ledger.jsonl", "doi")
    # The writer uses os.replace; a single read sees a complete snapshot without obtaining a write lock.
    hosts = voice.read_json(hoststate.P, {})
    now = time.time()
    active = {host: entry["until"] for host, entry in hosts.items() if entry["until"] > now}
    flags = Counter(route.get("success") for route in cfg["proxy_matrix"].values())
    return {"root": str(ROOT), "config": str(config_path()),
            "voice": summary,
            "ledgers": {"voice": voice_log, "lit_queue": lit_log, "lit_legacy": legacy_lit},
            "hoststate": {"path": str(hoststate.P), "exists": hoststate.P.is_file(),
                          "recorded": len(hosts), "active": active},
            "proxy": {"total": sum(flags.values()), "success": flags[True], "failed": flags[False],
                      "unverified": flags[None]}}


def voice_report(options=None):
    path = voice.location(voice.config(bootstrap=False)["voice"]["report"])
    current = path.read_text(encoding="utf-8").split("<!-- VOICE_BEFORE_FGHI -->", 1)[0]
    tables = {}
    heading = None
    for line in current.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
        elif heading and line.startswith("| "):
            tables.setdefault(heading, []).append([cell.strip() for cell in line.strip("| ").split("|")])
    counts_table = tables.get("전체 원장 상태", [])
    if not counts_table or counts_table[0] != ["상태", "시작", "현재"]:
        raise ValueError(f"Missing final status table in {path}")
    counts = {row[0]: int(row[2]) for row in counts_table[1:]}
    total = counts.pop("전체")
    lanes = {}
    for name, attempted, secured, duplicate, preprint, retrieved, percent in tables["레인별 검증 결과"][1:]:
        lanes[name.split(" · ", 1)[0]] = {"attempted": int(attempted), "secured": int(secured),
            "duplicate": int(duplicate), "preprint": int(preprint), "retrieved": int(retrieved),
            "success_percent": float(percent.rstrip("%")) if percent != "—" else None}
    reasons = {code: int(n) for code, _, n in tables["UNSOLVED FINAL 사유"][1:] if code != "합계"}
    markers = {key: int(n) for key, n in re.findall(r"`(REMAINING|EXIT|UNSOLVED_FINAL)=(\d+)`", current)}
    if total != sum(counts.values()) or sum(reasons.values()) != markers["UNSOLVED_FINAL"]:
        raise ValueError(f"Inconsistent report counts in {path}")
    as_of = next((line.removeprefix("기준 시각 ") for line in current.splitlines() if line.startswith("기준 시각 ")), None)
    return {"path": str(path), "as_of": as_of, "total": total, "counts": counts,
            "held": sum(counts.get(k, 0) for k in voice.SUCCESS), "remaining": markers["REMAINING"],
            "exit": markers["EXIT"], "unsolved_final": markers["UNSOLVED_FINAL"],
            "retrieved": sum(lane["retrieved"] for lane in lanes.values()), "lanes": lanes,
            "unsolved_reasons": reasons}
