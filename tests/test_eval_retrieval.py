"""Tests for the golden retrieval regression evaluator."""
from __future__ import annotations

import ast
import datetime
import importlib.util
import io
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "eval_retrieval.py"
SUITE = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "golden_retrieval_solvely.json"
SPEC = importlib.util.spec_from_file_location("eval_retrieval", SCRIPT)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)


def test_golden_suite_fixture_has_35_valid_cases() -> None:
    data = json.loads(SUITE.read_text(encoding="utf-8"))
    assert data["updated_at"] == "2026-12-20"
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
    by_query = {c["query"]: c for c in cases}
    for expected in (
        "ZeroGPT Cross check 余额 API 池",
        "Humanizer DOCX 结构化保护 protectedBlocks",
        "AI Writing request_trace_v2 复制率 评星",
        "现金流日报 Web 投放 daily_spend 对账",
        "AI Writing 三条演进路线 RSI",
    ):
        assert expected in by_query

    pdf_exp = by_query["PDF 拆题 超时"]["expect_any"]
    assert "risks/pdf-split-question-boundary-upstream-timeout-2026-11-19.md" not in pdf_exp
    assert set(pdf_exp) == {
        "risks/pdf-solve-aborted-rollout-and-timeout-waio-6725.md",
        "risks/cph-pdf-crop-oom-gcs-streaming-upload-waio-7339-2026-12-10.md",
    }

    klarna_exp = by_query["Klarna 结账"]["expect_any"]
    assert "experiments/eu-klarna-custom-checkout-ab-2026-11.md" not in klarna_exp
    assert set(klarna_exp) == {
        "experiments/eu-klarna-mobile-card-default-follow-up-2026-11-29.md",
        "hubs/eu-payments-checkout-hub.md",
    }

    crosscheck_exp = by_query["Detector 交叉检测 Cross_T 显示规则"]["expect_any"]
    assert "metrics/detector-crosscheck-unlock-first-pay-share-2026-11-06-to-12.md" not in crosscheck_exp
    assert set(crosscheck_exp) == {
        "decisions/detector-crosscheck-cross-t-display-owner-decisions-2026-11-20.md",
        "hubs/ai-writing-models-hub.md",
    }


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
    assert res["all_expected_stale_cases"] == 0
    assert res["all_expected_stale_queries"] == []
    assert all(c["passed"] and c["all_expected_stale"] is False for c in res["cases"])

    def bad_search(_query: str, _k: int) -> tuple[list[dict], int]:
        return [
            {"path": "m/bad.md", "status": "deprecated", "freshness": "stale"},
            {"path": "m/good.md", "status": "stable", "freshness": "fresh"},
        ], 2

    bad = MOD.evaluate(cases[:1], bad_search)
    assert bad["deprecated_in_top3_rate"] == 1.0 and bad["forbidden_hits"] == 1
    assert bad["cases"][0]["passed"] is False
    assert bad["all_expected_stale_cases"] == 0


