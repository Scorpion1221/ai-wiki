"""Tests for deterministic superseded readout, rolling ops, and periodic report retirement."""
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
    # Periodic weekly/daily business reports within retention window (4 weekly / 7 daily) -> stay stable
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
    # Latest stays stable; periodic reports within window stay stable; second run is an idempotent no-op.
    assert parse_document((tmp_path / "experiments" / "web-lp-interactive-readout-269h-2026-12-01.md")
                          .read_text(encoding="utf-8")).frontmatter["status"] == "stable"
    assert parse_document((tmp_path / "references" / "solvely-product-weekly-2026-03-06.md")
                          .read_text(encoding="utf-8")).frontmatter["status"] == "stable"
    assert MOD.find_superseded(tmp_path) == []


def test_metrics_dir_and_expanded_a_class_rolling_ops_chains(tmp_path: Path) -> None:
    # 1. experiments/web-non-writing-experiments-patrol-*
    _doc(tmp_path / "experiments" / "web-non-writing-experiments-patrol-2026-12-01.md")
    _doc(tmp_path / "experiments" / "web-non-writing-experiments-patrol-2026-12-08.md")
    # 2. references/exam-prep-sat-act-sem-daily-*
    _doc(tmp_path / "references" / "exam-prep-sat-act-sem-daily-2026-11-22.md")
    _doc(tmp_path / "references" / "exam-prep-sat-act-sem-daily-2026-12-07.md")
    # 3. metrics/android-google-play-daily-paid-and-trials-14d-waio-5192-*
    _doc(tmp_path / "metrics" / "android-google-play-daily-paid-and-trials-14d-waio-5192-2026-11-30.md")
    _doc(tmp_path / "metrics" / "android-google-play-daily-paid-and-trials-14d-waio-5192-2026-12-08.md")
    # 4. references/ios-cpa-dashboard-daily-*
    _doc(tmp_path / "references" / "ios-cpa-dashboard-daily-2026-11-30.md")
    _doc(tmp_path / "references" / "ios-cpa-dashboard-daily-2026-12-07.md")
    # 5. references/ai-writing-models-dataset-lineage-map-* (including 7-char commit SHA)
    _doc(tmp_path / "references" / "ai-writing-models-dataset-lineage-map-2026-11-28.md")
    _doc(tmp_path / "references" / "ai-writing-models-dataset-lineage-map-2026-12-03.md")
    _doc(tmp_path / "references" / "ai-writing-models-dataset-lineage-map-28c3f2d-2026-12-07.md")
    # Guard: a 7-letter all-alpha word (no digit) must NOT be stripped as a commit SHA
    _doc(tmp_path / "references" / "ai-writing-models-dataset-lineage-map-deafbed-2026-12-09.md")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/web-non-writing-experiments-patrol-2026-12-01.md",
         "experiments/web-non-writing-experiments-patrol-2026-12-08.md"),
        ("metrics/android-google-play-daily-paid-and-trials-14d-waio-5192-2026-11-30.md",
         "metrics/android-google-play-daily-paid-and-trials-14d-waio-5192-2026-12-08.md"),
        ("references/ai-writing-models-dataset-lineage-map-2026-11-28.md",
         "references/ai-writing-models-dataset-lineage-map-28c3f2d-2026-12-07.md"),
        ("references/ai-writing-models-dataset-lineage-map-2026-12-03.md",
         "references/ai-writing-models-dataset-lineage-map-28c3f2d-2026-12-07.md"),
        ("references/exam-prep-sat-act-sem-daily-2026-11-22.md",
         "references/exam-prep-sat-act-sem-daily-2026-12-07.md"),
        ("references/ios-cpa-dashboard-daily-2026-11-30.md",
         "references/ios-cpa-dashboard-daily-2026-12-07.md"),
    ]


