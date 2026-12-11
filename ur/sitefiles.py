"""Site registry and append-only session checks, shared by GUI and CLI processes."""
import json
import math
import msvcrt
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import yaml

from .paths import ROOT

REGISTRY = ROOT / "sites.yaml"
STATE = ROOT / "state"
SESSIONS = STATE / "sessions.json"
SITE_LEDGER = STATE / "site_ledger.jsonl"


def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def site_key(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,62}", value):
        raise ValueError("사이트 키는 영문 소문자로 시작하는 영문 소문자·숫자·밑줄·하이픈이어야 합니다.")
    return value


def origin(url):
    u = urlsplit(url)
    if u.username is not None or u.password is not None or not u.hostname:
        raise ValueError("계정 정보가 없는 사이트 주소를 입력하세요.")
    local = u.hostname in ("127.0.0.1", "::1", "localhost")
    if u.scheme != "https" and not (local and u.scheme == "http"):
        raise ValueError("로그인에는 HTTPS 주소가 필요합니다.")
    return u.scheme, u.hostname.lower(), u.port or (443 if u.scheme == "https" else 80)


def validate(key, entry):
    site_key(key)
    entry = dict(entry)
    if not str(entry.get("display_name", "")).strip():
        raise ValueError("표시 이름을 입력하세요.")
    url = entry["login_url"]
    origin(url)
    parsed = urlsplit(url)
    for part in (parsed.query, parsed.fragment.split("?", 1)[-1]):
        if any(re.search(r"(password|passwd|token|secret|assertion|session|email|^code$|^pw$|^user_?id$)", k, re.I)
               for k, _ in parse_qsl(part)):
            raise ValueError("일회용 인증 정보가 없는 로그인 주소를 입력하세요.")
    if entry.get("session_url") and origin(entry["session_url"]) != origin(url):
        raise ValueError("세션 확인 주소와 로그인 주소의 출처가 일치해야 합니다.")
    name = entry.setdefault("profile", f".urdesk-profiles/{key}")
    if name not in (f".urdesk-profiles/{key}",) and not re.fullmatch(r"\.chrome-cdp(?:-[a-z0-9_-]+)?", name):
        raise ValueError("사이트 전용 프로필 이름을 사용하세요.")
    profile = (ROOT / name).resolve()
    if not profile.is_relative_to(ROOT) or profile == ROOT:
        raise ValueError("프로필은 작업 폴더 안에 있어야 합니다.")
    for k, default, lo, hi in (("concurrency", 1, 1, 16), ("cooldown_seconds", 2, 0, 3600),
                                ("sleep_seconds", .5, .1, 30)):
        v = entry.setdefault(k, default)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise ValueError(f"{k} 범위를 확인하세요.")
    if not isinstance(entry["concurrency"], int):
        raise ValueError("동시성은 정수여야 합니다.")
    fields = entry.get("fields") or {}
    if not isinstance(fields, dict) or any(k not in ("id","pw") or not isinstance(v,str) for k,v in fields.items()):
        raise ValueError("fields에는 id와 pw 셀렉터를 입력하세요.")
    for name in ("submit","success_marker","export_selector"):
        if name in entry and not isinstance(entry[name],str):
            raise ValueError(f"{name}은 문자열이어야 합니다.")
    return entry


@contextmanager
def locked(name, timeout=15, *, state_dir=None):
    directory = (state_dir if state_dir is not None else STATE) / "urdesk-locks"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / (name + ".lock")).open("a+b") as f:
        deadline = time.monotonic() + timeout
        while True:
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("다른 URDesk 작업이 사용 중입니다.") from None
                time.sleep(.08)
        try:
            yield
        finally:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def atomic_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent,
                                     delete=False) as stream:
        tmp = Path(stream.name)
        try:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _registry():
    if not REGISTRY.exists():
        return {"sites": {}}
    return yaml.safe_load(REGISTRY.read_text(encoding="utf-8-sig"))


def sites():
    return {k: validate(k, v) for k, v in _registry()["sites"].items()}


def update_site(key, entry, *, expected=None):
    site_key(key)
    with locked("sites"):
        doc = _registry()
        items = doc["sites"]
        current = validate(key, items[key]) if key in items else {}
        if expected is not None and current != expected:
            raise ValueError("사이트 정보가 바뀌었습니다. 다시 열어 주세요.")
        if entry is None:
            items.pop(key, None)
        else:
            item = validate(key, entry)
            for other_key, other in items.items():
                if other_key != key and validate(other_key, other)["profile"] == item["profile"]:
                    raise ValueError("다른 사이트가 이 프로필을 사용 중입니다.")
            items[key] = item
        atomic_text(REGISTRY, yaml.safe_dump(doc, allow_unicode=True, sort_keys=False))


def sessions():
    return json.loads(SESSIONS.read_text(encoding="utf-8")) if SESSIONS.exists() else {}


def cache(key, state, reason):
    with locked("sessions"):
        current = sessions()
        if state is None:
            current.pop(key, None)
        else:
            current[key] = {"status": state, "reason": reason, "checked_at": now()}
        atomic_text(SESSIONS, json.dumps(current, ensure_ascii=False, indent=2) + "\n")
    return {"site": key, "status": state, "reason": reason}


def record(key, op, ladder, status, **details):
    entry = {"time": now(), "site": key, "operation": op, "ladder": ladder, "status": status, **details}
    with locked("site-ledger"):
        with SITE_LEDGER.open("a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry
