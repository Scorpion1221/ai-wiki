from __future__ import annotations

import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from aiwiki.engine import document as D
from aiwiki.engine.document import DEFAULT_STALE_DAYS, concept_metadata, freshness, stale_date, trust_tier
from aiwiki.runtime import curate
from aiwiki.service import bundle as B
from aiwiki.service import ingest as I


def _concept(
    root: Path,
    name: str,
    *,
    status: str = "stable",
    verified: str = "",
    stale_after: str = "2099-01-01",
    mentions: int = 1,
) -> None:
    body = " ".join(["needle"] * mentions)
    if not (root / "index.md").is_file():
        (root / "index.md").write_text(
            '---\nokf_version: "0.2"\n---\n\n# Test bundle\n', encoding="utf-8",
        )
    (root / "topics").mkdir(parents=True, exist_ok=True)
    (root / "topics" / f"{name}.md").write_text(
        f"""---
type: Reference
title: {name}
description: Test concept
tags: [test]
status: {status}
generated: {{by: process:test, at: 2026-08-13T10:00:00Z}}
{verified}stale_after: {stale_after}
sources:
  - {{id: source-{name}, resource: /sources/{name}.md.source}}
---

# Summary

{body}
""",
        encoding="utf-8",
    )


def test_okf_v02_metadata_derivation() -> None:
    assert trust_tier({}) == "unverified"
    assert trust_tier({"verified": {"by": "process:audit"}}) == "machine-confirmed"
    assert trust_tier({"verified": [{"by": "human:owner"}]}) == "human-reviewed"
    assert freshness({}) == "unspecified"
    assert freshness({"stale_after": "2026-08-13"}, date(2026, 8, 12)) == "fresh"
    assert freshness({"stale_after": "2026-08-13"}, date(2026, 8, 13)) == "stale"


def test_the_ninety_day_default_only_ever_makes_a_concept_stale() -> None:
    """Without a valid stale_after a generation goes stale 90 days after it (the owner's one
    default for every type), but reads unspecified before that, never fresh: the default is a
    negative signal. A declared date, even an earlier or later one, always wins."""
    generated = {"generated": {"by": "process:curator", "at": "2026-08-13T23:30:00-02:00"}}  # 08-14 in UTC
    assert DEFAULT_STALE_DAYS == 90 and stale_date(generated) == date(2026, 11, 12)
    assert freshness(generated, date(2026, 8, 14)) == freshness(generated, date(2026, 11, 11)) == "unspecified"
    assert freshness(generated, date(2026, 11, 12)) == "stale"
    metadata = concept_metadata(generated)
    assert (metadata["stale_after"], metadata["stale_on"], metadata["freshness_basis"]) == ("", "2026-11-12", "default")

    declared = {**generated, "stale_after": "2027-06-30"}
    assert freshness(declared, date(2026, 12, 1)) == "fresh" and freshness(declared, date(2027, 6, 30)) == "stale"
    assert concept_metadata(declared) | {"freshness": None} == concept_metadata(declared) | {
        "freshness": None, "stale_after": "2027-06-30", "stale_on": "2027-06-30", "freshness_basis": "declared"}
    early = {**generated, "stale_after": date(2026, 9, 1)}  # a YAML date scalar
    assert freshness(early, date(2026, 9, 2)) == "stale" and concept_metadata(early)["stale_on"] == "2026-09-01"

    # An invalid stale_after (the validator reports it) or a datetime falls back to the default;
    # no usable generation either leaves freshness unspecified, never fresh.
    for broken in ("soon", "2026-02-30", datetime(2027, 1, 1, tzinfo=UTC)):
        assert concept_metadata({**generated, "stale_after": broken})["stale_on"] == "2026-11-12"
        assert freshness({**generated, "stale_after": broken}, date(2026, 9, 1)) == "unspecified"
    for none in ({}, {"generated": {"at": "2026-08-13"}}, {"generated": {"at": "2026-08-13T10:00:00"}}):
        assert freshness(none) == "unspecified"
        assert (concept_metadata(none)["stale_on"], concept_metadata(none)["freshness_basis"]) == ("", "none")


