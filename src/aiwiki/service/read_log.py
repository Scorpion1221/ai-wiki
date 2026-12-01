"""Append-only JSONL telemetry for read endpoints (search, grep, cat, links, ls).

Opt-in via ``AIWIKI_READ_LOG=/path/to/reads.jsonl`` (off when unset). Logs only authenticated
principal IDs (never bearer tokens) and fails open on disk errors so reads never fail because
of telemetry.
"""
from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from pathlib import Path

_LOCK = threading.Lock()
_MAX_QUERY_CHARS = 160
_MAX_PATH_CHARS = 240


def log_path() -> Path | None:
    raw = os.environ.get("AIWIKI_READ_LOG", "").strip()
    return Path(raw) if raw else None


def record(
    op: str,
    *,
    bundle: str,
    actor: str,
    ms: float,
    q: str | None = None,
    path: str | None = None,
    total: int | None = None,
    top1: str | None = None,
    top1_status: str | None = None,
    top1_freshness: str | None = None,
    mode: str | None = None,
) -> None:
    dest = log_path()
    if dest is None:
        return
    entry: dict[str, object] = {
        "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "op": op,
        "bundle": bundle,
        "actor": actor,
        "ms": round(max(0.0, ms), 1),
    }
    if q is not None:
        entry["q"] = " ".join(q.split())[:_MAX_QUERY_CHARS]
    if path is not None:
        entry["path"] = path[:_MAX_PATH_CHARS]
    if total is not None:
        entry["total"] = total
    if top1 is not None:
        entry["top1"] = top1[:_MAX_PATH_CHARS]
    if top1_status is not None:
        entry["top1_status"] = top1_status
    if top1_freshness is not None:
        entry["top1_freshness"] = top1_freshness
    if mode is not None:
        entry["mode"] = mode
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with _LOCK:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass
