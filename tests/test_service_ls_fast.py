"""Tests for fast /ls listing, _Listing metadata caching, single-stat traversal,
and lightweight filtered /ls for CLI _not_found recovery."""
from __future__ import annotations

import datetime as dt
import gc
import importlib
import json
import os
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiwiki.cli import main as cli_main
from aiwiki.engine import document as D
from aiwiki.service import bundle as B

_TOKEN = "test-ls-fast-token"
_AUTH = {"Authorization": f"Bearer {_TOKEN}"}


def _write_concept(
    root: Path,
    rel: str,
    *,
    title: str = "Sample",
    concept_type: str = "Feature",
    status: str = "stable",
    tags: list[str] | None = None,
    stale_after: str | None = "2027-06-01",
    generated_at: str = "2026-12-01T10:00:00Z",
    verified_at: str | None = "2026-12-01T12:00:00Z",
    verified_by: str = "process:ai-wiki-auditor",
    body: str = "# Summary\n\nBody text.\n",
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    tag_lines = "\n".join(f"  - {t}" for t in (tags or ["test"]))
    lines = [
        "---",
        f"type: {concept_type}",
        f"title: {title}",
        "description: Concise description for listing tests.",
        "tags:",
        tag_lines,
        f"status: {status}",
        f"generated: {{by: process:ai-wiki-maintainer, at: {generated_at}}}",
        "sources:",
        f"  - {{id: fixture, resource: https://example.com/{rel}}}",
    ]
    if stale_after is not None:
        lines.append(f"stale_after: {stale_after}")
    if verified_at is not None:
        lines.append("verified:")
        lines.append(f"  - {{by: {verified_by}, at: {verified_at}}}")
    lines.extend(["---", body])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _make_v02_bundle(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.md").write_text("---\nokf_version: '0.2'\n---\n# Index\n", encoding="utf-8")
    (root / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    (root / "purpose.md").write_text("# Purpose\n", encoding="utf-8")
    (root / "log.md").write_text("# Log\n", encoding="utf-8")
    (root / "index-meta.yaml").write_text(
        "directories:\n  topics: [concepts]\n  a: Alpha concepts\n",
        encoding="utf-8",
    )
    (root / "viz.html").write_text("<html></html>\n", encoding="utf-8")
    return root


@pytest.fixture
def settled(monkeypatch):
    """Advance bundle's wall clock past both _RACY_NS and _COARSE_TICK_NS so scans settle deterministically."""
    clock = SimpleNamespace(
        time_ns=lambda: time.time_ns() + 3_000_000_000,
        monotonic_ns=time.monotonic_ns,
        monotonic=time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)


@pytest.fixture(autouse=True)
def _clean_snapshots():
    B.drop_snapshots()
    yield
    B.drop_snapshots()


# ---------------------------------------------------------------------------
# 1. _Listing.count() & _Listing.document() zero-concept / SKIP_TOP bypass
# ---------------------------------------------------------------------------


def test_listing_count_never_rglobs_sources_or_empty_dirs(tmp_path: Path, settled, monkeypatch) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "topics/one.md", title="One")
    _write_concept(root, "topics/sub/two.md", title="Two")
    (root / "sources").mkdir()
    (root / "sources" / "raw1.source").write_text("raw", encoding="utf-8")
    (root / "sources" / "raw.md").write_text("# Not a concept\n", encoding="utf-8")
    (root / "sources" / "inbox" / "intake").mkdir(parents=True)
    (root / "sources" / "inbox" / "intake" / "a.txt").write_text("ok", encoding="utf-8")
    (root / "empty_dir").mkdir()
    (root / "assets").mkdir()
    (root / "assets" / "logo.png").write_bytes(b"png")

    count_calls: list[Path] = []
    orig_count = B._count_concepts

    def spy_count(r: Path, d: Path, **kw) -> int:
        count_calls.append(d)
        return orig_count(r, d, **kw)

    profile_calls: list[Path] = []
    orig_profile = B._profile_document

    def spy_profile(r: Path, p: Path):
        profile_calls.append(p)
        return orig_profile(r, p)

    # Warm the snapshot first so _scan() parses concepts before spying on ls calls
    B._read_snapshot(root)
    monkeypatch.setattr(B, "_count_concepts", spy_count)
    monkeypatch.setattr(B, "_profile_document", spy_profile)

    root_items = {item["path"]: item for item in B.list_dir(root)}
    assert root_items["topics/"]["concepts"] == 2
    assert root_items["sources/"]["concepts"] == 0
    assert root_items["empty_dir/"]["concepts"] == 0
    assert root_items["assets/"]["concepts"] == 0
    assert count_calls == [], f"_count_concepts should not run on sources/empty dirs: {count_calls}"

    # Listing sources/ subdirs or recursive listing over sources/raw.md never calls _count_concepts or _profile_document
    src_items = {item["path"]: item for item in B.list_dir(root, "sources")}
    assert src_items["sources/inbox/"]["concepts"] == 0
    assert src_items["sources/raw.md"]["kind"] == "invalid"
    # Direct _Listing.document / _Listing.count SKIP_TOP guards (including case-collision with uppercase SOURCES)
    listing = B._derived(B._read_snapshot(root), B._Listing)
    assert listing.document(root / "sources" / "raw.md", "sources/raw.md") is None
    monkeypatch.setattr(listing, "_counts_lower", listing._counts_lower | {"sources"})
    assert listing.count(root / "sources", "sources") == 0
    assert count_calls == []
    assert profile_calls == [], f"_profile_document should not run under sources/: {profile_calls}"


def test_listing_count_preserves_case_alias_fallback_and_non_v02_zero(
    tmp_path: Path, settled, monkeypatch
) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "topics/one.md", title="One")

    listing = B._derived(B._read_snapshot(root), B._Listing)
    calls: list[Path] = []
    orig_count = B._count_concepts

    def spy_count(r: Path, d: Path, **kw) -> int:
        calls.append(d)
        return orig_count(r, d, **kw)

    monkeypatch.setattr(B, "_count_concepts", spy_count)

    # Exact match: O(1), no disk walk
    assert listing.count(root / "topics", "topics") == 1
    assert calls == []

    # Case-variant spelling matching an existing concept dir's lowercase name: falls back to _count_concepts
    assert listing.count(root / "topics", "TOPICS") == 1
    assert len(calls) == 1

    # Non-v0.2 bundle: always 0 without disk walk
    non_v02 = tmp_path / "legacy"
    non_v02.mkdir()
    (non_v02 / "index.md").write_text("# Legacy\n", encoding="utf-8")
    (non_v02 / "topics").mkdir()
    (non_v02 / "topics" / "x.md").write_text("# X\n", encoding="utf-8")
    calls.clear()
    assert B.list_dir(non_v02)[0]["kind"] in ("dir", "doc")
    dir_entry = next(i for i in B.list_dir(non_v02) if i["path"] == "topics/")
    assert dir_entry["concepts"] == 0
    assert calls == []
    profile_calls: list[Path] = []
    monkeypatch.setattr(B, "_profile_document", lambda r, p: (profile_calls.append(p), None)[1])
    legacy_listing = B._derived(B._read_snapshot(non_v02), B._Listing)
    assert legacy_listing.document(non_v02 / "topics" / "x.md", "topics/x.md") is None
    assert profile_calls == []


# ---------------------------------------------------------------------------
# 2. _Listing concept metadata cache: lazy, live date rollover, mutation-safe, pull reuse
# ---------------------------------------------------------------------------


def test_concept_metadata_cache_hits_rollover_and_mutation_isolation(
    tmp_path: Path, settled, monkeypatch
) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "topics/one.md", title="One", stale_after="2027-01-10", tags=["alpha", "beta"])
    _write_concept(root, "topics/two.md", title="Two", stale_after=None, generated_at="2026-10-01T00:00:00Z")

    gen_calls = 0
    orig_gen = D.generated_fields

    def spy_gen(fm):
        nonlocal gen_calls
        gen_calls += 1
        return orig_gen(fm)

    # First snapshot + _Listing construction must be lazy (0 metadata computations during _Listing.__init__)
    monkeypatch.setattr(D, "generated_fields", spy_gen)
    snap = B._read_snapshot(root)
    listing = B._derived(snap, B._Listing)
    assert gen_calls == 0

    # First ls populates cache once per concept in topics/
    first = B.list_dir(root, "topics")
    assert gen_calls == 2

    # Second ls & metadata_for_path reuse cached metadata (0 recomputations)
    second = B.list_dir(root, "topics")
    assert gen_calls == 2
    assert first == second

    meta = B.metadata_for_path(root, root / "topics" / "one.md")
    assert gen_calls == 2
    expected_meta = D.concept_metadata(listing.concepts["topics/one.md"][0])
    assert meta == expected_meta
    gen_calls = 2  # exclude the reference D.concept_metadata() call above

    # Mutation isolation on all list fields
    one = next(e for e in first if e["path"] == "topics/one.md")
    one["tags"].append("mutated")
    one["verified_by"].append("mutated")
    one["current_verified_by"].append("mutated")
    one["title"] = "mutated"
    again = next(e for e in B.list_dir(root, "topics") if e["path"] == "topics/one.md")
    assert again["tags"] == ["alpha", "beta"]
    assert again["verified_by"] == ["process:ai-wiki-auditor"]
    assert again["current_verified_by"] == ["process:ai-wiki-auditor"]
    assert again["title"] == "One"

    # Live freshness rollover when document.date advances past stale_after (still 0 static recomputations!)
    class _BeforeDate(dt.date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 9)

    class _AfterDate(dt.date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 10)

    monkeypatch.setattr(D, "date", _BeforeDate)
    before_entry = next(e for e in B.list_dir(root, "topics") if e["path"] == "topics/one.md")
    assert before_entry["freshness"] == "fresh"
    assert B.metadata_for_path(root, root / "topics" / "one.md")["freshness"] == "fresh"

    monkeypatch.setattr(D, "date", _AfterDate)
    after_entry = next(e for e in B.list_dir(root, "topics") if e["path"] == "topics/one.md")
    assert after_entry["freshness"] == "stale"
    assert B.metadata_for_path(root, root / "topics" / "one.md")["freshness"] == "stale"
    assert gen_calls == 2


