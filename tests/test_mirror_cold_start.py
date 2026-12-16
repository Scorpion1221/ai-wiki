"""Fail-first unit tests for mirror cold-start speedups and concurrency fixes (0.3.71)."""
from __future__ import annotations

import json
import os
import struct
import threading
import time
import warnings
from array import array
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from test_service_bundle_v02 import _concept
from test_service_vectors import DIMS, _builder_idle, _bundle, _ready

from aiwiki.service import bundle as B
from aiwiki.service import vectors as V

pytest_plugins = ["test_service_vectors"]  # its embedder fixture


@pytest.fixture(autouse=True)
def _clean_caches():
    B.drop_snapshots()
    yield
    B.drop_snapshots()


def _unit_vec(vals: list[float]) -> array:
    u = V._unit(vals)
    assert u is not None
    return u


def _sha(label: str) -> str:
    return V._sha(label)


def test_vector_binary_cache_migration_roundtrip_and_rollback_safety(tmp_path: Path, embedder) -> None:
    """Legacy .jsonl migrates to binary .vec while keeping .jsonl intact; subsequent startups read .vec only,
    unless .jsonl is newer (rollback-then-reupgrade)."""
    root = _bundle(tmp_path / "kb")
    cache_dir = tmp_path / "embed-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cfg = V.settings()
    assert cfg is not None

    stem = f"{V._sha(str(root.resolve()))[:12]}-{cfg.tag}"
    legacy = cache_dir / f"{stem}.jsonl"
    vec_file = cache_dir / f"{stem}.vec"

    # Populate legacy .jsonl with 2 valid vectors, 1 corrupt JSON line, 1 whitespace-padded 64-char SHA,
    # and 1 trailing line missing newline.
    s1, v1 = _sha("chunk-1"), _unit_vec([1.0, 2.0, 3.0, 4.0])
    s2, v2 = _sha("chunk-2"), _unit_vec([4.0, 1.0, 0.5, 2.0])
    s3, v3 = _sha("chunk-3"), _unit_vec([0.2, 5.0, 1.0, 0.5])
    s_ws = "ab " * 21 + " "
    assert len(s_ws) == 64
    s_no_nl = _sha("chunk-no-newline")
    legacy_raw = (
        json.dumps({"s": s1, "v": list(v1)}) + "\n"
        + json.dumps({"s": s_ws, "v": list(v1)}) + "\n"
        + "{not valid json\n"
        + json.dumps({"s": s2, "v": list(v2)}) + "\n"
        + json.dumps({"s": s_no_nl, "v": list(v1)})
    )
    legacy.write_text(legacy_raw, encoding="utf-8")

    # _encode_bin_record must reject whitespace-containing 64-char SHAs and non-float32 arrays.
    assert V._encode_bin_record(" " * 64, v1, DIMS) is None
    assert V._encode_bin_record(s_ws, v1, DIMS) is None
    assert V._encode_bin_record(s1, array("d", v1), DIMS) is None
    assert V._encode_bin_record(s1, v1, DIMS) is not None

    st = V.Store(cfg, root)
    assert s1 in st.cache and s2 in st.cache
    assert vec_file.is_file(), "expected binary .vec cache to be materialized on migration"
    assert legacy.read_text(encoding="utf-8") == legacy_raw, "legacy .jsonl must stay intact for rollback"
    header = vec_file.read_bytes()[:12]
    assert header[:8] == b"AWVEC001"
    assert struct.unpack("<I", header[8:12])[0] == DIMS
    rec_size = V._BIN_SHA_BYTES + DIMS * 4
    assert (vec_file.stat().st_size - V._BIN_HEADER.size) % rec_size == 0

    # Subsequent startup reads .vec only when .vec.mtime_ns >= .jsonl.mtime_ns, recovering both s1 and s2 cleanly.
    vec_mtime_ns = vec_file.stat().st_mtime_ns
    legacy.write_text("CORRUPT_IF_READ\n", encoding="utf-8")
    os.utime(legacy, ns=(vec_mtime_ns - 1_000_000, vec_mtime_ns - 1_000_000))
    st2 = V.Store(cfg, root)
    assert set(st2.cache) == {s1, s2}
    assert np.allclose(np.frombuffer(st2.cache[s1], dtype=np.float32), np.frombuffer(v1, dtype=np.float32), atol=1e-6)
    assert np.allclose(np.frombuffer(st2.cache[s2], dtype=np.float32), np.frombuffer(v2, dtype=np.float32), atol=1e-6)

    # Rollback-then-reupgrade: if .jsonl is newer than .vec, merge new entries from .jsonl and refresh .vec.
    legacy.write_text(json.dumps({"s": s3, "v": list(v3)}) + "\n", encoding="utf-8")
    older_ns = legacy.stat().st_mtime_ns - 5_000_000_000
    os.utime(vec_file, ns=(older_ns, older_ns))
    st3 = V.Store(cfg, root)
    assert set(st3.cache) == {s1, s2, s3}
    assert vec_file.stat().st_mtime_ns >= legacy.stat().st_mtime_ns

    # Corrupt .vec header (bad magic, or valid magic with mismatched dims) falls back to .jsonl safely.
    vec_file.write_bytes(b"BADMAGIC12345678")
    st4 = V.Store(cfg, root)
    assert s3 in st4.cache
    assert vec_file.read_bytes()[:8] == b"AWVEC001"

    vec_file.write_bytes(b"AWVEC001" + struct.pack("<I", DIMS + 4) + bytes.fromhex(s1) + b"\x00" * ((DIMS + 4) * 4))
    st5 = V.Store(cfg, root)
    assert s3 in st5.cache and s1 not in st5.cache
    assert struct.unpack("<I", vec_file.read_bytes()[8:12])[0] == DIMS

    # Unwritable cache dir during legacy .jsonl migration stays in memory and records disk_error.
    ro_dir = tmp_path / "ro-cache"
    ro_dir.mkdir()
    ro_legacy = ro_dir / f"{stem}.jsonl"
    ro_legacy.write_text(json.dumps({"s": s1, "v": list(v1)}) + "\n", encoding="utf-8")
    ro_dir.chmod(0o500)
    try:
        ro_cfg = V.Settings(cfg.url, cfg.model, cfg.key, cfg.dims, cfg.timeout, ro_dir)
        st_ro = V.Store(ro_cfg, root)
        assert set(st_ro.cache) == {s1}
        assert st_ro.disk_error is not None
    finally:
        ro_dir.chmod(0o700)


