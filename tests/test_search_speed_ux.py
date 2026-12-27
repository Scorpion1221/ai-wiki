"""Tests for 0.3.50 search speed, precision (subphrases, IDF coverage, evergreen priority),
zero-hop hub/superseded navigation cues, and CLI cat --toc / --section UX."""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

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
    aliases: list[str] | None = None,
    tags: list[str] | None = None,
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
        f"tags: {json.dumps(tags if tags is not None else ['test'], ensure_ascii=False)}",
        f"status: {status}",
        "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}",
        "sources:",
        "  - {id: src-1, resource: /sources/seed.md.source}",
    ]
    if aliases:
        fm.append(f"aliases: {json.dumps(aliases, ensure_ascii=False)}")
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


def test_rrf_fuse_damps_active_multipliers_without_weakening_lifecycle_demotion() -> None:
    """0.3.51: on the flat RRF_K=60 curve, active stable quality spread must break ties/near-ties
    without letting a rank-5 evergreen/hub page override a rank-1 active match, while deprecated,
    stale, and draft pages keep full demotion."""
    # Rank-1 active dated unverified page (0.88) vs rank-5 fresh evergreen (1.155) and rank-4 hub (1.232)
    lexical = ["a-match.md", "b-fill1.md", "c-fill2.md", "d-hub.md", "e-evergreen.md"]
    vector = ["a-match.md", "b-fill1.md", "c-fill2.md", "d-hub.md", "e-evergreen.md"]
    ranked = V.fuse(
        lexical,
        set(),
        vector,
        "中文查询 测试",
        multipliers={
            "a-match.md": 0.88,
            "b-fill1.md": 1.00,
            "c-fill2.md": 1.00,
            "d-hub.md": 1.232,
            "e-evergreen.md": 1.155,
        },
    )
    assert ranked[0] == "a-match.md"

    # Even the lowest active stable multiplier (0.704 = unverified unspecified 90d dated) is damped
    # as active rather than falling into the inactive demotion band, so rank-1 beats rank-5 evergreen.
    ranked_min_active = V.fuse(
        ["min-active.md", "f1.md", "f2.md", "f3.md", "evergreen.md"],
        set(),
        ["min-active.md", "f1.md", "f2.md", "f3.md", "evergreen.md"],
        "中文查询",
        multipliers={"min-active.md": 0.704, "evergreen.md": 1.155},
    )
    assert ranked_min_active.index("min-active.md") < ranked_min_active.index("evergreen.md")

    # Equal RRF rank sums (1+2 vs 2+1 on CJK 1:1 weights) still break ties by active multiplier.
    tied = V.fuse(
        ["dated.md", "evergreen.md"],
        set(),
        ["evergreen.md", "dated.md"],
        "中文查询",
        multipliers={"dated.md": 0.96, "evergreen.md": 1.10},
    )
    assert tied == ["evergreen.md", "dated.md"]

    # Lifecycle demotion stays strong: deprecated (0.20), stale (0.60), and draft (0.65) at rank 1
    # still rank below an active stable page at rank 5.
    for inactive, mult in (("dep.md", 0.20), ("stale.md", 0.60), ("draft.md", 0.65)):
        demoted = V.fuse(
            [inactive, "p1.md", "p2.md", "p3.md", "active.md"],
            set(),
            [inactive, "p1.md", "p2.md", "p3.md", "active.md"],
            "中文查询",
            multipliers={inactive: mult, "active.md": 1.00},
        )
        assert demoted.index("active.md") < demoted.index(inactive)


def test_dated_slug_suffixes_and_inactive_caps() -> None:
    """0.3.51: dated filenames with trailing suffixes (-cohort, -v1, -1915) count as dated snapshots,
    directory dates do not, and draft/stale concepts never receive evergreen or hub boosts."""
    today = date(2026, 12, 2)
    meta_fresh = {
        "status": "stable",
        "freshness": "fresh",
        "trust": "machine-confirmed",
        "verification_current": True,
        "generated_at": "2026-11-30T00:00:00Z",
    }
    m_ever = B._quality_multiplier("metrics/sem-overview.md", meta_fresh, today=today)
    m_plain = B._quality_multiplier("metrics/sem-reading-2026-11-19.md", meta_fresh, today=today)
    m_cohort = B._quality_multiplier("metrics/sem-reading-2026-11-19-cohort.md", meta_fresh, today=today)
    m_range_suf = B._quality_multiplier("metrics/sem-reading-2026-11-19-to-25-cohort.md", meta_fresh, today=today)
    m_ym_suf = B._quality_multiplier("references/ads-spend-2026-11-native-utc-v2.md", meta_fresh, today=today)
    m_hhmm_suf = B._quality_multiplier("features/release-readiness-2026-11-25-1915.md", meta_fresh, today=today)
    m_dir_date = B._quality_multiplier("archive-2026-11/sem-overview.md", meta_fresh, today=today)
    m_dir_date_suf = B._quality_multiplier("archive-2026-11-notes/sem-overview.md", meta_fresh, today=today)
    m_bad_month = B._quality_multiplier("metrics/sem-reading-2026-13-01.md", meta_fresh, today=today)

    # Suffixed dated slugs match the exact same dated-snapshot recency tier, strictly below evergreen.
    assert m_cohort == m_plain < m_ever
    assert m_range_suf == m_plain < m_ever
    assert m_ym_suf < m_ever
    assert m_hhmm_suf < m_ever
    # Directory date and invalid month stay evergreen.
    assert m_dir_date == m_ever
    assert m_dir_date_suf == m_ever
    assert m_bad_month == m_ever
    # 4-digit non-day suffix after YYYY-MM falls back to day 15 rather than misparsing the first 2 digits.
    assert B._slug_date("topics/foo-2026-11-1915.md", "") == date(2026, 11, 15)
    assert B._slug_date("features/release-readiness-2026-11-25-1915.md", "") == date(2026, 11, 25)

    # Inactive concepts (deprecated / stale / draft) never get evergreen/hub boosts and stay strictly
    # below the lowest active stable concept (unverified, unspecified, 90+ days dated = 0.704).
    min_active = B._quality_multiplier(
        "risks/old-unverified-2026-08-01.md",
        {
            "status": "stable",
            "freshness": "unspecified",
            "trust": "unverified",
            "verification_current": False,
            "generated_at": "2026-08-01T00:00:00Z",
        },
        today=today,
    )
    stale_hub = B._quality_multiplier(
        "hubs/stale-hub.md",
        {
            "status": "stable",
            "freshness": "stale",
            "trust": "human-reviewed",
            "verification_current": True,
            "generated_at": "2026-01-01T00:00:00Z",
        },
        today=today,
    )
    draft_hub = B._quality_multiplier(
        "hubs/draft-hub.md",
        {
            "status": "draft",
            "freshness": "fresh",
            "trust": "unverified",
            "verification_current": False,
            "generated_at": "2026-12-01T00:00:00Z",
        },
        today=today,
    )
    stale_draft = B._quality_multiplier(
        "features/stale-draft.md",
        {
            "status": "draft",
            "freshness": "stale",
            "trust": "unverified",
            "verification_current": False,
            "generated_at": "2026-01-01T00:00:00Z",
        },
        today=today,
    )
    assert stale_hub == 0.60
    assert draft_hub == 0.65
    assert stale_draft == 0.60
    assert stale_hub < draft_hub < min_active


def test_pure_lexical_damped_active_multiplier_preserves_relevance_over_evergreen_boost(tmp_path: Path) -> None:
    """0.3.51: in pure lexical search, a noticeably stronger BM25 match on a dated unverified active
    page beats a weaker match on a fresh evergreen page, while equal matches still keep quality order."""
    # Neither doc contains the contiguous phrase "canary alpha"; dated unverified doc matches both
    # terms 3x in body while evergreen doc matches 1x (raw BM25 gap ~1.3x < raw mult ratio 1.155/0.704).
    _write_concept(
        tmp_path,
        "experiments/canary-layout-ab-2026-08-01.md",
        "Cohort A Notes",
        "canary notes and alpha checks; canary metrics with alpha signals; canary check for alpha.",
        stale_after=None,
        verified=False,
    )
    _write_concept(
        tmp_path,
        "features/writing-layout-evergreen.md",
        "Writing Overview",
        "canary overview and alpha summary with other unrelated background notes.",
        stale_after="2099-01-01",
        verified=True,
    )
    hits = B.search(tmp_path, "canary alpha", top_k=5)
    assert hits[0]["path"] == "experiments/canary-layout-ab-2026-08-01.md"


def test_hybrid_search_avoids_double_multiplication_and_keeps_fallback_parity(tmp_path: Path, monkeypatch) -> None:
    """0.3.51: hybrid search does not double-multiply active concepts across lexical ranking and RRF,
    and falls back to exact pure-lexical parity when vector ranking is unavailable."""
    # Concept A (dated unverified, raw mult ~0.704) has slightly stronger raw BM25 than Concept B
    # (fresh evergreen, raw mult 1.155) on a non-phrase query. On 0.3.50, lexical scaling flips B
    # ahead of A before fuse() AND fuse() multiplies B again.
    _write_concept(
        tmp_path,
        "experiments/quota-guard-2026-08-01.md",
        "Rollout A",
        "quota notes with threshold checks; quota details for threshold limits; quota policy.",
        stale_after=None,
        verified=False,
    )
    _write_concept(
        tmp_path,
        "features/quota-guard-overview.md",
        "General Overview",
        "quota notes and threshold summary in general documentation.",
        stale_after="2099-01-01",
        verified=True,
    )
    _write_concept(
        tmp_path,
        "risks/quota-guard-deprecated.md",
        "Old Rollout",
        "quota notice and threshold notice; quota rule and threshold rule deprecated.",
        status="deprecated",
        stale_after="2099-01-01",
        verified=True,
    )

    for i in (1, 2, 3):
        _write_concept(tmp_path, f"other/filler-{i}.md", f"Filler {i}", f"Unrelated filler note {i}.")

    class _FakeIndex:
        pending = False
        owners = ["experiments/quota-guard-2026-08-01.md"]

    class _FakeStore:
        def __init__(self) -> None:
            self.fail = False

        def ensure(self, snapshot, inputs, restart=True):
            return _FakeIndex()

        def retry(self) -> None:
            pass

        def state(self, index) -> dict:
            return {"model": "fake", "chunks": 6, "embedded": 6, "ready": True}

        def rank(self, index, query: str) -> tuple[list[str], str | None]:
            if self.fail:
                return [], "endpoint down"
            return [
                "risks/quota-guard-deprecated.md",
                "experiments/quota-guard-2026-08-01.md",
                "other/filler-1.md",
                "other/filler-2.md",
                "other/filler-3.md",
                "features/quota-guard-overview.md",
            ], None

    fake_store = _FakeStore()
    monkeypatch.setattr(B._vectors, "store", lambda _root: fake_store)

    # Spy on lexical list passed into fuse() to confirm active ordering is NOT distorted pre-fusion.
    real_fuse = B._vectors.fuse
    seen_lexical: list[list[str]] = []

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        seen_lexical.append(list(lexical))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)

    rows, total, retrieval = B.hybrid_search_page(tmp_path, "quota threshold", top_k=10)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert total == 6
    # Pre-fusion lexical list keeps stronger raw BM25 active match #1 (not inverted by 1.155 vs 0.704)
    # while still demoting deprecated below active concepts.
    assert seen_lexical[0][0] == "experiments/quota-guard-2026-08-01.md"
    assert seen_lexical[0][-1] == "risks/quota-guard-deprecated.md"
    # Final hybrid top-1 stays the stronger active match; deprecated stays last.
    assert rows[0]["path"] == "experiments/quota-guard-2026-08-01.md"
    assert rows[-1]["path"] == "risks/quota-guard-deprecated.md"

    # When vector ranking is unavailable, fallback returns exact pure-lexical rows & scores.
    fake_store.fail = True
    fb_rows, fb_total, fb_retrieval = B.hybrid_search_page(tmp_path, "quota threshold", top_k=5)
    lex_rows, lex_total = B._lexical_search_page(tmp_path, "quota threshold", top_k=5)
    assert fb_retrieval and fb_retrieval["mode"] == "lexical"
    assert fb_total == lex_total
    assert [(r["path"], r["score"]) for r in fb_rows] == [(r["path"], r["score"]) for r in lex_rows]
    # Hybrid active row scores are not pre-damped (eff=1.0), unlike pure lexical (eff!=1.0).
    hyb_scores = {r["path"]: r["score"] for r in rows}
    lex_scores = {r["path"]: r["score"] for r in lex_rows}
    assert hyb_scores["experiments/quota-guard-2026-08-01.md"] > lex_scores["experiments/quota-guard-2026-08-01.md"]
    assert hyb_scores["features/quota-guard-overview.md"] < lex_scores["features/quota-guard-overview.md"]


def test_hybrid_exact_phrase_hits_keep_damped_active_quality_ordering(tmp_path: Path, monkeypatch) -> None:
    """0.3.51 (R1-1): vectors.fuse preserves exact-phrase hits in lexical order without applying
    _fuse_multiplier, so hybrid lexical ranking must still apply damped active quality once to
    active exact-phrase hits (evergreen > newer dated > older dated) without dropping it to 0x."""
    today = date.today()
    older_rel = f"experiments/checkout-funnel-{(today - timedelta(days=45)).isoformat()}.md"
    recent_rel = f"experiments/checkout-funnel-{(today - timedelta(days=3)).isoformat()}.md"
    evergreen_rel = "features/checkout-funnel-overview.md"
    for rel in (older_rel, recent_rel, evergreen_rel):
        _write_concept(
            tmp_path,
            rel,
            "Checkout Funnel",
            "Canonical checkout funnel metrics and conversion stages.",
            stale_after="2099-01-01",
            verified=True,
        )

    class _FakeIndex:
        pending = False
        owners = [evergreen_rel]

    class _FakeStore:
        def ensure(self, snapshot, inputs, restart=True):
            return _FakeIndex()

        def retry(self) -> None:
            pass

        def state(self, index) -> dict:
            return {"model": "fake", "chunks": 3, "embedded": 3, "ready": True}

        def rank(self, index, query: str) -> tuple[list[str], str | None]:
            return [older_rel, recent_rel, evergreen_rel], None

    monkeypatch.setattr(B._vectors, "store", lambda _root: _FakeStore())
    rows, total, retrieval = B.hybrid_search_page(tmp_path, "checkout funnel", top_k=5)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert total == 3
    assert [r["path"] for r in rows] == [evergreen_rel, recent_rel, older_rel]
    assert rows[0]["score"] > rows[1]["score"] > rows[2]["score"]


