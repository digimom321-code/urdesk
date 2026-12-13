"""URDesk account management. Passwords never populate an editable field."""
from urllib.parse import urlsplit
import re

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
                               QHeaderView, QLabel, QLineEdit, QMessageBox, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from ur import credstore, desk, sitefiles as files
from ur.traylog import failure, log

STATUS = {"LOGGED_IN": "● 로그인됨", "LOGIN_NEEDED": "○ 로그인 필요",
          "CHECKING": "세션 확인 중…", "WAITING": "Chrome 로그인 대기 중"}


def session_text(result):
    reason = result.get("reason")
    if reason == "CHROME_NOT_FOUND":
        return "크롬을 찾을 수 없다"
    if reason == "CANCELLED":
        return "세션 갱신 취소됨"
    if result.get("status") in STATUS:
        return STATUS[result["status"]]
    return "세션 갱신 실패" if reason and reason != "ACCOUNT_CHANGED" else "? 미확인"


def save_account(key, entry, username, password, previous):
    entry = files.validate(key, entry)
    with files.locked("account-" + key):
        current = files.sites().get(key, {})
        if current != previous:
            raise ValueError("다른 창에서 사이트가 변경되었습니다.")
        old_id = credstore.accounts().get(key)
        if previous and files.origin(previous["login_url"]) != files.origin(entry["login_url"]) and not password:
            raise ValueError("로그인 사이트를 바꿀 때는 비밀번호를 새로 입력하세요.")
        if not previous and old_id and not password:
            raise ValueError("기존 계정을 새 사이트에 연결하려면 비밀번호를 입력하세요.")
        username = username.strip() or old_id
        if not username or (not old_id and not password):
            raise ValueError("아이디와 비밀번호를 입력하세요.")
        if username != old_id and not password:
            password = credstore.get_cred(key, prompt=False)[1]
        files.update_site(key, entry, expected=previous)
        try:
            if password:
                credstore.save_cred(key, username, password)
        except Exception:
            files.update_site(key, previous or None, expected=entry)
            raise
        if password or previous != entry:
            files.cache(key, "UNKNOWN", "ACCOUNT_CHANGED")


def delete_account(key):
    with files.locked("account-" + key):
        current = files.sites()[key]
        files.update_site(key, None, expected=current)
        try:
            credstore.del_cred(key)
        except Exception:
            files.update_site(key, current, expected={})
            raise
        files.cache(key, None, "")


class SiteEditor(QDialog):
    def __init__(self, parent, key=None):
        super().__init__(parent)
        self.key = key
        self.saved_key = None
        self.test_after = False
        self.previous = files.sites().get(key, {})
        self.setWindowTitle("사이트 편집" if key else "사이트 추가")
        self.setMinimumWidth(435)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.fields = {}

        def field(form, name, label, initial=""):
            edit = QLineEdit(initial)
            edit.setObjectName(name)
            self.fields[name] = edit
            form.addRow(label, edit)
            return edit

        field(form, "display_name", "표시 이름", self.previous.get("display_name", ""))
        field(form, "login_url", "로그인 URL", self.previous.get("login_url", ""))
        user = field(form, "username", "아이디")
        pw = field(form, "password", "비밀번호")
        for e in (user, pw):
            e.setEchoMode(QLineEdit.EchoMode.Password)
            e.setInputMethodHints(Qt.InputMethodHint.ImhSensitiveData | Qt.InputMethodHint.ImhNoPredictiveText)
            if key:
                e.setPlaceholderText("공란이면 기존 값 유지")
        toggle = QCheckBox("고급 설정")
        layout.addWidget(toggle)
        advanced = QWidget()
        advanced_form = QFormLayout(advanced)
        field(advanced_form, "key", "사이트 키", key or "").setReadOnly(bool(key))
        for name, label in (("id","아이디 셀렉터"),("pw","비밀번호 셀렉터")):
            field(advanced_form, name, label, self.previous.get("fields", {}).get(name, "")).setPlaceholderText("자동 탐지")
        for name, label in (("submit","제출 셀렉터"),("success_marker","로그인 성공 문구")):
            field(advanced_form, name, label, self.previous.get(name, "")).setPlaceholderText("자동 탐지")
        layout.addWidget(advanced)
        advanced.hide()
        toggle.toggled.connect(advanced.setVisible)
        self.error = QLabel()
        self.error.setStyleSheet("color:#9e3528")
        layout.addWidget(self.error)
        buttons = QDialogButtonBox()
        buttons.addButton("저장", QDialogButtonBox.ButtonRole.AcceptRole).clicked.connect(lambda: self.save(False))
        buttons.addButton("저장 후 세션 테스트", QDialogButtonBox.ButtonRole.ActionRole).clicked.connect(lambda: self.save(True))
        buttons.addButton("취소", QDialogButtonBox.ButtonRole.RejectRole).clicked.connect(self.reject)
        layout.addWidget(buttons)

    def save(self, test):
        values = {name: field.text().strip() if name != "password" else field.text()
                  for name, field in self.fields.items()}
        try:
            host = urlsplit(values["login_url"]).hostname or ""
            key = self.key or values["key"] or re.sub("[^a-z0-9]+", "_", host.lower()).strip("_")
            if key and key[0].isdigit():
                key = "site_" + key
            files.site_key(key)
            entry = {**self.previous, "display_name":values["display_name"], "login_url":values["login_url"]}
            entry["fields"] = {k: values[k] for k in ("id","pw") if values[k]}
            for name in ("submit","success_marker"):
                if values[name]:
                    entry[name] = values[name]
                else:
                    entry.pop(name, None)
            save_account(key, entry, values["username"], values["password"], self.previous)
        except ValueError as exc:
            failure("ACCOUNT_SAVE_FAIL", "INVALID_ACCOUNT", exc)
            self.error.setText(credstore.redact(str(exc)))
            return
        except Exception as exc:
            failure("ACCOUNT_SAVE_FAIL", "SAVE_ERROR", exc)
            self.error.setText("사이트 또는 Windows 자격 증명을 저장할 수 없습니다.")
            return
        self.fields["password"].clear()
        self.fields["username"].clear()
        self.saved_key, self.test_after = key, test
        self.accept()


