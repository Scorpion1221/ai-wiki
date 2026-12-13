"""The read mirror answers from the snapshot its warmer last prepared (bundle.warm), so a read right
after a pull never builds the next snapshot's scan, indexes or chunk vectors. On 0.3.27 a search
waited 4.8-8.3 s for ~20 s after each production pull while the warmer built them (2026-11-13)."""
from __future__ import annotations

import threading
import time

from test_service_vectors import _builder_idle, _bundle

from aiwiki.service import bundle as B
from aiwiki.service import vectors as V

pytest_plugins = ["test_service_vectors"]  # its embedder fixture

QUESTION = "how long does the classroom take to start"


class _Builds:
    """Counts every scan and every index or matrix built while it is installed."""

    def __init__(self, monkeypatch):
        self.calls: list[str] = []
        real_scan = B._scan
        monkeypatch.setattr(B, "_scan", lambda *a, **k: (self.calls.append("scan"), real_scan(*a, **k))[1])
        for cls in (B._SearchIndex, B._LinkGraph, B._Listing):
            real = cls.__init__
            monkeypatch.setattr(cls, "__init__", self._spy(cls.__name__, real))
        real_matrix = V._Index.ready_matrix

        def matrix(index):
            if index.matrix is None:
                self.calls.append("matrix")
            return real_matrix(index)

        monkeypatch.setattr(V._Index, "ready_matrix", matrix)
        real_ensure = V.Store.ensure
        monkeypatch.setattr(V.Store, "ensure", lambda *a, **k: (self.calls.append("ensure"), real_ensure(*a, **k))[1])

    def _spy(self, name, real):
        def init(obj, *a, **k):
            self.calls.append(name)
            real(obj, *a, **k)
        return init


def _hold_chunk_embedding(monkeypatch) -> threading.Event:
    """Hold the builder's chunk requests until the returned event is set; query embeddings go
    through, as in production, where a search's query and a pull's chunks are separate requests."""
    release = threading.Event()
    real = V.embed

    def embed(config, inputs, timeout):
        if not inputs[0].startswith("task:"):
            release.wait(10)
        return real(config, inputs, timeout)

    monkeypatch.setattr(V, "embed", embed)
    return release


def _prepared(root, embedder):
    """A bundle the warmer has prepared once: every chunk embedded, the snapshot handed to reads."""
    time.sleep(0.15)                                    # past the racy window of the files _bundle wrote
    B.embedding_state(root)                             # the mirror's first read registers the store
    end = time.monotonic() + 5
    while not V._stores[root].state()["ready"]:
        assert time.monotonic() < end, V._stores[root].state()
        time.sleep(0.02)
    _builder_idle(root)
    B.warm(root)
    view = B._prepared[root]
    assert view.snapshot is B._snapshots[root] and view.index.matrix is not None
    return view


def _pull(root):
    """What a production pull does to one concept: a new paragraph and a new generation."""
    edited = root / "features" / "tutor-init.md"
    text = edited.read_text(encoding="utf-8")
    edited.write_text(text.replace("at: 2026-08-13T10:00:00Z", "at: 2026-11-13T10:00:00Z")
                      + "\n\nA moonbeam paragraph the pull added.\n", encoding="utf-8")
    time.sleep(0.15)                                    # settled, as the warmer's next pass sees it
    return edited