def test_listing_metadata_cache_reuses_unchanged_concepts_across_pull_and_releases_old_snapshot(
    tmp_path: Path, settled, monkeypatch
) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "topics/keep1.md", title="Keep1")
    _write_concept(root, "topics/keep2.md", title="Keep2")
    edit_path = _write_concept(root, "topics/edit.md", title="EditV1")

    # Populate listing cache on snap1
    B.list_dir(root, "topics")
    snap1 = B._snapshots[root]
    listing1 = B._derived(snap1, B._Listing)
    keep1_tuple = listing1._meta_cache["topics/keep1.md"]
    keep2_tuple = listing1._meta_cache["topics/keep2.md"]
    snap1_ref = weakref.ref(snap1)

    # Edit one file with deterministic later mtime so _snapshot() triggers an incremental rescan
    prev_mtime = edit_path.stat().st_mtime_ns
    _write_concept(root, "topics/edit.md", title="EditV2", status="draft")
    os.utime(edit_path, ns=(prev_mtime + 2_000_000_000, prev_mtime + 2_000_000_000))

    gen_calls = 0
    orig_gen = D.generated_fields

    def spy_gen(fm):
        nonlocal gen_calls
        gen_calls += 1
        return orig_gen(fm)

    monkeypatch.setattr(D, "generated_fields", spy_gen)

    items2 = {e["path"]: e for e in B.list_dir(root, "topics") if e["kind"] == "concept"}
    snap2 = B._snapshots[root]
    assert snap2 is not snap1
    listing2 = B._derived(snap2, B._Listing)

    # Unchanged concepts reused by identity; only the edited concept was recomputed
    assert listing2._meta_cache["topics/keep1.md"] is keep1_tuple
    assert listing2._meta_cache["topics/keep2.md"] is keep2_tuple
    assert gen_calls == 1
    assert items2["topics/edit.md"]["title"] == "EditV2"
    assert items2["topics/edit.md"]["status"] == "draft"

    # Old snapshot must not be retained by listing2
    del snap1, listing1
    gc.collect()
    assert snap1_ref() is None