def test_cli_cat_toc_emits_1based_index_and_shell_safe_help(monkeypatch, capsys) -> None:
    """2026-12-04 (0.3.53): --toc must emit 1-based section index and never induce double-quoted
    --section "..." examples that trigger bash backtick/$ command substitution."""
    sample_md = (
        "---\n"
        "title: Backtick Headings\n"
        "status: stable\n"
        "---\n\n"
        "# 列表 `GET v1/items/list`（第 3、6 条）\n\n"
        "Top section body " + ("x" * 200) + "\n\n"
        "## 性能读数（Analytics `$web_vitals`，$8.99）\n\n"
        "Metrics body.\n\n"
        "## 用户反馈\"暂停已生效\"\n\n"
        "Quotes body.\n"
    )
    doc_resp = {
        "path": "features/demo.md",
        "content": sample_md,
        "metadata": {
            "status": "stable",
            "trust": "machine-confirmed",
            "freshness": "fresh",
            "verification_current": True,
        },
    }
    monkeypatch.setattr(cli, "_api", lambda route, **kw: doc_resp)

    # --toc TOON includes 1-based index column and shell-safe index help (no double-quoted heading)
    assert cli.main(["cat", "features/demo.md", "--toc"]) == 0
    toc_out = capsys.readouterr().out
    assert "sections[3]{index,level,heading,bytes,chars}:" in toc_out
    assert '  1,"H1","列表 `GET v1/items/list`（第 3、6 条）"' in toc_out
    assert '  2,"H2","性能读数（Analytics `$web_vitals`，$8.99）"' in toc_out
    assert '  3,"H2","用户反馈\\"暂停已生效\\""' in toc_out
    assert '"ai-wiki cat features/demo.md --section 1"' in toc_out
    assert "read section 1 by --toc index" in toc_out
    assert '--section \\"' not in toc_out

    # --toc JSON includes 1-based integer index on every section
    assert cli.main(["cat", "features/demo.md", "--toc", "--json"]) == 0
    toc_json = json.loads(capsys.readouterr().out)
    assert [s["index"] for s in toc_json["sections"]] == [1, 2, 3]

    # Preview truncation banner never teaches double-quoted --section "<heading>"
    assert cli.main(["cat", "features/demo.md", "--max-chars", "80"]) == 0
    trunc_out = capsys.readouterr().out
    assert "truncated at 80 of" in trunc_out
    assert '--section "' not in trunc_out
    assert "--toc" in trunc_out and "--section" in trunc_out

    # `cat --help` does not advertise double-quoted --section "..." or unquoted #N
    with pytest.raises(SystemExit) as exc:
        cli.main(["cat", "--help"])
    assert exc.value.code == 0
    help_out = capsys.readouterr().out
    assert '--section "' not in help_out
    assert "or #N" not in help_out
    assert "'#N'" in help_out
    assert "--section 2" in help_out or "--section 1" in help_out
    assert "single quote" in help_out.lower()


def test_cli_cat_section_index_and_backtick_normalized_matching(monkeypatch, capsys) -> None:
    """2026-12-04 (0.3.53): --section supports 1-based N / #N index before text matching (failing
    closed on out-of-range digits instead of substring-matching dates), plus backtick-stripped
    and whitespace-collapsed fallback while keeping raw exact precedence."""
    sample_md = (
        "---\n"
        "title: Complex Headings\n"
        "status: stable\n"
        "---\n\n"
        "## Summary\n\n"
        "Summary body.\n\n"
        "## 诊断（api-server `11111111`、gateway-next `22222222`）\n\n"
        "Diag body.\n\n"
        "## 列表 `GET v1/items/list`（第 3、6 条）\n\n"
        "Items body.\n\n"
        "## 2026-12-01  生产上线（$8.99）\n\n"
        "Prod body.\n\n"
        "## 规则（`prd.json` 验收口径）\n\n"
        "Rules body.\n"
    )
    doc_resp = {
        "path": "features/complex.md",
        "content": sample_md,
        "metadata": {
            "status": "stable",
            "trust": "machine-confirmed",
            "freshness": "fresh",
            "verification_current": True,
        },
    }
    monkeypatch.setattr(cli, "_api", lambda route, **kw: doc_resp)

    # 1-based index: bare N, #N, whitespace-padded N, and index precedence over digit substrings
    assert cli.main(["cat", "features/complex.md", "--section", "1"]) == 0
    out1 = capsys.readouterr().out
    assert "Summary body." in out1 and "Prod body." not in out1

    assert cli.main(["cat", "features/complex.md", "--section", "5"]) == 0
    out5 = capsys.readouterr().out
    assert "Rules body." in out5 and "Diag body." not in out5

    assert cli.main(["cat", "features/complex.md", "--section", "3"]) == 0
    out3 = capsys.readouterr().out
    assert "Items body." in out3 and "Prod body." not in out3
    assert "section=列表 `GET v1/items/list`（第 3、6 条）" in out3

    assert cli.main(["cat", "features/complex.md", "--section", "#3", "--json"]) == 0
    sec_json = json.loads(capsys.readouterr().out)
    assert sec_json["index"] == 3
    assert sec_json["section"] == "列表 `GET v1/items/list`（第 3、6 条）"
    assert "other_matches" not in sec_json

    assert cli.main(["cat", "features/complex.md", "--section", " 2 "]) == 0
    assert "Diag body." in capsys.readouterr().out

    # Out-of-range numeric selectors MUST fail closed (never accidentally match "2026-12-01")
    for bad_idx in ("0", "#0", "6", "#99", "2026"):
        assert cli.main(["cat", "features/complex.md", "--section", bad_idx]) == 1
        err = capsys.readouterr().out
        assert "not found" in err
        assert "1: Summary" in err
        assert "3: 列表 `GET v1/items/list`（第 3、6 条）" in err

    # Normalized fallback: extra backticks, omitted backticks, collapsed spaces
    assert cli.main([
        "cat", "features/complex.md", "--section",
        "诊断（api-server `11111111`、`gateway-next` `22222222`）",
    ]) == 0
    assert "Diag body." in capsys.readouterr().out

    assert cli.main(["cat", "features/complex.md", "--section", "规则（prd.json 验收口径）"]) == 0
    assert "Rules body." in capsys.readouterr().out

    assert cli.main(["cat", "features/complex.md", "--section", "2026-12-01 生产上线（$8.99）"]) == 0
    assert "Prod body." in capsys.readouterr().out

    assert cli.main(["cat", "features/complex.md", "--section", "列表 GET v1/items/list"]) == 0
    assert "Items body." in capsys.readouterr().out

    # Backtick-only or whitespace-only query must NOT match via empty normalized substring
    for emptyish in ("```", " `  ` ", "   "):
        assert cli.main(["cat", "features/complex.md", "--section", emptyish]) == 1
        assert "not found" in capsys.readouterr().out

    # Bash-gutted heading (where shell stripped the code span completely) must stay an error
    assert cli.main(["cat", "features/complex.md", "--section", "规则（ 验收口径）"]) == 1
    assert "not found" in capsys.readouterr().out

    # Raw exact match takes precedence over backtick-normalized match when both headings exist
    dup_resp = {
        "path": "features/dup.md",
        "content": (
            "## `foo`\n\nBacktick body.\n\n"
            "## foo\n\nPlain body.\n\n"
            "## `alpha` beta extra\n\nLong norm body.\n\n"
            "## `alpha` beta\n\nExact norm body.\n"
        ),
        "metadata": doc_resp["metadata"],
    }
    monkeypatch.setattr(cli, "_api", lambda route, **kw: dup_resp)
    assert cli.main(["cat", "features/dup.md", "--section", "foo"]) == 0
    dup_out = capsys.readouterr().out
    assert "Plain body." in dup_out and "Backtick body." not in dup_out

    # Normalized exact match takes precedence over normalized substring match
    assert cli.main(["cat", "features/dup.md", "--section", "alpha beta"]) == 0
    norm_exact_out = capsys.readouterr().out
    assert "Exact norm body." in norm_exact_out and "Long norm body." not in norm_exact_out

    # Document with no markdown headings returns exit 1 cleanly for numeric index
    no_hdr_resp = {"path": "features/plain.md", "content": "Just prose.\n", "metadata": doc_resp["metadata"]}
    monkeypatch.setattr(cli, "_api", lambda route, **kw: no_hdr_resp)
    assert cli.main(["cat", "features/plain.md", "--section", "1"]) == 1
    assert "(no markdown headings)" in capsys.readouterr().out


def _make_fake_vector_store(vector_ranking: list[str]):
    class _FakeIndex:
        pending = False
        owners = list(vector_ranking)

    class _FakeStore:
        def ensure(self, snapshot, inputs, restart=True):
            return _FakeIndex()

        def retry(self) -> None:
            pass

        def state(self, index) -> dict:
            return {"model": "fake", "chunks": len(vector_ranking), "embedded": len(vector_ranking), "ready": True}

        def rank(self, index, query: str) -> tuple[list[str], str | None]:
            return list(vector_ranking), None

    return _FakeStore()


