"""Single-line tray diagnostics. Browser exceptions may contain credentials or URLs."""
from pathlib import Path
import threading
import traceback

from . import sitefiles as files

LOG = files.ROOT / "out" / "tray" / "tray.log"
_lock = threading.Lock()


def log(event):
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with _lock, LOG.open("a", encoding="utf-8") as out:
        out.write(files.now() + " " + " ".join(event.splitlines()) + "\n")


def failure(event, reason, exc=None):
    # Only include code locations, never source, locals or the exception message.
    if exc is None:
        frames = traceback.extract_stack(limit=7)[:-1]
        detail = ""
    else:
        frames = traceback.extract_tb(exc.__traceback__, limit=-8)
        detail = f" error={type(exc).__name__}"
        code = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        if code:
            detail += f" code={code}"
    stack = ">".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames)
    log(f"TRACE {event} reason={reason}{detail} stack={stack}")
