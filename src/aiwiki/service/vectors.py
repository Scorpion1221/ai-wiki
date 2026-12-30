"""Semantic recall for search: concept chunks embedded by an OpenAI-compatible endpoint.

Search stays lexical first. With ``AIWIKI_EMBED_URL``, ``AIWIKI_EMBED_MODEL`` and a key
(``AIWIKI_EMBED_KEY``) set, every concept is cut into chunks, each chunk is embedded once and
cached on disk by the sha256 of its exact input, and a query is embedded per request; a concept
scores by its best chunk. ``fuse`` merges that list with the lexical one (reciprocal rank fusion),
so a question asked in one language finds a concept written in another, while an exact
identity-field phrase keeps the first places. Nothing here ever blocks or fails a search: chunk vectors are built by a
background thread, and a query whose embedding is missing, slow or malformed is answered by the
lexical ranking alone, with the reason.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import struct
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from array import array
from collections import Counter, OrderedDict
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from aiwiki.service import malloc as _malloc

CHUNK_CHARS, CHUNK_OVERLAP = 1800, 200
RRF_K = 60
RRF_INACTIVE_CAP = 0.65  # deprecated (0.20), stale (0.60), draft (0.65) keep full demotion
RRF_ACTIVE_DAMP = 0.10  # active stable multipliers (> 0.65) damped onto the flat RRF_K=60 scale (~±2-3%)
SERIES_CROWD_FACTOR = 0.80  # per-occurrence multiplier on 2nd+ siblings of a dated series (non-dated queries)
SERIES_CROWD_FLOOR = 0.72  # strictly above RRF_INACTIVE_CAP so active siblings stay above draft/stale/deprecated
CANDIDATES = 100  # each list contributes its top 100 to the fusion
BATCH = 16  # chunks per embedding request while building
PAUSE_S = 30  # after a failed query embedding, searches stay lexical this long instead of each waiting
QUERY_CACHE = 2048  # query vectors kept per store, most recently used first (~6 MiB at 768 dims)
QUERY_KEY_MAX = 1000  # characters: a longer query is embedded but not kept (agents' queries are a few words)
_CJK = re.compile(r"[一-鿿]")
_TICKET_ID_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{2,8}-\d{2,6}(?![A-Za-z0-9])")
_NUMERIC_ID_RE = re.compile(
    r"(?<![A-Za-z0-9.-])(?!19\d{2}(?![A-Za-z0-9])|20\d{2}(?![A-Za-z0-9]))\d{4,}(?![A-Za-z0-9-])"
)
_SNAKE_ID_RE = re.compile(r"[A-Za-z0-9]+_[A-Za-z0-9_]+")
_CAMEL_LOWER_ID_RE = re.compile(r"(?<![A-Za-z0-9])[a-z][a-z0-9]+[A-Z][A-Za-z0-9]*(?![A-Za-z0-9])")
_FOOTNOTE_DEF = re.compile(r"(?m)^\[\^[^\]]+\]:.*$")
_FRONTMATTER = re.compile(r"^---\n.*?\n---\n?", re.S)
_SERIES_DATE_RE = re.compile(
    r"^(.+?)-(20\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01]))"
    r"(?:-to-((?:(?:20\d{2}-)?(?:0[1-9]|1[0-2])-)?(?:0[1-9]|[12]\d|3[01]))|-(?:[01]\d|2[0-3])[0-5]\d)?"
    r"(?:-([a-z]{2,6}-\d{1,6}))?"
    r"(-cohort)?"
    r"(?:-([a-z]{2,6}-\d{1,6}))?$"
)
_PRE_DATE_TICKET_RE = re.compile(r"-([a-z]{2,5}-\d{4,6})$")
_PRODUCTION_PATROL_RE = re.compile(r"(?:^|-)production-patrol(?:$|-)")
_READOUT_POST_DUR_RE = re.compile(
    r"^(.+-(?:readout|production-patrol)|readout|production-patrol)"
    r"-(?:\d+[hd]|day(\d+)-day(\d+)|day\d+|first-day)$"
)
_READOUT_PRE_DUR_RE = re.compile(
    r"-(?:(\d+[hd])|day(\d+)-day(\d+)|day\d+|first-day)"
    r"(?=-(?:readout|production-patrol)(?:$|-))"
)
_READOUT_TRAILING_INT_RE = re.compile(r"(?:^|-)\d+$")
_READOUT_TRAILING_RANGE_RE = re.compile(r"(?:^|-)(?:(?:\d+[hd]?|day\d+|first-day)-to|day\d+|first-day)$")
_QUERY_DATE_RE = re.compile(
    r"(?:"
    r"(?<![0-9])20\d{2}[-/.](?:1[0-2]|0?[1-9])(?:[-/.](?:3[01]|[12]\d|0?[1-9]))?(?![0-9])"
    r"|(?<![0-9])20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?![0-9])"
    r"|(?<![A-Za-z0-9-])(?:0[1-9]|1[0-2])[-/](?:0[1-9]|[12]\d|3[01])(?![A-Za-z0-9-])"
    r"|(?<![0-9])20\d{2}\s*年"
    r"|(?<![0-9])(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:3[01]|[12]\d|0?[1-9])\s*[日号]?)?"
    r")",
    re.IGNORECASE,
)
_NORM_SEP_RE = re.compile(r"[^a-z0-9一-鿿]+")
_NORM_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[一-鿿])|(?<=[一-鿿])(?=[a-z0-9])")
try:
    _dot = math.sumprod  # unit-normalising a vector
except AttributeError:  # 3.11
    import operator

    def _dot(a, b):
        return sum(map(operator.mul, a, b))


@dataclass(frozen=True)
class Settings:
    url: str
    model: str
    key: str = field(repr=False)  # never in a log line or a traceback's repr
    dims: int = 768
    timeout: float = 3.0
    cache_dir: Path = Path("/tmp/ai-wiki-embeddings")

    @property
    def tag(self) -> str:
        """Names the cache: a change of model or dimension never reuses another's vectors."""
        return re.sub(r"[^A-Za-z0-9._-]+", "_", f"{self.model}-{self.dims}")