def test_body_description_tags_phrase_do_not_pin_above_canonical_hybrid_or_lexical(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """2026-12-07 (0.3.57): exact-phrase hard pinning applies only to identity fields
    (path, title, aliases). Peripheral pages matching the query phrase only in body
    (# Related concepts backlinks), description ('split from X'), or tags must keep
    truthful match.phrase=True and BM25 phrase_score bonus without hijacking top ranks."""
    for i in range(40):
        _write_concept(tmp_path, f"references/bg-{i}.md", f"Background {i}", "Unrelated operational note.")

    canonical = "analytics/whiteboard-tutor-frontend-telemetry-contract.md"
    body_link = "playbooks/whiteboard-tutor-export.md"
    desc_split = "references/whiteboard-tutor-split-2026-08.md"
    tags_hit = "references/whiteboard-tutor-tagged-2026-08.md"

    _write_concept(
        tmp_path,
        canonical,
        "Whiteboard Tutor 前端监控埋点契约（tutor_schema_version=3）",
        "Whiteboard Tutor 前端监控埋点契约定义客户端事件字段、schema 与上报规则。" * 3,
        description="Whiteboard Tutor 前端监控埋点契约规范主页。",
        aliases=["Whiteboard Tutor 前端监控埋点契约"],
        tags=["whiteboard", "tutor", "前端", "埋点", "契约"],
    )
    _write_concept(
        tmp_path,
        body_link,
        "Whiteboard Tutor 导出流程",
        "上传导出操作说明。\n\n# Related concepts\n"
        "- [Whiteboard Tutor 前端埋点契约](../analytics/whiteboard-tutor-frontend-telemetry-contract.md)",
        description="导出与上传排障。",
    )
    _write_concept(
        tmp_path,
        desc_split,
        "旧埋点拆分页",
        "历史字段迁移记录。",
        description="从 Whiteboard Tutor 前端埋点契约 拆出的历史迁移页。",
        verified=False,
    )
    _write_concept(
        tmp_path,
        tags_hit,
        "标签归档页",
        "一般归档记录。",
        description="标签索引记录。",
        tags=["Whiteboard Tutor 前端埋点契约"],
    )

    seen_calls: list[tuple[list[str], set[str]]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        seen_calls.append((list(lexical), set(phrase)))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(
        B._vectors,
        "store",
        lambda _root: _make_fake_vector_store([canonical, body_link, desc_split, tags_hit]),
    )
    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)

    query = "Whiteboard Tutor 前端埋点契约"
    rows, total, retrieval = B.hybrid_search_page(tmp_path, query, top_k=10)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert total >= 4
    assert rows[0]["path"] == canonical
    assert seen_calls and seen_calls[0][1] == set()
    # Canonical must not be pushed behind body/description/tags phrase hits in hybrid lexical input either.
    assert seen_calls[0][0][0] == canonical

    by_path = {r["path"]: r for r in rows}
    for non_id_path in (body_link, desc_split, tags_hit):
        assert by_path[non_id_path]["match"]["phrase"] is True

    # Pure lexical mode (and embedding fallback) also keeps canonical #1 while reporting phrase=True.
    lex_rows, _ = B._lexical_search_page(tmp_path, query, top_k=10)
    assert lex_rows[0]["path"] == canonical
    lex_by_path = {r["path"]: r for r in lex_rows}
    for non_id_path in (body_link, desc_split, tags_hit):
        assert lex_by_path[non_id_path]["match"]["phrase"] is True


@pytest.mark.parametrize(
    ("field_kind", "rel", "title", "aliases"),
    [
        ("path", "features/waio-982-billing-note.md", "Billing note", None),
        ("title", "features/billing-overview.md", "WAIO 982 Billing Flow", None),
        ("aliases", "features/billing-alias.md", "Generic Billing Page", ["WAIO-982"]),
    ],
)
def test_identity_fields_path_title_aliases_pin_first_when_active(
    tmp_path: Path,
    monkeypatch,
    field_kind: str,
    rel: str,
    title: str,
    aliases: list[str] | None,
) -> None:
    """2026-12-07 (0.3.57): active non-deprecated concepts with an exact phrase match in
    path, title, or aliases stay pinned ahead of vector/RRF results and higher-BM25 scattered hits."""
    for i in range(15):
        _write_concept(tmp_path, f"references/bg-{i}.md", f"Background {i}", "Unrelated filler note.")

    target = rel
    distractor = "features/scattered-high-score.md"
    deprecated = "features/waio-982-deprecated.md"
    _write_concept(
        tmp_path,
        target,
        title,
        "Short canonical entry. " + ("Extra context sentence. " * 25),
        description="Canonical entry.",
        aliases=aliases,
    )
    _write_concept(
        tmp_path,
        distractor,
        "982 tracking for WAIO workflows",
        "WAIO workflow note 982. " * 10,
        description="WAIO tracking and 982 summary.",
    )
    _write_concept(
        tmp_path,
        deprecated,
        "Deprecated Note",
        "Historical entry.",
        description="Deprecated note.",
        status="deprecated",
        aliases=["WAIO-982"],
    )

    seen_phrase: list[set[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        seen_phrase.append(set(phrase))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store([distractor, deprecated, target]))
    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)

    rows, _total, retrieval = B.hybrid_search_page(tmp_path, "WAIO-982", top_k=5)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert seen_phrase == [{target}], f"{field_kind}: expected only active identity hit pinned"
    assert rows[0]["path"] == target
    assert rows[-1]["path"] == deprecated

    lex_rows, _ = B._lexical_search_page(tmp_path, "WAIO-982", top_k=5)
    assert lex_rows[0]["path"] == target
    assert lex_rows[-1]["path"] == deprecated


def test_non_identity_phrase_keeps_bm25_bonus_and_single_scaling_in_hybrid(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """2026-12-07 (0.3.57): non-identity exact phrases (tags/description/body) retain their
    w*2.0 BM25 phrase_score bonus and are NOT pre-damped in hybrid lexical ranking (so
    vectors.fuse applies _fuse_multiplier once, matching non-phrase active concepts)."""
    for i in range(12):
        _write_concept(tmp_path, f"references/bg-{i}.md", f"Background {i}", "Unrelated filler text.")

    today = date.today()
    # Identical dated unverified docs (mult < 1.0, active > RRF_INACTIVE_CAP) differing only in contiguous phrase
    body_phrase = f"experiments/doc-a-{(today - timedelta(days=40)).isoformat()}.md"
    body_split = f"experiments/doc-b-{(today - timedelta(days=40)).isoformat()}.md"
    _write_concept(
        tmp_path,
        body_phrase,
        "Experiment A",
        "Exact canary delta marker word appears here.",
        description="Unrelated summary.",
        verified=False,
        stale_after="2099-01-01",
    )
    _write_concept(
        tmp_path,
        body_split,
        "Experiment B",
        "Exact canary marker delta word appears here.",
        description="Unrelated summary.",
        verified=False,
        stale_after="2099-01-01",
    )

    desc_phrase = "references/doc-c-desc.md"
    desc_split = "references/doc-d-desc.md"
    _write_concept(
        tmp_path,
        desc_phrase,
        "Reference C",
        "General text.",
        description="Mentions canary delta marker once.",
    )
    _write_concept(
        tmp_path,
        desc_split,
        "Reference D",
        "General text.",
        description="Mentions canary marker delta once.",
    )

    tags_phrase = "references/doc-e-tags.md"
    tags_split = "references/doc-f-tags.md"
    _write_concept(
        tmp_path,
        tags_phrase,
        "Reference E",
        "General text.",
        description="General summary.",
        tags=["canary delta", "other"],
    )
    _write_concept(
        tmp_path,
        tags_split,
        "Reference F",
        "General text.",
        description="General summary.",
        tags=["canary", "other", "delta"],
    )

    vec_order = [body_phrase, body_split, desc_phrase, desc_split, tags_phrase, tags_split]
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store(vec_order))
    hyb_rows, _, retrieval = B.hybrid_search_page(tmp_path, "canary delta", top_k=10)
    assert retrieval and retrieval["mode"] == "hybrid"
    lex_rows, _ = B._lexical_search_page(tmp_path, "canary delta", top_k=10)

    hyb_by_path = {r["path"]: r for r in hyb_rows}
    lex_by_path = {r["path"]: r for r in lex_rows}

    # Exact w*2.0 BM25 phrase_score bonus preserved across both hybrid and pure-lexical modes
    assert hyb_by_path[body_phrase]["match"]["phrase"] is True
    assert hyb_by_path[body_split]["match"]["phrase"] is False
    assert hyb_by_path[body_phrase]["score"] - hyb_by_path[body_split]["score"] >= 1.9
    assert hyb_by_path[desc_phrase]["score"] - hyb_by_path[desc_split]["score"] >= 3.9
    assert hyb_by_path[tags_phrase]["score"] - hyb_by_path[tags_split]["score"] >= 3.9
    assert lex_by_path[body_phrase]["score"] - lex_by_path[body_split]["score"] >= 1.9
    assert lex_by_path[desc_phrase]["score"] - lex_by_path[desc_split]["score"] >= 3.9
    assert lex_by_path[tags_phrase]["score"] - lex_by_path[tags_split]["score"] >= 3.9

    # Non-identity phrase hits are NOT pre-damped in hybrid lexical ranking (eff=1.0), unlike pure lexical:
    # mult < 1.0 (body_phrase) has hyb > lex; mult > 1.0 (desc_phrase, tags_phrase) has hyb < lex.
    assert hyb_by_path[body_phrase]["score"] > lex_by_path[body_phrase]["score"]
    assert hyb_by_path[desc_phrase]["score"] < lex_by_path[desc_phrase]["score"]
    assert hyb_by_path[tags_phrase]["score"] < lex_by_path[tags_phrase]["score"]


def test_stale_draft_and_deprecated_identity_phrase_hits_are_not_pinned(tmp_path: Path, monkeypatch) -> None:
    """2026-12-20 (0.3.79): active_phrase aligns with RRF_INACTIVE_CAP (0.65), excluding
    deprecated (0.20), stale (0.60, declared or default-expired), and draft (0.65) concepts
    from exact-phrase pinning while keeping active stable concepts (>= 0.704) pinned and
    preserving truthful match['phrase'] + BM25 phrase_score for inactive fallback recall."""
    for i in range(12):
        _write_concept(tmp_path, f"references/bg-{i}.md", f"Background {i}", "Unrelated filler note.")

    declared_stale = "risks/empty-provider-output-2026-09.md"
    default_stale = "risks/default-expired-output-2026-08.md"
    draft_doc = "features/winter-pause-draft.md"
    dep_doc = "risks/empty-provider-deprecated.md"
    active_other = "risks/active-gemini-retry-overview.md"

    _write_concept(
        tmp_path,
        declared_stale,
        "Provider Output Gap",
        "Semantic empty provider output details.",
        stale_after="2020-01-01",
        aliases=["gemini MAX_TOKENS"],
    )
    # Default-expiry stale (no stale_after, generated >90d ago -> freshness='stale', basis='default', mult=0.60)
    default_stale_path = _write_concept(
        tmp_path,
        default_stale,
        "Gemini MAX_TOKENS Legacy Gap",
        "Legacy default-expired provider note.",
        stale_after=None,
    )
    default_stale_path.write_text(
        default_stale_path.read_text(encoding="utf-8").replace(
            "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}",
            "generated: {by: process:curator, at: '2020-01-01T00:00:00Z'}",
        ),
        encoding="utf-8",
    )
    _write_concept(
        tmp_path,
        draft_doc,
        "Gemini MAX_TOKENS Draft",
        "Draft note on retry handling.",
        status="draft",
    )
    _write_concept(
        tmp_path,
        dep_doc,
        "Gemini MAX_TOKENS Deprecated",
        "Superseded note.",
        status="deprecated",
        aliases=["gemini MAX_TOKENS"],
    )
    _write_concept(
        tmp_path,
        active_other,
        "Gemini Retry Overview",
        "Handles gemini retries and max tokens caps across providers. " * 6,
        description="Current gemini retry handling for max tokens caps.",
    )

    seen_phrase: list[set[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        seen_phrase.append(set(phrase))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    # Even with all inactive docs present in vector, none may enter fuse()'s phrase set or beat active_other.
    vec_order = [active_other, declared_stale, default_stale, draft_doc, dep_doc]
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store(vec_order))
    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)

    rows, _, retrieval = B.hybrid_search_page(tmp_path, "gemini MAX_TOKENS", top_k=10)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert seen_phrase == [set()]
    assert rows[0]["path"] == active_other
    assert rows[-1]["path"] == dep_doc
    by_path = {r["path"]: r for r in rows}
    assert by_path[declared_stale]["freshness"] == "stale"
    assert by_path[default_stale]["freshness"] == "stale"
    assert by_path[default_stale]["freshness_basis"] == "default"
    for p in (declared_stale, default_stale, draft_doc, dep_doc):
        assert by_path[p]["match"]["phrase"] is True

    # Pure lexical mode also demotes stale/draft/deprecated below a stronger active match
    # instead of promoting them via active_phrase=True.
    lex_rows, _ = B._lexical_search_page(tmp_path, "gemini MAX_TOKENS", top_k=10)
    lex_by_path = {r["path"]: r for r in lex_rows}
    for p in (declared_stale, default_stale, draft_doc, dep_doc):
        assert lex_by_path[p]["match"]["phrase"] is True
    assert lex_rows[-1]["path"] == dep_doc
    # Verify scored active_phrase flag is strictly False for every inactive concept (mult <= 0.65).
    scored = B._lexical_scored(tmp_path, "gemini MAX_TOKENS")
    scored_by_path = {entry[5][0]: entry for entry in scored}
    for p in (declared_stale, default_stale, draft_doc, dep_doc):
        assert scored_by_path[p][2] <= V.RRF_INACTIVE_CAP
        assert scored_by_path[p][0] is False


def test_inactive_phrase_keeps_fallback_recall_and_lowest_active_stable_stays_pinned(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """2026-12-20 (0.3.79): (a) stale concepts retain BM25 phrase_score + fallback recall when
    no active competitor matches a unique identifier; (b) a stale concept with high raw BM25
    loses #1 to a fresh active identity-phrase match; (c) the lowest-multiplier active stable
    concept (dated unverified unspecified, mult=0.704 > RRF_INACTIVE_CAP=0.65) stays pinned."""
    for i in range(12):
        _write_concept(tmp_path, f"references/filler-{i}.md", f"Filler {i}", "Unrelated background text.")

    # (a) Unique stale identifier: stale phrase hit still beats split stale hit via preserved phrase_score
    #     and stays #1 when no active doc matches the identifier.
    stale_exact = "risks/unique-waio-2678-stale.md"
    stale_split = "risks/unique-2678-split-stale.md"
    _write_concept(
        tmp_path,
        stale_exact,
        "Legacy Incident",
        "Details for ticket.",
        stale_after="2020-01-01",
        aliases=["WAIO-2678"],
    )
    _write_concept(
        tmp_path,
        stale_split,
        "Legacy 2678 Note",
        "Details for WAIO ticket 2678 split.",
        stale_after="2020-01-01",
    )
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store([stale_exact, stale_split]))
    rows_id, _, _ = B.hybrid_search_page(tmp_path, "WAIO-2678", top_k=5)
    assert rows_id[0]["path"] == stale_exact
    assert rows_id[0]["match"]["phrase"] is True
    assert rows_id[0]["score"] > rows_id[1]["score"]

    # (b) Stale doc with higher damped score (matches exact phrase across path+title+aliases+description+body)
    #     vs fresh active doc matching exact phrase only in aliases (reproducing the 'Humanizer paywall'
    #     production hijack where stale score*0.60 > fresh score): fresh active MUST win #1 in both modes.
    stale_pw = "risks/humanizer-paywall-gap-2026-08.md"
    fresh_pw = "experiments/humanizer-tg-ab-2026-11.md"
    _write_concept(
        tmp_path,
        stale_pw,
        "Humanizer Paywall Old Gap",
        "Humanizer paywall funnel gap observation. " * 12,
        description="Humanizer paywall old gap description.",
        stale_after="2020-01-01",
        aliases=["Humanizer Paywall funnel gap"],
        tags=["humanizer paywall"],
    )
    _write_concept(
        tmp_path,
        fresh_pw,
        "Humanizer TG Style Experiment",
        "Current checkout experiment with humanizer and paywall metrics. " + ("Unrelated note. " * 20),
        description="Current experiment.",
        stale_after="2099-01-01",
        aliases=["Humanizer Paywall"],
    )
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store([fresh_pw, stale_pw]))
    hyb_pw, _, _ = B.hybrid_search_page(tmp_path, "Humanizer paywall", top_k=5)
    assert hyb_pw[0]["path"] == fresh_pw
    lex_pw, _ = B._lexical_search_page(tmp_path, "Humanizer paywall", top_k=5)
    assert lex_pw[0]["path"] == fresh_pw
    # Also confirm stale doc really has a higher lexical score than fresh_pw (proving active_phrase separation matters)
    lex_pw_by_path = {r["path"]: r for r in lex_pw}
    assert lex_pw_by_path[stale_pw]["score"] > lex_pw_by_path[fresh_pw]["score"]

    # (c) Boundary check: lowest active stable concept (dated >=90d ago, unverified, unspecified freshness,
    #     mult = 0.80 * 0.88 = 0.704 > RRF_INACTIVE_CAP = 0.65) MUST stay pinned, while draft (mult = 0.65)
    #     must NOT be pinned (kills >= and over-strict threshold mutants).
    # Use a 60d-old dated slug (not 90d+ which would trigger default-stale) with verified=False, stale_after=None.
    old_active_date = (date.today() - timedelta(days=60)).isoformat()
    low_active = f"experiments/canary-edge-{old_active_date}.md"
    draft_edge = "experiments/canary-edge-draft.md"
    high_vec = "features/canary-overview.md"
    low_active_path = _write_concept(
        tmp_path,
        low_active,
        "Canary Edge Token",
        "Short note.",
        status="stable",
        stale_after=None,
        verified=False,
    )
    # Ensure generated_at is recent (not default-stale >90d) so freshness='unspecified' and mult ≈ 0.736 (0.80 * 0.92)
    recent_iso = f"{date.today().isoformat()}T00:00:00Z"
    low_active_path.write_text(
        low_active_path.read_text(encoding="utf-8").replace(
            "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}",
            f"generated: {{by: process:curator, at: '{recent_iso}'}}",
        ),
        encoding="utf-8",
    )
    _write_concept(
        tmp_path,
        draft_edge,
        "Canary Edge Token Draft",
        "Draft note with canary edge token repeated. " * 6,
        status="draft",
    )
    _write_concept(
        tmp_path,
        high_vec,
        "Canary System Overview",
        "Discusses canary and edge and token separately.",
    )
    # Also construct a Decision (180d default TTL) dated 100d ago -> recency floor 0.88, base 0.80 -> exact 0.704!
    floor_date = (date.today() - timedelta(days=100)).isoformat()
    floor_active = f"decisions/canary-edge-floor-{floor_date}.md"
    floor_path = _write_concept(
        tmp_path,
        floor_active,
        "Canary Edge Token Floor",
        "Short decision note.",
        status="stable",
        stale_after=None,
        verified=False,
    )
    floor_path.write_text(
        floor_path.read_text(encoding="utf-8")
        .replace("type: Reference", "type: Decision")
        .replace(
            "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}",
            f"generated: {{by: process:curator, at: '{recent_iso}'}}",
        ),
        encoding="utf-8",
    )

    seen_edge: list[set[str]] = []
    real_fuse = B._vectors.fuse

    def spy_edge(lexical, phrase, vector, query, multipliers=None):
        seen_edge.append(set(phrase))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(
        B._vectors,
        "store",
        lambda _root: _make_fake_vector_store([high_vec, draft_edge, low_active, floor_active]),
    )
    monkeypatch.setattr(B._vectors, "fuse", spy_edge)

    edge_scored = {e[5][0]: e for e in B._lexical_scored(tmp_path, "canary edge token")}
    assert edge_scored[floor_active][2] == pytest.approx(0.704, abs=1e-4)
    assert edge_scored[draft_edge][2] == pytest.approx(V.RRF_INACTIVE_CAP, abs=1e-4)
    assert edge_scored[floor_active][0] is True
    assert edge_scored[low_active][0] is True
    assert edge_scored[draft_edge][0] is False

    edge_rows, _, _ = B.hybrid_search_page(tmp_path, "canary edge token", top_k=5)
    assert seen_edge == [{low_active, floor_active}]
    assert set(r["path"] for r in edge_rows[:2]) == {low_active, floor_active}
    assert draft_edge not in {r["path"] for r in edge_rows[:2]}


# --- lexical RRF noise floor & zero-pollution CamelCase retrieval (2026-12-13, 0.3.66) ------------


