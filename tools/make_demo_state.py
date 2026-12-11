"""Build a local URDesk demo using only fictional records and the standard library."""

import csv
import json
import random
import shutil
import string
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory


DEMO_DIR = Path(__file__).resolve().parents[1] / "demo_state"
COUNTS = Counter(SECURED=34, SECURED_PREPRINT=4, DUPLICATE=18, UNSOLVED=12,
                 FAILED_TECH=6, FAILED_CONTENT=4, NO_IDENT=2)
# Keep all seven outcomes visible in the dashboard's most recent 20 rows.
RECENT = Counter(SECURED=8, SECURED_PREPRINT=1, DUPLICATE=4, UNSOLVED=3,
                 FAILED_TECH=2, FAILED_CONTENT=1, NO_IDENT=1)
LADDERS = ("aiohttp", "curl_cffi", "cdp", "viewer_capture")
SOURCES = ("oa", "proxy", "bridge", "isca")
SITES = {
    "demo_library": ("별구름대학 도서관", "LOGGED_IN"),
    "demo_research": ("새벽별 학술 DB", "LOGIN_NEEDED"),
    "demo_vault": ("달빛마루 공개 아카이브", "UNKNOWN"),
}
PLACES = ("가람별", "노을샘", "달무리숲", "모래달", "바람결섬",
          "별이슬", "솔빛골", "아침돛", "은하물길", "푸른궤도")
TOPICS = (
    "도서관의 계절별 대출 흐름과 독서 모임의 관계",
    "지역 기록관의 구술 자료 분류 체계 비교",
    "시민 관측망의 야간 소리 지도와 보행 경로 분석",
    "대학 전자서고의 주제어 추천과 검색 소요 시간",
    "디지털 전시에서 관람 순서에 따른 기억의 변화",
    "공동 서가의 자료 배치가 독자의 탐색에 미치는 영향",
    "문화 지도에 나타난 지명 표기와 지역어의 변이",
    "마을 박물관의 참여형 목록 작성과 서지 품질",
)
JOURNALS = ("별빛 기록정보연구", "가람 문화데이터학보", "달무리 도서관학논집", "솔빛 지역과학연구")


def item_key(used):
    while True:
        key = "".join(random.choices(string.ascii_letters + string.digits, k=8))
        if (key not in used and any(c.islower() for c in key)
                and any(c.isupper() for c in key) and any(c.isdigit() for c in key)):
            used.add(key)
            return key


def records(now):
    older = list((COUNTS - RECENT).elements())
    recent = list(RECENT.elements())
    random.shuffle(older)
    random.shuffle(recent)
    size = COUNTS.total()
    minutes = sorted(random.sample(range(1, 72 * 60), size), reverse=True)
    titles = random.sample(list(product(PLACES, TOPICS)), size)
    used = set()
    for i, status in enumerate(older + recent):
        place, topic = titles[i]
        yield {
            "itemKey": item_key(used),
            "doi": f"10.9999/demo.{i + 1:03d}",
            "title": f"{place} {topic}",
            "year": str(now.year - random.randrange(6)),
            "journal": random.choice(JOURNALS),
            "status": status,
            "ts": (now - timedelta(minutes=minutes[i])).isoformat(timespec="seconds"),
            "ladder": LADDERS[i % len(LADDERS)],
            "source": SOURCES[(i // len(LADDERS) + i) % len(SOURCES)],
        }


def publish(staging):
    # Keep the previous snapshot usable if Windows has one of the files open.
    lock = DEMO_DIR / ".publishing"
    lock.touch(exist_ok=False)
    try:
        with ExitStack() as rollback:
            for path in list(staging.iterdir()):
                target = DEMO_DIR / path.name
                if target.is_symlink():
                    raise ValueError(f"Unexpected link in demo_state: {path.name}")
                if target.exists():
                    backup = staging / (path.name + ".previous")
                    shutil.copyfile(target, backup)
                    path.replace(target)
                    rollback.callback(backup.replace, target)
                else:
                    path.replace(target)
                    rollback.callback(target.unlink)
            rollback.pop_all()
    finally:
        lock.unlink()


def main():
    now = datetime.now().astimezone()
    rows = list(records(now))
    sessions = {
        key: {"display_name": name, "status": status,
              "checked_at": (now - timedelta(minutes=random.randint(1, 180))).isoformat(timespec="seconds")}
        for key, (name, status) in SITES.items()
    }
    if DEMO_DIR.resolve() != DEMO_DIR:
        raise SystemExit("Use a local directory for demo_state. Links are unsupported.")
    DEMO_DIR.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DEMO_DIR) as temp:
        staging = Path(temp)
        with (staging / "voice_queue.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=["itemKey", "doi", "title", "year", "journal"],
                                    extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        with (staging / "voice_ledger.jsonl").open("w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        (staging / "sessions.json").write_text(
            json.dumps(sessions, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        publish(staging)
    print(f"demo_state: {len(rows)} records, {len(sessions)} sites")
    print("python tray_app.py --state-dir demo_state")


if __name__ == "__main__":
    main()
