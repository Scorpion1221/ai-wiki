"""Tests for bit-sliced n-gram _GrepIndex, 1:1 re.IGNORECASE folding, and sound regex AST prefilter."""
from __future__ import annotations

import gc
import os
import re
import time
import weakref
from pathlib import Path
from types import SimpleNamespace

import pytest

from aiwiki.service import bundle as B

_YAML_HEADER = """---
type: Risk
title: {title}
description: {desc}
tags: [test]
status: stable
generated: {{by: "process:test", at: "2026-12-31T00:00:00Z"}}
stale_after: 2099-01-01
sources:
  - {{id: "src-{src_id}", resource: "/sources/{src_ref}.md.source"}}
verified:
  - {{by: "process:auditor", at: "2026-12-31T01:00:00Z"}}
---
"""


def _init_bundle(root: Path) -> None:
    B.scaffold(root, "grep-test")


def _write_concept(
    root: Path,
    rel: str,
    body: str,
    *,
    title: str = "Concept",
    desc: str = "Description text",
    src_id: str = "default",
    src_ref: str = "src-default",
    newline: str = "\n",
) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    header = _YAML_HEADER.format(title=title, desc=desc, src_id=src_id, src_ref=src_ref)
    content = (header + "\n# Summary\n\n" + body + "\n").replace("\n", newline)
    path.write_bytes(content.encode("utf-8"))
    return path


def _brute_grep(root: Path, pattern: str, subdir: str | None = None, fixed: bool = False) -> list[dict]:
    rx = re.compile(re.escape(pattern) if fixed else pattern, re.IGNORECASE)
    hits: list[dict] = []
    for _p, rel, _fm, _body, text in B._concept_records(root):
        if not B._in_dir(rel, subdir):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                hits.append({"path": rel, "line": n, "text": line.strip()})
    return hits


@pytest.fixture(autouse=True)
def _clean_snapshots():
    B.drop_snapshots()
    yield
    B.drop_snapshots()


@pytest.fixture
def settled(monkeypatch):
    """Ensure every write is older than the racy window so snapshots settle immediately."""
    clock = SimpleNamespace(
        time_ns=lambda: time.time_ns() + 10**10,
        monotonic_ns=time.monotonic_ns,
        monotonic=time.monotonic,
    )
    monkeypatch.setattr(B, "time", clock)


def test_fold_icase_1to1_linebreak_and_unicode_soundness() -> None:
    """_fold_icase preserves 1:1 length, splitlines boundaries, and re.IGNORECASE equivalence across all Unicode."""
    breaks = set("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")
    for cp in range(0x110000):
        ch = chr(cp)
        folded = B._fold_icase(ch)
        assert len(folded) == 1, f"U+{cp:04X} folded to len {len(folded)}: {folded!r}"
        assert (ch in breaks) == (folded in breaks), f"U+{cp:04X} changed linebreak class"

    equiv_pairs = [
        ("i", "İ"),
        ("i", "ı"),
        ("I", "İ"),
        ("I", "ı"),
        ("s", "ſ"),
        ("S", "ſ"),
        ("k", "K"),
        ("K", "K"),
        ("σ", "ς"),
        ("Σ", "ς"),
        ("μ", "µ"),
        ("Μ", "µ"),
        ("β", "ϐ"),
        ("φ", "ϕ"),
        ("ﬅ", "ﬆ"),
    ]
    for a, b in equiv_pairs:
        assert re.compile(re.escape(a), re.IGNORECASE).fullmatch(b)
        assert B._fold_icase(a) == B._fold_icase(b), f"{a!r} vs {b!r}"


def test_grep_unicode_extra_fold_docs(tmp_path: Path, settled) -> None:
    """Docs with İ, ı, ſ, K match ASCII case-insensitive regex and fixed=True queries identically."""
    _init_bundle(tmp_path)
    _write_concept(tmp_path, "topics/tr.md", "City İSTANBUL and Diyarbakır\nTemp 300K and Congreſs\nΣigma ς")
    _write_concept(tmp_path, "topics/plain.md", "Plain ASCII unrelated document")
    snap = B._snapshot(tmp_path)
    assert len(snap.records) == 2

    gidx = B._derived(snap, B._GrepIndex)
    assert gidx.extra_fold_mask.bit_count() == 1

    for q in [
        "istanbul",
        "is",
        "bakir",
        "300k",
        "congress",
        "ſ",
        "İ",
        "ı",
        "K",
        "ςigma",
        "σigma",
        "ς",
        "istanbul|congress",
        r"300k.*congre[s]",
    ]:
        for fixed in (False, True):
            got = B.grep(tmp_path, q, fixed=fixed)
            want = _brute_grep(tmp_path, q, fixed=fixed)
            assert got == want, (q, fixed)
            if not (fixed and q in ("istanbul|congress", r"300k.*congre[s]")):
                assert len(got) >= 1, f"expected >=1 hit for {(q, fixed)}"