def test_listing_metadata_cache_thread_safe_under_concurrent_ls(tmp_path: Path, settled) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    for i in range(40):
        _write_concept(root, f"topics/c{i:02d}.md", title=f"C{i}")

    barrier = threading.Barrier(8)

    def worker(_: int):
        barrier.wait()
        return B.list_dir(root, "topics")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))
    for res in results[1:]:
        assert res == results[0]


# ---------------------------------------------------------------------------
# 3. Single-stat traversal, exact ordering, edge filenames, security parity
# ---------------------------------------------------------------------------


def test_list_dir_exact_ordering_and_edge_cases(tmp_path: Path, settled, monkeypatch) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    # Order edge case: '-' (45) < '/' (47) in string sort, but ('a', 'x.md') < ('a-b', 'y.md') in tuple sort!
    _write_concept(root, "a/x.md", title="AX")
    _write_concept(root, "a-b/y.md", title="ABY")
    (root / "a" / "index.md").write_text("# A Index\n", encoding="utf-8")
    (root / "a" / "broken.md").write_text("---\ntype: [broken\n---\n", encoding="utf-8")
    (root / "a" / ".md").write_text("dot-md has empty suffix", encoding="utf-8")
    (root / "a" / "..md").write_text("double-dot-md has .md suffix", encoding="utf-8")
    _write_concept(root, "a/.hidden/secret_concept.md", title="HiddenConcept")
    (root / "a" / ".hidden" / "index.md").write_text("# Hidden Index\n", encoding="utf-8")
    (root / "sources" / "inbox" / "intake").mkdir(parents=True)
    (root / "sources" / "inbox" / "private.txt").write_text("never shown", encoding="utf-8")
    (root / "sources" / "inbox" / "intake" / "pub.txt").write_text("12345", encoding="utf-8")
    (root / "sources" / "raw.source").write_text("abcdef", encoding="utf-8")
    (root / "sources" / "index.md").write_text("# Source index\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (root / ".okf" / "jobs").mkdir(parents=True)
    (root / ".okf" / "jobs" / "j.json").write_text("{}\n", encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    (root / "a" / "link.md").symlink_to(outside)

    # Single-stat guarantee: recursive list_dir must not invoke _entry() per file
    entry_calls: list[Path] = []
    orig_entry = B._entry

    def spy_entry(r: Path, p: Path, listing):
        entry_calls.append(p)
        return orig_entry(r, p, listing)

    monkeypatch.setattr(B, "_entry", spy_entry)
    rec = B.list_dir(root, recursive=True, show_all=False)
    assert entry_calls == []
    paths = [e["path"] for e in rec]
    # Component-wise sort: a/* must precede a-b/*
    assert paths.index("a/x.md") < paths.index("a-b/y.md")
    assert paths.index("a/index.md") < paths.index("a-b/y.md")
    # Private and hidden excluded
    assert "sources/inbox/private.txt" not in paths
    assert "a/.hidden/secret_concept.md" not in paths
    assert "a/.md" not in paths
    assert "a/link.md" not in paths
    assert all(not p.startswith((".git/", ".okf/")) for p in paths)
    # Visible sources/inbox/intake included with exact byte size
    by_path = {e["path"]: e for e in rec}
    assert by_path["sources/inbox/intake/pub.txt"] == {
        "kind": "file", "path": "sources/inbox/intake/pub.txt", "name": "pub.txt", "bytes": 5,
    }
    assert by_path["sources/raw.source"]["bytes"] == 6
    assert by_path["sources/index.md"]["kind"] == "doc"
    assert by_path["a/broken.md"]["kind"] == "invalid"

    # show_all=True exposes hidden files and preserves Path(".md").suffix == "" -> "file" vs "..md" -> "invalid"
    rec_all = {e["path"]: e for e in B.list_dir(root, recursive=True, show_all=True)}
    assert rec_all["a/.md"]["kind"] == "file"
    assert rec_all["a/..md"]["kind"] == "invalid"
    assert rec_all["a/.hidden/secret_concept.md"]["kind"] == "concept"
    assert rec_all["a/.hidden/index.md"]["kind"] == "doc"
    assert "sources/inbox/private.txt" not in rec_all


# ---------------------------------------------------------------------------
# 4. kind / paths_only / exclude_sources filters & zero-scandir memory fast path
# ---------------------------------------------------------------------------


def test_list_dir_filters_match_unfiltered_reference_and_use_memory_fast_path(
    tmp_path: Path, settled, monkeypatch
) -> None:
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "a/one.md", title="One")
    _write_concept(root, "a-b/two.md", title="Two")
    _write_concept(root, "a/.hidden/three.md", title="Three")
    (root / "a" / "index.md").write_text("# A Index\n", encoding="utf-8")
    (root / "a-b" / "index.md").write_text("# AB Index\n", encoding="utf-8")
    (root / "a" / ".hidden" / "index.md").write_text("# Hidden Index\n", encoding="utf-8")
    (root / "a" / "broken.md").write_text("not frontmatter\n", encoding="utf-8")
    (root / "sources").mkdir()
    (root / "sources" / "raw.source").write_text("abc", encoding="utf-8")
    (root / "sources" / "index.md").write_text("# Source Index\n", encoding="utf-8")

    # Pre-warm snapshot so _scan does not run during assertions
    B._read_snapshot(root)

    # Check exact equivalence against unfiltered reference across matrix of combinations
    for subdir in (None, "a", "a/one.md", "sources", "nosuch"):
        for recursive in (False, True):
            for show_all in (False, True):
                ref_all = B.list_dir(root, subdir, recursive=recursive, show_all=show_all)
                for exclude_sources in (False, True):
                    ref_scoped = [
                        e for e in ref_all
                        if not (exclude_sources and (e["path"] == "sources/" or e["path"].startswith("sources/")))
                    ]
                    for kinds in (
                        None,
                        frozenset({"concept"}),
                        frozenset({"doc"}),
                        frozenset({"concept", "doc"}),
                        frozenset({"dir"}),
                        frozenset({"file"}),
                        frozenset({"invalid"}),
                    ):
                        expected = [e for e in ref_scoped if kinds is None or e["kind"] in kinds]
                        got = B.list_dir(
                            root, subdir, recursive=recursive, show_all=show_all,
                            kinds=kinds, exclude_sources=exclude_sources,
                        )
                        assert got == expected, (subdir, recursive, show_all, exclude_sources, kinds)

                        got_paths = B.list_dir(
                            root, subdir, recursive=recursive, show_all=show_all,
                            kinds=kinds, paths_only=True, exclude_sources=exclude_sources,
                        )
                        expected_paths = [{"path": e["path"], "kind": e["kind"]} for e in expected]
                        assert got_paths == expected_paths

    # Verify memory fast paths never call _visible_file_entries (and on prepared view do ZERO os.scandir calls)
    B.warm(root)
    scandir_calls: list[object] = []
    orig_scandir = os.scandir

    def spy_scandir(p="."):
        scandir_calls.append(p)
        return orig_scandir(p)

    walk_calls: list[object] = []
    orig_walk = B._visible_file_entries

    def spy_walk(*a, **kw):
        walk_calls.append(a)
        return orig_walk(*a, **kw)

    monkeypatch.setattr(os, "scandir", spy_scandir)
    monkeypatch.setattr(B, "_visible_file_entries", spy_walk)

    c_only = B.list_dir(root, recursive=True, kinds=frozenset({"concept"}), paths_only=True)
    assert [e["path"] for e in c_only] == ["a/one.md", "a-b/two.md"]
    assert scandir_calls == []
    assert walk_calls == []

    cd_nosrc = B.list_dir(
        root, recursive=True, kinds=frozenset({"concept", "doc"}), paths_only=True, exclude_sources=True,
    )
    assert "sources/index.md" not in [e["path"] for e in cd_nosrc]
    assert "SCHEMA.md" in [e["path"] for e in cd_nosrc]
    assert "a/index.md" in [e["path"] for e in cd_nosrc]
    assert scandir_calls == []
    assert walk_calls == []

    dir_rec = B.list_dir(root, recursive=True, kinds=frozenset({"dir"}))
    assert dir_rec == []
    assert scandir_calls == []
    assert walk_calls == []

    # Validation: invalid kind raises ValueError
    with pytest.raises(ValueError, match="invalid kind"):
        B.list_dir(root, kinds=frozenset({"bogus"}))
    with pytest.raises(ValueError, match="invalid kind"):
        B.list_dir(root, kinds=frozenset())


def test_list_dir_memory_fast_path_respects_symlink_root_and_non_v02(
    tmp_path: Path, settled, monkeypatch
) -> None:
    real = _make_v02_bundle(tmp_path / "real")
    _write_concept(real, "topics/one.md", title="One")
    link_root = tmp_path / "link_kb"
    link_root.symlink_to(real)

    assert B.list_dir(link_root, recursive=True, kinds=frozenset({"concept"})) == []
    assert B.list_dir(
        link_root, recursive=True, kinds=frozenset({"concept", "doc"}), exclude_sources=True
    ) == []

    # Even if a prepared snapshot was built before root became a symlink, _list_from_listing fails closed
    B.warm(real)
    assert B.list_dir(real, recursive=True, kinds=frozenset({"concept"})) != []
    orig_islink = os.path.islink
    monkeypatch.setattr(os.path, "islink", lambda p: True if Path(p) == real else orig_islink(p))
    assert B.list_dir(real, recursive=True, kinds=frozenset({"concept"})) == []
    assert B.list_dir(
        real, recursive=True, kinds=frozenset({"concept", "doc"}), exclude_sources=True
    ) == []
    monkeypatch.setattr(os.path, "islink", orig_islink)

    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "index.md").write_text("# Old\n", encoding="utf-8")
    (legacy / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    assert B.list_dir(legacy, recursive=True, kinds=frozenset({"concept"})) == []
    docs = B.list_dir(
        legacy, recursive=True, kinds=frozenset({"concept", "doc"}), paths_only=True, exclude_sources=True
    )
    assert docs == [{"path": "SCHEMA.md", "kind": "doc"}, {"path": "index.md", "kind": "doc"}]


# ---------------------------------------------------------------------------
# 5. FastAPI /ls endpoint query validation & CLI _not_found lightweight query
# ---------------------------------------------------------------------------


def test_http_ls_endpoint_filters_and_validates_kind(tmp_path: Path, settled, monkeypatch) -> None:
    bundles = tmp_path / "bundles"
    kb = _make_v02_bundle(bundles / "kb")
    _write_concept(kb, "features/alpha.md", title="Alpha")
    (kb / "sources").mkdir()
    (kb / "sources" / "raw.source").write_text("x", encoding="utf-8")
    (kb / "sources" / "index.md").write_text("# src\n", encoding="utf-8")

    monkeypatch.setenv("AIWIKI_BUNDLES", str(bundles))
    monkeypatch.delenv("AIWIKI_BUNDLE", raising=False)
    monkeypatch.setenv("AIWIKI_TOKEN", _TOKEN)
    monkeypatch.setenv("AIWIKI_CURATE", "off")
    monkeypatch.delenv("AIWIKI_DISABLE", raising=False)
    monkeypatch.setenv("AIWIKI_DEFAULT_BUNDLE", "kb")
    from fastapi.testclient import TestClient

    from aiwiki.service import app as service_app
    importlib.reload(service_app)

    client = TestClient(service_app.app)

    r1 = client.get("/ls", params={"recursive": "true", "kind": "concept", "paths_only": "true"}, headers=_AUTH)
    assert r1.status_code == 200
    assert r1.json()["items"] == [{"path": "features/alpha.md", "kind": "concept"}]

    r2 = client.get(
        "/ls",
        params={"recursive": "true", "kind": "concept,doc", "paths_only": "true", "exclude_sources": "true"},
        headers=_AUTH,
    )
    assert r2.status_code == 200
    r2_paths = [i["path"] for i in r2.json()["items"]]
    assert "features/alpha.md" in r2_paths
    assert "SCHEMA.md" in r2_paths
    assert "sources/index.md" not in r2_paths
    assert all(set(i.keys()) == {"path", "kind"} for i in r2.json()["items"])

    # Invalid kind -> HTTP 400 with distinct message (not "path escapes bundle")
    for bad in ("bogus", "", ","):
        rb = client.get("/ls", params={"kind": bad}, headers=_AUTH)
        assert rb.status_code == 400
        assert "invalid kind" in rb.json()["detail"].lower()

    # Path escape still returns HTTP 400 "path escapes bundle"
    re_esc = client.get("/ls", params={"dir": "../etc"}, headers=_AUTH)
    assert re_esc.status_code == 400
    assert re_esc.json()["detail"] == "path escapes bundle"


def test_cli_not_found_sends_lightweight_filtered_ls_and_handles_old_servers(
    monkeypatch, capsys
) -> None:
    calls: list[tuple[str, str, dict]] = []

    def fake_http(method: str, path: str, *, bundle=None, params=None, **_kw):
        calls.append((method, path, dict(params or {})))
        if path == "/cat":
            raise cli_main._Refused("server rejected the request (status 404): not found: features/alpha", 404)
        if path == "/links":
            raise cli_main._Refused("server rejected the request (status 404): not a concept: metrics/alpha.md", 404)
        if path == "/ls":
            # Simulate an OLD server that ignores kind/paths_only/exclude_sources and returns full unfiltered items
            return 200, {}, json.dumps({"items": [
                {"path": "features/alpha.md", "kind": "concept", "title": "Alpha", "status": "stable"},
                {"path": "SCHEMA.md", "kind": "doc", "name": "SCHEMA.md"},
                {"path": "sources/alpha.md", "kind": "invalid", "name": "alpha.md"},
                {"path": "sources/raw.source", "kind": "file", "bytes": 10},
            ]})
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(cli_main, "_http", fake_http)
    monkeypatch.setattr(cli_main, "_active", lambda: "kb")

    # 1. cat 404 requests kind=concept,doc + paths_only=true + exclude_sources=true
    calls.clear()
    with pytest.raises(SystemExit) as exc1:
        cli_main._not_found(
            cli_main._Refused("server rejected the request (status 404): not found: features/alpha", 404),
            "cat", "features/alpha", "kb",
        )
    assert exc1.value.code == 1
    out1 = capsys.readouterr().out
    assert "did you mean features/alpha.md?" in out1
    assert calls == [(
        "GET",
        "/ls",
        {"recursive": "true", "kind": "concept,doc", "paths_only": "true", "exclude_sources": "true"},
    )]

    # 2. links 404 requests kind=concept + paths_only=true (ignores SCHEMA.md even if old server returns it)
    calls.clear()
    with pytest.raises(SystemExit) as exc2:
        cli_main._not_found(
            cli_main._Refused("server rejected the request (status 404): not a concept: schema.md", 404),
            "links", "schema.md", "kb",
        )
    assert exc2.value.code == 1
    out2 = capsys.readouterr().out
    assert "SCHEMA.md" not in out2
    assert calls == [(
        "GET",
        "/ls",
        {"recursive": "true", "kind": "concept", "paths_only": "true"},
    )]


# ---------------------------------------------------------------------------
# 6. Review R1 regressions: case-variant private paths, case-variant subdir, unresolved root
# ---------------------------------------------------------------------------


def test_memory_fast_path_hides_case_variant_private_concepts(tmp_path: Path, settled) -> None:
    """REV-R1-001: SOURCES/inbox/<non-intake> and .OKF/ concepts must never leak via _list_from_listing."""
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "features/pub.md", title="Pub")
    _write_concept(root, "SOURCES/inbox/raw.md", title="SecretInbox")
    _write_concept(root, "SOURCES/inbox/intake/ok.md", title="IntakeOk")
    _write_concept(root, ".OKF/secret.md", title="SecretOkf")

    for show_all in (False, True):
        ref = [e for e in B.list_dir(root, recursive=True, show_all=show_all) if e["kind"] == "concept"]
        got = B.list_dir(root, recursive=True, show_all=show_all, kinds=frozenset({"concept"}))
        assert got == ref
        paths = [e["path"] for e in got]
        assert "SOURCES/inbox/raw.md" not in paths
        assert ".OKF/secret.md" not in paths
        assert "features/pub.md" in paths
        assert "SOURCES/inbox/intake/ok.md" in paths

        ref_cd = [
            {"path": e["path"], "kind": e["kind"]}
            for e in B.list_dir(root, recursive=True, show_all=show_all)
            if e["kind"] in ("concept", "doc") and not e["path"].startswith("sources/")
        ]
        got_cd = B.list_dir(
            root, recursive=True, show_all=show_all,
            kinds=frozenset({"concept", "doc"}), paths_only=True, exclude_sources=True,
        )
        assert got_cd == ref_cd


