"""Windows tray entry point for URDesk. Qt owns the GUI thread."""
import argparse
import ctypes
import hashlib
import sys
import threading
import webbrowser
from contextlib import ExitStack
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont
import pystray
from PySide6.QtCore import QObject, QTimer, Signal, Qt
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication

from cred_dialog import AccountDialog
from ur import desk, sitefiles as files, trayservice
from ur.siteauth import ensure_session
from ur import traylog
from ur.traylog import failure, log

PIPE = "URDeskTray-v2"
ACTIONS = (("상태 보기","status"), ("계정 관리 열기","accounts"), ("대시보드 열기","dashboard"),
           ("큐 실행","start"), ("큐 중지","stop"), ("사이트 로그인 갱신","sessions"), ("종료","quit"))
DEMO_ACTIONS = {"status", "accounts", "dashboard", "quit"}


class DiagnosticStream:
    encoding = "utf-8"

    def write(self, message):
        # Exceptions from a browser can contain form values, DOM snapshots and redirect URLs.
        if message.strip():
            log("STDERR_MESSAGE")
        return len(message)

    def flush(self):
        pass

    def isatty(self):
        return False


def icon_image():
    icon = Image.new("RGBA",(64,64))
    draw = ImageDraw.Draw(icon)
    draw.ellipse((1,1,62,62), fill="#176dba")
    try:
        font = ImageFont.truetype("segoeuib.ttf", 27)
    except OSError:
        font = ImageFont.load_default(size=26)
    draw.text((32,31),"UR",font=font,fill="white",anchor="mm")
    return icon


def session_alarm(key, status, reason):
    """세션 종착 상태 중 사용자 알림이 필요한 것을 골라낸다. 표시 전용.

    판정 로직은 건드리지 않는다: 권한 만료·접근 제한은 점검 결과가
    LOGIN_NEEDED(또는 SITE_UNAVAILABLE)로 떨어지는 것을 그대로 읽는다.
    CANCELLED는 사람이 취소한 것이므로 알리지 않는다.
    """
    if status == "LOGIN_NEEDED" and reason != "CANCELLED":
        return f"{key} · 로그인 필요({reason}) — 계정 관리에서 갱신하세요"
    if status == "UNKNOWN" and reason == "SITE_UNAVAILABLE":
        return f"{key} · 사이트 점검 실패({reason}) — 잠시 후 다시 시도하세요"
    return None