def test_reads_during_preparation_answer_from_the_prepared_snapshot_and_build_nothing(tmp_path, embedder,
                                                                                       monkeypatch) -> None:
    root = _bundle(tmp_path / "kb")
    before = _prepared(root, embedder)
    edited = _pull(root)
    release = _hold_chunk_embedding(monkeypatch)        # the new chunk's embedding is still in flight
    B.warm(root)                                        # scans and indexes the pull, then waits for it
    newest = V._stores[root].index
    assert B._prepared[root] is before and newest is not before.index and newest.pending

    builds = _Builds(monkeypatch)
    rows, _total, retrieval = B.hybrid_search_page(root, QUESTION, 5)
    assert retrieval["mode"] == "hybrid" and rows[0]["path"] == "features/tutor-init.md"
    assert B.grep(root, "moonbeam") == []               # the previous snapshot: the pull is not served yet
    assert B.links(root, "features/tutor-init.md")["path"] == "features/tutor-init.md"
    assert B.list_dir(root, "features")
    assert B.health(root)["concepts"] == 3
    assert B.embedding_state(root)["ready"] is True
    meta = B.metadata_for_path(root, edited, edited.read_text(encoding="utf-8"))
    assert meta["generated_at"].startswith("2026-11-13")  # cat's metadata describes the text cat serves
    assert builds.calls == []
    assert V._stores[root].index is newest              # no read moved the builder back to the old snapshot

    release.set()
    _builder_idle(root)
    B.warm(root)                                        # the chunks are in: the pull is handed over
    after = B._prepared[root]
    assert after.snapshot is B._snapshots[root] and after.index is newest and newest.matrix is not None
    builds.calls.clear()
    assert [hit["path"] for hit in B.grep(root, "moonbeam")] == ["features/tutor-init.md"]
    rows, _total, retrieval = B.hybrid_search_page(root, "moonbeam paragraph", 5)
    assert retrieval["mode"] == "hybrid" and rows[0]["path"] == "features/tutor-init.md"
    B.links(root, "features/tutor-init.md")
    B.list_dir(root, "features", recursive=True)
    assert builds.calls == []                           # the warmer built all of it before handing it over


def test_a_pass_with_nothing_changed_keeps_the_prepared_snapshot(tmp_path, embedder, monkeypatch) -> None:
    root = _bundle(tmp_path / "kb")
    view = _prepared(root, embedder)
    builds = _Builds(monkeypatch)
    B.warm(root)
    assert B._prepared[root] is view and builds.calls == []


def test_a_change_the_warmer_does_not_prepare_in_time_is_read_as_before(tmp_path, embedder, monkeypatch) -> None:
    """PREPARE_MAX_S bounds how long reads keep the previous snapshot after the warmer found a change."""
    root = _bundle(tmp_path / "kb")
    _prepared(root, embedder)
    _pull(root)
    release = _hold_chunk_embedding(monkeypatch)
    try:
        B.warm(root)                                    # finds the change, cannot hand it over yet
        assert B.grep(root, "moonbeam") == []
        B._prepared[root].changed_at -= B.PREPARE_MAX_S + 1
        assert B.grep(root, "moonbeam")                 # past the bound: the read scans for itself
        _rows, _total, retrieval = B.hybrid_search_page(root, QUESTION, 5)
        assert retrieval["mode"] == "lexical" and "being built" in retrieval["reason"]  # as on 0.3.27
    finally:
        release.set()
    _builder_idle(root)


def test_a_pass_preparing_a_change_past_warmer_stale_s_keeps_the_prepared_snapshot(tmp_path, embedder,
                                                                                    monkeypatch) -> None:
    """While the warmer prepares a change it found, only PREPARE_MAX_S bounds the view: a pass longer
    than WARMER_STALE_S (35-90 s in production's busy hours, 2026-11-19/20) no longer expires it."""
    root = _bundle(tmp_path / "kb")
    before = _prepared(root, embedder)
    _pull(root)
    release = _hold_chunk_embedding(monkeypatch)
    try:
        B.warm(root)                                    # finds the change, cannot hand it over yet
        view = B._prepared[root]
        assert view is before and view.changed_at is not None
        view.checked_at -= B.WARMER_STALE_S + 1         # the warmer's latest look began that long ago
        view.changed_at -= B.WARMER_STALE_S + 1
        builds = _Builds(monkeypatch)
        assert B.grep(root, "moonbeam") == []           # still the prepared snapshot
        assert B.links(root, "features/tutor-init.md")["path"] == "features/tutor-init.md"
        assert B.hybrid_search_page(root, QUESTION, 5)[2]["mode"] == "hybrid"
        assert builds.calls == []
        view.changed_at -= B.PREPARE_MAX_S              # past PREPARE_MAX_S: reads move on, as before
        assert B.grep(root, "moonbeam")
    finally:
        release.set()
    _builder_idle(root)


