#!/usr/bin/env python3
"""Deterministically deprecate older intermediate snapshots in readout, rolling ops, and periodic report chains.

Runs with stdlib only (no LLM). Scans a bundle's ``experiments/``, ``references/``, ``risks/``,
and ``metrics/`` for dated chains of:
  1. Cumulative experiment readouts and production patrols (``experiments/*readout*`` and
     ``experiments/*-production-patrol*`` with optional pre-/post-anchor
     ``-Nh``/``-Nd``/``-dayN``/``-dayN-dayM``/``-first-day`` durations; same-day siblings compare
     extracted hours — using end-day ``M * 24h`` for ascending ``-dayN-dayM`` ranges — so e.g.
     ``20h`` supersedes ``12h`` and ``day2-day3`` supersedes ``day2`` while equal or durationless
     siblings — including ``-first-day`` — stay untouched),
  2. Rolling operational / cumulative status snapshots (``keep_latest=1``), and
  3. Configured periodic daily/weekly business reports with explicit retention windows
     (``keep_latest=4`` weekly, ``keep_latest=7`` daily; unconfigured periodic reports are never
     auto-retired).

Supports single dates (``-YYYY-MM-DD``), date ranges (``-YYYY-MM-DD-to-[YYYY-][MM-]DD``, sorted
by resolved end date), single-day ``-HHMM`` timestamps, post-date ``-waio-NNNN`` suffixes, and
``-cohort`` tails. Every retired snapshot is marked ``status: deprecated`` with
``superseded_by: <latest>`` so current-fact search stays focused on the latest reading while
keeping full historical recall at the deprecated ranking tier.

Usage:
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki            # dry-run
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki --apply    # edit files
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki --apply --commit --push
"""
from __future__ import annotations

import argparse
import datetime
import glob
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import NamedTuple

SCAN_DIRS = ("experiments", "references", "risks", "metrics")

DATE_RE = re.compile(
    r"^(.+?)-(20\d{2}-\d{2}-\d{2})"
    r"(?:-to-((?:20\d{2}-)?\d{2}(?:-\d{2})?)|-([01]\d|2[0-3])([0-5]\d))?"
    r"(?:-waio-\d+)?"
    r"(-cohort)?"
    r"(?:-waio-\d+)?$"
)
FM_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)
STATUS_RE = re.compile(r"^(status:\s*)(\S+)(.*)$", re.M)
SUPERSEDED_RE = re.compile(r"^superseded_by:.*$", re.M)

WAIO_TAIL_RE = re.compile(r"-waio-\d+$")
TRAILING_DUR_RE = re.compile(r"-\d+[hd]$")
TRAILING_INT_RE = re.compile(r"(?:^|-)\d+$")
TRAILING_RANGE_RE = re.compile(r"(?:^|-)(?:(?:\d+[hd]?|day\d+|first-day)-to|day\d+|first-day)$")
PRODUCTION_PATROL_RE = re.compile(r"(?:^|-)production-patrol(?:$|-)")
POST_READOUT_DUR_RE = re.compile(
    r"^(.+-(?:readout|production-patrol)|readout|production-patrol)"
    r"-(?:(\d+)([hd])|day(\d+)-day(\d+)|day(\d+)|(first-day))$"
)
PRE_READOUT_DUR_RE = re.compile(
    r"-(?:(\d+)([hd])|day(\d+)-day(\d+)|day(\d+)|(first-day))"
    r"(?=-(?:readout|production-patrol)(?:$|-))"
)
SHA_TAIL_RE = re.compile(r"-([0-9a-f]{7})$")

# A-class rolling/cumulative status chains: keep latest 1 stable snapshot.
ROLLING_OPS_BASES = frozenset({
    "daily-model-patrol",
    "solvely-test-release-sync",
    "web-production-deploy-manifest",
    "solver-gemini-proxy-daily",
    "web-non-writing-experiments-patrol",
    "exam-prep-sat-act-sem-daily",
    "android-google-play-daily-paid-and-trials",
    "ios-cpa-dashboard-daily",
    "ai-writing-models-dataset-lineage-map",
    "ai-writing-us-half-year-ltv-relay-check",
    "stripe-dispute-daily-batch-reading",
})

