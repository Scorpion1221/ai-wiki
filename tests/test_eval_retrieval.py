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


def test_golden_suite_fixture_has_30_valid_cases() -> None:
    data = json.loads(SUITE.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 30
    assert all(isinstance(c["query"], str) and c["query"].strip() for c in cases)
    assert all(isinstance(c["expect_any"], list) and len(c["expect_any"]) >= 1 for c in cases)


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
