"""The writer reads the same unchanged files many times per changeset (2026-11-06: ~56 s a changeset on
the writer host), so parses, signatures and digests are cached by content. These tests pin what the
caches must never change: an edited file is always read afresh, a caller can never alter a cached
value, errors are never cached, and the bundle walks give exactly the old answers."""
from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import time
from collections import OrderedDict
from pathlib import Path

import pytest

from aiwiki.engine import digests, document, validate
from aiwiki.runtime import policy
from aiwiki.service import ingest, maint_state

CONCEPT = """---
type: Reference
title: Cache probe
description: A concept for the cache tests.
tags: [test]
status: stable
generated: {by: 'process:test', at: '2026-08-13T10:00:00Z'}
sources:
  - {id: s-probe, resource: /sources/probe.md.source}
---

# Summary

Body {n}.
"""


def test_load_yaml_returns_a_private_copy_each_time() -> None:
    text = "a: &x {k: [1, 2]}\nb: *x\n"
    first = document.load_yaml(text)
    first["a"]["k"].append(3)
    second = document.load_yaml(text)
    assert second == {"a": {"k": [1, 2]}, "b": {"k": [1, 2]}}
    assert second["a"] is second["b"]  # an alias stays one object, as yaml.safe_load gives it


def test_load_yaml_never_caches_an_error() -> None:
    bad = "type: [unclosed\n"
    for _ in range(2):
        with pytest.raises(Exception, match="expected"):
            document.load_yaml(bad)


def test_a_large_text_is_parsed_but_not_held(monkeypatch) -> None:
    monkeypatch.setattr(document, "_YAML_CACHE_TEXT_MAX", 10)
    before = len(document._YAML_CACHE)
    assert document.load_yaml("key: a value longer than ten\n") == {"key": "a value longer than ten"}
    assert len(document._YAML_CACHE) == before


def _write(path: Path, n: int) -> None:
    path.write_text(CONCEPT.replace("{n}", str(n)), encoding="utf-8")


def test_judged_follows_every_edit_and_hands_out_copies(tmp_path: Path) -> None:
    path = tmp_path / "c.md"
    _write(path, 1)
    parsed = document.load_document(path)
    fm, substantive, generated = policy._judged(path)
    assert (substantive, generated) == (
        policy._substantive_signature(parsed.frontmatter, parsed.body),
        policy._generated_signature(parsed.frontmatter),
    )
    fm["title"] = "changed by a caller"
    assert policy._judged(path)[0]["title"] == "Cache probe"  # the cached mapping is untouched
    _write(path, 2)
    assert policy._judged(path)[1] != substantive  # a new text, a new judgment
    _write(path, 1)
    assert policy._judged(path)[1] == substantive


def test_judged_gives_two_paths_with_the_same_text_their_own_results(tmp_path: Path) -> None:
    one, two = tmp_path / "one.md", tmp_path / "two.md"
    _write(one, 7)
    _write(two, 7)
    a, b = policy._judged(one), policy._judged(two)
    assert len(a) == 3 and a[1:] == b[1:] and a[0] == b[0] and a[0] is not b[0]


def test_judged_refuses_a_symlink_like_parse_doc(tmp_path: Path) -> None:
    target = tmp_path / "t.md"
    _write(target, 1)
    link = tmp_path / "l.md"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symlinks are not allowed"):
        policy._judged(link)


