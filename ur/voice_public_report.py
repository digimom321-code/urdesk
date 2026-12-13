"""Verify latest files and rebuild the F–I section of VOICE_ALL.md from the append-only journal."""

from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from . import voice as v
from .voice_public import HELD, LANES, Journal, author_retry, deferred_pdfs
from .voice_recovery import now
from .voice_recovery_report import row_text, validate_acquired


OLD = "<!-- VOICE_BEFORE_FGHI -->"
END = "<!-- END_VOICE_BEFORE_FGHI -->"
NAMES = {"F":"Internet Archive Scholar·Wayback", "G":"PDF 웹검색", "H":"프리프린트", "I":"저자 공개 사본"}


def report(cfg):
    j = Journal(cfg)
    ids = {r["itemKey"] for r in j.targets}
    keys = {r["itemKey"] for r in j.rows}
    if len(keys) != len(j.rows) or keys != set(j.history):
        raise ValueError("큐·원장 키 불일치")
    bridge = {k for k,e in j.bridge.items() if e.get("outcome") != "verified"}
    baseline = Counter(j.baseline[k]["status"] for k in keys)
    counts = Counter(j.history[k]["status"] for k in keys)
    newly_held = [j.history[k] for k in ids if j.history[k]["status"] in HELD]
    pending, unresolved = [], []
    archive_pending = {r["itemKey"] for r in j.pending("F")}
    reasons = Counter()
    successes, attempted = {}, {}
    for lane in LANES:
        successes[lane] = Counter(e["status"] for e in newly_held if e.get("lane") == lane)
        attempted[lane] = sum(lane in j.history[k].get("new_lane_evidence", {}) for k in ids)
    for row in j.targets:
        key = row["itemKey"]
        e = j.history[key]
        if e["status"] in HELD:
            ev = e.get("new_lane_evidence", {})
            if any(ch not in ev for ch in LANES[:LANES.index(e["lane"])+1]):
                raise ValueError(f"회수 이전 레인 증거 없음 {key}")
            data = Path(e["path"]).read_bytes()
            check, pre = j.identity(row, data, e["source_url"], e["version"], {})
            if check != "PASS_MATCH" or pre != (e["status"] == "SECURED_PREPRINT"):
                raise ValueError(f"판본 대조 실패 {key} {check}")
        elif (key not in archive_pending and not deferred_pdfs(e) and not author_retry(e.get("new_lane_evidence",{}), row["title"], j.author_index.get(key))
                and e.get("reason_code") in cfg["unsolved_reasons"]
                and all(ch in e.get("new_lane_evidence", {}) for ch in LANES)):
            unresolved.append(e)
            reasons[e["reason_code"]] += 1
        else:
            pending.append(key)
    colors = []
    validate_acquired(j.rows, j.history, color_profile_warnings=colors)
    if len(newly_held) + len(unresolved) + len(pending) != len(ids):
        raise ValueError("회차 분모 불일치")
    if len(newly_held) != sum(sum(x.values()) for x in successes.values()):
        raise ValueError("레인별 회수 합계 불일치")
    if not pending:
        n = len(ids)
        for lane in LANES:
            additionally_checked = sum(lane in e.get("new_lane_evidence",{}) and LANES.index(e["lane"]) < LANES.index(lane)
                                      for e in newly_held)
            if attempted[lane] != n + additionally_checked:
                raise ValueError(f"{lane} 레인 분모 불일치")
            n -= sum(successes[lane].values())
        if n != len(unresolved):
            raise ValueError("최종 미확보 합계 불일치")
    exit_code = 2 if pending else 0
    held = [j.history[k] for k in keys if j.history[k]["status"] in HELD]
    fresh = sum(e.get("file_disposition") == "SECURED" for e in newly_held)
    duplicates = len(newly_held) - fresh
    bcounts = Counter(j.history[k]["status"] for k in bridge & ids)
    jasa = {r["itemKey"] for r in j.targets if
            v.normalized(r["journal"]).removeprefix("the")=="journaloftheacousticalsocietyofamerica" or
            ((j.cache.get(r["itemKey"],{}).get("primary_location") or {}).get("source") or {}).get("issn_l")=="0001-4966"}
    jasa_wins = Counter(e["lane"] for e in newly_held if e["itemKey"] in jasa)
    preprint_files = Counter(e.get("file_disposition") for e in newly_held if e["status"]=="SECURED_PREPRINT")
    versions = {"article":"논문 사본", "preprint":"프리프린트", "accepted_manuscript":"채택 원고",
                "author_copy":"저자 사본", "meeting_abstract":"학회 배포 초록"}
    lines = ["# URDesk 원문 확보 보고서","",f"기준 시각 {now()}",
        "", f"전체 {len(keys)}건 중 검증 파일 보유 {len(held)}건, 고유 SHA-256 {len({e['sha256'] for e in held})}개. "
            f"이번 회차에 {len(newly_held)}건을 확보했고 새 파일 {fresh}개를 저장했다. {duplicates}건은 기존 파일과 일치했다.",
        "", f"시작 원장의 UNSOLVED는 {baseline['UNSOLVED']}건이었다. 브릿지 미회수 {len(bridge)}건 중 "
            f"{len(bridge & ids)}건이 여기에 포함돼 수집 대상은 고유 {len(ids | bridge)}건이다.",
        "", f"`REMAINING={len(pending)}` · `EXIT={exit_code}` · `UNSOLVED_FINAL={len(unresolved)}`",
        "", "REMAINING은 추가 탐색이나 최종 판정이 남은 서지 수다. UNSOLVED FINAL은 이번 탐색을 마친 뒤에도 검증 파일이 없는 서지 수다.",
        "", "## 전체 원장 상태", "", "| 상태 | 시작 | 현재 |", "|---|---:|---:|"]
    for s in ("SECURED","SECUREDKNOWN","SECURED_PREPRINT","DUPLICATE","UNSOLVED"):
        if s != "SECUREDKNOWN" or baseline[s] or counts[s]:
            lines.append(row_text(s,baseline[s],counts[s]))
    lines.append(row_text("전체",sum(baseline.values()),sum(counts.values())))
    if colors:
        lines += ["",f"{', '.join(colors)}의 PDF를 검사할 때 내장 색상 프로필을 읽는 과정에서 MuPDF 경고가 있었다. "
                  "SHA-256과 첫 쪽 텍스트 검증은 통과했다."]
    old_preprints = Counter(e["status"] for e in j.baseline.values() if e["status"] in HELD and (e.get("doi") or "").casefold().startswith(
        ("10.48550/arxiv.","10.31234/","10.31219/","10.1101/","10.64898/","10.21203/")))
    lines.extend(["",f"SECURED_PREPRINT는 이번 회차에서 파일 판본을 식별한 결과다. 이전 보유분에도 프리프린트 DOI가 있는 서지 {sum(old_preprints.values())}건이 있었으며, "
               f"그 원장 상태는 SECURED {old_preprints['SECURED']}건, DUPLICATE {old_preprints['DUPLICATE']}건이다.",
        "", "## 레인별 검증 결과", "", "| 레인 | 대상 | SECURED | DUPLICATE | SECURED_PREPRINT | 검증 회수 | 성공률 |",
        "|---|---:|---:|---:|---:|---:|---:|"])
    for lane in LANES:
        bucket = successes[lane]
        n, d = sum(bucket.values()), attempted[lane]
        lines.append(row_text(lane+" · "+NAMES[lane], d,bucket["SECURED"],bucket["DUPLICATE"],
                              bucket["SECURED_PREPRINT"],n,f"{n/d:.1%}" if d else "—"))
    overlaps = Counter((e["lane"], lane) for e in newly_held for lane in LANES[LANES.index(e["lane"])+1:]
                       if lane in e.get("new_lane_evidence", {}))
    for (winner, later), n in sorted(overlaps.items()):
        lines += ["",f"{winner} 재조회로 확보한 {n}건은 그 전에 {later}에서도 조회해 {later}의 분모에 포함했다."]
    lines += ["",f"각 레인의 분모는 해당 레인에서 조회 또는 건너뛴 사유를 기록한 고유 서지 수다. "
        f"전체 회수율은 {len(newly_held)}/{len(ids)} ({len(newly_held)/len(ids):.1%})다.",
        "",f"이번 프리프린트 중 새 파일은 {preprint_files['SECURED']}건, 같은 SHA-256의 기존 파일을 사용한 서지는 {preprint_files['DUPLICATE']}건이다.",
        "",f"브릿지 미회수 {len(bridge)}건 중 SECURED {bcounts['SECURED']}건, DUPLICATE {bcounts['DUPLICATE']}건, "
           f"SECURED_PREPRINT {bcounts['SECURED_PREPRINT']}건, 미확보 {bcounts['UNSOLVED']}건.",
        "",f"JASA는 저널명 또는 ISSN-L 0001-4966으로 대조했다. 대상 {len(jasa)}건에서 "
            f"F {jasa_wins['F']}건, G {jasa_wins['G']}건, H {jasa_wins['H']}건, I {jasa_wins['I']}건을 확보했다.",
        "", "## 조회 범위","", "F는 Fatcat 구 API, 현행 DOI 조회와 파일·웹 캡처, Scholar 브라우저 검색을 사용했다. "
        "원문 후보에는 Internet Archive 항목 및 기존 원문 URL의 Wayback 캡처도 포함했다. "
        "[Fatcat API 명세](https://scholar.archive.org/api/fatcat/v2/openapi.json)"]
    evidence = [j.history[r["itemKey"]].get("new_lane_evidence", {}) for r in j.targets]
    deferred = [p for ev in evidence for p in ev.get("G",{}).get("pdfs",[]) if p.get("cdp_after")]
    deferred_hits = sum(p.get("verdict")=="PASS_MATCH" for p in deferred)
    author_sites = Counter()
    for ev in evidence:
        for site in {(urlsplit(z["url"]).hostname or "").removeprefix("www.") for z in ev.get("I",{}).get("landings",[])}:
            author_sites[site] += 1
    fa = [e["F"] for e in evidence if "F" in e]
    v0 = Counter(str(ev["fatcat_v0"]["http"]) for ev in fa if "fatcat_v0" in ev)
    v2 = Counter(str(ev["fatcat_v2"]["http"]) for ev in fa if "fatcat_v2" in ev)
    def summary(c):
        return ", ".join(f"{k} {n}건" for k,n in sorted(c.items())) or "—"
    lines += ["",f"Fatcat 구 API 응답 {summary(v0)}. 현행 API 응답 {summary(v2)}. HTTP 0은 응답을 받기 전에 끝난 요청이다. "
                 f"DOI 조회를 하지 않은 {len(fa)-sum(v0.values())}건은 제목으로 검색했다.",
              "",f"G에서 서버의 재시도 시각이 지정된 PDF 후보는 {len(deferred)}개다. 이후 CDP로 응답을 확인한 후보 "
                 f"{sum('cdp_http' in p for p in deferred)}개 중 {deferred_hits}개가 파일 검증을 통과했다.",
              "", "H는 하이픈·공백·줄바꿈·대소문자를 정규화한 제목의 유사도가 0.92를 초과할 때 파일을 대조했다. "
                  "bioRxiv 제목 탐색에는 Crossref와 Europe PMC의 프리프린트 색인을 이용하고 후보를 원저장소와 대조했다.",
              "",f"I에서 실제 공개 페이지를 연 서지는 {summary(author_sites)}이다. DDG와 Bing을 보완해 Brave의 공개 검색 결과도 확인했다. "
                  f"G의 공개 링크에서 저자 플랫폼을 식별한 서지는 {sum(bool(ev.get('I',{}).get('g_publication_pages')) for ev in evidence)}건이다. "
                  f"보조 웹 색인에서는 {len(j.author_index)}건을 조회해 {sum(bool(i.get('results')) for i in j.author_index.values())}건에서 제목이 일치하는 플랫폼 페이지를 찾았다.",
              "", "| 레인 | 서비스·결과 | 서지 수 |","|---|---|---:|"]
    for lane in ("G","I"):
        tally = Counter((r["engine"],r["outcome"]) for ev in evidence for r in ev.get(lane,{}).get("search",[]))
        for (engine,outcome),n in sorted(tally.items()):
            lines.append(row_text(lane,engine+" · "+outcome,n))
    for name in ("arXiv","PsyArXiv","bioRxiv","lingBuzz"):
        tally = Counter("조회 완료" if not src.get("error") else src["error"] for ev in evidence
                        for src in [ev.get("H",{}).get("sources",{}).get(name)] if src is not None)
        for outcome,n in tally.items():
            lines.append(row_text("H", name+" · "+outcome,n))
    for outcome,n in Counter(ev["I"].get("outcome","") for ev in evidence if "I" in ev).items():
        lines.append(row_text("I",outcome,n))
    rendered = [e for e in newly_held if e.get("preprint_rendition") == "OSF MFR"]
    if rendered:
        lines += ["",f"PsyArXiv의 기본 첨부파일이 Word인 {len(rendered)}건은 OSF가 공개 제공하는 PDF 판본을 수신해 첫 쪽 제목과 SHA-256을 확인했다. "
                  f"해당 서지는 {', '.join(sorted(e['itemKey'] for e in rendered))}이다. [OSF 파일 렌더러](https://mfr.readthedocs.io/en/latest/overview.html)"]
    for e in unresolved:
        for candidate in e.get("new_lane_evidence", {}).get("H", {}).get("pdfs", []):
            if candidate.get("source_sha256_matched") and candidate.get("first_page_title_tokens"):
                found, total = candidate["first_page_title_tokens"]
                lines += ["",f"{e['itemKey']} · {e.get('doi')}의 저장소 지정 파일은 SHA-256이 일치했다. "
                          f"첫 쪽에서 확인한 서지 제목 토큰은 {found}/{total}개로 검증 기준 80%에 미달해 미확보에 포함했다."]
                break
    reviews = {e["itemKey"] for e in j.history.values() if e.get("file_review")}
    quarantined = {p["sha256"] for key in reviews for p in j.history[key]["file_review"]
                   if (j.stage / "_quarantine" / (p["sha256"] + ".pdf")).is_file()}
    lines += ["",f"첫 쪽에서 제목이 검출된 후보 중 {len(reviews)}개 서지의 초기 파일 판정을 정정하고 해당 레인부터 다시 조회했다. "
              f"기각된 신규 파일 {len(quarantined)}개는 `_voice_ur/_quarantine`에 보관했다. 이력서, 포스터, 목차, 다른 게재판과 부속자료를 검증 회수에서 제외했다.",
              "", "## UNSOLVED FINAL 사유","", "| 코드 | 근거 | 서지 수 |","|---|---|---:|"]
    for reason,n in reasons.most_common():
        lines.append(row_text(reason,cfg["unsolved_reasons"][reason],n))
    lines.append(row_text("합계","",len(unresolved)))
    lines += ["","사유는 각 서지에서 관측한 대표 사유 하나다. 서비스 조회 실패와 개별 PDF 후보의 기각 기록은 원장에 함께 남겼다.",
              "", "## 이번 회차 검증 파일", "",
              "| itemKey | 레인 | 상태 | 자료 유형 | DOI | 제목 | 파일명 | SHA-256 |","|---|---|---|---|---|---|---|---|"]
    for e in sorted(newly_held,key=lambda e:(e["lane"],e["title"].casefold())):
        lines.append(row_text(e["itemKey"],e["lane"],e["status"],versions.get(e["version"],e["version"]),
                              e.get("doi") or "—",e["title"],Path(e["path"]).name,e["sha256"]))
    for e in newly_held:
        if e.get("title_note"):
            lines.extend(["",f"{e['itemKey']} 판본 메모 · {e['title_note']}."])
    lines += ["", "<details><summary>미확보 서지별 사유</summary>", "",
              "| itemKey | 사유 | DOI | 제목 |","|---|---|---|---|"]
    for e in sorted(unresolved,key=lambda e:(e["reason_code"],e["itemKey"])):
        lines.append(row_text(e["itemKey"],e["reason_code"],e.get("doi") or "—",e["title"]))
    lines += ["","</details>","", "원장에는 원본 경로, SHA-256, 레인별 요청 결과를 기록했다. [수집 원장](../../state/voice_ledger.jsonl)"]
    path = v.location(cfg["voice"]["report"])
    old = path.read_text(encoding="utf-8")
    if OLD in old:
        old = old.split(OLD,1)[1].split(END,1)[0].strip()
    lines += ["", "<details><summary>직전 회차 보고서 원본</summary>", "", OLD, old.strip(), END, "", "</details>", ""]
    v.write(path,"\n".join(lines))
    print(f"REMAINING={len(pending)} EXIT={exit_code} UNSOLVED_FINAL={len(unresolved)}",flush=True)
    return exit_code


if __name__ == "__main__":
    cfg = v.config()
    with v.acquisition_lock(cfg):
        raise SystemExit(report(cfg))