def test_numpy_and_pure_python_grep_bitset_parity() -> None:
    """NumPy and pure-Python bitset builders produce bit-for-bit identical structures."""
    texts = [
        "",
        "a",
        "ab",
        "Plain ASCII text with TICK-11873 and isCancel()",
        "中文内容：自伤、自杀、年包续费与扣款失败 100%",
        "Emoji non-BMP 🚀🎉🔥 + Turkish İSTANBUL and Congreſs ſ + 300K",
        "Mixed line\r\nCRLF\u2028line sep\u2029para sep",
    ]
    py_bs = B._build_grep_bitset_py(texts)
    assert py_bs.n_docs == len(texts)
    assert py_bs.extra_fold_mask == (1 << 5)
    if B._np is not None:
        np_bs = B._build_grep_bitset_np(texts)
        assert np_bs == py_bs


def test_grep_prefilter_exact_equivalence_tricky_regexes_and_frontmatter(tmp_path: Path, settled) -> None:
    """Sound AST prefilter matches brute-force grep hit-for-hit across tricky regexes, frontmatter, and linebreaks."""
    _init_bundle(tmp_path)
    _write_concept(
        tmp_path,
        "risks/pay.md",
        (
            "paySuccessRecord daily partition table\n"
            "subscriptionType=solver and solver=subscriptionType\n"
            "TICK-11077 SOUND_OFF_NOTICE\n"
            "URL https://example.org and http://example.com\n"
            "Price R$ 29.90 / month and 巴西 49.90 月付\n"
            "act_12345678901 and zip code\n"
            "foo-foo repeated token\n"
            "CaseSensitiveOnly MixedCase\n"
            "ab ac abd acd aab aaab\n"
            "second line [x](y.md)\n"
        ),
        src_id="tick-11873-fm",
        src_ref="tick-11873-frontmatter-only",
    )
    _write_concept(
        tmp_path,
        "metrics/cjk.md",
        "印度 INR 扣款失败 与 续费\n自伤 风险评估\n狐狸 骂 吐槽\nCNA9 vs CNAa\n",
        src_id="cjk",
        src_ref="batch-2026-12-31-cjk",
    )
    _write_concept(
        tmp_path,
        "features/crlf.md",
        "first line\nsecond word\nalpha beta",
        newline="\r\n",
    )
    _write_concept(
        tmp_path,
        "features/linesep.md",
        "before\u2028^after_sep\u2029end_para",
    )
    assert len(B._snapshot(tmp_path).records) == 4

    patterns_expect_hit = [
        # Prefix-factored branches (re._parser factors common 'pay' and 's')
        "pay_latest_source_commit|paySuccessRecord.*partition|pay_success_record.*_PARTITION",
        "subscriptionType.*solver|solver.*subscriptionType",
        "TICK-(11077|6469|3494)|SOUND_OFF_NOTICE",
        # Frontmatter-only matches (sources:, status:, generated:)
        "tick-11873-frontmatter-only",
        "status: stable",
        "process:auditor",
        # CJK 1-char, 2-char, and mixed branches
        "self_harm|自伤|自杀|TICK-11873",
        "INR.*(续费|扣款|renew)|印度.*(续费|扣款)",
        "狐狸.{0,10}(脏话|骂|吐槽)",
        r"R\$ ?[0-9.,]+ ?/ ?(月|month)|巴西.{0,40}月付",
        # Optional / repeat / char classes / anchors / lookarounds / inline flags
        "https?://",
        r"a[bc]d",
        r"a[a-b]b",
        r"CNA[^a-z]",
        r"CNA[^x]",
        r"\bzip\b",
        r"act_[0-9]{10,}",
        r"^second \w+",
        r"beta$",
        r"\Afirst",
        r"beta\Z",
        r"after_sep$",
        r"(?<=https://)example",
        r"example(?=\.org)",
        r"a(?!z)b",
        r"a(?<!z)b",
        r"a(?:(?=b)b)d",
        r"(?-i:CaseSensitiveOnly)",
        r"(?a:example)",
        r"(?x) pay Success # comment\n Record",
        r"(?s)first.line",
        r"(\w+)-\1",
        r"(f)?(?(1)oo|bar)",
        r"foo|",
        r"nonexistent_branch_99|.*",
        r"(a|b)?c",
        r"(a|b.*)?c",
        r"a(?:b.*c)?d",
        r"(a*)+",
        r"(|a)+",
        r"a{3}b",
        r"a{2,5}b",
        "",
        # Deeply nested regex (tests AST budget fail-open)
        "(" * 40 + "example" + ")" * 40,
    ]
    patterns_zero_hit = [
        r"(?-i:casesensitiveonly)",
        r"a{1000000}",
        r"foo\nbar",
        r"foo\n?bar",
        r"nonexistent_token_xyz_123",
    ]
    for pat in patterns_expect_hit:
        got = B.grep(tmp_path, pat)
        want = _brute_grep(tmp_path, pat)
        assert got == want and len(got) >= 1, f"regex mismatch/empty: {pat!r}"
        assert B.grep(tmp_path, pat, subdir="risks") == _brute_grep(tmp_path, pat, subdir="risks"), (
            f"subdir mismatch: {pat!r}"
        )
    for pat in patterns_zero_hit:
        assert B.grep(tmp_path, pat) == _brute_grep(tmp_path, pat) == [], f"zero-hit mismatch: {pat!r}"

    # fixed=True with regex metacharacters
    for lit in ["](y.md)", "R$ 29.90", "paySuccessRecord", "tick-11873-frontmatter-only", ""]:
        got = B.grep(tmp_path, lit, fixed=True)
        want = _brute_grep(tmp_path, lit, fixed=True)
        assert got == want and len(got) >= 1, f"fixed mismatch: {lit!r}"

    # Invalid regex still raises re.error
    with pytest.raises(re.error):
        B.grep(tmp_path, "[unclosed")

    # Verify AST structure invariants directly (prefix distribution, OR-with-None short-circuit, non-exact repeat)
    assert B._compile_literal_expr("foo|.*") is None
    assert B._compile_literal_expr("a(?:b.*c)?d") == ("A", (("L", "a"), ("L", "d")))
    assert B._compile_literal_expr("paySuccessRecord.*partition|pay_latest") == (
        "O",
        (("A", (("L", "paysuccessrecord"), ("L", "partition"))), ("L", "pay_latest")),
    )
    assert B._compile_literal_expr("CNA[^x]") == ("L", "cna")
    assert B._compile_literal_expr("a[0-2]b") == ("O", (("L", "a0b"), ("L", "a1b"), ("L", "a2b")))