def test_periodic_report_retention_windows_and_floor_semantics(tmp_path: Path) -> None:
    # Weekly report: keep_latest=4 (6 files -> retire oldest 2)
    for d in ("2026-10-30", "2026-11-06", "2026-11-13", "2026-11-20", "2026-11-27", "2026-12-04"):
        _doc(tmp_path / "references" / f"solvely-product-weekly-{d}.md")
    # Daily report chains: keep_latest=7 (9 files -> retire oldest 2; 8 files -> retire oldest 1)
    for day in range(1, 10):
        _doc(tmp_path / "references" / f"ai-writing-daily-report-la-2026-12-0{day}.md")
    for day in range(1, 9):
        _doc(tmp_path / "references" / f"web-sem-solver-aio-daily-2026-11-1{day}.md")
    for day in range(1, 10):
        _doc(tmp_path / "metrics" / f"sem-next-day-vs-7day-reading-2026-11-1{day}-cohort.md")
    # Non-cohort sibling must NOT join the -cohort chain
    _doc(tmp_path / "metrics" / "sem-next-day-vs-7day-reading-2026-11-29.md")
    for day in range(1, 9):
        _doc(tmp_path / "references" / f"ios-meta-feed-ads-daily-2026-11-1{day}.md")
    # Unconfigured periodic report chain -> NEVER retired
    for day in range(1, 10):
        _doc(tmp_path / "references" / f"other-periodic-digest-2026-11-1{day}.md")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("metrics/sem-next-day-vs-7day-reading-2026-11-11-cohort.md",
         "metrics/sem-next-day-vs-7day-reading-2026-11-19-cohort.md"),
        ("metrics/sem-next-day-vs-7day-reading-2026-11-12-cohort.md",
         "metrics/sem-next-day-vs-7day-reading-2026-11-19-cohort.md"),
        ("references/ai-writing-daily-report-la-2026-12-01.md",
         "references/ai-writing-daily-report-la-2026-12-09.md"),
        ("references/ai-writing-daily-report-la-2026-12-02.md",
         "references/ai-writing-daily-report-la-2026-12-09.md"),
        ("references/ios-meta-feed-ads-daily-2026-11-11.md",
         "references/ios-meta-feed-ads-daily-2026-11-18.md"),
        ("references/solvely-product-weekly-2026-10-30.md",
         "references/solvely-product-weekly-2026-12-04.md"),
        ("references/solvely-product-weekly-2026-11-06.md",
         "references/solvely-product-weekly-2026-12-04.md"),
        ("references/web-sem-solver-aio-daily-2026-11-11.md",
         "references/web-sem-solver-aio-daily-2026-11-18.md"),
    ]

    # Explicit keep_latest=0/1 never shrinks periodic retention below configured window
    assert MOD.find_superseded(tmp_path, keep_latest=0) == plan
    assert MOD.find_superseded(tmp_path, keep_latest=1) == plan
    # Explicit keep_latest=5 expands weekly retention to 5 while keeping daily floor at 7
    plan_k5 = MOD.find_superseded(tmp_path, keep_latest=5)
    weekly_retired = [p["path"] for p in plan_k5 if p["chain"] == "references/solvely-product-weekly"]
    daily_retired = [p["path"] for p in plan_k5 if p["chain"] == "references/ai-writing-daily-report-la"]
    assert weekly_retired == ["references/solvely-product-weekly-2026-10-30.md"]
    assert len(daily_retired) == 2


def test_cutoff_boundary_same_day_tie_not_retired(tmp_path: Path) -> None:
    # Weekly keep_latest=4 with 6 files where rows[-4] and rows[-5] share end date 2026-11-13
    for stem in (
        "solvely-product-weekly-2026-11-06",
        "solvely-product-weekly-2026-11-10-to-13",
        "solvely-product-weekly-2026-11-13",
        "solvely-product-weekly-2026-11-20",
        "solvely-product-weekly-2026-11-27",
        "solvely-product-weekly-2026-12-04",
    ):
        _doc(tmp_path / "references" / f"{stem}.md")

    plan = MOD.find_superseded(tmp_path)
    # Only 2026-11-06 (< cutoff 2026-11-13) is retired; neither 2026-11-13 sibling is arbitrarily retired.
    assert [p["path"] for p in plan] == ["references/solvely-product-weekly-2026-11-06.md"]


def test_date_ranges_resolution_and_validation(tmp_path: Path) -> None:
    # -to-DD range superseded by newer single-day snapshot
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-18-to-20.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-23.md")
    # -to-MM-DD range across month boundary
    _doc(tmp_path / "references" / "solvely-test-release-sync-2026-11-28-to-12-02.md")
    _doc(tmp_path / "references" / "solvely-test-release-sync-2026-12-07.md")
    # Cross-year -to-MM-DD rollover: 2026-12-28-to-01-03 ends 2027-01-03 > 2026-12-30
    _doc(tmp_path / "references" / "web-production-deploy-manifest-2026-12-30.md")
    _doc(tmp_path / "references" / "web-production-deploy-manifest-2026-12-28-to-01-03.md")
    # Same end-date tie: 2026-11-18-to-20 vs 2026-11-20 -> neither retired
    _doc(tmp_path / "risks" / "solver-gemini-proxy-daily-2026-11-18-to-20.md")
    _doc(tmp_path / "risks" / "solver-gemini-proxy-daily-2026-11-20.md")
    # Invalid / inverted dates must be ignored
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-31.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-20-to-18.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-20-to-2026-11-18.md")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"], p["date"], p["latest_date"]) for p in plan] == [
        ("references/daily-model-patrol-2026-11-18-to-20.md",
         "references/daily-model-patrol-2026-11-23.md",
         "2026-11-20", "2026-11-23"),
        ("references/solvely-test-release-sync-2026-11-28-to-12-02.md",
         "references/solvely-test-release-sync-2026-12-07.md",
         "2026-12-02", "2026-12-07"),
        ("references/web-production-deploy-manifest-2026-12-30.md",
         "references/web-production-deploy-manifest-2026-12-28-to-01-03.md",
         "2026-12-30", "2027-01-03"),
    ]
    assert MOD.chain_key("references", "daily-model-patrol-2026-11-31") is None
    assert MOD.chain_key("references", "daily-model-patrol-2026-11-20-to-18") is None
    assert MOD.chain_key("references", "daily-model-patrol-2026-11-20-to-11-18") is None
    assert MOD.chain_key("references", "daily-model-patrol-2026-11-20-to-10-18") is None
    assert MOD.chain_key("references", "daily-model-patrol-2026-11-20-to-2026-11-18") is None
    assert MOD.chain_key("references", "daily-model-patrol-2026-12-28-to-02-29") is None
    assert MOD.chain_key("references", "daily-model-patrol-2027-02-25-to-02-29") is None
    assert MOD.chain_key("references", "daily-model-patrol-2027-03-05-to-02-29") is None
    assert MOD.chain_key("references", "daily-model-patrol-2027-10-31-to-02-29") is None
    assert MOD.chain_key("references", "daily-model-patrol-2027-11-01-to-02-29") == (
        "references", "daily-model-patrol", "2028-02-29"
    )
    assert MOD.chain_key("references", "daily-model-patrol-2027-12-28-to-02-29") == (
        "references", "daily-model-patrol", "2028-02-29"
    )
    assert MOD.chain_key("references", "daily-model-patrol-2026-12-28-to-2027-01-03") == (
        "references", "daily-model-patrol", "2027-01-03"
    )