def test_decision_and_contract_default_ttl_is_180_days_and_never_fresh() -> None:
    """Decision, Contract, Data Source, and Hub concepts without a valid stale_after default to
    180 days from generated.at (UTC date); every other type keeps 90 days. Declared stale_after
    always wins, and default TTL remains a negative-only signal (unspecified before expiry, never fresh)."""
    assert D.DEFAULT_STALE_DAYS == 90
    assert D.DEFAULT_EVERGREEN_STALE_DAYS == 180
    assert D.EVERGREEN_STALE_TYPES == frozenset({"Decision", "Contract", "Data Source", "Hub"})

    base_gen = {"by": "process:curator", "at": "2026-08-13T23:30:00-02:00"}  # 2026-08-14 UTC
    for ctype in ("Decision", "Contract", "Data Source", "Hub",
                  " Decision ", " Contract ", " Data Source ", " Hub "):
        fm = {"type": ctype, "generated": base_gen}
        assert D.default_stale_days(fm) == 180
        assert stale_date(fm) == date(2027, 2, 10)  # 2026-08-14 + 180 days
        assert freshness(fm, date(2026, 11, 11)) == "unspecified"  # day 89
        assert freshness(fm, date(2026, 11, 12)) == "unspecified"  # day 90 (would be stale under 90d)
        assert freshness(fm, date(2027, 2, 9)) == "unspecified"    # day 179: never fresh by default
        assert D.is_stale(fm, date(2027, 2, 9)) is False
        assert freshness(fm, date(2027, 2, 10)) == "stale"         # day 180
        assert D.is_stale(fm, date(2027, 2, 10)) is True
        meta = concept_metadata(fm)
        assert (meta["stale_after"], meta["stale_on"], meta["freshness_basis"]) == ("", "2027-02-10", "default")

        # Declared stale_after strictly wins whether shorter or longer than 180 days.
        short = {**fm, "stale_after": "2026-10-01"}
        assert stale_date(short) == date(2026, 10, 1)
        assert freshness(short, date(2026, 9, 30)) == "fresh"
        assert freshness(short, date(2026, 10, 1)) == "stale"
        assert concept_metadata(short)["freshness_basis"] == "declared"

        long = {**fm, "stale_after": "2027-09-01"}
        assert stale_date(long) == date(2027, 9, 1)
        assert freshness(long, date(2027, 2, 10)) == "fresh"
        assert freshness(long, date(2027, 9, 1)) == "stale"
        assert concept_metadata(long)["freshness_basis"] == "declared"

        # Invalid or datetime stale_after falls back to the 180-day default.
        for broken in ("soon", "2026-02-30", datetime(2027, 1, 1, tzinfo=UTC)):
            broken_fm = {**fm, "stale_after": broken}
            assert stale_date(broken_fm) == date(2027, 2, 10)
            assert freshness(broken_fm, date(2026, 11, 12)) == "unspecified"
            assert concept_metadata(broken_fm)["freshness_basis"] == "default"

    # Every other type (including case-mismatched, spacing-mismatched, blank, or non-string) stays on 90 days.
    for other in ("Feature", "Metric", "Experiment", "Playbook", "Reference", "Risk",
                  "Monetization", "OpenQuestion", "decision", "contract", "data source",
                  "Data  Source", "DataSource", "hub", "HUB", "", None, ["Data Source"], 123):
        fm = {"type": other, "generated": base_gen}
        assert D.default_stale_days(fm) == 90
        assert stale_date(fm) == date(2026, 11, 12)
        assert freshness(fm, date(2026, 11, 12)) == "stale"

    # Calendar overflow with +180 days (where +90 days would still fit in year 9999) fails closed to None.
    for ctype in ("Decision", "Data Source", "Hub"):
        near_max = {"type": ctype, "generated": {"by": "process:curator", "at": "9999-07-05T00:00:00Z"}}
        assert stale_date(near_max) is None
        assert freshness(near_max) == "unspecified"
        assert (concept_metadata(near_max)["stale_on"], concept_metadata(near_max)["freshness_basis"]) == ("", "none")


def test_decision_default_ttl_drives_health_listing_and_search_at_day_100(tmp_path: Path) -> None:
    """At day 100 without stale_after, Decision, Data Source, and Hub stay unspecified (not stale,
    not fresh) while Feature is already stale; at day 180 evergreen types flip stale."""
    today = date.today()
    day100 = today - timedelta(days=100)
    day180 = today - timedelta(days=180)
    specs = (
        ("fresh-ref", "Reference", today - timedelta(days=100), "2099-01-01"),
        ("decision-100d", "Decision", day100, ""),
        ("datasource-100d", "Data Source", day100, ""),
        ("hub-100d", "Hub", day100, ""),
        ("feature-100d", "Feature", day100, ""),
        ("decision-180d", "Decision", day180, ""),
        ("datasource-180d", "Data Source", day180, ""),
        ("hub-180d", "Hub", day180, ""),
    )
    for name, ctype, gen_day, stale_after in specs:
        _concept(tmp_path, name, verified="verified: {by: process:audit, at: 2099-01-01T00:00:00Z}\n")
        path = tmp_path / "topics" / f"{name}.md"
        text = path.read_text(encoding="utf-8")
        text = text.replace("type: Reference\n", f"type: {ctype}\n", 1)
        text = text.replace("stale_after: 2099-01-01\n", f"stale_after: {stale_after}\n" if stale_after else "", 1)
        text = text.replace("at: 2026-08-13T10:00:00Z", f"at: {gen_day.isoformat()}T00:00:00Z", 1)
        path.write_text(text, encoding="utf-8")

    health = B.health(tmp_path)
    assert health["by_freshness"] == {"fresh": 1, "unspecified": 3, "stale": 4}
    assert health["by_freshness_basis"] == {"declared": 1, "default": 7}

    entries = {item["title"]: item for item in B.list_dir(tmp_path, "topics")}
    for name in ("decision-100d", "datasource-100d", "hub-100d"):
        assert entries[name]["freshness"] == "unspecified"
        assert entries[name]["stale_on"] == (day100 + timedelta(days=180)).isoformat()
        assert entries[name]["freshness_basis"] == "default"
    assert entries["feature-100d"]["freshness"] == "stale"
    assert entries["feature-100d"]["stale_on"] == (day100 + timedelta(days=90)).isoformat()
    for name in ("decision-180d", "datasource-180d", "hub-180d"):
        assert entries[name]["freshness"] == "stale"
        assert entries[name]["stale_on"] == (day180 + timedelta(days=180)).isoformat()

    results = B.search(tmp_path, "needle", top_k=None)
    assert results[0]["title"] == "fresh-ref" and results[0]["freshness"] == "fresh"
    assert {r["title"] for r in results[1:4]} == {"decision-100d", "datasource-100d", "hub-100d"}
    assert all(r["freshness"] == "unspecified" for r in results[1:4])
    assert {r["title"] for r in results[4:]} == {"feature-100d", "decision-180d", "datasource-180d", "hub-180d"}
    assert all(r["freshness"] == "stale" for r in results[4:])