def test_hybrid_search_filters_ubiquitous_prefix_tail_noise_from_rrf(tmp_path: Path, monkeypatch) -> None:
    """2026-12-13 (0.3.66): on ticket lookups like WAIO-1350, ubiquitous-prefix hits matching only
    'waio' (score < 5% of top non-phrase lexical score) must not steal lexical RRF rank credit from
    real matches, while remaining in total/order and leaving normal lexical scores intact."""
    target = "features/support-inbox-split-2026-12-03.md"
    _write_concept(
        tmp_path,
        target,
        "Support Inbox Thread Split",
        "Follow-up referencing WAIO-1350 routing edge case in production.",
    )
    # 40 ubiquitous WAIO-only docs so idf('waio') << idf('1350'), creating a >20x score cliff.
    noise_docs = []
    for i in range(40):
        rel = f"features/waio-generic-{i:02d}.md"
        _write_concept(tmp_path, rel, f"WAIO Generic Note {i}", f"Standard WAIO note number {i}.")
        noise_docs.append(rel)

    vec_order = [noise_docs[0], noise_docs[1], noise_docs[2]]
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store(vec_order))

    captured_lex: list[list[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        captured_lex.append(list(lexical))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)
    rows, total, retrieval = B.hybrid_search_page(tmp_path, "WAIO-1350", top_k=5)

    assert retrieval and retrieval["mode"] == "hybrid"
    assert rows[0]["path"] == target
    assert total == 41  # all lexical matches remain counted in total / reachable after fused
    assert captured_lex == [[target]]  # ubiquitous waio-only tail (< 5% of L#1) excluded from RRF


def test_hybrid_rrf_floor_anchored_across_identity_phrase_and_deprecated_matches(
    tmp_path: Path, monkeypatch
) -> None:
    """R1-P1-1: anchoring the lexical RRF floor to raw non-phrase BM25 score across ALL candidates
    keeps ubiquitous-prefix noise filtered even when (a) all exact matches are active identity-field
    phrase hits (e.g. standalone WAIO-7057 in path/title) or (b) the only non-phrase exact match is
    deprecated (mult=0.20), so vector #1 stays at rank #2 instead of being buried by 40+ noise docs."""
    id_target = "features/writing-noop-waio-7057-2026-12-08.md"
    dep_target = "risks/legacy-waio-7058-archived.md"
    vec_neighbor = "features/related-semantic-neighbor.md"
    _write_concept(
        tmp_path,
        id_target,
        "Writing All Protected Noop WAIO-7057",
        "Implements fallback for WAIO-7057.",
    )
    _write_concept(
        tmp_path,
        dep_target,
        "Legacy Archive",
        "Deprecated follow-up referencing WAIO-7058.",
        status="deprecated",
    )
    _write_concept(
        tmp_path,
        vec_neighbor,
        "Semantic Neighbor",
        "Semantically related concept without prefix token.",
    )
    noise_docs = []
    for i in range(40):
        rel = f"features/waio-generic-{i:02d}.md"
        _write_concept(tmp_path, rel, f"WAIO Generic Note {i}", f"Standard WAIO note number {i}.")
        noise_docs.append(rel)

    vec_order = [vec_neighbor, noise_docs[0], noise_docs[1]]
    monkeypatch.setattr(B._vectors, "store", lambda _root: _make_fake_vector_store(vec_order))
    captured_lex: list[list[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical, phrase, vector, query, multipliers=None):
        captured_lex.append(list(lexical))
        return real_fuse(lexical, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)

    # (a) Identity-field exact ticket match (active_phrase=True): noise stays filtered and V#1 stays #2.
    rows, total, _ = B.hybrid_search_page(tmp_path, "WAIO-7057", top_k=5)
    assert captured_lex[-1] == [id_target]
    assert [r["path"] for r in rows[:2]] == [id_target, vec_neighbor]
    assert total == 43  # 42 lexical matches + 1 vector-only neighbor

    # (b) Deprecated non-phrase exact match: raw base score still anchors floor so noise stays filtered.
    rows_dep, _total_dep, _ = B.hybrid_search_page(tmp_path, "WAIO-7058", top_k=5)
    assert captured_lex[-1] == [dep_target]
    assert rows_dep[0]["path"] == vec_neighbor  # active V#1 cleanly leads deprecated doc; no noise in Top-2
    assert rows_dep[1]["path"] == noise_docs[0]  # V#2 (from vector, not lexical tail noise)


def test_camelcase_companion_index_phrase_first_and_zero_pollution(tmp_path: Path, monkeypatch) -> None:
    """2026-12-13 (0.3.66): CamelCase queries with 0 exact postings (memoryUsage, usdAmount,
    chatContext, epPractice, identityKey, TopicQuiz) match compound CamelCase and snake_case
    concepts via contiguous phrase first, falling back to individual parts only when the phrase
    also has 0 hits, while leaving normal self.fields postings (e.g. 'query' vs BigQuery) untouched."""
    import time as _time
    from types import SimpleNamespace

    # Deterministic settled clock so incremental _SearchIndex reuse never flakes on coarse filesystems.
    clock = SimpleNamespace(time_ns=lambda: _time.time_ns() + 10**10, monotonic_ns=_time.monotonic_ns)
    monkeypatch.setattr(B, "time", clock)

    mem_alias = "risks/memory-sampler-2026-12-08.md"
    mem_snake = "risks/snake-metric-2026-12-08.md"
    mem_split = "risks/unrelated-memory-and-usage.md"
    usd_doc = "analytics/payment-usd-cutover.md"
    chat_doc = "features/plugin-chat-context.md"
    ep_doc = "features/exam-prep-practice-rounds.md"
    id_doc = "decisions/experiment-identity-key.md"
    quiz_doc = "features/topic-quiz-player.md"
    bq_doc = "analytics/bigquery-warehouse.md"
    ts_doc = "references/timestamps-and-ios.md"

    _write_concept(
        tmp_path,
        mem_alias,
        "Web Server Memory Sampler",
        "Intro paragraph.\nLine capturing memoryUsageSample metrics every 30s.",
        aliases=["memoryUsageSample"],
    )
    _write_concept(tmp_path, mem_snake, "Snake Memory", "Tracks memory_usage threshold alerts.")
    _write_concept(
        tmp_path,
        mem_split,
        "Unrelated Memory Note",
        "Memory allocation overview.\n" + ("Filler sentence.\n" * 10) + "Token usage dashboard.",
    )
    _write_concept(tmp_path, usd_doc, "Payment Cutover", "Uses getUsdAmount helper for conversion.")
    _write_concept(tmp_path, chat_doc, "Plugin History", "Reads foo_pluginChatContext payload.")
    _write_concept(
        tmp_path,
        ep_doc,
        "Exam Prep Rounds",
        "Step practices and deep practice and app/service/ep/practiceRound.js.\nPersists epPracticeRound entries.",
    )
    _write_concept(tmp_path, id_doc, "Experiment Hashing", "Stores assignedIdentityKey per user.")
    _write_concept(tmp_path, quiz_doc, "Course Quiz", "Renders TopicQuizPlayer with v5Dual and HTTPServer.")
    _write_concept(tmp_path, bq_doc, "BigQuery Warehouse", "BigQuery tables with PayPal settlement rows.")
    _write_concept(tmp_path, ts_doc, "Timestamps", "Logged at 2026-12-13T06:00:00Z on iOS via sGTM.")

    # 1. Zero exact postings -> contiguous phrase matches memoryUsageSample & memory_usage ONLY (not unrelated split).
    mem_hits = B.search(tmp_path, "memoryUsage", top_k=10)
    assert [r["path"] for r in mem_hits] == [mem_alias, mem_snake]
    assert mem_hits[0]["match"]["coverage"] == 1.0
    assert mem_hits[0]["match"]["terms"] == ["memory usage"]
    assert "memoryUsageSample" in mem_hits[0]["snippet"]

    # 2. All other spotlight CamelCase / PascalCase / underscore-prefixed / digit-to-Word queries hit cleanly;
    # epPractice snippet selects the real epPracticeRound line rather than 'step practices' / 'ep/practiceRound'.
    assert B.search(tmp_path, "usdAmount", top_k=5)[0]["path"] == usd_doc
    assert B.search(tmp_path, "chatContext", top_k=5)[0]["path"] == chat_doc
    ep_hits = B.search(tmp_path, "epPractice", top_k=5)
    assert ep_hits[0]["path"] == ep_doc
    assert "Persists epPracticeRound entries." in ep_hits[0]["snippet"]
    assert B.search(tmp_path, "identityKey", top_k=5)[0]["path"] == id_doc
    assert B.search(tmp_path, "TopicQuiz", top_k=5)[0]["path"] == quiz_doc
    assert B.search(tmp_path, "v5Dual", top_k=5)[0]["path"] == quiz_doc
    assert B.search(tmp_path, "HTTPServer", top_k=5)[0]["path"] == quiz_doc

    # 3. Individual-parts fallback when contiguous phrase ALSO has 0 hits, deduplicated against base terms
    # regardless of token ordering ('memory MemorySamplerAlerts' vs 'MemorySamplerAlerts memory').
    for fb_q in ("memory MemorySamplerAlerts", "MemorySamplerAlerts memory"):
        fb_hits = B.search(tmp_path, fb_q, top_k=5)
        assert fb_hits and fb_hits[0]["path"] == mem_alias, fb_q
        assert fb_hits[0]["match"]["coverage"] <= 1.0, fb_q
        assert fb_hits[0]["match"]["terms"].count("memory") == 1, fb_q

    # 4. Zero index-side pollution: BigQuery / PayPal must NOT pollute ordinary 'query' / 'pay' postings,
    # and _normalize_search_text remains untouched.
    assert B.search(tmp_path, "query", top_k=10) == []
    assert B.search(tmp_path, "pay", top_k=10) == []
    assert B._normalize_search_text("PostHog Web_In_App_Purchase") == "posthog web in app purchase"

    # 5. ISO timestamps (00Z) and single-char prefixes (iOS / sGTM) are NOT split in camel_fields.
    snap = B._snapshot(tmp_path)
    idx = B._derived(snap, B._SearchIndex)
    ts_i = next(i for i, rec in enumerate(idx.records) if rec[1] == ts_doc)
    assert idx.camel_fields[ts_i] == ("", "", "", "", "", "")

    # 6. Incremental _SearchIndex reuse shares previous.camel_fields[i] on unchanged records
    # while snap remains held alive as basis.
    _write_concept(tmp_path, ts_doc, "Timestamps Updated", "Updated at 2026-12-13T07:00:00Z with newFieldName.")
    snap2 = B._snapshot(tmp_path)
    assert snap2 is not snap and snap2.basis is not None and snap2.basis() is snap
    idx2 = B._derived(snap2, B._SearchIndex)
    mem_i1 = next(i for i, rec in enumerate(idx.records) if rec[1] == mem_alias)
    mem_i2 = next(i for i, rec in enumerate(idx2.records) if rec[1] == mem_alias)
    ts_i2 = next(i for i, rec in enumerate(idx2.records) if rec[1] == ts_doc)
    assert idx2.camel_fields[mem_i2] is idx.camel_fields[mem_i1]
    assert "new field name" in idx2.camel_fields[ts_i2][5]


def test_camelcase_subphrase_snippet_boundaries_and_postings_edge_cases(tmp_path: Path) -> None:
    """R1-P2-1, R1-P2-2, R1-P2-3: verify (1) ordinary non-CamelCase snippets are never hijacked by
    BigQuery/PayPal mentions, (2) fullwidth NFKC CamelCase lines are selected by _snippet,
    (3) snake_case subphrase bonus measurably boosts camel_fields hits on twin docs, and
    (4) phrase_postings / camel_term_postings handle adjacent repeats, memo hits, and >64-char bounds."""
    # (1) Ordinary 'query' search must pick the real SQL query line, not a 3x BigQuery line.
    sql_doc = "analytics/sql-latency.md"
    _write_concept(
        tmp_path,
        sql_doc,
        "Warehouse Latency",
        "BigQuery BigQuery BigQuery sync runs hourly.\nSlow SQL query takes 800ms.",
    )
    sql_hits = B.search(tmp_path, "query", top_k=5)
    assert sql_hits and sql_hits[0]["path"] == sql_doc
    assert "Slow SQL query takes 800ms." in sql_hits[0]["snippet"]
    # _term_count enforces word boundaries on space-separated Latin phrases and handles adjacent repeats.
    assert B._term_count("step practices deep practice ep practiceround", "ep practice") == 0
    assert B._term_count("tracks ep practice ep practice rounds", "ep practice") == 2

    # (2) Fullwidth NFKC CamelCase in body is indexed and located by _snippet on CamelCase fallback.
    fw_doc = "risks/fullwidth-camel.md"
    fw_token = "\uff4d\uff45\uff4d\uff4f\uff52\uff59\uff35\uff53\uff41\uff47\uff45Sample"
    _write_concept(
        tmp_path,
        fw_doc,
        "Fullwidth Note",
        f"Intro line with nothing relevant.\nAlert for {fw_token} spike.",
    )
    fw_hits = B.search(tmp_path, "memoryUsage", top_k=5)
    assert fw_hits and fw_hits[0]["path"] == fw_doc
    assert fw_token in fw_hits[0]["snippet"]

    # (3) Twin docs differing ONLY in memoryUsageSample prove snake_case subphrase scores camel_fields.
    twin_camel = "features/twin-a-2026-12-08.md"
    twin_plain = "features/twin-b-2026-12-08.md"
    _write_concept(tmp_path, twin_camel, "Server Memory Guide", "Server memory metric memoryUsageSample note.")
    _write_concept(tmp_path, twin_plain, "Server Memory Guide", "Server memory metric plainPlaceholder note.")
    sub_hits = {r["path"]: r["score"] for r in B.search(tmp_path, "server memory_usage", top_k=5)}
    assert sub_hits[twin_camel] - sub_hits[twin_plain] >= 0.5

    # (4) phrase_postings & camel_term_postings: adjacent repeats (double branch), memo hits, >64-char skip.
    rep_doc = "references/adjacent-repeats.md"
    _write_concept(
        tmp_path,
        rep_doc,
        "Repeat Metrics",
        "Tracks alpha_beta alpha_beta and gammaDelta gammaDelta and deltaDelta.",
    )
    B.drop_snapshots()
    idx = B._derived(B._snapshot(tmp_path), B._SearchIndex)
    p1 = idx.phrase_postings("alpha beta")
    p2 = idx.phrase_postings("alpha beta")
    assert p1 is p2 and len(p1[0]) == 1 and "\x01p:alpha beta" in idx.memo
    c1 = idx.camel_term_postings("delta")
    c2 = idx.camel_term_postings("delta")
    assert c1 is c2 and len(c1[0]) == 1 and "\x01c:delta" in idx.memo
    # >64-char phrase/term bypasses memo storage without error.
    long_ph = " ".join(["longtoken"] * 10)
    assert len(f"\x01p:{long_ph}") > B._MEMO_TERM_CHARS
    idx.phrase_postings(long_ph)
    assert f"\x01p:{long_ph}" not in idx.memo
    long_term = "a" * (B._MEMO_TERM_CHARS + 5)
    idx.camel_term_postings(long_term)
    assert f"\x01c:{long_term}" not in idx.memo


# --- subphrase prefilter + bounded memo & boolean OR/AND stripping (2026-12-20, 0.3.78) ----------


def test_subphrase_prefilter_memo_skips_unrelated_docs_and_preserves_exact_scores(tmp_path: Path) -> None:
    """2026-12-20 (0.3.78): subphrase scoring prefilters via postings+field-mask intersection and
    per-snapshot LRU memo without scanning unrelated docs' bodies, preserves CamelCase cross-match
    and short-part / dated subphrases, and matches exact weight semantics (max across fields + camel)."""
    exact_doc = "analytics/web-exp-exposure-contract.md"
    camel_doc = "analytics/web-exp-camel-alias.md"
    both_doc = "analytics/web-exp-body-and-camel-alias.md"
    short_doc = "features/gpt-6-3-astra-dev-1.md"
    single_char_doc = "references/single-char-subphrase.md"
    dated_12 = "references/daily-spend-2026-12-12.md"
    dated_07 = "references/daily-spend-2026-12-07.md"

    _write_concept(
        tmp_path,
        exact_doc,
        "Web_Exp_Exposure Spec",
        "Logs experiment_key and variation_id on web exposure.",
    )
    _write_concept(
        tmp_path,
        camel_doc,
        "Web Experiment Telemetry",
        "Captures experimentKey payload on web clients.",
        aliases=["webExpExposure"],
    )
    _write_concept(
        tmp_path,
        both_doc,
        "Web Experiment Hybrid",
        "Mentions web_exp_exposure in body only while alias carries CamelCase.",
        aliases=["webExpExposure"],
    )
    _write_concept(
        tmp_path,
        short_doc,
        "GPT-6.3-Astra Dev-1",
        "Model patrol for gpt-6.3-astra on dev-1 environment.",
    )
    _write_concept(
        tmp_path,
        single_char_doc,
        "Alpha Beta Connector",
        "Alpha beta pipeline uses a-b routing.",
    )
    _write_concept(
        tmp_path,
        dated_12,
        "Daily Spend Handoff 2026-12-12",
        "Daily spend report for 2026-12-12 web campaigns.",
    )
    _write_concept(
        tmp_path,
        dated_07,
        "Daily Spend Handoff 2026-12-07",
        "Daily spend report for 2026-12-07 web campaigns.",
    )
    distractors = []
    for i in range(15):
        rel = f"notes/web-experiment-distractor-{i:02d}.md"
        _write_concept(
            tmp_path,
            rel,
            f"Web Experiment Note {i}",
            f"Generic web experiment discussion {i} without target identifier.",
        )
        distractors.append(rel)
    # Cross-field distractor: carries 'web' in title ONLY, 'exp' in tags ONLY, and 'exposure' in body ONLY,
    # so per-field mask AND is 0 and body must NOT be scanned for ' web exp exposure '.
    split_field_doc = "notes/split-field-distractor.md"
    _write_concept(
        tmp_path,
        split_field_doc,
        "Web Summary",
        "Unrelated exposure overview without other tokens.",
        tags=["exp"],
    )
    # Single-term twin docs: match ONLY 'alpha' in dfields (len(mterms)==1) while one also carries
    # CamelCase webExpExposure in cfields; sub_score must stay 0.0 when len(mterms) < 2.
    single_term_camel = "notes/single-term-camel-a.md"
    single_term_plain = "notes/single-term-plain-b.md"
    _write_concept(tmp_path, single_term_camel, "Alpha Marker", "Alpha marker with webExpExposure mention.")
    _write_concept(tmp_path, single_term_plain, "Alpha Marker", "Alpha marker with plainPlaceholder mention.")

    B.drop_snapshots()
    snap = B._snapshot(tmp_path)
    idx = B._derived(snap, B._SearchIndex)

    # Guard helper: only subphrases with all parts len>=2 and parts[1:] starting with [a-z] can match camel_fields.
    assert B._sub_can_match_camel("web exp exposure") is True
    assert B._sub_can_match_camel("v5 dual") is True
    assert B._sub_can_match_camel("waio 7908") is False
    assert B._sub_can_match_camel("2026 12 12") is False
    assert B._sub_can_match_camel("dev 1") is False
    assert B._sub_can_match_camel("cross t") is False
    assert B._sub_can_match_camel("a beta") is False
    assert B._sub_can_match_camel("gpt 6 3 astra") is False

    # Pre-warm base postings so only subphrase_weights / _lexical_scored body scanning is measured.
    q = "Web_Exp_Exposure experiment_key variation_id"
    for t in B._tokens(q):
        idx.postings(t)

    # Instrument both a missing-token distractor and the cross-field distractor on this exact snapshot:
    # neither has all subphrase tokens in the same field, so prefilter must skip both bodies completely.
    scans: list[str] = []

    class _TrackedStr(str):
        def __contains__(self, item: object) -> bool:
            if isinstance(item, str) and "exposure" in item:
                scans.append(item)
            return super().__contains__(item)

    for target_rel in (distractors[0], split_field_doc):
        dist_i = next(i for i, rec in enumerate(idx.records) if rec[1] == target_rel)
        orig_fields = idx.fields[dist_i]
        idx.fields[dist_i] = (*orig_fields[:5], _TrackedStr(orig_fields[5]))

    ranked_exact = B._lexical_ranking(tmp_path, q, snap)
    assert scans == [], f"prefilter must not scan distractor body lacking co-located tokens: {scans}"
    assert ranked_exact and ranked_exact[0][4][0] == exact_doc
    ranked_paths = {e[4][0] for e in ranked_exact}
    assert camel_doc in ranked_paths and both_doc in ranked_paths

    # Single-matched-term doc (len(mterms)==1) must NOT receive sub_score even when camel subphrase matches.
    single_hits = {r["path"]: r["score"] for r in B.search(tmp_path, "alpha Web_Exp_Exposure", top_k=20)}
    assert single_hits[single_term_camel] == single_hits[single_term_plain]

    # Both body-literal (w=1.0) and camel-alias (w=4.0) yield max weight 4.0 in subphrase_weights.
    sdocs, sws = idx.subphrase_weights("web exp exposure")
    w_by_path = {idx.records[d][1]: w for d, w in zip(sdocs, sws, strict=True)}
    assert w_by_path[exact_doc] == 4.0
    assert w_by_path[camel_doc] == 4.0
    assert w_by_path[both_doc] == 4.0
    assert distractors[0] not in w_by_path

    # Repeated lookup hits _sub_memo (identical cached tuple object).
    assert idx.subphrase_weights("web exp exposure") is idx.subphrase_weights("web exp exposure")
    assert "web exp exposure" in idx._sub_memo

    # Short-part subphrases (gpt-6.3-astra, dev-1) and all-len-1 subphrases (a-b) still score accurately.
    short_hits = B.search(tmp_path, "gpt-6.3-astra dev-1", top_k=5)
    assert short_hits and short_hits[0]["path"] == short_doc
    ab_docs, ab_ws = idx.subphrase_weights("a b")
    assert {idx.records[d][1]: w for d, w in zip(ab_docs, ab_ws, strict=True)} == {single_char_doc: 1.0}

    # Pure calendar dates remain active in _subphrases() so exact-date lookups outrank wrong dates.
    assert "2026 12 12" in B._subphrases("daily spend 2026-12-12", B._normalize_search_text("daily spend 2026-12-12"))
    dated_hits = B.search(tmp_path, "daily spend 2026-12-12", top_k=5)
    assert dated_hits and dated_hits[0]["path"] == dated_12


def test_subphrase_and_camel_field_postings_memo_bounds_and_thread_safety(tmp_path: Path, monkeypatch) -> None:
    """2026-12-20 (0.3.78): _sub_memo and _camel_memo enforce LRU capacity and _MEMO_TERM_CHARS
    limits, and concurrent subphrase_weights lookups stay thread-safe and deterministic."""
    import concurrent.futures

    _write_concept(
        tmp_path,
        "features/alpha-beta.md",
        "Alpha Beta",
        "Tracks alpha_beta gamma_delta epsilon_zeta and alphaBeta gammaDelta.",
    )
    B.drop_snapshots()
    idx = B._derived(B._snapshot(tmp_path), B._SearchIndex)

    # camel_field_postings caches normal tokens and skips > _MEMO_TERM_CHARS.
    c1 = idx.camel_field_postings("alpha")
    c2 = idx.camel_field_postings("alpha")
    assert c1 is c2 and len(c1[0]) == 1 and "alpha" in idx._camel_memo
    long_tok = "a" * (B._MEMO_TERM_CHARS + 5)
    idx.camel_field_postings(long_tok)
    assert long_tok not in idx._camel_memo

    # subphrase_weights skips > _MEMO_TERM_CHARS.
    long_sub = " ".join(["longtoken"] * 10)
    assert len(long_sub) > B._MEMO_TERM_CHARS
    idx.subphrase_weights(long_sub)
    assert long_sub not in idx._sub_memo

    # LRU eviction honors _SUBPHRASE_MEMO and _CAMEL_POSTINGS_MEMO bounds.
    monkeypatch.setattr(B, "_SUBPHRASE_MEMO", 2)
    monkeypatch.setattr(B, "_CAMEL_POSTINGS_MEMO", 2)
    idx._sub_memo.clear()
    idx._camel_memo.clear()
    for sub in ("alpha beta", "gamma delta", "epsilon zeta"):
        idx.subphrase_weights(sub)
    assert list(idx._sub_memo.keys()) == ["gamma delta", "epsilon zeta"]
    for tok in ("alpha", "beta", "gamma"):
        idx.camel_field_postings(tok)
    assert list(idx._camel_memo.keys()) == ["beta", "gamma"]

    # Concurrent calls on a fresh index produce identical deterministic results.
    B.drop_snapshots()
    idx2 = B._derived(B._snapshot(tmp_path), B._SearchIndex)
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: idx2.subphrase_weights("alpha beta"), range(16)))
    first_docs, first_ws = list(results[0][0]), list(results[0][1])
    assert first_docs and first_ws == [4.0]
    assert all(list(d) == first_docs and list(w) == first_ws for d, w in results)


