"""레시피 계층 러너 v0 — [트랙2] Clone 손-정형 완성.

recipes.yaml의 레시피 1건을 실행한다. 설계 규약(recipes.yaml 머리 주석):
  · 성공 판정은 wait_marker로만 한다(자기 보고 금지).
  · 결과마다 site_ledger 행 1건 — actor="RECIPE", recipe_id 포함.
  · C2-3 레시피는 실행 전 승인 단추(사람 확인)가 필요함을 결과에 표시하고,
    approval 미확인이면 실행하지 않는다(REPORT_ONLY).
  · 락: 같은 app·사이트의 세션 락과 공유(app이 ur-work 사이트 키면
    urdesk-locks의 slot/battery 락 규약을 따르고, 그 외는 recipe-<app> 락)
    — 같은 앱·사이트 동시 실행 금지(작업 대장).
  · DENIED·RATE_LIMIT(차단 우선 상속): 기록 후 전체 정지.
  · B형은 로그인 단계가 없고 preflight(세션 사전 점검) 실패 시
    HUMAN_REQUIRED 종착 — 자동 재로그인 시도 안 함(claude.ai 탐침 판정).
"""
import argparse
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import yaml

from ur import sitefiles as files

RECIPES_FILE = files.ROOT / "recipes.yaml"
OUT_DIR = files.ROOT / "out" / "recipes"
ACTOR = "RECIPE"
ID_RE = re.compile(r"[a-z][a-z0-9_.]{0,62}")
MAX_WAIT = 30
ACTIONS = ("goto", "click", "fill", "key", "wait", "exec_local", "http_get")
DENY_PATTERNS = ("denied", "rate_limit", "access_denied")
BLOCK_TEXTS = ("Access denied", "blocked", "unusual traffic", "비정상 접근")
# http_get 허용 호스트 — 레시피가 임의 주소를 긁지 않게 한다(확장은 편집으로).
HTTP_GET_ALLOWED_HOSTS = ("desktop-efgv2te.tail8f1466.ts.net",)
JSON_COND_RE = re.compile(r"^([A-Za-z0-9_.]+)\s*(==|!=|<=|>=|<|>)\s*(.+?)$")
# 전용 프로필 브라우저 경로(cdP)에서만 쓰는 프로필 이름 형식 — 임의 경로 차단
CDP_PROFILE_RE = re.compile(r"\.urdesk-profiles/[a-z0-9_-]{1,40}")


class RecipeError(RuntimeError):
    pass


def load_recipes():
    doc = yaml.safe_load(RECIPES_FILE.read_text(encoding="utf-8"))
    entries = doc.get("recipes") or {}
    validated = {}
    for rid, spec in entries.items():
        validated[rid] = validate(rid, spec)
    return validated


def validate(rid, spec):
    if not ID_RE.fullmatch(rid):
        raise RecipeError(f"recipe_id 형식 위반: {rid}")
    spec = dict(spec)
    if not str(spec.get("app", "")).strip():
        raise RecipeError(f"{rid}: app 필수")
    if spec.get("permission") not in ("C2-2", "C2-3"):
        raise RecipeError(f"{rid}: permission은 C2-2·C2-3 중 하나")
    if spec.get("type") not in ("A형", "B형"):
        raise RecipeError(f"{rid}: type은 A형·B형 중 하나")
    marker = spec.get("wait_marker") or {}
    if marker.get("kind") not in ("text", "file", "selector", "json") or not str(marker.get("value", "")).strip():
        raise RecipeError(f"{rid}: wait_marker(kind text|file|selector|json + value) 필수 — 자기 보고 차단")
    on_fail = spec.get("on_fail") or {}
    if on_fail.get("action") != "stop" or not on_fail.get("record", True):
        raise RecipeError(f"{rid}: on_fail은 기록 후 정지(stop+record)만 허용")
    steps = spec.get("steps") or []
    if spec["type"] == "B형":
        for step in steps:
            if step.get("action") in ("fill", "click") and step.get("purpose") == "login":
                raise RecipeError(f"{rid}: B형에 로그인 단계를 둘 수 없다")
    for step in steps:
        if step.get("action") not in ACTIONS:
            raise RecipeError(f"{rid}: 미지원 action {step.get('action')!r}")
        if step.get("action") == "wait":
            wait = step.get("seconds", 0)
            if not 0 < wait <= MAX_WAIT:
                raise RecipeError(f"{rid}: wait seconds는 1~{MAX_WAIT}")
    return spec


def ledger(recipe_id, app, status, reason, **extra):
    entry = files.record(recipe_id, "recipe", "RUNNER", status,
                         reason=reason, actor=ACTOR, app=app,
                         recipe_id=recipe_id, **extra)
    return entry