class Tray(QObject):
    request = Signal(str)
    finished = Signal(str, object)
    session_result = Signal(str, object)

    def __init__(self, app, state_dir=None):
        super().__init__()
        self.app = app
        self.state_dir = state_dir
        self.dialog = None
        self.active_session = None
        self.jobs = {}
        self.closing = False
        self.queue_state = "대기"
        self.request.connect(self.dispatch, Qt.ConnectionType.QueuedConnection)
        self.finished.connect(self.done, Qt.ConnectionType.QueuedConnection)
        self.session_result.connect(self.show_session, Qt.ConnectionType.QueuedConnection)
        title = "URDesk · 데모" if state_dir is not None else "URDesk"
        self.icon = pystray.Icon("URDeskTray", icon_image(), title, pystray.Menu(*(
            pystray.MenuItem(label, self.callback(action), default=(action == "accounts"),
                             enabled=state_dir is None or action in DEMO_ACTIONS)
            for label,action in ACTIONS)))
        self.server = None
        try:
            self.server = trayservice.serve(lambda: self.queue_state, state_dir)
        except OSError as exc:
            failure("DASHBOARD_PORT_UNAVAILABLE", "BIND_ERROR", exc)
        self.icon.run_detached()
        log("TRAY_READY")

    def callback(self, action):
        def call(icon, item):
            self.request.emit(action)
        return call

    def notify(self, message):
        if self.icon.HAS_NOTIFICATION:
            try:
                self.icon.notify(message, "URDesk")
            except (OSError, RuntimeError) as exc:
                failure("NOTIFICATION_UNAVAILABLE", "NOTIFY_ERROR", exc)

    def work(self, name, fn):
        if name in self.jobs or self.closing:
            return
        stop = threading.Event()
        def run():
            try:
                log(f"TRACE WORKER_START job={name}")
                result = fn(stop)
            except Exception as exc:
                failure("WORKER_FAIL job=" + name, "UNHANDLED_EXCEPTION", exc)
                result = {"failed": True}
            self.finished.emit(name, result)
        try:
            thread = threading.Thread(target=run, name="urdesk-" + name)
            self.jobs[name] = (thread,stop)
            thread.start()
        except Exception as exc:
            failure("WORKER_FAIL job=" + name, "THREAD_START_ERROR", exc)
            self.done(name, {"failed": True})

    def show_session(self, key, result):
        self.active_session = (key, result) if result["status"] in ("CHECKING", "WAITING") else None
        if self.dialog:
            self.dialog.show_session(key, result)

    def check_session(self, key, stop):
        waiting = failed = False

        def event(name, reason=None, exc=None):
            nonlocal waiting, failed
            if name == "LOGIN_NEEDED":
                waiting = True
                log(f"SESSION_LOGIN_NEEDED site={key} reason={reason} phase=waiting")
                self.session_result.emit(key, {"status": "WAITING", "reason": reason})
            elif exc is not None:
                failure(f"{name} site={key}", reason, exc)
                failed |= name == "WORKER_FAIL"
            else:
                log(f"TRACE {name} site={key}")

        try:
            result = ensure_session(key, stop=stop, on_event=event)
            status, reason = result["status"], result["reason"]
        except Exception as exc:
            event("WORKER_FAIL", "SESSION_EXCEPTION", exc)
            status, reason = "UNKNOWN", "SESSION_EXCEPTION"
            result = {"status": status, "reason": reason}
        if not failed and (status == "UNKNOWN" or reason in ("UNREGISTERED", "CANCELLED")):
            failure(f"WORKER_FAIL site={key}", reason)
            result = {"status": "UNKNOWN", "reason": reason}
            failed = True
        if waiting and status == "LOGIN_NEEDED":
            log(f"SESSION_WAIT_ENDED site={key} reason={reason}")
        else:
            log(f"SESSION_{result['status']} site={key} reason={reason}")
        alarm = session_alarm(key, status, reason)
        if alarm:
            self.notify(alarm)
        self.session_result.emit(key, result)
        return failed

    def refresh(self, keys):
        log("TRACE ACTION_SESSION_REFRESH site=" + ",".join(keys))
        if self.closing or "sessions" in self.jobs:
            failure("SESSION_REFRESH_REJECTED", "CLOSING" if self.closing else "BUSY")
            message = "트레이 종료 중입니다." if self.closing else "사이트 세션 점검이 진행 중입니다."
            if self.dialog:
                self.dialog.notice.setText(message)
            self.notify(message)
            return

        def run(stop):
            failed = False
            for index, key in enumerate(keys):
                if stop.is_set():
                    break
                if index:
                    self.session_result.emit(key, {"status": "CHECKING"})
                failed |= self.check_session(key, stop)
            return {"failed": failed}

        if keys:
            self.show_session(keys[0], {"status": "CHECKING"})
        self.work("sessions", run)

    def collect(self, stop):
        if not desk.status()["voice"]["remaining"]:
            return {"remaining":0}
        if stop.is_set():
            return {"reason":"STOP_REQUESTED"}
        return desk.harvest({"queue":"voice", "budget_minutes":30, "stop_event":stop})

    def dispatch(self, action):
        if self.closing or (self.state_dir is not None and action not in DEMO_ACTIONS):
            return
        if action == "status":
            self.work("status", lambda stop: desk.status({"state_dir": self.state_dir})["voice"])
        elif action == "accounts":
            opened = self.dialog is None or not self.dialog.isVisible()
            if self.dialog is None:
                self.dialog = AccountDialog(lambda k: self.refresh([k]), self.state_dir)
                if self.active_session:
                    self.dialog.show_session(*self.active_session)
            elif opened:
                self.dialog.reload()
            window = self.app.activeModalWidget() or self.dialog
            if opened or window.isMinimized():
                window.showNormal()
            # Startup shortcuts may supply SW_HIDE or SW_SHOWMINNOACTIVE to the first native window.
            hwnd = ctypes.c_void_p(int(window.winId()))
            ctypes.windll.user32.ShowWindow(hwnd, 5)
            window.raise_()
            window.activateWindow()
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            log("ACCOUNTS_OPENED" if opened else "TRACE ACCOUNTS_FOCUSED")
        elif action == "dashboard":
            if self.server:
                webbrowser.open(f"http://127.0.0.1:{self.server.server_port}/", new=2)
            else:
                self.notify("로컬 대시보드 포트를 열 수 없습니다.")
        elif action == "start" and "queue" not in self.jobs:
            self.queue_state = "실행 중"
            self.work("queue", self.collect)
        elif action == "stop":
            if "queue" in self.jobs:
                self.queue_state = "중지 요청됨"
                self.jobs["queue"][1].set()
            else:
                self.notify("실행 중인 큐가 없습니다.")
        elif action == "sessions":
            self.refresh(list(files.sites()))
        elif action == "quit":
            self.closing = True
            for thread, stop in self.jobs.values():
                stop.set()
            self.close_when_idle()

    def done(self, name, result):
        self.jobs.pop(name, None)
        if name == "sessions" and self.active_session:
            self.show_session(self.active_session[0], {"status": "UNKNOWN", "reason": "WORKER_STOPPED"})
        log(name.upper() + ("_ERROR" if result.get("failed") else "_DONE"))
        if name == "queue":
            if result.get("failed") or result.get("exit") == 1:
                self.queue_state = "오류"
            elif result.get("reason") == "STOP_REQUESTED":
                self.queue_state = "중지됨"
            elif result.get("remaining") == 0:
                self.queue_state = "완료"
            else:
                self.queue_state = "대기"
            self.notify("큐 상태 · " + self.queue_state)
        elif name == "status" and not result.get("failed"):
            self.notify(f"전체 {result['total']}건 · 보유 {result['held']}건 · 미처리 {result['remaining']}건")
        elif result.get("failed"):
            self.notify("점검을 완료하지 못했습니다.")

    def close_when_idle(self):
        if self.jobs:
            QTimer.singleShot(150, self.close_when_idle)
            return
        if self.server:
            self.server.shutdown()
            self.server.server_close()
        self.icon.stop()
        log("TRAY_STOPPED")
        self.app.quit()