@pytest.mark.parametrize("at", ["9999-12-30T00:00:00Z", "9999-10-03T00:00:00+00:00", "0001-01-01T00:00:00+05:00"])
def test_a_default_out_of_the_calendar_is_none_never_a_crash(tmp_path: Path, at: str) -> None:
    """A valid generated.at whose default would leave the calendar (or whose UTC date does) has no
    default: one such concept must not stop health, search, ls, cat or lint for the whole bundle."""
    from aiwiki.engine.lint import lint

    frontmatter = {"generated": {"by": "process:curator", "at": at}}
    assert (stale_date(frontmatter), freshness(frontmatter)) == (None, "unspecified")
    assert (concept_metadata(frontmatter)["stale_on"], concept_metadata(frontmatter)["freshness_basis"]) == ("", "none")
    _concept(tmp_path, "edge")
    path = tmp_path / "topics" / "edge.md"
    path.write_text(path.read_text(encoding="utf-8").replace("stale_after: 2099-01-01\n", "").replace(
        "at: 2026-08-13T10:00:00Z", f"at: '{at}'"), encoding="utf-8")
    (tmp_path / "SCHEMA.md").write_text("---\ntype: Contract\n---\n# Schema\n", encoding="utf-8")

    assert B.health(tmp_path)["by_freshness_basis"] == {"none": 1}
    assert [item["title"] for item in B.search(tmp_path, "needle", top_k=None)] == ["edge"]
    assert B.metadata_for_path(tmp_path, path)["freshness"] == "unspecified"
    assert not [finding for finding in lint(tmp_path)[0] if finding["check"] == "stale"]


def test_the_default_drives_health_ranking_and_listings(tmp_path: Path) -> None:
    """Every read surface agrees on the effective date: health counts, ls and cat metadata, and
    nothing is written to the concept. A default-basis concept reads stale past 90 days and
    unspecified before them."""
    today = date.today()
    for name, generated in (("recent", today), ("old", date(2020, 1, 1))):
        _concept(tmp_path, name, verified="verified: {by: process:audit, at: 2099-01-01T00:00:00Z}\n")
        path = tmp_path / "topics" / f"{name}.md"
        path.write_text(path.read_text(encoding="utf-8").replace("stale_after: 2099-01-01\n", "").replace(
            "at: 2026-08-13T10:00:00Z", f"at: {generated.isoformat()}T00:00:00Z"), encoding="utf-8")
    before = {path: path.read_bytes() for path in (tmp_path / "topics").glob("*.md")}

    data = B.health(tmp_path)
    assert data["by_freshness"] == {"unspecified": 1, "stale": 1}
    assert data["by_freshness_basis"] == {"default": 2}
    entries = {item["title"]: item for item in B.list_dir(tmp_path, "topics")}
    assert entries["old"] | {"freshness": "stale", "stale_after": "", "stale_on": "2020-03-31",
                             "freshness_basis": "default"} == entries["old"]
    expected = (today + timedelta(days=DEFAULT_STALE_DAYS)).isoformat()
    recent = B.metadata_for_path(tmp_path, tmp_path / "topics" / "recent.md")
    assert (recent["freshness"], recent["stale_on"], recent["freshness_basis"]) == ("unspecified", expected, "default")
    assert {path: path.read_bytes() for path in (tmp_path / "topics").glob("*.md")} == before