def test_readout_pre_post_durations_and_same_day_comparison(tmp_path: Path) -> None:
    # Pre-readout duration matches post-readout duration in same chain
    _doc(tmp_path / "experiments" / "web-whiteboard-topic-45h-readout-2026-11-11.md")
    _doc(tmp_path / "experiments" / "web-whiteboard-topic-readout-410h-2026-11-27.md")
    # Same-day readout: 20h supersedes 12h, and 0h is handled as an explicit duration (not None)
    _doc(tmp_path / "experiments" / "humanizer-en-writehuman-v21-v5-readout-12h-2026-11-25.md")
    _doc(tmp_path / "experiments" / "humanizer-en-writehuman-v21-v5-readout-20h-2026-11-25.md")
    _doc(tmp_path / "experiments" / "zero-hour-exp-readout-0h-2026-12-03.md")
    _doc(tmp_path / "experiments" / "zero-hour-exp-readout-12h-2026-12-03.md")
    # Same-day mixed unit: 1d (24h) supersedes 12h, but 24h vs 1d ties (neither retired)
    _doc(tmp_path / "experiments" / "mixed-unit-exp-readout-12h-2026-12-01.md")
    _doc(tmp_path / "experiments" / "mixed-unit-exp-readout-1d-2026-12-01.md")
    _doc(tmp_path / "experiments" / "tied-unit-exp-readout-24h-2026-12-01.md")
    _doc(tmp_path / "experiments" / "tied-unit-exp-readout-1d-2026-12-01.md")
    # Same-day missing duration: 12h retires to 20h, while durationless sibling stays stable
    _doc(tmp_path / "experiments" / "partial-dur-exp-readout-2026-12-02.md")
    _doc(tmp_path / "experiments" / "partial-dur-exp-readout-12h-2026-12-02.md")
    _doc(tmp_path / "experiments" / "partial-dur-exp-readout-20h-2026-12-02.md")
    # Pre-readout with -waio- suffix
    _doc(tmp_path / "experiments" / "foo-exp-24h-readout-waio-1234-2026-12-01.md")
    _doc(tmp_path / "experiments" / "foo-exp-readout-72h-waio-1234-2026-12-03.md")
    # Negative guards: non-adjacent tokens (-3d-model-, -7d-cancel, -24h-pay-rate-, fractional -2-2d) must NOT collide
    _doc(tmp_path / "experiments" / "web-wt-3d-model-readout-2026-12-01.md")
    _doc(tmp_path / "experiments" / "web-wt-model-readout-2026-12-05.md")
    _doc(tmp_path / "experiments" / "detector-readout-7d-cancel-2026-12-01.md")
    _doc(tmp_path / "experiments" / "detector-readout-2026-12-05.md")
    _doc(tmp_path / "experiments" / "ios-24h-pay-rate-readout-2026-12-01.md")
    _doc(tmp_path / "experiments" / "ios-pay-rate-readout-2026-12-05.md")
    _doc(tmp_path / "experiments" / "web-checkout-readout-2-2d-2026-11-16.md")
    _doc(tmp_path / "experiments" / "web-checkout-readout-24d-2026-12-08.md")
    _doc(tmp_path / "experiments" / "web-checkout-2-2d-readout-2026-11-16.md")
    _doc(tmp_path / "experiments" / "web-checkout-2-5d-readout-2026-11-16.md")
    _doc(tmp_path / "experiments" / "web-checkout-2-readout-2026-11-20.md")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/foo-exp-24h-readout-waio-1234-2026-12-01.md",
         "experiments/foo-exp-readout-72h-waio-1234-2026-12-03.md"),
        ("experiments/humanizer-en-writehuman-v21-v5-readout-12h-2026-11-25.md",
         "experiments/humanizer-en-writehuman-v21-v5-readout-20h-2026-11-25.md"),
        ("experiments/mixed-unit-exp-readout-12h-2026-12-01.md",
         "experiments/mixed-unit-exp-readout-1d-2026-12-01.md"),
        ("experiments/partial-dur-exp-readout-12h-2026-12-02.md",
         "experiments/partial-dur-exp-readout-20h-2026-12-02.md"),
        ("experiments/web-whiteboard-topic-45h-readout-2026-11-11.md",
         "experiments/web-whiteboard-topic-readout-410h-2026-11-27.md"),
        ("experiments/zero-hour-exp-readout-0h-2026-12-03.md",
         "experiments/zero-hour-exp-readout-12h-2026-12-03.md"),
    ]


