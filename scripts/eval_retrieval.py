#!/usr/bin/env python3
"""Evaluate AI Wiki retrieval precision against a curated golden query set.

Runs against either a live HTTP mirror (``--endpoint`` + ``$AIWIKI_TOKEN`` or ``~/.ai-wiki/config.json``)
or a local OKF v0.2 bundle (``--bundle``). Computes Recall@3, Recall@5, MRR@5, Deprecated@3,
Stale@3, zero-hit rate, and latency percentiles; exits 1 when a regression threshold fails.

Usage:
    python3 scripts/eval_retrieval.py --suite tests/fixtures/golden_retrieval_solvely.json
    python3 scripts/eval_retrieval.py --suite tests/fixtures/golden_retrieval_solvely.json \\
        --endpoint https://ai-wiki.yqbqnn.com --bundle-name solvely-wiki
    python3 scripts/eval_retrieval.py --suite tests/fixtures/golden_retrieval_solvely.json \\
        --bundle /home/admin/solvely-wiki
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path


def _load_client_config() -> tuple[str | None, str | None, str | None]:
    cfg = Path.home() / ".ai-wiki" / "config.json"
    endpoint = os.environ.get("AIWIKI_ENDPOINT")
    token = os.environ.get("AIWIKI_TOKEN")
    bundle = None
    if cfg.is_file():
        try:
            data = json.loads(cfg.read_text(encoding="utf-8"))
            endpoint = endpoint or data.get("endpoint")
            token = token or data.get("token")
            bundle = data.get("bundle")
        except (OSError, ValueError):
            pass
    return endpoint, token, bundle


def _http_search(endpoint: str, token: str, bundle_name: str | None, query: str, top_k: int) -> tuple[list[dict], int]:
    params: dict[str, object] = {"q": query, "top_k": top_k}
    if bundle_name:
        params["bundle"] = bundle_name
    url = f"{endpoint.rstrip('/')}/search?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": "ai-wiki-cli/0.3.56 (+https://github.com/Scorpion1221/ai-wiki)"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - operator-supplied URL
        payload = json.loads(resp.read())
    return payload.get("results") or [], int(payload.get("total") or 0)


def _local_search(bundle_dir: Path, query: str, top_k: int) -> tuple[list[dict], int]:
    from aiwiki.service import bundle as B

    results, total, _retrieval = B.hybrid_search_page(bundle_dir, query, top_k)
    return results, total


def evaluate(cases: list[dict], searcher, *, top_k: int = 5) -> dict:
    per_case = []
    latencies: list[float] = []
    hit3 = hit5 = zero_hits = dep3 = stale3 = forbidden_hits = 0
    mrr_sum = 0.0

    for case in cases:
        query = case["query"]
        expect = set(case.get("expect_any") or [])
        forbid = set(case.get("forbid_top3") or [])
        no_dep = bool(case.get("no_deprecated_top3", True))

        t0 = time.monotonic()
        results, total = searcher(query, top_k)
        ms = round((time.monotonic() - t0) * 1000, 1)
        latencies.append(ms)

        paths = [r.get("path", "") for r in results]
        top3 = results[:3]
        top3_paths = paths[:3]

        if total == 0 or not results:
            zero_hits += 1

        rank = next((i + 1 for i, p in enumerate(paths[:5]) if p in expect), None)
        if rank is not None:
            mrr_sum += 1.0 / rank
            if rank <= 3:
                hit3 += 1
            if rank <= 5:
                hit5 += 1

        has_dep3 = any(r.get("status") == "deprecated" for r in top3)
        has_stale3 = any(r.get("freshness") == "stale" for r in top3)
        forbid_in_top3 = [p for p in top3_paths if p in forbid]
        if has_dep3:
            dep3 += 1
        if has_stale3:
            stale3 += 1
        if forbid_in_top3:
            forbidden_hits += 1

        passed = (rank is not None and rank <= 3) and not forbid_in_top3 and (not no_dep or not has_dep3)
        per_case.append({
            "query": query,
            "domain": case.get("domain", ""),
            "passed": passed,
            "rank": rank,
            "total": total,
            "ms": ms,
            "top3": [{"path": r.get("path"), "status": r.get("status"), "freshness": r.get("freshness")} for r in top3],
            "forbid_in_top3": forbid_in_top3,
            "has_deprecated_top3": has_dep3,
            "has_stale_top3": has_stale3,
        })

    n = max(1, len(cases))
    latencies.sort()
    p50 = latencies[len(latencies) // 2] if latencies else 0.0
    p95 = latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] if latencies else 0.0
    return {
        "queries": len(cases),
        "recall_at_3": round(hit3 / n, 4),
        "recall_at_5": round(hit5 / n, 4),
        "mrr_at_5": round(mrr_sum / n, 4),
        "zero_hit_rate": round(zero_hits / n, 4),
        "deprecated_in_top3_rate": round(dep3 / n, 4),
        "stale_in_top3_rate": round(stale3 / n, 4),
        "forbidden_hits": forbidden_hits,
        "p50_ms": p50,
        "p95_ms": p95,
        "cases": per_case,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--suite", required=True, help="path to golden retrieval JSON suite")
    parser.add_argument("--bundle", help="local bundle path (offline eval; skips HTTP)")
    parser.add_argument("--endpoint", help="HTTP mirror base URL (defaults to ~/.ai-wiki/config.json)")
    parser.add_argument("--bundle-name", help="bundle name for HTTP search (defaults to config)")
    parser.add_argument("--min-recall3", type=float, default=0.80, help="minimum Recall@3 to pass (default 0.80)")
    parser.add_argument("--max-deprecated3", type=float, default=0.0,
                        help="maximum share of queries with deprecated in Top-3 (default 0.0)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="print full JSON report")
    args = parser.parse_args(argv)

    suite = json.loads(Path(args.suite).read_text(encoding="utf-8"))
    cases = suite["cases"] if isinstance(suite, dict) else suite

    if args.bundle:
        bundle_dir = Path(args.bundle).expanduser().resolve()
        searcher = lambda q, k: _local_search(bundle_dir, q, k)  # noqa: E731
    else:
        cfg_ep, token, cfg_bundle = _load_client_config()
        endpoint = args.endpoint or cfg_ep
        if not endpoint or not token:
            print("ERROR: set --bundle or configure AIWIKI_ENDPOINT/AIWIKI_TOKEN (~/.ai-wiki/config.json)",
                  file=sys.stderr)
            return 2
        bname = args.bundle_name or cfg_bundle
        searcher = lambda q, k: _http_search(endpoint, token, bname, q, k)  # noqa: E731

    report = evaluate(cases, searcher)
    ok = (
        report["recall_at_3"] >= args.min_recall3
        and report["deprecated_in_top3_rate"] <= args.max_deprecated3
        and report["forbidden_hits"] == 0
    )
    report["gate_passed"] = ok

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"Golden Retrieval Eval ({report['queries']} queries): "
            f"Recall@3={report['recall_at_3']*100:.1f}% | Recall@5={report['recall_at_5']*100:.1f}% | "
            f"MRR@5={report['mrr_at_5']:.3f} | Deprecated@3={report['deprecated_in_top3_rate']*100:.1f}% | "
            f"Stale@3={report['stale_in_top3_rate']*100:.1f}% | ZeroHit={report['zero_hit_rate']*100:.1f}% | "
            f"P50={report['p50_ms']}ms P95={report['p95_ms']}ms | gate={'PASS' if ok else 'FAIL'}"
        )
        failed = [c for c in report["cases"] if not c["passed"]]
        if failed:
            print(f"Failed ({len(failed)}):")
            for c in failed:
                top3_s = ", ".join(f"{r['path']}({r['status']}/{r['freshness']})" for r in c["top3"])
                print(f"  - [{c['domain']}] {c['query']} (rank={c['rank']}) -> {top3_s}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