def test_grep_prefilter_actually_skips_irrelevant_docs_both_np_and_py(tmp_path: Path, settled, monkeypatch) -> None:
    """Prefilter eliminates irrelevant documents before doc folding / line splitting (both NumPy & pure-Python)."""
    _init_bundle(tmp_path)
    for i in range(40):
        _write_concept(tmp_path, f"topics/doc-{i:02d}.md", f"Generic filler paragraph number {i}", src_id=f"d{i}")
    _write_concept(tmp_path, "topics/target.md", "Unique token XYZZY_QUUX_98765 QZ 骂 appears here", src_id="tgt")

    snap = B._snapshot(tmp_path)
    assert len(snap.records) == 41
    gidx = B._derived(snap, B._GrepIndex)
    expr = B._compile_literal_expr("XYZZY_QUUX_98765", fixed=False)
    assert expr == ("L", "xyzzy_quux_98765")
    cands = gidx.candidate_docs(expr)
    assert 1 <= len(cands) <= 3
    assert any(snap.records[d][1] == "topics/target.md" for d in cands)
    bi_cands = gidx.candidate_docs(B._compile_literal_expr("QZ", fixed=False))
    assert 1 <= len(bi_cands) <= 5
    assert any(snap.records[d][1] == "topics/target.md" for d in bi_cands)
    cjk1_cands = gidx.candidate_docs(B._compile_literal_expr("骂", fixed=False))
    assert 1 <= len(cjk1_cands) <= 5
    assert any(snap.records[d][1] == "topics/target.md" for d in cjk1_cands)
    hits = B.grep(tmp_path, "XYZZY_QUUX_98765")
    assert len(hits) == 1 and hits[0]["path"] == "topics/target.md"

    # Also verify pure-Python fallback path when _np is None
    monkeypatch.setattr(B, "_np", None)
    B.drop_snapshots()
    snap_py = B._snapshot(tmp_path)
    gidx_py = B._derived(snap_py, B._GrepIndex)
    assert gidx_py._base == gidx._base
    assert B.grep(tmp_path, "XYZZY_QUUX_98765") == hits


