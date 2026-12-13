"""Headed, origin-bound logins. The browser process owns the persistent profile."""
import json
import os
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

import psutil
from playwright.sync_api import Error as BrowserError, sync_playwright

from . import sitefiles as files
from .credstore import NeedsCredential, get_cred
from .paths import ROOT


FORM = """() => {
 const visible = e => e && !e.disabled && e.getClientRects().length;
 const passwords = [...document.querySelectorAll('input[type=password]')].filter(visible);
 if (passwords.length !== 1 || passwords[0].autocomplete === 'new-password') return null;
 const pw=passwords[0], root=pw.form || pw.closest('form') || pw.parentElement.parentElement;
 const candidates=[...root.querySelectorAll('input:not([type]),input[type=text],input[type=email]')]
   .filter(el => visible(el) && (el.compareDocumentPosition(pw) & Node.DOCUMENT_POSITION_FOLLOWING));
 const id=candidates.at(-1);
 const submit=[...root.querySelectorAll('button[type=submit],input[type=submit],button:not([type])')].find(visible);
 if (!id || !submit) return null;
 function selector(e) {
   if (e.id && document.querySelectorAll('#'+CSS.escape(e.id)).length===1) return '#'+CSS.escape(e.id);
   const parts=[];
   while(e && e.nodeType===1) {
     const siblings=e.parentElement ? [...e.parentElement.children].filter(n=>n.tagName===e.tagName) : [e];
     parts.unshift(e.tagName.toLowerCase()+':nth-of-type('+(siblings.indexOf(e)+1)+')'); e=e.parentElement;
   }
   return parts.join(' > ');
 }
 return {id:selector(id),pw:selector(pw),submit:selector(submit)};
}"""
TRUSTED = """el => {
 const form=el.form || el.closest('form');
 const urls=[form?.action, el.getAttribute('formaction')].filter(Boolean);
 if (form) {
   if(form.method.toLowerCase() !== 'post') return false;
   for(const b of form.querySelectorAll('[formaction],[formmethod]')) {
     if(b.getAttribute('formmethod') && b.formMethod.toLowerCase()!=='post') return false;
     if(b.getAttribute('formaction')) urls.push(b.formAction);
   }
 }
 return urls.every(x=>new URL(x,location.href).origin===location.origin);
}"""
BANNER = """() => {
 if(document.getElementById('urdesk-login-notice')) return;
 const n=document.createElement('div'); n.id='urdesk-login-notice'; n.setAttribute('role','status');
 n.textContent='URDesk · LOGIN_NEEDED · 화면에서 직접 로그인 완료 후 자동으로 확인합니다.';
 n.style.cssText='position:fixed;bottom:8px;left:8px;z-index:2147483647;background:#123750;color:white;padding:9px 14px;border-radius:6px;font:14px sans-serif;pointer-events:none';
 document.body.append(n);
}"""
MARKERS = ("LOGOUT", "로그아웃", "My Page", "마이페이지")


def same_origin(url, registered):
    try:
        return files.origin(url) == files.origin(registered)
    except (ValueError, TypeError):
        return False


async def fill_library_field(page, selector, kind, key):
    """Compatibility for old asynchronous library callers. Refuse foreign forms."""
    site = files.sites().get(key)
    if (not site or not selector or selector != site.get("fields", {}).get(kind)
            or not same_origin(page.url, site["login_url"])):
        raise NeedsCredential("등록된 도서관 로그인 화면에서만 입력할 수 있습니다.")
    field = page.locator(selector)
    if not await field.evaluate(TRUSTED):
        raise NeedsCredential("등록된 로그인 양식을 확인하세요.")
    try:
        await field.fill(get_cred(key)[0 if kind == "id" else 1])
    except Exception:
        raise NeedsCredential("도서관 로그인 입력란을 확인하세요.") from None


class ChromeNotFound(FileNotFoundError):
    pass


def chrome_executable():
    for base in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if not os.environ.get(base):
            continue
        path = Path(os.environ[base]) / "Google/Chrome/Application/chrome.exe"
        if path.is_file():
            return str(path)
    raise ChromeNotFound("Chrome 실행 파일을 찾을 수 없습니다.")


def _ignore_event(event, reason=None, exc=None):
    pass


