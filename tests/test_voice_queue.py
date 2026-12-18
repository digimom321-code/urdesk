"""read_queue 회귀 시험 — b7c072f에서 삭제됐던 검증이 복원됐는지 지킨다.

실행: python tests/test_voice_queue.py  (pytest 없이 단독 실행)
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ur import voice

CSV_HEAD = "itemKey,doi,title,year,journal,status\n"


def _write(td, name, body):
    p = Path(td) / name
    p.write_text(CSV_HEAD + body, encoding="utf-8")
    return p


def test_doi_and_title_required():
    """DOI·제목이 모두 없는 행은 거절한다(상태가 no_ident가 아닌 한)."""
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, "no_ident.csv", "AAAA1111,,,2020,,\n")
        try:
            voice.read_queue(p)
            raise AssertionError("ValueError expected: DOI와 제목 모두 없음")
        except ValueError:
            pass


def test_duplicate_item_key_rejected():
    """같은 itemKey가 두 번 나오면 거절한다."""
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, "dup.csv",
                   "AAAA1111,10.1121/1.415633,T1,2020,,have_doi\n"
                   "AAAA1111,10.1121/1.415634,T2,2021,,have_doi\n")
        try:
            voice.read_queue(p)
            raise AssertionError("ValueError expected: itemKey 중복")
        except ValueError:
            pass


def test_status_defaults_and_doi_normalized():
    """상태 미기재 시 DOI 유무로 have_doi/no_doi를 채운다. DOI는 정규화된다."""
    with tempfile.TemporaryDirectory() as td:
        rows = voice.read_queue(_write(
            td, "ok.csv", "BBBB2222,10.1121/1.415633,Some title,2019,,\n"))
        assert rows[0]["status"] == "have_doi", rows[0]
        assert rows[0]["doi"] == "10.1121/1.415633"


def test_illegal_chars_rejected():
    """itemKey·연도에 파일명으로 쓸 수 없는 문자가 있으면 거절한다."""
    with tempfile.TemporaryDirectory() as td:
        p = _write(td, "bad_chars.csv",
                   "AA/AA1111,10.1121/1.415633,T,2019,,have_doi\n")
        try:
            voice.read_queue(p)
            raise AssertionError("ValueError expected: itemKey 금칙")
        except ValueError:
            pass


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("PASS", name)
    print("ALL PASS")