def test_reads_never_wait_on_a_warmer_pass_that_outlives_warmer_stale_s(tmp_path, embedder, monkeypatch) -> None:
    """A read during a long pass answers from the prepared view instead of waiting on the locks the
    pass holds (the snapshot's derived-build lock while it builds the search index)."""
    root = _bundle(tmp_path / "kb")
    before = _prepared(root, embedder)
    _pull(root)
    building, finish = threading.Event(), threading.Event()
    real_init = B._SearchIndex.__init__

    def slow_init(index, snapshot):
        if threading.current_thread().name == "slow-warmer":
            building.set()
            finish.wait(10)
        real_init(index, snapshot)

    monkeypatch.setattr(B._SearchIndex, "__init__", slow_init)
    warmer = threading.Thread(target=B.warm, args=(root,), name="slow-warmer")
    warmer.start()
    try:
        assert building.wait(5)                         # the pass scanned the pull and holds the build lock
        assert B._prepared.get(root) is before and before.changed_at is not None
        before.checked_at -= B.WARMER_STALE_S + 1       # the pass began longer than WARMER_STALE_S ago
        answers: dict = {}
        reader = threading.Thread(target=lambda: answers.update(
            links=B.links(root, "features/tutor-init.md"), grep=B.grep(root, "moonbeam")))
        reader.start()
        reader.join(3)
        assert not reader.is_alive(), "a read waited on the warmer's pass"
        assert answers["links"]["path"] == "features/tutor-init.md" and answers["grep"] == []
    finally:
        finish.set()
        warmer.join(10)
    _builder_idle(root)
    B.warm(root)                                        # the chunks are in: the pull is handed over
    assert B._prepared[root].snapshot is B._snapshots[root] and B.grep(root, "moonbeam")


def test_without_a_recent_warmer_pass_a_read_scans_as_before(tmp_path, embedder) -> None:
    """A warmer that stopped looking (WARMER_STALE_S) never pins reads to an old snapshot."""
    root = _bundle(tmp_path / "kb")
    _prepared(root, embedder)
    _pull(root)                                         # no warmer pass from here on
    assert B.grep(root, "moonbeam") == []               # a recent pass: still the prepared snapshot
    B._prepared[root].checked_at -= B.WARMER_STALE_S + 1
    assert B.grep(root, "moonbeam")
    _builder_idle(root)


def test_a_warmer_that_resumes_never_hands_reads_an_older_snapshot_again(tmp_path, embedder, monkeypatch) -> None:
    """Review R1-1: once reads moved past an expired view to newer files, a resumed warmer must not
    revive it while the pull is still being prepared; reads keep the newer files."""
    root = _bundle(tmp_path / "kb")
    before = _prepared(root, embedder)
    _pull(root)
    before.checked_at -= B.WARMER_STALE_S + 1           # the warmer stalled
    assert B.grep(root, "moonbeam")                     # reads moved on to the pulled files
    release = _hold_chunk_embedding(monkeypatch)
    try:
        assert B.warm(root) is True                     # resumes: the pull's chunks are still in flight
        assert root not in B._prepared
        assert B.grep(root, "moonbeam")                 # never back to the snapshot before the pull
    finally:
        release.set()
    _builder_idle(root)
    B.warm(root)
    assert B._prepared[root].snapshot is B._snapshots[root] and B.grep(root, "moonbeam")


def test_the_previous_generation_is_released_before_the_trim(tmp_path, embedder, monkeypatch) -> None:
    """Review R1-2: the trim after a hand-over runs once nothing holds the previous snapshot."""
    import gc
    import weakref
    from types import SimpleNamespace

    root = _bundle(tmp_path / "kb")
    old = weakref.ref(_prepared(root, embedder).snapshot)
    alive_at_trim = []
    monkeypatch.setattr(B, "_malloc", SimpleNamespace(trim=lambda: alive_at_trim.append(old() is not None)))
    _pull(root)
    _builder_idle(root)
    gc.disable()                                        # freed by reference counts, as in production
    try:
        B.warm(root)                                    # scans, indexes and embeds the pull, then hands it over
        end = time.monotonic() + 5
        while B._prepared[root].snapshot is not B._snapshots[root]:
            assert time.monotonic() < end
            _builder_idle(root)
            B.warm(root)
    finally:
        gc.enable()
    assert alive_at_trim and alive_at_trim[-1] is False