def settings(environ=os.environ) -> Settings | None:
    """The embedding endpoint from the environment, else None (search stays lexical)."""
    url, model, key = (environ.get(name, "").strip() for name in ("AIWIKI_EMBED_URL", "AIWIKI_EMBED_MODEL",
                                                                   "AIWIKI_EMBED_KEY"))
    if not (url and model and key):
        return None
    try:
        dims = int(environ.get("AIWIKI_EMBED_DIMS", "768"))
        timeout = float(environ.get("AIWIKI_EMBED_TIMEOUT_S", "3"))
    except ValueError:
        return None  # a malformed setting keeps search lexical rather than failing every request
    if dims <= 0 or not (0 < timeout <= 60):
        return None
    cache = Path(environ.get("AIWIKI_EMBED_CACHE", "/tmp/ai-wiki-embeddings")).expanduser()
    return Settings(url.rstrip("/"), model, key, dims, timeout, cache)


def chunks(title: str, description: str, body: str) -> list[str]:
    """A concept's embedding inputs: paragraph-packed chunks of at most CHUNK_CHARS, the first
    starting with the description; footnote definitions (provenance, not content) are dropped."""
    text = _FOOTNOTE_DEF.sub("", _FRONTMATTER.sub("", body))
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, cur = [], (description or "").strip()
    for para in paras:
        while len(para) > CHUNK_CHARS:
            if cur:
                out.append(cur)
                cur = ""
            out.append(para[:CHUNK_CHARS])
            para = para[CHUNK_CHARS - CHUNK_OVERLAP:]
        if cur and len(cur) + len(para) + 2 > CHUNK_CHARS:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    head = f"title: {title or 'none'} | text: "
    return [head + c for c in (out or [title or "none"])]


def query_input(query: str) -> str:
    return f"task: search result | query: {' '.join(query.split())}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _same_input(a: object, b: object) -> bool:
    return a is b or (type(a) is type(b) and a == b)


def _unit(vec) -> array | None:
    """A unit-length float32 copy of ``vec`` (2,656 chunks x 768 take 7.8 MiB, not the 62 of floats)."""
    try:
        values = [float(x) for x in vec]
    except (TypeError, ValueError):
        return None
    norm = math.sqrt(_dot(values, values)) if values else 0.0
    if not norm or not math.isfinite(norm):
        return None
    return array("f", (x / norm for x in values))


class EmbedError(Exception):
    """The endpoint failed, timed out or answered something that is not the vectors asked for."""