def test_only_freshness_orders_equal_matches_and_the_default_lifts_no_one(tmp_path: Path) -> None:
    """Equal scores, so only the knowledge rank (and then generated_at, newest first) orders them.
    A stale concept generated last still ranks below the older ones: only freshness can put it
    there. A default-basis concept within its 90 days ranks as unspecified (2), below a declared
    fresh one, never in the fresh tiers."""
    today = date.today()
    rows = (("declared", "2099-01-01", today - timedelta(days=3)),  # stable + fresh + machine-confirmed
            ("default", "", today - timedelta(days=2)),  # within its 90 days: unspecified
            ("expired", (today - timedelta(days=1)).isoformat(), today - timedelta(days=1)))  # stale, newest
    for name, stale_after, generated in rows:
        _concept(tmp_path, name, verified="verified: {by: process:audit, at: 2099-01-01T00:00:00Z}\n")
        path = tmp_path / "topics" / f"{name}.md"
        path.write_text(path.read_text(encoding="utf-8").replace(
            "stale_after: 2099-01-01\n", f"stale_after: {stale_after}\n" if stale_after else "").replace(
            "at: 2026-08-13T10:00:00Z", f"at: {generated.isoformat()}T00:00:00Z"), encoding="utf-8")

    results = B.search(tmp_path, "needle", top_k=None)

    assert [(result["title"], result["freshness"]) for result in results] == [
        ("declared", "fresh"), ("default", "unspecified"), ("expired", "stale")]
    assert results[0]["score"] > results[1]["score"] > results[2]["score"]
    assert {result["title"]: B._knowledge_rank(result) for result in results} == {
        "declared": 3, "default": 2, "expired": 0}


def test_verification_before_current_generation_is_historical_only() -> None:
    frontmatter = {
        "generated": {"by": "process:curator", "at": "2026-08-13T12:00:00Z"},
        "verified": {"by": "human:owner", "at": "2026-08-13T11:00:00Z"},
    }
    metadata = concept_metadata(frontmatter)
    assert metadata["trust"] == "human-reviewed"  # SPEC §5.3 uses all verified history
    assert metadata["verification_current"] is False
    assert metadata["verified_by"] == ["human:owner"]
    assert metadata["verified_at"] == "2026-08-13T11:00:00Z"
    assert metadata["current_verified_by"] == []
    assert metadata["current_verified_at"] == ""
    assert metadata["last_verification_at"] == "2026-08-13T11:00:00Z"

    frontmatter["verified"] = [
        {"by": "human:owner", "at": "2026-08-13T11:00:00Z"},
        {"by": "process:audit", "at": "2026-08-13T12:00:00Z"},
    ]
    assert trust_tier(frontmatter) == "human-reviewed"
    metadata = concept_metadata(frontmatter)
    assert metadata["verification_current"] is True
    assert metadata["current_verified_by"] == ["process:audit"]
    assert metadata["current_verified_at"] == "2026-08-13T12:00:00Z"


def test_entries_and_search_expose_metadata_and_rank_relevance_first(tmp_path: Path) -> None:
    _concept(tmp_path, "human", verified="verified: {by: human:owner, at: 2026-08-13T12:00:00Z}\n")
    _concept(tmp_path, "machine", verified="verified: {by: process:audit, at: 2026-08-13T11:00:00Z}\n")
    _concept(tmp_path, "unverified")
    _concept(tmp_path, "draft", status="draft", mentions=10)
    _concept(tmp_path, "stale", stale_after="2020-01-01", mentions=20)
    _concept(tmp_path, "deprecated", status="deprecated", mentions=30)

    results = B.search(tmp_path, "needle", top_k=None)
    titles = [item["title"] for item in results]
    # Deprecated stays in recall for historical lookup but never crowds out active concepts.
    assert titles[-1] == "deprecated"
    assert titles.index("human") < titles.index("machine") < titles.index("unverified")
    assert titles.index("human") < titles.index("stale") and titles.index("human") < titles.index("draft")
    human = next(item for item in results if item["title"] == "human")
    assert human | {
        "status": "stable",
        "trust": "human-reviewed",
        "freshness": "fresh",
        "generated_at": "2026-08-13T10:00:00+00:00",
        "verified_at": "2026-08-13T12:00:00+00:00",
    } == human
    entries = B.list_dir(tmp_path, "topics")
    assert all({
        "status", "trust", "freshness", "verification_current",
        "generated_at", "verified_at", "current_verified_at",
    } <= item.keys() for item in entries)


def test_search_demotes_deprecated_phrase_and_prefers_evergreen_and_newer_dated_snapshots(tmp_path: Path) -> None:
    """2026-12-01 (0.3.49): prevent deprecated/stale/older dated snapshots from crowding out
    current evergreen concepts or newer snapshots on the same topic."""
    verified = "verified: {by: process:audit, at: 2026-11-30T00:00:00Z}\n"
    _concept(tmp_path, "klarna-ab-2026-11-19", verified=verified)
    _concept(tmp_path, "klarna-ab-2026-11-29", verified=verified)
    _concept(tmp_path, "klarna-overview", verified=verified)
    _concept(tmp_path, "klarna-deprecated", status="deprecated", mentions=15)
    for name in ("klarna-ab-2026-11-19", "klarna-ab-2026-11-29", "klarna-overview", "klarna-deprecated"):
        path = tmp_path / "topics" / f"{name}.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace("needle", "klarna checkout funnel"),
            encoding="utf-8",
        )

    results = B.search(tmp_path, "klarna checkout", top_k=None)
    titles = [item["title"] for item in results]
    assert titles[-1] == "klarna-deprecated"
    assert titles.index("klarna-overview") < titles.index("klarna-ab-2026-11-19")
    assert titles.index("klarna-ab-2026-11-29") < titles.index("klarna-ab-2026-11-19")