# B-class periodic business reports with owner-approved rolling retention windows.
PERIODIC_REPORT_KEEP: dict[str, int] = {
    "solvely-product-weekly": 4,
    "ai-writing-daily-report-la": 7,
    "web-sem-solver-aio-daily": 7,
    "sem-next-day-vs-7day-reading-cohort": 7,
    "ios-meta-feed-ads-daily": 7,
}

# Max calendar span allowed when rolling a cross-year -to-MM-DD end date into start.year + 1.
_MAX_CROSS_YEAR_ROLLOVER_DAYS = 120


class _ChainEntry(NamedTuple):
    directory: str
    base: str
    end_date: str
    duration_hours: int | None
    time_minutes: int | None
    keep_latest: int


def _resolve_end_date(start_str: str, end_part: str | None) -> str | None:
    """Validate and resolve a single date or ``-to-...`` range to its ISO ``YYYY-MM-DD`` end date."""
    try:
        start = datetime.date.fromisoformat(start_str)
    except ValueError:
        return None
    if not end_part:
        return start_str

    if len(end_part) == 2:
        try:
            end = datetime.date.fromisoformat(f"{start.year:04d}-{start.month:02d}-{end_part}")
        except ValueError:
            return None
        return end.isoformat() if end >= start else None

    if len(end_part) == 5:
        try:
            end = datetime.date.fromisoformat(f"{start.year:04d}-{end_part}")
        except ValueError:
            if end_part != "02-29":
                return None
            try:
                rolled = datetime.date.fromisoformat(f"{start.year + 1:04d}-{end_part}")
            except ValueError:
                return None
            return rolled.isoformat() if (rolled - start).days <= _MAX_CROSS_YEAR_ROLLOVER_DAYS else None
        if end < start:
            try:
                rolled = datetime.date.fromisoformat(f"{start.year + 1:04d}-{end_part}")
            except ValueError:
                return None
            return rolled.isoformat() if (rolled - start).days <= _MAX_CROSS_YEAR_ROLLOVER_DAYS else None
        return end.isoformat()

    if len(end_part) == 10:
        try:
            end = datetime.date.fromisoformat(end_part)
        except ValueError:
            return None
        return end.isoformat() if end >= start else None

    return None


def _parse_chain(directory: str, stem: str) -> _ChainEntry | None:
    """Parse ``stem`` into a retirable chain entry, or return ``None`` if not eligible."""
    match = DATE_RE.match(stem)
    if not match:
        return None
    base, start_str, end_part, hh, mm, cohort_tail = match.groups()
    end_date = _resolve_end_date(start_str, end_part)
    if not end_date:
        return None
    time_minutes = (int(hh) * 60 + int(mm)) if hh is not None else None

    base_norm = WAIO_TAIL_RE.sub("", base + (cohort_tail or ""))
    duration_hours: int | None = None

    is_exp_series = directory == "experiments" and (
        "readout" in base_norm or bool(PRODUCTION_PATROL_RE.search(base_norm))
    )
    if is_exp_series:
        post = POST_READOUT_DUR_RE.match(base_norm)
        if post:
            if post.group(4) is not None:
                d_start, d_end = int(post.group(4)), int(post.group(5))
                if d_end >= d_start:
                    base_norm = post.group(1)
                    duration_hours = d_end * 24
            else:
                base_norm = post.group(1)
                if post.group(2) is not None:
                    val, unit = int(post.group(2)), post.group(3)
                    duration_hours = val * 24 if unit == "d" else val
                elif post.group(6) is not None:
                    duration_hours = int(post.group(6)) * 24
                # -first-day (post.group(7)) keeps duration_hours=None conservatively for same-day ties.
        else:
            pre = PRE_READOUT_DUR_RE.search(base_norm)
            if pre:
                head = base_norm[:pre.start()]
                blocked = bool(TRAILING_RANGE_RE.search(head)) or (
                    pre.group(1) is not None and bool(TRAILING_INT_RE.search(head))
                )
                if not blocked:
                    if pre.group(3) is not None:
                        d_start, d_end = int(pre.group(3)), int(pre.group(4))
                        if d_end >= d_start:
                            base_norm = head + base_norm[pre.end():]
                            duration_hours = d_end * 24
                    else:
                        base_norm = head + base_norm[pre.end():]
                        if pre.group(1) is not None:
                            val, unit = int(pre.group(1)), pre.group(2)
                            duration_hours = val * 24 if unit == "d" else val
                        elif pre.group(5) is not None:
                            duration_hours = int(pre.group(5)) * 24
    else:
        base_norm = TRAILING_DUR_RE.sub("", base_norm)
        base_norm = WAIO_TAIL_RE.sub("", base_norm)
        if base_norm not in ROLLING_OPS_BASES:
            sha_match = SHA_TAIL_RE.search(base_norm)
            if sha_match and any(ch.isdigit() for ch in sha_match.group(1)):
                candidate = base_norm[:sha_match.start()]
                if candidate in ROLLING_OPS_BASES:
                    base_norm = candidate

    if base_norm in ROLLING_OPS_BASES:
        return _ChainEntry(directory, base_norm, end_date, duration_hours, time_minutes, 1)
    if base_norm in PERIODIC_REPORT_KEEP:
        keep = PERIODIC_REPORT_KEEP[base_norm]
        return _ChainEntry(directory, base_norm, end_date, duration_hours, time_minutes, keep)
    if is_exp_series:
        return _ChainEntry(directory, base_norm, end_date, duration_hours, time_minutes, 1)
    return None