def test_recursive_filtered_ls_matches_unfiltered_on_case_alias_subdir(tmp_path: Path, settled) -> None:
    """REV-R1-002: On case-insensitive filesystems, filtered recursive ls on 'TOPICS' matches unfiltered."""
    root = _make_v02_bundle(tmp_path / "kb")
    _write_concept(root, "topics/one.md", title="One")
    (root / "topics" / "index.md").write_text("# Topics\n", encoding="utf-8")
    if not (root / "TOPICS").exists():
        pytest.skip("case-sensitive filesystem: TOPICS is not an alias for topics")

    ref_all = B.list_dir(root, "TOPICS", recursive=True)
    ref_c = [e for e in ref_all if e["kind"] == "concept"]
    ref_cd = [{"path": e["path"], "kind": e["kind"]} for e in ref_all if e["kind"] in ("concept", "doc")]

    assert B.list_dir(root, "TOPICS", recursive=True, kinds=frozenset({"concept"})) == ref_c
    assert B.list_dir(
        root, "TOPICS", recursive=True, kinds=frozenset({"concept", "doc"}), paths_only=True, exclude_sources=True
    ) == ref_cd
    assert [e["path"] for e in ref_c] == ["TOPICS/one.md"]


def test_non_recursive_list_dir_matches_recursive_on_unresolved_root_parent(tmp_path: Path, settled) -> None:
    """REV-R1-003: Non-recursive list_dir(root, subdir) works when an ancestor above root is a symlink."""
    real_parent = tmp_path / "real_parent"
    kb = _make_v02_bundle(real_parent / "kb")
    _write_concept(kb, "topics/sub/one.md", title="One")
    alias_parent = tmp_path / "alias_parent"
    alias_parent.symlink_to(real_parent)
    unresolved_root = alias_parent / "kb"

    # unresolved_root itself is NOT a symlink (its parent is), mirroring /var/folders -> /private/var/folders
    assert not os.path.islink(unresolved_root)
    flat = B.list_dir(unresolved_root, "topics")
    assert [e["path"] for e in flat] == ["topics/sub/"]
    assert flat[0]["concepts"] == 1
    rec = B.list_dir(unresolved_root, "topics", recursive=True)
    assert [e["path"] for e in rec] == ["topics/sub/one.md"]
