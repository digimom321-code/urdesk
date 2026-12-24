"""DT-1 실행 러너 — python dt1_relogin.py [plan|run] [--only KEY]

plan: 원장 기록 없이 트리거 판정·자격 등록 여부만 표시한다.
run : 래더 실측을 실행하고 시도·결과 행을 site_ledger에 남긴다(행에는 actor="DT-1").
"""
import sys

from ur.relogin import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
