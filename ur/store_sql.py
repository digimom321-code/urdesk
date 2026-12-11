import os, sqlite3
from pathlib import Path

DB_PATH = os.environ.get("UR_DB", "~/.ur/db.sqlite3")

SCHEMA = """
CREATE TABLE IF NOT EXISTS page (
  sha256 TEXT UNIQUE,
  url TEXT,
  warc_path TEXT,
  tier INTEGER,
  freshness TEXT,
  requested_url TEXT,
  final_url TEXT,
  status INTEGER,
  parser_version TEXT,
  proxy TEXT,
  proxy_asn TEXT,
  published_at TEXT,
  snapshot_at TEXT,
  fetched_at TEXT,
  blocked_by TEXT,
  tier_reached INTEGER,
  notes TEXT,
  content TEXT
);
CREATE TABLE IF NOT EXISTS attempt (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT,
  tier INTEGER,
  status INTEGER,
  ok INTEGER,
  detail TEXT,
  ts TEXT
);
"""


def conn():
    p = Path(DB_PATH).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(p))
    c.executescript(SCHEMA)
    return c