def test_vector_binary_cache_torn_tail_repair_on_append_and_nan_rejection(
    tmp_path: Path, embedder, monkeypatch
) -> None:
    """A torn trailing record in .vec is ignored on load and repaired before subsequent _append;
    corrupt NaN/Inf/zero/huge rows are rejected cleanly without warnings; multi-chunk streaming loads cleanly."""
    root = _bundle(tmp_path / "kb")
    cfg = V.settings()
    assert cfg is not None
    st = V.Store(cfg, root)

    s1, v1 = _sha("good-1"), _unit_vec([1.0, 0.0, 0.0, 0.0])
    s2, v2 = _sha("good-2"), _unit_vec([0.0, 1.0, 0.0, 0.0])
    st._append([(s1, v1)])
    assert st.path.suffix == ".vec"

    # Append 11 torn garbage bytes simulating crash mid-append.
    with open(st.path, "ab") as f:
        f.write(b"\xde\xad\xbe\xef" * 2 + b"\x01\x02\x03")

    st2 = V.Store(cfg, root)
    assert set(st2.cache) == {s1}
    # Appending another vector must heal the torn tail first so the new record aligns cleanly.
    st2._append([(s2, v2)])

    st3 = V.Store(cfg, root)
    assert set(st3.cache) == {s1, s2}

    # Inject a corrupt NaN row, a zero-norm row, and an overflow-magnitude float32 row: all rejected with 0 warnings.
    s_nan = _sha("bad-nan")
    s_zero = _sha("bad-zero")
    s_huge = _sha("bad-huge")
    bad_nan = np.array([np.nan, 0.0, 0.0, 0.0], dtype="<f4").tobytes()
    bad_zero = np.array([0.0, 0.0, 0.0, 0.0], dtype="<f4").tobytes()
    bad_huge = np.array([1e30, 0.0, 0.0, 0.0], dtype="<f4").tobytes()
    with open(st.path, "ab") as f:
        f.write(bytes.fromhex(s_nan) + bad_nan)
        f.write(bytes.fromhex(s_zero) + bad_zero)
        f.write(bytes.fromhex(s_huge) + bad_huge)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        st4 = V.Store(cfg, root)
    assert not [w for w in caught if issubclass(w.category, RuntimeWarning)]
    assert set(st4.cache) == {s1, s2}
    assert s_nan not in st4.cache and s_zero not in st4.cache and s_huge not in st4.cache

    # Corrupt header already on disk before _append must trigger clean rewrite, not blind append.
    st4.path.write_bytes(b"BADMAGIC" + struct.pack("<I", DIMS))
    s3, v3 = _sha("good-3"), _unit_vec([0.0, 0.0, 1.0, 0.0])
    st4._append([(s3, v3)])
    st5 = V.Store(cfg, root)
    assert set(st5.cache) == {s1, s2, s3}

    # Multi-chunk streaming _load_bin with torn tail across chunk boundaries.
    monkeypatch.setattr(V, "_BIN_LOAD_CHUNK_RECS", 2)
    extra = [(_sha(f"chunk-{k}"), _unit_vec([float(k + 1), 1.0, 2.0, 3.0])) for k in range(5)]
    st5._append(extra)
    with open(st5.path, "ab") as f:
        f.write(b"\xaa\xbb\xcc\xdd\xee\xff\x01\x02\x03")
    st6 = V.Store(cfg, root)
    assert set(st6.cache) == {s1, s2, s3, *(s for s, _ in extra)}