def chain_key(directory: str, stem: str) -> tuple[str, str, str] | None:
    """Return ``(directory, normalized_base, YYYY-MM-DD)`` if ``stem`` belongs to a retirable chain."""
    entry = _parse_chain(directory, stem)
    if entry is None:
        return None
    return entry.directory, entry.base, entry.end_date


def _frontmatter_status(text: str) -> str | None:
    fm = FM_RE.match(text)
    if not fm:
        return None
    match = STATUS_RE.search(fm.group(1))
    return match.group(2).strip("'\"") if match else None


def find_superseded(bundle: Path, *, keep_latest: int = 1) -> list[dict[str, str]]:
    """Find ``status: stable`` concepts superseded by a newer ``stable`` concept in the same chain.

    ``keep_latest`` sets the minimum number of newest snapshots to keep stable per chain; chains
    in ``PERIODIC_REPORT_KEEP`` never keep fewer than their configured retention window.
    """
    min_keep = max(1, keep_latest)
    chains: dict[tuple[str, str], list[tuple[str, int | None, int | None, str]]] = defaultdict(list)
    chain_keeps: dict[tuple[str, str], int] = {}

    for directory in SCAN_DIRS:
        folder = bundle / directory
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.md")):
            entry = _parse_chain(directory, path.stem)
            if entry is None:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if _frontmatter_status(text) != "stable":
                continue
            key = (entry.directory, entry.base)
            chains[key].append((entry.end_date, entry.duration_hours, entry.time_minutes, f"{directory}/{path.name}"))
            chain_keeps[key] = entry.keep_latest

    plan: list[dict[str, str]] = []
    for (directory, base), rows in sorted(chains.items()):
        effective_keep = max(min_keep, chain_keeps[(directory, base)])
        rows.sort(key=lambda row: (row[0], -1 if row[1] is None else row[1], -1 if row[2] is None else row[2], row[3]))
        if len(rows) <= effective_keep:
            continue
        latest_date, _, _, latest_rel = rows[-1]
        cutoff_date, cutoff_dur, cutoff_tmin, _ = rows[-effective_keep]
        for old_date, old_dur, old_tmin, old_rel in rows[:-effective_keep]:
            if old_date == cutoff_date:
                # Same-day tie at cutoff: prefer explicit duration_hours; when equal (incl. both None),
                # break ties only when both carry explicit -HHMM timestamps and old < cutoff.
                if old_dur != cutoff_dur:
                    if old_dur is None or cutoff_dur is None or old_dur >= cutoff_dur:
                        continue
                elif old_tmin is None or cutoff_tmin is None or old_tmin >= cutoff_tmin:
                    continue
            plan.append({
                "path": old_rel,
                "superseded_by": latest_rel,
                "chain": f"{directory}/{base}",
                "date": old_date,
                "latest_date": latest_date,
            })
    return plan