def test_search_ranks_an_exact_phrase_first_and_explains_coverage_without_ranking_by_it(
    tmp_path: Path,
) -> None:
    """The ranking contract: a concept holding the exact phrase of a multi-term query ranks
    first; every other hit is ordered by its score, where a repeated common token saturates
    and cannot outweigh the query's other terms. ``match`` still reports phrase, coverage,
    fields and terms truthfully, but coverage only explains a hit, it is not a ranking tier."""
    _concept(tmp_path, "complete")
    _concept(tmp_path, "noisy")
    complete = tmp_path / "topics" / "complete.md"
    complete.write_text(
        complete.read_text(encoding="utf-8").replace("needle", "Named remove-AI result action"),
        encoding="utf-8",
    )
    noisy = tmp_path / "topics" / "noisy.md"
    noisy.write_text(
        noisy.read_text(encoding="utf-8").replace(
            "needle", " ".join(["AI"] * 100) + " removed obsolete copy",
        ),
        encoding="utf-8",
    )

    results = B.search(tmp_path, "remove_ai", top_k=None)

    assert [result["path"] for result in results[:2]] == [
        "topics/complete.md",
        "topics/noisy.md",
    ]
    assert results[0]["match"] == {
        "phrase": True,
        "coverage": 1.0,
        "fields": ["body"],
        "terms": ["remove", "ai"],
    }
    assert results[1]["match"]["coverage"] == 0.5
    assert results[1]["match"]["phrase"] is False


def test_search_ranks_an_exact_phrase_above_a_higher_scoring_hit_without_it(tmp_path: Path) -> None:
    """Identity-field exact phrase (path/title/aliases) is a ranking tier, not only a score bonus:
    a concept holding the exact multi-term phrase in an identity field ranks above one that scores
    higher by repeating every term without forming the phrase, whereas a body-only phrase keeps
    ``match.phrase=True`` and its score bonus without overriding a higher-scoring concept."""
    for n in range(40):  # unrelated concepts make all three terms rare, so the lexical score counts
        _concept(tmp_path, f"background-{n}")
    _concept(tmp_path, "phrase")
    _concept(tmp_path, "body-phrase")
    _concept(tmp_path, "ai-copy-and-remove")
    filler_aliases = ", ".join(f"filler-entry-{i}" for i in range(40))
    phrase = tmp_path / "topics" / "phrase.md"
    phrase.write_text(
        phrase.read_text(encoding="utf-8")
        .replace(
            "tags: [test]",
            f'aliases: [{filler_aliases}, "Named remove-AI copy"]\ntags: [test]',
        )
        .replace("needle", "Other notes follow. " * 20),
        encoding="utf-8",
    )
    body_phrase = tmp_path / "topics" / "body-phrase.md"
    body_phrase.write_text(
        body_phrase.read_text(encoding="utf-8").replace(
            "needle", "Named remove-AI copy. " + "Other notes follow. " * 20,
        ),
        encoding="utf-8",
    )
    scattered = tmp_path / "topics" / "ai-copy-and-remove.md"
    scattered.write_text(
        scattered.read_text(encoding="utf-8")
        .replace("title: ai-copy-and-remove", "title: AI copy and remove")
        .replace("description: Test concept", "description: AI copy and remove")
        .replace(
            "tags: [test]",
            'aliases: ["AI copy and remove"]\ntags: [ai, copy, remove]',
        )
        .replace("needle", "Copy the AI text to remove it. " * 10),
        encoding="utf-8",
    )

    results = B.search(tmp_path, "remove ai copy", top_k=None)

    assert [result["path"] for result in results] == [
        "topics/phrase.md",
        "topics/ai-copy-and-remove.md",
        "topics/body-phrase.md",
    ]
    assert [(result["match"]["phrase"], result["match"]["coverage"]) for result in results] == [
        (True, 1.0),
        (False, 1.0),
        (True, 1.0),
    ]
    assert results[0]["score"] < results[1]["score"]


def test_search_filler_bigrams_of_a_question_do_not_outrank_its_distinctive_term(tmp_path: Path) -> None:
    """A natural CJK question yields bigrams that straddle words (``结多``, ``少天`` of
    ``冻结多少天``). A long concept matching only those fillers covers more of the query than a
    short one matching the distinctive ``冻结``, yet must rank below it: a bigram that holds few
    of its characters' uses in the bundle is weighted down. Coverage is still reported as is."""
    _concept(tmp_path, "freeze-rule")
    _concept(tmp_path, "long-notes")
    for n in range(8):  # ordinary words that use the filler bigrams' characters elsewhere
        _concept(tmp_path, f"background-{n}")
        background = tmp_path / "topics" / f"background-{n}.md"
        background.write_text(background.read_text(encoding="utf-8").replace(
            "needle", "结果 很多 减少 今天"), encoding="utf-8")
    rule = tmp_path / "topics" / "freeze-rule.md"
    rule.write_text(rule.read_text(encoding="utf-8").replace("needle", "订阅冻结的规则"), encoding="utf-8")
    notes = tmp_path / "topics" / "long-notes.md"
    notes.write_text(notes.read_text(encoding="utf-8").replace(
        "needle", "总结多少天，" * 3 + "说明 记录 内容 " * 20), encoding="utf-8")

    results = B.search(tmp_path, "冻结多少天", top_k=None)

    assert [result["path"] for result in results] == ["topics/freeze-rule.md", "topics/long-notes.md"]
    assert [(result["match"]["phrase"], result["match"]["coverage"]) for result in results] == [
        (False, 0.25), (False, 0.75)]
    assert results[0]["match"]["terms"] == ["冻结"]
    assert results[1]["match"]["terms"] == ["结多", "多少", "少天"]


