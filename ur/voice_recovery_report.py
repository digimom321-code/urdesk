"""Verify full text, finalize the URDesk ledger and write the handoff."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit
import json

from . import voice as v
from .voice_recovery import NAMES, now, print_verdict


ACQUIRED = v.SECURED_STATES | {"DUPLICATE"}
FINAL = ACQUIRED | {"UNSOLVED"}
DESCRIPTIONS = {
    "A":"브라우저 원문과 도서관 통합검색", "B":"열람 가능한 전문 인쇄",
    "C":"DOI·제목 기반 OA 리졸버", "D":"ISCA·ACL 학회 아카이브",
    "E":"제목·저자 대조 및 별도 공개 버전 검색",
    "Crossref":"Crossref에 기탁된 출판사 원문 링크",
    "Europe PMC":"Europe PMC 및 PMC 공개 배포 파일",
}


def attempted(audit):
    routes = audit.get("routes",{})
    lanes = []
    a = routes.get("A",{})
    if a.get("performed") or a.get("catalogue",{}).get("performed"):
        lanes.append("A")
    b = routes.get("B",{})
    if b.get("performed") and b.get("visits"):
        lanes.append("B")
    if routes.get("C",{}).get("sources"):
        lanes.append("C")
    if routes.get("D",{}).get("query"):
        lanes.append("D")
    if any(routes.get("E",{}).get(name) for name in ("openalex","crossref")):
        lanes.append("E")
    return lanes


def row_text(*cells):
    return "| "+" | ".join(v.cell(cell) for cell in cells)+" |"


def distribution(lines,counts,total):
    lines.extend(["","| 최종 상태 | 항목 수 |","|---|---:|"])
    for status in ("SECURED","SECUREDKNOWN","DUPLICATE","UNSOLVED"):
        if status != "SECUREDKNOWN" or counts[status]:
            lines.append(row_text(status,counts[status]))
    lines.append(row_text("REMAINING",total-sum(counts[k] for k in FINAL)))
    lines.append(row_text("전체",total))


def validate(sweep):
    validate_acquired(sweep.rows, sweep.history)


def validate_acquired(rows, history, *, color_profile_warnings=None):
    confirmed = {}
    for row in rows:
        e = history[row["itemKey"]]
        if e["status"] not in v.SUCCESS:
            continue
        p = Path(e["path"])
        if not p.is_file():
            raise OSError(f"원문 재검증 실패 {row['itemKey']} 파일 없음")
        if p not in confirmed:
            confirmed[p] = v.digest(p)
        if confirmed[p] != e["sha256"]:
            raise OSError(f"원문 재검증 실패 {row['itemKey']} SHA-256 불일치")
        data = p.read_bytes()
        bibliographic = dict(row, doi=e.get("doi") or row.get("doi"))
        if color_profile_warnings is not None:
            v.pymupdf.TOOLS.mupdf_warnings(reset=True)
        verdict = print_verdict(data,bibliographic) if e.get("acquisition")=="CAPTURE_PRINT" else v.pdf_verdict(
            data,bibliographic,allow_skia=bool(e.get("new_lane_evidence")))
        if color_profile_warnings is not None and "cmsOpenProfileFromMem" in v.pymupdf.TOOLS.mupdf_warnings(reset=True):
            color_profile_warnings.append(row["itemKey"])
        if not data.startswith(b"%PDF") or verdict != "PASS_MATCH":
            raise ValueError(f"서지·본문 재검증 실패 {row['itemKey']} {verdict}")


def commit(sweep,entry):
    v.append_ledger(sweep.voice["ledger"],entry)
    sweep.history[entry["itemKey"]] = entry
    if "fulltext_attempts_total" in entry:
        sweep.cache[entry["itemKey"]]["automatic_recovery"]["ledger_event_count"]=entry["fulltext_attempts_total"]


def audit_fields(sweep,row):
    slot=sweep.cache[row["itemKey"]]
    audit=sweep.audit(row)
    events=[]
    for event in audit["downloads"]:
        if event.get("error") in {"deferred_retry_after","invalid_or_proxy_url"}:
            continue
        events.append(dict(domain=urlsplit(event["url"]).hostname,status=event["http"],
                           url=event["url"],lane=event["lane"],resolver=event["resolver"],ts=event["ts"]))
    previously=max(audit.get("ledger_event_count",0),sweep.history[row["itemKey"]].get("fulltext_attempts_total",0))
    refs={name:{key:ref[key] for key in ("http","result","cache_hit","method","error","queried")
                if key in ref} for name,ref in slot["resolvers"].items()}
    return dict(audited=True,attempted_lanes=attempted(audit),route_evidence=audit["routes"],
                resolver_evidence=refs,attempts=events[previously:],fulltext_attempts_total=len(events),
                cache_key=row["itemKey"])


def finalize(sweep):
    from .voice_public import WAVE
    if any(e.get("wave") == WAVE for e in sweep.history.values()):
        from .voice_public_report import report
        return report(sweep.cfg)
    from .voice_recovery_supplement import check_prints
    check_prints(sweep)
    validate(sweep)
    seen = {e["sha256"] for e in sweep.history.values() if e.get("legacy_status") and e.get("sha256")}
    for row in sweep.rows:
        key = row["itemKey"]
        old = sweep.history[key]
        if old["status"] in {"PASS_MATCH","SAVE_AS_DUP","HAVE_FILE"}:
            duplicate = old["status"]=="SAVE_AS_DUP" or old["sha256"] in seen
            seen.add(old["sha256"])
            commit(sweep,dict(old,status="DUPLICATE" if duplicate else "SECURED",legacy_status=old["status"],
                     acquisition="PASS_MATCH",lane="기존 검증",origin=old["status"],ts=now(),attempts=[]))
    incomplete = []
    for row in sweep.targets:
        key = row["itemKey"]
        if sweep.history[key]["status"] in ACQUIRED:
            old=sweep.history[key]
            if not old.get("audited"):
                commit(sweep,dict(old,ts=now(),**audit_fields(sweep,row)))
            continue
        audit = sweep.audit(row)
        lanes = attempted(audit)
        if len(lanes)<3:
            incomplete.append(key)
            continue
        if sweep.history[key]["status"]=="UNSOLVED" and sweep.history[key].get("attempted_lanes")==lanes:
            continue
        commit(sweep,dict(itemKey=key,doi=row["doi"],title=row["title"],year=row["year"],
               status="UNSOLVED",origin=audit["origin"],source=None,path=None,size=0,sha256=None,ts=now(),
               **audit_fields(sweep,row)))
    counts = Counter(sweep.history[r["itemKey"]]["status"] for r in sweep.rows)
    remaining = len(sweep.rows)-sum(counts[k] for k in FINAL)
    if remaining != len(incomplete):
        raise ValueError("대상 큐와 최종 상태 합계 불일치")
    write_reports(sweep,counts,remaining)
    return 2 if remaining else 0


def write_reports(sweep,counts,remaining):
    report = v.location(sweep.voice["report"])
    prior = report.read_text(encoding="utf-8") if report.exists() else ""
    historical = ""
    marker = "## 이전 기관 프록시 회차"
    if marker in prior:
        historical = prior.split(marker,1)[1].split("\n## ",1)[0].strip()
    elif "## 기관 프록시 재수집" in prior:
        historical = prior.split("## 기관 프록시 재수집",1)[1].split("### 기존 프록시 HTML 응답",1)[0].strip()
    acquired = [sweep.history[r["itemKey"]] for r in sweep.rows if sweep.history[r["itemKey"]]["status"] in ACQUIRED]
    recovered = [e for e in acquired if e.get("recovery")]
    kept = Counter(e["status"] for e in recovered)
    captures = sum(e.get("acquisition")=="CAPTURE_PRINT" for e in recovered)
    replaced = sum(bool(e.get("alternate_capture")) for e in recovered)
    unique = len({e["sha256"] for e in acquired})
    started = min(datetime.fromisoformat(sweep.audit(r)["started"]) for r in sweep.targets)
    finished = datetime.now().astimezone()
    elapsed = (finished-started).total_seconds()
    lanes, prints, origin = defaultdict(Counter), defaultdict(Counter), defaultdict(Counter)
    unsolved = Counter()
    for row in sweep.targets:
        audit = sweep.audit(row)
        routes = audit["routes"]
        e = sweep.history[row["itemKey"]]
        origin[audit["origin"]][e["status"]]+=1
        for lane in attempted(audit):
            lanes[lane]["attempted"]+=1
        for lane in ("Crossref","Europe PMC"):
            if lane in routes and (routes[lane].get("http") or routes[lane].get("error")):
                lanes[lane]["attempted"]+=1
        journal = row["journal"] or "(저널 미기재)"
        if e["status"]=="UNSOLVED":
            unsolved[(journal," · ".join(e["attempted_lanes"]))]+=1
        b = routes.get("B",{})
        if b.get("performed"):
            prints[journal]["trials"]+=1
            prints[journal]["pilot"]+=int(bool(b.get("journal_pilot")))
            prints[journal]["rejected"]+=int(b.get("result")=="rejected_print_preview")
        if e.get("acquisition")=="CAPTURE_PRINT" and e["status"] in ACQUIRED:
            prints[journal]["valid"]+=1
        if e.get("alternate_capture"):
            prints[journal]["replaced"]+=1
    for e in recovered:
        lanes[e["lane"]][e["status"]]+=1
        if e.get("acquisition")=="CAPTURE_PRINT":
            lanes[e["lane"]]["print"]+=1
    lines = ["# URDesk 원문 확보 최종 보고서","",
             f"- 처리 기간 {started.isoformat(timespec='seconds')} ~ {finished.isoformat(timespec='seconds')} · 경과 {elapsed/60:.1f}분",
             f"- 이번 회차 {len(sweep.targets)}건 · 확보 {sum(kept[s] for s in v.SECURED_STATES)}건 · DUPLICATE {kept['DUPLICATE']}건",
             f"- 검증된 전문 인쇄 {captures+replaced}건 중 {replaced}건은 원본 PDF를 추가 확보했습니다. 최종 CAPTURE_PRINT {captures}건은 확보 건수에 포함됩니다.",
             f"- 원문 보유 항목 {len(acquired)}건 · 서로 다른 SHA-256 {unique}개",
             "- 보유 파일의 SHA-256, PDF 열림, 첫 페이지 서지 일치를 재검증했습니다."]
    distribution(lines,counts,len(sweep.rows))
    lines+=["","## 직전 상태에서의 변화","","| 직전 상태 | SECURED | DUPLICATE | UNSOLVED | 잔여 |","|---|---:|---:|---:|---:|"]
    for category,bucket in sorted(origin.items()):
        lines.append(row_text(category,sum(bucket[s] for s in v.SECURED_STATES),bucket["DUPLICATE"],bucket["UNSOLVED"],sum(bucket.values())-sum(bucket[k] for k in FINAL)))
    lines+=["","## 레인별 기여","","최종 인계 파일을 제공한 경로에 각 항목을 한 번 배정했습니다. 도서관 통합검색은 A에 포함됩니다. E에는 기존 DOI로 확보하지 못한 건의 제목·저자 기반 공개 버전 검색도 포함됩니다.",
            "","| 레인 | 경로 | 실제 시도 항목 | SECURED | DUPLICATE | 그중 CAPTURE_PRINT |","|---|---|---:|---:|---:|---:|"]
    for lane,description in DESCRIPTIONS.items():
        bucket=lanes[lane]
        lines.append(row_text(lane,description,bucket["attempted"],bucket["SECURED"],bucket["DUPLICATE"],bucket["print"]))
    lines+=["","## OA 리졸버별 결과","",
            "동일 DOI의 중복 서지도 항목 단위로 집계했습니다. 후보율의 분모는 정상 조회 또는 404로 미등재를 확인한 항목입니다.",
            "","| 리졸버 | 정상 조회·미등재 | URL 후보 항목 | 후보율 | 최종 회수 | 오류·요청 보류 | 미조회 |","|---|---:|---:|---:|---:|---:|---:|"]
    for name in NAMES:
        rs=[sweep.cache[r["itemKey"]]["resolvers"].get(name) for r in sweep.targets]
        good=sum(bool(r and r.get("result")!="service_error") for r in rs)
        urls=sum(bool(r and r.get("urls")) for r in rs)
        err=sum(bool(r and r.get("result")=="service_error") for r in rs)
        wins=sum(e.get("resolver")==name for e in recovered)
        lines.append(row_text(name,good,urls,f"{urls/good:.1%}" if good else "—",wins,err,sum(r is None for r in rs)))
    lines+=["","## 전문 인쇄 저널별 결과","","| 저널 | 대표 시험 | 실제 시도 항목 | 유효 전문 인쇄 | 최종 인쇄본 | 원본 대체 | 제외한 미리보기 | 인쇄 성공률 |","|---|---:|---:|---:|---:|---:|---:|---:|"]
    for journal,b in sorted(prints.items()):
        valid=b["valid"]+b["replaced"]
        lines.append(row_text(journal,b["pilot"],b["trials"],valid,b["valid"],b["replaced"],b["rejected"],f"{valid/b['trials']:.1%}" if b["trials"] else "—"))
    lines+=["","## UNSOLVED 저널별 시도 근거","",
            "같은 항목에서 실제로 수행한 A~E 레인 세 개 이상을 확인했습니다. 각 조합 뒤 괄호는 해당 항목 수입니다. 같은 레인의 재시도, 다른 항목의 대표 시험, 별도 보조 아카이브 조회는 이 기준에서 제외했습니다.",
            "","| 저널 | 항목 수 | 실제 시도 레인과 건수 |","|---|---:|---|"]
    per_journal=defaultdict(Counter)
    for (journal,which),n in unsolved.items():
        per_journal[journal][which]=n
    for journal,combos in sorted(per_journal.items(),key=lambda item:(-sum(item[1].values()),item[0])):
        detail=" / ".join(f"{which} ({n})" for which,n in combos.most_common())
        lines.append(row_text(journal,sum(combos.values()),detail))
    domains=Counter(urlsplit(e.get("source") or "").hostname or "(미기재)" for e in recovered)
    lines+=["","## 이번 회차 최종 파일 출처","","| 파일 출처 도메인 | 검증된 항목 수 |","|---|---:|"]
    lines.extend(row_text(k,n) for k,n in domains.most_common())
    from .voice_resume import historic_stats
    with v.location(sweep.voice["ledger"]).open(encoding="utf-8") as stream:
        statistics=historic_stats(json.loads(line) for line in stream if line.strip())
    lines+=["","## 누적 도메인별 HTTP 403","",
            "ledger의 원문 요청 관측값을 집계했습니다. 요청별 기록이 없는 초기 회차에는 HTTP 사유가 남은 결과 행과 판정된 파일 행을 사용했습니다. 브라우저의 하위 리소스와 리졸버 메타데이터 호출은 별도입니다.",
            "","| 도메인 | 누적 관측 건수 | HTTP 403 | 비율 |","|---|---:|---:|---:|"]
    for domain,b in sorted(statistics.items(),key=lambda item:(-item[1]["403"],item[0] or "")):
        lines.append(row_text(domain or "—",b["requests"],b["403"],f"{b['403']/b['requests']:.1%}"))
    if historical:
        lines+=["",marker,"",historical]
    v.write(report,"\n".join(lines)+"\n")
    write_handoff(sweep.cfg, sweep.rows, acquired, counts, finished.isoformat(timespec="seconds"))
    assert sum(unsolved.values())==counts["UNSOLVED"]
    assert all(len(sweep.history[r["itemKey"]].get("attempted_lanes",[]))>=3 for r in sweep.targets
               if sweep.history[r["itemKey"]]["status"]=="UNSOLVED")
    print(f"REMAINING={remaining} {dict(counts)} CAPTURE_PRINT={captures} NEW={dict(kept)}",flush=True)


def write_handoff(cfg, rows, acquired, counts, as_of, wave_notes=()):
    report = v.location(cfg["voice"]["report"])
    handoff = report.with_name("HANDOFF_NOTE.md")
    remaining = len(rows) - sum(counts[k] for k in FINAL)
    unique = len({entry["sha256"] for entry in acquired})
    captures = sum(entry.get("acquisition") == "CAPTURE_PRINT" for entry in acquired)
    titles = {row["itemKey"]: row["title"] for row in rows}
    lines=["# URDesk 등재 인계","",
           f"- 기준 시각 {as_of} · 전체 {len(rows)}건 · REMAINING={remaining}",
           f"- 원문 경로가 확인된 서지 {len(acquired)}건 · 서로 다른 파일 해시 {unique}개",
           f"- 원문 PDF {len(acquired)-captures}건 · 브라우저 전문 인쇄본 {captures}건",
           *wave_notes,
           f"- 임시 저장 폴더 {cfg['staging_dir']}",
           "- 표의 Zotero itemKey가 서지와 파일을 연결합니다. DUPLICATE 행에는 대조를 통과한 기존 실물 경로가 있습니다.",
           "- 등재 단계에서 잠정 파일명과 정본 경로를 확정한 뒤 linked_file 방식으로 연결합니다.",
           "- 취득 경로와 미해결 집계는 [최종 보고서](VOICE_ALL.md), 항목별 증거는 [ledger](../../state/voice_ledger.jsonl)에 있습니다."]
    distribution(lines,counts,len(rows))
    lines+=["","## 검증된 원문","","| itemKey | DOI | 제목 | 상태 | 취득 형식 | 레인 | 파일 경로 | SHA-256 |","|---|---|---|---|---|---|---|---|"]
    for e in acquired:
        lane = "outlink_bridge" if e.get("source") == "outlink_bridge" else e.get("lane","기존 검증")
        lines.append(row_text(e["itemKey"],e.get("doi") or "",e.get("title") or titles[e["itemKey"]],
                              e["status"],e.get("acquisition","PASS_MATCH"),lane,e["path"],e["sha256"]))
    v.write(handoff,"\n".join(lines)+"\n")


BRIDGE_DOMAINS = ("Elsevier", "OUP", "RoyalSociety")
BRIDGE_OUTCOMES = {"verified", "blocked", "missing", "failed", "gated", "pending"}
BASIS_LABELS = {
    "individual_proxy_403": "해당 논문의 프록시 요청에서 403 관측",
    "inherited_proxy_probe_403": "같은 프록시의 대표 논문에서 403 관측",
    "cell_lane_sciencedirect_fallback": "이전 Cell 대상의 ScienceDirect 대체 경로",
    "prior_proxy_lane_gated": "이전 회차에서 해당 출판사 프록시 경로 보류",
    "publisher_gate_with_crossref_landing": "이전 출판사 보류 기록 및 Crossref 랜딩 확인",
    "denied_landing_with_crossref": "출판사 경로 보류 후 Crossref에서 랜딩 확인",
}
OUTCOME_LABELS = {"verified":"검증 회수", "blocked":"접근 거부", "missing":"링크 미확인",
                  "failed":"기타 실패", "gated":"대표 확인 후 보류", "pending":"처리 대기"}
REASON_LABELS = {
    "no_verified_pdf_response":"검증할 PDF 응답 없음",
    "inline_pdf_bytes_unavailable":"브라우저에 표시된 PDF의 파일 데이터 수신 실패",
    "article_identifier_unavailable":"출판사 논문 식별자 미확인", "no_pdf":"PDF 링크 미확인",
    "permission_required":"접근 권한 필요", "access_challenge":"접근 확인 화면",
    "outlink_access_denied":"EDS 경유 후 접근 거부", "component_doi_mismatch":"심사 자료·원 논문의 DOI 불일치",
    "FAIL_MATCH":"첫 페이지 서지 불일치", "FAIL_FORMAT":"PDF 형식 오류",
    "FAIL_RENDER":"PDF 생성 형식 검증 실패", "TimeoutError":"브라우저 응답 시간 초과",
}
HISTORY_START = "<!-- VOICE_BRIDGE_HISTORY_START -->"
HISTORY_END = "<!-- VOICE_BRIDGE_HISTORY_END -->"


def rate_limit_notes(cohort, results, scheduling):
    kst = timezone(timedelta(hours=9))
    notes = []
    for domain in BRIDGE_DOMAINS:
        schedule = (scheduling or {}).get(domain) or {}
        if not schedule.get("resume_after"):
            continue
        entries = [results.get(key, {}) for key, group in cohort.items() if group == domain]
        pending = sum(result.get("outcome", "pending") == "pending" for result in entries)
        outstanding = schedule.get("pending", pending)
        if not outstanding:
            continue
        unattempted = sum(result.get("outcome", "pending") == "pending" and not result.get("attempted") for result in entries)
        deadline = datetime.fromisoformat(schedule["resume_after"])
        deadline = (deadline if deadline.tzinfo else deadline.replace(tzinfo=kst)).astimezone(kst)
        attempts = []
        for result in entries:
            chain = []
            while result:
                chain.append(result)
                result = result.get("previous_attempt")
            attempts.extend(reversed(chain))
        latest = {}
        support_count = 0
        def attempt_time(result):
            value = result.get("finished") or result.get("ts")
            if not value:
                return datetime.min.replace(tzinfo=kst)
            when = datetime.fromisoformat(value)
            return when if when.tzinfo else when.replace(tzinfo=kst)

        for result in sorted(attempts, key=attempt_time):
            limited = [event for event in result.get("events", ()) if event.get("http") == 429]
            if limited:
                latest = limited[-1]
                if any(e.get("publisher_code") == "CPE00002" and "contact" in e.get("rate_limit_message","").lower()
                       and "support" in e.get("rate_limit_message","").lower() for e in limited):
                    support_count += 1
            if result.get("outcome") == "verified":
                support_count = 0
                latest = {}
        header = str(latest.get("retry_after") or "").strip()
        retry_after = ""
        if header.isascii() and header.isdecimal() and len(header) <= 12:
            retry_after = f"{int(header)}초"
        elif header:
            try:
                retry_date = parsedate_to_datetime(header)
                if retry_date.tzinfo:
                    retry_after = retry_date.astimezone(kst).isoformat(timespec="seconds")
            except (ValueError, TypeError, OverflowError):
                pass
        note = (f"- {domain} HTTP 429 · 다음 요청 대기 {outstanding}건 "
                f"(미시도 {unattempted}건, 시도 후 재시도 대기 {max(0,outstanding-unattempted)}건)")
        if retry_after:
            note += f" · Retry-After {retry_after} · 응답 기준 다음 요청 시각"
        else:
            note += " · 다음 확인 예정 시각"
        note += f" {deadline.isoformat(timespec='seconds')} (한국 시각)"
        if min(support_count, schedule.get("limited_since_success", support_count)) >= 3:
            note += f" · 출판사 지원팀 문의 안내(CPE00002) {support_count}회, 이후 검증된 PDF 0건"
        notes.append(note)
    return notes


def write_bridge_reports(cfg, cohort, results, *, as_of=None, domain_checks=None, scheduling=None):
    """Rebuild the two public reports from latest ledger statuses and item-level bridge evidence."""
    voice = cfg["voice"]
    rows = v.read_queue(voice["queue"])
    keys = {row["itemKey"] for row in rows}
    if len(keys) != len(rows) or not set(cohort) <= keys or not set(results) <= set(cohort):
        raise ValueError("회차 대상 또는 결과의 itemKey가 큐와 일치하지 않습니다.")
    if not set(cohort.values()) <= set(BRIDGE_DOMAINS):
        raise ValueError("알 수 없는 브릿지 출판사입니다.")
    history = {}
    attempted_lanes = {}
    with v.location(voice["ledger"]).open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            entry = json.loads(line)
            key = entry.get("itemKey")
            if key not in keys or entry.get("event") is not None or not entry.get("status"):
                continue
            history[key] = entry
            if entry.get("attempted_lanes"):
                attempted_lanes[key] = entry["attempted_lanes"]
    if keys != history.keys():
        raise ValueError(f"ledger에 최종 상태가 없는 서지 {len(keys-history.keys())}건")
    validate_acquired(rows, history)
    counts = Counter(entry["status"] for entry in history.values())
    acquired = [history[row["itemKey"]] for row in rows if history[row["itemKey"]]["status"] in ACQUIRED]
    captures = sum(entry.get("acquisition") == "CAPTURE_PRINT" for entry in acquired)
    remaining = len(rows) - sum(counts[k] for k in FINAL)
    if as_of is None:
        as_of = max((e.get("ts") or "" for e in (*history.values(), *results.values())), default="") or "기록 없음"
    if isinstance(as_of, datetime):
        as_of = as_of.isoformat(timespec="seconds")

    by_domain = {domain: Counter() for domain in BRIDGE_DOMAINS}
    basis_counts = Counter()
    reasons = Counter()
    retry_counts = Counter()
    inline_retries = Counter()
    for key, domain in cohort.items():
        entry, result = history[key], results.get(key, {})
        bucket = by_domain[domain]
        bucket["eligible"] += 1
        basis = result.get("basis")
        if basis:
            basis_counts[domain, basis] += 1
        outcome = result.get("outcome", "pending")
        if outcome not in BRIDGE_OUTCOMES:
            raise ValueError(f"알 수 없는 outlink 결과 {key} {outcome}")
        secured = entry["status"] in ACQUIRED
        verified = secured and entry.get("source") == "outlink_bridge"
        if outcome == "verified" and not verified:
            raise ValueError(f"실물과 ledger에 대응하지 않는 회수 기록 {key}")
        if verified:
            outcome = "verified"
            bucket[entry["status"]] += 1
        elif outcome != "pending":
            reasons[domain, outcome, result.get("reason") or "기록 없음"] += 1

        # One catalogue visit counts once per item, even if a later retry used a direct article URL.
        attempt = result
        eds_used = False
        earlier_inline_error = False
        while attempt:
            eds_used |= any(event.get("stage") == "eds_outlink" for event in attempt.get("events", []))
            attempt = attempt.get("previous_attempt")
            if attempt and attempt.get("reason") == "inline_pdf_bytes_unavailable":
                earlier_inline_error = True
        if earlier_inline_error:
            inline_retries[outcome] += 1
        bucket["eds_used"] += int(eds_used)
        if verified:
            bucket["verified_with_eds"] += int(eds_used)
            bucket["verified_without_eds"] += int(not eds_used)
            final_events = result.get("events") or []
            if final_events and final_events[-1].get("stage") == "eds_outlink":
                bucket["verified_eds_response"] += 1
        previous = result.get("previous_attempt")
        if previous:
            retry_counts[domain, previous.get("reason") or "기록 없음", outcome] += 1
        bucket[outcome] += 1
        bucket["attempted"] += int(verified or bool(result.get("attempted")))
        bucket["unsecured"] += int(not secured)
    totals = sum(by_domain.values(), Counter())
    bridge_remaining = totals["pending"]
    wave_notes = [
        f"- Outlink 브릿지 대상 {len(cohort)}건 · 논문별 요청 {totals['attempted']}건 · 검증 회수 {totals['verified']}건 "
        f"(확보 {sum(totals[s] for s in v.SECURED_STATES)}, DUPLICATE {totals['DUPLICATE']})",
        f"- 서지별 공식 EDS 원문 링크 사용 {totals['eds_used']}건 · 이 중 검증 회수 {totals['verified_with_eds']}건 "
        f"· EDS 사용 기록 없이 검증 회수 {totals['verified_without_eds']}건",
        f"- 브릿지 결과 미확정 {bridge_remaining}건 · 대상 중 원문 미확보 {totals['unsecured']}건",
        *rate_limit_notes(cohort, results, scheduling),
    ]
    lines = [
        "# URDesk 원문 확보 최종 보고서", "",
        f"- 기준 시각 {as_of} · 전체 {len(rows)}건 · REMAINING={remaining}",
        *wave_notes,
        f"- 보유 서지 {len(acquired)}건 · 서로 다른 SHA-256 {len({e['sha256'] for e in acquired})}개 · CAPTURE_PRINT {captures}건",
        "- 보유 건마다 파일의 SHA-256, PDF 열림과 서지 일치를 재검증했습니다.",
    ]
    distribution(lines, counts, len(rows))
    lines += [
        "", "## Outlink 브릿지 도메인별 회수", "",
        "논문별 요청은 해당 서지의 출판사 랜딩 또는 원문을 요청한 항목 수입니다. 호스트 접속과 메타데이터 조회는 이 수에서 제외했습니다.",
        "검증 회수에는 기존 파일과 대조한 중복이 포함됩니다. 대표 논문의 확인에서 멈춘 도메인은 후속 항목을 ‘대표 확인 후 보류’에 집계했습니다.",
        "전체 REMAINING은 최종 상태가 없는 항목 수이며, 브릿지 처리 대기는 이번 회차에서 결과가 아직 없는 항목 수입니다.",
        "",
        "| 도메인 | 대상 | 논문별 요청 | 검증 회수 | 그중 중복 | 접근 거부 | 링크 미확인 | 기타 실패 | 대표 확인 후 보류 | 처리 대기 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    fields = ("eligible","attempted","verified","DUPLICATE","blocked","missing","failed","gated","pending")
    for domain, bucket in (*by_domain.items(), ("합계",totals)):
        lines.append(row_text(domain, *(bucket[field] for field in fields)))
    lines += ["", "### 공식 EDS 원문 링크 사용", "",
              "도서관이 발급한 원문 링크를 실제로 연 항목을 집계했습니다. 최초 요청과 재시도에서 같은 링크를 여러 번 열어도 한 건입니다. "
              "‘EDS 응답에서 PDF 수신’은 최종 검증 파일을 전달한 요청이 공식 원문 링크였던 경우입니다.",
              "", "| 도메인 | 전체 검증 회수 | EDS 링크 사용 항목 | EDS 사용 후 검증 회수 | 그중 EDS 응답에서 PDF 수신 | EDS 사용 기록 없이 검증 회수 |",
              "|---|---:|---:|---:|---:|---:|"]
    for domain, bucket in (*by_domain.items(), ("합계",totals)):
        lines.append(row_text(domain, bucket["verified"], bucket["eds_used"], bucket["verified_with_eds"],
                              bucket["verified_eds_response"], bucket["verified_without_eds"]))
    if reasons:
        lines.extend(["", "### 이번 회차 도메인별 최종 미회수 사유", "",
                      "| 도메인 | 최종 결과 | 최종 사유 | 기록 코드 | 항목 수 |", "|---|---|---|---|---:|"])
        for (domain,outcome,reason),n in sorted(reasons.items(), key=lambda pair:(BRIDGE_DOMAINS.index(pair[0][0]),-pair[1],pair[0][2])):
            label = reason.replace("HTTP_", "HTTP ") if reason.startswith("HTTP_") else REASON_LABELS.get(reason, reason)
            lines.append(row_text(domain, OUTCOME_LABELS[outcome], label, reason, n))
    if retry_counts:
        lines.extend(["", "### 재시도 전후 결과", "",
                      "이전 요청을 보존한 항목을 직전 시도의 실패 사유와 재시도 후 상태로 집계했습니다. 전체 회수와 미회수에는 최종 결과만 한 번 반영했습니다."])
        if inline_retries:
            lines.extend(["", f"전체 시도 이력에서 인라인 PDF 수신 오류가 발생했던 {sum(inline_retries.values())}건 중 "
                          f"{inline_retries['verified']}건의 원문을 최종 검증했습니다. 아래 표는 각 논문의 마지막 재시도 직전 사유를 표시합니다."])
        lines.extend(["", "| 도메인 | 이전 사유 | 재시도 후 결과 | 항목 수 |", "|---|---|---|---:|"])
        for (domain,reason,outcome),n in sorted(retry_counts.items()):
            lines.append(row_text(domain, REASON_LABELS.get(reason,reason), OUTCOME_LABELS[outcome], n))
    if domain_checks:
        lines.extend(["", "### 세션 및 대상 선정 근거", "", "| 도메인 | 세션 및 대표 논문 확인 결과 |", "|---|---|"])
        lines.extend(row_text(domain, domain_checks[domain]) for domain in BRIDGE_DOMAINS if domain in domain_checks)
    if basis_counts:
        lines.extend(["", "| 도메인 | 대상 선정 근거 | 항목 수 |", "|---|---|---:|"])
        lines.extend(row_text(domain, BASIS_LABELS.get(basis,basis), n) for (domain,basis),n in sorted(basis_counts.items()))

    journals = defaultdict(Counter)
    for row in rows:
        key = row["itemKey"]
        if history[key]["status"] != "UNSOLVED":
            continue
        lanes = list(attempted_lanes.get(key, ()))
        if results.get(key, {}).get("attempted") and "outlink_bridge" not in lanes:
            lanes.append("outlink_bridge")
        journals[row.get("journal") or "(저널 미기재)"][" · ".join(lanes) or "레인 정보 없음"] += 1
    lines += ["", "## UNSOLVED 저널별 시도 근거", "",
              "| 저널 | 항목 수 | 실제 시도 레인과 건수 |", "|---|---:|---|"]
    for journal, combinations in sorted(journals.items(), key=lambda pair:(-sum(pair[1].values()), pair[0])):
        detail = " / ".join(f"{lane} ({n})" for lane,n in combinations.most_common())
        lines.append(row_text(journal, sum(combinations.values()), detail))
    lines.append(row_text("합계", counts["UNSOLVED"], ""))

    report = v.location(voice["report"])
    prior = report.read_text(encoding="utf-8") if report.exists() else ""
    if HISTORY_START in prior:
        if HISTORY_END not in prior:
            raise ValueError("보고서의 이전 회차 보관 구간이 손상되었습니다.")
        prior = prior.split(HISTORY_START,1)[1].split(HISTORY_END,1)[0].strip()
    if prior.strip():
        lines.extend(["", "## 이전 회차 기록", "", "<details>", "<summary>이전 회차 종료 당시 보고서</summary>",
                      "", HISTORY_START, prior.strip(), HISTORY_END, "", "</details>"])
    else:
        lines.extend(["", HISTORY_START, HISTORY_END])
    v.write(report, "\n".join(lines)+"\n")
    write_handoff(cfg, rows, acquired, counts, as_of, wave_notes)
    return dict(counts=dict(counts), remaining=remaining, bridge_remaining=bridge_remaining,
                bridge_unsecured=totals["unsecured"], verified=totals["verified"], attempted=totals["attempted"],
                by_domain=by_domain, captures=captures)
