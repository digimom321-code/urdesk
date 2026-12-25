"""더미 레시피 스텝 — 러너 격리 실측용(실제 화면·사이트 미접촉).

인자로 받은 폴더에 마커 파일(dummy_marker.txt)을 만든다. 그 외 아무것도
하지 않는다. 지시상 레시피 steps는 exec_local 한 스텝이고, 생성-정리
사이클은 시험 어니언(테스트)이 폴더째 관리한다.
"""
import sys
from pathlib import Path


def main(argv):
    target = Path(argv[0]) if argv else Path("dummy_marker.txt")
    target.mkdir(parents=True, exist_ok=True)
    marker = target / "dummy_marker.txt"
    marker.write_text("recipe-dummy-marker\n", encoding="utf-8")
    print(f"DUMMY_STEP_OK {marker}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
