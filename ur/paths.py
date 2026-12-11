"""The installed CLI and the MCP server share the project's existing state."""

import os
import sys
from pathlib import Path


if getattr(sys, "frozen", False):
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parents[1]

default_root = Path.home() / ".urdesk" if APP_DIR.name == "site-packages" else APP_DIR
ROOT = Path(os.environ.get("URDESK_HOME") or default_root).expanduser().resolve()
LIBRARY_HOST = os.environ.get("URDESK_LIBRARY_HOST") or "library.example.invalid"
PROXY_HOST = os.environ.get("URDESK_PROXY_HOST") or "proxy.example.invalid"


def config_path(*, bootstrap=False):
    candidates = (ROOT / "ur_config.yaml", Path.home() / ".urdesk" / "ur_config.yaml")
    for path in candidates:
        if path.is_file():
            return path
    if bootstrap and (APP_DIR / "config.example.yaml").is_file():
        ROOT.mkdir(parents=True, exist_ok=True)
        candidates[0].write_bytes((APP_DIR / "config.example.yaml").read_bytes())
        return candidates[0]
    raise FileNotFoundError(f"ur_config.yaml not found in {candidates[0].parent} or {candidates[1].parent}")