def test_grep_index_base_overlay_incremental_compaction_and_gc(tmp_path: Path, settled) -> None:
    """Pulls share immutable _GrepBitset base via Base+Overlay, drop old snapshots on GC, and compact cleanly."""
    _init_bundle(tmp_path)
    for i in range(12):
        _write_concept(tmp_path, f"topics/c{i:02d}.md", f"Baseline concept {i} token_alpha_{i:02d}", src_id=f"c{i}")

    snap1 = B._snapshot(tmp_path)
    assert len(snap1.records) == 12
    idx1 = B._derived(snap1, B._GrepIndex)
    assert idx1._overlay is None
    base1 = idx1._base

    # Edit 1 doc (adds ſ), add 1 doc (adds İ), delete 1 doc
    _write_concept(tmp_path, "topics/c05.md", "Edited concept 5 token_beta_05 and Congreſs", src_id="c5")
    _write_concept(tmp_path, "topics/c99.md", "Added concept 99 İSTANBUL token_gamma_99", src_id="c99")
    (tmp_path / "topics" / "c02.md").unlink()

    snap2 = B._snapshot(tmp_path)
    assert len(snap2.records) == 12
    idx2 = B._derived(snap2, B._GrepIndex)
    assert idx2._base is base1  # shared immutable base!
    assert idx2._overlay is not None
    assert len(idx2._overlay_docs) == 2
    assert idx2.extra_fold_mask.bit_count() == 2

    # Verify exact parity against fresh full rebuild
    fresh2 = B._GrepIndex(B._Snapshot(snap2.root, snap2.fingerprint, snap2.okf_version, snap2.records, 0, True))
    assert idx2.extra_fold_mask == fresh2.extra_fold_mask
    for q in [
        "token_alpha_00",
        "token_alpha_02",
        "token_alpha_05",
        "token_beta_05",
        "token_gamma_99",
        "congress",
        "istanbul",
        "token_alpha_01|token_gamma_99",
    ]:
        expr = B._compile_literal_expr(q, fixed=False)
        assert idx2.candidate_docs(expr) == fresh2.candidate_docs(expr), q
        assert B.grep(tmp_path, q) == _brute_grep(tmp_path, q), q

    # Check weakref GC: dropping snap1 & idx1 while holding snap2 & idx2 must free snap1
    ref_snap1 = weakref.ref(snap1)
    del snap1, idx1
    gc.collect()
    assert ref_snap1() is None

    # Edit c99 to remove İ and verify extra_fold_mask clears that bit
    _write_concept(tmp_path, "topics/c99.md", "Added concept 99 plain token_gamma_99", src_id="c99")
    snap2b = B._snapshot(tmp_path)
    idx2b = B._derived(snap2b, B._GrepIndex)
    assert idx2b._base is base1
    assert idx2b.extra_fold_mask.bit_count() == 1
    assert B.grep(tmp_path, "istanbul") == []
    assert len(B.grep(tmp_path, "congress")) == 1

    # Test compaction when overlay exceeds _GREP_COMPACT_DOCS
    orig_limit = B._GREP_COMPACT_DOCS
    try:
        B._GREP_COMPACT_DOCS = 2
        _write_concept(tmp_path, "topics/c06.md", "Edited concept 6 trigger_compact", src_id="c6")
        snap3 = B._snapshot(tmp_path)
        idx3 = B._derived(snap3, B._GrepIndex)
        assert idx3._overlay is None
        assert idx3._base is not base1
        assert [h["path"] for h in B.grep(tmp_path, "trigger_compact")] == ["topics/c06.md"]
        assert [h["path"] for h in B.grep(tmp_path, "congress")] == ["topics/c05.md"]
    finally:
        B._GREP_COMPACT_DOCS = orig_limit


def test_warm_cold_start_builds_grep_index_after_handover_and_incremental_before_handover(
    tmp_path: Path, settled, monkeypatch
) -> None:
    """Cold start hands over _prepared before building _GrepIndex; incremental pull builds it before handover."""
    _init_bundle(tmp_path)
    _write_concept(tmp_path, "topics/one.md", "Alpha needle one", src_id="one")
    _write_concept(tmp_path, "topics/two.md", "Beta needle two", src_id="two")

    events: list[tuple[str, bool]] = []
    real_init = B._GrepIndex.__init__

    def spy_init(self, snapshot):
        prep = B._prepared.get(tmp_path)
        already_handed_over = prep is not None and prep.snapshot is snapshot
        events.append(("grep_init", already_handed_over))
        real_init(self, snapshot)

    monkeypatch.setattr(B._GrepIndex, "__init__", spy_init)

    # 1. Cold start: _prepared must already be handed over when _GrepIndex builds
    assert B.warm(tmp_path) is False
    assert events == [("grep_init", True)]
    snap1 = B._prepared[tmp_path].snapshot
    assert len(snap1.records) == 2
    assert B._GrepIndex in snap1.derived
    base1 = snap1.derived[B._GrepIndex]._base

    # 2. Incremental pull: previous snapshot already has _GrepIndex -> build BEFORE handover & share base!
    _write_concept(tmp_path, "topics/two.md", "Beta needle two updated_pull", src_id="two")
    assert B.warm(tmp_path) is False
    assert events == [("grep_init", True), ("grep_init", False)]
    snap2 = B._prepared[tmp_path].snapshot
    assert B._GrepIndex in snap2.derived
    assert snap2.derived[B._GrepIndex]._base is base1
    assert [h["path"] for h in B.grep(tmp_path, "updated_pull")] == ["topics/two.md"]


