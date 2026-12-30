"""Hybrid search: lexical ranking fused with an OpenAI-compatible embedding endpoint.

A fake endpoint embeds by keyword buckets, so an English query can land on a Chinese concept
the way a multilingual model does, and every failure mode is scripted.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from aiwiki.service import bundle as B
from aiwiki.service import vectors as V

DIMS = 4
# Each axis stands for a meaning; the fake model maps words of either language onto it.
AXES = [("手机", "mobile", "流量", "traffic"), ("课堂", "classroom", "tutor", "初始化"),
        ("定价", "pricing", "price"), ("needle",)]


def _vector(text: str) -> list[float]:
    low = text.lower()
    return [float(sum(low.count(w) for w in words)) + 0.01 for words in AXES]


class _Embedder:
    def __init__(self):
        self.mode = "ok"  # ok | fail | slow | short | wrong-dims | null-index | list-body | truncated | trickle
        self.block: threading.Event | None = None  # set: requests wait on it (a build held mid-way)
        self.requests: list[list[str]] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert self.path == "/v1/embeddings"
                assert self.headers["Authorization"] == "Bearer fixture-key"
                outer.requests.append(body["input"])
                if outer.mode == "fail":
                    self.send_response(503)
                    self.end_headers()
                    return
                if outer.mode == "slow":
                    time.sleep(1.0)
                if outer.block is not None:
                    outer.block.wait(5)
                data = [{"index": i, "embedding": _vector(t)} for i, t in enumerate(body["input"])]
                if outer.mode == "short":
                    data = data[:-1]
                if outer.mode == "wrong-dims":
                    data = [{"index": d["index"], "embedding": d["embedding"][:2]} for d in data]
                if outer.mode == "null-index":
                    data = [{"index": None, "embedding": d["embedding"]} for d in data]
                answer = {"data": data}
                if outer.mode == "list-body":
                    answer = data
                raw = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if outer.mode == "truncated":
                    self.send_header("Content-Length", str(len(raw) + 100))
                    self.end_headers()
                    self.wfile.write(raw[: len(raw) // 2])
                    return
                if outer.mode == "trickle":
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    for byte in raw[:20]:
                        self.wfile.write(bytes([byte]))
                        self.wfile.flush()
                        time.sleep(0.2)
                    return
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        return Handler


@pytest.fixture
def embedder(tmp_path, monkeypatch):
    e = _Embedder()
    monkeypatch.setenv("AIWIKI_EMBED_URL", e.url)
    monkeypatch.setenv("AIWIKI_EMBED_MODEL", "fixture-model")
    monkeypatch.setenv("AIWIKI_EMBED_KEY", "fixture-key")
    monkeypatch.setenv("AIWIKI_EMBED_DIMS", str(DIMS))
    monkeypatch.setenv("AIWIKI_EMBED_TIMEOUT_S", "0.5")
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(tmp_path / "embed-cache"))
    V._stores.clear()
    yield e
    e.server.shutdown()
    e.server.server_close()
    V._stores.clear()


def _bundle(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.md").write_text('---\nokf_version: "0.2"\n---\n\n# Test bundle\n', encoding="utf-8")
    concepts = {
        "metrics/mobile-share.md": ("Writing 工具页手机端流量占比", "六个工具页的手机端访问占比。",
                                    "手机端 流量 占比 较高。"),
        "features/tutor-init.md": ("Tutor 课堂初始化耗时", "课堂初始化要等多久。", "课堂 初始化 平均 8 秒。"),
        "experiments/pricing-v2.md": ("本地化定价 V2", "五国本地化定价实验。", "定价 实验 needle。"),
    }
    for rel, (title, desc, body) in concepts.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"""---
type: Reference
title: {title}
description: {desc}
tags: [test]
status: stable
generated: {{by: process:test, at: 2026-08-13T10:00:00Z}}
stale_after: 2099-01-01
sources:
  - {{id: s-{path.stem}, resource: /sources/{path.stem}.md.source}}
---

# Summary

{body}
""", encoding="utf-8")
    return root


def _ready(root: Path, deadline: float = 5.0) -> None:
    """Search once to start the builder, then wait until every chunk is embedded."""
    B.hybrid_search_page(root, "warm up", 5)
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if (B.embedding_state(root) or {}).get("ready"):
            return
        time.sleep(0.02)
    raise AssertionError(f"embedding never finished: {B.embedding_state(root)}")


def _builder_idle(root: Path, deadline: float = 5.0) -> None:
    """Wait until the store's builder thread (and its closing compaction) has finished."""
    end = time.monotonic() + deadline
    while V._stores[root].building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end, "the embedding builder never finished"
        time.sleep(0.01)


def test_without_embedding_settings_search_is_the_lexical_search(tmp_path, monkeypatch) -> None:
    for name in ("AIWIKI_EMBED_URL", "AIWIKI_EMBED_MODEL", "AIWIKI_EMBED_KEY"):
        monkeypatch.delenv(name, raising=False)
    root = _bundle(tmp_path / "kb")

    rows, total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert retrieval is None and B.embedding_state(root) is None
    assert (rows, total) == B._lexical_search_page(root, "needle", 10) == B.search_page(root, "needle", 10)
    assert all("retrieval" not in row for row in rows)


def test_an_english_question_finds_the_chinese_concept(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)

    query = "how long does the classroom take to start"  # no word of it is in the Chinese text
    assert B._lexical_search_page(root, query, 5)[0] == []

    rows, _total, retrieval = B.hybrid_search_page(root, query, 5)

    assert retrieval["mode"] == "hybrid" and retrieval["embedding"]["ready"] is True
    assert rows[0]["path"] == "features/tutor-init.md"
    assert rows[0]["retrieval"] == "vector" and rows[0]["vector_rank"] == 1 and rows[0]["score"] is None
    assert rows[0]["match"] == {"phrase": False, "coverage": 0.0, "fields": [], "terms": []}
    assert rows[0]["snippet"] == "" and rows[0]["description"]  # the description explains it once


def test_rows_found_both_ways_keep_their_lexical_score_and_terms(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)

    rows, _total, _retrieval = B.hybrid_search_page(root, "手机端 流量", 5)

    top = rows[0]
    assert top["path"] == "metrics/mobile-share.md" and top["retrieval"] == "both"
    assert isinstance(top["score"], float) and top["match"]["terms"] and top["vector_rank"] == 1


