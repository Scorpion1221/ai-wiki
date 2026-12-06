"""Behavioral tests for 0.3.56 progressive disclosure, UTF-8 byte budgets, and lossless chunking.

Covers Claude Code, Codex, and Antigravity/Gemini CLI read ergonomics:
- cat: always-folded sources in non---full text reads, UTF-8 byte budget (<=7,800B default),
  lossless --chunk partitioning (''.join(chunks) == folded), Remaining Sections TOC,
  --section ranges/lists/dedup/sub-chunking, --toc bytes column & cap, --save/--out handoff,
  and friendly one-path-per-command error on multi-path cat.
- search: compact L0 default columns, --top-k 8 default, --offset pagination (no --top-k 1000 bomb),
  and UTF-8 byte cap in text mode while keeping --json unbounded.
- grep: default --limit 20, --offset pagination, match-centered line trimming, and UTF-8 byte cap.
- ls / links: bounded pagination (--limit / --offset) and UTF-8 byte cap in text mode.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiwiki.cli import main as cli


def _make_long_chinese_concept(num_sections: int = 8, chars_per_section: int = 900) -> str:
    sources = "\n".join(
        f"  - {{id: src-{i}, resource: /sources/item-{i:02d}.md.source, title: '来源文档编号 {i:02d} 完整标题说明'}}"
        for i in range(1, 13)
    )
    sections = []
    for i in range(1, num_sections + 1):
        heading = "# Summary" if i == 1 else f"## 第 {i} 节 核心规则与边界条件_{i}"
        para = (f"第{i}节正文段落内容用于测试中文三字节编码与分块无损拼接边界条件_{i}_" * 25)[:chars_per_section]
        sections.append(f"{heading}\n\n{para}\n\n{para}\n")
    return (
        "---\n"
        "type: Feature\n"
        "title: 中文长概念页渐进披露与分块测试\n"
        "description: 验证 UTF-8 字节上限与无损分块\n"
        "status: stable\n"
        "stale_after: '2027-06-01'\n"
        "generated: {by: process:curator, at: '2026-12-01T00:00:00Z'}\n"
        "verified: {by: process:audit, at: '2026-12-02T00:00:00Z'}\n"
        "sources:\n"
        f"{sources}\n"
        "---\n\n"
        + "\n".join(sections)
    )


_META = {
    "status": "stable",
    "trust": "machine-confirmed",
    "freshness": "fresh",
    "verification_current": True,
    "generated_at": "2026-12-01T00:00:00Z",
    "verified_at": "2026-12-02T00:00:00Z",
    "stale_on": "2027-06-01",
    "freshness_basis": "declared",
}


def test_cat_short_chinese_doc_folds_sources_and_stays_under_byte_budget(monkeypatch, capsys) -> None:
    """A 3,000-char Chinese doc with 12 sources exceeds 9.9 KB raw UTF-8 if sources aren't folded;
    default cat must always fold sources and stay strictly under 7,800 UTF-8 bytes."""
    doc = _make_long_chinese_concept(num_sections=2, chars_per_section=450)
    assert len(doc) < 8000
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "features/short-zh.md", "content": doc, "metadata": _META}
    )

    assert cli.main(["cat", "features/short-zh.md"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) <= 7800
    assert "<12 entries;" in out
    assert "第 2 节 核心规则与边界条件_2" in out

    # Explicit --full still prints raw unfolded sources verbatim
    assert cli.main(["cat", "features/short-zh.md", "--full"]) == 0
    full_out = capsys.readouterr().out
    assert full_out == doc


def test_cat_long_chinese_doc_progressive_chunk1_and_lossless_sequential_chunks(monkeypatch, capsys) -> None:
    """Long doc (>7,500B UTF-8): default cat prints Chunk 1 + Remaining Sections TOC + --chunk 2/--section hints
    within <=7,800B, never puts --full first, and iterating --chunk 1..N reconstructs 100% of folded text."""
    doc = _make_long_chinese_concept(num_sections=8, chars_per_section=900)
    folded = cli._fold_sources(doc, "features/long-zh.md")
    assert len(folded.encode("utf-8")) > 20000

    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "features/long-zh.md", "content": doc, "metadata": _META}
    )

    # Default cat = Chunk 1 + remaining TOC
    assert cli.main(["cat", "features/long-zh.md"]) == 0
    out1 = capsys.readouterr().out
    assert len(out1.encode("utf-8")) <= 7800
    assert "remaining_sections[" in out1
    assert "--chunk 2" in out1
    assert "--section " in out1
    # Must NOT lead with --full in the help table
    help_idx = out1.find("help[")
    assert help_idx != -1
    assert out1.find("--chunk 2", help_idx) < (out1.find("--full", help_idx) if "--full" in out1[help_idx:] else 10**9)

    # Lossless partition check via --chunk 1..N
    chunks_expected = cli._chunk_text(folded, cli._chunk_body_budget(cli._DEFAULT_CAT_BYTES))
    assert len(chunks_expected) >= 3
    assert "".join(chunks_expected) == folded

    reconstructed = []
    for k in range(1, len(chunks_expected) + 1):
        assert cli.main(["cat", "features/long-zh.md", "--chunk", str(k)]) == 0
        out_k = capsys.readouterr().out
        assert len(out_k.encode("utf-8")) <= 7800
        assert f"chunk={k}/{len(chunks_expected)}" in out_k
        if k < len(chunks_expected):
            assert f"--chunk {k + 1}" in out_k
        else:
            assert "end of document" in out_k
        # Strip banner (first line) and trailing navigation footer without eating chunk_body's trailing newline
        after_banner = out_k.split("\n", 1)[1]
        body_part = after_banner.split("<!-- ai-wiki: ", 1)[0]
        reconstructed.append(body_part)

    assert "".join(reconstructed) == folded

    # Out-of-range chunk fails cleanly with structured error
    assert cli.main(["cat", "features/long-zh.md", "--chunk", str(len(chunks_expected) + 1)]) == 1
    err_out = capsys.readouterr().out
    assert "out of range" in err_out.lower() or "chunk" in err_out.lower()


def test_cat_section_range_dedup_and_giant_section_subchunking(monkeypatch, capsys) -> None:
    """--section supports ranges/lists (deduping nested H3 inside H2) and auto-chunks giant sections >7.5KB."""
    giant_body = ("超大单节测试正文内容用于验证单个章节超过字节上限时的自动分块功能。" * 120) + "\n"
    sample = (
        "---\ntitle: Giant Section\nstatus: stable\n---\n\n"
        "## Summary\n\nShort summary.\n\n"
        "## Parent Section\n\nParent intro.\n\n"
        "### Child Subsection\n\nChild details.\n\n"
        "## Giant Section\n\n" + giant_body + "\n" + giant_body + "\n"
        "## Tail Section\n\nTail notes.\n"
    )
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "risks/giant.md", "content": sample, "metadata": _META}
    )

    # Range 2-3 selects Parent (2) + Child (3) WITHOUT duplicating Child details
    assert cli.main(["cat", "risks/giant.md", "--section", "2-3"]) == 0
    range_out = capsys.readouterr().out
    assert range_out.count("Child details.") == 1
    assert "Parent intro." in range_out
    assert "Tail notes." not in range_out

    # Comma list 1,5 selects Summary + Tail
    assert cli.main(["cat", "risks/giant.md", "--section", "1,5"]) == 0
    list_out = capsys.readouterr().out
    assert "Short summary." in list_out and "Tail notes." in list_out
    assert "Parent intro." not in list_out

    # Giant section (index 4) auto-chunks within <=7,800B and supports --section 4 --chunk 2
    assert cli.main(["cat", "risks/giant.md", "--section", "4"]) == 0
    g1 = capsys.readouterr().out
    assert len(g1.encode("utf-8")) <= 7800
    assert "--section 4 --chunk 2" in g1

    assert cli.main(["cat", "risks/giant.md", "--section", "4", "--chunk", "2"]) == 0
    g2 = capsys.readouterr().out
    assert len(g2.encode("utf-8")) <= 7800
    assert "chunk=2/" in g2


def test_cat_save_and_out_file_handoff(monkeypatch, capsys, tmp_path: Path) -> None:
    """--save and --out write the complete raw document to disk and print a tiny <600B TOON receipt."""
    doc = _make_long_chinese_concept(num_sections=6, chars_per_section=700)
    monkeypatch.setattr(cli, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "features/save-me.md", "content": doc, "metadata": _META}
    )

    assert cli.main(["cat", "features/save-me.md", "--save"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) < 800
    assert "saved:" in out
    saved_file = tmp_path / "cache" / "default" / "features" / "save-me.md"
    assert saved_file.is_file()
    assert saved_file.read_text(encoding="utf-8") == doc

    explicit = tmp_path / "custom.md"
    assert cli.main(["cat", "features/save-me.md", "--out", str(explicit)]) == 0
    assert explicit.read_text(encoding="utf-8") == doc


def test_cat_multi_path_gives_friendly_one_path_per_command_error(capsys) -> None:
    """Multi-path cat is refused cleanly with one runnable `ai-wiki cat <path>` command per path."""
    with pytest.raises(SystemExit) as exc:
        cli.main(["cat", "features/a.md", "risks/b.md"])
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "one path per command" in out.lower()
    assert '"ai-wiki cat features/a.md"' in out
    assert '"ai-wiki cat risks/b.md"' in out


def test_search_progressive_compact_defaults_offset_and_byte_budget(monkeypatch, capsys) -> None:
    """search defaults to top_k=8, compact L0 columns, --offset pagination (never --top-k 1000),
    and enforces <=7,800B UTF-8 budget in text mode while keeping --json unbounded."""
    rows = [
        {
            "path": f"features/concept-{i:02d}.md",
            "title": f"中文概念标题编号 {i:02d} 用于测试紧凑检索输出字节控制",
            "status": "stable",
            "trust": "machine-confirmed",
            "freshness": "fresh",
            "verification_current": True,
            "generated_at": "2026-12-01T00:00:00Z",
            "verified_at": "2026-12-02T00:00:00Z",
            "stale_on": "2027-06-01",
            "freshness_basis": "declared",
            "retrieval": "both",
            "score": 10.0 - i * 0.1,
            "snippet": "这是一段用于测试渐进式披露检索摘要长度裁剪和字节预算控制的中文命中片段内容。" * 4,
            "hub": "hubs/ai-writing-tools-hub.md" if i == 1 else None,
            "match": {"phrase": False, "coverage": 1.0, "fields": ["title", "body"], "terms": ["humanizer"]},
        }
        for i in range(1, 51)
    ]
    asked: list[dict] = []

    def fake_api(route, **kw):
        assert route == "/search"
        asked.append(kw)
        return {"results": rows[: kw["top_k"]], "total": 2500, "retrieval": {"mode": "hybrid"}}

    monkeypatch.setattr(cli, "_api", fake_api)

    # Default search: top_k=8, compact columns (~3KB), help suggests --offset 8 (NOT --top-k 1000!)
    assert cli.main(["search", "Humanizer"]) == 0
    out = capsys.readouterr().out
    assert asked[-1]["top_k"] == 8
    assert len(out.encode("utf-8")) <= 4500
    assert "results[8]{" in out
    assert "[hub: hubs/ai-writing-tools-hub.md]" in out
    assert "--top-k 1000" not in out
    assert "--offset 8" in out

    # Explicit --offset 8 pages cleanly to rows 9..16
    assert cli.main(["search", "Humanizer", "--offset", "8"]) == 0
    out_p2 = capsys.readouterr().out
    assert asked[-1]["top_k"] == 16
    assert "features/concept-09.md" in out_p2
    assert "features/concept-01.md" not in out_p2
    assert "offset: 8" in out_p2
    assert "--offset 16" in out_p2

    # Large --top-k 50 in text mode is safely capped under 7,800B UTF-8
    assert cli.main(["search", "Humanizer", "--top-k", "50"]) == 0
    out_big = capsys.readouterr().out
    assert len(out_big.encode("utf-8")) <= 7800
    assert "truncated: true" in out_big

    # --json remains unbounded for eval/scripts
    assert cli.main(["search", "Humanizer", "--top-k", "50", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["results"]) == 50 and payload["shown"] == 50


def test_grep_windowed_snippets_default_limit_20_offset_and_byte_budget(monkeypatch, capsys) -> None:
    """grep defaults to limit=20, trims long lines around the match, supports --offset, and stays <=7,800B."""
    long_line = ("前导无关长文本内容" * 40) + "protectedBlocks_MATCH_HERE" + ("尾部无关长文本内容" * 40)
    hits = [{"path": f"features/doc-{i:02d}.md", "line": i + 10, "text": long_line} for i in range(1, 81)]
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"hits": hits})

    assert cli.main(["grep", "protectedBlocks_MATCH_HERE", "--fixed"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) <= 7800
    assert "protectedBlocks_MATCH_HERE" in out
    assert "…" in out
    assert "--offset " in out
    assert "--limit 0" not in out

    # Short hits verify default --limit 20 cap (even when 80 rows fit in 7.5KB)
    short_hits = [{"path": f"f/{i:02d}.md", "line": i, "text": "hit"} for i in range(1, 50)]
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"hits": short_hits})
    assert cli.main(["grep", "hit", "--fixed"]) == 0
    short_out = capsys.readouterr().out
    assert "shown: 20" in short_out and "total: 49" in short_out

    # --offset 20 returns next page
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"hits": hits})
    assert cli.main(["grep", "protectedBlocks_MATCH_HERE", "--fixed", "--offset", "20", "--limit", "5"]) == 0
    out_p2 = capsys.readouterr().out
    assert "features/doc-21.md" in out_p2
    assert "features/doc-01.md" not in out_p2


def test_ls_and_links_bounded_pagination_and_byte_budget(monkeypatch, capsys) -> None:
    """Large ls directory and high-fan-in links stay <=7,800B in text mode with --offset pagination."""
    ls_items = [
        {
            "path": f"features/long-feature-name-{i:03d}.md",
            "kind": "concept",
            "type": "Feature",
            "title": f"功能描述长标题 {i:03d} 用于验证目录列举字节上限控制",
            "status": "stable",
            "trust": "machine-confirmed",
            "freshness": "fresh",
            "verification_current": True,
            "generated_at": "2026-12-01T00:00:00Z",
            "verified_at": "2026-12-02T00:00:00Z",
            "stale_on": "2027-06-01",
            "freshness_basis": "declared",
        }
        for i in range(1, 121)
    ]
    links_resp = {
        "path": "hubs/big-hub.md",
        "title": "Big Hub",
        "outbound": [
            {"path": f"features/out-{i:02d}.md", "title": f"出链概念标题 {i:02d}", "type": "Feature"}
            for i in range(1, 45)
        ],
        "inbound": [
            {"path": f"risks/in-{i:02d}.md", "title": f"入链概念标题 {i:02d}", "type": "Risk"}
            for i in range(1, 85)
        ],
    }

    def fake_api(route, **kw):
        if route == "/ls":
            return {"items": ls_items}
        if route == "/links":
            return links_resp
        raise AssertionError(route)

    monkeypatch.setattr(cli, "_api", fake_api)

    assert cli.main(["ls", "features"]) == 0
    ls_out = capsys.readouterr().out
    assert len(ls_out.encode("utf-8")) <= 7800
    assert "truncated: true" in ls_out
    assert "--offset " in ls_out

    assert cli.main(["links", "hubs/big-hub.md"]) == 0
    links_out = capsys.readouterr().out
    assert len(links_out.encode("utf-8")) <= 7800
    assert "--offset " in links_out


def test_aiwiki_max_bytes_env_override(monkeypatch, capsys) -> None:
    """$AIWIKI_MAX_BYTES overrides the default byte budget cleanly."""
    doc = _make_long_chinese_concept(num_sections=4, chars_per_section=500)
    monkeypatch.setenv("AIWIKI_MAX_BYTES", "3500")
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"path": "features/env.md", "content": doc, "metadata": _META})

    assert cli.main(["cat", "features/env.md"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) <= 3800
    assert "--chunk 2" in out


def test_r1_p1_1_multipath_cat_quotes_double_dash_and_bundle_preservation(capsys) -> None:
    """P1-1 + P3-2: apostrophes, `--`, space+dash filenames, and `-b` bundle flag work without crashing."""
    # Apostrophe in filename must not crash shlex.split with ValueError
    with pytest.raises(SystemExit) as exc:
        cli.main(["cat", "a.md", "bob's.md"])
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "one path per command" in out.lower()
    assert "bob" in out

    # Leading `--` before verb must not emit `ai-wiki cat cat`
    with pytest.raises(SystemExit) as exc:
        cli.main(["--", "cat", "a.md", "b.md"])
    assert exc.value.code == 2
    out2 = capsys.readouterr().out
    assert "ai-wiki cat cat" not in out2

    # Space + dash in filename is still recognized as a multi-path cat (not a flag)
    with pytest.raises(SystemExit) as exc:
        cli.main(["-b", "mykb", "cat", "a.md", "my -file.md"])
    assert exc.value.code == 2
    out3 = capsys.readouterr().out
    assert "one path per command" in out3.lower()
    assert "ai-wiki -b mykb cat a.md" in out3
    assert "ai-wiki -b mykb cat 'my -file.md'" in out3


def test_r1_p1_2_save_path_traversal_and_oserror_cleanup(monkeypatch, capsys, tmp_path: Path) -> None:
    """P1-2: bundle='..', symlink escapes, path='.', backslashes, and OSError are fail-closed with no tmp leak."""
    doc = "---\ntitle: T\n---\n\n# Summary\n\nhi\n"
    monkeypatch.setattr(cli, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"path": kw["path"], "content": doc, "metadata": _META})

    # bundle=".." must NOT escape cache dir into parent
    assert cli.main(["-b", "..", "cat", "config.json", "--save"]) == 0
    capsys.readouterr()
    assert not (tmp_path / "config.json").exists()
    assert (tmp_path / "cache" / "default" / "config.json").is_file()

    # Unsafe paths rejected with exit 2
    for bad in ("../escape.md", "a\\b.md"):
        with pytest.raises(SystemExit) as exc:
            cli.main(["cat", bad, "--save"])
        assert exc.value.code == 2
        capsys.readouterr()

    # Writing to an existing directory via --out fails cleanly with exit 1 (no traceback, no tmp leak)
    existing_dir = tmp_path / "dir_target"
    existing_dir.mkdir()
    with pytest.raises(SystemExit) as exc:
        cli.main(["cat", "features/x.md", "--out", str(existing_dir)])
    assert exc.value.code == 1
    err_out = capsys.readouterr().out
    assert "cannot write" in err_out
    assert not list(tmp_path.glob(".*.tmp"))


def test_r1_p1_3_links_pagination_advances_by_min_shown_without_skipping(monkeypatch, capsys) -> None:
    """P1-3: when outbound is capped tighter than inbound, next --offset uses min(shown) so nothing is skipped."""
    links_resp = {
        "path": "hubs/h.md",
        "title": "Hub",
        "outbound": [
            {
                "path": f"features/very-long-outbound-path-{i:02d}.md",
                "title": "超长中文出链标题" * 10,
                "type": "Feature",
            }
            for i in range(40)
        ],
        "inbound": [
            {"path": f"r/{i:02d}.md", "title": f"In {i:02d}", "type": "Risk"}
            for i in range(60)
        ],
    }
    monkeypatch.setattr(cli, "_api", lambda route, **kw: links_resp)

    assert cli.main(["links", "hubs/h.md"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) <= 7800
    import re
    m_out = re.search(r"outbound_shown:\s*(\d+)", out)
    m_in = re.search(r"inbound_shown:\s*(\d+)", out)
    m_off = re.search(r"--offset (\d+)", out)
    assert m_out and m_in and m_off
    out_shown, in_shown, next_off = int(m_out.group(1)), int(m_in.group(1)), int(m_off.group(1))
    assert out_shown < in_shown
    assert next_off == out_shown


def test_r1_p1_4_adversarial_7800_byte_ceilings(monkeypatch, capsys) -> None:
    """P1-4: all 6 adversarial boundary cases stay strictly <= 7,800 UTF-8 bytes at default budget."""
    # 1 & 2: cat --section with huge `others` list (both unchunked near-limit and chunked)
    dup_sections = "\n".join(
        f"## 匹配章节编号 {i} " + ("长标题" * 18) + "\n\n" + ("正文内容" * 400) + "\n"
        for i in range(1, 8)
    )
    doc_sec = "---\ntitle: Sec\n---\n\n" + dup_sections
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "features/sec.md", "content": doc_sec, "metadata": _META}
    )
    assert cli.main(["cat", "features/sec.md", "--section", "匹配章节"]) == 0
    sec_out = capsys.readouterr().out
    assert len(sec_out.encode("utf-8")) <= 7800

    # 3: cat default with long remaining heading
    long_h = "超长标题" * 80
    doc_rem = "---\ntitle: R\n---\n\n# Summary\n\n" + ("甲" * 1950) + f"\n\n# {long_h}\n\n" + ("乙" * 2000) + "\n"
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "features/rem.md", "content": doc_rem, "metadata": _META}
    )
    assert cli.main(["cat", "features/rem.md"]) == 0
    assert len(capsys.readouterr().out.encode("utf-8")) <= 7800

    # 4: ls with 28 concepts just under budget + 1 structural entry
    ls_items = [
        {
            "path": f"features/item-{i:02d}.md", "kind": "concept", "type": "Feature",
            "title": "功能标题说明" * 8, "status": "stable", "trust": "machine-confirmed",
            "freshness": "fresh", "verification_current": True,
            "generated_at": "2026-12-01T00:00:00Z", "verified_at": "2026-12-02T00:00:00Z",
            "stale_on": "2027-06-01", "freshness_basis": "declared",
        }
        for i in range(28)
    ] + [{"path": "features/sub/", "kind": "dir", "concepts": 5, "description": "Subdir"}]
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"items": ls_items})
    assert cli.main(["ls", "features"]) == 0
    assert len(capsys.readouterr().out.encode("utf-8")) <= 7800

    # 5: cat --toc with long path and 150 sections
    long_path = "features/" + ("very-long-concept-slug-" * 4) + "2026-12-07.md"
    toc_doc = "---\ntitle: Many\n---\n\n" + "\n".join(f"## Section {i} 标题内容\n\nx\n" for i in range(1, 151))
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {"path": long_path, "content": toc_doc, "metadata": _META})
    assert cli.main(["cat", long_path, "--toc"]) == 0
    assert len(capsys.readouterr().out.encode("utf-8")) <= 7800


def test_r1_p2_1_search_offset_past_total_and_top_k_max(monkeypatch, capsys) -> None:
    """P2-1: offset >= _TOP_K_MAX fails exit 2 before API; offset >= total does not lie '0 concepts match'."""
    called = []
    monkeypatch.setattr(cli, "_api", lambda route, **kw: called.append(kw) or {"results": [], "total": 50})

    with pytest.raises(SystemExit) as exc:
        cli.main(["search", "foo", "--offset", "1000"])
    assert exc.value.code == 2
    assert called == []
    capsys.readouterr()

    assert cli.main(["search", "foo", "--offset", "60"]) == 0
    out = capsys.readouterr().out
    assert "0 concepts match" not in out
    assert "offset: 60" in out and "total: 50" in out
    assert "--offset 0" in out


def test_r1_p2_2_resolve_sections_preserves_dated_and_comma_headings(monkeypatch, capsys) -> None:
    """P2-2: headings containing '2026-12' or '1,000' still match via --section substring."""
    sample = (
        "---\ntitle: Dated\n---\n\n"
        "## 2026-12 实验复盘\n\nDec notes.\n\n"
        "## 1,000 DAU 里程碑\n\nMilestone.\n"
    )
    monkeypatch.setattr(
        cli, "_api", lambda route, **kw: {"path": "experiments/d.md", "content": sample, "metadata": _META}
    )

    assert cli.main(["cat", "experiments/d.md", "--section", "2026-12"]) == 0
    assert "Dec notes." in capsys.readouterr().out

    assert cli.main(["cat", "experiments/d.md", "--section", "1,000"]) == 0
    assert "Milestone." in capsys.readouterr().out

    # Plain out-of-range single index still fails closed
    assert cli.main(["cat", "experiments/d.md", "--section", "99"]) == 1
    capsys.readouterr()


def test_r1_p3_1_chunk_body_budget_never_exceeds_max_bytes() -> None:
    """P3-1: _chunk_body_budget(max_bytes) <= max_bytes even for tiny budgets < 256."""
    for b in (1, 10, 100, 200, 255, 256, 400, 1000, 7500):
        assert 1 <= cli._chunk_body_budget(b) <= b


def test_chunk_text_prefers_heading_boundary_over_mid_section_split() -> None:
    """Chunker breaks cleanly before an ATX heading in the second half rather than splitting the next section."""
    sec1 = "# Section One\n\n" + ("alpha line\n" * 60)
    sec2 = "## Section Two\n\n" + ("beta line\n" * 60)
    text = sec1 + sec2
    chunks = cli._chunk_text(text, len(sec1.encode("utf-8")) + 200)
    assert "".join(chunks) == text
    assert chunks[0] == sec1
    assert chunks[1].startswith("## Section Two")