def test_grep_edge_cases_empty_bundle_long_literal_wide_branch_and_unchanged_rescan(tmp_path: Path, settled) -> None:
    """Empty bundle, >256-char literals, >32 branches, and unchanged-text rescan all work cleanly."""
    _init_bundle(tmp_path)
    assert B.grep(tmp_path, "anything") == []

    long_tok = "ab" * 160  # 320 chars (> _GREP_MAX_LIT_LEN=256 and > _GREP_MAX_TRIGRAM_PROBES)
    _write_concept(tmp_path, "topics/long.md", f"Header {long_tok} tail\nbranch_35_hit", src_id="long")
    _write_concept(tmp_path, "topics/other.md", "Unrelated text", src_id="other")
    snap1 = B._snapshot(tmp_path)
    idx1 = B._derived(snap1, B._GrepIndex)

    # Long literal (>256 chars): fixed=True tests strided trigram probing; compact repeat tests _GREP_MAX_LIT_LEN
    assert B._compile_literal_expr(long_tok, fixed=True) == ("L", long_tok)
    assert B.grep(tmp_path, long_tok, fixed=True) == _brute_grep(tmp_path, long_tok, fixed=True)
    assert len(B.grep(tmp_path, long_tok, fixed=True)) == 1
    assert B.grep(tmp_path, long_tok) == _brute_grep(tmp_path, long_tok)
    assert len(B.grep(tmp_path, long_tok)) == 1
    compact_long = "(?:" + "ab" * 20 + "){7}a"
    assert B._compile_literal_expr(compact_long, fixed=False) is not None
    assert B.grep(tmp_path, compact_long) == _brute_grep(tmp_path, compact_long)
    assert len(B.grep(tmp_path, compact_long)) == 1

    # Wide alternation (>32 branches)
    wide_pat = "|".join(f"branch_{i:02d}_hit" for i in range(40))
    assert B.grep(tmp_path, wide_pat) == _brute_grep(tmp_path, wide_pat)
    assert len(B.grep(tmp_path, wide_pat)) == 1

    # Advance file mtime deterministically without changing text -> forces new _Snapshot hitting zero-change fast path
    p = tmp_path / "topics" / "other.md"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    snap2 = B._snapshot(tmp_path)
    assert snap2 is not snap1
    idx2 = B._derived(snap2, B._GrepIndex)
    assert idx2._base is idx1._base
    assert idx2._overlay is idx1._overlay
    assert B.grep(tmp_path, wide_pat) == _brute_grep(tmp_path, wide_pat)

    # 2-hop _previous_derived symmetry: intermediate grep-only snapshot does not block _SearchIndex reuse
    si0 = B._derived(snap2, B._SearchIndex)
    assert si0 is not None
    p3 = _write_concept(tmp_path, "topics/other.md", "Unrelated text v2 step", src_id="other")
    st3 = p3.stat()
    os.utime(p3, ns=(st3.st_atime_ns, st3.st_mtime_ns + 2_000_000_000))
    snap3 = B._snapshot(tmp_path)
    assert snap3 is not snap2
    B._derived(snap3, B._GrepIndex)
    assert B._SearchIndex not in snap3.derived
    p4 = _write_concept(tmp_path, "topics/other.md", "Unrelated text v3 distinct length", src_id="other")
    st4 = p4.stat()
    os.utime(p4, ns=(st4.st_atime_ns, st4.st_mtime_ns + 3_000_000_000))
    snap4 = B._snapshot(tmp_path)
    assert snap4 is not snap3
    assert B._previous_derived(snap4, B._SearchIndex) is si0
    assert B._previous_derived(snap4, B._GrepIndex) is snap3.derived[B._GrepIndex]
    si4 = B._derived(snap4, B._SearchIndex)
    assert si4._inv_base is si0._inv_base