def probe_blocked(reason):
    """차단 우선 상속 — 전송 계층 거부 신호만 본다(본문 단어 스캔 폐기).

    본문 스캔은 폐기했다: /api/state JSON 안의 관측값(예: 다른 시스템의
    'rate_limit_reached')까지 걸려 오탐이 났던 실측(2026-12-26) 반영.
    DENIED·RATE_LIMIT는 http_get·CDP 채널이 돌려주는 상태 코드 사유로만
    판정한다(HTTP_403·HTTP_429·ACCESS_DENIED·RATE_LIMIT).
    """
    code_match = re.search(r"HTTP_(\d{3})", reason or "")
    if code_match and code_match.group(1) in ("403", "429"):
        return True
    upper = (reason or "").upper()
    return any(word in upper for word in ("ACCESS_DENIED", "RATE_LIMIT"))


def preflight(spec, app):
    """B형 세션 사전 점검. (가용, 이유) 반환 — 세션 죽으면 HUMAN_REQUIRED."""
    try:
        sites = files.sites()
    except Exception:
        sites = {}
    if app in sites:
        last = files.sessions().get(app, {})
        status = last.get("status")
        if status == "LOGGED_IN":
            return True, "sessions.json: LOGGED_IN"
        if status in ("LOGIN_NEEDED", "UNCONFIRMED", None):
            return False, f"{status or 'NO_RECORD'} 세션 — 사람 로그인 필요"
        return False, f"{status}/{last.get('reason')} 세션 상태"
    return True, "non-site app — 마커 관찰로 대체 판정"


def acquire_lock(app, timeout=15):
    """같은 앱·사이트 동시 실행 금지 — 작업 대장(락)."""
    lock_name = f"recipe-{app.replace('.', '_')}"
    return files.locked(lock_name, timeout)


def wait_for_marker(spec, run_dir, page_texts=()):
    marker = spec["wait_marker"]
    kind, value = marker["kind"], marker["value"]
    if kind == "file":
        target = (Path(value) if Path(value).is_absolute() else run_dir / value)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if target.is_file() and target.stat().st_size > 0:
                return True, str(target)
            time.sleep(.2)
        return False, f"마커 파일 부재: {target}"
    if kind == "text":
        texts = list(page_texts) + [""]
        deadline = time.monotonic() + 10
        joined = "\n".join(texts)
        while time.monotonic() < deadline:
            if any(re.search(value, text or "", re.M) for text in texts):
                return True, value
            time.sleep(.2)
        return bool(joined.strip()) and False or False, f"본문에서 마커 미발견: {value}"
    if kind == "json":
        docs = [t for t in page_texts if isinstance(t, str) and t.startswith("__JSON__")]
        if not docs:
            return False, "json 마커 재료 없음 — http_get 스텝 선행 필요"
        best_note = "응답 없음"
        for doc_text in docs:
            try:
                doc = json.loads(doc_text[len("__JSON__"):])
            except json.JSONDecodeError:
                best_note = "응답이 JSON이 아님"
                continue
            good, note = json_marker_ok(doc, value)
            if good:
                return True, f"json 마커 충족: {value}"
            best_note = note
        return False, best_note
    return False, f"kind={kind} 판정기 미구현(v0는 file·text·json만)"


def _json_get(data, path):
    """'state.poller.age_s' 꼴의 점 경로를 JSON에서 읽는다."""
    node = data
    for part in path.split("."):
        if isinstance(node, dict):
            node = node.get(part)
        else:
            return None
    return node


