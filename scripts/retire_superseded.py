#!/usr/bin/env python3
"""Deterministically deprecate older intermediate snapshots in cumulative readout and rolling ops chains.

Runs with stdlib only (no LLM). Scans a bundle's ``experiments/``, ``references/``, and ``risks/``
for exact dated chains of:
  1. Cumulative experiment readouts (``experiments/*-readout-*-YYYY-MM-DD.md``), and
  2. Rolling operational status/manifest snapshots (``daily-model-patrol``,
     ``solvely-test-release-sync``, ``web-production-deploy-manifest``,
     ``solver-gemini-proxy-daily``).

When a chain has two or more ``status: stable`` concepts on different dates, every older snapshot
is marked ``status: deprecated`` with ``superseded_by: <latest>`` so current-fact search stays
focused on the latest reading while keeping full historical recall (at the deprecated ranking tier).

Usage:
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki            # dry-run
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki --apply    # edit files
    python3 scripts/retire_superseded.py --bundle /home/admin/solvely-wiki --apply --commit --push
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

DATE_RE = re.compile(r"^(.*?)-(20\d{2}-\d{2}-\d{2})$")
FM_RE = re.compile(r"^---\n(.*?)\n---\n", re.S)
STATUS_RE = re.compile(r"^(status:\s*)(\S+)(.*)$", re.M)
SUPERSEDED_RE = re.compile(r"^superseded_by:.*$", re.M)
ROLLING_OPS_BASES = frozenset({
    "daily-model-patrol",
    "solvely-test-release-sync",
    "web-production-deploy-manifest",
    "solver-gemini-proxy-daily",
})


def chain_key(directory: str, stem: str) -> tuple[str, str, str] | None:
    """Return ``(directory, normalized_base, YYYY-MM-DD)`` if ``stem`` belongs to a retirable chain."""
    match = DATE_RE.match(stem)
    if not match:
        return None
    base, stamped = match.group(1), match.group(2)
    base_norm = re.sub(r"-waio-\d+$", "", base)
    base_norm = re.sub(r"-\d+[hd]$", "", base_norm)
    is_exp_readout = directory == "experiments" and "readout" in base_norm
    is_rolling_ops = base_norm in ROLLING_OPS_BASES
    if is_exp_readout or is_rolling_ops:
        return directory, base_norm, stamped
    return None


def _frontmatter_status(text: str) -> str | None:
    fm = FM_RE.match(text)
    if not fm:
        return None
    match = STATUS_RE.search(fm.group(1))
    return match.group(2).strip("'\"") if match else None


def find_superseded(bundle: Path, *, keep_latest: int = 1) -> list[dict[str, str]]:
    """Find ``status: stable`` concepts superseded by a newer ``stable`` concept in the same chain."""
    chains: dict[tuple[str, str], list[tuple[str, str]]] = defaultdict(list)
    for directory in ("experiments", "references", "risks"):
        folder = bundle / directory
        if not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.md")):
            key = chain_key(directory, path.stem)
            if key is None:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if _frontmatter_status(text) != "stable":
                continue
            chains[(key[0], key[1])].append((key[2], f"{directory}/{path.name}"))

    plan: list[dict[str, str]] = []
    for (directory, base), rows in sorted(chains.items()):
        rows.sort()
        if len(rows) <= keep_latest:
            continue
        latest_date, latest_rel = rows[-1]
        for old_date, old_rel in rows[:-keep_latest]:
            if old_date == latest_date:
                continue  # never retire same-day sibling arbitrarily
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
    parser.add_argument("--keep-latest", type=int, default=1, help="newest snapshots to keep stable per chain")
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