def test_search_index_binary_cache_cold_start_invalidation_and_query_readonly(
    tmp_path: Path, embedder, monkeypatch
) -> None:
    """warm() persists per-concept binary .idx cache; cold restart reuses unchanged concepts with 0 recomputations,
    recomputes only edited concepts, fails open on corruption, and queries never write .idx."""
    root = _bundle(tmp_path / "kb")
    (root / "features" / "camel-doc.md").write_text(
        "---\n"
        "type: Feature\n"
        'title: "BigQueryClient & vueRouter2Init 追踪"\n'
        'description: "HTTPRouter 与 PayPalCheckout 混合检索"\n'
        "aliases: [BigQuerySync]\n"
        "tags: [search, camel]\n"
        "status: stable\n"
        "generated: {by: process:curator, at: '2026-11-20T00:00:00Z'}\n"
        "verified: {by: process:audit, at: '2026-11-21T00:00:00Z'}\n"
        "stale_after: 2099-01-01\n"
        "sources:\n"
        "  - {id: src-1, resource: /sources/seed.md.source}\n"
        "---\n\n"
        "正文包含 BigQueryClient 与 vueRouter2Init 以及中文检索测试词条。\n",
        encoding="utf-8",
    )
    time.sleep(0.15)

    # Build baseline cold index without any disk cache to capture exact ground truth.
    cold_snap = B._snapshot(root)
    cold_idx = B._SearchIndex(cold_snap)
    expected_fields = list(cold_idx.fields)
    expected_camel = list(cold_idx.camel_fields)
    expected_lengths = list(cold_idx.lengths)
    expected_chars = dict(cold_idx.characters)
    # Pin exact CJK run length math against reference _field_length regex semantics:
    # "正文包含 BigQueryClient 与 vueRouter2Init 以及中文检索测试词条。"
    # -> latin(2: bigqueryclient, vuerouter2init) + cjk runs: 4->3, 1->1, 10->9 => 15.
    camel_doc_pos = next(i for i, rec in enumerate(cold_snap.records) if rec[1] == "features/camel-doc.md")
    assert expected_lengths[camel_doc_pos][5] == 15

    # First warm() persists the binary .idx file.
    B.drop_snapshots()
    V._stores.clear()
    B.warm(root)
    _builder_idle(root)
    assert B.warm(root) is False

    cache_dir = tmp_path / "embed-cache"
    idx_files = list(cache_dir.glob("*-search-index-*.idx"))
    assert len(idx_files) == 1, f"expected 1 .idx file in {list(cache_dir.iterdir())}"
    idx_file = idx_files[0]
    assert idx_file.read_bytes()[:8] == b"AWIDX001"

    # Simulate cold process restart: 0 recomputations via _compute_search_entry, 100% identical fields.
    B.drop_snapshots()
    V._stores.clear()
    computed: list[str] = []
    real_compute = B._compute_search_entry

    def spy_compute(raws):
        computed.append(raws[0])
        return real_compute(raws)

    monkeypatch.setattr(B, "_compute_search_entry", spy_compute)
    assert B.warm(root) is False
    assert computed == [], f"expected 0 cold recomputations on cache hit, got {computed}"
    reloaded = B._prepared[root].snapshot.derived[B._SearchIndex]
    assert reloaded._keys is None, "warm-cache hit must drop _keys instead of retaining them"
    assert reloaded.fields == expected_fields
    assert reloaded.camel_fields == expected_camel
    assert reloaded.lengths == expected_lengths
    assert dict(reloaded.characters) == expected_chars

    # Edit 1 concept -> restart -> only that 1 concept is recomputed, then persisted.
    edited = root / "features" / "camel-doc.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "\n新增一行测试内容。\n", encoding="utf-8")
    time.sleep(0.15)
    B.drop_snapshots()
    V._stores.clear()
    computed.clear()
    B.warm(root)
    _builder_idle(root)
    assert B.warm(root) is False
    assert computed == ["features/camel-doc"]

    # Corrupt .idx (bad magic, flipped algo sig, truncated body, zero field length, oversized entry, invalid UTF-8):
    # every corruption mode must fail open cleanly.
    valid_idx_bytes = idx_file.read_bytes()
    flipped_sig = bytearray(valid_idx_bytes)
    flipped_sig[10] ^= 0xFF
    first_rec_key = B._search_entry_key(
        B._raw_search_inputs(reloaded.records[0][1], reloaded.records[0][2], reloaded.records[0][3])
    )
    zero_len_idx = (
        B._IDX_HEADER.pack(B._IDX_MAGIC, B._IDX_ALGO_SIG, 1)
        + B._IDX_REC_HEADER.pack(first_rec_key, 0, 1, 1, 1, 1, 1, *([0] * 12))
    )
    oversized_idx = (
        B._IDX_HEADER.pack(B._IDX_MAGIC, B._IDX_ALGO_SIG, 1)
        + B._IDX_REC_HEADER.pack(first_rec_key, 1, 1, 1, 1, 1, 1, B._IDX_MAX_ENTRY_BYTES + 1, *([0] * 11))
    )
    bad_utf8_idx = (
        B._IDX_HEADER.pack(B._IDX_MAGIC, B._IDX_ALGO_SIG, 1)
        + B._IDX_REC_HEADER.pack(first_rec_key, 1, 1, 1, 1, 1, 1, 2, *([0] * 11))
        + b"\xff\xfe"
    )
    for corrupt in (
        b"BADMAGIC" + valid_idx_bytes[8:],
        bytes(flipped_sig),
        valid_idx_bytes[:40],
        zero_len_idx,
        oversized_idx,
        bad_utf8_idx,
    ):
        idx_file.write_bytes(corrupt)
        B.drop_snapshots()
        V._stores.clear()
        computed.clear()
        assert B.warm(root) is False
        assert len(computed) == len(reloaded.records)

    # Delete 1 concept -> warm() compacts .idx so stale record count drops cleanly.
    (root / "features" / "camel-doc.md").unlink()
    time.sleep(0.15)
    assert B.warm(root) is False
    _builder_idle(root)
    idx_header_count = struct.unpack("<8s16sI", idx_file.read_bytes()[:28])[2]
    assert idx_header_count == len(reloaded.records) - 1

    # Queries never write .idx files when no warm() runs; if a non-concept tracked file (log.md)
    # changes and a search builds snapshot_2 (reusing snapshot_1's _SearchIndex while vstore still
    # holds snapshot_1) before warm() runs, _needs_persist must carry forward so warm() writes .idx.
    idx_file.unlink()
    B.drop_snapshots()
    V._stores.clear()
    _ready(root)
    _builder_idle(root)
    assert not idx_file.exists(), "queries must never write .idx files"
    (root / "log.md").write_text("# Log\n\n- 2026-12-16 non-concept edit\n", encoding="utf-8")
    time.sleep(0.15)
    B._lexical_search_page(root, "needle", 5)
    assert not idx_file.exists(), "queries must still never write .idx files"
    assert B.warm(root) is False
    _builder_idle(root)
    assert idx_file.is_file(), "warm() must still persist .idx after a non-concept file edit"

    # Monkeypatched _search_fields must not persist synthetic fields under the real _IDX_ALGO_SIG.
    idx_file.unlink()
    B.drop_snapshots()
    V._stores.clear()
    with monkeypatch.context() as mp:
        mp.setattr(B, "_search_fields", lambda rel, fm, body: (" custom ", "", "", "", "", ""))
        assert B.warm(root) is False
        _builder_idle(root)
        assert not idx_file.exists()

    # Sibling bundle isolation: warming bundle A never writes .idx for non-warmed sibling B,
    # and warming B creates a distinct cache file without clobbering A.
    sibling = _bundle(tmp_path / "kb-sibling")
    time.sleep(0.15)
    B.drop_snapshots()
    V._stores.clear()
    assert B.warm(root) is False
    _builder_idle(root)
    assert B._search_index_cache_path(root).is_file()
    assert not B._search_index_cache_path(sibling).exists()
    B.warm(sibling)
    _builder_idle(sibling)
    assert B.warm(sibling) is False
    assert B._search_index_cache_path(sibling) != B._search_index_cache_path(root)
    assert B._search_index_cache_path(sibling).is_file()
    assert B._search_index_cache_path(root).is_file()

    # Unwritable cache dir fails open on warm() without crashing.
    ro_dir = tmp_path / "ro-idx"
    ro_dir.mkdir()
    ro_dir.chmod(0o500)
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(ro_dir))
    B.drop_snapshots()
    V._stores.clear()
    try:
        B.warm(root)
        _builder_idle(root)
        assert B.warm(root) is False
    finally:
        ro_dir.chmod(0o700)

    # Without embedding configured, warm() never writes .idx files.
    no_emb_dir = tmp_path / "no-emb-cache"
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(no_emb_dir))
    for var in ("AIWIKI_EMBED_URL", "AIWIKI_EMBED_MODEL", "AIWIKI_EMBED_KEY"):
        monkeypatch.delenv(var, raising=False)
    B.drop_snapshots()
    V._stores.clear()
    assert B.warm(root) is False
    assert not no_emb_dir.exists()


