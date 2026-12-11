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

from cred_dialog import AccountDialog, STATUS
from ur import desk, sitefiles as files, trayservice
from ur.siteauth import ensure_session

LOG = files.ROOT / "out" / "tray" / "tray.log"
PIPE = "URDeskTray-v2"
ACTIONS = (("상태 보기","status"), ("계정 관리 열기","accounts"), ("대시보드 열기","dashboard"),
           ("큐 실행","start"), ("큐 중지","stop"), ("사이트 로그인 갱신","sessions"), ("종료","quit"))
DEMO_ACTIONS = {"status", "accounts", "dashboard", "quit"}
_log_lock = threading.Lock()


def log(event):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock, LOG.open("a", encoding="utf-8") as out:
        out.write(files.now() + " " + event + "\n")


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


class Tray(QObject):
    request = Signal(str)
    finished = Signal(str, object)
    session_result = Signal(str, object)

    def __init__(self, app, state_dir=None):
        super().__init__()
        self.app = app
        self.state_dir = state_dir
        self.dialog = None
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
        except OSError:
            log("DASHBOARD_PORT_UNAVAILABLE")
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
            except (OSError, RuntimeError):
                log("NOTIFICATION_UNAVAILABLE")

    def work(self, name, fn):
        if name in self.jobs or self.closing:
            return
        stop = threading.Event()
        def run():
            try:
                result = fn(stop)
            except Exception:
                result = {"failed": True}
            self.finished.emit(name, result)
        thread = threading.Thread(target=run, name="urdesk-" + name)
        self.jobs[name] = (thread,stop)
        thread.start()

    def show_session(self, key, result):
        if self.dialog:
            self.dialog.reload(key)
            message = STATUS.get(result.get("status"), "? 미확인")
            if result.get("status") == "LOGIN_NEEDED":
                message += " · LOGIN_NEEDED · Chrome에서 직접 로그인하세요."
            self.dialog.notice.setText(message)
        log("SESSION_" + result["status"])

    def refresh(self, keys):
        def run(stop):
            for key in keys:
                if stop.is_set():
                    break
                self.session_result.emit(key, ensure_session(key, stop=stop))
            return {}
        if "sessions" in self.jobs:
            self.notify("사이트 세션 점검이 진행 중입니다.")
            return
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
            if self.dialog is None:
                self.dialog = AccountDialog(lambda k: self.refresh([k]), self.state_dir)
            self.dialog.reload()
            self.dialog.showNormal()
            # Startup shortcuts may supply SW_HIDE or SW_SHOWMINNOACTIVE to the first native window.
            ctypes.windll.user32.ShowWindow(ctypes.c_void_p(int(self.dialog.winId())), 1)
            self.dialog.raise_()
            self.dialog.activateWindow()
            log("ACCOUNTS_OPENED")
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
    global LOG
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
        LOG = args.state_dir / "tray.log"
        suffix = hashlib.sha256(str(args.state_dir).casefold().encode()).hexdigest()[:16]
        pipe = f"{PIPE}-demo-{suffix}"
    sys.stderr = DiagnosticStream()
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
        log("INSTANCE_UNAVAILABLE")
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