def _post(config: Settings, inputs: list[str], timeout: float) -> list[array]:
    body = json.dumps({"model": config.model, "input": inputs, "dimensions": config.dims}).encode()
    req = urllib.request.Request(f"{config.url}/v1/embeddings", data=body, method="POST", headers={
        "Authorization": f"Bearer {config.key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        answer = json.loads(response.read())
    rows = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise EmbedError("the embedding endpoint answered no data list")
    order = [row.get("index") for row in rows]
    if sorted(i for i in order if type(i) is int) != list(range(len(inputs))):  # each input exactly once
        raise EmbedError("the embedding endpoint answered vectors without a usable index")
    vectors = [_unit(row.get("embedding")) for row in sorted(rows, key=lambda row: row["index"])]
    if len(vectors) != len(inputs) or any(v is None or len(v) != config.dims for v in vectors):
        raise EmbedError(f"the embedding endpoint answered {len(vectors)} vectors for {len(inputs)} inputs")
    return vectors


def embed(config: Settings, inputs: list[str], timeout: float) -> list[array]:
    """Unit vectors for ``inputs`` from the endpoint, in order, within ``timeout`` seconds in all
    (DNS, connection and a slowly trickling answer included); any failure or malformed answer
    raises EmbedError, never anything else. A request that outlives the deadline finishes on its
    own daemon thread and is discarded."""
    result: dict = {}

    def call():
        try:
            result["vectors"] = _post(config, inputs, timeout)
        except BaseException as exc:  # noqa: BLE001 - every failure is the caller's EmbedError
            result["error"] = exc

    worker = threading.Thread(target=call, name="embedding-request", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise EmbedError(f"no answer within {timeout:g}s")
    if "error" in result:
        exc = result["error"]
        raise EmbedError(_why(exc)) from (exc if isinstance(exc, Exception) else None)
    return result["vectors"]


@dataclass
class _Index:
    """Chunk vectors of one snapshot's concepts, filled by the builder thread."""
    owners: list[str] = field(default_factory=list)  # the concept path of each chunk
    shas: list[str] = field(default_factory=list)  # sha256 of each chunk's embedding input
    pending: dict[int, str] = field(default_factory=dict)  # chunk position -> input, until embedded
    vectors: dict[int, array] = field(default_factory=dict)  # chunk position -> unit vector
    error: str | None = None
    matrix: np.ndarray | None = None  # all chunk vectors as one float32 matrix, once complete
    owner_ids: np.ndarray | None = None  # each row's concept, as a position in ``concepts``
    concepts: list[str] = field(default_factory=list)
    matrix_lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def ready_matrix(self) -> np.ndarray:
        """The chunk vectors as one matrix (built once per complete index, by the first request
        while concurrent ones wait for it): a query is then one matrix product, ~2 ms over
        2,656 x 768 instead of ~400 ms of Python dot products on the mirror's CPU."""
        if self.matrix is None:
            with self.matrix_lock:
                if self.matrix is None:
                    self.concepts = list(dict.fromkeys(self.owners))
                    position = {path: i for i, path in enumerate(self.concepts)}
                    self.owner_ids = np.fromiter((position[p] for p in self.owners), dtype=np.int64,
                                                 count=len(self.owners))
                    self.matrix = np.stack([np.frombuffer(self.vectors[i], dtype=np.float32)
                                            for i in range(len(self.owners))])
                    _malloc.trim()  # the previous index, its matrix and snapshot, freed when this index replaced them
        return self.matrix


_BIN_MAGIC = b"AWVEC001"
_BIN_HEADER = struct.Struct("<8sI")
_BIN_SHA_BYTES = 32
_BIN_LOAD_CHUNK_RECS = 4096
_BIN_NORM_MIN = 0.99
_BIN_NORM_MAX = 1.01


def _encode_bin_record(sha: str, vec: array, dims: int) -> bytes | None:
    if (
        not isinstance(sha, str)
        or len(sha) != _BIN_SHA_BYTES * 2
        or not isinstance(vec, array)
        or vec.typecode != "f"
        or len(vec) != dims
    ):
        return None
    try:
        digest = bytes.fromhex(sha)
    except ValueError:
        return None
    if len(digest) != _BIN_SHA_BYTES:
        return None
    if sys.byteorder == "little":
        raw_vec = vec.tobytes()
    else:
        raw_vec = np.frombuffer(vec, dtype=np.float32).astype("<f4").tobytes()
    if len(raw_vec) != dims * 4:
        return None
    return digest + raw_vec


class Store:
    """The vector side of one bundle path: a disk cache shared by every snapshot, and the index of
    the newest snapshot it was asked about. Thread-safe; one builder at a time, always working on
    the newest index, so a pull during a build never embeds a chunk twice.

    The cache file uses a fixed-width binary format (``.vec``) holding exactly the current index's
    vectors once a build completes (rewritten atomically, so it never grows with history); legacy
    ``.jsonl`` caches are migrated transparently on startup without deleting the ``.jsonl`` file so
    rollbacks remain safe. An unwritable cache directory only means the vectors live in memory until
    the next restart."""

    def __init__(self, config: Settings, bundle: Path):
        self.config = config
        stem = f"{_sha(str(bundle.resolve()))[:12]}-{config.tag}"
        self.path = config.cache_dir / f"{stem}.vec"
        self.legacy_path = config.cache_dir / f"{stem}.jsonl"
        self.lock = threading.Lock()
        self._ensure_lock = threading.Lock()  # serializes ensure() slow-path builds; order: _ensure_lock -> lock
        self._query_lock = threading.Lock()  # guards self.queries only; disjoint from self.lock
        self.cache: dict[str, array] = {}
        self.index: _Index | None = None
        self.key: object = None  # the snapshot the index belongs to
        self._concept_shas: dict[str, tuple[object, object, object, tuple[str, ...]]] = {}
        self.building = False
        self.disk_error: str | None = None
        self.paused_until = 0.0  # monotonic time until which query embedding is skipped
        self.paused_why = ""
        self.gave_up = False  # the builder stopped after repeated endpoint failures; a search restarts it
        # A query's vector depends only on the query and the model, so a repeated query (agents rerun their searches)
        # skips the endpoint, and stays hybrid while it is slow or failing (2026-11-05: 37% of query embeddings timed
        # out for ten hours). Memory only: a restart forgets it.
        self.queries: OrderedDict[str, array] = OrderedDict()
        self._load()

    def _load_bin(self) -> bool:
        dims = self.config.dims
        rec_size = _BIN_SHA_BYTES + dims * 4
        dt = np.dtype([("sha", f"V{_BIN_SHA_BYTES}"), ("vec", "<f4", (dims,))])
        chunk_bytes = rec_size * _BIN_LOAD_CHUNK_RECS
        try:
            with open(self.path, "rb") as f:
                hdr = f.read(_BIN_HEADER.size)
                if len(hdr) != _BIN_HEADER.size:
                    return False
                magic, file_dims = _BIN_HEADER.unpack(hdr)
                if magic != _BIN_MAGIC or file_dims != dims:
                    return False
                while True:
                    buf = f.read(chunk_bytes)
                    if not buf:
                        break
                    n_recs = len(buf) // rec_size
                    if n_recs == 0:
                        break  # torn trailing bytes (< 1 full record)
                    usable = memoryview(buf)[: n_recs * rec_size]
                    recs = np.frombuffer(usable, dtype=dt, count=n_recs)
                    vecs = recs["vec"]
                    finite = np.isfinite(vecs).all(axis=1)
                    with np.errstate(over="ignore", invalid="ignore"):
                        norms = np.linalg.norm(vecs, axis=1)
                    valid = finite & (norms > _BIN_NORM_MIN) & (norms < _BIN_NORM_MAX)
                    native_vecs = (
                        np.ascontiguousarray(vecs, dtype=np.float32) if sys.byteorder != "little" else vecs
                    )
                    shas = recs["sha"]
                    for i in np.flatnonzero(valid):
                        idx = int(i)
                        arr = array("f")
                        arr.frombytes(native_vecs[idx].tobytes())
                        self.cache[bytes(shas[idx]).hex()] = arr
                    if len(buf) < chunk_bytes:
                        break
        except OSError:
            return False
        return True

    def _load_jsonl(self) -> bool:
        dims = self.config.dims
        try:
            with open(self.legacy_path, "rb") as f:
                for raw_line in f:
                    if not raw_line.endswith(b"\n"):
                        continue  # a torn last line after a crash is dropped
                    try:
                        row = json.loads(raw_line)
                        sha = row["s"]
                        raw_v = row["v"]
                    except (ValueError, KeyError, TypeError):
                        continue
                    if not isinstance(sha, str) or not isinstance(raw_v, list) or len(raw_v) != dims:
                        continue
                    try:
                        arr = np.asarray(raw_v, dtype=np.float64)
                    except (TypeError, ValueError):
                        continue
                    if arr.ndim != 1 or arr.shape[0] != dims or not np.isfinite(arr).all():
                        continue
                    norm = float(np.linalg.norm(arr))
                    if not norm or not math.isfinite(norm):
                        continue
                    unit = array("f")
                    unit.frombytes((arr / norm).astype(np.float32).tobytes())
                    self.cache[sha] = unit
        except OSError:
            return False
        return True

    def _write_bin_atomic(self, items: dict[str, array]) -> None:
        dims = self.config.dims
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                f.write(_BIN_HEADER.pack(_BIN_MAGIC, dims))
                for sha, vec in items.items():
                    rec = _encode_bin_record(sha, vec, dims)
                    if rec is not None:
                        f.write(rec)
            os.replace(tmp, self.path)
            self.disk_error = None
        except OSError as exc:
            self.disk_error = _why(exc)
            with suppress(OSError):
                tmp.unlink(missing_ok=True)

    def _load(self) -> None:
        vec_stat = None
        legacy_stat = None
        with suppress(OSError):
            vec_stat = self.path.stat()
        with suppress(OSError):
            legacy_stat = self.legacy_path.stat()

        vec_ok = self._load_bin() if vec_stat is not None else False
        need_legacy = legacy_stat is not None and (
            not vec_ok or vec_stat is None or legacy_stat.st_mtime_ns > vec_stat.st_mtime_ns
        )
        if need_legacy:
            self._load_jsonl()
            if self.cache:
                self._write_bin_atomic(self.cache)

    def _append(self, rows: list[tuple[str, array]]) -> None:
        if not rows:
            return
        dims = self.config.dims
        rec_size = _BIN_SHA_BYTES + dims * 4
        payload = bytearray()
        for sha, vec in rows:
            rec = _encode_bin_record(sha, vec, dims)
            if rec is not None:
                payload.extend(rec)
        if not payload:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            need_init = True
            if self.path.is_file():
                with open(self.path, "r+b") as f:
                    hdr = f.read(_BIN_HEADER.size)
                    if len(hdr) == _BIN_HEADER.size:
                        magic, file_dims = _BIN_HEADER.unpack(hdr)
                        if magic == _BIN_MAGIC and file_dims == dims:
                            f.seek(0, os.SEEK_END)
                            size = f.tell()
                            if size >= _BIN_HEADER.size:
                                rem = (size - _BIN_HEADER.size) % rec_size
                                if rem:
                                    f.truncate(size - rem)
                                    f.seek(0, os.SEEK_END)
                                f.write(payload)
                                need_init = False
            if need_init:
                with self.lock:
                    snapshot_cache = dict(self.cache)
                for sha, vec in rows:
                    snapshot_cache[sha] = vec
                self._write_bin_atomic(snapshot_cache)
            else:
                self.disk_error = None
        except OSError as exc:
            self.disk_error = _why(exc)

    def _compact(self, index: _Index) -> None:
        """Keep only ``index``'s vectors, on disk and in memory: chunks a pull replaced are dropped."""
        with self.lock:
            if self.index is not index:
                return
            keep = {sha: self.cache[sha] for sha in index.shas if sha in self.cache}
            self.cache = keep
        self._write_bin_atomic(keep)

    @staticmethod
    def _build_index(
        concepts: list[tuple[str, str, str, str]],
        prev_shas: dict[str, tuple[object, object, object, tuple[str, ...]]],
        cache_snap: dict[str, array],
    ) -> tuple[_Index, dict[str, tuple[object, object, object, tuple[str, ...]]]]:
        """Assemble an ``_Index`` from ``concepts`` against ``cache_snap``, reusing cached chunk
        SHAs for unchanged concepts whose chunks are already present in ``cache_snap``."""
        index = _Index()
        owners = index.owners
        shas_out = index.shas
        vectors_out = index.vectors
        pending_out = index.pending
        new_concept_shas: dict[str, tuple[object, object, object, tuple[str, ...]]] = {}
        cache_get = cache_snap.get
        for path, title, description, body in concepts:
            prev = prev_shas.get(path)
            if (
                prev is not None
                and _same_input(prev[0], title)
                and _same_input(prev[1], description)
                and _same_input(prev[2], body)
                and all(sha in cache_snap for sha in prev[3])
            ):
                shas = prev[3]
                base = len(owners)
                owners.extend([path] * len(shas))
                shas_out.extend(shas)
                for offset, sha in enumerate(shas):
                    vectors_out[base + offset] = cache_snap[sha]
            else:
                texts = chunks(title, description, body)
                shas = tuple(_sha(text) for text in texts)
                base = len(owners)
                owners.extend([path] * len(shas))
                shas_out.extend(shas)
                for offset, (text, sha) in enumerate(zip(texts, shas, strict=True)):
                    vec = cache_get(sha)
                    if vec is not None:
                        vectors_out[base + offset] = vec
                    else:
                        pending_out[base + offset] = text
            new_concept_shas[path] = (title, description, body, shas)
        return index, new_concept_shas

    def ensure(self, key: object, concepts, restart: bool = True) -> _Index:
        """The index for snapshot ``key`` (its (path, title, description, body) concepts), starting
        the builder for whatever the cache lacks, unless it gave up and ``restart`` is false (decided
        under the lock, so a builder giving up meanwhile stays given up). Never waits for an embedding.

        Chunking, SHA-256 hashing and ``_Index`` assembly run outside ``self.lock`` (serialized by
        ``self._ensure_lock``) and reuse cached chunk SHAs for unchanged concepts, so pulls never
        stall concurrent ``_build``/``_compact``/``retry`` operations or ``rank``."""
        with self.lock:
            if self.key is key:
                index = self.index
                assert index is not None
                if index.pending and not self.building and (restart or not self.gave_up):
                    self._start()
                return index

        with self._ensure_lock:
            with self.lock:
                if self.key is key:
                    index = self.index
                    assert index is not None
                    if index.pending and not self.building and (restart or not self.gave_up):
                        self._start()
                    return index
                cache_ref = self.cache
                cache_snap = cache_ref.copy()
                prev_shas = self._concept_shas

            concepts_list = list(concepts)
            for _attempt in range(2):
                index, new_concept_shas = self._build_index(concepts_list, prev_shas, cache_snap)
                with self.lock:
                    if self.cache is cache_ref:
                        for i in [i for i in index.pending if index.shas[i] in self.cache]:
                            index.vectors[i] = self.cache[index.shas[i]]
                            del index.pending[i]
                        self.index, self.key = index, key
                        self._concept_shas = new_concept_shas
                        if index.pending and not self.building and (restart or not self.gave_up):
                            self._start()
                        return index
                    # _compact() swapped self.cache mid-build: refresh snapshot and retry lock-free.
                    cache_ref = self.cache
                    cache_snap = cache_ref.copy()
                    prev_shas = new_concept_shas

            # Defensive fallback if self.cache was swapped again during retry (unreachable under single _compact).
            with self.lock:
                index, new_concept_shas = self._build_index(concepts_list, prev_shas, self.cache)
                self.index, self.key = index, key
                self._concept_shas = new_concept_shas
                if index.pending and not self.building and (restart or not self.gave_up):
                    self._start()
                return index

    def retry(self) -> None:
        """Restart a builder that gave up on a failing endpoint, on the newest index: what ``ensure``
        does for a search that reads the warmer's prepared index instead of asking for one."""
        with self.lock:
            if self.gave_up and not self.building and self.index is not None and self.index.pending:
                self._start()

    def _start(self) -> None:
        """Start the builder thread (the caller holds ``self.lock``)."""
        self.building, self.gave_up = True, False
        threading.Thread(target=self._build, name="embedding-builder", daemon=True).start()

    def _next_batch(self) -> tuple[_Index, list[int], list[str]] | None:
        """Up to BATCH chunks the newest index still lacks; ones the cache already holds (embedded
        for an older index) are filled in without a request."""
        with self.lock:
            index = self.index
            if index is None:
                return None
            for i in [i for i in index.pending if index.shas[i] in self.cache]:
                index.vectors[i] = self.cache[index.shas[i]]
                del index.pending[i]
            part = list(index.pending)[:BATCH]
            return (index, part, [index.pending[i] for i in part]) if part else None

    def _build(self) -> None:
        failures = 0
        done_for = None
        try:
            while True:
                batch = self._next_batch()
                if batch is None:
                    with self.lock:
                        done_for = self.index
                    break
                index, part, texts = batch
                try:
                    vectors = embed(self.config, texts, timeout=max(30.0, self.config.timeout))
                except EmbedError as exc:
                    index.error = str(exc)
                    failures += 1
                    if failures >= 5:
                        self.gave_up = True
                        return  # the next search, or a restart, tries again
                    time.sleep(min(60, 2 ** failures))
                    continue
                failures = 0
                rows = [(index.shas[i], vec) for i, vec in zip(part, vectors, strict=True)]
                self._append(rows)
                with self.lock:
                    for i, vec in zip(part, vectors, strict=True):
                        sha = index.shas[i]
                        self.cache[sha] = vec
                        if i in index.pending:
                            index.vectors[i] = vec  # before leaving pending: rank reads vectors once pending is empty
                            del index.pending[i]
                index.error = None
        finally:
            with self.lock:
                self.building = False
            if done_for is not None and not done_for.pending:
                self._compact(done_for)

    def state(self, index: _Index | None = None) -> dict:
        """``index``'s embedding state (default: the newest index's), with the store's errors."""
        index = self.index if index is None else index
        total = len(index.owners) if index else 0
        done = len(index.vectors) if index else 0
        error = (index.error if index else None) or self.disk_error
        return {"enabled": True, "model": self.config.model, "dims": self.config.dims,
                "chunks": total, "embedded": done, "ready": bool(total) and done == total,
                **({"error": error} if error else {})}

    def rank(self, index: _Index, query: str) -> tuple[list[str], str | None]:
        """Concept paths by their best chunk's cosine to ``query`` (top CANDIDATES), or ([], why)."""
        if not index.owners or index.pending:
            return [], f"chunk vectors are being built ({len(index.vectors)}/{len(index.owners)})"
        text = query_input(query)
        with self._query_lock:
            qv = self.queries.get(text)
            if qv is not None:
                self.queries.move_to_end(text)
        if qv is None:
            left = self.paused_until - time.monotonic()
            if left > 0:
                return [], f"query embedding paused for {left:.0f}s after: {self.paused_why}"
            try:
                (qv,) = embed(self.config, [text], timeout=self.config.timeout)
            except EmbedError as exc:
                self.paused_why, self.paused_until = str(exc), time.monotonic() + PAUSE_S
                return [], f"query embedding failed: {exc}"
            if len(text) <= QUERY_KEY_MAX:
                with self._query_lock:
                    self.queries[text] = qv
                    self.queries.move_to_end(text)
                    while len(self.queries) > QUERY_CACHE:
                        self.queries.popitem(last=False)
        sims = index.ready_matrix() @ np.frombuffer(qv, dtype=np.float32)
        best = np.full(len(index.concepts), -2.0, dtype=np.float32)
        np.maximum.at(best, index.owner_ids, sims)  # a concept scores by its best chunk
        order = sorted(range(len(index.concepts)), key=lambda i: (-float(best[i]), index.concepts[i]))
        return [index.concepts[i] for i in order[:CANDIDATES]], None


def _why(exc: BaseException) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"status {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        exc = exc.reason if isinstance(exc.reason, BaseException) else exc
    return type(exc).__name__ if not str(exc) else f"{type(exc).__name__}: {str(exc)[:120]}"


def _is_identifier_query(query: str) -> bool:
    """Whether a non-CJK query looks like an exact identifier, ticket, numeric ID, code symbol,
    or single-token entity rather than a multi-word natural English question."""
    s = unicodedata.normalize("NFKC", query).strip()
    if not s:
        return False
    if len(s.split()) == 1:
        return True
    return bool(
        _TICKET_ID_RE.search(s)
        or _NUMERIC_ID_RE.search(s)
        or _SNAKE_ID_RE.search(s)
        or _CAMEL_LOWER_ID_RE.search(s)
    )


def weights(query: str) -> tuple[float, float]:
    """Lexical:vector fusion weights: a query with Chinese in it matches the (mostly Chinese) text
    lexically as well as by meaning; a non-CJK exact identifier, ticket, numeric ID, code symbol,
    or single-token entity favors lexical matching so L#1 is never buried behind vector-only pages;
    multi-word natural English queries lean on meaning."""
    if _CJK.search(query):
        return (1.0, 1.0)
    return (2.0, 1.0) if _is_identifier_query(query) else (1.0, 3.0)


def _fuse_multiplier(mult: float) -> float:
    """Keep full lifecycle demotion (<= RRF_INACTIVE_CAP) while damping active quality spread to RRF_K=60."""
    if mult <= RRF_INACTIVE_CAP:
        return mult
    return 1.0 + RRF_ACTIVE_DAMP * (mult - 1.0)


def _norm_tokens(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text).lower()
    norm = _NORM_SEP_RE.sub(" ", norm)
    norm = _NORM_BOUNDARY_RE.sub(" ", norm)
    return " ".join(norm.split())


def _valid_range_end(start: datetime.date, end_part: str | None) -> bool:
    if not end_part:
        return True
    try:
        if len(end_part) == 2:
            end = datetime.date.fromisoformat(f"{start.year:04d}-{start.month:02d}-{end_part}")
            return end >= start
        if len(end_part) == 5:
            try:
                end = datetime.date.fromisoformat(f"{start.year:04d}-{end_part}")
            except ValueError:
                if end_part != "02-29":
                    return False
                rolled = datetime.date.fromisoformat(f"{start.year + 1:04d}-{end_part}")
                return (rolled - start).days <= 120
            if end < start:
                rolled = datetime.date.fromisoformat(f"{start.year + 1:04d}-{end_part}")
                return (rolled - start).days <= 120
            return True
        if len(end_part) == 10:
            return datetime.date.fromisoformat(end_part) >= start
    except ValueError:
        return False
    return False


def dated_series_info(path: str) -> tuple[tuple[str, str], tuple[str, ...]] | None:
    """Return ``((directory, normalized_base), stripped_ticket_tokens)`` for a dated snapshot path.

    Strips valid calendar ``YYYY-MM-DD`` (or ``-to-...`` range / single-day ``-HHMM``),
    surrounding issue-ticket suffixes, and readout/production-patrol-adjacent
    ``-Nh``/``-Nd``/``-dayN``/``-dayN-dayM`` (ascending)/``-first-day`` elapsed-duration tokens
    while preserving ``-cohort`` and leaving non-readout windows, ``-to-``/cross-unit/descending
    ranges, HTTP status, or non-ticket slugs untouched. Returns ``None`` for non-dated or
    invalid-date paths.
    """
    if not path.endswith(".md"):
        return None
    directory, filename = path.rsplit("/", 1) if "/" in path else ("", path)
    stem = filename[:-3].lower()
    match = _SERIES_DATE_RE.match(stem)
    if not match:
        return None
    prefix, date_str, end_part, mid_ticket, cohort, post_ticket = match.groups()
    try:
        start = datetime.date.fromisoformat(date_str)
    except ValueError:
        return None
    if not _valid_range_end(start, end_part):
        return None
    tickets = [t for t in (mid_ticket, post_ticket) if t]
    pre_match = _PRE_DATE_TICKET_RE.search(prefix)
    if pre_match:
        tickets.append(pre_match.group(1))
        prefix = prefix[: pre_match.start()]
    if "readout" in prefix or _PRODUCTION_PATROL_RE.search(prefix):
        post = _READOUT_POST_DUR_RE.match(prefix)
        if post:
            if post.group(2) is None or int(post.group(3)) >= int(post.group(2)):
                prefix = post.group(1)
        else:
            pre = _READOUT_PRE_DUR_RE.search(prefix)
            if pre:
                head = prefix[: pre.start()]
                blocked = bool(_READOUT_TRAILING_RANGE_RE.search(head)) or (
                    pre.group(1) is not None and bool(_READOUT_TRAILING_INT_RE.search(head))
                )
                if not blocked and (pre.group(2) is None or int(pre.group(3)) >= int(pre.group(2))):
                    prefix = head + prefix[pre.end() :]
    if not prefix:
        return None
    base = prefix + (cohort or "")
    return (directory, base), tuple(tickets)


def query_mentions_date(query: str) -> bool:
    """Whether ``query`` explicitly asks for a calendar date (bypassing dated-series de-crowding)."""
    return bool(_QUERY_DATE_RE.search(unicodedata.normalize("NFKC", query)))


def series_crowd_penalties(
    ordered_paths: Iterable[str],
    query: str,
    *,
    seed_paths: Iterable[str] = (),
    inactive_paths: set[str] | frozenset[str] = frozenset(),
    factor: float = SERIES_CROWD_FACTOR,
    floor: float = SERIES_CROWD_FLOOR,
) -> dict[str, float]:
    """Compute gentle multiplicative penalties (< 1.0) for 2nd+ active siblings of a dated series.

    Bypasses completely when ``query`` contains an explicit calendar date. Candidates whose stripped
    ticket token appears in ``query`` stay unpenalized while still counting toward their series slot,
    and inactive candidates never consume an active sibling's unpenalized slot.
    """
    if not query or query_mentions_date(query):
        return {}
    padded_query = f" {_norm_tokens(query)} "
    seen: Counter[tuple[str, str]] = Counter()
    for path in seed_paths:
        if path in inactive_paths:
            continue
        info = dated_series_info(path)
        if info is not None:
            seen[info[0]] += 1
    penalties: dict[str, float] = {}
    for path in ordered_paths:
        if path in inactive_paths:
            continue
        info = dated_series_info(path)
        if info is None:
            continue
        key, tickets = info
        occ = seen[key]
        seen[key] = occ + 1
        if occ == 0:
            continue
        if tickets and any((nt := _norm_tokens(t)) and f" {nt} " in padded_query for t in tickets):
            continue
        penalties[path] = max(floor, factor ** occ)
    return penalties


def fuse(
    lexical: list[str],
    phrase: set[str],
    vector: list[str],
    query: str,
    multipliers: dict[str, float] | None = None,
) -> list[str]:
    """Reciprocal rank fusion of the two lists, scaled by each concept's lifecycle/freshness
    multiplier (full demotion for inactive concepts <= RRF_INACTIVE_CAP; damped for active
    concepts so quality breaks ties without overriding strong RRF relevance leads); active
    concepts with an exact identity-field lexical phrase stay first, in their lexical order.
    On non-dated queries, 2nd+ active siblings of a dated series receive a gentle crowding
    penalty (floored above RRF_INACTIVE_CAP) so they do not crowd out distinct concepts."""
    w_lex, w_vec = weights(query)
    mults = multipliers or {}
    score: dict[str, float] = {}
    for weight, ranked in ((w_lex, lexical[:CANDIDATES]), (w_vec, vector[:CANDIDATES])):
        for rank, path in enumerate(ranked):
            score[path] = score.get(path, 0.0) + weight / (RRF_K + rank + 1)
    if mults:
        for path in score:
            if path in mults:
                score[path] *= _fuse_multiplier(mults[path])
    first = [p for p in lexical if p in phrase]
    rest = sorted((p for p in score if p not in phrase), key=lambda p: (-score[p], p))
    inactive = {p for p in (*first, *rest) if p in mults and mults[p] <= RRF_INACTIVE_CAP}
    penalties = series_crowd_penalties(rest, query, seed_paths=first, inactive_paths=inactive)
    if penalties:
        for path, pen in penalties.items():
            score[path] *= pen
        rest.sort(key=lambda p: (-score[p], p))
    return first + rest


_stores: dict[Path, Store] = {}
_stores_lock = threading.Lock()


def stores() -> list[Path]:
    """The bundles a search or /health has given a vector store, i.e. the ones being embedded."""
    with _stores_lock:
        return list(_stores)


def gave_up(bundle: Path) -> bool:
    """Whether the bundle's builder stopped on a failing endpoint (the warmer leaves it to the next search)."""
    with _stores_lock:
        current = _stores.get(bundle)
    return bool(current and current.gave_up)


def store(bundle: Path) -> Store | None:
    """The bundle's vector store when embedding is configured, else None."""
    config = settings()
    if config is None:
        return None
    with _stores_lock:
        current = _stores.get(bundle)
        if current is None or current.config != config:
            current = _stores[bundle] = Store(config, bundle)
        return current