def test_evaluate_detects_all_expected_stale_via_lookup_and_short_circuits_active() -> None:
    cases = [
        {"domain": "tutor", "query": "q_stale_missed", "expect_any": ["r/expired.md"]},
        {"domain": "pay", "query": "q_dep_and_missing", "expect_any": ["r/retired.md", "r/gone.md"]},
        {"domain": "mix", "query": "q_draft_plus_unspecified", "expect_any": ["r/draft.md", "r/default_active.md"]},
        {"domain": "hit", "query": "q_active_in_results", "expect_any": ["r/expired.md", "r/fresh_hit.md"]},
        {"domain": "reuse", "query": "q_stale_memoized", "expect_any": ["r/expired.md"]},
    ]

    def searcher(query: str, _k: int) -> tuple[list[dict], int]:
        if query == "q_active_in_results":
            return [{"path": "r/fresh_hit.md", "status": "stable", "freshness": "fresh"}], 1
        return [{"path": "r/unrelated.md", "status": "stable", "freshness": "fresh"}], 1

    meta_by_path = {
        "r/expired.md": {"status": "stable", "freshness": "stale"},
        "r/retired.md": {"status": "deprecated", "freshness": "fresh"},
        "r/gone.md": {"status": "missing", "freshness": "missing"},
        "r/draft.md": {"status": "draft", "freshness": "fresh"},
        "r/default_active.md": {"status": "stable", "freshness": "unspecified"},
    }
    calls: list[str] = []

    def lookup(path: str) -> dict | None:
        calls.append(path)
        return meta_by_path.get(path)

    report = MOD.evaluate(cases, searcher, lookup=lookup)
    assert report["all_expected_stale_cases"] == 3
    assert report["all_expected_stale_queries"] == [
        "q_stale_missed",
        "q_dep_and_missing",
        "q_stale_memoized",
    ]
    flags = {c["query"]: c["all_expected_stale"] for c in report["cases"]}
    assert flags == {
        "q_stale_missed": True,
        "q_dep_and_missing": True,
        "q_draft_plus_unspecified": False,
        "q_active_in_results": False,
        "q_stale_memoized": True,
    }
    # r/fresh_hit.md is active in search results -> zero lookup; r/expired.md memoized across 2 cases.
    assert calls == ["r/expired.md", "r/retired.md", "r/gone.md", "r/draft.md", "r/default_active.md"]

    # Even with lookup=None, if all expect_any appear in search results as stale, it is detected.
    pinned_stale = MOD.evaluate(
        [{"domain": "pay", "query": "q_pinned_stale", "expect_any": ["r/expired.md"]}],
        lambda _q, _k: ([{"path": "r/expired.md", "status": "stable", "freshness": "stale"}], 1),
    )
    assert pinned_stale["all_expected_stale_cases"] == 1
    assert pinned_stale["all_expected_stale_queries"] == ["q_pinned_stale"]
    assert pinned_stale["cases"][0]["all_expected_stale"] is True


def test_evaluate_fails_safe_on_unknown_lookup_error_or_empty_expect() -> None:
    # 1. lookup=None with unseen expect_any -> never falsely flagged
    res_no_lookup = MOD.evaluate(
        [{"domain": "a", "query": "q_unseen", "expect_any": ["r/unseen.md"]}],
        lambda _q, _k: ([{"path": "r/other.md", "status": "stable", "freshness": "fresh"}], 1),
    )
    assert res_no_lookup["all_expected_stale_cases"] == 0

    # 2. lookup raises / returns None / returns malformed dict -> fail safe (False)
    none_calls: list[str] = []

    def flaky_lookup(path: str) -> dict | None:
        if path == "r/err.md":
            raise RuntimeError("boom")
        if path == "r/malformed.md":
            return {"status": "stable"}  # missing freshness
        none_calls.append(path)
        return None

    res_flaky = MOD.evaluate(
        [
            {"domain": "a", "query": "q_err", "expect_any": ["r/err.md"]},
            {"domain": "a", "query": "q_malformed", "expect_any": ["r/malformed.md"]},
            {"domain": "a", "query": "q_none", "expect_any": ["r/none.md"]},
            {"domain": "a", "query": "q_none_repeat", "expect_any": ["r/none.md"]},
            {"domain": "a", "query": "q_empty", "expect_any": []},
        ],
        lambda _q, _k: ([{"path": "r/other.md"}], 1),
        lookup=flaky_lookup,
    )
    assert res_flaky["all_expected_stale_cases"] == 0
    assert all(c["all_expected_stale"] is False for c in res_flaky["cases"])
    assert none_calls == ["r/none.md"]

    # 3. Transient None on case 1 self-heals when case 2 observes that path active in search results
    cases_heal = [
        {"domain": "a", "query": "q1", "expect_any": ["r/healed.md"]},
        {"domain": "a", "query": "q2", "expect_any": ["r/healed.md"]},
    ]

    def heal_search(query: str, _k: int) -> tuple[list[dict], int]:
        if query == "q1":
            return [], 0
        return [{"path": "r/healed.md", "status": "stable", "freshness": "fresh"}], 1

    res_heal = MOD.evaluate(cases_heal, heal_search, lookup=lambda _p: None)
    assert res_heal["all_expected_stale_cases"] == 0
    assert res_heal["cases"][1]["passed"] is True