def test_chain_key_backwards_compatible_three_tuple() -> None:
    assert MOD.chain_key("metrics", "android-google-play-daily-paid-and-trials-14d-waio-5192-2026-12-08") == (
        "metrics", "android-google-play-daily-paid-and-trials", "2026-12-08"
    )
    assert MOD.chain_key("metrics", "sem-next-day-vs-7day-reading-2026-11-29-cohort") == (
        "metrics", "sem-next-day-vs-7day-reading-cohort", "2026-11-29"
    )
    assert MOD.chain_key("references", "solvely-product-weekly-2026-12-04") == (
        "references", "solvely-product-weekly", "2026-12-04"
    )
    assert MOD.chain_key("experiments", "web-whiteboard-topic-45h-readout-2026-11-11") == (
        "experiments", "web-whiteboard-topic-readout", "2026-11-11"
    )
    assert MOD.chain_key("references", "unconfigured-weekly-2026-12-04") is None


def test_retires_post_date_waio_and_hhmm_suffixes_safely(tmp_path: Path) -> None:
    """2026-12-12: recognize post-date -waio-N and single-day -HHMM suffixes on configured chains
    and experiments/*readout* without auto-retiring unconfigured daily reports or metrics/*readout*."""
    # 1. experiments/*readout* with post-date -waio-N -> older retired cleanly
    _doc(tmp_path / "experiments" / "foo-ab-readout-24h-2026-12-01-waio-1001.md")
    _doc(tmp_path / "experiments" / "foo-ab-readout-72h-2026-12-03-waio-1002.md")

    # 2. Periodic -cohort chain with post-date -waio-N (before or after -cohort, 9 files -> retire oldest 2)
    for idx, day in enumerate(range(1, 10), start=1):
        suffix = f"-cohort-waio-{2000 + idx}" if idx % 2 else f"-waio-{2000 + idx}-cohort"
        _doc(tmp_path / "metrics" / f"sem-next-day-vs-7day-reading-2026-11-1{day}{suffix}.md")

    # 3. Rolling ops chain with -HHMM twice-daily suffixes -> retire older 5 including same-day 1007 < 2207
    for stem in (
        "solvely-test-release-sync-2026-12-08",
        "solvely-test-release-sync-2026-12-08-2207",
        "solvely-test-release-sync-2026-12-09-1007",
        "solvely-test-release-sync-2026-12-09-2207",
        "solvely-test-release-sync-2026-12-10-1007",
        "solvely-test-release-sync-2026-12-10-2207",
    ):
        _doc(tmp_path / "references" / f"{stem}.md")

    # 4. Same-day tie between timestamp-less and -HHMM at cutoff -> do NOT arbitrarily retire
    _doc(tmp_path / "references" / "daily-model-patrol-2026-12-10.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-12-10-2207.md")

    # 5. Unconfigured post-date -waio-N daily handoffs and metrics/*readout* daily reports -> NEVER retired
    for idx, day in enumerate(range(7, 11), start=1):
        _doc(tmp_path / "references" / f"web-ads-daily-spend-handoff-report-day-2026-12-{day:02d}-waio-{6950 + idx}.md")
    for day in (4, 6, 7, 8, 9, 10):
        _doc(tmp_path / "metrics" / f"meta-ios-012-auto-campaigns-readout-2026-12-{day:02d}.md")

    # 6. Invalid -HHMM values must be rejected
    assert MOD.chain_key("references", "solvely-test-release-sync-2026-12-10-2400") is None
    assert MOD.chain_key("references", "solvely-test-release-sync-2026-12-10-1260") is None
    assert MOD.chain_key("references", "solvely-test-release-sync-2026-12-10-2207") == (
        "references", "solvely-test-release-sync", "2026-12-10"
    )
    assert MOD.chain_key("experiments", "foo-ab-readout-24h-2026-12-01-waio-1001") == (
        "experiments", "foo-ab-readout", "2026-12-01"
    )

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/foo-ab-readout-24h-2026-12-01-waio-1001.md",
         "experiments/foo-ab-readout-72h-2026-12-03-waio-1002.md"),
        ("metrics/sem-next-day-vs-7day-reading-2026-11-11-cohort-waio-2001.md",
         "metrics/sem-next-day-vs-7day-reading-2026-11-19-cohort-waio-2009.md"),
        ("metrics/sem-next-day-vs-7day-reading-2026-11-12-waio-2002-cohort.md",
         "metrics/sem-next-day-vs-7day-reading-2026-11-19-cohort-waio-2009.md"),
        ("references/solvely-test-release-sync-2026-12-08.md",
         "references/solvely-test-release-sync-2026-12-10-2207.md"),
        ("references/solvely-test-release-sync-2026-12-08-2207.md",
         "references/solvely-test-release-sync-2026-12-10-2207.md"),
        ("references/solvely-test-release-sync-2026-12-09-1007.md",
         "references/solvely-test-release-sync-2026-12-10-2207.md"),
        ("references/solvely-test-release-sync-2026-12-09-2207.md",
         "references/solvely-test-release-sync-2026-12-10-2207.md"),
        ("references/solvely-test-release-sync-2026-12-10-1007.md",
         "references/solvely-test-release-sync-2026-12-10-2207.md"),
    ]