def test_an_exact_phrase_hit_stays_first(tmp_path, embedder, monkeypatch) -> None:
    root = _bundle(tmp_path / "kb")
    pricing = root / "experiments" / "pricing-v2.md"
    pricing.write_text(
        pricing.read_text(encoding="utf-8").replace("tags: [test]", 'aliases: ["定价 实验"]\ntags: [test]'),
        encoding="utf-8",
    )
    _ready(root)
    lexical = B._lexical_search_page(root, "定价 实验", 10)[0]
    assert lexical[0]["match"]["phrase"]

    seen_phrase: list[set[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical_paths, phrase, vector, query, multipliers=None):
        seen_phrase.append(set(phrase))
        return real_fuse(lexical_paths, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)
    rows = B.hybrid_search_page(root, "定价 实验", 10)[0]

    assert seen_phrase == [{"experiments/pricing-v2.md"}]
    assert rows[0]["path"] == lexical[0]["path"]


@pytest.mark.parametrize("mode", ["fail", "slow", "short", "wrong-dims", "null-index", "list-body", "truncated"])
def test_a_failing_query_embedding_falls_back_to_lexical(tmp_path, embedder, mode) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    embedder.mode = mode

    rows, total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert retrieval["mode"] == "lexical" and retrieval["reason"].startswith("query embedding failed")
    lexical, lexical_total = B._lexical_search_page(root, "needle", 10)
    assert [r["path"] for r in rows] == [r["path"] for r in lexical] and total == lexical_total
    assert all(r["retrieval"] == "lexical" for r in rows)


def test_a_search_never_waits_for_chunk_embedding(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    embedder.mode = "slow"

    started = time.monotonic()
    rows, _total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert time.monotonic() - started < 0.5
    assert retrieval["mode"] == "lexical" and "being built" in retrieval["reason"]
    assert [r["path"] for r in rows] == [r["path"] for r in B._lexical_search_page(root, "needle", 10)[0]]
    _builder_idle(root)  # let the slow 1s background build finish before fixture teardown closes the server


def test_chunk_vectors_are_cached_on_disk_and_only_changes_are_embedded(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    assert sum(len(batch) for batch in embedder.requests) == 3  # three one-chunk concepts; the warm-up
    # query came before they were ready, so it was answered lexically and never embedded

    V._stores.clear()  # a restart: a new store reads the cache back
    embedder.requests.clear()
    _ready(root)
    assert sum(len(b) for b in embedder.requests if not b[0].startswith("task:")) == 0

    (root / "features" / "tutor-init.md").write_text(
        (root / "features" / "tutor-init.md").read_text(encoding="utf-8").replace("8 秒", "12 秒"), encoding="utf-8")
    embedder.requests.clear()
    time.sleep(0.15)  # past the snapshot's racy window
    _ready(root)
    chunk_batches = [b for b in embedder.requests if not b[0].startswith("task:")]
    assert sum(map(len, chunk_batches)) == 1 and "12 秒" in chunk_batches[0][0]


def test_a_torn_cache_line_is_embedded_again(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    _builder_idle(root)  # the compaction that ends the build rewrites the file: tear it afterwards
    cache = next((tmp_path / "embed-cache").glob("*.vec"))
    raw = cache.read_bytes()
    cache.write_bytes(raw[:-10])  # truncate the final fixed-width vector record mid-write

    V._stores.clear()
    embedder.requests.clear()
    _ready(root)

    assert sum(len(b) for b in embedder.requests if not b[0].startswith("task:")) == 1


def test_health_reports_the_embedding_state(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)

    state = B.embedding_state(root)

    assert state == {"enabled": True, "model": "fixture-model", "dims": DIMS, "chunks": 3, "embedded": 3,
                     "ready": True}


def test_chunks_pack_paragraphs_and_drop_footnote_definitions() -> None:
    body = "# Summary\n\n" + "\n\n".join(f"第{i}段 " + "字" * 500 for i in range(6)) + "\n\n[^src]: a source note\n"

    parts = V.chunks("标题", "描述", body)

    assert all(p.startswith("title: 标题 | text: ") for p in parts)
    assert parts[0].removeprefix("title: 标题 | text: ").startswith("描述")
    assert all(len(p.split(" | text: ", 1)[1]) <= V.CHUNK_CHARS for p in parts) and len(parts) >= 2
    assert not any("a source note" in p for p in parts)


def test_fusion_weights_follow_the_query_language() -> None:
    assert V.weights("手机端 流量") == (1.0, 1.0)
    assert V.weights("mobile traffic share") == (1.0, 3.0)
    lexical, vector = ["a", "b", "c"], ["c", "b", "a"]
    assert V.fuse(lexical, set(), vector, "english words")[0] == "c"  # meaning leads in English
    assert V.fuse(lexical, {"b"}, vector, "english words")[0] == "b"  # a phrase hit stays first


def test_the_query_timeout_bounds_the_whole_call(tmp_path, embedder) -> None:
    """A server trickling one byte at a time would hold a per-read socket timeout forever."""
    root = _bundle(tmp_path / "kb")
    _ready(root)
    embedder.mode = "trickle"

    started = time.monotonic()
    _rows, _total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert time.monotonic() - started < 1.5  # AIWIKI_EMBED_TIMEOUT_S=0.5 here; 20 bytes take 4 s
    assert retrieval["mode"] == "lexical" and "no answer within" in retrieval["reason"]


def test_after_a_failed_query_embedding_searches_stay_lexical_without_waiting(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    embedder.mode = "slow"
    B.hybrid_search_page(root, "needle", 10)
    embedder.requests.clear()

    started = time.monotonic()
    _rows, _total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert time.monotonic() - started < 0.2 and embedder.requests == []
    assert retrieval["mode"] == "lexical" and retrieval["reason"].startswith("query embedding paused")


def test_a_repeated_query_reuses_its_vector_and_stays_hybrid_while_the_endpoint_fails(tmp_path, embedder) -> None:
    """2026-11-05: for ten hours 37% of the mirror's query embeddings timed out and those searches came back
    lexical, although agents rerun the same searches. A query embedded once is not sent again."""
    root = _bundle(tmp_path / "kb")
    _ready(root)
    embedder.requests.clear()
    first = B.hybrid_search_page(root, "how long does the classroom take to start", 10)
    assert first[2]["mode"] == "hybrid" and len(embedder.requests) == 1

    second = B.hybrid_search_page(root, "how long does the classroom take to start", 10)
    assert len(embedder.requests) == 1 and second[:2] == first[:2] and second[2]["mode"] == "hybrid"

    embedder.mode = "fail"
    failed = B.hybrid_search_page(root, "pricing experiment", 10)  # a new query: embedded, fails, pauses
    assert failed[2]["mode"] == "lexical" and failed[2]["reason"].startswith("query embedding failed")
    paused = B.hybrid_search_page(root, "how long does the classroom take to start", 10)
    assert paused[:2] == first[:2] and paused[2]["mode"] == "hybrid"       # a cached one, during the pause
    assert len(embedder.requests) == 2


def test_the_query_vector_cache_is_bounded_least_recently_used(tmp_path, embedder, monkeypatch) -> None:
    monkeypatch.setattr(V, "QUERY_CACHE", 3)
    root = _bundle(tmp_path / "kb")
    _ready(root)
    for q in ("one", "two", "three"):
        B.hybrid_search_page(root, q, 5)
    B.hybrid_search_page(root, "one", 5)                     # "one" is now the most recent
    B.hybrid_search_page(root, "four", 5)                    # evicts "two", the least recent
    store = V._stores[root]
    assert list(store.queries) == [V.query_input(q) for q in ("three", "one", "four")]
    embedder.requests.clear()
    B.hybrid_search_page(root, "two", 5)
    assert embedder.requests == [[V.query_input("two")]]


def test_a_failed_query_embedding_is_not_cached(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    embedder.mode = "wrong-dims"
    assert B.hybrid_search_page(root, "needle", 10)[2]["mode"] == "lexical"
    assert V.query_input("needle") not in V._stores[root].queries
    V._stores[root].paused_until = 0.0                       # past the pause
    embedder.mode = "ok"
    assert B.hybrid_search_page(root, "needle", 10)[2]["mode"] == "hybrid"


@pytest.mark.parametrize("name,value", [("AIWIKI_EMBED_MODEL", "fixture-model-2"), ("AIWIKI_EMBED_DIMS", "16"),
                                        ("AIWIKI_EMBED_URL", "http://127.0.0.1:9"), ("AIWIKI_EMBED_KEY", "other-key")])
def test_another_embedder_never_reuses_a_cached_query_vector(tmp_path, embedder, monkeypatch, name, value) -> None:
    """The cache lives in the store, and a change of model, dimension, endpoint or key makes a new store."""
    root = _bundle(tmp_path / "kb")
    _ready(root)
    B.hybrid_search_page(root, "needle", 10)
    old = V._stores[root]
    assert old.queries
    monkeypatch.setenv(name, value)
    assert V.store(root) is not old and not V.store(root).queries


def test_query_vectors_stay_in_memory(tmp_path, embedder) -> None:
    """Only chunk vectors go to the cache file; a restart forgets query vectors."""
    root = _bundle(tmp_path / "kb")
    _ready(root)
    _builder_idle(root)
    files = {p: p.read_bytes() for p in (tmp_path / "embed-cache").iterdir()}
    for q in ("one", "two", "three"):
        B.hybrid_search_page(root, q, 5)
    assert V._stores[root].queries
    assert {p: p.read_bytes() for p in (tmp_path / "embed-cache").iterdir()} == files


def test_a_very_long_query_is_embedded_but_not_cached(tmp_path, embedder) -> None:
    """The cache is bounded by entries; a key past QUERY_KEY_MAX characters is not kept, so no handful of huge
    queries can grow it past its budget."""
    root = _bundle(tmp_path / "kb")
    _ready(root)
    long_query = "classroom " * (V.QUERY_KEY_MAX // 10 + 1)
    assert B.hybrid_search_page(root, long_query, 5)[2]["mode"] == "hybrid"
    assert B.hybrid_search_page(root, "classroom", 5)[2]["mode"] == "hybrid"
    assert list(V._stores[root].queries) == [V.query_input("classroom")]


def test_a_pull_during_the_build_never_embeds_a_chunk_twice(tmp_path, embedder, monkeypatch) -> None:
    monkeypatch.setattr(V, "BATCH", 1)
    root = _bundle(tmp_path / "kb")
    embedder.block = threading.Event()
    B.hybrid_search_page(root, "warm up", 5)  # the builder starts and waits inside its first request
    time.sleep(0.1)
    edited = root / "features" / "tutor-init.md"
    edited.write_text(edited.read_text(encoding="utf-8").replace("8 秒", "12 秒"), encoding="utf-8")
    time.sleep(0.15)
    B.hybrid_search_page(root, "warm up", 5)  # the new snapshot replaces the index mid-build
    embedder.block.set()
    _ready(root)

    embedded = [text for batch in embedder.requests for text in batch if not text.startswith("task:")]
    assert len(embedded) == len(set(embedded))
    assert len(embedded) <= 4  # three concepts, plus at most the one old version already in flight


def test_an_unwritable_cache_keeps_vectors_in_memory(tmp_path, embedder, monkeypatch) -> None:
    blocked = tmp_path / "ro"
    blocked.mkdir()
    blocked.chmod(0o500)
    monkeypatch.setenv("AIWIKI_EMBED_CACHE", str(blocked / "cache"))
    V._stores.clear()
    root = _bundle(tmp_path / "kb")
    try:
        _ready(root)
        rows, _total, retrieval = B.hybrid_search_page(root, "how long does the classroom take to start", 5)
    finally:
        blocked.chmod(0o700)

    assert retrieval["mode"] == "hybrid" and rows[0]["path"] == "features/tutor-init.md"
    assert "error" in B.embedding_state(root)
    assert sum(len(b) for b in embedder.requests if not b[0].startswith("task:")) == 3


def test_the_cache_keeps_only_current_chunks(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    edited = root / "features" / "tutor-init.md"
    for n in range(3):
        edited.write_text(edited.read_text(encoding="utf-8").replace(f"{8 + n} 秒", f"{9 + n} 秒"), encoding="utf-8")
        time.sleep(0.15)
        _ready(root)
    _builder_idle(root)  # compaction runs when the builder finishes

    cache = next((tmp_path / "embed-cache").glob("*.vec"))
    rec_size = V._BIN_SHA_BYTES + DIMS * 4
    payload_bytes = len(cache.read_bytes()) - V._BIN_HEADER.size
    assert payload_bytes == 3 * rec_size


def test_total_counts_every_lexical_match_whatever_the_embedder_does(tmp_path, embedder) -> None:
    root = _bundle(tmp_path / "kb")
    _ready(root)
    lexical_total = B._lexical_search_page(root, "定价", None)[1]

    hybrid = B.hybrid_search_page(root, "定价", 10)
    embedder.mode = "fail"
    V._stores[root].paused_until = 0
    V._stores[root].queries.clear()                          # else the same query reuses its vector
    fallback = B.hybrid_search_page(root, "定价", 10)

    assert hybrid[2]["mode"] == "hybrid" and fallback[2]["mode"] == "lexical"
    assert hybrid[1] >= lexical_total and fallback[1] == lexical_total


@pytest.mark.parametrize("name,value", [("AIWIKI_EMBED_DIMS", "many"), ("AIWIKI_EMBED_TIMEOUT_S", "soon"),
                                        ("AIWIKI_EMBED_TIMEOUT_S", "0")])
def test_a_malformed_setting_keeps_search_lexical(tmp_path, embedder, monkeypatch, name, value) -> None:
    monkeypatch.setenv(name, value)
    root = _bundle(tmp_path / "kb")

    rows, total, retrieval = B.hybrid_search_page(root, "needle", 10)

    assert retrieval is None and B.embedding_state(root) is None
    assert (rows, total) == B._lexical_search_page(root, "needle", 10)


def test_the_key_is_not_in_the_settings_repr(embedder) -> None:
    assert "fixture-key" not in repr(V.settings())


def test_search_and_health_endpoints(tmp_path, embedder, monkeypatch) -> None:
    from test_smoke import AUTH, _client

    root = _bundle(tmp_path / "kb")
    client = _client(root, monkeypatch)
    health = client.get("/health", headers=AUTH).json()  # starts the build
    assert health["embedding"]["model"] == "fixture-model"
    end = time.monotonic() + 5
    while not client.get("/health", headers=AUTH).json()["embedding"]["ready"]:
        assert time.monotonic() < end
        time.sleep(0.02)

    answer = client.get("/search", params={"q": "how long does the classroom take to start"}, headers=AUTH).json()

    assert answer["retrieval"]["mode"] == "hybrid"
    assert answer["results"][0]["path"] == "features/tutor-init.md" and answer["results"][0]["retrieval"] == "vector"
    for name in ("AIWIKI_EMBED_URL", "AIWIKI_EMBED_MODEL", "AIWIKI_EMBED_KEY"):
        monkeypatch.delenv(name)
    off = _client(root, monkeypatch)
    assert "embedding" not in off.get("/health", headers=AUTH).json()
    assert set(off.get("/search", params={"q": "needle"}, headers=AUTH).json()) == {"results", "total"}


def test_a_new_index_trims_once_its_matrix_is_built(tmp_path, embedder, monkeypatch) -> None:
    """Each pull builds a slightly larger matrix than the one it frees; the freed one goes back to the system."""
    from types import SimpleNamespace

    trims = []
    monkeypatch.setattr(V, "_malloc", SimpleNamespace(trim=lambda: trims.append(1)))
    monkeypatch.setattr(B, "_malloc", SimpleNamespace(trim=lambda: None))  # rescans trim on their own
    root = _bundle(tmp_path / "kb")
    time.sleep(0.15)  # past the racy window: one snapshot, so one index
    _ready(root)
    B.hybrid_search_page(root, "classroom", 5)
    B.hybrid_search_page(root, "classroom", 5)
    assert len(trims) == 1                                   # the matrix is built once per index


def test_trim_runs_where_glibc_has_it_and_is_harmless_elsewhere() -> None:
    import platform

    from aiwiki.service import malloc

    if platform.libc_ver()[0] == "glibc":
        assert malloc._malloc_trim is not None                # the read mirror's image: the symbol resolves
    malloc.trim()


def test_a_pull_is_embedded_before_the_next_search_asks(tmp_path, embedder, monkeypatch) -> None:
    """2026-11-05: the first search after each production pull was answered lexically ("chunk vectors are being
    built"), because only a request started the build. The service's warmer starts it on its own."""
    from test_smoke import AUTH, _client

    root = _bundle(tmp_path / "kb")
    client = _client(root, monkeypatch)
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 0.05, raising=False)
    with client:
        client.get("/health", headers=AUTH)                 # the mirror's first request registers the bundle
        end = time.monotonic() + 5
        while not V._stores[root].state()["ready"]:
            assert time.monotonic() < end
            time.sleep(0.02)
        chunks = V._stores[root].state()["chunks"]
        edited = root / "features" / "tutor-init.md"
        edited.write_text(edited.read_text(encoding="utf-8") + "\n\n" + "pulled paragraph " * 120 + "\n",
                          encoding="utf-8")
        end = time.monotonic() + 5                           # no request from here on: only the warmer looks
        while not (V._stores[root].state()["chunks"] > chunks and V._stores[root].state()["ready"]):
            assert time.monotonic() < end, V._stores[root].state()
            time.sleep(0.02)
        answer = client.get("/search", params={"q": "how long does the classroom take to start"}, headers=AUTH)
    assert answer.json()["retrieval"]["mode"] == "hybrid"


def _warmed(root: Path, before, deadline: float = 5.0):
    """Wait until the cached snapshot is a settled one other than ``before`` with its search index
    and link graph built; return it."""
    end = time.monotonic() + deadline
    while True:
        snap = B._snapshots.get(root)
        if (snap is not None and snap is not before and snap.settled
                and B._SearchIndex in snap.derived and B._LinkGraph in snap.derived):
            return snap
        assert time.monotonic() < end, None if snap is None else (snap is before, snap.settled, list(snap.derived))
        time.sleep(0.02)


@pytest.mark.parametrize("endpoint", ["ok", "fail"])
def test_a_pull_has_its_search_index_and_link_graph_before_the_next_read(tmp_path, embedder, monkeypatch,
                                                                          endpoint) -> None:
    """2026-11-06: in production the first search after each pull took ~2.8 s, the next one ~0.35 s: the
    warmer embedded the pull but left the search index (~2 s) and link graph (~1.3 s) to the first request.
    The warmer builds them too, also while the embedder is down and its builder has given up."""
    from test_smoke import AUTH, _client

    monkeypatch.setattr(V.time, "sleep", lambda _s: None)    # the builder's backoff, not the test's clock
    root = _bundle(tmp_path / "kb")
    embedder.mode = endpoint
    client = _client(root, monkeypatch)                     # sets the token the app module reads on import
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 0.02, raising=False)
    with client:
        client.get("/health", headers=AUTH)                 # the mirror's first request registers the bundle
        first = _warmed(root, None)
        edited = root / "features" / "tutor-init.md"
        edited.write_text(edited.read_text(encoding="utf-8") + "\n\nA pulled paragraph about latency.\n",
                          encoding="utf-8")
        pulled = _warmed(root, first)                       # no request from here on: only the warmer looks
        built = {cls: pulled.derived[cls] for cls in (B._SearchIndex, B._LinkGraph)}
        assert client.get("/search", params={"q": "pulled paragraph latency"}, headers=AUTH).json()["results"]
        assert client.get("/links", params={"path": "features/tutor-init.md"}, headers=AUTH).status_code == 200
        _builder_idle(root)                                 # the search may have restarted it: end it here
    assert B._snapshots[root] is pulled                    # the reads used the warmed snapshot ...
    assert all(pulled.derived[cls] is index for cls, index in built.items())  # ... and its indexes as built


def test_the_warmer_leaves_a_builder_that_gave_up_to_the_next_search(tmp_path, embedder, monkeypatch) -> None:
    """While the endpoint is down the warmer does not restart the builder every pass; a search still does."""
    from test_smoke import AUTH, _client

    from aiwiki.service import app as appmod

    monkeypatch.setattr(V.time, "sleep", lambda _s: None)    # the builder's backoff, not the test's clock
    root = _bundle(tmp_path / "kb")
    embedder.mode = "fail"
    client = _client(root, monkeypatch)
    monkeypatch.setattr(appmod, "EMBED_WARM_S", 0.02, raising=False)
    with client:
        client.get("/health", headers=AUTH)
        end = time.monotonic() + 5
        while not V.gave_up(root):
            assert time.monotonic() < end
            time.sleep(0.01)
        _builder_idle(root)
        asked = len(embedder.requests)
        time.sleep(0.2)                                      # ten warmer passes
        assert len(embedder.requests) == asked
        client.get("/search", params={"q": "classroom"}, headers=AUTH)
        end = time.monotonic() + 5
        while len(embedder.requests) == asked:              # a search restarts the build
            assert time.monotonic() < end
            time.sleep(0.01)
        _builder_idle(root)                                  # let the restarted builder give up while sleep is mocked


def test_rank_matches_a_reference_scan_and_builds_the_matrix_once(tmp_path, embedder) -> None:
    """The matrix product ranks exactly like scoring each chunk in Python, ties broken by path,
    and concurrent first searches build the matrix once."""
    import concurrent.futures as cf
    import random

    rng = random.Random(7)
    index = V._Index()
    for n in range(60):
        path = f"c/{n:02d}.md"
        for _ in range(rng.randint(1, 4)):
            vec = [rng.choice([0.0, 1.0, rng.random()]) for _ in range(DIMS)]  # ties included
            index.owners.append(path)
            index.shas.append(f"{len(index.owners)}")
            index.vectors[len(index.owners) - 1] = V._unit(vec) or V._unit([1.0] * DIMS)
    query = V._unit([0.3, 0.1, 0.9, 0.2])
    best = {}
    for i, owner in enumerate(index.owners):
        sim = sum(a * b for a, b in zip(index.vectors[i], query, strict=True))
        best[owner] = max(best.get(owner, -2.0), sim)
    reference = sorted(best, key=lambda p: (-round(best[p], 5), p))[:V.CANDIDATES]

    builds = []
    real_stack = V.np.stack

    def counted_stack(*args, **kwargs):
        builds.append(1)
        time.sleep(0.05)  # a slow build, so concurrent first searches overlap it
        return real_stack(*args, **kwargs)

    store = V.Store(V.settings(), tmp_path)
    original = V.embed
    V.embed = lambda config, inputs, timeout: [query]
    V.np.stack = counted_stack
    start = threading.Barrier(8)

    def first_search(_):
        start.wait()
        return store.rank(index, "q")[0]

    try:
        with cf.ThreadPoolExecutor(8) as ex:
            results = list(ex.map(first_search, range(8)))
    finally:
        V.embed, V.np.stack = original, real_stack

    assert len(builds) == 1
    assert all(r == results[0] for r in results)
    ranked = results[0]
    assert sorted(ranked) == sorted(reference)
    assert all(round(best[a], 5) >= round(best[b], 5) for a, b in zip(ranked, ranked[1:], strict=False))


def test_fuse_decrowds_dated_series_siblings_on_non_dated_queries() -> None:
    """2026-12-12: on non-dated queries, 2nd+ siblings of the same dated series yield to distinct
    high-relevance concepts instead of filling Top-3, without colliding distinct HTTP status slugs."""
    s1 = "references/web-ads-daily-spend-handoff-report-day-2026-12-07-waio-6952.md"
    s2 = "references/web-ads-daily-spend-handoff-report-day-2026-12-08-waio-7144.md"
    s3 = "references/web-ads-daily-spend-handoff-report-day-2026-12-09-waio-7308.md"
    contract = "decisions/web-financial-reporting-spend-reconciliation-gate-waio-5655-2026-12-01.md"
    native = "references/web-ads-spend-reconciliation-2026-11-native-utc-waio-5655.md"

    lexical = [s1, s2, s3, native, contract]
    vector = [native, s1, s3, s2, contract]
    mults = {s1: 1.05, s2: 1.05, s3: 1.05, native: 1.05, contract: 1.05}

    ranked = V.fuse(lexical, set(), vector, "现金流日报 Web 投放 daily_spend 对账", multipliers=mults)
    assert ranked[0] == s1
    assert native in ranked[:3] and contract in ranked[:3]
    assert ranked.index(contract) < ranked.index(s2) and ranked.index(contract) < ranked.index(s3)

    # Distinct pre-date HTTP status codes (session-404 vs session-500) must NOT be grouped as one series.
    e404 = "risks/auth-session-404-2026-12-01.md"
    e500 = "risks/auth-session-500-2026-12-02.md"
    other = "decisions/auth-overview.md"
    assert V.dated_series_info(e404)[0] != V.dated_series_info(e500)[0]
    err_ranked = V.fuse([e404, e500, other], set(), [e404, e500, other], "auth session error")
    assert err_ranked[:2] == [e404, e500]

    # Pre-date 4-digit ticket, -to- range, -HHMM, and -cohort still group properly.
    assert V.dated_series_info("metrics/sem-reading-2026-11-25-cohort.md")[0] == (
        V.dated_series_info("metrics/sem-reading-2026-12-03-cohort.md")[0]
    )
    assert V.dated_series_info("references/sync-2026-12-08.md")[0] == (
        V.dated_series_info("references/sync-2026-12-10-2207.md")[0]
    )
    assert V.dated_series_info("metrics/handoff-waio-6364-2026-12-01-to-04.md")[0] == (
        V.dated_series_info("metrics/handoff-waio-7025-2026-12-04-to-10.md")[0]
    )


def test_fuse_preserves_order_for_explicit_date_and_requested_tickets() -> None:
    """Explicit calendar dates bypass de-crowding; explicit ticket tokens exempt those specific
    candidates while still damping unrequested siblings; non-date numbers do not trigger bypass."""
    s1 = "references/daily-spend-2026-12-07-waio-6952.md"
    s2 = "references/daily-spend-2026-12-08-waio-7144.md"
    s3 = "references/daily-spend-2026-12-09-waio-7308.md"
    other = "decisions/spend-contract.md"

    for dated_q in (
        "daily spend 2026-12-08",
        "daily spend 2026/12/8",
        "daily spend 2026.12.08",
        "daily spend 2026-12",
        "daily spend 20261208",
        "daily spend 12-09",
        "daily spend 12/09",
        "2026年 daily spend",
        "12月8日 daily spend",
        "8月 daily spend",
    ):
        assert V.query_mentions_date(dated_q), dated_q
        ranked = V.fuse([s1, s2, s3, other], set(), [s1, s2, s3, other], dated_q)
        assert ranked[:3] == [s1, s2, s3], dated_q

    for non_dated_q in (
        "2-3 天 留存",
        "1-2 周 续费",
        "1/2 占比",
        "3个月 周期",
        "Whiteboard 4408 断连",
        "Meta iOS-012 读数",
    ):
        assert not V.query_mentions_date(non_dated_q), non_dated_q

    # Single requested ticket: requested stays #1, unrequested sibling damped behind other.
    one_t = V.fuse([s2, s3, other, s1], set(), [s2, s3, other, s1], "WAIO-7144 daily spend")
    assert one_t[:2] == [s2, other]

    # Multi-ticket query: both requested tickets stay #1-#2, unrequested s3 damped behind other.
    two_t = V.fuse([s2, s1, s3, other], set(), [s2, s1, s3, other], "daily spend WAIO-6952 WAIO-7144")
    assert two_t[:3] == [s2, s1, other]


def test_fuse_decrowd_respects_phrase_seed_inactive_non_consumption_and_lifecycle_floor() -> None:
    s1 = "references/daily-report-2026-12-07.md"
    s2 = "references/daily-report-2026-12-08.md"
    s3 = "references/daily-report-2026-12-09.md"
    s4 = "references/daily-report-2026-12-10.md"
    s5 = "references/daily-report-2026-12-11.md"
    other = "decisions/report-policy.md"

    # Active phrase hit in first seeds series count so s2 in rest yields to other.
    seeded = V.fuse([s1, s2, other], {s1}, [s1, s2, other], "daily report")
    assert seeded == [s1, other, s2]

    # Inactive sibling preceding an active sibling must never consume slot 0 from the active sibling.
    # Here s1 (draft, 0.65) is rank 1 in both lists (0.0213), while s2 and other are lexical-only
    # (0.0164 vs 0.0161): s1 precedes s2 in rest, yet s2 must stay unpenalized ahead of other.
    inactive_first = V.fuse(
        [s1, s2, other],
        set(),
        [s1],
        "中文查询",
        multipliers={s1: 0.65, s2: 1.00, other: 1.00},
    )
    assert inactive_first == [s1, s2, other]
    assert V.series_crowd_penalties([s1, s2], "中文查询", inactive_paths={s1}) == {}

    # Even the 5th active sibling (floored at SERIES_CROWD_FLOOR > RRF_INACTIVE_CAP) stays strictly
    # above an equally-relevant draft/stale/deprecated page.
    for inactive_path, mult in (("draft.md", 0.65), ("stale.md", 0.60), ("dep.md", 0.20)):
        paths = [s1, s2, s3, s4, s5, inactive_path]
        ranked = V.fuse(
            paths,
            set(),
            paths,
            "daily report",
            multipliers={s1: 0.75, s2: 0.75, s3: 0.75, s4: 0.75, s5: 0.75, inactive_path: mult},
        )
        assert ranked.index(s5) < ranked.index(inactive_path)


def test_dated_series_info_rejects_invalid_calendar_dates() -> None:
    assert V.dated_series_info("references/daily-2026-02-31.md") is None
    assert V.dated_series_info("references/daily-2026-11-31.md") is None
    assert V.dated_series_info("references/daily-2026-11-28-to-31.md") is None
    assert V.dated_series_info("references/daily-2027-03-05-to-02-29.md") is None
    assert V.dated_series_info("references/daily-2026-11-20-to-10-18.md") is None
    assert V.dated_series_info("metrics/-waio-1234-2026-12-01-cohort.md") is None
    # Same-year -to-MM-DD spans >120d stay valid (120d cap applies only to cross-year rollover).
    assert V.dated_series_info("references/ytd-report-2026-01-01-to-06-30.md") == (("references", "ytd-report"), ())
    assert V.dated_series_info("references/daily-2026-12-28-to-01-03.md") == (("references", "daily"), ())
    assert V.dated_series_info("references/daily-2027-11-01-to-02-29.md") == (("references", "daily"), ())
    assert V.dated_series_info("references/evergreen-policy.md") is None
    assert V.series_crowd_penalties(["references/daily-2026-12-07.md", "references/daily-2026-12-08.md"], "") == {}


def test_hybrid_search_passes_undecrowded_lexical_input_to_fuse_once(tmp_path, embedder, monkeypatch) -> None:
    """Hybrid search must not double-damp dated series: lexical_paths enters fuse() un-crowded and
    fuse() applies dated-series de-crowding once."""
    root = _bundle(tmp_path / "kb")
    pricing_v2 = root / "experiments" / "pricing-v2.md"
    pricing_v2.write_text(
        pricing_v2.read_text(encoding="utf-8")
        .replace("title: 本地化定价 V2", "title: Regional pricing guide and needle policy")
        .replace("五国本地化定价实验。", "Regional policy overview.")
        .replace("tags: [test]", "tags: [pricing, needle]")
        .replace("定价 实验 needle。", "pricing overview needle."),
        encoding="utf-8",
    )
    for day in ("07", "08", "09"):
        p = root / "references" / f"daily-pricing-handoff-2026-12-{day}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"---\ntype: Reference\ntitle: Daily pricing guide and needle 2026-12-{day}\n"
            "description: Pricing and needle handoff snapshot.\ntags: [pricing, needle]\nstatus: stable\n"
            "generated: {by: process:test, at: 2026-12-10T00:00:00Z}\nstale_after: 2099-01-01\n"
            f"sources: [{{id: s-{day}, resource: /sources/{day}.md.source}}]\n---\n\n"
            "# Summary\n\n" + "pricing handoff needle " * 6 + ".\n",
            encoding="utf-8",
        )
    _ready(root)
    captured_lexical: list[list[str]] = []
    real_fuse = B._vectors.fuse

    def spy_fuse(lexical_paths, phrase, vector, query, multipliers=None):
        captured_lexical.append(list(lexical_paths))
        return real_fuse(lexical_paths, phrase, vector, query, multipliers=multipliers)

    monkeypatch.setattr(B._vectors, "fuse", spy_fuse)
    rows, _total, retrieval = B.hybrid_search_page(root, "pricing needle", 10)
    assert retrieval["mode"] == "hybrid"
    assert captured_lexical
    # All three daily handoffs sit ahead of experiments/pricing-v2.md in raw hybrid lexical input
    # (no pre-fuse lexical crowding), while fused output puts experiments/pricing-v2.md in Top-2.
    lex_in = captured_lexical[0]
    assert lex_in.index("experiments/pricing-v2.md") == 3
    assert [r["path"] for r in rows[:2]].count("experiments/pricing-v2.md") == 1

    # Lexical fallback path inside hybrid_search_page (when embedder returns no vectors) must
    # apply dated-series de-crowding with exact (path, score) parity against _lexical_search_page.
    store = V._stores[root]
    monkeypatch.setattr(store, "rank", lambda _index, _query: ([], "query embedding paused"))
    fb_rows, fb_total, fb_retrieval = B.hybrid_search_page(root, "pricing needle", 10)
    lex_rows, lex_total = B._lexical_search_page(root, "pricing needle", 10)
    assert fb_retrieval["mode"] == "lexical" and fb_total == lex_total
    assert [r["path"] for r in fb_rows[:2]].count("experiments/pricing-v2.md") == 1
    assert [(r["path"], r["score"]) for r in fb_rows] == [(r["path"], r["score"]) for r in lex_rows]


# --- identifier-aware fusion weights (2026-12-13, 0.3.66) -----------------------------------------


def test_weights_distinguish_non_cjk_identifiers_from_english_prose() -> None:
    """2026-12-13 (0.3.66): non-CJK exact identifiers/tickets/numeric IDs/single entities switch to
    lexical-first (2.0, 1.0) so L#1 is never mathematically buried at #101+ by w_vec=3.0/160 > 1.0/61,
    while CJK keeps (1.0, 1.0) and multi-word natural English prose keeps (1.0, 3.0)."""
    # CJK & mixed stay balanced (1.0, 1.0).
    for q in ("手机端 流量", "WAIO-1350 原因", "Humanizer DOCX 结构化保护 protectedBlocks"):
        assert V.weights(q) == (1.0, 1.0), q

    # Multi-word natural English prose keeps semantic-leading (1.0, 3.0).
    for q in (
        "mobile traffic share",
        "english words",
        "where are WAIO gateway call traces stored and how long are they kept",
        "does the literature review demo page call the research API",
        "what share of ai-detector page views come from mobile",
        "how does iOS subscription renewal work",
        "iPhone iPad mSPRT tCPA conversion lift",
        "annual retention upgrade 3DS returns 500",
        "daily spend 2026-12-08",
        "revenue forecast 2026",
        "policy since 1999",
        "daily spend 2026/12/08",
        "daily spend 2026.12.08",
        "p-value threshold 0.0001 significance",
        "EU bank payments NL BE",
        "ZeroGPT Cross check",
        "",
        "   ",
    ):
        assert V.weights(q) == (1.0, 3.0), q

    # Single-token non-CJK identifiers / entities / tickets / numeric IDs / CamelCase (incl. NFKC fullwidth).
    for q in (
        "WAIO-1350",
        "ＷＡＩＯ-1350",
        "7154260228",
        "productWeb",
        "Khanmigo",
        "pauseCollection",
        "memoryUsage",
        "ｍｅｍｏｒｙＵｓａｇｅ",
        "TopicQuiz",
        "ACK_ASK_ANSWERED",
        "ZeroGPT",
        "ui-humanizer-en-chains__v1",
    ):
        assert V.weights(q) == (2.0, 1.0), q

    # Multi-word non-CJK queries carrying an explicit identifier -> (2.0, 1.0).
    for q in (
        "WAIO-7057 all_protected_noop",
        "ZeroGPT Cross check WAIO-5070",
        "campaign 24118318762",
        "campaign ２４１１８３１８７６２",
        "Whiteboard 4408 reconnect",
        "daily spend 20261208",
        "server_event_tracking questionInitRequest",
        "answer is empty gemini MAX_TOKENS",
        "Humanizer minWords",
        "Humanizer protectedBlockBoundaries reference section",
    ):
        assert V.weights(q) == (2.0, 1.0), q


def test_fuse_never_buries_exact_identifier_l1_behind_100_vector_only_pages() -> None:
    """Under (1.0, 3.0), V#100 (3.0/160=0.01875) strictly beat L#1 (1.0/61=0.01639), burying
    rare non-CJK identifiers at #101+. With (2.0, 1.0), L#1 cleanly beats all 100 vector-only
    pages even when V#1 has a higher active quality multiplier."""
    target = "references/parent-ai-tutor-opportunity-assessment-waio-7090-2026-12-08.md"
    vector_only = [f"risks/unrelated-{i:03d}.md" for i in range(100)]
    mults = {target: 1.04, **{p: 1.155 for p in vector_only}}

    for ident_q in ("Khanmigo", "7154260228", "productWeb", "WAIO-1350", "Humanizer minWords"):
        ranked = V.fuse([target], set(), vector_only, ident_q, multipliers=mults)
        assert ranked[0] == target, ident_q

    # Multi-word English natural question still lets vector #1 lead when L#1 is absent from vector.
    prose_ranked = V.fuse(
        [target],
        set(),
        vector_only,
        "where are gateway call traces stored",
        multipliers=mults,
    )
    assert prose_ranked[0] == vector_only[0]


def test_dated_series_info_normalizes_readout_dayn_first_day_and_durations_safely() -> None:
    """2026-12-15 (0.3.70): group -dayN, -first-day, -Nh, and -Nd readout siblings into one
    dated series for search de-crowding without colliding non-readout metric windows or ranges."""
    # Pre-readout -first-day + -dayN
    s1 = "experiments/whiteboard-tutor-review-invite-ab-first-day-readout-2026-12-02.md"
    s2 = "experiments/whiteboard-tutor-review-invite-ab-day3-readout-2026-12-04.md"
    s3 = "experiments/whiteboard-tutor-review-invite-ab-day13-readout-2026-12-14.md"
    assert V.dated_series_info(s1) == (("experiments", "whiteboard-tutor-review-invite-ab-readout"), ())
    assert V.dated_series_info(s2) == (("experiments", "whiteboard-tutor-review-invite-ab-readout"), ())
    assert V.dated_series_info(s3) == (("experiments", "whiteboard-tutor-review-invite-ab-readout"), ())

    # Mixed -17h and -dayN with pre-date ticket preserved
    p1 = "experiments/ios-weekly-price-test-17h-readout-waio-7078-2026-12-11.md"
    p2 = "experiments/ios-weekly-price-test-day4-readout-waio-7436-2026-12-14.md"
    assert V.dated_series_info(p1) == (("experiments", "ios-weekly-price-test-readout"), ("waio-7078",))
    assert V.dated_series_info(p2) == (("experiments", "ios-weekly-price-test-readout"), ("waio-7436",))

    # Post-readout -dayN, -Nh, -Nd, -first-day
    assert V.dated_series_info("experiments/plugin-autogrammar-readout-day4-2026-11-24.md") == (
        ("experiments", "plugin-autogrammar-readout"), ()
    )
    assert V.dated_series_info("experiments/plugin-autogrammar-readout-day7-2026-11-27.md") == (
        ("experiments", "plugin-autogrammar-readout"), ()
    )
    assert V.dated_series_info("experiments/web-lp-readout-24h-2026-11-22.md") == (
        ("experiments", "web-lp-readout"), ()
    )
    assert V.dated_series_info("experiments/web-lp-readout-7d-2026-11-29.md") == (
        ("experiments", "web-lp-readout"), ()
    )
    assert V.dated_series_info("experiments/web-lp-readout-first-day-2026-11-21.md") == (
        ("experiments", "web-lp-readout"), ()
    )

    # Metrics readout uniting first-day with subsequent daily readouts
    m1 = "metrics/meta-ios-012-auto-campaigns-first-day-readout-waio-5900-2026-12-03.md"
    m2 = "metrics/meta-ios-012-auto-campaigns-readout-2026-12-04.md"
    assert V.dated_series_info(m1) == (("metrics", "meta-ios-012-auto-campaigns-readout"), ("waio-5900",))
    assert V.dated_series_info(m2) == (("metrics", "meta-ios-012-auto-campaigns-readout"), ())

    # Numeric campaign ID before -dayN-readout still strips -dayN
    assert V.dated_series_info("experiments/meta-ios-012-day3-readout-2026-12-05.md") == (
        ("experiments", "meta-ios-012-readout"), ()
    )

    # Ascending -dayN-dayM ranges normalize cleanly (0.3.82)
    assert V.dated_series_info("experiments/humanizer-en-flywheel-v2-day2-day3-readout-2026-12-09.md") == (
        ("experiments", "humanizer-en-flywheel-v2-readout"), ()
    )
    assert V.dated_series_info(
        "experiments/detector-v84-prod-ab-day4-day6-readout-fallback-guardrail-waio-7783-2026-12-16.md"
    ) == (("experiments", "detector-v84-prod-ab-readout-fallback-guardrail"), ("waio-7783",))
    assert V.dated_series_info("experiments/foo-readout-day2-day3-2026-12-09.md") == (
        ("experiments", "foo-readout"), ()
    )

    # Production patrol chains normalize -Nh/-dayN/-dayN-dayM alongside readout (0.3.82)
    pp1 = "experiments/writing-topup-v4-and-limit-retention-11h-production-patrol-waio-7268-2026-12-11.md"
    pp2 = "experiments/writing-topup-v4-and-limit-retention-day2-production-patrol-waio-7268-2026-12-12.md"
    pp3 = "experiments/writing-topup-v4-and-limit-retention-day3-production-patrol-waio-7268-2026-12-13.md"
    pp4 = "experiments/writing-topup-v4-and-limit-retention-day4-day5-production-patrol-waio-7268-2026-12-15.md"
    for pp in (pp1, pp2, pp3, pp4):
        assert V.dated_series_info(pp) == (
            ("experiments", "writing-topup-v4-and-limit-retention-production-patrol"), ("waio-7268",)
        )
    assert V.dated_series_info("experiments/foo-production-patrol-day2-day3-2026-12-12.md") == (
        ("experiments", "foo-production-patrol"), ()
    )

    # Negative guards: fractional -2-2d, -to-/cross-unit/descending/triple ranges,
    # non-adjacent tokens, substring trap reproduction-patrol, and non-readout metric windows MUST NOT collapse.
    assert V.dated_series_info("experiments/web-checkout-2-2d-readout-2026-11-16.md") == (
        ("experiments", "web-checkout-2-2d-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-day5-day2-readout-2026-12-09.md") == (
        ("experiments", "foo-day5-day2-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-readout-day5-day2-2026-12-09.md") == (
        ("experiments", "foo-readout-day5-day2"), ()
    )
    assert V.dated_series_info("experiments/foo-day1-day2-day3-readout-2026-12-09.md") == (
        ("experiments", "foo-day1-day2-day3-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-day1-to-day2-day3-readout-2026-12-09.md") == (
        ("experiments", "foo-day1-to-day2-day3-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-day2-reproduction-patrol-2026-12-09.md") == (
        ("experiments", "foo-day2-reproduction-patrol"), ()
    )
    assert V.dated_series_info("experiments/foo-day2-extra-production-patrol-2026-12-09.md") == (
        ("experiments", "foo-day2-extra-production-patrol"), ()
    )
    assert V.dated_series_info("metrics/ios-new-user-orders-day0-day7-pay-rate-waio-7839-2026-12-12.md") == (
        ("metrics", "ios-new-user-orders-day0-day7-pay-rate"), ("waio-7839",)
    )
    assert V.dated_series_info("experiments/foo-day1-to-day3-readout-2026-12-09.md") == (
        ("experiments", "foo-day1-to-day3-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-12h-to-24h-readout-2026-12-09.md") == (
        ("experiments", "foo-12h-to-24h-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-24h-to-day2-readout-2026-12-09.md") == (
        ("experiments", "foo-24h-to-day2-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-1d-to-day3-readout-2026-12-09.md") == (
        ("experiments", "foo-1d-to-day3-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-day1-to-48h-readout-2026-12-09.md") == (
        ("experiments", "foo-day1-to-48h-readout"), ()
    )
    assert V.dated_series_info("experiments/foo-day2-48h-readout-2026-12-09.md") == (
        ("experiments", "foo-day2-48h-readout"), ()
    )
    assert V.dated_series_info("experiments/tutor-3d-24h-readout-2026-12-01.md") == (
        ("experiments", "tutor-3d-readout"), ()
    )
    assert V.dated_series_info("experiments/web-wt-3d-model-readout-2026-12-01.md") == (
        ("experiments", "web-wt-3d-model-readout"), ()
    )
    assert V.dated_series_info("experiments/detector-readout-7d-cancel-2026-12-01.md") == (
        ("experiments", "detector-readout-7d-cancel"), ()
    )
    assert V.dated_series_info("metrics/retention-7d-2026-12-01.md") != (
        V.dated_series_info("metrics/retention-30d-2026-12-01.md")
    )

    # End-to-end fuse de-crowding across -dayN/-first-day siblings and production-patrol siblings
    overview = "features/whiteboard-tutor-review-invite-overview.md"
    ranked = V.fuse([s3, s2, s1, overview], set(), [s3, s2, s1, overview], "tutor review invite")
    assert ranked[0] == s3
    assert ranked.index(overview) < ranked.index(s2) < ranked.index(s1)

    launch = "experiments/writing-topup-v4-and-limit-retention-production-launch-waio-7268-2026-12-10.md"
    ranked_pp = V.fuse([pp4, pp3, pp2, pp1, launch], set(), [pp4, pp3, pp2, pp1, launch], "writing topup v4")
    assert ranked_pp[0] == pp4
    assert ranked_pp.index(launch) < ranked_pp.index(pp3) < ranked_pp.index(pp2)
    # Explicit ticket query bypasses de-crowding on the matching waio-7268 patrol snapshots
    ranked_ticket = V.fuse([pp4, pp3, pp2, launch], set(), [pp4, pp3, pp2, launch], "WAIO-7268 patrol")
    assert ranked_ticket[:3] == [pp4, pp3, pp2]


def test_rank_does_not_block_on_ensure_or_store_lock(tmp_path, embedder, monkeypatch) -> None:
    """2026-12-30: Store.rank() must use a dedicated query lock so cache-hit and cache-miss
    searches never block on Store.ensure() or Store.lock during a pull, and Store.ensure()
    must run chunks() outside Store.lock."""
    cfg = V.Settings(embedder.url, "fixture-model", "fixture-key", DIMS, 3.0, tmp_path / "cache")
    store = V.Store(cfg, tmp_path / "kb")
    concepts1 = [
        ("a.md", "Mobile Traffic", "mobile desc", "mobile traffic body"),
        ("b.md", "Classroom Tutor", "classroom desc", "classroom tutor body"),
    ]
    idx1 = store.ensure("snap1", concepts1)
    end = time.monotonic() + 5.0
    while idx1.pending or store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    idx1.ready_matrix()

    # Prime one cached query before testing contention.
    cached_res, cached_why = store.rank(idx1, "mobile")
    assert cached_why is None and cached_res[0] == "a.md"

    # 1. While Store.lock is explicitly held, both cache-hit and cache-miss rank() must finish quickly.
    with store.lock:
        hit_done: list[tuple[list[str], str | None]] = []
        miss_done: list[tuple[list[str], str | None]] = []

        def _run_rank(query: str, out: list) -> None:
            out.append(store.rank(idx1, query))

        t_hit = threading.Thread(target=_run_rank, args=("mobile", hit_done), daemon=True)
        t_miss = threading.Thread(target=_run_rank, args=("classroom", miss_done), daemon=True)
        t_hit.start()
        t_miss.start()
        t_hit.join(timeout=1.5)
        t_miss.join(timeout=1.5)
        assert not t_hit.is_alive(), "cache-hit Store.rank() blocked on Store.lock"
        assert not t_miss.is_alive(), "cache-miss Store.rank() blocked on Store.lock"
        assert hit_done[0][1] is None and hit_done[0][0][0] == "a.md"
        assert miss_done[0][1] is None and miss_done[0][0][0] == "b.md"

    # 2. While Store.ensure() is blocked inside chunks(), Store.lock must NOT be held and rank() must not block.
    in_chunks = threading.Event()
    release_chunks = threading.Event()
    lock_held_during_chunks: list[bool] = []
    real_chunks = V.chunks

    def slow_chunks(title: str, description: str, body: str) -> list[str]:
        lock_held_during_chunks.append(store.lock.locked())
        in_chunks.set()
        release_chunks.wait(timeout=5.0)
        return real_chunks(title, description, body)

    monkeypatch.setattr(V, "chunks", slow_chunks)
    concepts2 = [
        ("a.md", "Mobile Traffic", "mobile desc", "mobile traffic body"),
        ("c.md", "Pricing Plan", "pricing desc", "new pricing paragraph"),
    ]
    ensure_out: list[V._Index] = []
    t_ensure = threading.Thread(
        target=lambda: ensure_out.append(store.ensure("snap2", concepts2, restart=False)),
        daemon=True,
    )
    t_ensure.start()
    try:
        assert in_chunks.wait(timeout=2.0), "Store.ensure() did not call chunks() for new concept"
        assert lock_held_during_chunks == [False], "Store.ensure() held Store.lock while running chunks()"
        assert not store.lock.locked(), "Store.lock remained held during Store.ensure() chunking"

        rank_out: list[tuple[list[str], str | None]] = []
        t_rank = threading.Thread(target=lambda: rank_out.append(store.rank(idx1, "mobile")), daemon=True)
        t_rank.start()
        t_rank.join(timeout=1.5)
        assert not t_rank.is_alive(), "Store.rank() blocked while Store.ensure() was chunking"
        assert rank_out[0][1] is None and rank_out[0][0][0] == "a.md"
    finally:
        release_chunks.set()
        t_ensure.join(timeout=5.0)
    assert not t_ensure.is_alive() and len(ensure_out) == 1
    end = time.monotonic() + 5.0
    while store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)


def test_ensure_reuses_unchanged_concept_shas_incrementally(tmp_path, embedder, monkeypatch) -> None:
    """Unchanged cached concepts skip chunks() and _sha() on subsequent pulls while changed,
    added, or uncached concepts recompute and produce a chunk-for-chunk identical _Index."""
    cfg = V.Settings(embedder.url, "fixture-model", "fixture-key", DIMS, 3.0, tmp_path / "cache")
    store = V.Store(cfg, tmp_path / "kb")

    calls: list[str] = []
    real_chunks = V.chunks

    def counted_chunks(title: str, description: str, body: str) -> list[str]:
        calls.append(title)
        return real_chunks(title, description, body)

    monkeypatch.setattr(V, "chunks", counted_chunks)
    long_body = ("mobile traffic detail " * 90) + "\n\n" + ("classroom tutor detail " * 90)
    concepts1 = [
        ("b.md", "Title B", "Desc B", "classroom tutor paragraph"),
        ("a.md", "Title A", "Desc A", long_body),
        ("c.md", "Title C", "Desc C", "pricing table paragraph"),
        ("d.md", "Title D", "Desc D", "deleted concept paragraph"),
    ]
    idx1 = store.ensure("snap1", concepts1)
    end = time.monotonic() + 5.0
    while idx1.pending or store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    assert sorted(calls) == ["Title A", "Title B", "Title C", "Title D"]
    assert idx1.owners.count("a.md") >= 2

    # Pull 2: e.md added first (reordering unchanged multi-chunk a.md to a new base > 0),
    # b.md body edited, c.md description edited, d.md deleted.
    calls.clear()
    store.gave_up = True  # with restart=False, keep builder paused so pending stays inspectable
    concepts2 = [
        ("e.md", "Title E", "Desc E", "brand new concept"),
        ("c.md", "Title C", "Desc C updated", "pricing table paragraph"),
        ("a.md", "".join(["Title ", "A"]), "".join(["Desc ", "A"]), "".join([long_body])),
        ("b.md", "Title B", "Desc B", "classroom tutor edited paragraph"),
    ]
    idx2 = store.ensure("snap2", concepts2, restart=False)
    assert sorted(calls) == ["Title B", "Title C", "Title E"], f"unchanged a.md should not re-chunk: {calls}"

    # Verify chunk-for-chunk equivalence against a fresh store with identical cache.
    ref_store = V.Store(cfg, tmp_path / "kb-ref")
    ref_store.cache = dict(store.cache)
    ref_store.gave_up = True
    ref_idx = ref_store.ensure("snap2-ref", concepts2, restart=False)
    assert idx2.owners == ref_idx.owners
    assert idx2.shas == ref_idx.shas
    assert idx2.pending == ref_idx.pending
    assert set(idx2.vectors) == set(ref_idx.vectors)
    for i in idx2.vectors:
        assert list(idx2.vectors[i]) == list(ref_idx.vectors[i])

    # Deleted concept d.md must be dropped from incremental SHA cache (no memory leak).
    assert "d.md" not in store._concept_shas
    assert set(store._concept_shas) == {"a.md", "b.md", "c.md", "e.md"}

    # Uncached concept (e.g. pending / evicted) must NOT skip chunks() so pending gets its chunk text.
    calls.clear()
    evicted_sha = idx2.shas[idx2.owners.index("a.md")]
    store.cache = {k: v for k, v in store.cache.items() if k != evicted_sha}
    idx3 = store.ensure("snap3", concepts2, restart=False)
    assert "Title A" in calls, "unchanged concept whose SHA is missing from cache must recompute chunks()"
    a_pos = idx3.owners.index("a.md")
    expected_a = real_chunks("Title A", "Desc A", long_body)
    assert a_pos in idx3.pending and idx3.pending[a_pos] == expected_a[0]
    assert (a_pos + 1) in idx3.vectors and (a_pos + 1) not in idx3.pending

    # Title-only change also invalidates reuse.
    store.gave_up = False
    idx_warm = store.ensure("snap4", [("a.md", "Title A", "Desc A", "mobile traffic paragraph")])
    end = time.monotonic() + 5.0
    while idx_warm.pending or store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    calls.clear()
    store.gave_up = True
    idx_title = store.ensure("snap5", [("a.md", "Title A2", "Desc A", "mobile traffic paragraph")], restart=False)
    assert calls == ["Title A2"]
    assert 0 in idx_title.pending


def test_ensure_reconciles_concurrent_build_compact_same_key_and_generators(tmp_path, embedder, monkeypatch) -> None:
    """Mid-ensure cache additions from _build() are absorbed on commit; mid-ensure _compact()
    cache replacements trigger clean rebuild; concurrent same-key ensure() runs chunks() once;
    and generator inputs are not consumed on fast-path key hit and survive compaction retry."""
    cfg = V.Settings(embedder.url, "fixture-model", "fixture-key", DIMS, 3.0, tmp_path / "cache")
    store = V.Store(cfg, tmp_path / "kb")

    # Seed snap0 (a.md + old.md) and finish embedding so both SHAs are in store.cache.
    concepts0 = [
        ("a.md", "A", "da", "mobile alpha"),
        ("old.md", "Old", "do", "pricing old"),
    ]
    idx0 = store.ensure("snap0", concepts0)
    end = time.monotonic() + 5.0
    while idx0.pending or store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    old_sha = idx0.shas[idx0.owners.index("old.md")]
    assert old_sha in store.cache

    # Fast-path same-key ensure() must not consume a generator argument.
    consumed = []

    def unused_gen():
        consumed.append(True)
        yield ("a.md", "A", "da", "mobile alpha")

    assert store.ensure("snap0", unused_gen(), restart=False) is idx0
    assert consumed == []

    # Move to snap1 (drops old.md from index, but keep old_sha in store.cache until _compact(idx1) runs).
    idx1 = store.ensure("snap1", [("a.md", "A", "da", "mobile alpha")], restart=False)
    assert old_sha in store.cache and not idx1.pending

    # Now start ensure(snap2) referencing old.md (from generator!) and new.md (not cached yet).
    # Mid-ensure (while chunks() is paused outside self.lock):
    #   1) simulate _compact(idx1) replacing store.cache (evicting old_sha!)
    #   2) simulate _build() adding new_sha to store.cache on the retry pass!
    new_text = V.chunks("New", "dn", "classroom new")[0]
    new_sha = V._sha(new_text)
    new_vec = V._unit(_vector(new_text))
    assert new_vec is not None

    real_chunks = V.chunks
    hook_calls = 0

    def _add_new_vec() -> None:
        with store.lock:
            store.cache[new_sha] = new_vec

    def racing_chunks(title: str, description: str, body: str) -> list[str]:
        nonlocal hook_calls
        res = real_chunks(title, description, body)
        if title == "New":
            hook_calls += 1
            if hook_calls == 1:
                # Simulate _compact(idx1) swapping store.cache mid-ensure, dropping old_sha.
                t_cmp = threading.Thread(target=store._compact, args=(idx1,), daemon=True)
                t_cmp.start()
                t_cmp.join(timeout=1.5)
                assert not t_cmp.is_alive(), "store._compact() deadlocked because Store.ensure() held Store.lock"
                assert old_sha not in store.cache
            elif hook_calls == 2:
                # On the compaction retry pass, simulate _build() finishing new_sha before commit.
                t_add = threading.Thread(target=_add_new_vec, daemon=True)
                t_add.start()
                t_add.join(timeout=1.5)
                assert not t_add.is_alive(), "cache update deadlocked because Store.ensure() held Store.lock"
        return res

    monkeypatch.setattr(V, "chunks", racing_chunks)

    def gen_snap2():
        yield ("a.md", "A", "da", "mobile alpha")
        yield ("old.md", "Old", "do", "pricing old")
        yield ("new.md", "New", "dn", "classroom new")

    store.gave_up = True  # keep builder paused during restart=False assertions so compaction is scripted
    idx2 = store.ensure("snap2", gen_snap2(), restart=False)
    # Compaction evicted old_sha -> must now be pending (not silently missing from cache);
    # mid-ensure _build() added new_sha -> must be absorbed into vectors (not pending)!
    old_pos = idx2.owners.index("old.md")
    new_pos = idx2.owners.index("new.md")
    assert old_pos in idx2.pending and old_pos not in idx2.vectors
    assert new_pos not in idx2.pending and new_pos in idx2.vectors
    assert list(idx2.vectors[new_pos]) == list(new_vec)
    assert hook_calls == 2

    # Concurrent same-key ensure("snap3") from two threads should compute chunks() only once.
    entered = threading.Event()
    proceed = threading.Event()
    snap3_chunk_calls: list[str] = []

    def barrier_chunks(title: str, description: str, body: str) -> list[str]:
        snap3_chunk_calls.append(title)
        entered.set()
        proceed.wait(timeout=5.0)
        return real_chunks(title, description, body)

    monkeypatch.setattr(V, "chunks", barrier_chunks)
    concepts3 = [("solo.md", "Solo", "ds", "needle solo")]
    out_a: list[V._Index] = []
    out_b: list[V._Index] = []
    ta = threading.Thread(target=lambda: out_a.append(store.ensure("snap3", concepts3, restart=False)), daemon=True)
    tb = threading.Thread(target=lambda: out_b.append(store.ensure("snap3", concepts3, restart=False)), daemon=True)
    ta.start()
    assert entered.wait(timeout=2.0)
    tb.start()
    time.sleep(0.05)  # tb is queued behind _ensure_lock
    proceed.set()
    ta.join(timeout=5.0)
    tb.join(timeout=5.0)
    assert out_a[0] is out_b[0]
    assert snap3_chunk_calls == ["Solo"]
    assert not store.building and not any(t.name == "embedding-builder" for t in threading.enumerate())

    # Same-key fast path with restart=True restarts a gave_up builder; duplicate paths & empty concepts work.
    assert store.gave_up and out_a[0].pending
    assert store.ensure("snap3", [], restart=True) is out_a[0]
    end = time.monotonic() + 5.0
    while out_a[0].pending or store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    assert not out_a[0].pending and not store.gave_up

    # Defensive fallback path: cache replaced on both lock-free attempts still commits cleanly.
    monkeypatch.setattr(V, "chunks", real_chunks)
    swap_calls = 0

    def always_swap_chunks(title: str, description: str, body: str) -> list[str]:
        nonlocal swap_calls
        swap_calls += 1
        if swap_calls <= 2:
            with store.lock:
                store.cache = dict(store.cache)
        return real_chunks(title, description, body)

    monkeypatch.setattr(V, "chunks", always_swap_chunks)
    store.gave_up = True
    idx_fb = store.ensure("snap4", [("fb.md", "FB", "d", "fallback body")], restart=False)
    assert swap_calls == 3 and idx_fb.owners == ["fb.md"] and 0 in idx_fb.pending

    # Duplicate paths (including across a subsequent incremental pull) and empty concepts list
    # produce exact indexes and clear _concept_shas cleanly.
    monkeypatch.setattr(V, "chunks", real_chunks)
    dup_concepts = [
        ("dup.md", "First", "d1", "mobile first"),
        ("dup.md", "Second", "d2", "classroom second"),
    ]
    idx_dup = store.ensure("snap5", dup_concepts, restart=False)
    assert idx_dup.owners == ["dup.md", "dup.md"] and len(idx_dup.shas) == 2 and idx_dup.shas[0] != idx_dup.shas[1]
    store.cache[idx_dup.shas[0]] = new_vec
    store.cache[idx_dup.shas[1]] = new_vec
    idx_dup2 = store.ensure("snap5b", dup_concepts, restart=False)
    assert idx_dup2.owners == idx_dup.owners and idx_dup2.shas == idx_dup.shas and not idx_dup2.pending
    idx_empty = store.ensure("snap6", [], restart=False)
    assert idx_empty.owners == [] and idx_empty.shas == [] and store._concept_shas == {}
    assert V._same_input(1, True) is False and V._same_input("x", "".join(["x"])) is True


def test_rank_query_lock_lru_thread_safety_under_concurrent_ensure(tmp_path, embedder, monkeypatch) -> None:
    """Concurrent rank() calls (hits + misses across QUERY_CACHE eviction) and ensure() updates
    stay consistent without deadlocks or OrderedDict mutation races."""
    import concurrent.futures as cf

    monkeypatch.setattr(V, "QUERY_CACHE", 4)
    cfg = V.Settings(embedder.url, "fixture-model", "fixture-key", DIMS, 3.0, tmp_path / "cache")
    store = V.Store(cfg, tmp_path / "kb")
    base = [
        ("a.md", "Mobile", "d", "mobile traffic"),
        ("b.md", "Classroom", "d", "classroom tutor"),
        ("c.md", "Pricing", "d", "pricing price"),
    ]
    idx = store.ensure("s0", base)
    end = time.monotonic() + 5.0
    while idx.pending or store.building:
        assert time.monotonic() < end
        time.sleep(0.01)
    idx.ready_matrix()

    queries = ["mobile", "classroom", "pricing", "needle", "mobile traffic", "tutor price"]
    stop = threading.Event()
    errors: list[BaseException] = []

    def updater() -> None:
        try:
            for k in range(1, 25):
                store.ensure(f"s{k}", [*base, (f"d{k}.md", f"D{k}", "d", f"mobile update {k}")], restart=False)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop.set()

    def searcher(worker_id: int) -> int:
        count = 0
        while not stop.is_set() or count < 10:
            q = queries[(worker_id + count) % len(queries)]
            res, why = store.rank(idx, q)
            assert why is None and len(res) == 3
            with store._query_lock:
                assert len(store.queries) <= V.QUERY_CACHE
            count += 1
        return count

    t_upd = threading.Thread(target=updater, daemon=True)
    t_upd.start()
    with cf.ThreadPoolExecutor(6) as ex:
        counts = list(ex.map(searcher, range(6)))
    t_upd.join(timeout=10.0)
    end = time.monotonic() + 5.0
    while store.building or any(t.name == "embedding-builder" for t in threading.enumerate()):
        assert time.monotonic() < end
        time.sleep(0.01)
    assert not errors, errors
    assert all(c >= 10 for c in counts)
    assert len(store.queries) <= V.QUERY_CACHE
