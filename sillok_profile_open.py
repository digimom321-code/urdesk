"""실록 전용 프로필 브라우저 — 생성·열기·기기 등록 대기 확인. [트랙2]

사람이 하는 일: 새로 열린 Chrome 창(제목 「실록 · 기기 등록」)에서
PIN 6자리를 입력하고 「들어가기」를 누른다. PIN 자동입력은 하지 않는다
(5회 오류 시 15분 잠금 리스크 — 승인 조건).

스크립트가 하는 일:
  1. .urdesk-profiles/sillok 프로필로 전용 Chrome을 띄우고 실록 로그인
     화면을 연다(이미 떠 있으면 재사용).
  2. 등록 완료(탭 제목이 「실록 비서」로 끝 + #sidelink 「비서 연결됨」)를
     최대 10분 폴링한다.
  3. 완료되면 같은 프로필의 쿠키로 /api/state를 1회 조회해 상태 코드와
     요약(ok·poller.age_s·stop·카드 수)만 확인한다 — 쿠키·자격 값은
     일절 출력하지 않는다.
브라우저는 확인 뒤에도 켜 둔다(러너 cdp 채널이 재사용).
"""
import subprocess
import sys
import time

sys.path.insert(0, r"C:\Users\pc\ur-work")

from playwright.sync_api import sync_playwright  # noqa: E402

from ur import sitefiles as files  # noqa: E402
from ur.siteauth import _port, chrome_executable  # noqa: E402

BASE = "https://desktop-efgv2te.tail8f1466.ts.net/"
PROFILE_REL = ".urdesk-profiles/sillok"
POLL_SECONDS = 900


def main():
    profile = (files.ROOT / PROFILE_REL).resolve()
    with files.locked("browser-" + profile.name):
        port, running = _port(profile)
        if not port and not running:
            profile.mkdir(parents=True, exist_ok=True)
            subprocess.Popen([chrome_executable(), "--remote-debugging-port=0",
                              "--remote-debugging-address=127.0.0.1", f"--user-data-dir={profile}",
                              "--no-first-run", "--no-default-browser-check", BASE],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
        deadline_spawn = time.monotonic() + 15
        while not port and time.monotonic() < deadline_spawn:
            time.sleep(.5)
            port, _ = _port(profile)
        if not port:
            print("FAIL PROFILE_BROWSER_NO_DEBUG_PORT", flush=True)
            return 1

    with sync_playwright() as driver:
        browser = driver.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=9000)
        context = browser.contexts[0]
        page = context.pages[0] if context.pages else context.new_page()
        if BASE not in page.url:
            page.goto(BASE, wait_until="domcontentloaded", timeout=20000)
        print(f"WAITING_FOR_PIN url={page.url}", flush=True)
        deadline = time.monotonic() + POLL_SECONDS
        registered = False
        while time.monotonic() < deadline:
            try:
                state = page.evaluate(
                    "() => ({title: document.title,"
                    " side: (document.querySelector('#sidelink')||{}).innerText || '',"
                    " body: (document.body.innerText||'').slice(0,400)})")
                title = (state.get("title") or "").strip()
                if title.endswith("실록 비서") and "비서 연결됨" in (state.get("side") or ""):
                    registered = True
                    break
            except Exception:
                pass  # 탐색 중 일시 오류 — 폴링 계속
            time.sleep(5)
        if not registered:
            print("TIMEOUT NOT_REGISTERED — 창을 닫지 말고 다시 실행할 것", flush=True)
            return 2
        print(f"REGISTERED title={page.evaluate('document.title')}", flush=True)
        response = context.request.get(BASE + "api/state", timeout=20000)
        print(f"API_STATE http={response.status}", flush=True)
        if response.status == 200:
            data = response.json()
            st = data.get("state", {})
            poller = st.get("poller", {}) if isinstance(st, dict) else {}
            summary = {
                "ok": data.get("ok"),
                "poller_age_s": poller.get("age_s") if isinstance(poller, dict) else None,
                "stop": st.get("stop") if isinstance(st, dict) else None,
                "cards": len(st.get("cards", [])) if isinstance(st, dict) else None,
                "open_cards": len([c for c in st.get("cards", []) if c.get("status") == "open"])
                              if isinstance(st, dict) else None,
            }
            print("SUMMARY " + str(summary), flush=True)
        print("KEEP_BROWSER_OPEN", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