def test_same_day_readout_duration_and_hhmm_tie_precedence(tmp_path: Path) -> None:
    """Duration wins over -HHMM on same-day readouts; equal durations break ties by -HHMM
    (including midnight 0000 > timestamp-less None); missing duration vs explicit duration is never retired."""
    # Equal duration (24h): 0000 < 1700 -> retire 0000
    _doc(tmp_path / "experiments" / "eq-dur-readout-24h-2026-12-01-0000.md")
    _doc(tmp_path / "experiments" / "eq-dur-readout-24h-2026-12-01-1700.md")
    # Midnight 0000 (time_minutes=0) ranks strictly after timestamp-less (None=-1) as superseded_by target
    _doc(tmp_path / "references" / "daily-model-patrol-2026-11-30.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-12-01.md")
    _doc(tmp_path / "references" / "daily-model-patrol-2026-12-01-0000.md")
    # Higher duration beats later clock time: 12h@2200 retires to 24h@1700
    _doc(tmp_path / "experiments" / "dur-wins-readout-12h-2026-12-01-2200.md")
    _doc(tmp_path / "experiments" / "dur-wins-readout-24h-2026-12-01-1700.md")
    # Missing duration vs explicit duration on same day: neither retired even with -HHMM
    _doc(tmp_path / "experiments" / "mixed-none-readout-2026-12-01-0900.md")
    _doc(tmp_path / "experiments" / "mixed-none-readout-24h-2026-12-01-1700.md")

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/dur-wins-readout-12h-2026-12-01-2200.md",
         "experiments/dur-wins-readout-24h-2026-12-01-1700.md"),
        ("experiments/eq-dur-readout-24h-2026-12-01-0000.md",
         "experiments/eq-dur-readout-24h-2026-12-01-1700.md"),
        ("references/daily-model-patrol-2026-11-30.md",
         "references/daily-model-patrol-2026-12-01-0000.md"),
    ]