def test_scan_uses_scandir_skipping_sources_and_matches_path_sort_order(tmp_path: Path, monkeypatch) -> None:
    """_scan() avoids Path.rglob, skips sources/.git/.okf and symlinks, and sorts component-wise like Path."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _concept(bundle, "one")
    # Deliberately test '-' (ASCII 45) vs '/' (ASCII 47) sort order: Path("a/z.md") < Path("a-b/a.md")!
    (bundle / "a").mkdir()
    (bundle / "a-b").mkdir()
    sample = (bundle / "topics" / "one.md").read_text(encoding="utf-8")
    (bundle / "a" / "z.md").write_text(sample, encoding="utf-8")
    (bundle / "a-b" / "a.md").write_text(sample, encoding="utf-8")
    # Put .md files inside skipped trees and reserved/dot names.
    for skipped in ("sources", ".git", ".okf"):
        (bundle / skipped).mkdir(exist_ok=True)
        (bundle / skipped / "ignored.md").write_text(sample, encoding="utf-8")
    (bundle / "topics" / ".md").write_text(sample, encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text(sample, encoding="utf-8")
    (bundle / "topics" / "sym.md").symlink_to(outside)
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "nested.md").write_text(sample, encoding="utf-8")
    (bundle / "symdir").symlink_to(outside_dir, target_is_directory=True)

    # _concept_files itself must exclude sources/.git/.okf, symlinks, reserved, and dot-.md files in Path order.
    assert [rel for _p, rel in B._concept_files(bundle)] == ["a/z.md", "a-b/a.md", "topics/one.md"]
    # Symlinked bundle root must fail closed in _concept_files just like has_symlink_component.
    sym_root = tmp_path / "sym-bundle"
    sym_root.symlink_to(bundle, target_is_directory=True)
    assert B._concept_files(sym_root) == []

    # _okf_version_fast reads only the frontmatter head even on a multi-MB index.md, and falls back for >128-line fm.
    big_index = bundle / "index.md"
    big_index.write_text('---\nokf_version: "0.2"\n---\n' + ("x" * 1024 + "\n") * 2000, encoding="utf-8")
    assert B._bundle_is_v02(bundle) is True
    long_fm = "---\n" + "".join(f"k{i}: v{i}\n" for i in range(140)) + 'okf_version: "0.2"\n---\n# body\n'
    big_index.write_text(long_fm, encoding="utf-8")
    assert B._bundle_is_v02(bundle) is True
    big_index.write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")

    # Path.rglob must never be called by _snapshot/_scan.
    def fail_rglob(self, pattern):
        raise AssertionError(f"Path.rglob should not be called during _scan: {self}/{pattern}")

    monkeypatch.setattr(Path, "rglob", fail_rglob)
    snap = B._snapshot(bundle)
    rels = [r[1] for r in snap.records]
    assert rels == ["a/z.md", "a-b/a.md", "topics/one.md"]


def test_link_graph_lexical_fast_path_skips_resolve_and_keeps_volatile(tmp_path: Path, monkeypatch) -> None:
    """Non-volatile lexical links resolve without Path.resolve() syscalls, exclude symlinks, and preserve volatile."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _concept(bundle, "a")
    _concept(bundle, "b")
    (bundle / "other").mkdir()
    _concept(bundle / "other", "c")
    outside = tmp_path / "outside.md"
    outside.write_text((bundle / "topics" / "a.md").read_text(encoding="utf-8"), encoding="utf-8")
    (bundle / "topics" / "sym.md").symlink_to(outside)

    a_path = bundle / "topics" / "a.md"
    a_path.write_text(
        a_path.read_text(encoding="utf-8")
        + "\nSee [B](./b.md), [Abs](/other/topics/c.md), [Ext](https://x.test/b.md), [Self](a.md), [Sym](sym.md).\n",
        encoding="utf-8",
    )
    b_path = bundle / "topics" / "b.md"
    b_path.write_text(
        b_path.read_text(encoding="utf-8") + "\nVolatile [C](sub/../../other/topics/c.md).\n",
        encoding="utf-8",
    )

    snap = B._snapshot(bundle)
    # Count resolve() calls during _LinkGraph.__init__: non-volatile 'a' must NOT trigger resolve().
    resolve_targets: list[str] = []
    real_resolve = Path.resolve

    def spy_resolve(self, *args, **kwargs):
        resolve_targets.append(str(self))
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", spy_resolve)
    lg = B._LinkGraph(snap)
    assert lg.volatile == {"topics/b.md"}
    assert lg.outbound_of("topics/a.md") == ["topics/b.md", "other/topics/c.md"]
    assert resolve_targets == [], f"non-volatile _LinkGraph init called Path.resolve: {resolve_targets}"
    # Volatile concept still resolves on demand via _outbound.
    assert lg.outbound_of("topics/b.md") == ["other/topics/c.md"]
    assert lg.inbound_of("other/topics/c.md") == ["topics/a.md", "topics/b.md"]


def test_per_builder_derived_locks_cold_start_cat_and_cached_health(tmp_path: Path, monkeypatch) -> None:
    """_Listing/_LinkGraph never wait on _SearchIndex; cold-start cat metadata_for_path(text=...) never waits on _scan;
    B.health() caches per (snapshot, today) with defensive dict copies."""
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    _concept(bundle, "one")
    _concept(bundle, "two")
    one_path = bundle / "topics" / "one.md"
    one_text = one_path.read_text(encoding="utf-8")
    clock = SimpleNamespace(time_ns=lambda: time.time_ns() + 10**9, monotonic_ns=time.monotonic_ns)
    monkeypatch.setattr(B, "time", clock)

    # 1. Cold-start metadata_for_path(text=...) must not block on _scan when no _ready_view exists.
    scan_entered = threading.Event()
    scan_release = threading.Event()
    real_scan = B._scan

    def blocked_scan(*args, **kwargs):
        scan_entered.set()
        scan_release.wait(10)
        return real_scan(*args, **kwargs)

    monkeypatch.setattr(B, "_scan", blocked_scan)
    scanner = threading.Thread(target=B._snapshot, args=(bundle,))
    scanner.start()
    try:
        assert scan_entered.wait(3)
        t0 = time.monotonic()
        meta = B.metadata_for_path(bundle, one_path, one_text)
        elapsed = time.monotonic() - t0
        assert meta is not None and meta["status"] == "stable"
        assert elapsed < 0.5, f"cold-start metadata_for_path blocked on _scan ({elapsed:.2f}s)"
        # Invalid/reserved/symlink/non-v0.2 still fail closed in cold-start fast path.
        assert B.metadata_for_path(bundle, bundle / "index.md", one_text) is None
        assert B.metadata_for_path(bundle, one_path, "---\ntype: [bad\n---\n") is None
        sym_path = bundle / "topics" / "sym.md"
        sym_path.symlink_to(one_path)
        assert B.metadata_for_path(bundle, sym_path, one_text) is None
        sym_path.unlink()
        non_v02 = tmp_path / "non_v02"
        non_v02.mkdir()
        (non_v02 / "index.md").write_text("---\nokf_version: '0.1'\n---\n", encoding="utf-8")
        (non_v02 / "topics").mkdir()
        p_v01 = non_v02 / "topics" / "one.md"
        p_v01.write_text(one_text, encoding="utf-8")
        assert B.metadata_for_path(non_v02, p_v01, one_text) is None
    finally:
        scan_release.set()
        scanner.join(10)

    # 2. Per-builder locks: _Listing and _LinkGraph must not block while _SearchIndex holds its build lock.
    snap = B._snapshot(bundle)
    si_entered = threading.Event()
    si_release = threading.Event()
    real_si_init = B._SearchIndex.__init__

    def blocked_si_init(self, s):
        si_entered.set()
        si_release.wait(10)
        real_si_init(self, s)

    monkeypatch.setattr(B._SearchIndex, "__init__", blocked_si_init)
    si_thread = threading.Thread(target=B._derived, args=(snap, B._SearchIndex))
    si_thread.start()
    try:
        assert si_entered.wait(3)
        t0 = time.monotonic()
        listing = B._derived(snap, B._Listing)
        lg = B._derived(snap, B._LinkGraph)
        h1 = B.health(bundle)
        assert time.monotonic() - t0 < 0.5, "_Listing/_LinkGraph/health blocked behind _SearchIndex"
        assert listing.bundle_v02 and "topics/one.md" in lg.concepts and h1["concepts"] == 2
    finally:
        si_release.set()
        si_thread.join(10)

    # 3. B.health() caches counts per (snapshot, today), returns defensive copies, and invalidates on day change.
    calls = 0
    real_cm = B.concept_metadata

    def spy_cm(fm, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_cm(fm, *args, **kwargs)

    monkeypatch.setattr(B, "concept_metadata", spy_cm)
    B.drop_snapshots()
    h_first = B.health(bundle)
    assert calls == 2
    h_first["by_status"]["stable"] = 9999
    h_second = B.health(bundle)
    assert calls == 2, f"expected cached B.health() to avoid recomputing concept_metadata, got {calls}"
    assert h_second["by_status"]["stable"] == 2

    tomorrow = date.today() + timedelta(days=1)

    class _FakeDate(date):
        @classmethod
        def today(cls):
            return tomorrow

    monkeypatch.setattr(B, "date", _FakeDate)
    h_next_day = B.health(bundle)
    assert calls == 4, "expected B.health() cache to recompute when date.today() advances"
    assert h_next_day["concepts"] == 2
