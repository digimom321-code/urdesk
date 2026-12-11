-- page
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

-- attempt
CREATE TABLE IF NOT EXISTS attempt (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  url TEXT,
  tier INTEGER,
  status INTEGER,
  ok INTEGER,
  detail TEXT,
  ts TEXT
);
