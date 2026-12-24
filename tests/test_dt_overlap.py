"""DT 도구명 비겹침 회귀 — [트랙2 DT-2].

실행: python tests/test_dt_overlap.py  (pytest 없이 단독 실행)

검증 범위(C2 합의 기준: council 6 · ur 4 · urscope 3 · dt 2):
- ur 4종 이름은 문서(docs/USAGE.md MCP 절)에서 확정한다.
- council 6종은 council_ 접두어 규약으로만 검증한다(이름 목록은 합의부
  저장소 접촉 금지로 미수집 — 접두어가 다르면 교집합은 공집합).
- urscope 3종도 저장소 접촉 금지로 이름을 읽지 않는다 — dt_ 접두어와
  3개 카운트 합의만 전제하며, 접두어가 다르면 교집합은 공집합이다.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import dt_mcp_server  # noqa: E402

UR_TOOLS = {"harvest", "status", "attach_check", "voice_report"}


def registered_dt_tools():
    """FastMCP에 실제 등록된 dt 도구 이름을 회수한다(버전별 경로 차이 허용)."""
    try:
        import asyncio
        tools = asyncio.run(dt_mcp_server.mcp.list_tools())  # fastmcp 4.x(async)
        return {getattr(t, "name", str(t)) for t in tools}
    except Exception:
        pass
    try:
        tools = dt_mcp_server.mcp.list_tools()  # fastmcp 2.x(동기)
        return {t.name for t in tools}
    except Exception:
        pass
    try:
        names = dt_mcp_server.mcp._list_tools()
        return {getattr(t, "name", str(t)) for t in names}
    except Exception:
        return set()


def test_dt_names_prefixed_and_two():
    names = registered_dt_tools()
    assert names == {"dt_login", "dt_sessions"}, f"dt 도구 등록 상태 이상: {sorted(names)}"
    assert all(n.startswith("dt_") for n in names), "dt_ 접두어 규약 위반"


def test_no_overlap_with_ur_and_prefixes():
    dt_tools = registered_dt_tools()
    assert not (dt_tools & UR_TOOLS), f"ur 4종과 겹침: {dt_tools & UR_TOOLS}"
    for prefix in ("council_",):
        clash = {n for n in dt_tools if n.startswith(prefix)}
        assert not clash, f"{prefix} 접두어 충돌: {clash}"
    # 유일성: 네 계층 접두어·이름 합집합 크기 = 구성 요소 합(council은 카운트만)
    union = dt_tools | UR_TOOLS
    assert len(union) == len(dt_tools) + len(UR_TOOLS), "ur·dt 이름 중복"


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
    print("ALL PASS")


if __name__ == "__main__":
    main()