def _cond_value(raw):
    text = raw.strip()
    if text.lower() == "true":
        return True
    if text.lower() == "false":
        return False
    if text.lower() == "null":
        return None
    if re.fullmatch(r"-?\d+(\.\d+)?", text):
        return float(text) if "." in text else int(text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def json_marker_ok(doc, expression):
    """http_get JSON에 조건식 대조 — 'a.b<c && x==True' 꼴만 지원(v0.1).

    파고드르는 게 아니라 조건식으로만 판정한다 — 마커 판정은 자기 보고가
    아니라 응답 본문의 기계 대조다.
    """
    for clause in expression.split("&&"):
        match = JSON_COND_RE.match(clause.strip())
        if not match:
            return False, f"조건식 해석 불가: {clause.strip()!r}"
        path, op, raw = match.groups()
        actual = _json_get(doc, path)
        expected = _cond_value(raw)
        try:
            if op == "==":
                good = actual == expected
            elif op == "!=":
                good = actual != expected
            elif actual is None:
                good = False
            else:
                a, b = (float(actual), float(expected))
                good = {"<": a < b, ">": a > b, "<=": a <= b, ">=": a >= b}[op]
        except (TypeError, ValueError):
            return False, f"비교 불가: {path}={actual!r} {op} {expected!r}"
        if not good:
            return False, f"조건 불충족: {path}={actual!r} {op} {expected!r}"
    return True, "모든 조건 충족"


def cdp_http_get(profile_rel, url, texts):
    """전용 프로필 브라우저 경유 GET — 등록 기기 쿠키를 쓰되 러너는 값을 보지 못한다.

    쿠키는 Chrome 프로필 안에만 존재하고, playwright의 컨텍스트 요청
    (ctx.request)이 브라우저 안에서 쿠키를 붙여 보낸다. 러너가 받는 것은
    상태 코드와 응답 본문(JSON)뿐 — 자격·쿠키 값 노출 금지 규약 유지.
    """
    if not CDP_PROFILE_RE.fullmatch(profile_rel):
        return False, "profile 형식 위반"
    try:
        from playwright.sync_api import sync_playwright
        from ur.siteauth import _port, chrome_executable
    except ImportError:
        return False, "CDP_DEPS_MISSING"
    profile = (files.ROOT / profile_rel).resolve()
    with files.locked("browser-" + profile.name):
        port, running = _port(profile)
        if not port and not running:
            profile.mkdir(parents=True, exist_ok=True)
            try:
                subprocess.Popen([chrome_executable(), "--remote-debugging-port=0",
                                  "--remote-debugging-address=127.0.0.1", f"--user-data-dir={profile}",
                                  "--no-first-run", "--no-default-browser-check", "about:blank"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            except FileNotFoundError:
                return False, "CHROME_NOT_FOUND"
            deadline = time.monotonic() + 12
            while not port and time.monotonic() < deadline:
                time.sleep(.25)
                port, _ = _port(profile)
        if not port:
            return False, "PROFILE_BROWSER_NO_DEBUG_PORT"
        code, body = 0, ""
        try:
            with sync_playwright() as driver:
                browser = driver.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=9000)
                context = browser.contexts[0]
                response = context.request.get(url, timeout=20000)
                code = response.status
                body = response.text() if code == 200 else ""
        except Exception as exc:  # BrowserError·timeout — 사유 유형만 남긴다
            return False, "CDP_FETCH_FAILED_" + type(exc).__name__
    if code == 401:
        return False, "SESSION_DEAD_401"  # 이 프로필에 등록 기기 세션 없음 — 사람 몫
    if code != 200:
        return False, f"HTTP_{code}"
    texts.append(("__JSON__" + body) if body.lstrip()[:1] in "{[" else body)
    return True, texts


def http_get(step, texts):
    """GET만, https만, 허용 호스트만. step에 profile이 있으면 전용 프로필
    브라우저(CDP) 경유 — 등록 기기 세션을 쓰고 401은 B형 세션 사망 신호로
    run()에서 HUMAN_REQUIRED로 승격된다. 쿠키 값은 일절 다루지 않는다.
    """
    url = step.get("url", "")
    from urllib.parse import urlsplit
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in HTTP_GET_ALLOWED_HOSTS:
        return False, f"http_get 허용 호스트 외: {parsed.hostname}"
    profile = step.get("profile")
    if profile:
        return cdp_http_get(str(profile), url, texts)
    try:
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, build_opener
        opener = build_opener(ProxyHandler({}))
        try:
            with opener.open(url, timeout=20) as response:
                code = response.status
                body = response.read(2_000_000).decode("utf-8", "replace")
        except HTTPError as exc:
            if exc.code == 401:
                return False, "SESSION_DEAD_401"  # 기기 미등록·세션 만료 — 사람 몫
            return False, f"HTTP_{exc.code}"
    except Exception as exc:  # OSError·timeout — 사유만 남긴다
        return False, "HTTP_GET_FAILED_" + type(exc).__name__
    if code != 200:
        return False, f"HTTP_{code}"
    texts.append(("__JSON__" + body) if body.lstrip()[:1] in "{[" else body)
    return True, texts


def run_steps(spec, run_dir):
    """steps 실행 — v0는 exec_local·wait만(브라우저 액션은 레시피 실측 칸에서 확장)."""
    texts = []
    for step in spec.get("steps", []):
        action = step["action"]
        if action == "exec_local":
            command = step.get("command", "")
            path = (files.ROOT / command)
            if ".." in command or not path.resolve().is_relative_to(files.ROOT):
                return False, f"exec_local은 이 작업 폴더 안의 스크립트만: {command}"
            if not path.is_file():
                return False, f"스크립트 부재: {command}"
            try:
                completed = subprocess.run(
                    [sys.executable, "-B", str(path), str(run_dir)],
                    capture_output=True, text=True, timeout=60, cwd=str(files.ROOT))
            except subprocess.TimeoutExpired:
                return False, f"스크립트 시간 초과: {command}"
            if completed.returncode != 0:
                return False, f"스크립트 실패 rc={completed.returncode}: {command}"
            texts.append(completed.stdout or "")
        elif action == "wait":
            time.sleep(step.get("seconds", 1))
        elif action == "http_get":
            ok, payload = http_get(step, texts)
            if not ok:
                if payload == "SESSION_DEAD_401" and spec.get("type") == "B형":
                    return False, "HUMAN_REQUIRED_SESSION_DEAD"
                return False, payload
        else:
            return False, f"v0 미지원 action 실행 불가: {action}"
    return True, texts


def run(recipe_id, approve=False, stop=None):
    recipes = load_recipes()
    spec = recipes.get(recipe_id)
    if not spec:
        return {"executed": False, "category": "REPORT_ONLY", "recipe_id": recipe_id,
                "report": "레시피 미등록 — recipes.yaml에 정의 필요. 실행하지 않았다."}
    app = spec["app"]
    approved_needed = spec["permission"] == "C2-3"
    if approved_needed and not approve:
        return {"executed": False, "category": "REPORT_ONLY", "recipe_id": recipe_id,
                "report": "C2-3 레시피 — 실행 전 사람 승인 단추 필요. approve=true로 호출할 것.",
                "requires_approval": True}
    stop = stop or threading.Event()
    if spec["type"] == "B형":
        ok, why = preflight(spec, app)
        if not ok:
            ledger(recipe_id, app, "HUMAN_REQUIRED", why)
            return {"executed": False, "category": "HUMAN_REQUIRED", "recipe_id": recipe_id,
                    "report": why}
    run_stamp = time.strftime("%Y%m%d_%H%M%S")
    run_dir = OUT_DIR / f"{recipe_id.replace('.', '_')}_{run_stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    try:
        with acquire_lock(app):
            ledger(recipe_id, app, "STARTED", "runner_v0")
            ok, payload = run_steps(spec, run_dir)
            if not ok:
                if payload == "HUMAN_REQUIRED_SESSION_DEAD":
                    entry = ledger(recipe_id, app, "HUMAN_REQUIRED", "기기 미등록·세션 만료(401) — 사람이 PIN 등록 후 재실행")
                    return {"executed": True, "recipe_id": recipe_id, "status": "HUMAN_REQUIRED",
                            "reason": "세션 사망(401) — 자동 재로그인 시도 없음(B형 규칙)", "row_time": entry["time"]}
                if probe_blocked(str(payload)):
                    entry = ledger(recipe_id, app, "DENIED", f"전송 계층 거부({payload}) — 기록 후 정지")
                    return {"executed": True, "recipe_id": recipe_id, "status": "DENIED",
                            "reason": f"{payload} — on_fail 상속 정지", "row_time": entry["time"], "denied": True}
                entry = ledger(recipe_id, app, "STEP_FAILED", str(payload)[:200])
                return {"executed": True, "recipe_id": recipe_id, "status": "STEP_FAILED",
                        "reason": str(payload)[:200], "row_time": entry["time"]}
            if stop.is_set():
                entry = ledger(recipe_id, app, "CANCELLED", "stop 요청")
                return {"executed": True, "recipe_id": recipe_id, "status": "CANCELLED",
                        "reason": "stop", "row_time": entry["time"]}
            texts = payload if isinstance(payload, list) else []
            marker_ok, marker_evidence = wait_for_marker(spec, run_dir, texts)
            if marker_ok:
                entry = ledger(recipe_id, app, "COMPLETED", f"마커 확인: {marker_evidence}")
                return {"executed": True, "recipe_id": recipe_id, "status": "COMPLETED",
                        "reason": f"마커 확인({spec['wait_marker']['kind']}): {marker_evidence}",
                        "row_time": entry["time"], "run_dir": str(run_dir)}
            entry = ledger(recipe_id, app, "MARKER_MISSING", f"{marker_evidence}"[:200])
            result = {"executed": True, "recipe_id": recipe_id, "status": "MARKER_MISSING",
                      "reason": marker_evidence, "row_time": entry["time"]}
            if spec["on_fail"].get("record", True):
                result["stopped_after_record"] = True  # 기록 후 정지
            return result
    except TimeoutError:
        return {"executed": False, "category": "LOCK_BUSY", "recipe_id": recipe_id,
                "report": f"{app} 락 점유 중 — 같은 앱·사이트 동시 실행 금지 규약"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="레시피 계층 러너 v0")
    parser.add_argument("recipe_id", nargs="?", default=None)
    parser.add_argument("--approve", action="store_true",
                        help="C2-3 레시피의 사람 승인 단추 확인 전달")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)
    if args.list or not args.recipe_id:
        for rid, spec in load_recipes().items():
            print(f"{rid:24s} {spec['permission']} {spec['type']} app={spec['app']} "
                  f"marker={spec['wait_marker']['kind']}:{spec['wait_marker']['value'][:20]}")
        return 0
    result = run(args.recipe_id, approve=args.approve)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("executed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