def test_http_lookup_parses_ls_entries_and_errors(monkeypatch) -> None:
    seen_urls: list[tuple[str, str | None]] = []

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

    responses: dict[str, object] = {
        "risks/fresh.md": {
            "items": [{"kind": "concept", "path": "risks/fresh.md", "status": "stable", "freshness": "fresh"}]
        },
        "risks/stale.md": {
            "items": [{"kind": "concept", "path": "risks/stale.md", "status": "stable", "freshness": "stale"}]
        },
        "risks/missing.md": {"items": []},
        "risks": {
            "items": [{"kind": "concept", "path": "risks/other.md", "status": "stable", "freshness": "fresh"}]
        },
        "risks/invalid.md": {"items": [{"kind": "invalid", "path": "risks/invalid.md"}]},
        "risks/404.md": urllib.error.HTTPError("http://x/ls", 404, "Not Found", {}, io.BytesIO(b"")),
        "risks/500.md": urllib.error.HTTPError("http://x/ls", 500, "Server Error", {}, io.BytesIO(b"")),
        "risks/net.md": urllib.error.URLError("connection refused"),
    }

    def fake_urlopen(req, timeout=30):
        seen_urls.append((req.full_url, req.headers.get("Authorization")))
        from urllib.parse import parse_qs, urlparse

        target = parse_qs(urlparse(req.full_url).query)["dir"][0]
        outcome = responses[target]
        if isinstance(outcome, BaseException):
            raise outcome
        return _FakeResp(json.dumps(outcome).encode("utf-8"))

    monkeypatch.setattr(MOD.urllib.request, "urlopen", fake_urlopen)

    assert MOD._http_lookup("http://127.0.0.1:8787/", "tok", "solvely-wiki", "risks/fresh.md") == {
        "status": "stable",
        "freshness": "fresh",
    }
    assert seen_urls[0][0].startswith("http://127.0.0.1:8787/ls?")
    assert "bundle=solvely-wiki" in seen_urls[0][0]
    assert seen_urls[0][1] == "Bearer tok"

    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/stale.md") == {
        "status": "stable",
        "freshness": "stale",
    }
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/missing.md") == {
        "status": "missing",
        "freshness": "missing",
    }
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks") == {
        "status": "missing",
        "freshness": "missing",
    }
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/invalid.md") == {
        "status": "invalid",
        "freshness": "invalid",
    }
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/404.md") == {
        "status": "missing",
        "freshness": "missing",
    }
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/500.md") is None
    assert MOD._http_lookup("http://127.0.0.1:8787", "tok", None, "risks/net.md") is None


