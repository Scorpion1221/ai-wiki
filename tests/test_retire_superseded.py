"""Tests for deterministic superseded readout & rolling ops snapshot retirement."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from aiwiki.engine.document import parse_document

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "retire_superseded.py"
SPEC = importlib.util.spec_from_file_location("retire_superseded", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def _doc(path: Path, *, status: str = "stable") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "type: Experiment\n"
        f"title: {path.stem}\n"
        "description: desc\n"
        "tags: [t]\n"
        f"status: {status}\n"
        "generated:\n"
        "  by: process:ai-wiki-maintainer\n"
        "  at: '2026-11-20T00:00:00Z'\n"
        "sources:\n"
        "- id: s1\n"
        "  resource: /sources/s1.md\n"
        "---\n"
        "# Summary\n\nBody.\n",
        encoding="utf-8",
    )


def test_retires_older_cumulative_readouts_and_rolling_ops_but_keeps_periodic_reports(tmp_path: Path) -> None:
    # Cumulative experiment readouts (with varying -Nh/-Nd durations) -> retire older 2, keep latest
    _doc(tmp_path / "experiments" / "web-lp-interactive-readout-24h-2026-11-22.md")
    _doc(tmp_path / "experiments" / "web-lp-interactive-readout-120h-2026-11-26.md")
    _doc(tmp_path / "experiments" / "web-lp-interactive-readout-269h-2026-12-01.md")
    # Rolling ops snapshot -> retire older 1, keep latest
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-09.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-23.md")
    # Periodic weekly/daily business reports -> NEVER auto-retired
    _doc(tmp_path / "references" / "solvely-product-weekly-2026-03-06.md")
    _doc(tmp_path / "references" / "solvely-product-weekly-2026-11-27.md")
    _doc(tmp_path / "references" / "ai-writing-daily-report-la-2026-11-15.md")
    _doc(tmp_path / "references" / "ai-writing-daily-report-la-2026-11-29.md")
    # Already deprecated -> skipped
    _doc(tmp_path / "experiments" / "web-lp-interactive-readout-12h-2026-11-21.md", status="deprecated")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/web-lp-interactive-readout-24h-2026-11-22.md",
         "experiments/web-lp-interactive-readout-269h-2026-12-01.md"),
        ("experiments/web-lp-interactive-readout-120h-2026-11-26.md",
         "experiments/web-lp-interactive-readout-269h-2026-12-01.md"),
        ("references/daily-model-patrol-2026-11-09.md",
         "references/daily-model-patrol-2026-11-23.md"),
    ]

    assert MOD.main(["--bundle", str(tmp_path), "--apply"]) == 0
    fm = parse_document((tmp_path / "experiments" / "web-lp-interactive-readout-24h-2026-11-22.md")
                        .read_text(encoding="utf-8")).frontmatter
    assert fm["status"] == "deprecated"
    assert fm["superseded_by"] == "experiments/web-lp-interactive-readout-269h-2026-12-01.md"
    # Latest stays stable; periodic reports stay stable; second run is an idempotent no-op.
    assert parse_document((tmp_path / "experiments" / "web-lp-interactive-readout-269h-2026-12-01.md")
                          .read_text(encoding="utf-8")).frontmatter["status"] == "stable"
    assert parse_document((tmp_path / "references" / "solvely-product-weekly-2026-03-06.md")
                          .read_text(encoding="utf-8")).frontmatter["status"] == "stable"
    assert MOD.find_superseded(tmp_path) == []
