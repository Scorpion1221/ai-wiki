from datetime import date, timedelta
from pathlib import Path

from aiwiki.engine.lint import lint


def test_lint_uses_v02_status_freshness_and_revision_verification(tmp_path: Path):
    (tmp_path / "SCHEMA.md").write_text("---\ntype: Contract\n---\n# Schema\n", encoding="utf-8")
    (tmp_path / "purpose.md").write_text("---\ntype: Contract\n---\n# Purpose\n", encoding="utf-8")
    (tmp_path / "log.md").write_text("# Log\n\n## 2026-08-13\n* **Creation**: fixture\n", encoding="utf-8")
    concepts = tmp_path / "features"
    concepts.mkdir()
    concept = concepts / "x.md"
    concept.write_text(
        """---
type: Feature
title: X
description: X.
tags: [x]
status: stable
generated: {by: process:test, at: '2026-08-13T02:00:00Z'}
verified: {by: process:audit, at: '2026-08-13T01:00:00Z'}
stale_after: 2020-01-01
sources:
  - {id: x, resource: /sources/x.txt}
---
# Summary
X.
""",
        encoding="utf-8",
    )
    (concepts / "index.md").write_text("# Feature\n\n* [X](x.md) - X.\n", encoding="utf-8")

    findings, count = lint(tmp_path)

    assert count == 1
    assert not [f for f in findings if f["check"] == "frontmatter"]
    assert any(f["check"] == "stale" for f in findings)
    assert any(f["check"] == "verification-lag" for f in findings)


def test_lint_flags_a_concept_past_the_ninety_day_default(tmp_path: Path):
    (tmp_path / "SCHEMA.md").write_text("---\ntype: Contract\n---\n# Schema\n", encoding="utf-8")
    (tmp_path / "purpose.md").write_text("---\ntype: Contract\n---\n# Purpose\n", encoding="utf-8")
    concepts = tmp_path / "features"
    concepts.mkdir()
    for name, at, stale_after in (("old", "2020-01-01T00:00:00Z", ""), ("kept", "2020-01-01T00:00:00Z",
                                                                          "stale_after: 2099-01-01\n")):
        (concepts / f"{name}.md").write_text(
            f"---\ntype: Feature\ntitle: {name}\ndescription: X.\ntags: [x]\nstatus: stable\n"
            f"generated: {{by: process:test, at: '{at}'}}\n{stale_after}"
            "sources:\n  - {id: x, resource: /sources/x.txt}\n---\n# Summary\nX.\n", encoding="utf-8")

    findings, _count = lint(tmp_path)

    stale = [f for f in findings if f["check"] == "stale"]
    assert [(f["where"], f["detail"]) for f in stale] == [
        ("features/old.md", "stale since 2020-03-31 (the 90-day default from generated.at)")]


def test_lint_uses_180_day_default_for_decision_and_contract(tmp_path: Path):
    (tmp_path / "SCHEMA.md").write_text("---\ntype: Contract\n---\n# Schema\n", encoding="utf-8")
    (tmp_path / "purpose.md").write_text("---\ntype: Contract\n---\n# Purpose\n", encoding="utf-8")
    today = date.today()
    day100 = (today - timedelta(days=100)).isoformat()
    day185 = (today - timedelta(days=185)).isoformat()
    stale_185 = (today - timedelta(days=5)).isoformat()
    stale_100_90d = (today - timedelta(days=10)).isoformat()

    fixtures = (
        ("decisions", "recent-decision.md", "Decision", day100, ""),
        ("decisions", "old-decision.md", "Decision", day185, ""),
        ("decisions", "declared-decision.md", "Decision", day100, "stale_after: 2020-01-01\n"),
        ("contracts", "old-contract.md", "Contract", day185, ""),
        ("analytics", "recent-datasource.md", "Data Source", day100, ""),
        ("analytics", "old-datasource.md", "Data Source", day185, ""),
        ("analytics", "declared-datasource.md", "Data Source", day100, "stale_after: 2020-01-01\n"),
        ("hubs", "recent-hub.md", "Hub", day100, ""),
        ("hubs", "old-hub.md", "Hub", day185, ""),
        ("features", "old-feature.md", "Feature", day100, ""),
    )
    for folder, name, ctype, gen_day, stale_after in fixtures:
        d = tmp_path / folder
        d.mkdir(exist_ok=True)
        (d / name).write_text(
            f"---\ntype: {ctype}\ntitle: {name}\ndescription: X.\ntags: [x]\nstatus: stable\n"
            f"generated: {{by: process:test, at: '{gen_day}T00:00:00Z'}}\n{stale_after}"
            "sources:\n  - {id: x, resource: /sources/x.txt}\n---\n# Summary\nX.\n",
            encoding="utf-8",
        )

    findings, _count = lint(tmp_path)
    stale = {(f["where"], f["detail"]) for f in findings if f["check"] == "stale"}
    assert stale == {
        ("decisions/old-decision.md", f"stale since {stale_185} (the 180-day default from generated.at)"),
        ("decisions/declared-decision.md", "stale since 2020-01-01"),
        ("contracts/old-contract.md", f"stale since {stale_185} (the 180-day default from generated.at)"),
        ("analytics/old-datasource.md", f"stale since {stale_185} (the 180-day default from generated.at)"),
        ("analytics/declared-datasource.md", "stale since 2020-01-01"),
        ("hubs/old-hub.md", f"stale since {stale_185} (the 180-day default from generated.at)"),
        ("features/old-feature.md", f"stale since {stale_100_90d} (the 90-day default from generated.at)"),
    }