class AccountDialog(QDialog):
    def __init__(self, refresh_session, state_dir=None):
        super().__init__()
        self.state_dir = state_dir
        self.refresh_session = refresh_session
        self.pending = {}
        self.setWindowTitle("URDesk · 계정 관리")
        self.resize(730, 370)
        self.setStyleSheet("QDialog{background:#f5f8fb} QTableWidget{background:white;gridline-color:#d9e2ec} QPushButton{padding:6px 11px}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 16)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["표시 이름", "아이디", "비밀번호 등록", "마지막 세션 상태"])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        layout.addWidget(self.table)
        bar = QHBoxLayout()
        for title, fn in (("+ 사이트 추가",lambda: self.edit(False)), ("선택 편집",lambda: self.edit(True)),
                          ("삭제",self.remove), ("세션 갱신",self.refresh)):
            button = QPushButton(title)
            if state_dir is None:
                button.clicked.connect(fn)
            else:
                button.setEnabled(False)
            bar.addWidget(button)
        bar.addStretch()
        layout.addLayout(bar)
        self.notice = QLabel("세션 상태는 마지막 점검 결과입니다.")
        if state_dir is not None:
            self.notice.setText("데모 · 가상 사이트의 세션 상태만 표시합니다. 계정 변경과 세션 갱신은 꺼져 있습니다.")
        layout.addWidget(self.notice)
        self.reload()

    def selected(self):
        item = self.table.item(self.table.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def reload(self, select=None):
        select = select or self.selected()
        if self.state_dir is not None:
            sites = cache = desk.demo_sessions(self.state_dir)
            vault = {}
        else:
            sites, cache, vault = files.sites(), files.sessions(), credstore.accounts()
        self.table.setRowCount(len(sites))
        for i,(key, site) in enumerate(sorted(sites.items())):
            status = session_text(self.pending.get(key, cache.get(key, {})))
            for col, value in enumerate((site["display_name"], credstore.MASK if key in vault else "—",
                                         "●" if key in vault else "—", status)):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, key)
                self.table.setItem(i, col, item)
            if key == select:
                self.table.selectRow(i)

    def show_session(self, key, result):
        status = result["status"]
        if status in ("CHECKING", "WAITING"):
            self.pending[key] = result
        else:
            self.pending.pop(key, None)
        text = session_text(result)
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 3)
            if item.data(Qt.ItemDataRole.UserRole) == key:
                item.setText(text)
                message = text
                if status in ("WAITING", "LOGIN_NEEDED"):
                    message += " · Chrome에서 직접 로그인하세요."
                elif status == "UNKNOWN":
                    message += " · " + result["reason"]
                self.notice.setText(message)
                break

    def edit(self, existing):
        key = self.selected() if existing else None
        if existing and not key:
            self.notice.setText("편집할 사이트를 선택하세요.")
            return
        editor = SiteEditor(self, key)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.reload(editor.saved_key)
            if editor.test_after:
                self.refresh()

    def remove(self):
        key = self.selected()
        if key and QMessageBox.question(self, "사이트 삭제", "선택한 사이트와 저장된 계정을 삭제할까요?") == QMessageBox.StandardButton.Yes:
            try:
                delete_account(key)
                self.reload()
            except Exception as exc:
                failure("ACCOUNT_DELETE_FAIL", "DELETE_ERROR", exc)
                self.notice.setText("다른 작업이 끝난 후 삭제를 다시 시도하세요.")

    def refresh(self):
        key = self.selected()
        if not key:
            log("TRACE ACTION_SESSION_REFRESH site=none")
            failure("SESSION_REFRESH_REJECTED", "NO_SELECTION")
            self.notice.setText("세션을 갱신할 사이트를 선택하세요.")
            return
        try:
            self.refresh_session(key)
        except Exception as exc:
            failure("WORKER_FAIL site=" + key, "REFRESH_START_ERROR", exc)
            self.show_session(key, {"status": "UNKNOWN", "reason": "REFRESH_START_ERROR"})
