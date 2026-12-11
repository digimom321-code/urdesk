from dataclasses import dataclass
from typing import Optional
from datetime import datetime, timezone


@dataclass
class Provenance:
    requested_url: str
    final_url: str
    tier: int
    status: int
    sha256: str
    warc_path: str
    parser_version: str
    proxy: Optional[str] = None
    proxy_asn: Optional[str] = None
    published_at: Optional[str] = None
    snapshot_at: Optional[str] = None
    fetched_at: Optional[str] = None
    blocked_by: Optional[str] = None
    tier_reached: Optional[int] = None
    notes: Optional[str] = None

    @property
    def freshness(self) -> str:
        return "archived" if self.snapshot_at else "live"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