def test_local_lookup_and_cli_bundle_mode_end_to_end(tmp_path: Path, capsys) -> None:
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "index.md").write_text('---\nokf_version: "0.2"\n---\n\n# Test bundle\n', encoding="utf-8")
    (bundle / "risks").mkdir()
    (bundle / "risks" / "fresh-pdf-timeout.md").write_text(
        "---\n"
        "type: Risk\n"
        "title: PDF active timeout handling\n"
        "description: Active PDF timeout risk.\n"
        "tags: [risk, pdf]\n"
        "status: stable\n"
        "stale_after: 2099-01-01\n"
        "generated: {by: process:test, at: 2026-12-01T00:00:00Z}\n"
        "sources:\n"
        "  - {id: s1, resource: /sources/s1.md.source}\n"
        "---\n\n# Summary\n\nActive PDF timeout handling guide.[^s1]\n",
        encoding="utf-8",
    )
    (bundle / "risks" / "stale-legacy.md").write_text(
        "---\n"
        "type: Risk\n"
        "title: Legacy snapshot\n"
        "description: Expired legacy snapshot.\n"
        "tags: [risk]\n"
        "status: stable\n"
        "stale_after: 2020-01-01\n"
        "generated: {by: process:test, at: 2020-01-01T00:00:00Z}\n"
        "sources:\n"
        "  - {id: s1, resource: /sources/s1.md.source}\n"
        "---\n\n# Summary\n\nExpired content.[^s1]\n",
        encoding="utf-8",
    )
    (bundle / "risks" / "retired.md").write_text(
        "---\n"
        "type: Risk\n"
        "title: Retired note\n"
        "description: Retired concept.\n"
        "tags: [risk]\n"
        "status: deprecated\n"
        "stale_after: 2099-01-01\n"
        "generated: {by: process:test, at: 2026-12-01T00:00:00Z}\n"
        "sources:\n"
        "  - {id: s1, resource: /sources/s1.md.source}\n"
        "---\n\n# Summary\n\nRetired content.[^s1]\n",
        encoding="utf-8",
    )
    (bundle / "risks" / "bad.md").write_text("not frontmatter\n", encoding="utf-8")

    assert MOD._local_lookup(bundle, "risks/fresh-pdf-timeout.md") == {
        "status": "stable",
        "freshness": "fresh",
        "stale_on": "2099-01-01",
    }
    assert MOD._local_lookup(bundle, "risks/stale-legacy.md") == {
        "status": "stable",
        "freshness": "stale",
        "stale_on": "2020-01-01",
    }
    assert MOD._local_lookup(bundle, "risks/retired.md") == {
        "status": "deprecated",
        "freshness": "fresh",
        "stale_on": "2099-01-01",
    }
    assert MOD._local_lookup(bundle, "risks/missing.md") == {"status": "missing", "freshness": "missing"}
    assert MOD._local_lookup(bundle, "risks/bad.md") == {"status": "invalid", "freshness": "invalid"}
    assert MOD._local_lookup(bundle, "../outside.md") == {"status": "invalid", "freshness": "invalid"}

    suite_path = tmp_path / "suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "cases": [
                    {"domain": "tutor", "query": "active timeout", "expect_any": ["risks/fresh-pdf-timeout.md"]},
                    {"domain": "tutor", "query": "nonexistent topic", "expect_any": ["risks/stale-legacy.md"]},
                ]
            }
        ),
        encoding="utf-8",
    )

    rc_json = MOD.main(
        ["--suite", str(suite_path), "--bundle", str(bundle), "--min-recall3", "0.5", "--json"]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["gate_passed"] is True
    assert payload["all_expected_stale_cases"] == 1
    assert payload["all_expected_stale_queries"] == ["nonexistent topic"]
    assert payload["expiring_soon_14d"] == []
    assert payload["cases"][0]["all_expected_stale"] is False
    assert payload["cases"][1]["all_expected_stale"] is True

    rc_text = MOD.main(["--suite", str(suite_path), "--bundle", str(bundle), "--min-recall3", "0.5"])
    assert rc_text == 0
    out = capsys.readouterr().out
    assert "AllExpStale=1" in out
    assert "Expiring14d=0" in out
    assert "[FIXTURE_STALE]" in out
    assert "All-expected-stale (1):" in out
    assert "nonexistent topic" in out


def test_cli_http_mode_wires_lookup_end_to_end(tmp_path: Path, monkeypatch, capsys) -> None:
    suite_path = tmp_path / "suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "cases": [
                    {"domain": "tutor", "query": "pdf timeout", "expect_any": ["risks/old.md"]},
                    {"domain": "pay", "query": "klarna", "expect_any": ["experiments/live.md"]},
                ]
            }
        ),
        encoding="utf-8",
    )

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

    ls_calls: list[str] = []

    def fake_urlopen(req, timeout=30):
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(req.full_url)
        qs = parse_qs(parsed.query)
        if parsed.path == "/search":
            q = qs["q"][0]
            if q == "klarna":
                res_item = {"path": "experiments/live.md", "status": "stable", "freshness": "fresh"}
            else:
                res_item = {"path": "risks/other.md", "status": "stable", "freshness": "fresh"}
            body = {"results": [res_item], "total": 1}
            return _FakeResp(json.dumps(body).encode("utf-8"))
        if parsed.path == "/ls":
            target = qs["dir"][0]
            ls_calls.append(target)
            body = {"items": [{"kind": "concept", "path": target, "status": "stable", "freshness": "stale"}]}
            return _FakeResp(json.dumps(body).encode("utf-8"))
        raise AssertionError(f"unexpected URL: {req.full_url}")

    monkeypatch.setenv("AIWIKI_TOKEN", "test-token")
    monkeypatch.setattr(MOD.urllib.request, "urlopen", fake_urlopen)

    rc = MOD.main(
        [
            "--suite",
            str(suite_path),
            "--endpoint",
            "http://127.0.0.1:8787",
            "--bundle-name",
            "solvely-wiki",
            "--min-recall3",
            "0.5",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["recall_at_3"] == 0.5
    assert payload["all_expected_stale_cases"] == 1
    assert payload["all_expected_stale_queries"] == ["pdf timeout"]
    assert payload["expiring_soon_14d"] == []
    assert ls_calls == ["risks/old.md"]


def test_evaluate_expiring_soon_14d_covers_expect_and_top3_without_changing_gate(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    """2026-12-21 (0.3.82): read-only expiring_soon_14d surfaces active expect_any and top3 pages
    with stale_on <= today + 14d (including default-TTL unspecified), deduplicated per (query, path),
    sorted chronologically, ignoring inactive/out-of-window/invalid dates, and leaving gate_passed intact."""
    import datetime

    ref_today = datetime.date(2026, 12, 21)
    cases = [
        {
            "domain": "monetization",
            "query": "q_both_and_top3_only",
            "expect_any": [
                "metrics/both-expiring.md",
                "metrics/both-expiring.md",  # duplicate in fixture must deduplicate
                "risks/expect-only-unseen.md",
                "decisions/safe-15d.md",
            ],
        },
        {
            "domain": "plugin",
            "query": "q_edge_boundaries",
            "expect_any": [
                "features/default-ttl-7d.md",
                "features/today-0d-still-active.md",
                "features/skew-neg1d-still-active.md",
                "features/already-stale.md",
                "features/deprecated-soon.md",
                "features/draft-soon.md",
                "features/bad-date.md",
                "features/no-stale-on.md",
            ],
        },
    ]

    def searcher(query: str, _k: int) -> tuple[list[dict], int]:
        if query == "q_both_and_top3_only":
            return [
                {
                    "path": "metrics/both-expiring.md",
                    "status": "stable",
                    "freshness": "fresh",
                    "stale_on": "2026-12-23",
                },
                {
                    "path": "risks/top3-only-6d.md",
                    "status": "stable",
                    "freshness": "fresh",
                    "stale_on": "2026-12-27",
                },
                {
                    "path": "risks/top3-stale-ignored.md",
                    "status": "stable",
                    "freshness": "stale",
                    "stale_on": "2026-12-20",
                },
                # Rank 4 (outside top3) and not in expect_any -> must NOT appear
                {
                    "path": "risks/rank4-expiring.md",
                    "status": "stable",
                    "freshness": "fresh",
                    "stale_on": "2026-12-22",
                },
            ], 4
        return [
            {
                "path": "features/default-ttl-7d.md",
                "status": "stable",
                "freshness": "unspecified",
                "stale_on": "2026-12-28",
            },
        ], 1

    lookup_data = {
        # +14d exact boundary
        "risks/expect-only-unseen.md": {"status": "stable", "freshness": "fresh", "stale_on": "2027-01-04"},
        # +15d excluded
        "decisions/safe-15d.md": {"status": "stable", "freshness": "fresh", "stale_on": "2027-01-05"},
        "features/today-0d-still-active.md": {"status": "stable", "freshness": "fresh", "stale_on": "2026-12-21"},
        "features/skew-neg1d-still-active.md": {"status": "stable", "freshness": "fresh", "stale_on": "2026-12-20"},
        "features/already-stale.md": {"status": "stable", "freshness": "stale", "stale_on": "2026-12-21"},
        "features/deprecated-soon.md": {"status": "deprecated", "freshness": "fresh", "stale_on": "2026-12-25"},
        "features/draft-soon.md": {"status": "draft", "freshness": "fresh", "stale_on": "2026-12-25"},
        "features/bad-date.md": {"status": "stable", "freshness": "fresh", "stale_on": "2026-02-30"},
        "features/no-stale-on.md": {"status": "stable", "freshness": "unspecified", "stale_on": ""},
    }
    lookup_calls: list[str] = []

    def lookup(path: str) -> dict | None:
        lookup_calls.append(path)
        return lookup_data.get(path)

    report = MOD.evaluate(cases, searcher, lookup=lookup, today=ref_today)
    assert report["recall_at_3"] == 1.0
    assert report["expiring_soon_14d"] == [
        {
            "query": "q_edge_boundaries",
            "domain": "plugin",
            "path": "features/skew-neg1d-still-active.md",
            "stale_on": "2026-12-20",
            "days_remaining": -1,
            "freshness": "fresh",
            "roles": ["expect_any"],
            "rank": None,
        },
        {
            "query": "q_edge_boundaries",
            "domain": "plugin",
            "path": "features/today-0d-still-active.md",
            "stale_on": "2026-12-21",
            "days_remaining": 0,
            "freshness": "fresh",
            "roles": ["expect_any"],
            "rank": None,
        },
        {
            "query": "q_both_and_top3_only",
            "domain": "monetization",
            "path": "metrics/both-expiring.md",
            "stale_on": "2026-12-23",
            "days_remaining": 2,
            "freshness": "fresh",
            "roles": ["expect_any", "top3"],
            "rank": 1,
        },
        {
            "query": "q_both_and_top3_only",
            "domain": "monetization",
            "path": "risks/top3-only-6d.md",
            "stale_on": "2026-12-27",
            "days_remaining": 6,
            "freshness": "fresh",
            "roles": ["top3"],
            "rank": 2,
        },
        {
            "query": "q_edge_boundaries",
            "domain": "plugin",
            "path": "features/default-ttl-7d.md",
            "stale_on": "2026-12-28",
            "days_remaining": 7,
            "freshness": "unspecified",
            "roles": ["expect_any", "top3"],
            "rank": 1,
        },
        {
            "query": "q_both_and_top3_only",
            "domain": "monetization",
            "path": "risks/expect-only-unseen.md",
            "stale_on": "2027-01-04",
            "days_remaining": 14,
            "freshness": "fresh",
            "roles": ["expect_any"],
            "rank": None,
        },
    ]
    # Paths already observed in search results must not trigger redundant lookup calls
    assert "metrics/both-expiring.md" not in lookup_calls
    assert "features/default-ttl-7d.md" not in lookup_calls

    # Verify HTTP CLI mode preserves stale_on, keeps gate_passed=True / rc=0, and renders text summary
    suite_path = tmp_path / "expiring_suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "domain": "monetization",
                        "query": "q_live",
                        "expect_any": ["metrics/soon.md", "metrics/unseen-soon.md"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    class _FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc) -> bool:
            return False

    soon_str = (datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=5)).isoformat()
    unseen_str = (datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=10)).isoformat()

    def fake_urlopen(req, timeout=30):
        from urllib.parse import parse_qs, urlparse

        parsed = urlparse(req.full_url)
        if parsed.path == "/search":
            body = {
                "results": [
                    {"path": "metrics/soon.md", "status": "stable", "freshness": "fresh", "stale_on": soon_str}
                ],
                "total": 1,
            }
            return _FakeResp(json.dumps(body).encode("utf-8"))
        if parsed.path == "/ls":
            target = parse_qs(parsed.query)["dir"][0]
            body = {
                "items": [
                    {
                        "kind": "concept",
                        "path": target,
                        "status": "stable",
                        "freshness": "fresh",
                        "stale_on": unseen_str,
                    }
                ]
            }
            return _FakeResp(json.dumps(body).encode("utf-8"))
        raise AssertionError(f"unexpected URL: {req.full_url}")

    monkeypatch.setenv("AIWIKI_TOKEN", "test-token")
    monkeypatch.setattr(MOD.urllib.request, "urlopen", fake_urlopen)

    rc_json = MOD.main(
        ["--suite", str(suite_path), "--endpoint", "http://127.0.0.1:8787", "--json"]
    )
    assert rc_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["gate_passed"] is True
    assert [(e["path"], e["roles"], e["rank"]) for e in payload["expiring_soon_14d"]] == [
        ("metrics/soon.md", ["expect_any", "top3"], 1),
        ("metrics/unseen-soon.md", ["expect_any"], None),
    ]

    rc_text = MOD.main(["--suite", str(suite_path), "--endpoint", "http://127.0.0.1:8787"])
    assert rc_text == 0
    out = capsys.readouterr().out
    assert "Expiring14d=2" in out
    assert "Expiring within 14d (2):" in out
    assert "metrics/soon.md" in out and "expect_any+top3#1" in out
    assert "metrics/unseen-soon.md" in out and "expect_any)" in out


def test_eval_retrieval_source_forbids_python311_datetime_utc() -> None:
    """scripts/eval_retrieval.py runs under macOS /usr/bin/python3 (3.9.6) in LaunchAgent auto_deploy:
    it must never reference Python 3.11+ datetime.UTC."""
    tree = ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT))
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "UTC":
            if isinstance(node.value, ast.Name) and node.value.id == "datetime":
                raise AssertionError(f"scripts/eval_retrieval.py:{node.lineno} uses Python 3.11+ datetime.UTC")
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            imported = {alias.name for alias in node.names}
            assert "UTC" not in imported, f"scripts/eval_retrieval.py:{node.lineno} imports Python 3.11+ UTC"