def test_a_writer_mutation_is_read_at_once(tmp_path, embedder) -> None:
    """The writer drops its snapshots after each mutation (drop_snapshots): the next read rescans."""
    root = _bundle(tmp_path / "kb")
    _prepared(root, embedder)
    _pull(root)
    B.drop_snapshots()
    assert root not in B._prepared
    assert B.grep(root, "moonbeam")
    _builder_idle(root)


def test_with_the_builder_given_up_the_pull_is_handed_over_and_a_search_retries(tmp_path, embedder,
                                                                              monkeypatch) -> None:
    """While the endpoint is down the warmer hands a pull over without its vectors (searches answer
    lexically, as on 0.3.27), and a search still restarts the builder."""
    root = _bundle(tmp_path / "kb")
    _prepared(root, embedder)
    _pull(root)
    monkeypatch.setattr(V.time, "sleep", lambda _s: None)  # the builder's backoff (time.sleep for this test too)
    embedder.mode = "fail"
    B.warm(root)                                        # starts the builder (restart=False only skips a gave-up one)
    end = time.monotonic() + 5
    while not V.gave_up(root):
        assert time.monotonic() < end
        time.sleep(0.01)
    _builder_idle(root)
    B.warm(root)                                        # given up: hand the pull over without its vectors
    view = B._prepared[root]
    assert view.snapshot is B._snapshots[root] and view.index.pending
    assert B.grep(root, "moonbeam")
    embedder.mode = "ok"                                # the endpoint is back; only a read restarts a gave-up builder
    embedder.block = threading.Event()                  # ... and holds the restarted request: the answer stays lexical
    asked = len(embedder.requests)
    _rows, _total, retrieval = B.hybrid_search_page(root, QUESTION, 5)
    assert retrieval["mode"] == "lexical" and "being built" in retrieval["reason"]
    end = time.monotonic() + 5
    while len(embedder.requests) == asked:              # the search restarted the builder
        assert time.monotonic() < end
        time.sleep(0.01)
    embedder.block.set()
    end = time.monotonic() + 5
    while view.index.pending:
        assert time.monotonic() < end
        time.sleep(0.02)
    _builder_idle(root)
    B.warm(root)                                        # the restarted build finished: the matrix is built here
    assert view.index.matrix is not None
    assert B.hybrid_search_page(root, QUESTION, 5)[2]["mode"] == "hybrid"


def test_the_service_warmer_hands_a_pull_over_before_a_read_sees_it(tmp_path, embedder, monkeypatch) -> None:
    """End to end through the app: the warmer thread prepares a pull and the next /search reads it."""
    from test_smoke import AUTH, _client

    root = _bundle(tmp_path / "kb")
    client = _client(root, monkeypatch)
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 0.02, raising=False)
    with client:
        time.sleep(0.15)
        client.get("/health", headers=AUTH)
        end = time.monotonic() + 5
        while root not in B._prepared:
            assert time.monotonic() < end
            time.sleep(0.02)
        first = B._prepared[root]
        _pull(root)
        end = time.monotonic() + 5
        while B._prepared[root] is first:                # no request from here on: only the warmer looks
            assert time.monotonic() < end
            time.sleep(0.02)
        builds = _Builds(monkeypatch)
        answer = client.get("/search", params={"q": "moonbeam paragraph"}, headers=AUTH).json()
        assert answer["retrieval"]["mode"] == "hybrid" and answer["results"][0]["path"] == "features/tutor-init.md"
        assert builds.calls == []
        _builder_idle(root)


def test_prepared_ready_requires_live_view_indexes_and_matrix(tmp_path, embedder, monkeypatch) -> None:
    """prepared_ready() is False until warm() delivers a live prepared view with SearchIndex,
    LinkGraph, Listing, and (when embedding is enabled) a complete built chunk matrix."""
    root = _bundle(tmp_path / "kb")
    time.sleep(0.15)
    B.embedding_state(root)
    end = time.monotonic() + 5
    while not V._stores[root].state()["ready"]:
        assert time.monotonic() < end
        time.sleep(0.02)
    _builder_idle(root)

    # Disk/memory vectors are ready, but warm() has not handed over _prepared yet.
    assert B.embedding_state(root)["ready"] is True
    assert B.prepared_ready(root) is False

    assert B.warm(root) is False
    assert B.prepared_ready(root) is True

    # Missing any required derived index makes prepared_ready() False.
    view = B._prepared[root]
    for cls in (B._SearchIndex, B._LinkGraph, B._Listing):
        saved = view.snapshot.derived.pop(cls)
        assert B.prepared_ready(root) is False, cls.__name__
        view.snapshot.derived[cls] = saved
        assert B.prepared_ready(root) is True

    # Missing matrix or pending chunks makes prepared_ready() False.
    real_matrix = view.index.matrix
    view.index.matrix = None
    assert B.prepared_ready(root) is False
    view.index.matrix = real_matrix
    assert B.prepared_ready(root) is True

    view.index.pending[999] = "unembedded"
    assert B.prepared_ready(root) is False
    del view.index.pending[999]
    assert B.prepared_ready(root) is True

    # Expired view or drop_snapshots() clears prepared_ready().
    view.checked_at -= B.WARMER_STALE_S + 1
    assert B.prepared_ready(root) is False
    view.checked_at += B.WARMER_STALE_S + 1
    assert B.prepared_ready(root) is True

    # prepared_ready() must stay side-effect-free (never construct a new vector Store).
    V._stores.clear()
    assert B.prepared_ready(root) is True
    assert root not in V._stores

    B.drop_snapshots()
    assert B.prepared_ready(root) is False

    # Without embedding configured, prepared_ready() still tracks warm()'s derived indexes.
    for name in ("AIWIKI_EMBED_URL", "AIWIKI_EMBED_MODEL", "AIWIKI_EMBED_KEY"):
        monkeypatch.delenv(name, raising=False)
    assert B.prepared_ready(root) is False
    assert B.warm(root) is False
    assert B.prepared_ready(root) is True


def test_warm_handover_stamps_completion_time_not_pass_entry_time(tmp_path, embedder, monkeypatch) -> None:
    """2026-12-13: a cold-start or busy-host warm() pass longer than WARMER_STALE_S (30s) must
    not hand over an already-expired _Prepared view whose checked_at was captured at pass entry."""
    root = _bundle(tmp_path / "kb")
    time.sleep(0.15)
    B.embedding_state(root)
    end = time.monotonic() + 5
    while not V._stores[root].state()["ready"]:
        assert time.monotonic() < end
        time.sleep(0.02)
    _builder_idle(root)

    clock = [1000.0]
    monkeypatch.setattr(B.time, "monotonic", lambda: clock[0])
    real_init = B._SearchIndex.__init__

    def slow_search_index(index, snapshot):
        clock[0] += B.WARMER_STALE_S + 5.0  # pass outlives WARMER_STALE_S (e.g. 35s cold build)
        real_init(index, snapshot)

    monkeypatch.setattr(B._SearchIndex, "__init__", slow_search_index)

    assert B.warm(root) is False
    assert B._ready_view(root) is not None
    assert B.prepared_ready(root) is True

    builds = _Builds(monkeypatch)
    rows, _total, retrieval = B.hybrid_search_page(root, QUESTION, 5)
    assert retrieval["mode"] == "hybrid" and rows[0]["path"] == "features/tutor-init.md"
    assert builds.calls == []


def test_warm_registers_vector_store_before_building_derived_indexes(tmp_path, embedder, monkeypatch) -> None:
    """warm() loads/ensures the vector store before building _SearchIndex so disk cache loading
    avoids GIL contention with /health and missing chunks embed concurrently with CPU indexing."""
    root = _bundle(tmp_path / "kb")
    time.sleep(0.15)
    order: list[str] = []
    real_ensure = V.Store.ensure
    real_init = B._SearchIndex.__init__

    def spy_ensure(store, *args, **kwargs):
        order.append("ensure")
        return real_ensure(store, *args, **kwargs)

    def spy_init(index, snapshot):
        order.append("SearchIndex")
        real_init(index, snapshot)

    monkeypatch.setattr(V.Store, "ensure", spy_ensure)
    monkeypatch.setattr(B._SearchIndex, "__init__", spy_init)

    B.warm(root)
    _builder_idle(root)
    assert order[:2] == ["ensure", "SearchIndex"]