def test_search_uses_latin_word_boundaries_and_exposes_match_reason(tmp_path: Path) -> None:
    _concept(tmp_path, "cache-details")
    concept = tmp_path / "topics" / "cache-details.md"
    concept.write_text(
        concept.read_text(encoding="utf-8")
        .replace("title: cache-details", "title: Cache details")
        .replace("needle", "Operational details remain documented"),
        encoding="utf-8",
    )

    assert B.search(tmp_path, "ai", top_k=None) == []
    hit = B.search(tmp_path, "cache", top_k=None)[0]
    assert hit["match"]["coverage"] == 1.0
    assert hit["match"]["fields"] == ["path", "title"]
    assert hit["match"]["terms"] == ["cache"]


def test_absolute_bundle_links_and_log_prefixed_concepts_are_read(tmp_path: Path) -> None:
    _concept(tmp_path, "one")
    _concept(tmp_path, "two")
    _concept(tmp_path, "log-history")
    one = tmp_path / "topics" / "one.md"
    one.write_text(
        one.read_text(encoding="utf-8").replace("needle", "[Two](/topics/two.md)"),
        encoding="utf-8",
    )

    graph = B.links(tmp_path, "topics/one.md")
    assert [item["path"] for item in graph["outbound"]] == ["topics/two.md"]
    assert any(item["path"] == "topics/log-history.md" for item in B.search(tmp_path, "needle"))


def test_invalid_frontmatter_never_fails_open_as_stable(tmp_path: Path) -> None:
    _concept(tmp_path, "valid")
    broken = tmp_path / "topics" / "broken.md"
    broken.write_text("---\ntype: [unterminated\n---\nneedle\n", encoding="utf-8")

    assert [item["path"] for item in B.search(tmp_path, "needle")] == ["topics/valid.md"]
    assert B.health(tmp_path)["concepts"] == 1
    by_path = {item["path"]: item for item in B.list_dir(tmp_path, "topics")}
    assert by_path["topics/broken.md"]["kind"] == "invalid"


def test_profile_invalid_and_legacy_concepts_are_never_read_as_facts(tmp_path: Path) -> None:
    _concept(tmp_path, "valid")
    current = tmp_path / "topics" / "missing-status.md"
    current.write_text(
        """---
type: Feature
title: Missing status
description: released current fact
tags: [release]
generated: {by: process:test, at: 2026-08-13T00:00:00Z}
verified: {by: human:owner, at: 2026-08-13T01:00:00Z}
stale_after: 2099-01-01
sources: [{id: release, resource: https://example.com/release}]
---
# Summary

released current fact
""",
        encoding="utf-8",
    )
    legacy = tmp_path / "topics" / "legacy.md"
    legacy.write_text(
        """---
type: Feature
title: Legacy
description: legacy released fact
tags: [release]
status: canonical
timestamp: 2026-08-13
sources: [sources/legacy.md]
---
# Summary

legacy released fact
""",
        encoding="utf-8",
    )

    assert B.search(tmp_path, "released") == []
    assert B.metadata_for_path(tmp_path, current) is None
    entries = {entry["path"]: entry for entry in B.list_dir(tmp_path, "topics")}
    assert entries["topics/missing-status.md"]["kind"] == "invalid"
    assert entries["topics/legacy.md"]["kind"] == "invalid"
    assert B.health(tmp_path)["concepts"] == 1


def test_non_v02_bundle_exposes_no_concepts_or_trust_metadata(tmp_path: Path) -> None:
    _concept(tmp_path, "valid")
    concept = tmp_path / "topics" / "valid.md"
    (tmp_path / "index.md").write_text(
        '---\nokf_version: "0.1"\n---\n\n# Legacy bundle\n', encoding="utf-8",
    )

    assert list(B.concepts(tmp_path)) == []
    assert B.search(tmp_path, "needle") == []
    assert B.grep(tmp_path, "needle") == []
    assert B.health(tmp_path)["concepts"] == 0
    assert B.metadata_for_path(tmp_path, concept) is None
    assert B.list_dir(tmp_path, "topics")[0]["kind"] == "invalid"
    with pytest.raises(FileNotFoundError):
        B.links(tmp_path, "topics/valid.md")


