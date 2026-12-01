"""Persistent read telemetry logging (AIWIKI_READ_LOG) and daily QC utilization reporting."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from aiwiki.service import read_log, vectors


def test_vectors_fuse_applies_lifecycle_multipliers() -> None:
    lexical = ["risks/old-deprecated.md", "monetization/week-to-month-plan.md"]
    vector = ["risks/old-deprecated.md", "monetization/week-to-month-plan.md"]
    ranked = vectors.fuse(
        lexical, set(), vector, "周转月包 续费率",
        multipliers={"risks/old-deprecated.md": 0.20, "monetization/week-to-month-plan.md": 1.05},
    )
    assert ranked == ["monetization/week-to-month-plan.md", "risks/old-deprecated.md"]


def test_read_log_records_search_cat_grep_links_and_omits_tokens(tmp_path: Path, monkeypatch) -> None:
    log_file = tmp_path / "read-logs" / "reads.jsonl"
    monkeypatch.setenv("AIWIKI_READ_LOG", str(log_file))

    read_log.record("search", bundle="solvely-wiki", actor="member:tester", ms=12.34, q="周转月包 续费率",
                    total=5, top1="monetization/week-to-month-plan.md", top1_status="stable",
                    top1_freshness="fresh", mode="hybrid")
    read_log.record("cat", bundle="solvely-wiki", actor="member:tester", ms=3.2,
                    path="monetization/week-to-month-plan.md", top1_status="stable", top1_freshness="fresh")

    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2
    assert lines[0]["op"] == "search" and lines[0]["actor"] == "member:tester" and lines[0]["total"] == 5
    assert lines[0]["top1"] == "monetization/week-to-month-plan.md" and lines[0]["mode"] == "hybrid"
    assert lines[1]["op"] == "cat" and lines[1]["path"] == "monetization/week-to-month-plan.md"


def test_daily_qc_grades_read_log_utilization_and_top1_quality(tmp_path: Path) -> None:
    import importlib.util

    script = Path(__file__).resolve().parents[1] / "scripts" / "daily_qc.py"
    spec = importlib.util.spec_from_file_location("daily_qc", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    now = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
    start = now - timedelta(hours=24)
    log_file = tmp_path / "reads.jsonl"
    entries = []
    for i in range(10):
        entries.append({
            "ts": (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "op": "search", "bundle": "solvely-wiki", "actor": f"agent:{i % 3}", "ms": 20.0 + i,
            "q": f"q{i}", "total": 0 if i < 4 else 5,
            "top1": "m/a.md" if i >= 4 else None,
            "top1_status": "deprecated" if i == 4 else "stable",
            "top1_freshness": "fresh",
        })
    entries.append({
        "ts": (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "op": "cat", "bundle": "solvely-wiki", "actor": "agent:0", "ms": 4.0, "path": "m/a.md",
    })
    entries.append({
        "ts": (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "op": "cat", "bundle": "solvely-wiki", "actor": "agent:0", "ms": 4.0, "path": "m/older.md",
    })
    log_file.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    facts = mod.read_facts(log_file, "solvely-wiki", start, now)
    assert facts["total"] == 11 and facts["actors"] == 3
    assert facts["zero_hits"] == 4 and facts["bad_top1"] == 1
    assert facts["uniq_concepts_24h"] == 1 and facts["uniq_concepts_30d"] == 2

    args = mod.build_parser().parse_args(["--bundle", str(tmp_path)])
    dummy = {
        "maintainer": {"runs": [], "closed": 0}, "auditor": {"runs": []},
        "queue": {"ready": 0, "over_72h": 0, "oldest_hours": None, "members_waiting": 0,
                  "member_oldest_hours": None, "needs_human": 0, "intake": 0},
        "replay": False, "reads": facts, "wiki": {"concepts": 100, "mirror_current": True, "mirror_lag_minutes": 0,
                                                  "mirror_revision": "abc", "writer_revision": "abc"},
    }
    rows = {r["check"]: r for r in mod.grade(dummy, args)}
    assert rows["读请求量"]["grade"] == "ok" and "活跃调用方 3" in rows["读请求量"]["value"]
    # 4/10 = 40% zero-hit > 30% threshold -> warn
    assert rows["检索效率"]["grade"] == "warn" and "零命中 4/10（40.0%）" in rows["检索效率"]["value"]
    assert rows["概念触达"]["grade"] == "ok" and "30d 读过 2/100 篇" in rows["概念触达"]["value"]
