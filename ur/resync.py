"""Find moved files by content and append repairs to the acquisition journal."""

import json
import os
import re
import tempfile
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from . import voice


def search_roots(cfg):
    configured = cfg.get("resync_scan_roots", cfg.get("dup_scan_roots", []))
    return list(dict.fromkeys(voice.location(value).resolve()
                              for value in [*configured, cfg["staging_dir"]]))


def missing_path(path):
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


def find_files(roots, entries):
    """Try the journaled size first, then check other sizes for older records."""
    wanted = {entry["sha256"].lower() for entry in entries}
    sizes = {entry.get("size") for entry in entries if isinstance(entry.get("size"), int)}
    found = {}
    deferred = []
    seen = set()

    def check(path):
        sha = voice.digest(path)
        if sha in wanted:
            found[sha] = path
            wanted.remove(sha)

    for root in roots:
        if not root.is_dir():
            raise NotADirectoryError(root)
        for folder, dirs, names in os.walk(root, onerror=voice.VaultIndex.scan_error):
            dirs.sort()
            for name in sorted(names):
                candidate = Path(folder) / name
                if not candidate.is_file():
                    continue
                path = candidate.resolve(strict=True)
                if path in seen or not path.is_relative_to(root):
                    continue
                seen.add(path)
                if path.stat().st_size in sizes:
                    check(path)
                    if not wanted:
                        return found
                else:
                    deferred.append(path)
    for path in deferred:
        if not wanted:
            break
        check(path)
    return found


def append_repairs(ledger, original, repairs):
    # The existing collection lock protects concurrent writers. Replacing the
    # journal atomically also gives readers a complete view during the update.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=ledger.parent, prefix=ledger.name + ".",
                                         suffix=".tmp", delete=False) as stream:
            temporary = stream.name
            stream.write(original)
            if original and not original.endswith(b"\n"):
                stream.write(b"\n")
            for entry in repairs:
                stream.write((json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if ledger.read_bytes() != original:
            raise RuntimeError("The ledger changed during resync. Run resync again.")
        os.replace(temporary, ledger)
        temporary = None
    finally:
        if temporary is not None:
            os.unlink(temporary)


def run(options):
    ledger = voice.location(options["ledger"]).resolve(strict=True)
    cfg = voice.config(bootstrap=False)
    configured = search_roots(cfg)
    absent = [root for root in configured if missing_path(root)]
    roots = [root for root in configured if root not in absent]
    dry_run = options.get("dry_run", False)
    with voice.acquisition_lock({"voice": {"ledger": ledger}}):
        original = ledger.read_bytes()
        entries = [row for row in voice.ledger_rows(ledger).values() if row["status"] == "SECURED"]
        missing = [row for row in entries if missing_path(voice.location(row["path"]))]
        searchable = [row for row in missing
                      if re.fullmatch(r"[0-9a-fA-F]{64}", str(row.get("sha256", "")))]
        matched = find_files(roots, searchable) if searchable else {}
        for sha, path in matched.items():
            if voice.digest(path) != sha:
                raise RuntimeError(f"File changed during resync: {path}")
        repairs = []
        timestamp = datetime.now().astimezone().isoformat(timespec="seconds")
        for row in searchable:
            path = matched.get(row["sha256"].lower())
            if path is not None and missing_path(voice.location(row["path"])):
                repairs.append(dict(row, path=str(path), status="SECUREDKNOWN", ts=timestamp,
                                    previous_path=row["path"], sha256=row["sha256"].lower()))
        if repairs and not dry_run:
            append_repairs(ledger, original, repairs)
    repaired = {row["itemKey"] for row in repairs}
    return {"ledger": str(ledger), "dry_run": dry_run, "checked": len(entries),
            "missing": len(missing), "matched": len(repaired), "updated": 0 if dry_run else len(repaired),
            "unresolved": [row["itemKey"] for row in missing if row["itemKey"] not in repaired],
            "search_roots": [str(root) for root in roots], "missing_search_roots": [str(root) for root in absent]}