def test_list_dir_rejects_parent_absolute_and_symlink_escape(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    outside = tmp_path / "outside"
    bundle.mkdir()
    outside.mkdir()
    (outside / "secret.md").write_text("secret", encoding="utf-8")
    (bundle / "escape").symlink_to(outside, target_is_directory=True)

    for escaped in ("..", str(outside), "escape"):
        with pytest.raises(ValueError):
            B.list_dir(bundle, escaped)
    assert B.list_dir(bundle) == []  # the escaping symlink is not followed or exposed


def test_git_component_is_private_on_every_bundle_read_path(tmp_path: Path) -> None:
    _concept(tmp_path, "valid")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("P0_GIT_SENTINEL", encoding="utf-8")

    with pytest.raises(ValueError):
        B.safe_resolve(tmp_path, ".git/config")
    with pytest.raises(ValueError):
        B.list_dir(tmp_path, ".git", show_all=True)
    assert all(".git" not in item["path"] for item in B.list_dir(
        tmp_path, recursive=True, show_all=True,
    ))
    assert B.search(tmp_path, "P0_GIT_SENTINEL") == []
    assert B.grep(tmp_path, "P0_GIT_SENTINEL") == []


def test_all_read_surfaces_ignore_symlinked_concept_content(tmp_path: Path) -> None:
    sentinel = "P0_EXTERNAL_SENTINEL"
    bundle = tmp_path / "bundle"
    outside = tmp_path / "outside"
    bundle.mkdir()
    _concept(bundle, "valid")
    outside.mkdir()
    external = outside / "external.md"
    external.write_text(
        f"""---
type: Feature
title: {sentinel}
description: {sentinel}
tags: [secret]
status: stable
generated: {{by: process:test, at: 2026-08-13T00:00:00Z}}
verified: {{by: human:owner, at: 2026-08-13T01:00:00Z}}
stale_after: 2099-01-01
sources: [{{id: secret, resource: https://example.com/secret}}]
---
# Summary

{sentinel}
""",
        encoding="utf-8",
    )
    leaked = bundle / "topics" / "leaked.md"
    leaked.symlink_to(external)
    internal_alias = bundle / "topics" / "alias.md"
    internal_alias.symlink_to(bundle / "topics" / "valid.md")

    assert [rel for _path, rel in B.concepts(bundle)] == ["topics/valid.md"]
    assert B.search(bundle, sentinel) == []
    assert B.grep(bundle, sentinel) == []
    assert B.health(bundle)["concepts"] == 1
    assert {item["path"] for item in B.list_dir(bundle, "topics")} == {"topics/valid.md"}
    assert B.metadata_for_path(bundle, leaked) is None
    assert B.metadata_for_path(bundle, internal_alias) is None
    for link in ("topics/leaked.md", "topics/alias.md"):
        with pytest.raises(ValueError):
            B.safe_resolve(bundle, link)
        with pytest.raises(ValueError):
            B.links(bundle, link)


def test_symlinked_root_version_marker_cannot_enable_bundle_reads(tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    outside = tmp_path / "outside"
    bundle.mkdir()
    outside.mkdir()
    external_index = outside / "index.md"
    external_index.write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
    (bundle / "index.md").symlink_to(external_index)
    (bundle / "topics").mkdir()
    concept = bundle / "topics" / "x.md"
    concept.write_text(
        """---
type: Feature
title: X
description: needle
tags: [x]
status: draft
generated: {by: process:test, at: 2026-08-13T00:00:00Z}
sources: [{id: x, resource: https://example.com/x}]
---
# Summary
needle
""",
        encoding="utf-8",
    )

    assert B.health(bundle)["okf_version"] == ""
    assert B.health(bundle)["concepts"] == 0
    assert B.search(bundle, "needle") == []


def test_health_reports_version_counts_and_git_revision(tmp_path: Path) -> None:
    (tmp_path / "index.md").write_text(
        '---\nokf_version: "0.2"\n---\n\n# Test bundle\n', encoding="utf-8")
    _concept(tmp_path, "machine", verified="verified: {by: process:audit, at: 2026-08-13T11:00:00Z}\n")
    _concept(tmp_path, "stale", stale_after="2020-01-01")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=tmp_path, check=True)

    data = B.health(tmp_path)
    assert data["okf_version"] == "0.2"
    assert data["concepts"] == 2
    assert data["by_trust"] == {"machine-confirmed": 1, "unverified": 1}
    assert data["by_freshness"] == {"fresh": 1, "stale": 1}
    assert data["by_freshness_basis"] == {"declared": 2}
    assert data["git_revision"] == subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=tmp_path, text=True,
    ).strip()


def test_scaffold_is_okf_v02(tmp_path: Path) -> None:
    target = tmp_path / "new-kb"
    B.scaffold(target, "new-kb")

    assert B.parse((target / "index.md").read_text())[0] == {"okf_version": "0.2"}
    assert B.parse((target / "purpose.md").read_text())[0] == {"type": "Contract"}
    assert B.parse((target / "SCHEMA.md").read_text())[0] == {"type": "Contract"}


