"""One Windows Vault item per site. Only get_cred accesses the password value."""
import ctypes
import getpass
import re
import sys
import threading
from ctypes import wintypes as w

import keyring
import win32cred
from keyring.backends.Windows import WinVaultKeyring

from .sitefiles import locked, site_key

PREFIX = "URDesk."
MASK = "●●●"
_secrets = set()


class NeedsCredential(RuntimeError):
    pass


class _Credential(ctypes.Structure):
    _fields_ = [("Flags", w.DWORD), ("Type", w.DWORD), ("TargetName", w.LPWSTR),
                ("Comment", w.LPWSTR), ("LastWritten", w.FILETIME), ("BlobSize", w.DWORD),
                ("Blob", ctypes.c_void_p), ("Persist", w.DWORD), ("AttributeCount", w.DWORD),
                ("Attributes", ctypes.c_void_p), ("Alias", w.LPWSTR), ("UserName", w.LPWSTR)]


def accounts():
    """Read only target names and usernames. Never dereference the credential blob."""
    api = ctypes.WinDLL("Advapi32", use_last_error=True)
    ptr = ctypes.POINTER(ctypes.POINTER(_Credential))
    rows, count = ptr(), w.DWORD()
    enum = api.CredEnumerateW
    enum.argtypes = [w.LPCWSTR, w.DWORD, ctypes.POINTER(w.DWORD), ctypes.POINTER(ptr)]
    enum.restype = w.BOOL
    if not enum(PREFIX + "*", 0, ctypes.byref(count), ctypes.byref(rows)):
        if ctypes.get_last_error() == 1168:
            return {}
        raise OSError("Windows 자격 증명 목록을 열 수 없습니다.")
    try:
        found = {}
        for i in range(count.value):
            meta = rows[i].contents
            key = meta.TargetName[len(PREFIX):]
            if meta.Type == 1 and re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", key):
                found[key] = meta.UserName or ""
        return found
    finally:
        api.CredFree.argtypes = [ctypes.c_void_p]
        api.CredFree(rows)


def _vault():
    if type(keyring.get_keyring()) is not WinVaultKeyring:
        keyring.set_keyring(WinVaultKeyring())


def masked_print(*args, **kwargs):
    from builtins import print as output
    sep = kwargs.pop("sep", " ")
    value = sep.join(map(str, args))
    for account in accounts().values():
        if account:
            value = value.replace(account, MASK)
    output(redact(value), **kwargs)


def redact(text):
    for value in sorted(_secrets.copy(), key=len, reverse=True):
        text = text.replace(value, MASK)
    return re.sub(r"(?i)((?<![\w])#?(?:password|user_?id|id|pw)\s*[=:]\s*)[^\s,;]+", r"\1●●●", text)


def save_cred(key, user, password):
    target = PREFIX + site_key(key)
    if not user.strip() or not password or any(c in user + password for c in "\r\n\0"):
        raise ValueError("아이디와 비밀번호를 확인하세요.")
    user = user.strip()
    _secrets.update((user, password))
    _vault()
    with locked("vault-" + key):
        previous = accounts().get(key)
        keyring.set_password(target, user, password)
        if previous:
            # WinVaultKeyring creates a compatibility copy on overwrite, even for the same ID.
            try:
                win32cred.CredDelete(previous + "@" + target, win32cred.CRED_TYPE_GENERIC)
            except Exception as exc:
                if getattr(exc, "winerror", None) != 1168:
                    raise RuntimeError("이전 자격 증명 정리가 필요합니다.") from None


def del_cred(key):
    key = site_key(key)
    _vault()
    with locked("vault-" + key):
        user = accounts().get(key)
        if user is not None:
            keyring.delete_password(PREFIX + key, user)
    return user is not None


def _prompt(label):
    if sys.stdin is None:
        raise NeedsCredential("계정 관리에서 자격 증명을 입력하세요.")
    if sys.stdin.isatty():
        return getpass.getpass(label)
    value = sys.stdin.readline()
    if not value:
        raise NeedsCredential("계정 입력이 필요합니다.")
    return value.rstrip("\r\n")


def prompt_save(key):
    save_cred(key, _prompt("ID (숨김): "), _prompt("PW (숨김): "))


def get_cred(key, *, prompt=None):
    key = site_key(key)
    _vault()
    with locked("vault-" + key):
        cred = keyring.get_credential(PREFIX + key, None)
    if cred is None:
        if prompt is None:
            prompt = bool(sys.stdin and sys.stdin.isatty() and threading.current_thread() is threading.main_thread())
        if prompt:
            prompt_save(key)
            return get_cred(key, prompt=False)
        raise NeedsCredential("계정 관리에서 자격 증명을 입력하세요.")
    _secrets.update((cred.username, cred.password))
    return cred.username, cred.password


def cli(action, key=None):
    if action == "add":
        prompt_save(site_key(key))
        return {"site": key, "saved": True}
    if action == "del":
        return {"site": key, "deleted": del_cred(key)}
    return [{"site": k, "id": MASK, "pw": "●"} for k in sorted(accounts())]
