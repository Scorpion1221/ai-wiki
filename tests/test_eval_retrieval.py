"""Tests for the golden retrieval regression evaluator."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_retrieval.py"
SUITE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "golden_retrieval_solvely.json"
SPEC = importlib.util.spec_from_file_location("eval_retrieval", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def test_golden_suite_fixture_has_35_valid_cases() -> None:
    data = json.loads(SUITE.read_text(encoding="utf-8"))
    assert data["updated_at"] == "2026-12-06"
    cases = data["cases"]
    assert len(cases) == 35
    queries = [c["query"] for c in cases]
    assert all(isinstance(q, str) and q.strip() for q in queries)
    assert len(set(queries)) == 35
    assert all(isinstance(c["expect_any"], list) and len(c["expect_any"]) >= 1 for c in cases)
    assert all(
        isinstance(p, str) and "/" in p and p.endswith(".md")
        for c in cases
        for p in c["expect_any"]
    )
    for expected in (
        "ZeroGPT Cross check 余额 API 池",
        "Humanizer DOCX 结构化保护 protectedBlocks",
        "AI Writing request_trace_v2 复制率 评星",
        "现金流日报 Web 投放 daily_spend 对账",
        "AI Writing 三条演进路线 RSI",
    ):
        assert expected in queries


def test_evaluate_computes_recall_mrr_and_fails_on_deprecated_or_forbidden() -> None:
    cases = [
        {"domain": "a", "query": "q1", "expect_any": ["m/good.md"], "forbid_top3": ["m/bad.md"]},
        {"domain": "b", "query": "q2", "expect_any": ["m/second.md"]},
    ]

    def good_search(query: str, _k: int) -> tuple[list[dict], int]:
        if query == "q1":
            return [{"path": "m/good.md", "status": "stable", "freshness": "fresh"}], 1
        return [
            {"path": "m/other.md", "status": "stable", "freshness": "fresh"},
            {"path": "m/second.md", "status": "stable", "freshness": "fresh"},
        ], 2

    res = MOD.evaluate(cases, good_search)
    assert res["recall_at_3"] == 1.0 and res["mrr_at_5"] == 0.75
    assert res["deprecated_in_top3_rate"] == 0.0 and res["forbidden_hits"] == 0
    assert all(c["passed"] for c in res["cases"])

    def bad_search(_query: str, _k: int) -> tuple[list[dict], int]:
        return [
            {"path": "m/bad.md", "status": "deprecated", "freshness": "stale"},
            {"path": "m/good.md", "status": "stable", "freshness": "fresh"},
        ], 2

    bad = MOD.evaluate(cases[:1], bad_search)
    assert bad["deprecated_in_top3_rate"] == 1.0 and bad["forbidden_hits"] == 1
    assert bad["cases"][0]["passed"] is False