def _port(profile):
    active = profile / "DevToolsActivePort"
    ports = {}
    if active.is_file():
        try:
            number, endpoint = active.read_text().splitlines()[:2]
            ports[int(number)] = endpoint
        except (OSError, ValueError, IndexError):
            pass
    running = False
    for proc in psutil.process_iter(["name", "cmdline"]):
        if (proc.info["name"] or "").lower() != "chrome.exe":
            continue
        args = proc.info["cmdline"] or []
        if any(a.startswith("--type=") for a in args):
            continue
        dirs = [Path(a.split("=", 1)[1].strip('"')).resolve() for a in args if a.startswith("--user-data-dir=")]
        if profile not in dirs:
            continue
        running = True
        for arg in args:
            if arg.startswith("--remote-debugging-port=") and arg.split("=")[1].isdigit():
                number = int(arg.split("=")[1])
                if number:
                    ports[number] = None
    if running:
        for p, endpoint in ports.items():
            try:
                with build_opener(ProxyHandler({})).open(f"http://127.0.0.1:{p}/json/version", timeout=.7) as r:
                    ws = json.load(r).get("webSocketDebuggerUrl", "")
                    if ws and (not endpoint or ws.endswith(endpoint)):
                        return p, True
            except (ValueError, OSError):
                pass
    return None, running