def test_eval_retrieval_runs_under_py39_datetime_shim(monkeypatch) -> None:
    """evaluate() must run cleanly when datetime lacks Python 3.11+ datetime.UTC."""
    py39_datetime = SimpleNamespace(
        date=datetime.date,
        datetime=datetime.datetime,
        timezone=datetime.timezone,
    )
    monkeypatch.setattr(MOD, "datetime", py39_datetime)

    soon_str = (datetime.datetime.now(datetime.UTC).date() + datetime.timedelta(days=3)).isoformat()
    cases = [{"domain": "ops", "query": "q_py39", "expect_any": ["risks/soon-py39.md"]}]

    def searcher(_query: str, _k: int) -> tuple[list[dict], int]:
        return [
            {
                "path": "risks/soon-py39.md",
                "status": "stable",
                "freshness": "fresh",
                "stale_on": soon_str,
            }
        ], 1

    report = MOD.evaluate(cases, searcher)
    assert report["recall_at_3"] == 1.0
    assert report["expiring_soon_14d"] == [
        {
            "query": "q_py39",
            "domain": "ops",
            "path": "risks/soon-py39.md",
            "stale_on": soon_str,
            "days_remaining": 3,
            "freshness": "fresh",
            "roles": ["expect_any", "top3"],
            "rank": 1,
        }
    ]