def test_health_gates_readiness_on_prepared_view_and_warms_default_bundle_immediately(
    tmp_path, embedder, monkeypatch
) -> None:
    """2026-12-13: on mirror restart with warm disk embed cache, lifespan starts warming the
    default bundle immediately (without waiting EMBED_WARM_S or a first request), /health keeps
    search_ready=False and embedding.ready=False until _prepared is delivered, and the first
    post-ready /search executes with zero cold builds."""
    from test_smoke import AUTH, _client

    root = _bundle(tmp_path / "kb")
    time.sleep(0.15)
    # Populate disk embed cache, then simulate a fresh mirror process restart.
    B.embedding_state(root)
    end = time.monotonic() + 5
    while not V._stores[root].state()["ready"]:
        assert time.monotonic() < end
        time.sleep(0.02)
    _builder_idle(root)
    V._stores.clear()
    B.drop_snapshots()

    indexing_started = threading.Event()
    release_indexing = threading.Event()
    real_init = B._SearchIndex.__init__

    def gated_init(index, snapshot):
        if threading.current_thread().name == "embedding-warmer":
            indexing_started.set()
            release_indexing.wait(10)
        real_init(index, snapshot)

    monkeypatch.setattr(B._SearchIndex, "__init__", gated_init)
    client = _client(root, monkeypatch)
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 60.0, raising=False)
    monkeypatch.setattr(appmod, "PREPARE_POLL_S", 0.02, raising=False)

    try:
        with client:
            # Warmer started immediately at boot without any request and despite EMBED_WARM_S=60s.
            assert indexing_started.wait(3.0), "warmer did not start immediately on lifespan startup"

            # Disk cache already has all vectors, yet /health must NOT report ready before _prepared.
            h_cold = client.get("/health", headers=AUTH).json()
            assert h_cold["search_ready"] is False
            assert h_cold["embedding"]["chunks"] == 3 and h_cold["embedding"]["embedded"] == 3
            assert h_cold["embedding"]["prepared"] is False
            assert h_cold["embedding"]["ready"] is False

            release_indexing.set()
            end = time.monotonic() + 5
            while True:
                h_warm = client.get("/health", headers=AUTH).json()
                if h_warm.get("search_ready") and h_warm["embedding"]["ready"]:
                    break
                assert time.monotonic() < end, h_warm
                time.sleep(0.02)

            assert h_warm["search_ready"] is True
            assert h_warm["embedding"]["prepared"] is True
            assert h_warm["embedding"]["ready"] is True

            builds = _Builds(monkeypatch)
            answer = client.get("/search", params={"q": QUESTION}, headers=AUTH).json()
            assert answer["retrieval"]["mode"] == "hybrid"
            assert answer["results"][0]["path"] == "features/tutor-init.md"
            assert builds.calls == []
            _builder_idle(root)
        assert appmod._WARMER_ACTIVE is False and appmod._WARMER_WAKE is None
    finally:
        release_indexing.set()