def main():
    parser = argparse.ArgumentParser(prog="URDeskTray")
    parser.add_argument("--state-dir", type=Path, help="가상 큐·원장·세션을 표시할 데모 폴더")
    parser.add_argument("--accounts", action="store_true", help="계정 관리 창 열기")
    parser.add_argument("--quit", action="store_true", help="실행 중인 트레이 종료")
    args = parser.parse_args()
    pipe = PIPE
    if args.state_dir is not None:
        args.state_dir = args.state_dir.expanduser().resolve()
        try:
            desk.status({"state_dir": args.state_dir})
        except (OSError, ValueError, KeyError) as error:
            parser.error(str(error))
        traylog.LOG = args.state_dir / "tray.log"
        suffix = hashlib.sha256(str(args.state_dir).casefold().encode()).hexdigest()[:16]
        pipe = f"{PIPE}-demo-{suffix}"
    sys.stderr = DiagnosticStream()
    sys.excepthook = lambda kind, exc, tb: failure("UNHANDLED_EXCEPTION", "GUI_ERROR", exc)
    threading.excepthook = lambda args: failure("UNHANDLED_EXCEPTION", "THREAD_ERROR", args.exc_value)
    if sys.stdout is None:
        sys.stdout = DiagnosticStream()
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    with ExitStack() as lifetime:
        try:
            lifetime.enter_context(files.locked("tray-instance", 0, state_dir=args.state_dir))
        except TimeoutError:
            client = QLocalSocket()
            client.connectToServer(pipe)
            if client.waitForConnected(1500):
                client.write(b"quit" if args.quit else b"accounts")
                client.flush()
                if client.bytesAvailable() or client.waitForReadyRead(4000):
                    return 0 if bytes(client.readAll()) == b"ok" else 1
            return 1
        if args.quit:
            return 0
        return run_instance(app, args, pipe)


def run_instance(app, args, pipe):
    incoming = QLocalServer()
    incoming.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not incoming.listen(pipe):
        failure("INSTANCE_UNAVAILABLE", "IPC_LISTEN_ERROR")
        return 1
    tray = Tray(app, args.state_dir)
    def connection():
        while incoming.hasPendingConnections():
            sock = incoming.nextPendingConnection()
            if sock.bytesAvailable() or sock.waitForReadyRead(300):
                action = bytes(sock.readAll())
                if action in (b"accounts", b"quit"):
                    sock.write(b"ok")
                    sock.flush()
                    tray.dispatch(action.decode("ascii"))
            sock.deleteLater()
    incoming.newConnection.connect(connection)
    if args.accounts:
        QTimer.singleShot(0, lambda: tray.dispatch("accounts"))
    rv = app.exec()
    incoming.close()
    return rv


if __name__ == "__main__":
    raise SystemExit(main())