def test_strip_boolean_operators_tokens_lexical_and_hybrid_search(tmp_path: Path, monkeypatch) -> None:
    """2026-12-20 (0.3.78): flanked standalone uppercase OR/AND operators are stripped from lexical
    tokens and hybrid vector queries without mutating non-boolean queries, lowercase prose, single
    operators, edge-position operators, attached identifiers, or punctuation-only flanks."""
    # Flanked uppercase OR / AND stripped cleanly.
    assert B._strip_boolean_operators("es_prose_sft_v9 退订 OR 留存 OR 评分") == (
        "es_prose_sft_v9 退订 留存 评分",
        True,
    )
    assert B._strip_boolean_operators("Stripe AND Klarna") == ("Stripe Klarna", True)
    assert B._strip_boolean_operators("alpha OR OR beta AND gamma") == ("alpha beta gamma", True)
    assert B._strip_boolean_operators("(Stripe OR Adyen)") == ("(Stripe Adyen)", True)
    assert B._strip_boolean_operators("退订\u3000OR\u3000留存") == ("退订 留存", True)
    assert B._strip_boolean_operators("OR alpha OR beta OR") == ("OR alpha beta OR", True)
    assert "or" not in B._tokens("es_prose_sft_v9 退订 OR 留存 OR 评分")
    assert "and" not in B._tokens("Stripe AND Klarna")

    # Non-boolean / boundary inputs preserved verbatim (stripped=False).
    unchanged_cases = (
        "OR",
        "AND",
        "OR checkout",
        "checkout OR",
        "OR checkout flow",
        "checkout flow OR",
        "AND payment",
        "payment AND",
        "AND payment flow",
        "payment flow AND",
        "Stripe or Adyen",
        "ORDER or payment",
        "ANDROID and iOS",
        "how traces are stored and kept",
        "PayPal Or Apple Pay",
        "This And That",
        "test_OR_prod",
        "flag-AND-gate",
        "( OR )",
        "- OR -",
        "OR OR",
        "免费用户每天能解几题？",
    )
    for raw_q in unchanged_cases:
        cleaned, stripped = B._strip_boolean_operators(raw_q)
        assert stripped is False and cleaned == raw_q, raw_q
    assert "or" in B._tokens("Stripe or Adyen")
    assert "and" in B._tokens("how traces are stored and kept")
    assert "or" in B._tokens("test_OR_prod")

    # Lexical end-to-end: high-IDF English 'or' page must NOT hijack a Chinese boolean OR query,
    # and a literal "alpha or beta" title must NOT trigger active_phrase pinning on "alpha OR beta".
    target = "experiments/es-prose-sft-v9-retention.md"
    or_noise = "references/english-policy-or-notes.md"
    literal_or_title = "references/alpha-or-beta-literal.md"
    alpha_beta_target = "features/alpha-beta-core.md"

    _write_concept(
        tmp_path,
        target,
        "西语 es_prose_sft_v9 退订与留存读数",
        "es_prose_sft_v9 实验退订率与留存评分复盘。",
    )
    _write_concept(
        tmp_path,
        or_noise,
        "English Policy Notes",
        "Either option A or option B or option C for es_prose_sft_v9 prose.",
    )
    _write_concept(
        tmp_path,
        literal_or_title,
        "alpha or beta",
        "Brief placeholder note.",
    )
    _write_concept(
        tmp_path,
        alpha_beta_target,
        "Alpha Beta Core",
        "Detailed alpha and beta architecture " * 5,
    )
    for i in range(18):
        _write_concept(tmp_path, f"notes/cn-filler-{i:02d}.md", f"中文记录 {i}", f"业务指标与实验记录 {i}。")

    lex_hits = B.search(tmp_path, "es_prose_sft_v9 退订 OR 留存 OR 评分", top_k=5)
    assert lex_hits and lex_hits[0]["path"] == target
    assert all("or" not in r["match"]["terms"] for r in lex_hits)

    # Boolean OR query must disable exact-phrase pinning on literal "alpha or beta".
    bool_hits = B.search(tmp_path, "alpha OR beta", top_k=5)
    by_p = {r["path"]: r for r in bool_hits}
    assert by_p[literal_or_title]["match"]["phrase"] is False

    # Hybrid end-to-end: vstore.rank receives stripped query only when a boolean operator was stripped;
    # non-boolean queries pass verbatim to vstore.rank.
    seen_vec_queries: list[str] = []

    class _SpyVectorStore:
        def ensure(self, _snapshot, _inputs, restart=True):
            return object()

        def state(self, _index):
            return {"model": "test", "chunks": 1, "embedded": 1, "ready": True}

        def rank(self, _index, query: str):
            seen_vec_queries.append(query)
            return [target, or_noise], None

    monkeypatch.setattr(B._vectors, "store", lambda _root: _SpyVectorStore())
    hyb_rows, _, retrieval = B.hybrid_search_page(tmp_path, "es_prose_sft_v9 退订 OR 留存", top_k=5)
    assert retrieval and retrieval["mode"] == "hybrid"
    assert hyb_rows and hyb_rows[0]["path"] == target
    assert all("or" not in r["match"]["terms"] for r in hyb_rows)
    assert seen_vec_queries[-1] == "es_prose_sft_v9 退订 留存"

    verbatim_q = "Stripe or Adyen？"
    B.hybrid_search_page(tmp_path, verbatim_q, top_k=5)
    assert seen_vec_queries[-1] == verbatim_q


def test_ai_wiki_skill_documents_plain_keywords_no_boolean_syntax() -> None:
    """2026-12-20 (0.3.78): skills/ai-wiki/SKILL.md tells readers to pass plain keywords instead of OR/AND."""
    skill_path = Path(__file__).resolve().parents[1] / "skills" / "ai-wiki" / "SKILL.md"
    text = skill_path.read_text(encoding="utf-8")
    assert "OR" in text and "AND" in text and "plain keywords" in text.lower()


# --- inverted postings index + incremental pull memo carry-over (2026-12-23, 0.3.84) ------------


def _force_linear_index(snap: B._Snapshot, monkeypatch) -> B._SearchIndex:
    """Build a reference _SearchIndex with inverted prefilters disabled (pure linear scan)."""
    orig_sf = B._search_fields
    with monkeypatch.context() as mp:
        mp.setattr(B, "_search_fields", lambda rel, fm, body: orig_sf(rel, fm, body))
        return B._SearchIndex(snap)


