"""Tests for 0.3.50 search speed, precision (subphrases, IDF coverage, evergreen priority),
zero-hop hub/superseded navigation cues, and CLI cat --toc / --section UX."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from aiwiki.cli import main as cli
from aiwiki.service import bundle as B
from aiwiki.service import vectors as V


def _write_concept(
    root: Path,
    rel: str,
    title: str,
    body: str,
    *,
    status: str = "stable",
    stale_after: str | None = "2099-01-01",
    verified: bool = True,
    superseded_by: str | None = None,
    description: str = "",
) -> Path:
    if not (root / "index.md").is_file():
        (root / "index.md").write_text('---\nokf_version: "0.2"\n---\n\n# Test bundle\n', encoding="utf-8")
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = [
        "---",
        "type: Reference",
        f"title: {json.dumps(title, ensure_ascii=False)}",
        f"description: {json.dumps(description or title, ensure_ascii=False)}",
        "tags: [test]",
        f"status: {status}",
        "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}",
        "sources:",
        "  - {id: src-1, resource: /sources/seed.md.source}",
    ]
    if verified:
        fm.append("verified: {by: process:audit, at: '2026-11-21T00:00:00Z'}")
    if stale_after is not None:
        fm.append(f"stale_after: {stale_after}")
    if superseded_by:
        fm.append(f"superseded_by: {superseded_by}")
    fm.append("---")
    path.write_text("\n".join(fm) + "\n\n" + body + "\n", encoding="utf-8")
    return path


def test_latin_cjk_boundary_and_consecutive_duplicates(tmp_path: Path) -> None:
    _write_concept(tmp_path, "analytics/ga4-events.md", "GA4事件追踪", "GA4事件记录 web web web 指标")
    _write_concept(tmp_path, "analytics/other.md", "Other", "webhook web 事件")

    hits = B.search(tmp_path, "GA4 事件", top_k=5)
    assert hits[0]["path"] == "analytics/ga4-events.md"
    assert hits[0]["match"]["phrase"] is True

    # Consecutive duplicate tokens count accurately without losing adjacent occurrences.
    assert B._term_count("web web web", "web") == 3
    assert B._term_count("webhook web", "web") == 1
    assert B._normalize_search_text("GA4事件") == "ga4 事件"


def test_compound_identifier_and_long_query_idf_coverage(tmp_path: Path) -> None:
    _write_concept(
        tmp_path,
        "playbooks/web-test-env-ga4.md",
        "Web Test Environment GA4 & PostHog Tracking",
        "Use dev-1 and _Test GA4 events in PostHog test environment for Writing tracking collection.",
    )
    _write_concept(
        tmp_path,
        "risks/generic-writing-ga4-2026-11-10.md",
        "Writing GA4 QA Notes",
        "Writing GA4 " * 25 + "generic notes without test environment details.",
    )
    hits = B.search(tmp_path, "dev-1 _Test GA4 PostHog Writing tracking collection", top_k=5)
    assert hits[0]["path"] == "playbooks/web-test-env-ga4.md"

    # Compound snake_case identifier subphrase rewards exact event name match.
    _write_concept(
        tmp_path,
        "analytics/paywall-resume-events.md",
        "Paywall Resume Events",
        "Exact events: Web_humanizer_paywall_resume and Web_detector_paywall_resume.",
    )
    _write_concept(
        tmp_path,
        "features/web-humanizer-overview.md",
        "Web Humanizer Overview",
        "Web humanizer paywall overview " * 15 + "resume button click.",
    )
    ev_hits = B.search(tmp_path, "Web_humanizer_paywall_resume Web_detector_paywall_resume", top_k=5)
    assert ev_hits[0]["path"] == "analytics/paywall-resume-events.md"


def test_evergreen_unspecified_beats_brand_new_dated_risk(tmp_path: Path) -> None:
    meta_evergreen = {
        "status": "stable",
        "freshness": "unspecified",
        "trust": "machine-confirmed",
        "verification_current": True,
        "generated_at": "2026-10-01T00:00:00Z",
    }
    meta_dated_fresh = {
        "status": "stable",
        "freshness": "fresh",
        "trust": "machine-confirmed",
        "verification_current": True,
        "generated_at": "2026-11-30T00:00:00Z",
    }
    m_ever = B._quality_multiplier("analytics/ga4-aio-events.md", meta_evergreen, today=date(2026, 12, 1))
    m_risk = B._quality_multiplier("risks/aio-minor-gap-2026-11-30.md", meta_dated_fresh, today=date(2026, 12, 1))
    m_range = B._quality_multiplier(
        "metrics/whiteboard-breakdown-2026-11-17-to-18.md", meta_dated_fresh, today=date(2026, 12, 1)
    )
    m_hub = B._quality_multiplier("hubs/data-contracts-bq-hub.md", meta_dated_fresh, today=date(2026, 12, 1))
    assert m_hub > m_ever > m_risk > m_range


def test_search_attaches_hub_and_superseded_by_and_cli_renders_context(tmp_path: Path, monkeypatch, capsys) -> None:
    _write_concept(
        tmp_path,
        "hubs/payments-hub.md",
        "Payments Hub",
        "See [Checkout](../features/checkout.md) for current design.",
    )
    _write_concept(
        tmp_path,
        "features/checkout.md",
        "Checkout Flow",
        "Stripe checkout webhook handling contract.",
        description="Canonical checkout contract",
    )
    _write_concept(
        tmp_path,
        "features/old-checkout-2026-10.md",
        "Old Checkout Flow",
        "Stripe checkout webhook handling legacy.",
        status="deprecated",
        superseded_by="features/checkout.md",
    )

    hits = B.search(tmp_path, "Stripe checkout webhook", top_k=5)
    by_path = {h["path"]: h for h in hits}
    assert by_path["features/checkout.md"]["hub"] == "hubs/payments-hub.md"
    assert by_path["features/old-checkout-2026-10.md"]["superseded_by"] == "features/checkout.md"

    # CLI default TOON output includes context with hub / superseded_by cues
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"results": hits, "total": len(hits)})
    assert cli.main(["search", "Stripe checkout webhook"]) == 0
    out = capsys.readouterr().out
    assert "context" in out
    assert "[hub: hubs/payments-hub.md]" in out
    assert "[superseded_by: features/checkout.md]" in out


def test_cli_cat_toc_and_section(monkeypatch, capsys) -> None:
    sample_md = (
        "---\n"
        "title: Sample Doc\n"
        "status: stable\n"
        "---\n\n"
        "# Sample Doc\n\n"
        "Intro text.\n\n"
        "## Overview\n\n"
        "Overview details here.\n\n"
        "```markdown\n"
        "## Not A Real Heading\n"
        "```\n\n"
        "## SQL Contract\n\n"
        "SELECT 1;\n\n"
        "### Edge Cases\n\n"
        "Null handling.\n\n"
        "## Changelog\n\n"
        "2026-12-01 updated.\n"
    )
    doc_resp = {
        "path": "metrics/sample.md",
        "content": sample_md,
        "metadata": {
            "status": "stable",
            "trust": "machine-confirmed",
            "freshness": "fresh",
            "verification_current": True,
            "verified_at": "2026-12-01T00:00:00Z",
            "stale_on": "2027-01-01",
        },
    }
    monkeypatch.setattr(cli, "_api", lambda route, **kw: doc_resp)

    # --toc TOON
    assert cli.main(["cat", "metrics/sample.md", "--toc"]) == 0
    out = capsys.readouterr().out
    assert "SQL Contract" in out
    assert "Edge Cases" in out
    assert "Not A Real Heading" not in out

    # --toc JSON
    assert cli.main(["cat", "metrics/sample.md", "--toc", "--json"]) == 0
    toc_json = json.loads(capsys.readouterr().out)
    assert [s["heading"] for s in toc_json["sections"]] == [
        "Sample Doc", "Overview", "SQL Contract", "Edge Cases", "Changelog",
    ]

    # --section returns matched section + subsections up to next sibling heading, with OKF banner
    assert cli.main(["cat", "metrics/sample.md", "--section", "sql"]) == 0
    sec_out = capsys.readouterr().out
    assert "status=stable" in sec_out and "section=SQL Contract" in sec_out
    assert "SELECT 1;" in sec_out and "Null handling." in sec_out
    assert "2026-12-01 updated." not in sec_out

    # --section missing heading exits 1 with available headings
    assert cli.main(["cat", "metrics/sample.md", "--section", "nonexistent"]) == 1
    err_out = capsys.readouterr().out
    assert "not found" in err_out and "SQL Contract" in err_out


def test_vectors_query_input_normalizes_whitespace() -> None:
    assert V.query_input("  GA4   events \n ") == V.query_input("GA4 events")