def test_retires_dayn_first_day_readouts_and_new_a_class_rolling_chains(tmp_path: Path) -> None:
    """2026-12-15 (0.3.70): normalize -dayN and -first-day in experiments/*readout* (pre- and
    post-readout), compare dayN as N*24h on same-day readouts while keeping first-day conservative
    (duration_hours=None), guard range prefixes like -day2-day3-readout, and add the two new
    A-class rolling chains."""
    # 1. Pre-readout -first-day and -dayN chain (whiteboard-tutor-review-invite-ab)
    for stem in (
        "whiteboard-tutor-review-invite-ab-first-day-readout-2026-12-02",
        "whiteboard-tutor-review-invite-ab-day3-readout-2026-12-04",
        "whiteboard-tutor-review-invite-ab-day13-readout-2026-12-14",
    ):
        _doc(tmp_path / "experiments" / f"{stem}.md")

    # 2. Pre-readout -dayN with -waio-N and mixed -17h + -day3 + -day4
    _doc(tmp_path / "experiments" / "ios-weekly-price-test-17h-readout-waio-7078-2026-12-11.md")
    _doc(tmp_path / "experiments" / "ios-weekly-price-test-day3-readout-waio-7436-2026-12-13.md")
    _doc(tmp_path / "experiments" / "ios-weekly-price-test-day4-readout-waio-7436-2026-12-14.md")
    # Distinct topical and non-adjacent siblings stay untouched
    _doc(tmp_path / "experiments" / "ios-weekly-price-test-day2-readout-us-t1-repricing-waio-7436-2026-12-12.md")
    _doc(tmp_path / "experiments" / "ios-weekly-price-test-day3-evening-readout-waio-7436-2026-12-13.md")

    # 3. Post-readout -dayN chain (plugin-autogrammar)
    for day in (4, 5, 6, 7):
        _doc(tmp_path / "experiments" / f"plugin-autogrammar-readout-day{day}-2026-11-2{day}.md")

    # 4. Numeric model/campaign ID before -dayN-readout MUST still strip -dayN (not blocked by TRAILING_INT_RE)
    _doc(tmp_path / "experiments" / "meta-ios-012-day1-readout-2026-12-03.md")
    _doc(tmp_path / "experiments" / "meta-ios-012-day3-readout-2026-12-05.md")

    # 5. Same-day ordering: 12h < day1 (24h) < day2 (48h); 24h == day1 ties conservatively;
    #    first-day (None) vs 20h on the SAME day must NOT retire 20h or first-day.
    _doc(tmp_path / "experiments" / "same-day-exp-12h-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "same-day-exp-day1-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "same-day-exp-day2-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "tie-day1-24h-readout-24h-2026-12-10.md")
    _doc(tmp_path / "experiments" / "tie-day1-24h-readout-day1-2026-12-10.md")
    _doc(tmp_path / "experiments" / "first-day-same-day-first-day-readout-2026-12-08.md")
    _doc(tmp_path / "experiments" / "first-day-same-day-20h-readout-2026-12-08.md")
    # Post-readout -first-day on older date retires cleanly to later date
    _doc(tmp_path / "experiments" / "post-first-day-exp-readout-first-day-2026-12-01.md")
    _doc(tmp_path / "experiments" / "post-first-day-exp-readout-day3-2026-12-03.md")

    # 6. Negative guards: -to- ranges (-day1-to-day3, -12h-to-24h, -24h-to-day2, -1d-to-day3,
    #    -day1-to-48h), cross-unit (-day2-48h), and non-adjacent tokens must NEVER collapse.
    #    Ascending -dayN-dayM ranges (-day2-day3) now normalize cleanly (covered below and in
    #    test_retires_day_range_readouts_and_production_patrol_chains).
    _doc(tmp_path / "experiments" / "humanizer-en-flywheel-v2-day2-day3-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "humanizer-en-flywheel-v2-day2-readout-2026-12-08.md")
    _doc(tmp_path / "experiments" / "range-to-exp-day1-to-day3-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "range-to-exp-day1-to-readout-2026-12-08.md")
    _doc(tmp_path / "experiments" / "range-hd-exp-12h-to-24h-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "range-hd-exp-12h-to-48h-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "cross-unit-a-24h-to-day2-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "cross-unit-a-24h-to-day5-readout-2026-12-12.md")
    _doc(tmp_path / "experiments" / "cross-unit-b-1d-to-day3-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "cross-unit-b-1d-to-day5-readout-2026-12-11.md")
    _doc(tmp_path / "experiments" / "cross-unit-c-day1-to-48h-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "cross-unit-c-day1-to-72h-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "cross-unit-d-day2-48h-readout-2026-12-09.md")
    _doc(tmp_path / "experiments" / "cross-unit-d-day2-72h-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "tutor-3d-first-day-usage-readout-2026-12-01.md")
    _doc(tmp_path / "experiments" / "tutor-3d-usage-readout-2026-12-05.md")
    # Non-range prefix ending in -3d (e.g. 3D model) before -24h-readout STILL strips -24h cleanly
    _doc(tmp_path / "experiments" / "tutor-3d-24h-readout-2026-12-01.md")
    _doc(tmp_path / "experiments" / "tutor-3d-72h-readout-2026-12-03.md")

    # 7. New A-class rolling chains
    _doc(tmp_path / "metrics" / "ai-writing-us-half-year-ltv-relay-check-2026-11-20.md")
    _doc(tmp_path / "metrics" / "ai-writing-us-half-year-ltv-relay-check-2026-12-04.md")
    _doc(tmp_path / "metrics" / "ai-writing-us-half-year-ltv-relay-check-2026-12-11.md")
    _doc(tmp_path / "risks" / "stripe-dispute-daily-batch-reading-2026-11-28.md")
    _doc(tmp_path / "risks" / "stripe-dispute-daily-batch-reading-2026-11-29.md")
    _doc(tmp_path / "risks" / "stripe-dispute-daily-batch-reading-2026-12-01.md")

    # 8. Unapproved B-class periodic reports remain NOT auto-retired
    for day in range(7, 12):
        _doc(tmp_path / "references" / f"web-ads-daily-spend-handoff-report-day-2026-12-{day:02d}-waio-700{day}.md")
    _doc(tmp_path / "metrics" / "meta-ios-012-auto-campaigns-first-day-readout-waio-5900-2026-12-03.md")
    for day in range(4, 13):
        _doc(tmp_path / "metrics" / f"meta-ios-012-auto-campaigns-readout-2026-12-{day:02d}.md")

    assert MOD.chain_key("experiments", "humanizer-en-flywheel-v2-day2-day3-readout-2026-12-09") == (
        "experiments", "humanizer-en-flywheel-v2-readout", "2026-12-09"
    )
    assert MOD.chain_key("experiments", "meta-ios-012-day3-readout-2026-12-05") == (
        "experiments", "meta-ios-012-readout", "2026-12-05"
    )

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/humanizer-en-flywheel-v2-day2-readout-2026-12-08.md",
         "experiments/humanizer-en-flywheel-v2-day2-day3-readout-2026-12-09.md"),
        ("experiments/ios-weekly-price-test-17h-readout-waio-7078-2026-12-11.md",
         "experiments/ios-weekly-price-test-day4-readout-waio-7436-2026-12-14.md"),
        ("experiments/ios-weekly-price-test-day3-readout-waio-7436-2026-12-13.md",
         "experiments/ios-weekly-price-test-day4-readout-waio-7436-2026-12-14.md"),
        ("experiments/meta-ios-012-day1-readout-2026-12-03.md",
         "experiments/meta-ios-012-day3-readout-2026-12-05.md"),
        ("experiments/plugin-autogrammar-readout-day4-2026-11-24.md",
         "experiments/plugin-autogrammar-readout-day7-2026-11-27.md"),
        ("experiments/plugin-autogrammar-readout-day5-2026-11-25.md",
         "experiments/plugin-autogrammar-readout-day7-2026-11-27.md"),
        ("experiments/plugin-autogrammar-readout-day6-2026-11-26.md",
         "experiments/plugin-autogrammar-readout-day7-2026-11-27.md"),
        ("experiments/post-first-day-exp-readout-first-day-2026-12-01.md",
         "experiments/post-first-day-exp-readout-day3-2026-12-03.md"),
        ("experiments/same-day-exp-12h-readout-2026-12-10.md",
         "experiments/same-day-exp-day2-readout-2026-12-10.md"),
        ("experiments/same-day-exp-day1-readout-2026-12-10.md",
         "experiments/same-day-exp-day2-readout-2026-12-10.md"),
        ("experiments/tutor-3d-24h-readout-2026-12-01.md",
         "experiments/tutor-3d-72h-readout-2026-12-03.md"),
        ("experiments/whiteboard-tutor-review-invite-ab-first-day-readout-2026-12-02.md",
         "experiments/whiteboard-tutor-review-invite-ab-day13-readout-2026-12-14.md"),
        ("experiments/whiteboard-tutor-review-invite-ab-day3-readout-2026-12-04.md",
         "experiments/whiteboard-tutor-review-invite-ab-day13-readout-2026-12-14.md"),
        ("metrics/ai-writing-us-half-year-ltv-relay-check-2026-11-20.md",
         "metrics/ai-writing-us-half-year-ltv-relay-check-2026-12-11.md"),
        ("metrics/ai-writing-us-half-year-ltv-relay-check-2026-12-04.md",
         "metrics/ai-writing-us-half-year-ltv-relay-check-2026-12-11.md"),
        ("risks/stripe-dispute-daily-batch-reading-2026-11-28.md",
         "risks/stripe-dispute-daily-batch-reading-2026-12-01.md"),
        ("risks/stripe-dispute-daily-batch-reading-2026-11-29.md",
         "risks/stripe-dispute-daily-batch-reading-2026-12-01.md"),
    ]


def test_retires_day_range_readouts_and_production_patrol_chains(tmp_path: Path) -> None:
    """2026-12-21 (0.3.82): normalize ascending -dayN-dayM ranges (end-day M*24h) and
    experiments/*-production-patrol* chains while keeping descending/triple/non-experiment guards."""
    # 1. Production patrol chain (writing-topup-v4-and-limit-retention): 4 -> 1 (retire 11h, day2, day3)
    for stem in (
        "writing-topup-v4-and-limit-retention-11h-production-patrol-waio-7268-2026-12-11",
        "writing-topup-v4-and-limit-retention-day2-production-patrol-waio-7268-2026-12-12",
        "writing-topup-v4-and-limit-retention-day3-production-patrol-waio-7268-2026-12-13",
        "writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15",
    ):
        _doc(tmp_path / "experiments" / f"{stem}.md")

    # 2. Pre-readout -dayN-dayM chain with topical suffix (detector-v84-prod-ab)
    _doc(tmp_path / "experiments" / "detector-v84-prod-ab-day4-day6-readout-fallback-guardrail-waio-7783-2026-12-16.md")
    _doc(tmp_path / "experiments" / "detector-v84-prod-ab-day8-readout-fallback-guardrail-waio-7783-2026-12-18.md")

    # 3. Post-readout and post-production-patrol -dayN-dayM
    _doc(tmp_path / "experiments" / "post-range-readout-day2-2026-12-10.md")
    _doc(tmp_path / "experiments" / "post-range-readout-day3-day4-2026-12-12.md")
    _doc(tmp_path / "experiments" / "post-patrol-production-patrol-12h-2026-12-10.md")
    _doc(tmp_path / "experiments" / "post-patrol-production-patrol-day2-day3-2026-12-12.md")

    # 4. Same-day duration ordering for -dayN-dayM: day2 (48h) < day2-day3 (72h) retires day2;
    #    day3 (72h) == day2-day3 (72h) stays untouched (conservative tie).
    _doc(tmp_path / "experiments" / "same-day-range-day2-readout-2026-12-15.md")
    _doc(tmp_path / "experiments" / "same-day-range-day2-day3-readout-2026-12-15.md")
    _doc(tmp_path / "experiments" / "same-day-tie-day3-production-patrol-2026-12-15.md")
    _doc(tmp_path / "experiments" / "same-day-tie-day2-day3-production-patrol-2026-12-15.md")
    _doc(tmp_path / "experiments" / "same-day-post-readout-day4-2026-12-15.md")
    _doc(tmp_path / "experiments" / "same-day-post-readout-day4-day5-2026-12-15.md")

    # 5. Negative guards: descending -day5-day2, triple -day1-day2-day3, -day1-to-day2-day3,
    #    substring trap reproduction-patrol, non-production-patrol exp patrols, risks/*production-patrol*,
    #    and non-readout metrics/*day0-day7* must NEVER collapse or auto-retire.
    _doc(tmp_path / "experiments" / "desc-pre-day5-day2-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "desc-pre-day3-readout-2026-12-12.md")
    _doc(tmp_path / "experiments" / "desc-post-readout-day5-day2-2026-12-10.md")
    _doc(tmp_path / "experiments" / "desc-post-readout-day3-2026-12-12.md")
    _doc(tmp_path / "experiments" / "triple-day1-day2-day3-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "triple-day1-readout-2026-12-12.md")
    _doc(tmp_path / "experiments" / "to-triple-day1-to-day2-day3-readout-2026-12-10.md")
    _doc(tmp_path / "experiments" / "to-triple-day1-to-readout-2026-12-12.md")
    _doc(tmp_path / "experiments" / "bug-reproduction-patrol-2026-12-10.md")
    _doc(tmp_path / "experiments" / "bug-reproduction-patrol-2026-12-12.md")
    _doc(tmp_path / "experiments" / "writing-cancel-retention-v2-prod-first-patrol-2026-11-21.md")
    _doc(tmp_path / "experiments" / "writing-cancel-retention-v2-prod-patrol-recheck-2026-11-23.md")
    _doc(tmp_path / "risks" / "foo-11h-production-patrol-2026-12-11.md")
    _doc(tmp_path / "risks" / "foo-day2-production-patrol-2026-12-12.md")
    _doc(tmp_path / "metrics" / "ios-new-user-orders-day0-day7-pay-rate-2026-12-10.md")
    _doc(tmp_path / "metrics" / "ios-new-user-orders-day0-day7-pay-rate-2026-12-12.md")

    assert MOD.chain_key(
        "experiments",
        "writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15",
    ) == ("experiments", "writing-topup-v4-and-limit-retention-production-patrol", "2026-12-15")
    assert MOD.chain_key(
        "experiments",
        "detector-v84-prod-ab-day4-day6-readout-fallback-guardrail-waio-7783-2026-12-16",
    ) == ("experiments", "detector-v84-prod-ab-readout-fallback-guardrail", "2026-12-16")
    assert MOD.chain_key("experiments", "desc-pre-day5-day2-readout-2026-12-10") == (
        "experiments", "desc-pre-day5-day2-readout", "2026-12-10"
    )
    assert MOD.chain_key("experiments", "desc-post-readout-day5-day2-2026-12-10") == (
        "experiments", "desc-post-readout-day5-day2", "2026-12-10"
    )
    assert MOD.chain_key("experiments", "bug-reproduction-patrol-2026-12-10") is None
    assert MOD.chain_key("risks", "foo-day2-production-patrol-2026-12-12") is None

    plan = MOD.find_superseded(tmp_path)
    assert [(p["path"], p["superseded_by"]) for p in plan] == [
        ("experiments/detector-v84-prod-ab-day4-day6-readout-fallback-guardrail-waio-7783-2026-12-16.md",
         "experiments/detector-v84-prod-ab-day8-readout-fallback-guardrail-waio-7783-2026-12-18.md"),
        ("experiments/post-patrol-production-patrol-12h-2026-12-10.md",
         "experiments/post-patrol-production-patrol-day2-day3-2026-12-12.md"),
        ("experiments/post-range-readout-day2-2026-12-10.md",
         "experiments/post-range-readout-day3-day4-2026-12-12.md"),
        ("experiments/same-day-post-readout-day4-2026-12-15.md",
         "experiments/same-day-post-readout-day4-day5-2026-12-15.md"),
        ("experiments/same-day-range-day2-readout-2026-12-15.md",
         "experiments/same-day-range-day2-day3-readout-2026-12-15.md"),
        ("experiments/writing-topup-v4-and-limit-retention-11h-production-patrol-waio-7268-2026-12-11.md",
         "experiments/writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15.md"),
        ("experiments/writing-topup-v4-and-limit-retention-day2-production-patrol-waio-7268-2026-12-12.md",
         "experiments/writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15.md"),
        ("experiments/writing-topup-v4-and-limit-retention-day3-production-patrol-waio-7268-2026-12-13.md",
         "experiments/writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15.md"),
    ]
