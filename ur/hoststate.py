"""호스트 쿨다운 상태 — 차단된 호스트와 해제 시각을 남긴다."""
from __future__ import annotations
import json, os, pathlib, tempfile, time
from contextlib import contextmanager

if os.name == "nt":
    import msvcrt
else:
    import fcntl

P = pathlib.Path.home() / ".ur" / "hoststate.json"


def _load() -> dict:
    if P.exists():
        try:
            entries = json.loads(P.read_text(encoding="utf-8"))
            cutoff = time.time() - 24 * 60 * 60
            return {host: entry for host, entry in entries.items()
                    if isinstance(entry, dict) and isinstance(entry.get("until"), (int, float))
                    and entry["until"] > cutoff}
        except Exception:
            return {}
    return {}


@contextmanager
def _locked():
    # The lock must stay on a separate file because os.replace changes P's identity.
    P.parent.mkdir(parents=True, exist_ok=True)
    with P.with_suffix(P.suffix + ".lock").open("a+b") as lock:
        if os.name == "nt":
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    time.sleep(0.02)
        else:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield  # Closing the file releases the lock.


def _save(d: dict) -> None:
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=P.parent, delete=False)
    try:
        with tmp:
            json.dump(d, tmp, ensure_ascii=False, indent=1)
        os.replace(tmp.name, P)
    finally:
        pathlib.Path(tmp.name).unlink(missing_ok=True)


def block(host: str, seconds: float, reason: str) -> float:
    with _locked():
        d = _load()
        until = time.time() + seconds
        d[host] = {"until": until, "reason": reason}
        _save(d)
    return until


def remaining(host: str) -> float:
    e = show().get(host)
    if not e:
        return 0.0
    return max(0.0, e["until"] - time.time())


def clear(host: str) -> None:
    with _locked():
        d = _load()
        if d.pop(host, None) is not None:
            _save(d)


def show() -> dict:
    if not P.exists():
        return {}
    with _locked():
        return _load()
