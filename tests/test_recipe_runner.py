"""레시피 러너 단위 시험 — [트랙2] v0.

실행: python tests/test_recipe_runner.py  (pytest 없이 단독 실행)
격리 원칙: 원장 교란을 피하기 위해 sitefiles.SITE_LEDGER를 임시 파일로
교체하고, 더미 레시피도 임시 recipes.yaml로 공급한다(실제 원장·레시피 불변).
"""

import json
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ur import sitefiles as files  # noqa: E402
import recipe_runner as runner  # noqa: E402


DUMMY_SPEC = {
    "dummy.t": {
        "app": "dummy_t",
        "permission": "C2-2",
        "type": "A형",
        "steps": [{"action": "exec_local", "command": "dummy_recipe_step.py"},
                  {"action": "wait", "seconds": 1}],
        "wait_marker": {"kind": "file", "value": "dummy_marker.txt"},
        "on_fail": {"action": "stop", "record": True},
    },
    "dummy.fail": {
        "app": "dummy_fail",
        "permission": "C2-2",
        "type": "A형",
        "steps": [{"action": "exec_local", "command": "dummy_recipe_step.py"},
                  {"action": "wait", "seconds": 1}],
        # 있을 수 없는 마커 — 실패→정지 경로 시험용
        "wait_marker": {"kind": "file", "value": "never_appears.bin"},
        "on_fail": {"action": "stop", "record": True},
    },
    "dummy.c23": {
        "app": "dummy_c23",
        "permission": "C2-3",
        "type": "A형",
        "steps": [],
        "wait_marker": {"kind": "file", "value": "x.txt"},
        "on_fail": {"action": "stop", "record": True},
    },
    "dummy.b_nologin": {
        "app": "kmou_library",   # 사이트 키 — preflight가 sessions.json을 읽는다
        "permission": "C2-2",
        "type": "B형",
        "steps": [],
        "wait_marker": {"kind": "file", "value": "y.txt"},
        "on_fail": {"action": "stop", "record": True},
    },
}


def setup_module_style():
    """임시 원장·임시 레시피로 격리한다(실제 site_ledger·recipes.yaml 불변)."""
    tmp = tempfile.mkdtemp(prefix="recipe_test_")
    fake_ledger = Path(tmp) / "site_ledger.jsonl"
    fake_ledger.write_text("", encoding="utf-8")
    files.SITE_LEDGER = fake_ledger
    runner.RECIPES_FILE = Path(tmp) / "recipes.yaml"
    import yaml
    runner.RECIPES_FILE.write_text(yaml.safe_dump({"recipes": DUMMY_SPEC}, allow_unicode=True),
                                   encoding="utf-8")
    return tmp


def test_dummy_success_marker_and_ledger():
    result = runner.run("dummy.t")
    assert result["status"] == "COMPLETED", result
    assert Path(result["run_dir"]).is_dir()
    rows = [json.loads(l) for l in files.SITE_LEDGER.read_text(encoding="utf-8").splitlines()]
    mine = [r for r in rows if r.get("actor") == "RECIPE" and r.get("recipe_id") == "dummy.t"]
    kinds = {r["status"] for r in mine}
    assert "STARTED" in kinds and "COMPLETED" in kinds, mine
    assert all(r["operation"] == "recipe" for r in mine)


def test_marker_missing_stops_after_record():
    result = runner.run("dummy.fail")
    assert result["status"] == "MARKER_MISSING", result
    assert result.get("stopped_after_record") is True
    rows = [json.loads(l) for l in files.SITE_LEDGER.read_text(encoding="utf-8").splitlines()]
    fails = [r for r in rows if r.get("recipe_id") == "dummy.fail" and r["status"] == "MARKER_MISSING"]
    assert fails, "실패도 원장에 기록돼야 한다"


def test_c23_requires_approval_button():
    result = runner.run("dummy.c23")
    assert result["executed"] is False and result["category"] == "REPORT_ONLY"
    assert result.get("requires_approval") is True
    rows = [json.loads(l) for l in files.SITE_LEDGER.read_text(encoding="utf-8").splitlines()]
    assert not [r for r in rows if r.get("recipe_id") == "dummy.c23"], "승인 없이 실행 기록이 남으면 안 된다"
    ok = runner.run("dummy.c23", approve=True)
    assert ok["executed"] is True, ok


def test_b_type_preflight_dead_session_is_human():
    # kmou 세션을 LOGIN_NEEDED로 비춰 본다(임시 세션 파일 교체 — 실물 불변).
    # 미러 컨텍스트에서는 sites.yaml(gitignored)이 없어 files.sites()가
    # 실패하므로, 레지스트리도 스텁으로 교체해 양쪽(Live·미러)에서 동일하게
    # 「사이트 키 인식 + 세션 사망」 경로를 시험한다.
    original_sites = files.sites
    files.sites = lambda: {"kmou_library": {"display_name": "stub"}}
    original = files.SESSIONS
    tmp_sessions = files.SITE_LEDGER.parent / "sessions.json"
    tmp_sessions.write_text(json.dumps({"kmou_library": {"status": "LOGIN_NEEDED",
                                                        "reason": "TEST", "checked_at": "t"}}),
                            encoding="utf-8")
    files.SESSIONS = tmp_sessions
    try:
        result = runner.run("dummy.b_nologin")
        assert result["category"] == "HUMAN_REQUIRED", result
        rows = [json.loads(l) for l in files.SITE_LEDGER.read_text(encoding="utf-8").splitlines()]
        human = [r for r in rows if r.get("recipe_id") == "dummy.b_nologin"
                 and r["status"] == "HUMAN_REQUIRED"]
        assert human, "B형 세션 사망은 HUMAN_REQUIRED 행으로 종착해야 한다"
    finally:
        files.SESSIONS = original
        files.sites = original_sites
        tmp_sessions.unlink(missing_ok=True)


def test_schema_rejects_self_report_and_bad_fields():
    import yaml
    bad = {"app": "x", "permission": "C2-2", "type": "A형", "steps": [],
           "on_fail": {"action": "stop", "record": True}}  # wait_marker 없음
    try:
        runner.validate("bad.recipe", bad)
        raise AssertionError("wait_marker 부재는 거절돼야 한다(자기 보고 차단)")
    except runner.RecipeError:
        pass
    bad_b = dict(DUMMY_SPEC["dummy.t"], type="B형",
                 steps=[{"action": "fill", "purpose": "login", "selector": "#id"}])
    try:
        runner.validate("bad.b", bad_b)
        raise AssertionError("B형 로그인 단계는 거절돼야 한다")
    except runner.RecipeError:
        pass
    bad_perm = dict(DUMMY_SPEC["dummy.t"], permission="C2-9")
    try:
        runner.validate("bad.perm", bad_perm)
        raise AssertionError("미정의 permission은 거절돼야 한다")
    except runner.RecipeError:
        pass


def test_lock_blocks_concurrent_same_app():
    holder = threading.Event()
    release = threading.Event()

    def hold():
        with runner.acquire_lock("lock_test_app"):
            holder.set()
            release.wait(10)

    t = threading.Thread(target=hold)
    t.start()
    holder.wait(5)
    try:
        # 같은 앱 락 점유 중 — 0.2초 타임아웃으로 즉시 실패해야 한다
        with_pending = files.locked("recipe-lock_test_app", 0.2)
        try:
            with_pending.__enter__()
            raise AssertionError("락 점유 중 진입이 허용되면 안 된다")
        except TimeoutError:
            pass
        finally:
            with_pending.__exit__(None, None, None)
    finally:
        release.set()
        t.join(10)


def test_json_marker_and_host_guard():
    doc = {"ok": True, "state": {"poller": {"age_s": 2}, "stop": False}}
    good, note = runner.json_marker_ok(doc, "ok==True && state.poller.age_s<180 && state.stop==False")
    assert good, note
    bad, _ = runner.json_marker_ok(doc, "state.poller.age_s<1")
    assert not bad
    # 허용 호스트 가드 — 다른 호스트·http는 거절
    ok, why = runner.http_get({"url": "http://example.com/x"}, [])
    assert not ok and "호스트" in why
    ok, why = runner.http_get({"url": "https://evil.example.com/x"}, [])
    assert not ok and "호스트" in why


def main():
    tmp = setup_module_style()
    tests = [(n, f) for n, f in sorted(globals().items())
             if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"ALL PASS ({len(tests)}) — 격리 원장: {tmp}")


if __name__ == "__main__":
    main()