def test_postings_inverted_index_avoids_unrelated_doc_scans_and_matches_linear_exactness(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-23 (0.3.84): cold postings(), camel_field_postings(), phrase_postings(), and
    camel_term_postings() use _InvertedIndex to skip unrelated docs while matching linear-scan
    scores bit-for-bit across single-field, multi-field, >1023 overflow TF, consecutive duplicates,
    1-char Latin, CJK bigrams, and mixed ASCII+CJK strings."""
    _write_concept(
        tmp_path,
        "features/alpha-core.md",
        "Alpha Core Raretoken",
        "raretoken alpha alpha alpha beta 测试验证 overflowtok " + ("overflowtok " * 1025) + "alphaBeta",
        aliases=["raretokenAlias", "alphaBeta"],
        tags=["raretoken", "alpha"],
        description="Raretoken multi-field 测试描述",
    )
    _write_concept(
        tmp_path,
        "features/beta-only.md",
        "Beta Only",
        "only body raretoken once and 独特双字 with mixed a中文b and x single char",
    )
    _write_concept(
        tmp_path,
        "features/gamma-camel.md",
        "Gamma Camel",
        "Uses gammaDelta and alphaBeta connectors in body.",
    )
    distractors = []
    for i in range(12):
        rel = f"notes/unrelated-distractor-{i:02d}.md"
        _write_concept(
            tmp_path,
            rel,
            f"Unrelated Note {i}",
            f"Ordinary placeholder content number {i} with plain prose.",
        )
        distractors.append(rel)

    B.drop_snapshots()
    snap = B._snapshot(tmp_path)
    idx = B._derived(snap, B._SearchIndex)
    ref = _force_linear_index(snap, monkeypatch)

    # Instrument a distractor's body + camel body BEFORE any cold postings lookup.
    scanned: list[str] = []

    class _ScanTrap(str):
        def __contains__(self, item: object) -> bool:
            scanned.append(str(item))
            return super().__contains__(item)

    dist_i = next(i for i, rec in enumerate(idx.records) if rec[1] == distractors[0])
    idx.fields[dist_i] = (*idx.fields[dist_i][:5], _ScanTrap(idx.fields[dist_i][5]))
    idx.camel_fields[dist_i] = (*idx.camel_fields[dist_i][:5], _ScanTrap(idx.camel_fields[dist_i][5]))

    # Cold lookups on Latin, CJK bigram, CamelCase field/phrase/term must not touch distractor body.
    assert idx.postings("raretoken") == ref.postings("raretoken")
    assert idx.postings("overflowtok") == ref.postings("overflowtok")
    assert idx.postings("alpha") == ref.postings("alpha")
    assert idx.postings("独特") == ref.postings("独特")
    assert idx.postings("不存在词") == ref.postings("不存在词")
    assert idx.camel_field_postings("alpha") == ref.camel_field_postings("alpha")
    assert idx.phrase_postings("alpha beta") == ref.phrase_postings("alpha beta")
    assert idx.camel_term_postings("gamma") == ref.camel_term_postings("gamma")
    assert scanned == [], f"inverted index must not scan unrelated distractor body: {scanned}"

    # Edge cases: 1-char Latin, mixed ASCII+CJK, non-ASCII single char, non-Latin ASCII punctuation,
    # missing Latin/camel terms, and 1-char phrase parts all match linear reference bit-for-bit.
    for term in ("x", "a中文", "中", "a-b", "absenttoken", "beta", "测试", "验证"):
        assert idx.postings(term) == ref.postings(term), term
    for phrase in ("alpha beta", "gamma delta", "x single", "missing phrase"):
        assert idx.phrase_postings(phrase) == ref.phrase_postings(phrase), phrase
    for cterm in ("alpha", "gamma", "x", "absentcamel"):
        assert idx.camel_term_postings(cterm) == ref.camel_term_postings(cterm), cterm
        assert idx.camel_field_postings(cterm) == ref.camel_field_postings(cterm), cterm

    # Full lexical scoring matches linear reference identically.
    for q in (
        "raretoken overflowtok 测试验证",
        "alpha_beta gammaDelta",
        "独特双字",
    ):
        assert B._lexical_scored(tmp_path, q, snap) == B._lexical_scored(
            tmp_path, q, B._Snapshot(
                root=snap.root,
                fingerprint=snap.fingerprint,
                okf_version=snap.okf_version,
                records=snap.records,
                began=snap.began,
                settled=snap.settled,
                derived={B._SearchIndex: ref},
            )
        ), q


def test_incremental_pull_preserves_memos_and_base_overlay_across_mutations_and_compaction(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-23 (0.3.84): incremental pulls reuse immutable base _InvertedIndex via Base+Overlay,
    preserve/delta-patch memos and characters across frontmatter-only edits, inserts, deletes,
    multi-field dead-doc skips, repeated overlay edits, and compaction without pinning old snapshots."""
    import gc
    import time as _time
    import weakref
    from types import SimpleNamespace

    clock = SimpleNamespace(
        time_ns=lambda: _time.time_ns() + 10**10,
        monotonic_ns=_time.monotonic_ns,
        monotonic=_time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)

    # Three docs with multi-field 'sharedtok' so deleting the middle one specifically exercises
    # skipping a dead base doc's multi-field extra_tfs before a surviving multi-field base doc.
    _write_concept(
        tmp_path,
        "features/doc-b-first.md",
        "Sharedtok First Doc",
        "sharedtok web_exp_exposure 支付留存 核心指标 a-b",
        tags=["sharedtok"],
    )
    _write_concept(
        tmp_path,
        "features/doc-m-middle.md",
        "Sharedtok Middle Doc",
        "sharedtok middle web_exp_exposure 支付留存 独有汉词 冷词 alphaBeta",
        tags=["sharedtok", "middle"],
    )
    _write_concept(
        tmp_path,
        "features/doc-z-last.md",
        "Sharedtok Last Doc",
        "sharedtok sharedtok last web_exp_exposure 支付留存 alphaBeta",
        tags=["sharedtok"],
        description="Sharedtok last description",
    )
    for j in range(15):
        _write_concept(
            tmp_path,
            f"notes/doc-u-unchanged-{j:02d}.md",
            f"Unchanged Distractor {j}",
            f"Completely unrelated unchanged body text {j}.",
        )
    # Tail unchanged doc shares cold CJK bigram '冷词' with deleted middle doc to guard _inv_surviving_mask.
    _write_concept(
        tmp_path,
        "notes/doc-z-tail-unchanged.md",
        "Tail Unchanged Doc",
        "Tail unchanged body containing 冷词 for cold bitmap guard.",
    )

    def take_settled_snap() -> B._Snapshot:
        return B._snapshot(tmp_path)

    B.drop_snapshots()
    snap0 = take_settled_snap()
    idx0 = B._derived(snap0, B._SearchIndex)
    # Warm all memos on snap0 (including 3-char non-indexed CJK terms to exercise _raw_cjk_memo carry-over)
    idx0.postings("sharedtok")
    idx0.postings("支付")
    idx0.postings("留存")
    idx0.postings("独有")
    idx0.postings("支付留")
    idx0.postings("独有汉")
    idx0.subphrase_weights("web exp exposure")
    idx0.subphrase_weights("a b")
    idx0.camel_field_postings("alpha")
    assert "sharedtok" in idx0.memo and "支付" in idx0.memo
    assert "支付留" in idx0._raw_cjk_memo and "独有汉" in idx0._raw_cjk_memo
    assert "web exp exposure" in idx0._sub_memo and "a b" in idx0._sub_memo

    # Pull 1: frontmatter-only change (verified timestamp toggled; searchable fields identical).
    _write_concept(
        tmp_path,
        "features/doc-z-last.md",
        "Sharedtok Last Doc",
        "sharedtok sharedtok last web_exp_exposure 支付留存 alphaBeta",
        tags=["sharedtok"],
        description="Sharedtok last description",
        verified=False,
    )
    snap1 = take_settled_snap()
    idx1 = B._derived(snap1, B._SearchIndex)
    assert idx1._inv_base is idx0._inv_base
    assert "sharedtok" in idx1.memo and "支付" in idx1.memo
    assert "web exp exposure" in idx1._sub_memo and "a b" in idx1._sub_memo
    assert idx1.memo is not idx0.memo and idx1._sub_memo is not idx0._sub_memo
    # Metadata reflects updated frontmatter even though searchable text did not change.
    metas1, _, _ = idx1.metadata_view()
    z_pos = next(i for i, rec in enumerate(idx1.records) if rec[1] == "features/doc-z-last.md")
    assert metas1[z_pos]["verification_current"] is False

    # Pull 2: insert doc sorting BEFORE all existing docs + delete multi-field middle doc + modify first doc.
    (tmp_path / "features/doc-m-middle.md").unlink()
    _write_concept(
        tmp_path,
        "analytics/doc-a-inserted.md",
        "Inserted Sharedtok Doc",
        "sharedtok inserted web_exp_exposure 支付留存 新增热词 alphaBeta",
        tags=["sharedtok"],
    )
    _write_concept(
        tmp_path,
        "features/doc-b-first.md",
        "Sharedtok First Updated",
        "sharedtok updated only no subphrase 支付变化",
        tags=["sharedtok"],
    )
    snap2 = take_settled_snap()
    idx2 = B._derived(snap2, B._SearchIndex)
    ref2 = _force_linear_index(snap2, monkeypatch)

    # Base inverted index shared zero-copy with overlay; _sub_memo & _raw_cjk_memo carried over.
    assert idx2._inv_base is idx0._inv_base
    assert idx2._inv_overlay is not None
    assert "web exp exposure" in idx2._sub_memo and "a b" in idx2._sub_memo
    assert "支付留" in idx2._raw_cjk_memo and "独有汉" in idx2._raw_cjk_memo
    # Characters updated incrementally and zero-count removed chars ('独', '有', '汉') dropped cleanly.
    assert dict(idx2.characters) == dict(ref2.characters)
    assert "独" not in idx2.characters

    # Both CJK CSR bigrams ('支付') and carried 3-char _raw_cjk_memo ('支付留') must rescore WITHOUT scanning body.
    cjk_scans: list[str] = []

    class _CjkTrap(str):
        def __contains__(self, item: object) -> bool:
            cjk_scans.append(str(item))
            return super().__contains__(item)

    z_i2 = next(i for i, rec in enumerate(idx2.records) if rec[1] == "features/doc-z-last.md")
    orig_z = idx2.fields[z_i2]
    idx2.fields[z_i2] = (*orig_z[:5], _CjkTrap(orig_z[5]))
    assert idx2.postings("支付") == ref2.postings("支付")
    assert idx2.postings("支付留") == ref2.postings("支付留")
    assert cjk_scans == [], f"post-pull CJK CSR & carried raw CJK must rescore without body scan: {cjk_scans}"
    idx2.fields[z_i2] = orig_z

    # Every postings / subphrase / camel lookup on snap2 matches linear reference bit-for-bit,
    # including cold CJK '冷词' shared between deleted base doc and the tail doc.
    for term in ("sharedtok", "middle", "inserted", "updated", "支付", "留存", "独有", "冷词", "新增", "变化"):
        assert idx2.postings(term) == ref2.postings(term), term
    for sub in ("web exp exposure", "a b"):
        s_d, s_w = idx2.subphrase_weights(sub)
        r_d, r_w = ref2.subphrase_weights(sub)
        assert dict(zip(s_d, s_w, strict=True)) == dict(zip(r_d, r_w, strict=True)), sub
    assert idx2.camel_field_postings("alpha") == ref2.camel_field_postings("alpha")
    assert idx2.phrase_postings("alpha beta") == ref2.phrase_postings("alpha beta")
    assert idx2.camel_term_postings("alpha") == ref2.camel_term_postings("alpha")

    # Pull 3: modify already-overlayed doc again, then verify no double-counting.
    _write_concept(
        tmp_path,
        "analytics/doc-a-inserted.md",
        "Inserted Sharedtok Doc V2",
        "sharedtok v2 支付留存",
        tags=["sharedtok"],
    )
    snap3 = take_settled_snap()
    idx3 = B._derived(snap3, B._SearchIndex)
    ref3 = _force_linear_index(snap3, monkeypatch)
    assert idx3._inv_base is idx0._inv_base
    assert idx3.postings("sharedtok") == ref3.postings("sharedtok")
    assert idx3.postings("inserted") == ref3.postings("inserted")
    assert idx3.postings("支付") == ref3.postings("支付")
    assert dict(idx3.characters) == dict(ref3.characters)

    # Pull 4: trigger compaction via small _INV_COMPACT_DOCS and verify fresh base + exactness.
    monkeypatch.setattr(B, "_INV_COMPACT_DOCS", 1)
    _write_concept(
        tmp_path,
        "features/doc-c-extra.md",
        "Extra Doc",
        "sharedtok extra 支付",
    )
    snap4 = take_settled_snap()
    idx4 = B._derived(snap4, B._SearchIndex)
    ref4 = _force_linear_index(snap4, monkeypatch)
    assert idx4._inv_base is not idx0._inv_base
    assert idx4._inv_overlay is None
    assert idx4.postings("sharedtok") == ref4.postings("sharedtok")
    assert idx4.postings("支付") == ref4.postings("支付")

    # GC check: idx2 (which shares idx0._inv_base) must NOT keep snap0 or idx0 alive.
    w_snap0 = weakref.ref(snap0)
    w_idx0 = weakref.ref(idx0)
    del snap0, idx0, snap1, idx1, snap3, idx3, snap4, idx4, ref2, ref3, ref4
    B.drop_snapshots()
    gc.collect()
    assert w_idx0() is None and w_snap0() is None
    # idx2 still works after snap0/idx0 were collected.
    assert len(idx2.postings("sharedtok")[0]) == 3


def test_incremental_pull_memo_carryover_thread_safety_and_fallbacks(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-23 (0.3.84): concurrent reads on previous _SearchIndex while building next snapshot
    stay thread-safe, and _INV_MAX_DOCS / _MEMO_PATCH_MAX_DOCS guardrails fall back cleanly."""
    import concurrent.futures
    import time as _time
    from types import SimpleNamespace

    clock = SimpleNamespace(
        time_ns=lambda: _time.time_ns() + 10**10,
        monotonic_ns=_time.monotonic_ns,
        monotonic=_time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)

    for i in range(5):
        _write_concept(
            tmp_path,
            f"features/conc-{i}.md",
            f"Concurrent Doc {i}",
            f"shared_token_{i} web_exp_exposure 中文测试{i} alphaBeta",
        )
    B.drop_snapshots()
    snap0 = B._snapshot(tmp_path)
    idx0 = B._derived(snap0, B._SearchIndex)

    # Hammer idx0 from reader threads while building idx1 across a live pull.
    stop_flag = [False]

    def reader() -> None:
        while not stop_flag[0]:
            for _ in range(5):
                idx0.postings("shared")
                idx0.postings("中文")
                idx0.subphrase_weights("web exp exposure")
                idx0.camel_field_postings("alpha")

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        futs = [pool.submit(reader) for _ in range(3)]
        try:
            _write_concept(
                tmp_path,
                "features/conc-0.md",
                "Concurrent Doc 0 Updated",
                "shared_token_0 updated 中文测试0 alphaBeta",
            )
            snap1 = B._snapshot(tmp_path)
            idx1 = B._derived(snap1, B._SearchIndex)
        finally:
            stop_flag[0] = True
        for f in futs:
            f.result()

    assert idx1.postings("updated")[0].tolist() == [0]

    # _INV_MAX_DOCS fallback disables inverted index cleanly without error.
    monkeypatch.setattr(B, "_INV_MAX_DOCS", 2)
    B.drop_snapshots()
    snap_fb = B._snapshot(tmp_path)
    idx_fb = B._derived(snap_fb, B._SearchIndex)
    assert idx_fb._inv_base is None
    assert len(idx_fb.postings("updated")[0]) == 1

    # _MEMO_PATCH_MAX_DOCS exceeded skips memo carry-over cleanly without error.
    monkeypatch.undo()
    monkeypatch.setattr(B, "time", clock)
    monkeypatch.setattr(B, "_MEMO_PATCH_MAX_DOCS", 0)
    B.drop_snapshots()
    s_a = B._snapshot(tmp_path)
    i_a = B._derived(s_a, B._SearchIndex)
    i_a.postings("中文")
    i_a.subphrase_weights("web exp exposure")
    _write_concept(tmp_path, "features/conc-1.md", "Bulk Edit", "changed bulk text")
    s_b = B._snapshot(tmp_path)
    i_b = B._derived(s_b, B._SearchIndex)
    assert len(i_b._sub_memo) == 0 and len(i_b._raw_cjk_memo) == 0

    # _patch_raw_cjk_memo cleanly upgrades array('H') -> array('I') when a changed doc has count > 65535.
    from array import array as _arr

    prev_cjk = [("测测", (_arr("I", [0, 2]), bytes([1 << 5, 1 << 5]), _arr("H", [3, 7])))]
    huge_body = " " + ("测测 " * 66000)
    patched = B._patch_raw_cjk_memo(
        prev_cjk,
        _arr("i", [0, -1, 2]),
        [1],
        [1],
        True,
        [("", "", "", "", "", " 测测 测测 测测 "), ("", "", "", "", "", huge_body), ("", "", "", "", "", " 测测 ")],
    )
    pdocs, pmasks, ptfs = patched["测测"]
    assert list(pdocs) == [0, 1, 2]
    assert list(pmasks) == [32, 32, 32]
    assert ptfs.typecode == "I" and list(ptfs) == [3, 66000, 7]


def test_cjk_csr_index_eliminates_cold_cjk_scans_and_matches_linear_exactness(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-27 (0.3.92): cold CJK unigram & bigram postings are served from compact _CjkCsrIndex
    with zero body scans even on high-DF/straddling bigrams, matching linear scan bit-for-bit across
    non-overlapping repeated-char runs, multi-field/overflow TF, astral surrogates, and py/np builders."""
    _write_concept(
        tmp_path,
        "features/cjk-core.md",
        "数据分析 次日入金",
        "核心数据 次日 入金 付费墙 天天 一一 一一一 一一一一 一一一一一 " + ("测验 " * 1030) + " 🚀数据分析🔥测试",
        aliases=["商业数据事实层", "入金差距"],
        tags=["数据", "入金"],
        description="次日 10点 满7天 入金差距 数据事实",
    )
    _write_concept(
        tmp_path,
        "features/cjk-single.md",
        "单字天点",
        "只有正文含 天 与 点 以及 一一一 和 付费 决策。",
    )
    # Distractor contains BOTH '业' and '数' (and '据' and '事') separately, NEVER adjacent:
    # under cjk_bm alone it was a false candidate whose body got scanned on '业数' / '据事'.
    distractors = []
    for i in range(8):
        rel = f"notes/cjk-straddle-distractor-{i:02d}.md"
        _write_concept(
            tmp_path,
            rel,
            f"业务报告 {i}",
            f"这里有 业 和 数 分开出现，还有 据 和 事 分开出现，以及 天 与 点 在第 {i} 篇。",
        )
        distractors.append(rel)

    B.drop_snapshots()
    snap = B._snapshot(tmp_path)
    idx = B._derived(snap, B._SearchIndex)
    ref = _force_linear_index(snap, monkeypatch)

    assert idx._inv_base is not None and idx._inv_base.cjk is not None

    # Trap BOTH distractor body (false candidate for '业数'/'据事' and true match for '天'/'点')
    # and cjk-core body to prove cold CJK unigrams & bigrams perform ZERO body scans.
    scanned: list[str] = []

    class _CjkScanTrap(str):
        def __contains__(self, item: object) -> bool:
            scanned.append(str(item))
            return super().__contains__(item)

    for rel in (distractors[0], "features/cjk-core.md"):
        di = next(i for i, rec in enumerate(idx.records) if rec[1] == rel)
        idx.fields[di] = (*idx.fields[di][:5], _CjkScanTrap(idx.fields[di][5]))

    for term in ("天", "点", "数据", "次日", "入金", "业数", "据事", "一一", "天天", "测验", "测试", "不存"):
        assert idx.postings(term) == ref.postings(term), term
    assert scanned == [], f"_CjkCsrIndex must serve cold CJK unigrams/bigrams with 0 body scans: {scanned}"

    # Verify NumPy and pure-Python CJK CSR builders produce identical arrays on tricky edge cases
    # including >1023, >8191, and >65535 TF overflows, multi-field hits, repeated chars, and astral chars.
    edge_fields = [
        (" 商业 ", " 🚀数据分析🔥 ", "", " 数据 ", " 一一一 一一一一 ", " " + ("测验 " * 1030) + " 一一一一一 "),
        ("", "", "", "", "", " " + ("超长 " * 66000)),
        (" ascii only ", "", "", "", "", " plain english text "),
        ("", " 天天 ", "", "", "", " " + ("高频 " * 8200) + " 天 "),
    ]
    csr_np = B._build_cjk_csr_np(edge_fields)
    csr_py = B._build_cjk_csr_py(edge_fields)
    assert csr_np.keys == csr_py.keys
    assert csr_np.p_off == csr_py.p_off
    assert csr_np.e_off == csr_py.e_off
    assert csr_np.postings == csr_py.postings
    assert csr_np.extra == csr_py.extra
    assert csr_np.extra.typecode == "I"


def test_cjk_csr_base_overlay_incremental_pulls_compaction_and_sidecar_cache(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-27 (0.3.92): _CjkCsrIndex supports zero-copy Base+Overlay across pulls (inserts,
    multi-field deletes, overlay re-edits, compaction, GC release) and atomic sidecar disk caching
    without modifying search-index-v1.idx."""
    import gc
    import time as _time
    import weakref
    from types import SimpleNamespace

    clock = SimpleNamespace(
        time_ns=lambda: _time.time_ns() + 10**10,
        monotonic_ns=_time.monotonic_ns,
        monotonic=_time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)

    _write_concept(
        tmp_path,
        "features/cjk-b-first.md",
        "支付 支付首篇",
        "支付留存 数据核心 天",
        tags=["支付"],
    )
    _write_concept(
        tmp_path,
        "features/cjk-m-middle.md",
        "支付中篇",
        "支付 支付 支付 支付留存 独有汉词 冷词 天",
        tags=["支付"],
    )
    _write_concept(
        tmp_path,
        "features/cjk-z-last.md",
        "支付尾篇",
        "支付留存 冷词 稳定数据",
        tags=["支付"],
        description="支付尾篇描述",
    )

    # Configure embed cache dir to exercise atomic sidecar cache persistence + load + invalidation + corruption.
    cache_dir = tmp_path / ".embed-cache"
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(cache_dir))
    monkeypatch.setenv("AIWIKI_EMBED_URL", "http://127.0.0.1:1/unused")
    monkeypatch.setenv("AIWIKI_EMBED_MODEL", "test-model")
    monkeypatch.setenv("AIWIKI_EMBED_KEY", "test-key")
    B._vectors._stores.clear()
    B.drop_snapshots()

    snap0 = B._snapshot(tmp_path)
    idx0 = B._derived(snap0, B._SearchIndex)
    assert idx0._inv_base is not None and idx0._inv_base.cjk is not None
    # Persist both .idx and sidecar -cjk-csr-v1.bin directly.
    B._persist_search_index_cache(tmp_path, idx0)
    B._persist_cjk_csr_cache(tmp_path, idx0)
    csr_path = B._cjk_csr_cache_path(tmp_path)
    assert csr_path is not None and csr_path.is_file()

    # Cold reload from sidecar cache must NOT invoke _build_cjk_csr!
    def _forbid_build(*_args, **_kwargs):
        raise AssertionError("_build_cjk_csr should not run on valid sidecar cache hit")

    monkeypatch.setattr(B, "_build_cjk_csr", _forbid_build)
    B.drop_snapshots()
    snap_cached = B._snapshot(tmp_path)
    idx_cached = B._derived(snap_cached, B._SearchIndex)
    assert idx_cached._inv_base is not None and idx_cached._inv_base.cjk == idx0._inv_base.cjk
    monkeypatch.undo()
    monkeypatch.setattr(B, "time", clock)
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(cache_dir))
    monkeypatch.setenv("AIWIKI_EMBED_URL", "http://127.0.0.1:1/unused")
    monkeypatch.setenv("AIWIKI_EMBED_MODEL", "test-model")
    monkeypatch.setenv("AIWIKI_EMBED_KEY", "test-key")

    # Corrupt sidecar cache (both short header AND valid 60-byte header + trailing garbage) fails open cleanly.
    valid_bytes = csr_path.read_bytes()
    csr_path.write_bytes(valid_bytes + b"\x00\x01\x02\x03")
    B.drop_snapshots()
    snap_trailing = B._snapshot(tmp_path)
    idx_trailing = B._derived(snap_trailing, B._SearchIndex)
    assert idx_trailing._inv_base is not None and idx_trailing._inv_base.cjk == idx0._inv_base.cjk
    assert idx_trailing._needs_cjk_persist is True

    csr_path.write_bytes(b"AWCK0001corrupt-truncated")
    B.drop_snapshots()
    snap_corrupt = B._snapshot(tmp_path)
    idx_corrupt = B._derived(snap_corrupt, B._SearchIndex)
    assert idx_corrupt._inv_base is not None and idx_corrupt._inv_base.cjk == idx0._inv_base.cjk

    # Re-persist valid sidecar cache, then modify a concept and confirm corpus digest invalidates stale cache.
    B._persist_cjk_csr_cache(tmp_path, idx_corrupt)
    _write_concept(
        tmp_path,
        "features/cjk-z-last.md",
        "支付尾篇",
        "支付留存 冷词 稳定数据 触发失效",
        tags=["支付"],
        description="支付尾篇描述",
    )
    B.drop_snapshots()
    snap_inval = B._snapshot(tmp_path)
    idx_inval = B._derived(snap_inval, B._SearchIndex)
    assert len(idx_inval.postings("触发")[0]) == 1
    # Restore original cjk-z-last before Pull 1 test
    _write_concept(
        tmp_path,
        "features/cjk-z-last.md",
        "支付尾篇",
        "支付留存 冷词 稳定数据",
        tags=["支付"],
        description="支付尾篇描述",
    )
    B.drop_snapshots()
    snap_corrupt = B._snapshot(tmp_path)
    idx_corrupt = B._derived(snap_corrupt, B._SearchIndex)

    # Pull 1: delete multi-field middle doc, insert new doc before all, edit first doc.
    (tmp_path / "features/cjk-m-middle.md").unlink()
    _write_concept(tmp_path, "analytics/cjk-a-ins.md", "支付新增", "支付留存 新增热词 天天", tags=["支付"])
    _write_concept(tmp_path, "features/cjk-b-first.md", "支付首篇改", "支付变化 新数据", tags=["支付"])
    snap1 = B._snapshot(tmp_path)
    idx1 = B._derived(snap1, B._SearchIndex)
    ref1 = _force_linear_index(snap1, monkeypatch)
    assert idx1._inv_base is idx_corrupt._inv_base
    assert idx1._inv_overlay is not None and idx1._inv_overlay.cjk is not None

    # Trap unchanged tail doc body to confirm cold CJK lookup on Base+Overlay does 0 body scans.
    scans: list[str] = []

    class _Trap(str):
        def __contains__(self, item: object) -> bool:
            scans.append(str(item))
            return super().__contains__(item)

    z_i = next(i for i, rec in enumerate(idx1.records) if rec[1] == "features/cjk-z-last.md")
    orig_z = idx1.fields[z_i]
    idx1.fields[z_i] = (*orig_z[:5], _Trap(orig_z[5]))
    for term in ("支付", "留存", "独有", "冷词", "新增", "变化", "天天", "天", "数据"):
        assert idx1.postings(term) == ref1.postings(term), term
    assert scans == [], f"Base+Overlay CJK CSR must not scan unchanged doc body: {scans}"
    idx1.fields[z_i] = orig_z

    # Pull 2: compaction via _INV_COMPACT_DOCS=1 + GC release of previous snapshots.
    monkeypatch.setattr(B, "_INV_COMPACT_DOCS", 1)
    _write_concept(tmp_path, "features/cjk-c-extra.md", "额外概念", "支付 额外数据")
    snap2 = B._snapshot(tmp_path)
    idx2 = B._derived(snap2, B._SearchIndex)
    ref2 = _force_linear_index(snap2, monkeypatch)
    assert idx2._inv_base is not idx_corrupt._inv_base and idx2._inv_overlay is None
    for term in ("支付", "额外", "数据", "冷词"):
        assert idx2.postings(term) == ref2.postings(term), term

    w_snap = weakref.ref(snap_corrupt)
    w_idx = weakref.ref(idx_corrupt)
    del snap0, idx0, snap_cached, idx_cached, snap_corrupt, idx_corrupt, snap2, idx2, ref1, ref2
    B.drop_snapshots()
    gc.collect()
    assert w_snap() is None and w_idx() is None
    assert len(idx1.postings("支付")[0]) == 3


def test_wide_query_bounded_topk_lexical_and_hybrid_exact_parity(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-27 (0.3.92): cached path_to_doc and mathematically exact bounded Top-K lexical/hybrid
    paths match full-materialization _lexical_scored/_rank_lexical_scored identically across >100
    wide-matching concepts, dated-series crowding & ties, RRF_LEX_SCORE_FLOOR vs inactive docs,
    low-lexical-rank vector hits, pure vector-only hits, and top_k in (5, 10, 120, None)."""
    # 1. Active identity-field exact phrase + inactive deprecated identity-field exact phrase
    _write_concept(
        tmp_path,
        "decisions/wide-target-active.md",
        "支付回调 2026 决策",
        "2026 支付回调 决策 细节 web_pay_cb",
        tags=["2026", "payments"],
    )
    _write_concept(
        tmp_path,
        "decisions/wide-target-deprecated.md",
        "支付回调 2026 决策 旧版",
        "2026 支付回调 旧版",
        status="deprecated",
        superseded_by="decisions/wide-target-active.md",
    )
    # 2. Dated-series siblings that trigger SERIES_CROWD_FLOOR (0.72) boundary + post-penalty ties
    for day in range(1, 9):
        _write_concept(
            tmp_path,
            f"metrics/daily-pay-2026-12-{day:02d}.md",
            f"支付回调 日报 2026-12-{day:02d}",
            "2026 支付回调 支付回调 指标日报",
        )
    # 3. 125 wide-matching docs sharing ubiquitous token '2026' + varying relevance so total > CANDIDATES (100)
    for i in range(125):
        extra = " 支付回调" if i < 20 else (" 回调" if i < 60 else "")
        _write_concept(
            tmp_path,
            f"notes/wide-item-{i:03d}.md",
            f"Wide Item {i:03d}",
            f"2026 general note {i}{extra} web_pay_cb a-b" if i % 5 == 0 else f"2026 general note {i}{extra}",
        )
    # 4. Pure vector-only concept (does NOT contain '2026' or '支付' or '回调')
    _write_concept(
        tmp_path,
        "references/vector-only-semantic.md",
        "Semantic Neighbor",
        "Completely distinct vocabulary for semantic vector retrieval.",
    )
    # 5. Low-lexical-rank concept (only matches ubiquitous '2026' once in long body -> ranks > 120 lexically)
    _write_concept(
        tmp_path,
        "references/low-lex-high-vec.md",
        "Low Lex High Vec",
        ("fillerword " * 120) + "2026",
    )
    # 6. Hub linking to wide-target-active to verify _attach_navigation parity
    _write_concept(
        tmp_path,
        "hubs/payments-wide-hub.md",
        "Payments Wide Hub",
        "See [target](../decisions/wide-target-active.md) and [vec](../references/vector-only-semantic.md).",
    )

    B.drop_snapshots()
    snap = B._snapshot(tmp_path)
    idx = B._derived(snap, B._SearchIndex)
    assert hasattr(idx, "path_to_doc")
    assert idx.path_to_doc == {rec[1]: i for i, rec in enumerate(idx.records)}

    def _ref_lexical_page(q: str, top_k: int | None):
        ranked = B._lexical_ranking(tmp_path, q, snap)
        rows = B._lexical_rows(ranked[:top_k], q)
        B._attach_navigation(rows, snap)
        return rows, len(ranked)

    def _ref_hybrid_page(q: str, vector: list[str], top_k: int | None):
        eff_q, _ = B._strip_boolean_operators(q)
        raw = B._lexical_scored(tmp_path, q, snap)
        ranked = B._rank_lexical_scored(raw, apply_active_quality=False)
        lex_paths = [e[4][0] for e in ranked]
        by_path = {e[4][0]: e for e in ranked}
        phrase = {e[4][0] for e in ranked if e[0]}
        top_b = max((e[5] for e in ranked), default=0.0)
        if top_b > 0.0:
            fl = top_b * B._RRF_LEX_SCORE_FLOOR
            rrf_lex = [e[4][0] for e in ranked if e[0] or e[5] >= fl]
        else:
            rrf_lex = lex_paths
        records = {rel: (fm, body) for _p, rel, fm, body, _t in snap.records}
        _m, _r, mults = idx.metadata_view()
        mp = {rec[1]: mult for rec, mult in zip(idx.records, mults, strict=True)}
        multipliers = {p: mp[p] for p in (*rrf_lex[:B._vectors.CANDIDATES], *vector[:B._vectors.CANDIDATES]) if p in mp}
        fused = B._vectors.fuse(rrf_lex, phrase, vector, eff_q, multipliers=multipliers)
        placed = set(fused)
        order = fused + [p for p in lex_paths if p not in placed]
        vrank = {p: i + 1 for i, p in enumerate(vector)}
        rows = []
        for p in order[:top_k]:
            if p in by_path:
                (row,) = B._lexical_rows([by_path[p]], q)
            elif p in records:
                row = B._vector_only_row(p, *records[p])
            else:
                continue
            row["retrieval"] = "both" if p in by_path and p in vrank else ("lexical" if p in by_path else "vector")
            if p in vrank:
                row["vector_rank"] = vrank[p]
            rows.append(row)
        B._attach_navigation(rows, snap, records)
        return rows, len(order)

    queries = [
        "支付回调 2026",
        "支付回调 2026 决策",
        "2026 支付回调 web_pay_cb",
        "2026 a-b",  # 1-token query + subphrase 'a b' -> guards dense tb & (tb - 1) (>=2 terms) check
        "2026 支付回调 指标 日报 决策 旧版 细节 恢复 失败",  # >= 9 terms (IDF coverage path)
        "2026",
    ]

    # Make sure dense accumulation path (>= _WIDE_DENSE_POSTINGS_MIN) is exercised on subphrase query too!
    monkeypatch.setattr(B, "_WIDE_DENSE_POSTINGS_MIN", 10)
    # Pure lexical path parity across top_k values
    for q in queries:
        for top_k in (5, 10, 120, None):
            got_rows, got_total = B._lexical_search_page(tmp_path, q, top_k)
            ref_rows, ref_total = _ref_lexical_page(q, top_k)
            assert got_total == ref_total, (q, top_k)
            assert got_rows == ref_rows, (q, top_k)

    # Single-term query + subphrase ('2026 a-b') must NOT add subphrase bonus when only 1 term matched.
    ab_scores = {r["path"]: r["score"] for r in B._lexical_search_page(tmp_path, "2026 a-b", None)[0]}
    base_scores = {r["path"]: r["score"] for r in B._lexical_search_page(tmp_path, "2026", None)[0]}
    assert ab_scores["notes/wide-item-000.md"] == base_scores["notes/wide-item-000.md"]

    # Hybrid path parity with a mock vector store returning vector-only + low-lexical-rank + normal hits
    fake_vector = [
        "references/low-lex-high-vec.md",
        "references/vector-only-semantic.md",
        "notes/wide-item-120.md",
        "decisions/wide-target-deprecated.md",
        "decisions/wide-target-active.md",
    ]

    class _FakeVStore:
        def ensure(self, s, _inputs, restart=True):
            return object()

        def rank(self, _index, _q):
            return list(fake_vector), None

        def state(self, _index):
            return {"model": "fake", "chunks": 1, "embedded": 1, "ready": True}

    monkeypatch.setattr(B._vectors, "store", lambda _root: _FakeVStore())
    monkeypatch.setattr(B, "_vector_view", lambda _root, _vs: (snap, object()))

    for q in queries:
        for top_k in (5, 10, 120, None):
            got_rows, got_total, got_ret = B.hybrid_search_page(tmp_path, q, top_k)
            ref_rows, ref_total = _ref_hybrid_page(q, fake_vector, top_k)
            assert got_ret is not None and got_ret["mode"] == "hybrid"
            assert got_total == ref_total, (q, top_k)
            assert got_rows == ref_rows, (q, top_k)
            # Confirm low-lexical-rank vector hit gets retrieval=='both' with real lexical score/match!
            low_row = next((r for r in got_rows if r["path"] == "references/low-lex-high-vec.md"), None)
            if low_row is not None:
                assert low_row["retrieval"] == "both"
                assert low_row["score"] is not None and "2026" in low_row["match"]["terms"]
            vec_only = next((r for r in got_rows if r["path"] == "references/vector-only-semantic.md"), None)
            if vec_only is not None:
                assert vec_only["retrieval"] == "vector" and vec_only["score"] is None


def test_cjk_csr_delete_only_persist_guard_same_size_corruption_and_idf_cov_ulp_exactness(
    tmp_path: Path, monkeypatch
) -> None:
    """2026-12-27 (0.3.92 R1 fixes):
    - R1-1: delete-only incremental pull (overlay=None, base_to_doc!=None) never persists unremapped base CSR.
    - R1-2: _load_cjk_csr_cache rejects same-size corrupted payloads (doc>=n_docs, mask==0, e_off mismatch,
      non-monotonic keys, empty p_off range) under both NumPy and pure-Python validation paths.
    - R1-3: >=9-term IDF coverage raw float matches single-rounding 0.75 + 0.25 * (midf / total_idf) bit-for-bit.
    """
    import time as _time
    from array import array as _arr
    from types import SimpleNamespace

    clock = SimpleNamespace(
        time_ns=lambda: _time.time_ns() + 10**10,
        monotonic_ns=_time.monotonic_ns,
        monotonic=_time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)

    cache_dir = tmp_path / ".embed-cache"
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(cache_dir))
    monkeypatch.setenv("AIWIKI_EMBED_URL", "http://127.0.0.1:1/unused")
    monkeypatch.setenv("AIWIKI_EMBED_MODEL", "test-model")
    monkeypatch.setenv("AIWIKI_EMBED_KEY", "test-key")
    B._vectors._stores.clear()
    B.drop_snapshots()

    _write_concept(tmp_path, "notes/a-keep.md", "保留甲", "保留甲 正文 支付", tags=["支付"])
    _write_concept(tmp_path, "notes/b-drop.md", "删掉乙", "删掉乙 独有词 支付", tags=["支付"])
    _write_concept(tmp_path, "notes/c-shift.md", "移位丙", "移位丙 尾词 支付", tags=["支付"])

    snap0 = B._snapshot(tmp_path)
    idx0 = B._derived(snap0, B._SearchIndex)
    assert idx0._needs_cjk_persist is True and idx0._cjk_persisted is False

    # R1-1: delete-only pull while previous._needs_cjk_persist=True and _cjk_persisted=False.
    (tmp_path / "notes/b-drop.md").unlink()
    snap_del = B._snapshot(tmp_path)
    idx_del = B._derived(snap_del, B._SearchIndex)
    assert idx_del._inv_overlay is None
    assert idx_del._inv_base_to_doc is not None
    assert idx_del._needs_cjk_persist is False
    csr_path = B._cjk_csr_cache_path(tmp_path)
    assert csr_path is not None
    B._persist_cjk_csr_cache(tmp_path, idx_del)
    assert not csr_path.exists(), "delete-only pull must NOT persist unremapped _inv_base.cjk"

    # Fresh cold reload after delete must work cleanly and return exact hits for surviving shifted doc.
    B.drop_snapshots()
    snap_fresh = B._snapshot(tmp_path)
    idx_fresh = B._derived(snap_fresh, B._SearchIndex)
    assert idx_fresh.postings("独有")[0].tolist() == []
    assert idx_fresh.postings("尾词")[0].tolist() == [1]

    # R1-2: write valid sidecar cache, then tamper with exact-size payloads and verify both np and py reject them.
    B._persist_cjk_csr_cache(tmp_path, idx_fresh)
    assert csr_path.is_file()
    valid_raw = csr_path.read_bytes()
    entry_keys = [B._search_entry_key(B._raw_search_inputs(r[1], r[2], r[3])) for r in idx_fresh.records]
    digest = B._cjk_csr_corpus_digest(entry_keys)
    n_docs = len(idx_fresh.fields)
    hdr_sz = B._CJK_CSR_HEADER.size
    _m, _s, _d, _nd, n_keys, n_p, n_e, _e_tc_b = B._CJK_CSR_HEADER.unpack(valid_raw[:hdr_sz])
    assert n_keys >= 2 and n_p >= 2 and n_e >= 2
    off_keys = hdr_sz
    off_po = off_keys + n_keys * 4
    off_eo = off_po + (n_keys + 1) * 4
    off_p = off_eo + (n_keys + 1) * 4
    off_e = off_p + n_p * 4

    def _corrupt_and_check(mutator) -> None:
        buf = bytearray(valid_raw)
        mutator(buf)
        assert len(buf) == len(valid_raw)
        bad_path = tmp_path / "bad-cjk.bin"
        bad_path.write_bytes(bytes(buf))
        assert B._load_cjk_csr_cache(bad_path, digest, n_docs) is None
        orig_np = B._np
        monkeypatch.setattr(B, "_np", None)
        try:
            assert B._load_cjk_csr_cache(bad_path, digest, n_docs) is None
        finally:
            monkeypatch.setattr(B, "_np", orig_np)

    # (a) Out-of-range doc ID (doc == n_docs)
    def _bad_doc(buf: bytearray) -> None:
        ps = _arr("I")
        ps.frombytes(buf[off_p:off_e])
        ps[0] = (n_docs << 16) | (ps[0] & 0xFFFF)
        buf[off_p:off_e] = ps.tobytes()

    # (b) Zero field mask (mask == 0)
    def _bad_mask(buf: bytearray) -> None:
        ps = _arr("I")
        ps.frombytes(buf[off_p:off_e])
        ps[0] = (ps[0] & ~(63 << 10)) | 1
        buf[off_p:off_e] = ps.tobytes()

    # (c) e_off mismatch: change cnt_slot=1 single-field posting to cnt_slot=0 (consumes 1 extra, breaking total)
    def _bad_eoff(buf: bytearray) -> None:
        ps = _arr("I")
        ps.frombytes(buf[off_p:off_e])
        idx_single = next(i for i, v in enumerate(ps) if (v & 0x3FF) > 0)
        ps[idx_single] &= ~0x3FF
        buf[off_p:off_e] = ps.tobytes()

    # (d) Non-monotonic keys (swap first two keys)
    def _bad_keys(buf: bytearray) -> None:
        ks = _arr("I")
        ks.frombytes(buf[off_keys:off_po])
        ks[0], ks[1] = ks[1], ks[0]
        buf[off_keys:off_po] = ks.tobytes()

    # (e) Empty key p_off range (set p_off[1] == p_off[0] == 0)
    def _bad_poff(buf: bytearray) -> None:
        po = _arr("I")
        po.frombytes(buf[off_po:off_eo])
        po[1] = 0
        buf[off_po:off_eo] = po.tobytes()

    # (f) Per-key e_off shift with identical total n_e (shifts an interior e_off[k] while keeping e_off[-1] == n_e)
    def _bad_interior_eoff(buf: bytearray) -> None:
        eo = _arr("I")
        eo.frombytes(buf[off_eo:off_p])
        # Find first interior key whose e_off can be incremented without breaking monotonicity or e_off[-1]
        for ki in range(1, len(eo) - 1):
            if eo[ki] < eo[ki + 1]:
                eo[ki] += 1
                break
        buf[off_eo:off_p] = eo.tobytes()

    for fn in (_bad_doc, _bad_mask, _bad_eoff, _bad_keys, _bad_poff, _bad_interior_eoff):
        _corrupt_and_check(fn)

    # R1-3: exact raw float bit-for-bit parity (0 ULP) on >=9-term IDF coverage query (dense & sparse).
    terms10 = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "theta", "iota", "kappa", "lambda"]
    for i in range(15):
        words = [terms10[j] for j in range(10) if ((i + 1) * (j + 1)) % (j + 3) <= 1] or ["filler"]
        _write_concept(tmp_path, f"notes/idf-{i:02d}.md", f"IDF Doc {i}", " ".join(words))
    B.drop_snapshots()
    snap_idf = B._snapshot(tmp_path)
    idx_idf = B._derived(snap_idf, B._SearchIndex)
    q10 = " ".join(terms10)
    post_list = [(t, idx_idf.postings(t)) for t in terms10]
    tot_idf = 0.0
    for _, e in post_list:
        tot_idf += e[3]
    ref_lex: dict[int, float] = {}
    ref_midf: dict[int, float] = {}
    for _t, (docs, contribs, _masks, idf) in post_list:
        for d, c in zip(docs, contribs, strict=True):
            ref_lex[d] = ref_lex.get(d, 0.0) + c
            ref_midf[d] = ref_midf.get(d, 0.0) + idf
    expected_raw = {
        idx_idf.records[d][1]: ref_lex[d] * (0.75 + 0.25 * (ref_midf[d] / tot_idf))
        for d in ref_lex
    }
    # Confirm this corpus actually exhibits ULP divergence under two-rounding (0.25 / tot_idf) * midf.
    assert any(
        ref_lex[d] * (0.75 + 0.25 * (ref_midf[d] / tot_idf)) != ref_lex[d] * (0.75 + (0.25 / tot_idf) * ref_midf[d])
        for d in ref_lex
    )
    for dense_thresh in (1, 10000):  # test both dense and sparse paths
        monkeypatch.setattr(B, "_WIDE_DENSE_POSTINGS_MIN", dense_thresh)
        got = {entry[5][0]: entry[1] for entry in B._lexical_scored(tmp_path, q10, snap_idf)}
        assert got == expected_raw, f"ULP drift on dense_thresh={dense_thresh}"
