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
import datetime
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_ACTIVE_FRESHNESS = frozenset({"fresh", "unspecified"})
_HTTP_USER_AGENT = "ai-wiki-cli/0.3.60 (+https://github.com/Scorpion1221/ai-wiki)"
EXPIRY_WARNING_DAYS = 14
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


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
    headers = {"User-Agent": _HTTP_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - operator-supplied URL
        payload = json.loads(resp.read())
    return payload.get("results") or [], int(payload.get("total") or 0)


def _normalize_meta(meta: object) -> dict[str, str] | None:
    if not isinstance(meta, dict):
        return None
    status = meta.get("status")
    freshness = meta.get("freshness")
    if not isinstance(status, str) or not isinstance(freshness, str):
        return None
    out = {"status": status, "freshness": freshness}
    stale_on = meta.get("stale_on")
    if isinstance(stale_on, str):
        cleaned = stale_on.strip()
        if cleaned:
            out["stale_on"] = cleaned
    return out


def _is_active_meta(meta: dict[str, str] | None) -> bool:
    if not isinstance(meta, dict):
        return False
    return meta.get("status") == "stable" and meta.get("freshness") in _ACTIVE_FRESHNESS


def _parse_stale_on(meta: dict[str, str] | None) -> datetime.date | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("stale_on")
    if not isinstance(raw, str) or not _ISO_DATE_RE.match(raw):
        return None
    try:
        return datetime.date.fromisoformat(raw)
    except ValueError:
        return None


def _days_until_stale(
    meta: dict[str, str] | None,
    ref_today: datetime.date,
    window_days: int,
) -> int | None:
    if not _is_active_meta(meta):
        return None
    stale_date = _parse_stale_on(meta)
    if stale_date is None:
        return None
    days_remaining = (stale_date - ref_today).days
    return days_remaining if days_remaining <= window_days else None


def _resolve_meta(
    path: str,
    meta_cache: dict[str, dict[str, str] | None],
    lookup,
) -> dict[str, str] | None:
    if path in meta_cache:
        return meta_cache[path]
    if lookup is None:
        return None
    try:
        raw = lookup(path)
    except Exception:
        raw = None
    norm = _normalize_meta(raw)
    meta_cache[path] = norm
    return norm


def _http_lookup(endpoint: str, token: str, bundle_name: str | None, path: str) -> dict[str, str] | None:
    params: dict[str, object] = {"dir": path}
    if bundle_name:
        params["bundle"] = bundle_name
    url = f"{endpoint.rstrip('/')}/ls?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": _HTTP_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - operator-supplied URL
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {"status": "missing", "freshness": "missing"}
        return None
    except (urllib.error.URLError, OSError, ValueError):
        return None
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return None
    if not items:
        return {"status": "missing", "freshness": "missing"}
    item = next((entry for entry in items if isinstance(entry, dict) and entry.get("path") == path), None)
    if item is None:
        return {"status": "missing", "freshness": "missing"}
    if item.get("kind") != "concept":
        return {"status": str(item.get("kind") or "invalid"), "freshness": "invalid"}
    return _normalize_meta(item)


def _local_search(bundle_dir: Path, query: str, top_k: int) -> tuple[list[dict], int]:
    from aiwiki.service import bundle as B

    results, total, _retrieval = B.hybrid_search_page(bundle_dir, query, top_k)
    return results, total


def _local_lookup(bundle_dir: Path, path: str) -> dict[str, str] | None:
    from aiwiki.service import bundle as B

    try:
        resolved = B.safe_resolve(bundle_dir, path)
    except ValueError:
        return {"status": "invalid", "freshness": "invalid"}
    if not resolved.is_file():
        return {"status": "missing", "freshness": "missing"}
    meta = B.metadata_for_path(bundle_dir, resolved)
    if meta is None:
        return {"status": "invalid", "freshness": "invalid"}
    return _normalize_meta(meta)


def _all_expected_stale(
    expect_paths: list[str],
    meta_cache: dict[str, dict[str, str] | None],
    lookup,
) -> bool:
    if not expect_paths:
        return False
    for path in expect_paths:
        if _is_active_meta(meta_cache.get(path)):
            return False
    for path in expect_paths:
        norm = _resolve_meta(path, meta_cache, lookup)
        if norm is None or _is_active_meta(norm):
            return False
    return True


def _collect_case_expiring(
    query: str,
    domain: str,
    expect_paths: list[str],
    top3: list[dict],
    meta_cache: dict[str, dict[str, str] | None],
    lookup,
    ref_today: datetime.date,
    window_days: int,
) -> list[dict]:
    entries: dict[str, dict] = {}
    for path in expect_paths:
        if path in entries:
            continue
        meta = _resolve_meta(path, meta_cache, lookup)
        days_remaining = _days_until_stale(meta, ref_today, window_days)
        if days_remaining is not None and meta is not None:
            entries[path] = {
                "query": query,
                "domain": domain,
                "path": path,
                "stale_on": meta["stale_on"],
                "days_remaining": days_remaining,
                "freshness": meta["freshness"],
                "roles": ["expect_any"],
                "rank": None,
            }
    for idx, row in enumerate(top3, 1):
        path = row.get("path") if isinstance(row, dict) else None
        if not isinstance(path, str) or not path:
            continue
        meta = _normalize_meta(row)
        days_remaining = _days_until_stale(meta, ref_today, window_days)
        if days_remaining is None or meta is None:
            continue
        existing = entries.get(path)
        if existing is not None:
            if "top3" not in existing["roles"]:
                existing["roles"].append("top3")
            if existing["rank"] is None:
                existing["rank"] = idx
        else:
            entries[path] = {
                "query": query,
                "domain": domain,
                "path": path,
                "stale_on": meta["stale_on"],
                "days_remaining": days_remaining,
                "freshness": meta["freshness"],
                "roles": ["top3"],
                "rank": idx,
            }
    return list(entries.values())


def evaluate(
    cases: list[dict],
    searcher,
    *,
    top_k: int = 5,
    lookup=None,
    today: datetime.date | None = None,
    expiry_window_days: int = EXPIRY_WARNING_DAYS,
) -> dict:
    per_case = []
    latencies: list[float] = []
    hit3 = hit5 = zero_hits = dep3 = stale3 = forbidden_hits = 0
    mrr_sum = 0.0
    meta_cache: dict[str, dict[str, str] | None] = {}
    all_exp_stale_queries: list[str] = []
    expiring_soon: list[dict] = []
    # Use datetime.timezone.utc (not Python 3.11+ datetime.UTC) so system Python 3.9 can run this script.
    ref_today = today if today is not None else datetime.datetime.now(datetime.timezone.utc).date()  # noqa: UP017

    for case in cases:
        query = case["query"]
        domain = case.get("domain", "")
        expect_list = [p for p in (case.get("expect_any") or []) if isinstance(p, str)]
        expect = set(expect_list)
        forbid = set(case.get("forbid_top3") or [])
        no_dep = bool(case.get("no_deprecated_top3", True))

        t0 = time.monotonic()
        results, total = searcher(query, top_k)
        ms = round((time.monotonic() - t0) * 1000, 1)
        latencies.append(ms)

        for r in results:
            if isinstance(r, dict) and isinstance(r.get("path"), str):
                norm = _normalize_meta(r)
                if norm is not None:
                    meta_cache[r["path"]] = norm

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

        is_all_exp_stale = _all_expected_stale(expect_list, meta_cache, lookup)
        if is_all_exp_stale:
            all_exp_stale_queries.append(query)

        expiring_soon.extend(
            _collect_case_expiring(
                query, domain, expect_list, top3, meta_cache, lookup, ref_today, expiry_window_days
            )
        )

        passed = (rank is not None and rank <= 3) and not forbid_in_top3 and (not no_dep or not has_dep3)
        per_case.append({
            "query": query,
            "domain": domain,
            "passed": passed,
            "rank": rank,
            "total": total,
            "ms": ms,
            "top3": [{"path": r.get("path"), "status": r.get("status"), "freshness": r.get("freshness")} for r in top3],
            "forbid_in_top3": forbid_in_top3,
            "has_deprecated_top3": has_dep3,
            "has_stale_top3": has_stale3,
            "all_expected_stale": is_all_exp_stale,
        })

    expiring_soon.sort(key=lambda item: (item["stale_on"], item["query"], item["path"]))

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
        "all_expected_stale_cases": len(all_exp_stale_queries),
        "all_expected_stale_queries": all_exp_stale_queries,
        "expiring_soon_14d": expiring_soon,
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
        lookup = lambda p: _local_lookup(bundle_dir, p)  # noqa: E731
    else:
        cfg_ep, token, cfg_bundle = _load_client_config()
        endpoint = args.endpoint or cfg_ep
        if not endpoint or not token:
            print("ERROR: set --bundle or configure AIWIKI_ENDPOINT/AIWIKI_TOKEN (~/.ai-wiki/config.json)",
                  file=sys.stderr)
            return 2
        bname = args.bundle_name or cfg_bundle
        searcher = lambda q, k: _http_search(endpoint, token, bname, q, k)  # noqa: E731
        lookup = lambda p: _http_lookup(endpoint, token, bname, p)  # noqa: E731

    report = evaluate(cases, searcher, lookup=lookup)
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
            f"AllExpStale={report['all_expected_stale_cases']} | "
            f"Expiring14d={len(report['expiring_soon_14d'])} | "
            f"P50={report['p50_ms']}ms P95={report['p95_ms']}ms | gate={'PASS' if ok else 'FAIL'}"
        )
        failed = [c for c in report["cases"] if not c["passed"]]
        if failed:
            print(f"Failed ({len(failed)}):")
            for c in failed:
                top3_s = ", ".join(f"{r['path']}({r['status']}/{r['freshness']})" for r in c["top3"])
                tag = " [FIXTURE_STALE]" if c.get("all_expected_stale") else ""
                print(f"  - [{c['domain']}] {c['query']} (rank={c['rank']}){tag} -> {top3_s}")
        if report["all_expected_stale_queries"]:
            print(f"All-expected-stale ({report['all_expected_stale_cases']}):")
            for q in report["all_expected_stale_queries"]:
                print(f"  - {q}")
        if report["expiring_soon_14d"]:
            print(f"Expiring within 14d ({len(report['expiring_soon_14d'])}):")
            for item in report["expiring_soon_14d"]:
                role_parts = []
                if "expect_any" in item["roles"]:
                    role_parts.append("expect_any")
                if "top3" in item["roles"]:
                    role_parts.append(f"top3#{item['rank']}")
                print(
                    f"  - [{item['domain']}] {item['query']} | {item['path']} "
                    f"(stale_on={item['stale_on']}, {item['days_remaining']:+d}d, {'+'.join(role_parts)})"
                )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