def test_file_digest_follows_a_rewrite_with_the_same_size_and_mtime(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(digests, "_TEMP", "/nonexistent-temp/")  # tmp_path counts as a cached tree here
    path = tmp_path / "evidence.bin"
    path.write_bytes(b"aaaa")
    first = digests.file_sha256(path)
    stat = path.stat()
    time.sleep(0.01)
    path.write_bytes(b"bbbb")  # same size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # and the old mtime: ctime still moves
    assert digests.file_sha256(path) != first
    path.write_bytes(b"aaaa")
    assert digests.file_sha256(path) == first
    assert str(path) in digests._CACHE


def test_file_digest_never_holds_a_path_under_the_temp_directory(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(digests, "_TEMP", str(tmp_path.resolve()) + "/")
    path = tmp_path / "gate-copy.bin"
    path.write_bytes(b"x")
    assert digests.file_sha256(path) and str(path) not in digests._CACHE


def test_a_value_pickle_cannot_copy_is_answered_and_not_cached(monkeypatch) -> None:
    def refuse(*_args, **_kwargs):
        raise RecursionError("too deep")

    monkeypatch.setattr(document.pickle, "dumps", refuse)
    before = len(document._YAML_CACHE)
    text = "deep: [[[[1]]]]\nunique: refusal-probe\n"
    assert document.load_yaml(text) == {"deep": [[[[1]]]], "unique": "refusal-probe"}
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()
    assert digest not in document._YAML_CACHE
    assert text not in document._YAML_CACHE
    assert len(document._YAML_CACHE) == before


def test_judged_drops_body_and_prevents_large_body_lru_thrashing(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(policy, "_JUDGED", OrderedDict())
    monkeypatch.setattr(policy, "_judged_bytes", 0)
    monkeypatch.setattr(policy, "_JUDGED_BUDGET", 8192)  # far smaller than 5 * 10 KiB bodies

    paths: list[Path] = []
    large_marker = "LARGE_BODY_SENTINEL_" + ("x" * 10_000)
    for idx in range(5):
        p = tmp_path / f"concept_{idx}.md"
        p.write_text(CONCEPT.replace("Body {n}.", f"{large_marker}_{idx}"), encoding="utf-8")
        paths.append(p)

    first_pass = [policy._judged(p) for p in paths]
    assert all(len(res) == 3 for res in first_pass)
    assert len(policy._JUDGED) == 5
    for entry in policy._JUDGED.values():
        assert len(entry) == 3
        assert all(large_marker not in str(field) for field in entry)

    expected_bytes = sum(
        len(k) + len(v[0]) + len(v[1]) + len(v[2].encode("utf-8", "surrogatepass"))
        for k, v in policy._JUDGED.items()
    )
    assert policy._judged_bytes == expected_bytes
    assert policy._judged_bytes < 8192

    def fail_parse(*_args, **_kwargs):
        raise AssertionError("pass 2 must hit _JUDGED without reparsing")

    monkeypatch.setattr(policy, "parse_document", fail_parse)
    second_pass = [policy._judged(p) for p in paths]
    assert second_pass == first_pass


def test_judged_lru_eviction_oversized_entry_and_budget_headroom(tmp_path: Path, monkeypatch) -> None:
    assert policy._JUDGED_BUDGET == 64 << 20

    monkeypatch.setattr(policy, "_JUDGED", OrderedDict())
    monkeypatch.setattr(policy, "_judged_bytes", 0)

    p1, p2, p3 = tmp_path / "p1.md", tmp_path / "p2.md", tmp_path / "p3.md"
    _write(p1, 1)
    _write(p2, 2)
    _write(p3, 3)

    policy._judged(p1)
    one_entry_bytes = policy._judged_bytes
    assert one_entry_bytes > 0

    # Budget fits two entries, not three; touching p1 makes p2 the LRU victim.
    monkeypatch.setattr(policy, "_JUDGED_BUDGET", one_entry_bytes * 2 + 16)
    policy._judged(p2)
    policy._judged(p1)  # refresh p1 -> p2 is now oldest
    policy._judged(p3)
    k1 = hashlib.sha256(p1.read_bytes()).digest()
    k2 = hashlib.sha256(p2.read_bytes()).digest()
    k3 = hashlib.sha256(p3.read_bytes()).digest()
    assert k1 in policy._JUDGED and k3 in policy._JUDGED and k2 not in policy._JUDGED
    assert policy._judged_bytes == sum(
        len(k) + len(v[0]) + len(v[1]) + len(v[2].encode("utf-8", "surrogatepass"))
        for k, v in policy._JUDGED.items()
    )

    # A single oversized entry must be answered uncached without wiping existing entries.
    huge = tmp_path / "huge.md"
    huge_desc = "desc " + ("y" * 4000)
    huge.write_text(CONCEPT.replace("A concept for the cache tests.", huge_desc).replace("{n}", "9"), encoding="utf-8")
    fm, sub_sig, gen_sig = policy._judged(huge)
    assert fm["description"] == huge_desc and sub_sig and gen_sig
    k_huge = hashlib.sha256(huge.read_bytes()).digest()
    assert k_huge not in policy._JUDGED
    assert k1 in policy._JUDGED and k3 in policy._JUDGED
    assert len(policy._JUDGED) == 2

    # Exact budget equality (entry_bytes == budget) must still cache the entry.
    monkeypatch.setattr(policy, "_JUDGED", OrderedDict())
    monkeypatch.setattr(policy, "_judged_bytes", 0)
    monkeypatch.setattr(policy, "_JUDGED_BUDGET", one_entry_bytes)
    policy._judged(p1)
    assert k1 in policy._JUDGED and policy._judged_bytes == one_entry_bytes
    assert len(policy._JUDGED) == 1


def test_judged_policy_callers_detect_body_only_edits(tmp_path: Path) -> None:
    bundle = tmp_path / "kb"
    (bundle / "sources").mkdir(parents=True)
    (bundle / "sources" / "probe.md.source").write_text("source\n", encoding="utf-8")
    (bundle / "features").mkdir(parents=True)
    concept = bundle / "features" / "a.md"
    _write(concept, 1)

    before = policy._concept_snapshot(bundle)
    assert policy._curation_policy_errors(bundle, before, actor="process:test") == []
    assert policy._curation_provenance_errors(bundle, before, "sources/new.md.source") == []

    # Body-only edit without advancing generated.at or citing new snapshot must still be flagged.
    _write(concept, 2)
    policy_errs = policy._curation_policy_errors(bundle, before, actor="process:test")
    prov_errs = policy._curation_provenance_errors(bundle, before, "sources/new.md.source")
    assert any("must advance generated.at" in err for err in policy_errs)
    assert any("must cite current ingest snapshot" in err for err in prov_errs)


def test_yaml_cache_uses_sha256_keys_and_avoids_text_budget_thrashing(monkeypatch) -> None:
    assert document._YAML_CACHE_BUDGET == 48 << 20

    monkeypatch.setattr(document, "_YAML_CACHE", OrderedDict())
    monkeypatch.setattr(document, "_yaml_cache_bytes", 0)
    monkeypatch.setattr(document, "_YAML_CACHE_BUDGET", 2048)  # fits 5 sha256+pickles, not 5 raw texts

    texts = [
        f"# {'comment ' * 180}\ntype: Reference\ntitle: Doc {i}\n"
        for i in range(5)
    ]
    first_pass = [document.load_yaml(t) for t in texts]
    assert len(document._YAML_CACHE) == 5
    for t in texts:
        digest = hashlib.sha256(t.encode("utf-8", "surrogatepass")).digest()
        assert digest in document._YAML_CACHE
        assert t not in document._YAML_CACHE
    assert all(isinstance(k, bytes) and len(k) == 32 for k in document._YAML_CACHE)
    assert document._yaml_cache_bytes == sum(len(k) + len(v) for k, v in document._YAML_CACHE.items())
    assert document._yaml_cache_bytes < 2048

    def fail_uncached(*_args, **_kwargs):
        raise AssertionError("pass 2 must hit _YAML_CACHE without reparsing")

    monkeypatch.setattr(document, "_load_yaml_uncached", fail_uncached)
    assert [document.load_yaml(t) for t in texts] == first_pass


def test_yaml_cache_lru_eviction_oversized_entry_and_surrogate_safety(monkeypatch) -> None:
    monkeypatch.setattr(document, "_YAML_CACHE", OrderedDict())
    monkeypatch.setattr(document, "_yaml_cache_bytes", 0)
    t1, t2, t3 = "k: one\n", "k: two\n", "k: three\n"
    document.load_yaml(t1)
    one_bytes = document._yaml_cache_bytes
    monkeypatch.setattr(document, "_YAML_CACHE_BUDGET", one_bytes * 2 + 8)
    document.load_yaml(t2)
    document.load_yaml(t1)  # refresh t1 so t2 becomes LRU
    document.load_yaml(t3)
    d1 = hashlib.sha256(t1.encode("utf-8", "surrogatepass")).digest()
    d2 = hashlib.sha256(t2.encode("utf-8", "surrogatepass")).digest()
    d3 = hashlib.sha256(t3.encode("utf-8", "surrogatepass")).digest()
    assert d1 in document._YAML_CACHE and d3 in document._YAML_CACHE and d2 not in document._YAML_CACHE
    assert document._yaml_cache_bytes == sum(len(k) + len(v) for k, v in document._YAML_CACHE.items())

    # Oversized entry must be answered uncached without evicting existing entries.
    huge_yaml = "blob: '" + ("z" * 1000) + "'\n"
    assert document.load_yaml(huge_yaml) == {"blob": "z" * 1000}
    d_huge = hashlib.sha256(huge_yaml.encode("utf-8", "surrogatepass")).digest()
    assert d_huge not in document._YAML_CACHE
    assert d1 in document._YAML_CACHE and d3 in document._YAML_CACHE

    # Exact budget equality (entry_bytes == budget) must still cache the entry.
    monkeypatch.setattr(document, "_YAML_CACHE", OrderedDict())
    monkeypatch.setattr(document, "_yaml_cache_bytes", 0)
    monkeypatch.setattr(document, "_YAML_CACHE_BUDGET", one_bytes)
    document.load_yaml(t1)
    assert d1 in document._YAML_CACHE and document._yaml_cache_bytes == one_bytes

    # Lone surrogate text must not raise UnicodeEncodeError in cache key hashing.
    with pytest.raises(Exception) as excinfo:
        document.load_yaml("k: \ud800\n")
    assert not isinstance(excinfo.value, UnicodeEncodeError)


def test_judged_utf8_signature_accounting_matches_non_ascii_actor(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(policy, "_JUDGED", OrderedDict())
    monkeypatch.setattr(policy, "_judged_bytes", 0)
    monkeypatch.setattr(policy, "_JUDGED_BUDGET", 64 << 20)
    p = tmp_path / "cjk_actor.md"
    p.write_text(CONCEPT.replace("process:test", "human:测试员").replace("{n}", "1"), encoding="utf-8")
    policy._judged(p)
    key = hashlib.sha256(p.read_bytes()).digest()
    entry = policy._JUDGED[key]
    gen_bytes = len(entry[2].encode("utf-8", "surrogatepass"))
    assert gen_bytes > len(entry[2])
    assert policy._judged_bytes == len(key) + len(entry[0]) + len(entry[1]) + gen_bytes


def test_writer_state_and_digest_cache_caps_within_cgroup_headroom() -> None:
    assert maint_state._ITEM_CACHE_MAX == 65536
    assert ingest._JOB_CACHE_MAX == 65536
    assert digests._MAX == 131072


def test_ssh_reuse_respects_every_opt_out(tmp_path: Path, monkeypatch) -> None:
    from aiwiki.runtime import curate

    short = Path(tempfile.mkdtemp(prefix="aw", dir="/tmp"))  # a temp dir short enough for a socket path
    monkeypatch.setattr(curate, "_SSH_REUSE_DIR", None)
    monkeypatch.setattr(curate.tempfile, "gettempdir", lambda: str(short))
    for name in ("GIT_SSH", "GIT_SSH_COMMAND", "AIWIKI_GIT_SSH_REUSE"):
        monkeypatch.delenv(name, raising=False)
    env = curate._ssh_env()
    assert env is not None and "ControlMaster=auto" in env["GIT_SSH_COMMAND"]
    control = short / f"ai-wiki-ssh-{os.getuid()}"
    assert curate._SSH_REUSE_DIR == str(control)
    assert control.is_dir() and (control.stat().st_mode & 0o777) == 0o700
    for name, value in (("AIWIKI_GIT_SSH_REUSE", "0"), ("GIT_SSH_COMMAND", "ssh -i key"), ("GIT_SSH", "/bin/ssh")):
        monkeypatch.setenv(name, value)
        assert curate._ssh_env() is None
        monkeypatch.delenv(name)
    monkeypatch.setattr(curate, "_SSH_REUSE_DIR", None)
    control.chmod(0o755)  # someone else could reach a socket here: no reuse
    assert curate._ssh_env() is None
    shutil.rmtree(short)


def test_ssh_reuse_moves_off_a_temp_dir_too_long_for_a_socket(monkeypatch) -> None:
    from aiwiki.runtime import curate

    monkeypatch.setattr(curate, "_SSH_REUSE_DIR", None)
    monkeypatch.setattr(curate.tempfile, "gettempdir", lambda: "/var/folders/" + "x" * 60 + "/T")
    for name in ("GIT_SSH", "GIT_SSH_COMMAND", "AIWIKI_GIT_SSH_REUSE"):
        monkeypatch.delenv(name, raising=False)
    env = curate._ssh_env()
    assert env is not None and curate._SSH_REUSE_DIR == f"/tmp/ai-wiki-ssh-{os.getuid()}"
    assert len(curate._SSH_REUSE_DIR) + 58 <= 100


def test_validation_walk_matches_the_old_walks(tmp_path: Path) -> None:
    root = tmp_path / "kb"
    (root / "metrics").mkdir(parents=True)
    (root / "index.md").write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
    _write(root / "metrics" / "a.md", 1)
    (root / ".okf" / "jobs").mkdir(parents=True)
    (root / ".okf" / "jobs" / "x.md").write_text("not a concept\n", encoding="utf-8")
    (root / "metrics" / "dir.md").mkdir()
    _write(root / "metrics" / "..md", 3)  # Path.suffix and splitext disagree on it in Python <= 3.13
    outside = tmp_path / "outside.md"
    _write(outside, 2)
    (root / "metrics" / "link.md").symlink_to(outside)
    (root / ".okf" / "l.md").symlink_to(outside)

    old_files = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(directory)
        dirnames[:] = sorted(n for n in dirnames if n != ".git" and not (base / n).is_symlink())
        old_files += [base / n for n in sorted(filenames)
                      if (base / n).suffix == ".md" and not (base / n).is_symlink() and (base / n).is_file()]
    files, errors = validate._walk(root)
    assert files == sorted(old_files)
    assert errors == [".okf/l.md: symlinks are not allowed in an OKF bundle",
                      "metrics/link.md: symlinks are not allowed in an OKF bundle"]
    outside_okf = [p for p in root.rglob("*.md") if ".okf" not in p.relative_to(root).parts]
    assert document.markdown_paths(root) == sorted(outside_okf)