def test_startup_warmer_only_seeds_default_bundle_and_wakes_for_explicit_non_default(
    tmp_path, embedder, monkeypatch
) -> None:
    """In multi-bundle mode, startup warms only the default bundle (never non-default bundles like
    solvely-wiki-shadow), and an explicit /health for a non-default bundle wakes the warmer promptly."""
    import importlib

    from fastapi.testclient import TestClient
    from test_smoke import AUTH

    bundles = tmp_path / "bundles"
    prod = _bundle(bundles / "prod")
    shadow = _bundle(bundles / "shadow")
    time.sleep(0.15)

    monkeypatch.setenv("AIWIKI_BUNDLES", str(bundles))
    monkeypatch.delenv("AIWIKI_BUNDLE", raising=False)
    monkeypatch.setenv("AIWIKI_DEFAULT_BUNDLE", "prod")
    monkeypatch.setenv("AIWIKI_TOKEN", "testtok")
    monkeypatch.setenv("AIWIKI_CURATE", "off")
    from aiwiki.service import app as appmod

    importlib.reload(appmod)
    monkeypatch.setattr(appmod, "EMBED_WARM_S", 60.0, raising=False)
    monkeypatch.setattr(appmod, "PREPARE_POLL_S", 0.02, raising=False)

    with TestClient(appmod.app) as client:
        end = time.monotonic() + 5
        while not B.prepared_ready(prod):
            assert time.monotonic() < end
            time.sleep(0.02)
        assert B.prepared_ready(shadow) is False
        assert shadow not in V._stores
        assert shadow not in B._prepared

        # Querying /health for the non-default bundle wakes the warmer immediately (despite 60s interval).
        h_shadow = client.get("/health", params={"bundle": "shadow"}, headers=AUTH).json()
        assert h_shadow["bundle"] == "shadow"
        end = time.monotonic() + 5
        while not client.get("/health", params={"bundle": "shadow"}, headers=AUTH).json().get("search_ready"):
            assert time.monotonic() < end
            time.sleep(0.02)
        assert B.prepared_ready(shadow) is True
        _builder_idle(prod)
        _builder_idle(shadow)


def test_startup_warmer_retries_unsettled_default_bundle_without_dropping_seed(
    tmp_path, embedder, monkeypatch
) -> None:
    """If the default bundle's files are still within the racy mtime window on pass 1, the warmer
    keeps the seed and prepares it once settled without waiting for EMBED_WARM_S or any request."""
    from test_smoke import AUTH, _client

    root = _bundle(tmp_path / "kb")  # intentionally NO sleep(0.15): unsettled on pass 1
    client = _client(root, monkeypatch)
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 60.0, raising=False)
    monkeypatch.setattr(appmod, "PREPARE_POLL_S", 0.02, raising=False)

    with client:
        end = time.monotonic() + 5
        while not B.prepared_ready(root):
            assert time.monotonic() < end
            time.sleep(0.02)
        h = client.get("/health", headers=AUTH).json()
        assert h["search_ready"] is True and h["embedding"]["ready"] is True
        _builder_idle(root)


def test_startup_warmer_retries_promptly_after_read_busy_and_handles_empty_bundle(
    tmp_path, embedder, monkeypatch
) -> None:
    """Transient worker.ReadBusy on startup triggers prompt retry (PREPARE_POLL_S, not EMBED_WARM_S),
    and an empty v0.2 bundle reports search_ready=True, embedding.prepared=True, embedding.ready=False."""
    from contextlib import contextmanager

    from test_smoke import AUTH, _client

    from aiwiki.service import worker as workermod

    empty = tmp_path / "empty-kb"
    empty.mkdir()
    (empty / "index.md").write_text('---\nokf_version: "0.2"\n---\n\n# Empty\n', encoding="utf-8")
    time.sleep(0.15)

    real_read = workermod.serialized_read
    busy_once = [True]

    @contextmanager
    def busy_first():
        if threading.current_thread().name == "embedding-warmer" and busy_once[0]:
            busy_once[0] = False
            raise workermod.ReadBusy()
        with real_read():
            yield

    monkeypatch.setattr(workermod, "serialized_read", busy_first)
    client = _client(empty, monkeypatch)
    from aiwiki.service import app as appmod

    monkeypatch.setattr(appmod, "EMBED_WARM_S", 60.0, raising=False)
    monkeypatch.setattr(appmod, "PREPARE_POLL_S", 0.02, raising=False)

    with client:
        end = time.monotonic() + 5
        while not B.prepared_ready(empty):
            assert time.monotonic() < end
            time.sleep(0.02)
        assert busy_once[0] is False
        h = client.get("/health", headers=AUTH).json()
        assert h["concepts"] == 0
        assert h["search_ready"] is True
        assert h["embedding"]["prepared"] is True
        assert h["embedding"]["ready"] is False