@contextmanager
def page_for(key, site, *, fresh=False, on_event=_ignore_event):
    # Wire tracing includes input values. Keep authentication out of those traces.
    for var in ("DEBUGP", "PWDEBUG", "DEBUG"):
        os.environ.pop(var, None)
    profile = (ROOT / site["profile"]).resolve()
    with files.locked("browser-" + profile.name):
        port, running = _port(profile)
        if not port and not running:
            on_event("SPAWN_CHROME")
            profile.mkdir(parents=True, exist_ok=True)
            executable = chrome_executable()
            try:
                subprocess.Popen([executable, "--remote-debugging-port=0",
                                  "--remote-debugging-address=127.0.0.1", f"--user-data-dir={profile}",
                                  "--no-first-run", "--no-default-browser-check", "about:blank"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NEW_PROCESS_GROUP)
            except FileNotFoundError as exc:
                raise ChromeNotFound(exc.errno, "Chrome 실행 파일을 찾을 수 없습니다.") from exc
        else:
            on_event("REUSE_CHROME")
        deadline = time.monotonic() + 12
        while not port and time.monotonic() < deadline:
            time.sleep(.25)
            port, _ = _port(profile)
        if not port:
            raise RuntimeError("사이트 전용 Chrome 프로필에 연결할 수 없습니다.")
    with sync_playwright() as driver:
        browser = driver.chromium.connect_over_cdp(f"http://127.0.0.1:{port}", timeout=9000)
        ctx = browser.new_context(accept_downloads=False) if fresh else browser.contexts[0]
        tag = "URDesk/" + key
        page = None
        for tab in ctx.pages:
            if same_origin(tab.url, site["login_url"]):
                try:
                    if tab.evaluate("window.name") == tag:
                        page = tab
                        break
                except BrowserError as exc:
                    on_event("TAB_PROBE_FAILED", "CHECK_NEXT_TAB", exc)
        if page is None:
            page = ctx.new_page()
        page.set_default_timeout(5500)
        page.set_default_navigation_timeout(15000)
        try:
            yield page
        finally:
            if fresh:
                ctx.close()
            # Disconnect the driver. Chrome and its default context remain owned by the user.


@contextmanager
def site_slot(key, site, stop):
    from contextlib import ExitStack
    deadline = time.monotonic() + 30
    with ExitStack() as stack:
        while True:
            for slot in range(site["concurrency"]):
                try:
                    stack.enter_context(files.locked(f"slot-{key}-{slot}", 0))
                    break
                except TimeoutError:
                    continue
            else:
                if stop.wait(.15) or time.monotonic() > deadline:
                    raise TimeoutError("사이트가 사용 중입니다.")
                continue
            break
        with files.locked("pace-" + key):
            stamp = files.STATE / "urdesk-locks" / (key + ".last")
            previous = float(stamp.read_text()) if stamp.exists() else 0
            delay = min(site["cooldown_seconds"], max(0, previous + site["cooldown_seconds"] - time.time()))
            if stop.wait(delay):
                raise InterruptedError
            files.atomic_text(stamp, str(time.time()))
        yield


def _wait_for_page(page, stop, seconds):
    # Event.wait alone leaves sync Playwright's cached page.url stale after SSO
    # redirects. Pump the driver while keeping tray shutdown responsive.
    deadline = time.monotonic() + seconds
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        page.wait_for_timeout(min(remaining, .25) * 1000)


def marker(page, site, on_event=_ignore_event):
    if not same_origin(page.url, site["login_url"]):
        return None
    markers = [site["success_marker"]] if site.get("success_marker") else MARKERS
    try:
        return page.evaluate("""ms => {
          if([...document.querySelectorAll('input[type=password]')].some(e=>e.getClientRects().length)) return null;
          const body=(document.body?.innerText || '').toLowerCase();
          return ms.find(m => body.includes(m.toLowerCase())) || null;
        }""", markers)
    except BrowserError as exc:
        on_event("MARKER_PROBE_FAILED", "CHECK_AFTER_NAVIGATION", exc)
        return None


def _attempt(page, key, site, stop, wait, on_event):
    page.bring_to_front()
    if on_event is not _ignore_event:
        # Activating a tab alone can leave its native window minimized.
        try:
            cdp = page.context.new_cdp_session(page)
            try:
                window = cdp.send("Browser.getWindowForTarget")
                if window["bounds"].get("windowState") == "minimized":
                    cdp.send("Browser.setWindowBounds", {"windowId": window["windowId"],
                                                         "bounds": {"windowState": "normal"}})
            finally:
                cdp.detach()
        except BrowserError as exc:
            on_event("RESTORE_FAILED", "CHROME_WINDOW", exc)
    if site.get("session_url"):
        try:
            page.goto(site["session_url"], wait_until="domcontentloaded")
            end = time.monotonic() + 2
            while time.monotonic() < end and not stop.is_set():
                if found := marker(page, site, on_event):
                    page.evaluate("tag => {window.name=tag}", "URDesk/" + key)
                    return "LOGGED_IN", "EXISTING_SESSION", {} if site.get("success_marker") else {"success_marker":found}
                _wait_for_page(page, stop, .2)
        except BrowserError as exc:
            on_event("SESSION_PROBE_FAILED", "CHECK_LOGIN_PAGE", exc)
    try:
        response = page.goto(site["login_url"], wait_until="domcontentloaded")
    except BrowserError as exc:
        # An already authenticated library tab can be redirected during navigation.
        if page.is_closed():
            raise
        on_event("NAVIGATION_FAILED", "CHECK_REDIRECT", exc)
        response = None
    code = response.status if response else 0
    if code in (403, 429):
        return _manual(page, site, stop, wait, "ACCESS_DENIED" if code == 403 else "RATE_LIMIT", on_event)
    if code >= 500:
        return "UNKNOWN", "SITE_UNAVAILABLE", {}
    deadline = time.monotonic() + 5
    while not stop.is_set() and time.monotonic() < deadline:
        if same_origin(page.url, site["login_url"]):
            try:
                page.evaluate("tag => {window.name=tag}", "URDesk/" + key)
                if found := marker(page, site, on_event):
                    return "LOGGED_IN", "EXISTING_SESSION", {} if site.get("success_marker") else {"success_marker":found}
                if page.locator("input[type=password]:visible").count():
                    break
            except BrowserError as exc:
                if page.is_closed():
                    raise
                on_event("FORM_PROBE_FAILED", "RETRY_AFTER_NAVIGATION", exc)
        _wait_for_page(page, stop, .2)
    if stop.is_set():
        return "UNKNOWN", "CANCELLED", {}
    learned = {}
    reason = "FORM_NOT_FOUND"
    if same_origin(page.url, site["login_url"]):
        if found := marker(page, site, on_event):
            return "LOGGED_IN", "EXISTING_SESSION", {}
        if page.locator("iframe[src*='captcha' i]:visible, input[autocomplete=one-time-code]:visible").count():
            return _manual(page, site, stop, wait, "INTERACTIVE_CHALLENGE", on_event)
        fields = site.get("fields", {})
        detect = not (fields.get("id") and fields.get("pw") and site.get("submit"))
        detected = page.evaluate(FORM) if detect else {}
        form = {**(detected or {}), **fields}
        submit = site.get("submit") or form.get("submit")
        if form.get("id") and form.get("pw") and submit:
            try:
                controls = [page.locator(s) for s in (form["id"], form["pw"], submit)]
                if not all(el.count() == 1 and el.is_visible() and el.evaluate(TRUSTED) for el in controls):
                    raise NeedsCredential("양식 확인 필요")
                if controls[1].get_attribute("type") != "password" or not same_origin(page.url, site["login_url"]):
                    raise NeedsCredential("로그인 주소 확인 필요")
                with files.locked("account-" + key):
                    if files.sites().get(key) != site or not same_origin(page.url, site["login_url"]):
                        return "UNKNOWN", "SITE_CHANGED", {}
                    user, password = get_cred(key)
                    controls[0].fill(user)
                    controls[1].fill(password)
                    if same_origin(page.url, site["login_url"]) and controls[2].evaluate(TRUSTED):
                        controls[2].click()
                reason = "MARKER_MISSING"
                limit = time.monotonic() + 10
                while time.monotonic() < limit and not stop.is_set():
                    if found := marker(page, site, on_event):
                        if detect:
                            learned = {"fields": {"id": form["id"], "pw": form["pw"]}, "submit": submit}
                        if not site.get("success_marker"):
                            learned["success_marker"] = found
                        return "LOGGED_IN", "CREDENTIAL_LOGIN", learned
                    _wait_for_page(page, stop, site["sleep_seconds"])
            except NeedsCredential as exc:
                reason = "CREDENTIAL_OR_FORM_NEEDED"
                on_event("FORM_FAILED", reason, exc)
            except BrowserError as exc:
                reason = "FORM_NOT_READY"
                on_event("FORM_FAILED", reason, exc)
    return _manual(page, site, stop, wait, reason, on_event)


def _manual(page, site, stop, wait, reason, on_event):
    deadline = time.monotonic() + wait
    if wait and not stop.is_set():
        on_event("LOGIN_NEEDED", reason)
    while not stop.is_set():
        try:
            if found := marker(page, site, on_event):
                page.evaluate("document.querySelector('#urdesk-login-notice')?.remove()")
                return "LOGGED_IN", "MANUAL_LOGIN", {} if site.get("success_marker") else {"success_marker": found}
            if same_origin(page.url, site["login_url"]):
                page.evaluate(BANNER)
        except BrowserError as exc:
            if page.is_closed():
                raise
            on_event("BANNER_FAILED", "MANUAL_LOGIN", exc)
        if time.monotonic() >= deadline:
            break
        _wait_for_page(page, stop, min(site["sleep_seconds"], deadline - time.monotonic()))
    return "LOGIN_NEEDED", "CANCELLED" if stop.is_set() else reason, {}


def ensure_session(key, *, manual_wait=180, stop=None, fresh=False, page=None, on_event=_ignore_event):
    from contextlib import nullcontext
    key = files.site_key(key)
    site = files.sites().get(key)
    if not site:
        return {"site": key, "status": "LOGIN_NEEDED", "reason": "UNREGISTERED"}
    stop = stop or threading.Event()
    try:
        browser_page = nullcontext(page) if page is not None else page_for(key, site, fresh=fresh, on_event=on_event)
        with site_slot(key, site, stop), browser_page as tab:
            state, reason, learned = _attempt(tab, key, site, stop, max(0, manual_wait), on_event)
    except InterruptedError as exc:
        state, reason, learned = "UNKNOWN", "CANCELLED", {}
        on_event("WORKER_FAIL", reason, exc)
    except (OSError, RuntimeError, BrowserError, ValueError, IndexError) as exc:
        reason = "CHROME_NOT_FOUND" if isinstance(exc, ChromeNotFound) else "BROWSER_OR_SITE_UNAVAILABLE"
        # Retain the existing CLI result contract for non-interactive callers.
        state, learned = ("LOGIN_NEEDED" if on_event is _ignore_event else "UNKNOWN"), {}
        on_event("WORKER_FAIL", reason, exc)
    files.record(key, "login", "BROWSER_SESSION", state, reason=reason)
    if fresh:
        return {"site": key, "status": state, "reason": reason}
    with files.locked("account-" + key):
        if files.sites().get(key) != site:
            return {"site":key, "status":"UNKNOWN", "reason":"SITE_CHANGED"}
        if learned:
            files.update_site(key, {**site, **learned}, expected=site)
        return files.cache(key, state, reason)