def deprecate_text(text: str, superseded_by: str) -> str:
    """Update YAML frontmatter ``status: stable`` -> ``status: deprecated`` and ``superseded_by``."""
    match = FM_RE.match(text)
    if not match:
        raise ValueError("missing YAML frontmatter")
    fm = match.group(1)
    if not STATUS_RE.search(fm):
        raise ValueError("missing status field")
    new_fm = STATUS_RE.sub(r"\1deprecated\3", fm, count=1)
    quoted = f"superseded_by: {superseded_by}"
    if SUPERSEDED_RE.search(new_fm):
        new_fm = SUPERSEDED_RE.sub(quoted, new_fm, count=1)
    else:
        new_fm = STATUS_RE.sub(rf"\1deprecated\3\n{quoted}", fm, count=1)
    return f"---\n{new_fm}\n---\n{text[match.end():]}"


def _active_jobs(bundle: Path) -> list[str]:
    busy = []
    for path in glob.glob(str(bundle / ".okf" / "jobs" / "*.json")):
        try:
            if json.loads(Path(path).read_text(encoding="utf-8")).get("status") in ("queued", "running"):
                busy.append(path)
        except (OSError, ValueError):
            pass
    return busy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bundle", required=True, help="path to OKF v0.2 bundle root")
    parser.add_argument(
        "--keep-latest",
        type=int,
        default=1,
        help="minimum newest snapshots to keep stable per chain (periodic chains keep their configured window)",
    )
    parser.add_argument("--apply", action="store_true", help="write deprecation changes to disk (default: dry-run)")
    parser.add_argument("--commit", action="store_true", help="commit changes to the bundle git repository")
    parser.add_argument("--push", action="store_true", help="push after committing (requires --commit)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="print JSON output")
    args = parser.parse_args(argv)

    bundle = Path(args.bundle).expanduser().resolve()
    plan = find_superseded(bundle, keep_latest=max(1, args.keep_latest))

    if args.apply and plan:
        if args.commit:
            busy = _active_jobs(bundle)
            if busy:
                print(f"ABORT: active writer jobs present: {busy}", file=sys.stderr)
                return 3
            dirty = subprocess.run(["git", "-C", str(bundle), "status", "--porcelain"],
                                   capture_output=True, text=True, check=True).stdout.strip()
            if dirty:
                print(f"ABORT: bundle working tree is dirty:\n{dirty}", file=sys.stderr)
                return 3
        for item in plan:
            target = bundle / item["path"]
            updated = deprecate_text(target.read_text(encoding="utf-8"), item["superseded_by"])
            target.write_text(updated, encoding="utf-8")
        if args.commit:
            paths = [item["path"] for item in plan]
            subprocess.run(["git", "-C", str(bundle), "add", "--", *paths], check=True)
            msg = f"chore(hygiene): deprecate {len(plan)} superseded readout/ops snapshots"
            subprocess.run(["git", "-C", str(bundle), "commit", "-m", msg], check=True)
            if args.push:
                subprocess.run(["git", "-C", str(bundle), "push", "origin", "HEAD"], check=True)

    summary = {
        "bundle": bundle.name,
        "mode": "apply" if args.apply else "dry_run",
        "retired": len(plan),
        "chains": len({item["chain"] for item in plan}),
        "items": plan,
    }
    if args.as_json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        verb = "Retired" if args.apply else "Would retire"
        print(f"{verb} {len(plan)} superseded snapshots across {summary['chains']} chains in {bundle.name}")
        for item in plan[:25]:
            print(f"  {item['path']} -> {item['superseded_by']}")
        if len(plan) > 25:
            print(f"  ... ({len(plan) - 25} more)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