def test_commit_scaffold_initializes_independent_clean_repository(tmp_path: Path) -> None:
    target = tmp_path / "new-kb"
    B.scaffold(target, "new-kb")

    result = B.commit_scaffold(target, "new-kb")

    assert result["initialized"] is True and result["commit"]
    assert subprocess.check_output(
        ["git", "-C", str(target), "status", "--porcelain"], text=True,
    ).strip() == ""
    assert subprocess.check_output(
        ["git", "-C", str(target), "ls-files"], text=True,
    ).splitlines() == [".gitignore", "SCHEMA.md", "index-meta.yaml", "index.md", "log.md", "purpose.md"]


def test_commit_scaffold_supports_git_without_init_branch_flag(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "legacy-git-kb"
    B.scaffold(target, "legacy-git-kb")
    real_run = subprocess.run

    def legacy_git(command, **kwargs):
        if command[:2] == ["git", "init"]:
            assert "-b" not in command and "--initial-branch" not in command
            command = ["git", "-c", "init.defaultBranch=legacy-default", *command[1:]]
        return real_run(command, **kwargs)

    monkeypatch.setattr(B.subprocess, "run", legacy_git)
    result = B.commit_scaffold(target, "legacy-git-kb")
    assert result["initialized"] is True and result["commit"]
    assert subprocess.check_output(
        ["git", "-C", str(target), "branch", "--show-current"], text=True,
    ).strip() == "main"


def test_commit_scaffold_isolates_bundle_from_enclosing_repository(tmp_path: Path) -> None:
    root = tmp_path / "bundles"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    (root / "README").write_text("bundles\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "README"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "base"], check=True)
    parent_head = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
    ).strip()
    target = root / "new-kb"
    B.scaffold(target, "new-kb")

    result = B.commit_scaffold(target, "new-kb")

    assert result["initialized"] is True and result["repository"] == str(target)
    assert (target / ".git").is_dir()
    assert subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain"], text=True,
    ).strip() == ""
    assert subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
    ).strip() == parent_head
    assert "index.md" in subprocess.check_output(
        ["git", "-C", str(target), "show", "--pretty=format:", "--name-only", "HEAD"], text=True,
    ).splitlines()


def test_created_bundle_first_ingest_has_clean_git_preflight(tmp_path: Path) -> None:
    target = tmp_path / "new-kb"
    B.scaffold(target, "new-kb")
    B.commit_scaffold(target, "new-kb")

    job, duplicate = I.receive_source(target, b"first evidence\n", filename="first.md")
    root = curate._repo_root(target)
    assert root == target and duplicate is False and job["status"] == "queued"
    curate._exclude_inbox(root, target)

    # The first job JSON and inbox source are operational, not knowledge changes;
    # curate.run's real Git-mode clean-tree gate therefore accepts this bundle.
    assert curate._working_files(root) == []


def test_lexical_search_decrowds_dated_series_without_affecting_explicit_date_queries(tmp_path: Path) -> None:
    """2026-12-12: pure lexical search applies the same dated-series de-crowding as hybrid fusion
    so multiple daily snapshots do not crowd out a distinct policy doc on generic topic queries,
    while explicit-date queries keep unpenalized rankings."""
    verified = "verified: {by: process:audit, at: 2026-12-10T00:00:00Z}\n"
    for slug in (
        "web-ads-daily-spend-handoff-2026-12-07-waio-6952",
        "web-ads-daily-spend-handoff-2026-12-08-waio-7144",
        "web-ads-daily-spend-handoff-2026-12-09-waio-7308",
    ):
        _concept(tmp_path, slug, verified=verified, mentions=12)
        p = tmp_path / "topics" / f"{slug}.md"
        p.write_text(
            p.read_text(encoding="utf-8")
            .replace(f"title: {slug}", f"title: Cashflow daily spend handoff {slug[-10:]}")
            .replace("needle", "cashflow spend reconciliation handoff report"),
            encoding="utf-8",
        )
    _concept(tmp_path, "web-spend-reconciliation-gate-2026-12-01", verified=verified, mentions=2)
    policy = tmp_path / "topics" / "web-spend-reconciliation-gate-2026-12-01.md"
    policy.write_text(
        policy.read_text(encoding="utf-8")
        .replace("title: web-spend-reconciliation-gate-2026-12-01", "title: Spend reconciliation gate")
        .replace("needle", "cashflow spend reconciliation policy"),
        encoding="utf-8",
    )

    generic = B.search(tmp_path, "cashflow spend reconciliation", top_k=None)
    generic_paths = [r["path"] for r in generic]
    assert "topics/web-spend-reconciliation-gate-2026-12-01.md" in generic_paths[:2]
    assert all(a["score"] >= b["score"] for a, b in zip(generic, generic[1:], strict=False))

    dated = B.search(tmp_path, "cashflow spend reconciliation 2026-12-08", top_k=None)
    dated_paths = [r["path"] for r in dated]
    assert dated_paths[0] == "topics/web-ads-daily-spend-handoff-2026-12-08-waio-7144.md"
    assert dated_paths[:3] == [
        "topics/web-ads-daily-spend-handoff-2026-12-08-waio-7144.md",
        "topics/web-ads-daily-spend-handoff-2026-12-09-waio-7308.md",
        "topics/web-ads-daily-spend-handoff-2026-12-07-waio-6952.md",
    ]
