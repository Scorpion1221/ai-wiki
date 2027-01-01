"""Read-side bundle helpers for the service: listing, cat, grep, lexical search.

Deterministic, PyYAML + stdlib only — the same discipline as the engine. Path access
is sandboxed to the bundle root (safe-path gate).
"""
from __future__ import annotations

import bisect
import copy
import hashlib
import heapq
import math
import os
import posixpath
import re
import stat
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import weakref
from array import array
from collections import Counter, OrderedDict
from collections.abc import Collection
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

try:
    import _sre as _re_sre
    import re._casefix as _re_casefix
    import re._parser as _re_parser
except ImportError:  # pragma: no cover - non-CPython / future stdlib fallback
    _re_sre = None  # type: ignore[assignment]
    _re_casefix = None  # type: ignore[assignment]
    _re_parser = None  # type: ignore[assignment]

import yaml

try:
    import numpy as _np
except ImportError:  # pragma: no cover - CLI-only install without [service] extra
    _np = None  # type: ignore[assignment]

from aiwiki.engine import document as _document
from aiwiki.engine.document import (
    FRESHNESS_STALE,
    TRUST_HUMAN_REVIEWED,
    TRUST_MACHINE_CONFIRMED,
    OKFDocumentError,
    bundle_okf_version,
    concept_metadata,
    has_symlink_component,
    parse_document,
    scalar_text,
)
from aiwiki.engine.validate import OKF_VERSION, validate_profile_document
from aiwiki.service import malloc as _malloc
from aiwiki.service import vectors as _vectors

RESERVED = {"index.md", "log.md", "SCHEMA.md", "purpose.md"}
SKIP_TOP = {"sources", ".okf"}
PRIVATE_COMPONENTS = {".git"}
VALID_LS_KINDS = frozenset({"concept", "doc", "dir", "file", "invalid"})
_CJK = r"一-鿿"

# A directory is a *bundle* (knowledge base) if it carries one of these markers. Used to
# discover the bundles hosted under a server's root dir, and to scaffold a new empty one.
_BUNDLE_MARKERS = ("SCHEMA.md", "purpose.md", "index.md", ".okf")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")  # bundle names: slug-ish, filesystem-safe


def _private(parts: tuple[str, ...]) -> bool:
    """Never served: Git metadata, the writer's job state (``.okf``) and the verbatim uploads in
    ``sources/inbox``, which hold what redaction keeps out of Git. The redacted copies inbox
    intake commits to ``sources/inbox/intake`` are published, so they are served."""
    lowered = [part.lower() for part in parts]
    return any(part in PRIVATE_COMPONENTS for part in lowered) or lowered[:1] == [".okf"] or (
        lowered[:2] == ["sources", "inbox"] and len(lowered) > 2 and lowered[2] != "intake")


def _okf_version_fast(root: Path) -> str:
    """Read ``okf_version`` from ``index.md`` frontmatter without reading a multi-megabyte body."""
    index = root / "index.md"
    if has_symlink_component(root, index) or not index.is_file():
        return ""
    try:
        with open(index, encoding="utf-8") as f:
            first = f.readline()
            if first.strip() != "---":
                return ""
            fm_lines: list[str] = []
            for _ in range(128):
                line = f.readline()
                if not line:
                    return ""
                if line.strip() == "---":
                    fm, _body = parse("---\n" + "".join(fm_lines) + "---\n")
                    return scalar_text(fm.get("okf_version"))
                fm_lines.append(line)
    except (OSError, UnicodeError, OKFDocumentError):
        return ""
    return bundle_okf_version(root)


def _bundle_is_v02(root: Path) -> bool:
    """Read surfaces expose concepts only from an explicitly versioned v0.2 bundle."""
    return _okf_version_fast(root) == OKF_VERSION


def _candidate_rel(root: Path, path: Path) -> str | None:
    """Return a safe concept-relative path, rejecting structural/source/escaped files."""
    if has_symlink_component(root, path):
        return None
    try:
        rel = path.relative_to(root)
        if ".." in rel.parts:
            path.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return None
    if (
        path.suffix != ".md"
        or path.name in RESERVED
        or not rel.parts
        or any(part.lower() in PRIVATE_COMPONENTS for part in rel.parts)
        or rel.parts[0] in SKIP_TOP
    ):
        return None
    return rel.as_posix()


def _read_text_nofollow(path: Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError:
        return None
    try:
        handle = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        os.close(fd)
        raise
    try:
        with handle:
            return handle.read()
    except (OSError, UnicodeError):
        return None


def _profile_document(root: Path, path: Path) -> tuple[dict, str, str] | None:
    """Parse one safe concept and fail closed on every strict-profile error."""
    if _candidate_rel(root, path) is None:
        return None
    text = _read_text_nofollow(path)
    if text is None:
        return None
    return _profile_text(text)


def _profile_text(text: str) -> tuple[dict, str, str] | None:
    """``_profile_document`` for a concept's text already read."""
    try:
        frontmatter, body = parse(text)
    except OKFDocumentError:
        return None
    if validate_profile_document(frontmatter, body):
        return None
    return frontmatter, body, text


@dataclass(frozen=True)
class _Snapshot:
    """One bundle's valid concepts as of ``fingerprint``, shared read-only by every request.

    It keeps only what the files say: metadata that depends on today's date (freshness) is
    derived per request. Callers must not mutate the frontmatter they are handed: a record is carried
    over into the next snapshot while its file is unchanged (``_scan``), so a change would outlive pulls.
    """
    root: Path
    fingerprint: tuple
    okf_version: str
    records: tuple[tuple[Path, str, dict, str, str], ...]
    began: int  # time.monotonic_ns() before the fingerprint was taken
    settled: bool  # no file changed within _RACY_NS of the scan: reusable while the stats hold
    derived: dict = field(default_factory=dict, compare=False, repr=False)  # see _derived
    derived_locks: dict = field(default_factory=dict, compare=False, repr=False)  # per-builder locks
    lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)
    scanned: int = 0  # time.time_ns() the settled test of each fingerprint entry was made against
    # The snapshot whose search fields ``_SearchIndex`` may reuse for the records this scan carried over
    # (``_scan``), held weakly so a chain of pulls never keeps an old snapshot alive.
    basis: weakref.ref | None = field(default=None, compare=False, repr=False)


_snapshots: dict[Path, _Snapshot] = {}  # one per bundle path: its latest scan
_snapshot_locks: dict[Path, threading.Lock] = {}
_snapshot_guard = threading.Lock()
_generation = 0  # bumped by drop_snapshots: a scan begun before that is never kept
# A file changed this close to a scan may change again within the same timestamp tick, with an
# identical stat (Git's "racy" files). Kernel clocks, and the timestamps of most filesystems, tick
# every 1-10 ms; HFS+ and ext3 keep whole seconds and FAT two, so a whole-second ctime waits those out.
_RACY_NS = 100_000_000
_COARSE_TICK_NS = 2_000_000_000


# The read mirror's reads answer from the snapshot its warmer last prepared (``warm``), so a request
# right after a pull never waits for the next snapshot's scan, indexes or chunk vectors: on 0.3.27 a
# search waited 4.8-8.3 s for ~20 s after each production pull while the warmer built them
# (2026-11-13). The view is bounded: a change the warmer has not prepared within PREPARE_MAX_S, or a
# warmer that has not looked for WARMER_STALE_S, sends reads back to preparing for themselves. While
# the warmer is preparing a change it found, only PREPARE_MAX_S applies: one pass (scan, indexes)
# took 35-90 s in production's busy hours, and a view it expired itself sent reads to wait on its
# locks, 30 s client timeouts on 2026-11-19/20 (26-30 of 50 abandons on the mirror).
PREPARE_MAX_S = 60.0
WARMER_STALE_S = 30.0


@dataclass(eq=False)
class _Prepared:
    """A snapshot the warmer handed to reads: settled, its search index, link graph and listing
    built and, with embedding, its chunk index complete with its matrix (unless the builder gave
    up on a failing endpoint, when the index may still lack chunks)."""
    snapshot: _Snapshot
    index: object | None  # the vector store's index of ``snapshot`` (vectors._Index), None without embedding
    generation: int  # _generation when it was prepared: a writer mutation since retires it
    checked_at: float  # time.monotonic() of the warmer's latest pass over the bundle
    changed_at: float | None = None  # when a pass first found the files changed since ``snapshot``


_prepared: dict[Path, _Prepared] = {}


def _expired(view: _Prepared, now: float) -> bool:
    """Whether reads may no longer use ``view``: a change the warmer found more than PREPARE_MAX_S
    ago and has not prepared, or, with no change being prepared, no warmer pass within
    WARMER_STALE_S. A pass preparing a change may outlive WARMER_STALE_S."""
    if view.changed_at is not None:
        return now - view.changed_at > PREPARE_MAX_S
    return now - view.checked_at > WARMER_STALE_S


def _ready_view(root: Path) -> _Prepared | None:
    """The warmer's prepared snapshot of ``root`` while reads may use it: no writer mutation since
    (``drop_snapshots``) and not ``_expired``. Decided without touching the files: a stat walk of
    the bundle (~1,100 calls, each giving up the GIL) costs a read 0.5-0.9 s while the warmer is
    busy indexing a pull."""
    view = _prepared.get(root)
    if view is None or view.generation != _generation or _expired(view, time.monotonic()):
        return None
    return view


def _read_snapshot(root: Path) -> _Snapshot:
    """The snapshot a read answers from: the prepared one (``_ready_view``), else ``_snapshot``."""
    view = _ready_view(root)
    return view.snapshot if view is not None else _snapshot(root)


def _settled(ctime_ns: int, now: int) -> bool:
    """Whether no later change to a file with this ctime can leave it as it is."""
    tick = _COARSE_TICK_NS if ctime_ns % 1_000_000_000 == 0 else 0
    return ctime_ns < now - _RACY_NS - tick


def _fingerprint(root: Path) -> tuple:
    """Stat signature of everything a scan depends on, taken without reading a file.

    The walk goes where ``root.rglob`` goes (never through a symlink) and records each ``*.md``
    file, each symlink and ``index-meta.yaml`` by inode, size, mtime and ctime, so an edit (even
    one that restores the mtime), an addition, a removal, a rename and a file or directory
    swapped for a link all change it. It skips only the trees ``_candidate_rel`` refuses by
    path alone (``.git`` anywhere, top-level ``sources`` and ``.okf``): nothing there is ever a
    concept, and a mirror's Git metadata grows with every pull.
    """
    base = os.fspath(root)
    try:
        top = os.lstat(base)
    except OSError:
        return None, ()
    entries = []
    pending = [""]
    while pending:
        rel_dir = pending.pop()
        try:
            with os.scandir(os.path.join(base, rel_dir)) as listing:
                children = list(listing)
        except OSError:
            continue
        for child in children:
            rel = f"{rel_dir}/{child.name}" if rel_dir else child.name
            try:
                link = child.is_symlink()
                if not link and child.is_dir(follow_symlinks=False):
                    if child.name.lower() not in PRIVATE_COMPONENTS and (rel_dir or child.name not in SKIP_TOP):
                        pending.append(rel)
                    continue
                if not (link or child.name.endswith(".md") or rel == "index-meta.yaml"):
                    continue
                st = child.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append((rel, link, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
    entries.sort()
    return (stat.S_ISLNK(top.st_mode), top.st_ino), tuple(entries)


def _unchanged_records(previous: _Snapshot | None, fingerprint: tuple, okf_version: str) -> dict:
    """``previous``'s records, by path, whose file was settled when ``previous`` was scanned and which
    the new walk finds with the same entry (link flag, inode, size, mtime and ctime): such a record
    holds exactly what the file holds now, the guarantee by which ``_snapshot`` reuses a whole settled
    snapshot, applied per file. A pull changes a few files (a median of 7 of 2,348, 2026-11-20..27),
    and a rescan that parsed every one again held two copies of each concept while reads kept the
    previous snapshot: 1.8 times the mirror's steady memory at each pull (production bundle, 2026-11-27)."""
    if previous is None or previous.okf_version != okf_version or previous.fingerprint[0] != fingerprint[0]:
        return {}
    now = {entry[0]: entry for entry in fingerprint[1]}
    before = {entry[0]: entry for entry in previous.fingerprint[1]}
    unchanged = {}
    for record in previous.records:
        entry = before.get(record[1])
        if entry is not None and now.get(record[1]) == entry and (
                previous.settled or _settled(entry[-1], previous.scanned)):
            unchanged[record[1]] = record
    return unchanged


def _concept_files(root: Path) -> list[tuple[Path, str]]:
    """Symlink-safe ``os.scandir`` walk of candidate concept markdown files, sorted component-wise
    identically to ``sorted(root.rglob("*.md"))`` while skipping ``.git`` and top-level
    ``sources``/``.okf`` trees."""
    base = os.fspath(root)
    if os.path.islink(base):
        return []
    found: list[tuple[tuple[str, ...], Path, str]] = []
    pending: list[tuple[str, tuple[str, ...]]] = [(base, ())]
    while pending:
        cur_dir, rel_parts = pending.pop()
        try:
            with os.scandir(cur_dir) as listing:
                children = list(listing)
        except OSError:
            continue
        for child in children:
            name = child.name
            if name.lower() in PRIVATE_COMPONENTS:
                continue
            if not rel_parts and name in SKIP_TOP:
                continue
            try:
                if child.is_symlink():
                    continue
                if child.is_dir(follow_symlinks=False):
                    pending.append((child.path, (*rel_parts, name)))
                    continue
                if not name.endswith(".md") or name in RESERVED or Path(name).suffix != ".md":
                    continue
                if not child.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            parts = (*rel_parts, name)
            found.append((parts, Path(child.path), "/".join(parts)))
    found.sort(key=lambda item: item[0])
    return [(path, rel) for _parts, path, rel in found]


def _scan(root: Path, fingerprint: tuple, began: int, settled: bool, previous: _Snapshot | None = None,
          scanned: int = 0) -> _Snapshot:
    """Parse every valid v0.2 concept, in path order, exactly as each read used to, except that the
    record of a file unchanged since ``previous`` is carried over (``_unchanged_records``)."""
    okf_version = _okf_version_fast(root)
    records = []
    unchanged: dict = {}
    if okf_version == OKF_VERSION:
        unchanged = _unchanged_records(previous, fingerprint, okf_version)
        for path, rel in _concept_files(root):
            if rel in unchanged:
                records.append(unchanged[rel])
                continue
            document = _profile_document(root, path)
            if document is not None:
                records.append((path, rel, *document))
    basis = None
    if unchanged:
        basis = weakref.ref(previous)
        if (
            _SearchIndex not in previous.derived
            and _GrepIndex not in previous.derived
            and _Listing not in previous.derived
            and previous.basis is not None
        ):
            basis = previous.basis  # a racy rescan nobody indexed: the prior basis still applies
    return _Snapshot(root, fingerprint, okf_version, tuple(records), began, settled, scanned=scanned, basis=basis)


def _snapshot(root: Path) -> _Snapshot:
    """The bundle's snapshot: reused while its fingerprint holds, else scanned under the bundle's
    lock. A reader queued behind a scan that began after it arrived shares that scan, so a burst
    of requests after a change waits for one scan, or two when it lands in the racy window."""
    arrived = time.monotonic_ns()
    cached = _snapshots.get(root)
    if cached is not None and cached.settled and cached.fingerprint == _fingerprint(root):
        return cached
    with _snapshot_guard:
        lock = _snapshot_locks.setdefault(root, threading.Lock())
    with lock:
        cached = _snapshots.get(root)
        if cached is not None and cached.began > arrived:  # read wholly after this request arrived
            return cached
        with _snapshot_guard:  # read together: a writer's drop since the read above leaves nothing to reuse
            generation, cached = _generation, _snapshots.get(root)
        began, now = time.monotonic_ns(), time.time_ns()
        fingerprint = _fingerprint(root)  # before any read, so a change during the scan rescans
        if cached is not None and cached.settled and cached.fingerprint == fingerprint:
            return cached
        settled = all(_settled(entry[-1], now) for entry in fingerprint[1])
        snapshot = _scan(root, fingerprint, began, settled, cached, now)
        replaced = False
        with _snapshot_guard:
            if generation == _generation:  # a scan that overlapped a writer's drop is this request's only
                _snapshots[root] = snapshot
                replaced = cached is not None and cached.settled  # once per pull, not per racy rescan
        if replaced:
            # The replaced snapshot's records and derived indexes. With hybrid search the vector store
            # still holds it until its next index, whose matrix build trims again (vectors.ready_matrix).
            del cached
            _malloc.trim()
        return snapshot


def _derived(snapshot: _Snapshot, build):
    """``build(snapshot)``, computed once per snapshot while concurrent readers of the same
    builder wait for it (distinct derived builders never block one another)."""
    try:
        return snapshot.derived[build]
    except KeyError:
        pass
    with snapshot.lock:
        if build in snapshot.derived:
            return snapshot.derived[build]
        build_lock = snapshot.derived_locks.setdefault(build, threading.Lock())
    with build_lock:
        if build not in snapshot.derived:
            snapshot.derived[build] = build(snapshot)
        return snapshot.derived[build]


def drop_snapshots() -> None:
    """Forget every snapshot. The worker calls it as each mutation ends, so the next read never
    relies on file stats alone to see what the writer changed."""
    global _generation
    with _snapshot_guard:
        _generation += 1
        _snapshots.clear()
        _prepared.clear()


def _concept_records(root: Path):
    """Yield each valid v0.2 concept once with parsed and original content."""
    yield from _read_snapshot(root).records


def is_bundle(p: Path) -> bool:
    return (
        p.is_dir()
        and not p.is_symlink()
        and not p.name.startswith(".")
        and any((p / m).exists() and not (p / m).is_symlink() for m in _BUNDLE_MARKERS)
    )


def discover(root: Path) -> dict[str, Path]:
    """Map bundle-name -> path for every bundle directly under `root` (name-sorted).

    An entry may be a symlink to a bundle directory of the same name elsewhere, so a writer
    can host a bundle that stays at its own path (the phase 2 shadow beside production). It
    maps to that real directory, exactly the path single-bundle mode serves, because every
    read gate refuses a bundle path that traverses a symlink. Only the host operator can
    place such a link: the service itself creates real directories.
    """
    if not root.is_dir():
        return {}
    found = {}
    for p in sorted(root.iterdir()):
        if p.is_symlink():
            try:
                target = p.resolve(strict=True)
            except (OSError, RuntimeError):  # dangling or looping link
                continue
            # Same name, so worker checks keyed on bundle.name (commit, audit) keep their meaning.
            if target.name == p.name and is_bundle(target):
                found[p.name] = target
        elif is_bundle(p):
            found[p.name] = p
    return found


def count_concepts(root: Path) -> int:
    return len(_read_snapshot(root).records)


def scaffold(target: Path, name: str) -> None:
    """Create a minimal, valid empty bundle at `target` (ingest then populates it)."""
    (target / ".okf" / "jobs").mkdir(parents=True, exist_ok=True)
    (target / "sources" / "inbox").mkdir(parents=True, exist_ok=True)
    # .okf/ and sources/inbox/ are operational state — only curated source snapshots
    # under sources/ belong in Git, and the redacted copies inbox intake commits by name.
    (target / ".gitignore").write_text(
        ".okf/\nsources/inbox/\nviz.html\n.obsidian/\n.gstack/\n.DS_Store\n",
        encoding="utf-8",
    )
    (target / "purpose.md").write_text(
        f"---\ntype: Contract\n---\n\n# Purpose\n\n"
        f"Knowledge base **{name}** — newly created. Ingest sources to populate it.\n",
        encoding="utf-8")
    (target / "SCHEMA.md").write_text(
        "---\ntype: Contract\n---\n\n# Schema\n\n"
        "This bundle uses OKF v0.2 and the AI Wiki strict profile.\n",
        encoding="utf-8",
    )
    (target / "index.md").write_text(
        f'---\nokf_version: "0.2"\n---\n\n# {name}\n\n(empty — no concepts yet)\n',
        encoding="utf-8",
    )
    (target / "index-meta.yaml").write_text(
        f"title: {name}\ndescription: \"\"\ndirectories: {{}}\n", encoding="utf-8")
    (target / "log.md").write_text("# Change log\n", encoding="utf-8")


def commit_scaffold(target: Path, name: str) -> dict:
    """Make a newly-created bundle immediately writable by the Git-backed worker.

    Every service-created bundle owns its repository. Sharing an enclosing repository
    would make a failed transaction's reset/clean capable of touching sibling bundles.
    This trusted deterministic output is committed before any ingest job is queued.
    """
    try:
        enclosing = subprocess.run(
            ["git", "-C", str(target.parent), "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"git is unavailable: {exc}") from exc

    try:
        # `git init -b` requires Git 2.28; supported hosts can still run Git 2.25.
        subprocess.run(["git", "init", "-q", str(target)], check=True, timeout=10)
        subprocess.run(
            ["git", "-C", str(target), "symbolic-ref", "HEAD", "refs/heads/main"],
            check=True, timeout=10,
        )
        subprocess.run(
            ["git", "-C", str(target), "config", "user.name", "AI Wiki Worker"],
            check=True, timeout=10,
        )
        subprocess.run(
            ["git", "-C", str(target), "config", "user.email", "ai-wiki@localhost"],
            check=True, timeout=10,
        )
        subprocess.run(["git", "-C", str(target), "add", "-A"], check=True, timeout=10)
        commit = subprocess.run(
            ["git", "-C", str(target), "commit", "-m", f"bundle: create {name}"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"failed to initialize bundle repository: {exc}") from exc
    if commit.returncode != 0:
        raise RuntimeError((commit.stdout + commit.stderr).strip() or "bundle commit failed")
    # A bundles root may itself be a repository. Keep the independent nested repo out
    # of its operational status without creating a tracked parent-repository change.
    if enclosing.returncode == 0 and enclosing.stdout.strip():
        parent_root = Path(enclosing.stdout.strip()).resolve()
        try:
            rel = target.resolve().relative_to(parent_root).as_posix()
        except ValueError:
            pass
        else:
            git_path = subprocess.run(
                ["git", "-C", str(parent_root), "rev-parse", "--git-path", "info/exclude"],
                capture_output=True, text=True, timeout=10,
            )
            if git_path.returncode == 0 and git_path.stdout.strip():
                exclude = Path(git_path.stdout.strip())
                if not exclude.is_absolute():
                    exclude = parent_root / exclude
                pattern = f"/{rel}/"
                existing = exclude.read_text(encoding="utf-8") if exclude.is_file() else ""
                if pattern not in existing.splitlines():
                    exclude.parent.mkdir(parents=True, exist_ok=True)
                    with exclude.open("a", encoding="utf-8") as f:
                        if existing and not existing.endswith("\n"):
                            f.write("\n")
                        f.write(pattern + "\n")
    return {"repository": str(target), "commit": git_revision(target), "initialized": True}

# Structural (non-concept) markdown files, with what each is.
_DOC_LABELS = {
    "SCHEMA.md": "structural contract — read first (taxonomy, conventions, update policy)",
    "purpose.md": "why this KB exists — read first",
    "log.md": "change log",
    "index.md": "directory listing",
}


def parse(text: str) -> tuple[dict, str]:
    document = parse_document(text)
    return document.frontmatter, document.body


def git_revision(root: Path) -> str | None:
    """Return the repository HEAD containing the bundle, when one exists."""
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            check=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    revision = result.stdout.strip()
    return revision or None


class _HealthSummary:
    """Per-(snapshot, today) aggregate counts for ``health()`` so repeated /health polls
    during cold-start readiness waits do not re-evaluate concept_metadata for every concept."""

    def __init__(self, snapshot: _Snapshot) -> None:
        self.records = snapshot.records
        self.lock = threading.Lock()
        self._cache: tuple[date, dict] | None = None

    def summary(self, today: date | None = None) -> dict:
        day = today or date.today()
        cached = self._cache
        if cached is not None and cached[0] == day:
            data = cached[1]
        else:
            with self.lock:
                cached = self._cache
                if cached is not None and cached[0] == day:
                    data = cached[1]
                else:
                    types: Counter = Counter()
                    statuses: Counter = Counter()
                    trusts: Counter = Counter()
                    freshness_counts: Counter = Counter()
                    bases: Counter = Counter()
                    total = current = 0
                    for _path, _rel, fm, _body, _text in self.records:
                        meta = concept_metadata(fm)
                        total += 1
                        types[str(fm.get("type") or "")] += 1
                        statuses[meta["status"]] += 1
                        trusts[meta["trust"]] += 1
                        freshness_counts[meta["freshness"]] += 1
                        bases[meta["freshness_basis"]] += 1
                        current += bool(meta["verification_current"])
                    data = {
                        "concepts": total,
                        "by_type": dict(types),
                        "by_status": dict(statuses),
                        "by_trust": dict(trusts),
                        "by_freshness": dict(freshness_counts),
                        "by_freshness_basis": dict(bases),
                        "verified_current": current,
                    }
                    self._cache = (day, data)
        return {
            "concepts": data["concepts"],
            "by_type": dict(data["by_type"]),
            "by_status": dict(data["by_status"]),
            "by_trust": dict(data["by_trust"]),
            "by_freshness": dict(data["by_freshness"]),
            "by_freshness_basis": dict(data["by_freshness_basis"]),
            # Concepts whose verification confirms the version a reader gets (by_trust counts history too).
            "verified_current": data["verified_current"],
        }


def health(root: Path) -> dict:
    """Bundle health summary with OKF v0.2 trust/freshness signals."""
    snapshot = _read_snapshot(root)
    counts = _derived(snapshot, _HealthSummary).summary()
    return {
        "okf_version": snapshot.okf_version,
        "git_revision": git_revision(root),
        **counts,
    }


def safe_resolve(root: Path, rel: str) -> Path:
    """Resolve rel under root, raising ValueError if it escapes (safe-path gate)."""
    lexical = Path(rel)
    if lexical.is_absolute():
        raise ValueError("absolute paths are not bundle-relative")
    if any(part.lower() in PRIVATE_COMPONENTS for part in lexical.parts):
        raise ValueError("private bundle path")
    candidate = root / rel
    if has_symlink_component(root, candidate):
        raise ValueError("path traverses a symlink")
    p = candidate.resolve()
    if _private(p.relative_to(root.resolve()).parts):
        raise ValueError("private bundle path")
    return p


def concepts(root: Path):
    for path, rel, _frontmatter, _body, _text in _concept_records(root):
        yield path, rel


def _in_dir(rel: str, subdir: str | None) -> bool:
    return not subdir or rel.startswith(subdir.strip("/") + "/")


def _count_concepts(root: Path, d: Path, *, bundle_v02: bool | None = None) -> int:
    if bundle_v02 is None:
        bundle_v02 = _bundle_is_v02(root)
    if not bundle_v02:
        return 0
    n = 0
    for p in d.rglob("*.md"):
        if _profile_document(root, p) is not None:
            n += 1
    return n


def _dir_descriptions(root: Path) -> dict:
    meta = root / "index-meta.yaml"
    if has_symlink_component(root, meta) or not meta.is_file():
        return {}
    try:
        data = yaml.safe_load(meta.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeError, yaml.YAMLError):
        return {}
    dirs = data.get("directories") if isinstance(data, dict) else None
    return dirs if isinstance(dirs, dict) else {}


def _is_md_name(name: str) -> bool:
    """Match ``Path(name).suffix == '.md'`` without constructing a ``Path``."""
    return name.endswith(".md") and name != ".md"


def parse_ls_kinds(raw: str | None) -> frozenset[str] | None:
    """Parse comma-separated ``/ls`` kind filters, rejecting empty or unknown names."""
    if raw is None:
        return None
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("invalid kind: must name at least one of concept, dir, doc, file, invalid")
    unknown = sorted(set(parts) - VALID_LS_KINDS)
    if unknown:
        raise ValueError(f"invalid kind: {', '.join(unknown)}")
    return frozenset(parts)


def _static_concept_meta(fm: dict) -> tuple:
    """Date-independent concept metadata tuple (everything except live ``freshness``)."""
    generated_by, generated_at = _document.generated_fields(fm)
    verified_by, verified_at = _document.verified_fields(fm)
    current_verified_by, current_verified_at = _document.current_verified_fields(fm)
    declared = _document.declared_stale_date(fm)
    deadline = declared if declared is not None else _document.stale_date(fm)
    if declared is not None:
        basis = _document.BASIS_DECLARED
    elif deadline is not None:
        basis = _document.BASIS_DEFAULT
    else:
        basis = _document.BASIS_NONE
    return (
        str(fm.get("status") or "stable"),
        _document.trust_tier(fm),
        generated_by,
        generated_at,
        tuple(verified_by),
        verified_at,
        bool(current_verified_by),
        tuple(current_verified_by),
        current_verified_at,
        scalar_text(fm.get("stale_after")),
        deadline.isoformat() if deadline else "",
        basis,
        deadline,
        declared is not None,
    )


def _freshness_from_cached(deadline: date | None, has_declared: bool, today: date) -> str:
    if deadline is None:
        return _document.FRESHNESS_UNSPECIFIED
    if today >= deadline:
        return _document.FRESHNESS_STALE
    return _document.FRESHNESS_FRESH if has_declared else _document.FRESHNESS_UNSPECIFIED


def _materialize_metadata(cached: tuple, today: date) -> dict:
    return {
        "status": cached[0],
        "trust": cached[1],
        "freshness": _freshness_from_cached(cached[12], cached[13], today),
        "generated_by": cached[2],
        "generated_at": cached[3],
        "verified_by": list(cached[4]),
        "verified_at": cached[5],
        "verification_current": cached[6],
        "current_verified_by": list(cached[7]),
        "current_verified_at": cached[8],
        "last_verification_at": cached[5],
        "stale_after": cached[9],
        "stale_on": cached[10],
        "freshness_basis": cached[11],
    }


def _materialize_concept_entry(rel: str, fm: dict, cached: tuple, today: date) -> dict:
    return {
        "kind": "concept",
        "path": rel,
        "title": fm.get("title"),
        "type": fm.get("type"),
        "tags": list(fm.get("tags") or []),
        "description": fm.get("description"),
        "status": cached[0],
        "trust": cached[1],
        "freshness": _freshness_from_cached(cached[12], cached[13], today),
        "generated_by": cached[2],
        "generated_at": cached[3],
        "verified_by": list(cached[4]),
        "verified_at": cached[5],
        "verification_current": cached[6],
        "current_verified_by": list(cached[7]),
        "current_verified_at": cached[8],
        "last_verification_at": cached[5],
        "stale_after": cached[9],
        "stale_on": cached[10],
        "freshness_basis": cached[11],
    }


def _doc_entry(rel: str, name: str) -> dict:
    return {
        "kind": "doc",
        "path": rel,
        "name": name,
        "description": _DOC_LABELS.get(name) or "rotated change log",
    }


class _Listing:
    """What ``ls`` and ``cat`` read from one snapshot: each concept's frontmatter by path, each
    directory's concept count, structural docs from the snapshot fingerprint, and index-meta.yaml's
    directory descriptions (the fingerprint covers that file). Concept metadata is cached lazily
    as compact date-independent tuples and carried across pulls by frontmatter object identity."""

    def __init__(self, snapshot: _Snapshot) -> None:
        self.root = snapshot.root
        self.bundle_v02 = snapshot.okf_version == OKF_VERSION
        self.descriptions = _dir_descriptions(snapshot.root)
        self.concepts = {rel: (fm, body, text) for _path, rel, fm, body, text in snapshot.records}
        self.counts: Counter = Counter()  # concepts at any depth under each directory
        for rel in self.concepts:
            parts = rel.split("/")
            self.counts.update("/".join(parts[:i]) for i in range(1, len(parts)))
        self._counts_lower: frozenset[str] = frozenset(k.lower() for k in self.counts)
        self.docs: tuple[str, ...] = self._collect_docs(snapshot)
        dir_paths: set[str] = set(self.counts)
        for rel in self.docs:
            parts = rel.split("/")
            for i in range(1, len(parts)):
                dir_paths.add("/".join(parts[:i]))
        self._dir_paths: frozenset[str] = frozenset(dir_paths)
        self._dir_paths_lower: frozenset[str] = frozenset(d.lower() for d in dir_paths)
        self._meta_lock = threading.Lock()
        self._meta_cache: dict[str, tuple] = {}
        previous = _previous_derived(snapshot, _Listing)
        if previous is not None and previous.bundle_v02 == self.bundle_v02:
            with previous._meta_lock:
                prev_meta = dict(previous._meta_cache)
            prev_concepts = previous.concepts
            for rel, cached in prev_meta.items():
                cur = self.concepts.get(rel)
                if cur is not None:
                    prev_doc = prev_concepts.get(rel)
                    if prev_doc is not None and prev_doc[0] is cur[0]:
                        self._meta_cache[rel] = cached

    @staticmethod
    def _collect_docs(snapshot: _Snapshot) -> tuple[str, ...]:
        root = snapshot.root
        if snapshot.fingerprint[0] is None or snapshot.fingerprint[0][0]:
            return ()
        docs: list[tuple[list[str], str]] = []
        for entry in snapshot.fingerprint[1]:
            rel, is_link = entry[0], entry[1]
            if is_link:
                continue
            name = rel.rsplit("/", 1)[-1]
            if name not in RESERVED:
                continue
            parts = rel.split("/")
            if _private(tuple(parts)):
                continue
            try:
                if not stat.S_ISREG(os.lstat(root / rel).st_mode):
                    continue
            except OSError:
                continue
            docs.append((parts, rel))
        docs.sort(key=lambda item: item[0])
        return tuple(rel for _parts, rel in docs)

    def document(self, p: Path, rel: str) -> tuple[dict, str, str] | None:
        """``_profile_document(root, p)`` for the path ``root / rel``."""
        if not self.bundle_v02:
            return None
        doc = self.concepts.get(rel)
        if doc is not None:
            return doc
        if rel.split("/", 1)[0] in SKIP_TOP:
            return None
        return _profile_document(self.root, p)

    def count(self, p: Path, rel: str) -> int:
        """``_count_concepts`` for the directory ``root / rel``."""
        if not self.bundle_v02:
            return 0
        n = self.counts.get(rel)
        if n:
            return n
        if rel.split("/", 1)[0] in SKIP_TOP:
            return 0
        if rel.lower() in self._counts_lower:
            return _count_concepts(self.root, p, bundle_v02=True)
        return 0

    def _meta_for_concept(self, rel: str, fm: dict) -> tuple:
        cached = self._meta_cache.get(rel)
        if cached is not None:
            return cached
        computed = _static_concept_meta(fm)
        with self._meta_lock:
            return self._meta_cache.setdefault(rel, computed)

    def concept_metadata(self, rel: str, today: date | None = None) -> dict | None:
        doc = self.concepts.get(rel)
        if doc is None:
            return None
        return _materialize_metadata(self._meta_for_concept(rel, doc[0]), today or _document.date.today())

    def concept_entry(self, rel: str, today: date | None = None) -> dict | None:
        doc = self.concepts.get(rel)
        if doc is None:
            return None
        return _materialize_concept_entry(
            rel, doc[0], self._meta_for_concept(rel, doc[0]), today or _document.date.today(),
        )


def _concept_entry(rel: str, fm: dict) -> dict:
    return {
        "kind": "concept", "path": rel,
        "title": fm.get("title"), "type": fm.get("type"),
        "tags": list(fm.get("tags") or []), "description": fm.get("description"),
        **concept_metadata(fm),
    }


def metadata_for_path(root: Path, path: Path, text: str | None = None) -> dict | None:
    """Derived metadata for one valid concept, or ``None`` when it is not consumable. ``text`` is
    the file as the caller read it: when the snapshot read holds another version (a pull it has
    not prepared yet), the metadata is that text's, so it always describes what the caller serves."""
    view = _ready_view(root)
    if view is None and text is not None:
        # Cold-start fast path: the caller already read this single file's text, so avoid
        # blocking /cat behind a full-bundle cold scan when no prepared view exists yet.
        if not _bundle_is_v02(root) or _candidate_rel(root, path) is None:
            return None
        document = _profile_text(text)
        return concept_metadata(document[0]) if document is not None else None
    snapshot = view.snapshot if view is not None else _snapshot(root)
    listing = _derived(snapshot, _Listing)
    if not listing.bundle_v02:
        return None
    rel = _candidate_rel(root, path)
    if rel is None:
        return None
    cached_doc = listing.concepts.get(rel)
    if cached_doc is not None and (text is None or cached_doc[2] == text):
        return listing.concept_metadata(rel)
    if cached_doc is not None:
        document = _profile_text(text)
    else:
        document = listing.document(path, rel)
        if document is not None and text is not None and document[2] != text:
            document = _profile_text(text)
    return concept_metadata(document[0]) if document is not None else None


def _dir_entry(p: Path, rel: str, name: str, listing: _Listing) -> dict:
    desc = copy.deepcopy(listing.descriptions.get(rel))  # any YAML value, and the snapshot's own
    if not desc and name == "sources":
        desc = "raw source snapshots (provenance)"
    return {"kind": "dir", "path": rel + "/", "name": name,
            "concepts": listing.count(p, rel), "description": desc}


def _file_entry_from_stat(
    root: Path,
    rel: str,
    name: str,
    size: int | None,
    listing: _Listing,
    today: date,
    *,
    kinds: frozenset[str] | None = None,
    paths_only: bool = False,
) -> dict | None:
    if _is_md_name(name):
        if name in RESERVED:
            if kinds is not None and "doc" not in kinds:
                return None
            return {"path": rel, "kind": "doc"} if paths_only else _doc_entry(rel, name)
        if listing.bundle_v02 and rel in listing.concepts:
            if kinds is not None and "concept" not in kinds:
                return None
            return {"path": rel, "kind": "concept"} if paths_only else listing.concept_entry(rel, today)
        if not listing.bundle_v02 or rel.split("/", 1)[0] in SKIP_TOP:
            if kinds is not None and "invalid" not in kinds:
                return None
            if paths_only:
                return {"path": rel, "kind": "invalid"}
            reason = "invalid strict OKF v0.2 concept" if listing.bundle_v02 else "bundle is not OKF v0.2"
            return {"kind": "invalid", "path": rel, "name": name, "description": reason}
        document = listing.document(root / rel, rel)
        if document is None:
            if kinds is not None and "invalid" not in kinds:
                return None
            if paths_only:
                return {"path": rel, "kind": "invalid"}
            return {"kind": "invalid", "path": rel, "name": name, "description": "invalid strict OKF v0.2 concept"}
        if kinds is not None and "concept" not in kinds:
            return None
        return {"path": rel, "kind": "concept"} if paths_only else _concept_entry(rel, document[0])
    if kinds is not None and "file" not in kinds:
        return None
    if paths_only:
        return {"path": rel, "kind": "file"}
    return {"kind": "file", "path": rel, "name": name, "bytes": (root / rel).stat().st_size if size is None else size}


def _entry(root: Path, p: Path, listing: _Listing) -> dict:
    """Annotated listing entry for any path — dir / structural doc / concept / file."""
    rel = p.relative_to(root).as_posix()
    if p.is_dir():
        return _dir_entry(p, rel, p.name, listing)
    item = _file_entry_from_stat(root, rel, p.name, None, listing, _document.date.today())
    assert item is not None
    return item


def _visible_file_entries(
    root: Path,
    base: Path,
    base_parts: tuple[str, ...],
    show_all: bool,
    exclude_sources: bool = False,
) -> list[tuple[str, str, int]]:
    """Single-stat iterative sorted-child DFS returning ``(rel, name, st_size)`` in exact
    component-wise path order, matching ``sorted(base.rglob("*"))`` for regular files reached
    without symlinks outside private/hidden (and optionally ``sources/``) subtrees."""
    def refused(parts: tuple[str, ...]) -> bool:
        return (
            _private(parts)
            or (not show_all and any(part.startswith(".") for part in parts))
            or (exclude_sources and bool(parts) and parts[0] == "sources")
        )

    if os.path.islink(root) or refused(base_parts):
        return []
    found: list[tuple[str, str, int]] = []
    base_rel = "/".join(base_parts)

    def _open_frame(dir_path: str, cur_rel: str, parts: tuple[str, ...]):
        try:
            with os.scandir(dir_path) as it:
                children = list(it)
        except OSError:
            return None
        children.sort(key=lambda c: c.name)
        is_root = not parts
        in_sources_inbox = len(parts) == 2 and parts[0].lower() == "sources" and parts[1].lower() == "inbox"
        return (cur_rel, parts, is_root, in_sources_inbox, iter(children))

    first_frame = _open_frame(os.fspath(base), base_rel, base_parts)
    if first_frame is None:
        return []
    stack = [first_frame]
    while stack:
        cur_rel, parts, is_root, in_sources_inbox, child_iter = stack[-1]
        for child in child_iter:
            cname = child.name
            if cname[0] == ".":
                if not show_all:
                    continue
                clow = cname.lower()
                if clow in PRIVATE_COMPONENTS or (is_root and clow == ".okf"):
                    continue
            if in_sources_inbox and cname.lower() != "intake":
                continue
            if is_root and exclude_sources and cname == "sources":
                continue
            try:
                if child.is_symlink():
                    continue
                crel = f"{cur_rel}/{cname}" if cur_rel else cname
                if child.is_dir(follow_symlinks=False):
                    sub_frame = _open_frame(child.path, crel, (*parts, cname))
                    if sub_frame is not None:
                        stack.append(sub_frame)
                        break
                else:
                    st = child.stat(follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        found.append((crel, cname, st.st_size))
            except OSError:
                continue
        else:
            stack.pop()
    return found


def _visible_files(root: Path, base: Path, show_all: bool) -> list[Path]:
    """The files ``list_dir`` shows of ``sorted(base.rglob("*"))``."""
    base_parts = base.relative_to(root).parts
    return [root / rel for rel, _name, _size in _visible_file_entries(root, base, base_parts, show_all)]


def _list_from_listing(
    listing: _Listing,
    base_parts: tuple[str, ...],
    show_all: bool,
    kinds: frozenset[str],
    paths_only: bool,
    today: date,
) -> list[dict]:
    """Serve recursive concept (and non-sources doc) listings directly from ``_Listing`` without
    walking disk, preserving component-wise path order, hidden/private filtering, and symlink checks."""
    if os.path.islink(listing.root):
        return []
    if _private(base_parts) or (not show_all and any(part.startswith(".") for part in base_parts)):
        return []
    prefix = "/".join(base_parts) + "/" if base_parts else ""
    want_concepts = "concept" in kinds
    want_docs = "doc" in kinds

    def visible(rel: str) -> bool:
        if prefix and not rel.startswith(prefix):
            return False
        if not show_all and (rel.startswith(".") or "/." in rel):
            return False
        if (rel.startswith(".") or "/." in rel or rel[:8].lower() == "sources/") and _private(tuple(rel.split("/"))):
            return False
        return True

    doc_items: list[tuple[list[str], str]] = (
        [(rel.split("/"), rel) for rel in listing.docs if visible(rel)] if want_docs else []
    )
    out: list[dict] = []
    di = 0
    dn = len(doc_items)

    def emit_doc(rel: str) -> None:
        if paths_only:
            out.append({"path": rel, "kind": "doc"})
        else:
            out.append(_doc_entry(rel, rel.rsplit("/", 1)[-1]))

    if want_concepts:
        for rel in listing.concepts:
            if not visible(rel):
                continue
            if di < dn:
                rp = rel.split("/")
                while di < dn and doc_items[di][0] < rp:
                    emit_doc(doc_items[di][1])
                    di += 1
            if paths_only:
                out.append({"path": rel, "kind": "concept"})
            else:
                entry = listing.concept_entry(rel, today)
                if entry is not None:
                    out.append(entry)
    while di < dn:
        emit_doc(doc_items[di][1])
        di += 1
    return out


def list_dir(
    root: Path,
    subdir: str | None = None,
    recursive: bool = False,
    show_all: bool = False,
    *,
    kinds: Collection[str] | None = None,
    paths_only: bool = False,
    exclude_sources: bool = False,
) -> list[dict]:
    """Faithful `ls` of a path inside the bundle: ALL entries at that level, name-sorted.

    Aligns with shell `ls`: lists every entry (dirs + files), hides dotfiles unless
    show_all (`-a`), recurses with recursive (`-R`). Each entry is annotated by kind —
    dir (concept count + index-meta description), doc (SCHEMA/purpose/log/index),
    concept (frontmatter), or file (size) — and only what is never served is left out
    (``_private``). `ls` is the
    structural view; search/grep/health are the concept-semantic view (those still
    exclude sources/ and .okf/).
    """
    kind_set: frozenset[str] | None = None
    if kinds is not None:
        kind_set = frozenset(kinds)
        if not kind_set or not kind_set <= VALID_LS_KINDS:
            unknown = sorted(kind_set - VALID_LS_KINDS)
            detail = ", ".join(unknown) if unknown else "empty"
            raise ValueError(f"invalid kind: {detail}")
    if subdir and Path(subdir).is_absolute():
        raise ValueError("absolute paths are not bundle-relative")
    base = root if not subdir else safe_resolve(root, subdir)
    base_parts = () if not subdir else base.relative_to(root.resolve()).parts
    listing = _derived(_read_snapshot(root), _Listing)
    today = _document.date.today()

    if exclude_sources and base_parts and base_parts[0] == "sources":
        return []
    if base.is_file():
        if base_parts:
            item = _file_entry_from_stat(
                root, "/".join(base_parts), base.name, None, listing, today,
                kinds=kind_set, paths_only=paths_only,
            )
            return [item] if item is not None else []
        item = _entry(root, base, listing)
        if kind_set is not None and item["kind"] not in kind_set:
            return []
        return [{"path": item["path"], "kind": item["kind"]}] if paths_only else [item]
    if not base.is_dir():
        return []

    if recursive:
        if kind_set is not None:
            if kind_set == frozenset({"dir"}):
                return []
            base_rel = "/".join(base_parts)
            is_case_alias = (
                bool(base_rel)
                and base_rel not in listing._dir_paths
                and base_rel.lower() in listing._dir_paths_lower
            )
            if not is_case_alias and (
                kind_set == frozenset({"concept"})
                or (exclude_sources and kind_set <= frozenset({"concept", "doc"}))
            ):
                return _list_from_listing(listing, base_parts, show_all, kind_set, paths_only, today)
        out: list[dict] = []
        for rel, name, size in _visible_file_entries(root, base, base_parts, show_all, exclude_sources):
            entry = _file_entry_from_stat(
                root, rel, name, size, listing, today, kinds=kind_set, paths_only=paths_only,
            )
            if entry is not None:
                out.append(entry)
        return out

    def inside(path: Path) -> bool:
        try:
            path.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            return False
        return True

    # A child is one name below ``base``: it traverses a symlink or resolves outside the root
    # only where ``base`` does, or when it is a symlink itself. ``safe_resolve`` already checked
    # symlink components for non-empty ``subdir``.
    if (not subdir and has_symlink_component(root, base)) or not inside(base):
        return []

    with os.scandir(base) as it:
        children = sorted(it, key=lambda c: c.name)

    base_rel = "/".join(base_parts)
    out = []
    for child in children:
        name = child.name
        if not show_all and name.startswith("."):
            continue
        parts = (*base_parts, name)
        if _private(parts) or (exclude_sources and parts[0] == "sources") or child.is_symlink():
            continue
        rel = f"{base_rel}/{name}" if base_rel else name
        if child.is_dir(follow_symlinks=False):
            if kind_set is not None and "dir" not in kind_set:
                continue
            if paths_only:
                out.append({"path": rel + "/", "kind": "dir"})
            else:
                out.append(_dir_entry(root / rel, rel, name, listing))
        else:
            size = (
                None
                if _is_md_name(name) or paths_only or (kind_set is not None and "file" not in kind_set)
                else child.stat(follow_symlinks=False).st_size
            )
            entry = _file_entry_from_stat(
                root, rel, name, size, listing, today, kinds=kind_set, paths_only=paths_only,
            )
            if entry is not None:
                out.append(entry)
    return out


_GREP_B3 = 8192
_GREP_B2 = 4096
_GREP_B1 = 1024
_GREP_M3 = _GREP_B3 - 1
_GREP_M2 = _GREP_B2 - 1
_GREP_M1 = _GREP_B1 - 1
_GREP_HASH_M1 = 2654435761
_GREP_HASH_M2 = 2246822519
_GREP_COMPACT_DOCS = 64
_GREP_MAX_EXACT = 32
_GREP_MAX_LIT_LEN = 256
_GREP_AST_BUDGET = 256
_GREP_MAX_REPEAT_EXPAND = 8
_GREP_MAX_RANGE_SPAN = 3
_GREP_MAX_TRIGRAM_PROBES = 32

_RP_LITERAL = getattr(_re_parser, "LITERAL", None)
_RP_IN = getattr(_re_parser, "IN", None)
_RP_NEGATE = getattr(_re_parser, "NEGATE", None)
_RP_RANGE = getattr(_re_parser, "RANGE", None)
_RP_SUBPATTERN = getattr(_re_parser, "SUBPATTERN", None)
_RP_ATOMIC_GROUP = getattr(_re_parser, "ATOMIC_GROUP", None)
_RP_BRANCH = getattr(_re_parser, "BRANCH", None)
_RP_MAX_REPEAT = getattr(_re_parser, "MAX_REPEAT", None)
_RP_MIN_REPEAT = getattr(_re_parser, "MIN_REPEAT", None)
_RP_POSSESSIVE_REPEAT = getattr(_re_parser, "POSSESSIVE_REPEAT", None)
_RP_ASSERT = getattr(_re_parser, "ASSERT", None)
_RP_REPEATS = tuple(op for op in (_RP_MAX_REPEAT, _RP_MIN_REPEAT, _RP_POSSESSIVE_REPEAT) if op is not None)


def _build_fold_table() -> tuple[dict[int, str], re.Pattern[str]]:
    """Build a 1-to-1 canonical character map covering every Python ``re.IGNORECASE`` equivalence
    class (including ``İ`` U+0130, ``ı`` U+0131, ``ſ`` U+017F, ``K`` U+212A, and Greek/Cyrillic
    extra-case groups) so ``len(_fold_icase(s)) == len(s)`` and ``splitlines()`` aligns 1:1."""
    tbl: dict[int, str]
    cand_triggers: set[int] = set()
    if _re_casefix is not None and _re_sre is not None:
        parent: dict[int, int] = {}

        def find(x: int) -> int:
            while parent.get(x, x) != x:
                parent[x] = parent.get(parent[x], parent[x])
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                if ra < rb:
                    parent[rb] = ra
                else:
                    parent[ra] = rb

        extra_cases = getattr(_re_casefix, "_EXTRA_CASES", {})
        for base, extras in extra_cases.items():
            cand_triggers.add(base)
            for e in extras:
                cand_triggers.add(e)
                union(base, e)
                union(base, _re_sre.unicode_tolower(e))
        tbl = {x: chr(find(x)) for x in list(parent) if x != find(x)}
        tbl[0x130] = chr(find(_re_sre.unicode_tolower(0x130)))  # İ -> i (avoids 2-char 'i\u0307')
    else:  # pragma: no cover - fallback when private stdlib casefix is absent
        tbl = {
            0x130: "i", 0x131: "i", 0x17F: "s", 0x3BC: "\u00B5", 0x3B9: "\u0345",
            0x1FBE: "\u0345", 0x1FD3: "\u0390", 0x1FE3: "\u03B0", 0x3D0: "\u03B2",
            0x3F5: "\u03B5", 0x3D1: "\u03B8", 0x3F0: "\u03BA", 0x3D6: "\u03C0",
            0x3F1: "\u03C1", 0x3C3: "\u03C2", 0x3D5: "\u03C6", 0x1C80: "\u0432",
            0x1C81: "\u0434", 0x1C82: "\u043E", 0x1C83: "\u0441", 0x1C84: "\u0442",
            0x1C85: "\u0442", 0x1C86: "\u044A", 0x1C87: "\u0463", 0x1C88: "\uA64B",
            0xFB06: "\uFB05", 0x1E9B: "\u1E61",
        }
    cand_triggers.update(tbl.keys())
    for cp in list(cand_triggers):
        ch = chr(cp)
        for variant in (ch.upper(), ch.title(), ch.lower()):
            if len(variant) == 1:
                cand_triggers.add(ord(variant))
    triggers = sorted(
        chr(cp)
        for cp in cand_triggers
        if chr(cp).lower() != chr(cp).translate(tbl).lower().translate(tbl)
    )
    pattern = re.compile("[" + "".join(re.escape(c) for c in triggers) + "]") if triggers else re.compile(r"(?!)")
    return tbl, pattern


_FOLD_TBL, _EXTRA_FOLD_RE = _build_fold_table()


def _fold_icase(s: str) -> str:
    """1-to-1 ``re.IGNORECASE`` canonical fold preserving length and ``splitlines()`` boundaries."""
    if not s or s.isascii() or not _EXTRA_FOLD_RE.search(s):
        return s.lower()
    return s.translate(_FOLD_TBL).lower().translate(_FOLD_TBL)


def _iter_bits(mask: int):
    while mask:
        low = mask & -mask
        yield low.bit_length() - 1
        mask ^= low


# Conservative Boolean literal expressions extracted from a regex AST:
#   None -> TRUE (fail-open: no literal filter)
#   ("L", folded_literal) -> non-empty folded substring required on the matching line
#   ("A", (expr, ...)) -> logical AND
#   ("O", (expr, ...)) -> logical OR
def _expr_and(items: list) -> object:
    flat: list = []
    seen: set = set()
    for it in items:
        if it is None:
            continue
        if it[0] == "A":
            for sub in it[1]:
                if sub not in seen:
                    seen.add(sub)
                    flat.append(sub)
        elif it not in seen:
            seen.add(it)
            flat.append(it)
    if not flat:
        return None
    if len(flat) == 1:
        return flat[0]
    return ("A", tuple(flat))


def _expr_or(items: list) -> object:
    flat: list = []
    seen: set = set()
    for it in items:
        if it is None:
            return None
        if it[0] == "O":
            for sub in it[1]:
                if sub not in seen:
                    seen.add(sub)
                    flat.append(sub)
        elif it not in seen:
            seen.add(it)
            flat.append(it)
    if not flat:
        return None
    if len(flat) == 1:
        return flat[0]
    return ("O", tuple(flat))


def _expr_from_exact(exact: tuple[str, ...] | None) -> object:
    if exact is None:
        return None
    lits: list = []
    for s in exact:
        fs = _fold_icase(s)
        if not fs:
            return None
        lits.append(("L", fs))
    return _expr_or(lits)


def _eval_regex_seq(
    seq,
    init_run: tuple[str, ...],
    budget: list[int],
) -> tuple[tuple[str, ...] | None, object]:
    """Sound abstract interpreter over a ``re._parser`` AST sequence.

    Invariant:
      - If ``whole_exact`` is not None, every string matched by ``init_run + seq`` (after
        ``_fold_icase``) is in ``whole_exact`` and ``required_expr`` is None.
      - Otherwise ``required_expr`` is a sound necessary ``LiteralExpr`` for every line matching
        ``init_run + seq`` (or None for TRUE).
    """
    whole = True
    run: tuple[str, ...] | None = init_run
    reqs: list = []

    def break_run() -> None:
        nonlocal whole, run
        if run is not None:
            e = _expr_from_exact(run)
            if e is not None:
                reqs.append(e)
        whole = False
        run = ("",)

    for op, av in seq:
        budget[0] -= 1
        if budget[0] <= 0:
            return None, None
        if op == _RP_LITERAL:
            ch = chr(av)
            if run is not None and all(len(s) < _GREP_MAX_LIT_LEN for s in run):
                run = tuple(s + ch for s in run)
            else:
                break_run()
                run = (ch,)
        elif op == _RP_IN:
            if av and av[0][0] != _RP_NEGATE:
                chars: list[str] | None = []
                for sop, sav in av:
                    if sop == _RP_LITERAL:
                        chars.append(chr(sav))
                    elif sop == _RP_RANGE and (sav[1] - sav[0]) <= _GREP_MAX_RANGE_SPAN:
                        for cp in range(sav[0], sav[1] + 1):
                            chars.append(chr(cp))
                    else:
                        chars = None
                        break
                if chars:
                    uniq = tuple(dict.fromkeys(_fold_icase(c) for c in chars))
                    if (
                        run is not None
                        and len(run) * len(uniq) <= _GREP_MAX_EXACT
                        and all(len(s) < _GREP_MAX_LIT_LEN for s in run)
                    ):
                        run = tuple(a + b for a in run for b in uniq)
                        continue
            break_run()
        elif op == _RP_SUBPATTERN or (op == _RP_ATOMIC_GROUP and _RP_ATOMIC_GROUP is not None):
            body = av[3] if op == _RP_SUBPATTERN else av
            sub_ex, sub_req = _eval_regex_seq(body, run if run is not None else ("",), budget)
            if budget[0] <= 0:
                return None, None
            if sub_ex is not None:
                run = sub_ex
            else:
                if sub_req is not None:
                    reqs.append(sub_req)
                whole = False
                run = ("",)
        elif op == _RP_BRANCH:
            branches = av[1]
            if not branches:
                break_run()
                continue
            cur_prefix = run if run is not None else ("",)
            b_exact_all: list[str] | None = []
            b_exprs: list = []
            for br in branches:
                be, breq = _eval_regex_seq(br, cur_prefix, budget)
                if budget[0] <= 0:
                    return None, None
                if be is not None:
                    b_exprs.append(_expr_from_exact(be))
                    if b_exact_all is not None and len(b_exact_all) + len(be) <= _GREP_MAX_EXACT:
                        b_exact_all.extend(be)
                    else:
                        b_exact_all = None
                else:
                    b_exprs.append(breq)
                    b_exact_all = None
            if b_exact_all is not None:
                run = tuple(dict.fromkeys(b_exact_all))
            else:
                bo = _expr_or(b_exprs)
                if bo is not None:
                    reqs.append(bo)
                whole = False
                run = ("",)
        elif op in _RP_REPEATS:
            min_c, max_c, sub = av
            if min_c == 0 and max_c == 1:
                sub_ex, _sub_req = _eval_regex_seq(sub, ("",), budget)
                if budget[0] <= 0:
                    return None, None
                if (
                    run is not None
                    and sub_ex is not None
                    and len(run) * (len(sub_ex) + 1) <= _GREP_MAX_EXACT
                    and all(len(a) + len(b) <= _GREP_MAX_LIT_LEN for a in run for b in sub_ex)
                ):
                    run = tuple(dict.fromkeys(run + tuple(a + b for a in run for b in sub_ex)))
                else:
                    break_run()
            elif min_c >= 1:
                sub_ex, sub_req = _eval_regex_seq(sub, ("",), budget)
                if budget[0] <= 0:
                    return None, None
                if (
                    min_c == max_c
                    and min_c <= _GREP_MAX_REPEAT_EXPAND
                    and sub_ex is not None
                    and len(sub_ex) == 1
                    and run is not None
                    and all(len(a) + len(sub_ex[0]) * min_c <= _GREP_MAX_LIT_LEN for a in run)
                ):
                    rep = sub_ex[0] * min_c
                    run = tuple(a + rep for a in run)
                elif (
                    sub_ex is not None
                    and len(sub_ex) == 1
                    and run is not None
                    and all(
                        len(a) + len(sub_ex[0]) * min(min_c, _GREP_MAX_REPEAT_EXPAND) <= _GREP_MAX_LIT_LEN
                        for a in run
                    )
                ):
                    rep = sub_ex[0] * min(min_c, _GREP_MAX_REPEAT_EXPAND)
                    run = tuple(a + rep for a in run)
                    break_run()
                else:
                    break_run()
                    e = _expr_from_exact(sub_ex) if sub_ex is not None else sub_req
                    if e is not None:
                        reqs.append(e)
            else:
                break_run()
        elif op == _RP_ASSERT:
            break_run()
            sub_ex, sub_req = _eval_regex_seq(av[1], ("",), budget)
            if budget[0] <= 0:
                return None, None
            e = _expr_from_exact(sub_ex) if sub_ex is not None else sub_req
            if e is not None:
                reqs.append(e)
        else:
            break_run()

    if whole and run is not None:
        return run, None
    if run is not None:
        e = _expr_from_exact(run)
        if e is not None:
            reqs.append(e)
    return None, _expr_and(reqs)


def _compile_literal_expr(pattern: str, fixed: bool = False) -> object:
    """Compile a sound necessary ``LiteralExpr`` for ``pattern`` (or ``None`` when unconstrained)."""
    if fixed:
        fs = _fold_icase(pattern)
        return ("L", fs) if fs else None
    if _re_parser is None:
        return None
    try:
        parsed = _re_parser.parse(pattern, re.IGNORECASE)
    except Exception:
        return None
    budget = [_GREP_AST_BUDGET]
    whole_ex, req = _eval_regex_seq(parsed, ("",), budget)
    if budget[0] <= 0:
        return None
    if whole_ex is not None:
        return _expr_from_exact(whole_ex)
    return req


def _eval_expr_text(expr: object, folded: str) -> bool:
    if expr is None:
        return True
    kind = expr[0]
    if kind == "L":
        return expr[1] in folded
    if kind == "A":
        return all(_eval_expr_text(sub, folded) for sub in expr[1])
    if kind == "O":
        return any(_eval_expr_text(sub, folded) for sub in expr[1])
    return True


@dataclass(frozen=True)
class _GrepBitset:
    """Immutable pure-data bit-sliced n-gram index over ``n_docs`` raw concept texts (frontmatter + body).

    Holds zero references to ``_Snapshot`` or ``_GrepIndex`` so sharing across pulls never pins old snapshots.
    """

    n_docs: int
    all_mask: int
    cols3: tuple[int, ...]
    cols2: tuple[int, ...]
    cols1: tuple[int, ...]
    extra_fold_mask: int

    def mask_for_literal(self, folded_lit: str) -> int:
        if self.n_docs == 0:
            return 0
        if not folded_lit:
            return self.all_mask
        ords = [ord(c) for c in folded_lit]
        n = len(ords)
        mask = self.all_mask
        if n >= 3:
            cols3 = self.cols3
            m3 = _GREP_M3
            limit = n - 2
            step = 1 if limit <= _GREP_MAX_TRIGRAM_PROBES else max(1, limit // _GREP_MAX_TRIGRAM_PROBES)
            for i in range(0, limit, step):
                h = (
                    (((ords[i] * _GREP_HASH_M1) & 0xFFFFFFFF) ^ ((ords[i + 1] * _GREP_HASH_M2) & 0xFFFFFFFF))
                    ^ ords[i + 2]
                ) & m3
                mask &= cols3[h]
                if not mask:
                    return 0
            if n <= 4:
                cols2 = self.cols2
                m2 = _GREP_M2
                for i in range(n - 1):
                    h = (((ords[i] * _GREP_HASH_M1) & 0xFFFFFFFF) ^ ords[i + 1]) & m2
                    mask &= cols2[h]
                    if not mask:
                        return 0
        elif n == 2:
            h = (((ords[0] * _GREP_HASH_M1) & 0xFFFFFFFF) ^ ords[1]) & _GREP_M2
            mask &= self.cols2[h]
            if not mask:
                return 0
        cols1 = self.cols1
        m1 = _GREP_M1
        for cp in ords:
            if cp >= 128:
                mask &= cols1[((cp * _GREP_HASH_M1) & 0xFFFFFFFF) & m1]
                if not mask:
                    return 0
        return mask

    def eval_expr_mask(self, expr: object) -> int:
        if self.n_docs == 0:
            return 0
        if expr is None:
            return self.all_mask
        kind = expr[0]
        if kind == "L":
            return self.mask_for_literal(expr[1])
        if kind == "A":
            m = self.all_mask
            for sub in expr[1]:
                m &= self.eval_expr_mask(sub)
                if not m:
                    return 0
            return m
        if kind == "O":
            m = 0
            for sub in expr[1]:
                m |= self.eval_expr_mask(sub)
                if m == self.all_mask:
                    return m
            return m
        return self.all_mask


def _empty_grep_bitset() -> _GrepBitset:
    return _GrepBitset(0, 0, (), (), (), 0)


def _build_grep_bitset_py(texts: list[str]) -> _GrepBitset:
    """Exact pure-Python builder for ``_GrepBitset`` (bit-identical to ``_build_grep_bitset_np``)."""
    n_docs = len(texts)
    if not n_docs:
        return _empty_grep_bitset()
    cols3 = [0] * _GREP_B3
    cols2 = [0] * _GREP_B2
    cols1 = [0] * _GREP_B1
    extra_mask = 0
    m3, m2, m1 = _GREP_M3, _GREP_M2, _GREP_M1
    hm1, hm2 = _GREP_HASH_M1, _GREP_HASH_M2
    for doc, raw in enumerate(texts):
        if not raw:
            continue
        bit = 1 << doc
        if raw.isascii():
            folded = raw.lower()
            has_non_ascii = False
        else:
            if _EXTRA_FOLD_RE.search(raw):
                extra_mask |= bit
                folded = raw.translate(_FOLD_TBL).lower().translate(_FOLD_TBL)
            else:
                folded = raw.lower()
            has_non_ascii = True
        ords = [ord(c) for c in folded]
        n = len(ords)
        if n >= 3:
            for i in range(n - 2):
                h = ((((ords[i] * hm1) & 0xFFFFFFFF) ^ ((ords[i + 1] * hm2) & 0xFFFFFFFF)) ^ ords[i + 2]) & m3
                cols3[h] |= bit
        if n >= 2:
            for i in range(n - 1):
                h = (((ords[i] * hm1) & 0xFFFFFFFF) ^ ords[i + 1]) & m2
                cols2[h] |= bit
        if has_non_ascii:
            for cp in ords:
                if cp >= 128:
                    cols1[((cp * hm1) & 0xFFFFFFFF) & m1] |= bit
    return _GrepBitset(n_docs, (1 << n_docs) - 1, tuple(cols3), tuple(cols2), tuple(cols1), extra_mask)


def _build_grep_bitset_np(texts: list[str]) -> _GrepBitset:
    """Vectorized NumPy builder for ``_GrepBitset`` (cache-friendly ``(n_bytes, B)`` transpose)."""
    n_docs = len(texts)
    if not n_docs:
        return _empty_grep_bitset()
    assert _np is not None
    n_bytes = (n_docs + 7) // 8
    g3 = _np.zeros((n_bytes, _GREP_B3), dtype=_np.uint8)
    g2 = _np.zeros((n_bytes, _GREP_B2), dtype=_np.uint8)
    g1 = _np.zeros((n_bytes, _GREP_B1), dtype=_np.uint8)
    extra_ba = bytearray(n_bytes)

    hm1 = _np.uint32(_GREP_HASH_M1)
    hm2 = _np.uint32(_GREP_HASH_M2)
    m3_u = _np.uint32(_GREP_M3)
    m2_u = _np.uint32(_GREP_M2)
    m1_u = _np.uint32(_GREP_M1)
    s3 = _np.zeros(_GREP_B3, dtype=_np.uint8)
    s2 = _np.zeros(_GREP_B2, dtype=_np.uint8)
    s1 = _np.zeros(_GREP_B1, dtype=_np.uint8)

    with _np.errstate(over="ignore"):
        for doc, raw in enumerate(texts):
            if not raw:
                continue
            byte_off = doc >> 3
            bit_val = _np.uint8(1 << (doc & 7))
            if raw.isascii():
                folded = raw.lower()
                arr = _np.frombuffer(folded.encode("ascii"), dtype=_np.uint8).astype(_np.uint32)
                has_non_ascii = False
            else:
                if _EXTRA_FOLD_RE.search(raw):
                    extra_ba[byte_off] |= 1 << (doc & 7)
                    folded = raw.translate(_FOLD_TBL).lower().translate(_FOLD_TBL)
                else:
                    folded = raw.lower()
                buf16 = folded.encode("utf-16-le")
                if len(buf16) == 2 * len(folded):
                    arr = _np.frombuffer(buf16, dtype=_np.uint16).astype(_np.uint32)
                else:
                    arr = _np.frombuffer(folded.encode("utf-32-le"), dtype=_np.uint32)
                has_non_ascii = True
            n = arr.size
            if n >= 3:
                h3 = (((arr[:-2] * hm1) ^ (arr[1:-1] * hm2)) ^ arr[2:]) & m3_u
                s3.fill(0)
                s3[h3] = bit_val
                g3[byte_off] |= s3
            if n >= 2:
                h2 = ((arr[:-1] * hm1) ^ arr[1:]) & m2_u
                s2.fill(0)
                s2[h2] = bit_val
                g2[byte_off] |= s2
            if has_non_ascii:
                non_asc = arr[arr >= 128]
                if non_asc.size:
                    h1 = (non_asc * hm1) & m1_u
                    s1.fill(0)
                    s1[h1] = bit_val
                    g1[byte_off] |= s1

    g3t = _np.ascontiguousarray(g3.T)
    del g3
    cols3 = tuple(int.from_bytes(g3t[i].data, "little") for i in range(_GREP_B3))
    del g3t
    g2t = _np.ascontiguousarray(g2.T)
    del g2
    cols2 = tuple(int.from_bytes(g2t[i].data, "little") for i in range(_GREP_B2))
    del g2t
    g1t = _np.ascontiguousarray(g1.T)
    del g1
    cols1 = tuple(int.from_bytes(g1t[i].data, "little") for i in range(_GREP_B1))
    del g1t
    extra_mask = int.from_bytes(extra_ba, "little")
    return _GrepBitset(n_docs, (1 << n_docs) - 1, cols3, cols2, cols1, extra_mask)


def _build_grep_bitset(texts: list[str]) -> _GrepBitset:
    if _np is not None and len(texts) >= 16:
        return _build_grep_bitset_np(texts)
    return _build_grep_bitset_py(texts)


def _previous_derived(snapshot: _Snapshot, builder):
    """Walk at most two weak ``basis`` hops to locate a reusable derived index for ``builder``."""
    ref = snapshot.basis
    for _ in range(2):
        if ref is None:
            return None
        cand = ref()
        if cand is None:
            return None
        found = cand.derived.get(builder)
        if found is not None:
            return found
        ref = cand.basis
    return None


class _GrepIndex:
    """Per-snapshot bit-sliced n-gram prefilter for ``grep()`` with Base+Overlay pull reuse."""

    def __init__(self, snapshot: _Snapshot) -> None:
        self.records = snapshot.records
        self.n_docs = len(self.records)
        previous = _previous_derived(snapshot, _GrepIndex)

        if previous is not None and previous.n_docs > 0 and self.n_docs > 0:
            prev_by_id = {id(rec): i for i, rec in enumerate(previous.records)}
            prev_by_rel = {rec[1]: (i, rec[4]) for i, rec in enumerate(previous.records)}
            prev_to_new = array("i", [-1]) * previous.n_docs
            changed_new: list[int] = []
            for nd, rec in enumerate(self.records):
                pi = prev_by_id.get(id(rec))
                if pi is None:
                    entry = prev_by_rel.get(rec[1])
                    if entry is not None and entry[1] == rec[4]:
                        pi = entry[0]
                if pi is not None:
                    prev_to_new[pi] = nd
                else:
                    changed_new.append(nd)

            if (
                not changed_new
                and self.n_docs == previous.n_docs
                and all(nd == pi for pi, nd in enumerate(prev_to_new))
            ):
                self._base: _GrepBitset = previous._base
                self._base_to_doc: array | None = previous._base_to_doc
                self._surviving_mask: int = previous._surviving_mask
                self._no_shift: bool = previous._no_shift
                self._overlay: _GrepBitset | None = previous._overlay
                self._overlay_docs: tuple[int, ...] = previous._overlay_docs
                self.extra_fold_mask: int = previous.extra_fold_mask
                return

            base_bs = previous._base
            old_b2d = previous._base_to_doc
            new_b2d = array("i", [-1]) * base_bs.n_docs
            surviving_ba = bytearray((base_bs.n_docs + 7) // 8)
            dead_base = 0
            no_shift = self.n_docs == base_bs.n_docs
            for bd in range(base_bs.n_docs):
                pd = bd if old_b2d is None else old_b2d[bd]
                nd = prev_to_new[pd] if pd >= 0 else -1
                if nd >= 0:
                    new_b2d[bd] = nd
                    surviving_ba[bd >> 3] |= 1 << (bd & 7)
                    if nd != bd:
                        no_shift = False
                else:
                    dead_base += 1
            surviving_ov = [prev_to_new[pd] for pd in previous._overlay_docs if prev_to_new[pd] >= 0]
            ov_docs = tuple(sorted((*surviving_ov, *changed_new)))
            if len(ov_docs) <= _GREP_COMPACT_DOCS and dead_base <= _GREP_COMPACT_DOCS:
                self._base = base_bs
                self._base_to_doc = new_b2d
                self._surviving_mask = int.from_bytes(surviving_ba, "little")
                self._no_shift = no_shift
                self._overlay_docs = ov_docs
                self._overlay = _build_grep_bitset([self.records[d][4] for d in ov_docs]) if ov_docs else None
                # Recompute extra_fold_mask in current snapshot's doc index space
                ef_mask = 0
                base_ef = base_bs.extra_fold_mask & self._surviving_mask
                if no_shift:
                    ef_mask = base_ef
                else:
                    for bd in _iter_bits(base_ef):
                        ef_mask |= 1 << new_b2d[bd]
                if self._overlay is not None and self._overlay.extra_fold_mask:
                    for od in _iter_bits(self._overlay.extra_fold_mask):
                        ef_mask |= 1 << ov_docs[od]
                self.extra_fold_mask = ef_mask
                return

        self._base = _build_grep_bitset([rec[4] for rec in self.records])
        self._base_to_doc = None
        self._surviving_mask = self._base.all_mask
        self._no_shift = True
        self._overlay = None
        self._overlay_docs = ()
        self.extra_fold_mask = self._base.extra_fold_mask

    def candidate_docs(self, expr: object) -> list[int]:
        if self.n_docs == 0:
            return []
        if expr is None:
            return list(range(self.n_docs))
        base_mask = self._base.eval_expr_mask(expr) & self._surviving_mask
        if self._no_shift:
            base_docs = list(_iter_bits(base_mask))
        else:
            b2d = self._base_to_doc
            assert b2d is not None
            base_docs = [b2d[bd] for bd in _iter_bits(base_mask)]
        if self._overlay is None:
            return base_docs
        ov_mask = self._overlay.eval_expr_mask(expr)
        if not ov_mask:
            return base_docs
        ov_docs = [self._overlay_docs[od] for od in _iter_bits(ov_mask)]
        return _merge_sorted_by_doc(base_docs, ov_docs)


def grep(root: Path, pattern: str, subdir: str | None = None, fixed: bool = False) -> list[dict]:
    # fixed=True → literal search (paths like `](../x.md)` are full of regex metachars).
    # Invalid regex raises re.error here; the caller (service) maps it to HTTP 400.
    rx = re.compile(re.escape(pattern) if fixed else pattern, re.IGNORECASE)
    snapshot = _read_snapshot(root)
    records = snapshot.records
    if not records:
        return []
    expr = _compile_literal_expr(pattern, fixed=fixed)
    hits: list[dict] = []
    if expr is None:
        for _path, rel, _frontmatter, _body, text in records:
            if not _in_dir(rel, subdir):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append({"path": rel, "line": n, "text": line.strip()})
        return hits
    gidx = _derived(snapshot, _GrepIndex)
    extra_mask = gidx.extra_fold_mask
    for doc in gidx.candidate_docs(expr):
        _path, rel, _frontmatter, _body, text = records[doc]
        if not _in_dir(rel, subdir):
            continue
        folded = (
            text.translate(_FOLD_TBL).lower().translate(_FOLD_TBL)
            if ((extra_mask >> doc) & 1)
            else text.lower()
        )
        if not _eval_expr_text(expr, folded):
            continue
        for n, (line, fline) in enumerate(zip(text.splitlines(), folded.splitlines(), strict=True), 1):
            if _eval_expr_text(expr, fline) and rx.search(line):
                hits.append({"path": rel, "line": n, "text": line.strip()})
    return hits


_LATIN_CJK_BOUNDARY = re.compile(rf"(?<=[a-z0-9])(?=[{_CJK}])|(?<=[{_CJK}])(?=[a-z0-9])")
_NORM_TOKEN_RE = re.compile(rf"[a-z0-9]+|[{_CJK}]+")
_CJK_GE3_RE = re.compile(rf"[{_CJK}]{{3,}}")
_CJK_RUN_RE = re.compile(rf"[{_CJK}]+")
_CJK_LO = 0x4E00
_CJK_HI = 0x9FFF
_CJK_SPAN = _CJK_HI - _CJK_LO + 1
_ALNUM_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
_LATIN_TERM_RE = re.compile(r"[a-z0-9]+")
_LATIN_PHRASE_RE = re.compile(r"[a-z0-9]+(?: [a-z0-9]+)+")
_CJK_BIGRAM_RE = re.compile(rf"[{_CJK}]{{2}}")
_COMPOUND_ID_RE = re.compile(r"[A-Za-z0-9]+(?:[_-][A-Za-z0-9]+)+")
_CAMEL_BOUNDARY_RE = re.compile(r"[a-z][A-Z]|[A-Z0-9][A-Z][a-z]")
_CAMEL_WORD_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z0-9]*(?:[a-z][A-Z]|[A-Z0-9][A-Z][a-z])[A-Za-z0-9]*(?![A-Za-z0-9])"
)
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z0-9])(?=[A-Z][a-z])")
_BOOLEAN_OPERATORS = frozenset(("OR", "AND"))
_RRF_LEX_SCORE_FLOOR = 0.05  # exclude ubiquitous-prefix tail noise (<5% of top non-phrase score) from RRF lexical input
_VECTOR_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aiwiki-embed")


def _strip_boolean_operators(query: str) -> tuple[str, bool]:
    """Strip standalone all-caps boolean operators (``OR``/``AND``) flanked by searchable tokens.

    Preserves single-token queries, leading/trailing operators, lowercase/mixed-case prose
    (``or``/``and``), attached identifiers (``test_OR_prod``), and non-boolean queries verbatim.
    """
    if not query:
        return query, False
    raw = query if query.isascii() else unicodedata.normalize("NFKC", query)
    if "OR" not in raw and "AND" not in raw:
        return query, False
    parts = raw.split()
    if len(parts) < 3 or not any(p in _BOOLEAN_OPERATORS for p in parts):
        return query, False
    operands = [
        i
        for i, p in enumerate(parts)
        if p not in _BOOLEAN_OPERATORS and _NORM_TOKEN_RE.search(p.lower())
    ]
    if len(operands) < 2:
        return query, False
    first_op, last_op = operands[0], operands[-1]
    kept = [p for i, p in enumerate(parts) if not (p in _BOOLEAN_OPERATORS and first_op < i < last_op)]
    if len(kept) == len(parts):
        return query, False
    return " ".join(kept), True


def _normalize_search_text(value: object) -> str:
    """Normalize lexical separators without inventing domain-specific synonyms."""
    s = value if isinstance(value, str) else str(value)
    if not s:
        return ""
    text = s.lower() if s.isascii() else unicodedata.normalize("NFKC", s).lower()
    return " ".join(_NORM_TOKEN_RE.findall(text))


def _tokens(q: str) -> tuple[str, ...]:
    """Return ordered unique Latin tokens and CJK bigrams for explainable matching."""
    cleaned, _ = _strip_boolean_operators(q)
    normalized = _normalize_search_text(cleaned)
    toks = [w for w in re.findall(r"[a-z0-9]+", normalized) if len(w) >= 2]
    for run in re.findall(rf"[{_CJK}]+", normalized):
        if len(run) == 1:
            toks.append(run)
        for i in range(len(run) - 1):
            toks.append(run[i:i + 2])  # CJK bigrams — whitespace tokenization fails on Chinese
    return tuple(dict.fromkeys(toks))


def _sub_can_match_camel(sub: str) -> bool:
    """Whether a normalized space-separated subphrase can appear in ``camel_fields``.

    ``_camel_parts`` only splits before ``[A-Z]`` and keeps parts of length >= 2, so every part
    must be a Latin token of length >= 2 and every part after the first must start with ``[a-z]``.
    """
    parts = sub.split()
    if len(parts) < 2:
        return False
    return (
        all(len(p) >= 2 and bool(_LATIN_TERM_RE.fullmatch(p)) for p in parts)
        and all("a" <= p[0] <= "z" for p in parts[1:])
    )


def _intersect_field_masks(entries: list[tuple[array, bytes]]) -> dict[int, int]:
    """Intersect ``(docs, field_masks)`` postings in ascending DF order, keeping nonzero bitmasks."""
    if not entries or any(len(e[0]) == 0 for e in entries):
        return {}
    ordered = sorted(entries, key=lambda e: len(e[0]))
    docs0, masks0 = ordered[0]
    cand = dict(zip(docs0, masks0, strict=True))
    for docs_k, masks_k in ordered[1:]:
        if not cand:
            break
        nxt: dict[int, int] = {}
        for d, m in zip(docs_k, masks_k, strict=True):
            prev_m = cand.get(d)
            if prev_m is not None:
                cm = prev_m & m
                if cm:
                    nxt[d] = cm
        cand = nxt
    return cand


def _subphrases(q: str, full_phrase: str) -> tuple[str, ...]:
    """Compound identifiers (snake_case, kebab-case, ticket IDs) distinct from the full query phrase.

    Multi-token queries containing exact identifiers (e.g. event names or ticket keys) reward
    documents containing the exact compound phrase without inflating generic CJK substrings.
    """
    raw = unicodedata.normalize("NFKC", q)
    out: list[str] = []
    for m in _COMPOUND_ID_RE.finditer(raw):
        norm = _normalize_search_text(m.group(0))
        if " " in norm and norm != full_phrase:
            out.append(norm)
    return tuple(dict.fromkeys(out))


def _term_count(text: str, term: str) -> int:
    """Count Latin terms and space-separated Latin phrases on word boundaries; CJK bigrams remain substring matches."""
    if _LATIN_TERM_RE.fullmatch(term) or _LATIN_PHRASE_RE.fullmatch(term):
        padded = f" {text} "
        needle = f" {term} "
        if needle not in padded:
            return 0
        if f" {term} {term} " not in padded:
            return padded.count(needle)
        if " " not in term:
            return text.split().count(term)
        return len(re.findall(rf"(?<= ){re.escape(term)}(?= )", padded))
    return text.count(term)


def _field_length(text: str) -> int:
    if not text:
        return 1
    if len(text) > 2 and text[0] == " " and text[-1] == " " and text[1] != " ":
        n_tokens = text.count(" ") - 1
    else:
        n_tokens = len(text.split())
    if text.isascii():
        return max(1, n_tokens)
    extra = sum(len(run) - 2 for run in _CJK_GE3_RE.findall(text))
    return max(1, n_tokens + extra)


def _camel_parts(word: str) -> tuple[str, ...]:
    """Split a CamelCase/PascalCase/digit-to-Word identifier into lowercase parts of length >= 2."""
    parts = tuple(p.lower() for p in _CAMEL_SPLIT_RE.split(word) if len(p) >= 2)
    return parts if len(parts) >= 2 else ()


def _camel_from_nfkc(raw: str) -> str:
    it = _CAMEL_BOUNDARY_RE.finditer(raw)
    m = next(it, None)
    if m is None:
        return ""
    segs: list[str] = []
    last_end = -1
    n = len(raw)
    alnum = _ALNUM_CHARS
    while m is not None:
        pos = m.start()
        if pos >= last_end:
            left = pos
            while left > 0 and raw[left - 1] in alnum:
                left -= 1
            right = m.end()
            while right < n and raw[right] in alnum:
                right += 1
            last_end = right
            parts = _camel_parts(raw[left:right])
            if parts:
                segs.append(" ".join(parts))
        m = next(it, None)
    if not segs:
        return ""
    return " \x00 " + " \x00 ".join(segs) + " \x00 "


def _camel_field_text(value: object) -> str:
    """Space-and-NUL-padded CamelCase split segments for one field (empty when none exist).

    Kept separate from ``_SearchIndex.fields`` so splitting brand names like ``BigQuery`` or
    ``PayPal`` never pollutes ordinary word postings (``query``, ``pay``) or exact phrases.
    """
    s = value if isinstance(value, str) else str(value)
    if not s:
        return ""
    raw = s if s.isascii() else unicodedata.normalize("NFKC", s)
    return _camel_from_nfkc(raw)


def _camel_fields(rel: str, fm: dict, body: str) -> tuple[str, ...]:
    """Companion CamelCase-split searchable segments aligned with ``_SEARCH_WEIGHTS``."""
    return (
        _camel_field_text(rel.removesuffix(".md")),
        _camel_field_text(fm.get("title") or ""),
        _camel_field_text(" ".join(map(str, fm.get("aliases") or []))),
        _camel_field_text(" ".join(map(str, fm.get("tags") or []))),
        _camel_field_text(fm.get("description") or ""),
        _camel_field_text(body),
    )


def _snippet(
    body: str,
    phrase: str,
    terms: tuple[str, ...],
    width: int = 160,
    camel_fallback: bool = False,
) -> str:
    """Best-matching body line — lets the caller judge relevance without a cat."""
    best, best_rank = "", (-1, -1, -1)
    for line in body.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if not stripped:
            continue
        low = _normalize_search_text(stripped)
        if camel_fallback:
            camel = (
                ""
                if stripped.isascii() and not _CAMEL_BOUNDARY_RE.search(stripped)
                else _camel_field_text(stripped)
            )
            counts = [
                _term_count(low, term) + (_term_count(camel, term) if camel else 0)
                for term in terms
            ]
        else:
            counts = [_term_count(low, term) for term in terms]
        matched = sum(1 for count in counts if count)
        hits = sum(counts)
        rank = (1 if len(terms) > 1 and phrase and phrase in low else 0, matched, hits)
        if rank > best_rank:
            best, best_rank = stripped, rank
    return best[:width]


_SEARCH_WEIGHTS = {"path": 4.0, "title": 4.0, "aliases": 4.0, "tags": 2.0, "description": 2.0, "body": 1.0}
_IDENTITY_PHRASE_FIELDS = frozenset(("path", "title", "aliases"))
_POSTINGS_MEMO = 4096  # queried terms kept per snapshot, about 13 bytes per matching concept each
_SUBPHRASE_MEMO = 1024  # compound subphrase best-weight maps kept per snapshot
_CAMEL_POSTINGS_MEMO = 2048  # per-token camel_fields postings kept per snapshot for subphrase prefiltering
_CJK_RAW_MEMO = 512  # raw (docs, masks, counts) for hot CJK terms carried across pulls (~2 MiB)
_MEMO_TERM_CHARS = 64  # a longer term, which no word is, is scored per request: the memo's keys stay small
_INV_MAX_DOCS = 65536  # 16-bit doc_id packing ceiling for _InvertedIndex (falls back cleanly to linear scan)
_INV_COMPACT_DOCS = 256  # rebuild base _InvertedIndex once cumulative overlay or dead base docs exceed this
_MEMO_PATCH_MAX_DOCS = 64  # skip incremental _sub_memo/_raw_cjk_memo delta-patching on huge bulk pulls
_ASCII_CHARS = frozenset(chr(i) for i in range(128))


def _phrase_needle(text: str) -> str:
    """Pad a normalized phrase on Latin edges only so Latin matches whole words while CJK runs match substrings."""
    if not text:
        return ""
    left = " " if _LATIN_TERM_RE.match(text[0]) else ""
    right = " " if _LATIN_TERM_RE.match(text[-1]) else ""
    return f"{left}{text}{right}"


def _pad_field(text: str) -> str:
    return f" {text} " if text else ""


_IDX_MAGIC = b"AWIDX001"
_IDX_HEADER = struct.Struct("<8s16sI")
_IDX_REC_HEADER = struct.Struct("<16s6I12I")
_IDX_MAX_ENTRY_BYTES = 32 << 20  # sanity cap per concept entry (fail open on corruption)
_CJK_CSR_MAGIC = b"AWCK0001"
_CJK_CSR_HEADER = struct.Struct("<8s16s16sIIIIB3x")
_CJK_CSR_MAX_BYTES = 256 << 20  # sanity cap for sidecar CJK CSR cache (fail open on corruption)
_CJK_CSR_ALGO_SIG = hashlib.blake2b(
    "\0".join(
        (
            "cjk-csr-v1",
            sys.byteorder,
            unicodedata.unidata_version,
            _CJK,
            _NORM_TOKEN_RE.pattern,
            ",".join(_SEARCH_WEIGHTS.keys()),
        )
    ).encode("utf-8"),
    digest_size=16,
).digest()
_MASK_BIT_COUNTS = tuple(m.bit_count() for m in range(64))
_MASK_BIT_COUNTS_NP = _np.array(_MASK_BIT_COUNTS, dtype=_np.uint32) if _np is not None else None
_IDX_ALGO_SIG = hashlib.blake2b(
    "\0".join(
        (
            "v1",
            unicodedata.unidata_version,
            _CJK,
            _NORM_TOKEN_RE.pattern,
            _CJK_GE3_RE.pattern,
            _CAMEL_BOUNDARY_RE.pattern,
            _CAMEL_SPLIT_RE.pattern,
            ",".join(f"{k}:{v}" for k, v in _SEARCH_WEIGHTS.items()),
        )
    ).encode("utf-8"),
    digest_size=16,
).digest()


def _raw_search_inputs(rel: str, fm: dict, body: str) -> tuple[str, ...]:
    return (
        rel.removesuffix(".md"),
        str(fm.get("title") or ""),
        " ".join(map(str, fm.get("aliases") or [])),
        " ".join(map(str, fm.get("tags") or [])),
        str(fm.get("description") or ""),
        body,
    )


def _search_entry_key(raws: tuple[str, ...]) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    for rv in raws:
        b = rv.encode("utf-8", "surrogatepass")
        h.update(len(b).to_bytes(4, "little"))
        h.update(b)
    return h.digest()


def _compute_search_entry(raws: tuple[str, ...]) -> tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]:
    """Compute (fields, camel_fields, lengths) in one shared NFKC pass per field."""
    sfs: list[str] = []
    cfs: list[str] = []
    lns: list[int] = []
    for rv in raws:
        if not rv:
            sfs.append("")
            cfs.append("")
            lns.append(1)
            continue
        is_ascii = rv.isascii()
        nfkc = rv if is_ascii else unicodedata.normalize("NFKC", rv)
        toks = _NORM_TOKEN_RE.findall(nfkc.lower())
        if toks:
            joined = " ".join(toks)
            sfs.append(f" {joined} ")
            if is_ascii:
                lns.append(len(toks))
            else:
                extra = sum(len(run) - 2 for run in _CJK_GE3_RE.findall(joined))
                lns.append(len(toks) + extra)
        else:
            sfs.append("")
            lns.append(1)
        cfs.append(_camel_from_nfkc(nfkc))
    return tuple(sfs), tuple(cfs), tuple(lns)


def _search_index_cache_path(root: Path) -> Path | None:
    cfg = _vectors.settings()
    if cfg is None:
        return None
    bundle_hash = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:12]
    return cfg.cache_dir / f"{bundle_hash}-search-index-v1.idx"


def _cjk_csr_cache_path(root: Path) -> Path | None:
    cfg = _vectors.settings()
    if cfg is None:
        return None
    bundle_hash = hashlib.sha256(str(root.resolve()).encode("utf-8")).hexdigest()[:12]
    return cfg.cache_dir / f"{bundle_hash}-cjk-csr-v1.bin"


def _cjk_csr_corpus_digest(entry_keys: list[bytes]) -> bytes:
    h = hashlib.blake2b(digest_size=16)
    h.update(len(entry_keys).to_bytes(4, "little"))
    for k in entry_keys:
        h.update(k)
    return h.digest()


def _cjk_csr_key(term: str) -> int | None:
    """Pack a ``_CJK`` unigram (``ord(c0)``) or bigram (``(ord(c0)<<16)|ord(c1)``) into a uint32 key."""
    ln = len(term)
    if ln == 1:
        o0 = ord(term)
        return o0 if _CJK_LO <= o0 <= _CJK_HI else None
    if ln == 2:
        o0 = ord(term[0])
        o1 = ord(term[1])
        return ((o0 << 16) | o1) if (_CJK_LO <= o0 <= _CJK_HI and _CJK_LO <= o1 <= _CJK_HI) else None
    return None


@dataclass(frozen=True)
class _CjkCsrIndex:
    """Compact flat-array CSR inverted index for all ``_CJK`` unigrams & bigrams (0 Python objects/key).

    - ``keys``: strictly ascending uint32 keys (``0x4E00..0x9FFF`` unigrams, ``(c0<<16)|c1`` bigrams).
    - ``p_off`` / ``e_off``: length ``len(keys) + 1`` uint32 slice offsets into ``postings`` / ``extra``.
    - ``postings``: uint32 ``(doc << 16) | (mask << 10) | cnt_slot`` (same packing as ``_InvertedIndex.latin``).
    - ``extra``: ``array('H')`` (or ``array('I')`` if any TF > 65535) holding per-field TFs for ``cnt_slot == 0``.
    """

    keys: array
    p_off: array
    e_off: array
    postings: array
    extra: array


def _empty_cjk_csr() -> _CjkCsrIndex:
    return _CjkCsrIndex(array("I"), array("I", (0,)), array("I", (0,)), array("I"), array("H"))


def _build_cjk_csr_py(fields_all: list[tuple[str, ...]]) -> _CjkCsrIndex:
    """Exact pure-Python builder for ``_CjkCsrIndex`` (fallback when NumPy is unavailable)."""
    if not fields_all:
        return _empty_cjk_csr()
    cjk_map: dict[int, int | array] = {}
    cjk_extra: dict[int, array] = {}

    def _add(tok: int, val: int, extra: tuple[int, ...] | list[int] | None = None) -> None:
        prev = cjk_map.get(tok)
        if prev is None:
            cjk_map[tok] = val
        elif isinstance(prev, int):
            cjk_map[tok] = array("I", (prev, val))
        else:
            prev.append(val)
        if extra is not None:
            ex = cjk_extra.get(tok)
            if ex is None:
                cjk_extra[tok] = array("I" if any(x > 65535 for x in extra) else "H", extra)
            else:
                if ex.typecode == "H" and any(x > 65535 for x in extra):
                    ex = array("I", ex)
                    cjk_extra[tok] = ex
                ex.extend(extra)

    for doc, frow in enumerate(fields_all):
        doc_tf: dict[int, tuple[int, int] | list[int]] = {}
        for fi in range(6):
            text = frow[fi]
            if not text or text.isascii():
                continue
            runs = _CJK_RUN_RE.findall(text)
            if not runs:
                continue
            fc: dict[int, int] = {}
            fc_get = fc.get
            for run in runs:
                ords = [ord(ch) for ch in run]
                for o in ords:
                    fc[o] = fc_get(o, 0) + 1
                rlen = len(ords)
                if rlen >= 2:
                    prev_dup = False
                    for i in range(rlen - 1):
                        o0 = ords[i]
                        o1 = ords[i + 1]
                        if o0 == o1:
                            if prev_dup:
                                prev_dup = False
                                continue
                            prev_dup = True
                        else:
                            prev_dup = False
                        bk = (o0 << 16) | o1
                        fc[bk] = fc_get(bk, 0) + 1
            bit = 1 << fi
            for tok, c in fc.items():
                prev = doc_tf.get(tok)
                if prev is None:
                    doc_tf[tok] = (bit, c)
                elif isinstance(prev, tuple):
                    doc_tf[tok] = [prev[0] | bit, prev[1], c]
                else:
                    prev[0] |= bit
                    prev.append(c)
        base = doc << 16
        for tok, entry in doc_tf.items():
            if isinstance(entry, tuple):
                bit, c = entry
                if c <= 1023:
                    _add(tok, base | (bit << 10) | c)
                else:
                    _add(tok, base | (bit << 10), (c,))
            else:
                _add(tok, base | (entry[0] << 10), entry[1:])

    if not cjk_map:
        return _empty_cjk_csr()
    sorted_keys = sorted(cjk_map)
    out_keys = array("I", sorted_keys)
    out_p_off = array("I", (0,))
    out_e_off = array("I", (0,))
    out_p = array("I")
    use_u32_e = any(ex.typecode == "I" for ex in cjk_extra.values())
    out_e = array("I" if use_u32_e else "H")
    for k in sorted_keys:
        vals = cjk_map[k]
        if isinstance(vals, int):
            out_p.append(vals)
        else:
            out_p.extend(vals)
        out_p_off.append(len(out_p))
        ex = cjk_extra.get(k)
        if ex is not None:
            if ex.typecode == out_e.typecode:
                out_e.extend(ex)
            else:
                out_e.extend(array(out_e.typecode, ex))
        out_e_off.append(len(out_e))
    return _CjkCsrIndex(out_keys, out_p_off, out_e_off, out_p, out_e)


def _build_cjk_csr_np(fields_all: list[tuple[str, ...]]) -> _CjkCsrIndex:
    """Batched zero-copy NumPy builder for ``_CjkCsrIndex`` (~4.4s cold / ~6ms 5-doc overlay on 5.6k docs)."""
    if not fields_all:
        return _empty_cjk_csr()
    if _np is None:
        return _build_cjk_csr_py(fields_all)
    np = _np
    n_uni_buckets = 2
    n_bi_buckets = 16
    n_buckets = n_uni_buckets + n_bi_buckets
    bucket_bufs: list[bytearray | None] = [bytearray() for _ in range(n_buckets)]
    overflow_counts: dict[tuple[int, int, int], int] = {}
    batch_docs = 64
    n_docs = len(fields_all)

    for b_start in range(0, n_docs, batch_docs):
        b_end = min(n_docs, b_start + batch_docs)
        seg_texts: list[str] = []
        seg_df_codes: list[int] = []
        seg_lens: list[int] = []
        for doc in range(b_start, b_end):
            frow = fields_all[doc]
            for fi in range(6):
                text = frow[fi]
                if text and not text.isascii():
                    seg_texts.append(text)
                    seg_df_codes.append((doc << 3) | fi)
                    seg_lens.append(len(text))
        if not seg_texts:
            continue
        joined = "\x00".join(seg_texts)
        raw_bytes = joined.encode("utf-16-le")
        codes = np.frombuffer(raw_bytes, dtype="<u2")
        del joined
        expected_u16 = sum(seg_lens) + len(seg_lens) - 1
        lens_arr = seg_lens if len(codes) == expected_u16 else [len(s.encode("utf-16-le")) >> 1 for s in seg_texts]
        n_segs = len(lens_arr)
        repeats = np.empty(n_segs * 2 - 1, dtype=np.int32)
        repeats[0::2] = lens_arr
        if n_segs > 1:
            repeats[1::2] = 1
        df_vals = np.empty(n_segs * 2 - 1, dtype=np.uint32)
        df_vals[0::2] = seg_df_codes
        if n_segs > 1:
            df_vals[1::2] = 0
        df_per_pos = np.repeat(df_vals, repeats)
        del seg_texts, seg_df_codes, seg_lens, lens_arr, repeats, df_vals

        is_cjk = (codes >= _CJK_LO) & (codes <= _CJK_HI)
        if not is_cjk.any():
            del codes, raw_bytes, df_per_pos, is_cjk
            continue

        # 1. Unigrams: pack (code << 32) | (df_code << 13) | min(cnt, 8191)
        u_pos = np.flatnonzero(is_cjk)
        u_packed = (codes[u_pos].astype(np.uint64) << np.uint64(32)) | (
            df_per_pos[u_pos].astype(np.uint64) << np.uint64(13)
        )
        del u_pos
        u_uniq, u_cnts = np.unique(u_packed, return_counts=True)
        del u_packed
        if (u_cnts >= 8191).any():
            for oi in np.flatnonzero(u_cnts >= 8191).tolist():
                val = int(u_uniq[oi])
                df_c = (val >> 13) & 0x7FFFF
                overflow_counts[(val >> 32, df_c >> 3, df_c & 7)] = int(u_cnts[oi])
            u_cnts = np.minimum(u_cnts, 8191)
        u_entries = u_uniq | u_cnts.astype(np.uint64)
        u_hi = (u_uniq >> np.uint64(32)) >= np.uint64(0x7000)
        b0 = bucket_bufs[0]
        b1 = bucket_bufs[1]
        assert b0 is not None and b1 is not None
        if (~u_hi).any():
            b0.extend(u_entries[~u_hi].tobytes())
        if u_hi.any():
            b1.extend(u_entries[u_hi].tobytes())
        del u_uniq, u_cnts, u_entries, u_hi

        # 2. Bigrams (non-overlapping repeated-char runs match str.count identically)
        adj = is_cjk[:-1] & is_cjk[1:]
        if adj.any():
            same = adj & (codes[:-1] == codes[1:])
            if same.any():
                overlap = np.flatnonzero(same[:-1] & same[1:])
                if len(overlap):
                    prev_killed = -2
                    for oi in overlap.tolist():
                        if oi == prev_killed:
                            continue
                        adj[oi + 1] = False
                        prev_killed = oi + 1
            b_pos = np.flatnonzero(adj)
            b_keys = (codes[b_pos].astype(np.uint64) << np.uint64(16)) | codes[b_pos + 1].astype(np.uint64)
            b_packed = (b_keys << np.uint64(32)) | (df_per_pos[b_pos].astype(np.uint64) << np.uint64(13))
            del b_pos, b_keys
            b_uniq, b_cnts = np.unique(b_packed, return_counts=True)
            del b_packed
            if (b_cnts >= 8191).any():
                for oi in np.flatnonzero(b_cnts >= 8191).tolist():
                    val = int(b_uniq[oi])
                    df_c = (val >> 13) & 0x7FFFF
                    overflow_counts[(val >> 32, df_c >> 3, df_c & 7)] = int(b_cnts[oi])
                b_cnts = np.minimum(b_cnts, 8191)
            b_entries = b_uniq | b_cnts.astype(np.uint64)
            c0_vals = ((b_uniq >> np.uint64(48)) - np.uint64(_CJK_LO)).astype(np.uint32)
            b_ids = (c0_vals * n_bi_buckets) // _CJK_SPAN
            for bi in range(n_bi_buckets):
                m = b_ids == bi
                if m.any():
                    bb = bucket_bufs[n_uni_buckets + bi]
                    assert bb is not None
                    bb.extend(b_entries[m].tobytes())
            del b_uniq, b_cnts, b_entries, c0_vals, b_ids
        del codes, raw_bytes, df_per_pos, is_cjk, adj

    out_keys = array("I")
    out_p_off = array("I", (0,))
    out_e_off = array("I", (0,))
    out_p = array("I")
    use_u32_e = any(c > 65535 for c in overflow_counts.values())
    out_e = array("I" if use_u32_e else "H")
    has_ov = bool(overflow_counts)

    for bi in range(n_buckets):
        buf = bucket_bufs[bi]
        bucket_bufs[bi] = None
        if not buf:
            continue
        arr = np.frombuffer(buf, dtype=np.uint64)
        arr.sort()
        n = len(arr)
        kd = arr >> np.uint64(16)
        fi_arr = ((arr >> np.uint64(13)) & np.uint64(7)).astype(np.uint8)
        cnt_arr = (arr & np.uint64(0x1FFF)).astype(np.uint16)

        is_new_kd = np.empty(n, dtype=np.bool_)
        is_new_kd[0] = True
        if n > 1:
            is_new_kd[1:] = kd[1:] != kd[:-1]
        kd_starts = np.flatnonzero(is_new_kd)
        kd_counts = np.diff(np.append(kd_starts, n)).astype(np.uint8)
        del is_new_kd

        n_post = len(kd_starts)
        post_keys = (kd[kd_starts] >> np.uint64(16)).astype(np.uint32)
        post_docs = (kd[kd_starts] & np.uint64(0xFFFF)).astype(np.uint32)
        del kd
        first_fi = fi_arr[kd_starts].astype(np.uint32)
        first_cnt = cnt_arr[kd_starts].astype(np.uint32)

        is_simple = (kd_counts == 1) & (first_cnt <= 1023)
        post_vals = np.empty(n_post, dtype=np.uint32)
        post_vals[is_simple] = (
            (post_docs[is_simple] << np.uint32(16))
            | ((np.uint32(1) << first_fi[is_simple]) << np.uint32(10))
            | first_cnt[is_simple]
        )
        del first_fi, first_cnt

        complex_idx = np.flatnonzero(~is_simple)
        del is_simple
        e_add_vals = None
        if len(complex_idx):
            c_lens = kd_counts[complex_idx].astype(np.int64)
            c_flag = np.zeros(n_post, dtype=np.bool_)
            c_flag[complex_idx] = True
            row_mask = np.repeat(c_flag, kd_counts)
            c_fi_flat = fi_arr[row_mask].tolist()
            c_cnt_flat = cnt_arr[row_mask].tolist()
            del c_flag, row_mask
            c_docs = post_docs[complex_idx].tolist()
            c_keys = post_keys[complex_idx].tolist()
            c_lens_list = c_lens.tolist()
            c_packed = np.empty(len(complex_idx), dtype=np.uint32)
            pos_flat = 0
            for ci, (ln, d_int, k_int) in enumerate(zip(c_lens_list, c_docs, c_keys, strict=True)):
                mask = 0
                for j in range(pos_flat, pos_flat + ln):
                    f_j = c_fi_flat[j]
                    c_j = c_cnt_flat[j]
                    if has_ov and c_j == 8191:
                        c_j = overflow_counts[(k_int, d_int, f_j)]
                    mask |= 1 << f_j
                    out_e.append(c_j)
                pos_flat += ln
                c_packed[ci] = (d_int << 16) | (mask << 10)
            post_vals[complex_idx] = c_packed
            e_add_vals = c_lens.astype(np.uint32)
            del c_lens, c_fi_flat, c_cnt_flat, c_docs, c_keys, c_lens_list, c_packed

        del arr, buf, fi_arr, cnt_arr, kd_starts, kd_counts, post_docs
        is_new_k = np.empty(n_post, dtype=np.bool_)
        is_new_k[0] = True
        if n_post > 1:
            is_new_k[1:] = post_keys[1:] != post_keys[:-1]
        k_starts = np.flatnonzero(is_new_k)
        uniq_k = post_keys[k_starts]
        k_counts = np.diff(np.append(k_starts, n_post)).astype(np.uint32)
        del is_new_k, post_keys

        out_keys.frombytes(uniq_k.tobytes())
        p_base = len(out_p)
        out_p.frombytes(post_vals.tobytes())
        out_p_off.frombytes((k_starts.astype(np.uint32) + k_counts + np.uint32(p_base)).tobytes())
        del post_vals

        if e_add_vals is None:
            out_e_off.extend([len(out_e)] * len(uniq_k))
        else:
            e_base = len(out_e) - int(e_add_vals.sum())
            key_e_add = np.zeros(len(uniq_k), dtype=np.uint32)
            key_indices = np.searchsorted(k_starts, complex_idx, side="right") - 1
            np.add.at(key_e_add, key_indices, e_add_vals)
            out_e_off.frombytes((np.cumsum(key_e_add, dtype=np.uint32) + np.uint32(e_base)).tobytes())
            del e_add_vals, key_e_add, key_indices
        del complex_idx, k_starts, uniq_k, k_counts
        if n_docs >= 256:
            _malloc.trim()

    return _CjkCsrIndex(out_keys, out_p_off, out_e_off, out_p, out_e)


def _build_cjk_csr(fields_all: list[tuple[str, ...]]) -> _CjkCsrIndex:
    return _build_cjk_csr_np(fields_all) if _np is not None else _build_cjk_csr_py(fields_all)


def _load_cjk_csr_cache(path: Path, expected_digest: bytes, expected_n_docs: int) -> _CjkCsrIndex | None:
    """Load validated ``_CjkCsrIndex`` from atomic sidecar cache; fail open with None on any mismatch."""
    try:
        with open(path, "rb") as f:
            file_size = os.fstat(f.fileno()).st_size
            if file_size < _CJK_CSR_HEADER.size or file_size > _CJK_CSR_MAX_BYTES:
                return None
            hdr = f.read(_CJK_CSR_HEADER.size)
            if len(hdr) != _CJK_CSR_HEADER.size:
                return None
            magic, sig, digest, n_docs, n_keys, n_p, n_e, e_tc_byte = _CJK_CSR_HEADER.unpack(hdr)
            if magic != _CJK_CSR_MAGIC or sig != _CJK_CSR_ALGO_SIG or digest != expected_digest:
                return None
            if n_docs != expected_n_docs or e_tc_byte not in (ord("H"), ord("I")):
                return None
            if n_p > 0 and n_docs == 0:
                return None
            e_tc = chr(e_tc_byte)
            e_itemsize = 2 if e_tc == "H" else 4
            n_off = n_keys + 1
            expected_bytes = _CJK_CSR_HEADER.size + (n_keys + n_off + n_off + n_p) * 4 + n_e * e_itemsize
            if expected_bytes != file_size:
                return None
            keys = array("I")
            keys.frombytes(f.read(n_keys * 4))
            p_off = array("I")
            p_off.frombytes(f.read(n_off * 4))
            e_off = array("I")
            e_off.frombytes(f.read(n_off * 4))
            postings = array("I")
            postings.frombytes(f.read(n_p * 4))
            extra = array(e_tc)
            extra.frombytes(f.read(n_e * e_itemsize))
        if (
            len(keys) != n_keys
            or len(p_off) != n_off
            or len(e_off) != n_off
            or len(postings) != n_p
            or len(extra) != n_e
        ):
            return None
        if p_off[0] != 0 or p_off[-1] != n_p or e_off[0] != 0 or e_off[-1] != n_e:
            return None
        if _np is not None:
            np = _np
            if n_keys > 1:
                ka = np.frombuffer(keys, dtype=np.uint32)
                if not bool((ka[1:] > ka[:-1]).all()):
                    return None
            if n_keys > 0:
                po = np.frombuffer(p_off, dtype=np.uint32)
                eo = np.frombuffer(e_off, dtype=np.uint32)
                if not (bool((po[1:] > po[:-1]).all()) and bool((eo[1:] >= eo[:-1]).all())):
                    return None
            if n_p > 0:
                pa = np.frombuffer(postings, dtype=np.uint32)
                docs_a = pa >> np.uint32(16)
                masks_a = (pa >> np.uint32(10)) & np.uint32(63)
                if int(docs_a.max()) >= n_docs or not bool((masks_a != 0).all()):
                    return None
                zero_cnt = (pa & np.uint32(0x3FF)) == 0
                assert _MASK_BIT_COUNTS_NP is not None
                need_e = np.where(zero_cnt, _MASK_BIT_COUNTS_NP[masks_a], np.uint32(0))
                cum_e = np.cumsum(need_e, dtype=np.uint64)
                if int(cum_e[-1]) != n_e:
                    return None
                if n_keys > 0:
                    po_ends = np.frombuffer(p_off, dtype=np.uint32)[1:]
                    eo_ends = np.frombuffer(e_off, dtype=np.uint32)[1:].astype(np.uint64)
                    if not bool((cum_e[po_ends - 1] == eo_ends).all()):
                        return None
        else:
            if any(keys[i] >= keys[i + 1] for i in range(n_keys - 1)):
                return None
            if any(p_off[i] >= p_off[i + 1] for i in range(n_keys)):
                return None
            if any(e_off[i] > e_off[i + 1] for i in range(n_keys)):
                return None
            if n_p > 0:
                bc_tbl = _MASK_BIT_COUNTS
                cum = 0
                for ki in range(n_keys):
                    for val in postings[p_off[ki] : p_off[ki + 1]]:
                        if (val >> 16) >= n_docs:
                            return None
                        mask = (val >> 10) & 63
                        if mask == 0:
                            return None
                        if (val & 0x3FF) == 0:
                            cum += bc_tbl[mask]
                    if cum != e_off[ki + 1]:
                        return None
                if cum != n_e:
                    return None
        return _CjkCsrIndex(keys, p_off, e_off, postings, extra)
    except (OSError, struct.error, ValueError):
        return None


def _persist_cjk_csr_cache(root: Path, search_index: _SearchIndex, keys: list[bytes] | None = None) -> None:
    """Atomically write base ``_CjkCsrIndex`` to its sidecar cache file (does not alter ``.idx``)."""
    path = _cjk_csr_cache_path(root)
    inv = search_index._inv_base
    if (
        path is None
        or inv is None
        or search_index._inv_overlay is not None
        or search_index._inv_base_to_doc is not None
        or inv.n_docs != len(search_index.fields)
    ):
        return
    csr = inv.cjk
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        entry_keys = keys if keys is not None else search_index._keys
        if entry_keys is None:
            entry_keys = [_search_entry_key(_raw_search_inputs(rec[1], rec[2], rec[3])) for rec in search_index.records]
        digest = _cjk_csr_corpus_digest(entry_keys)
        hdr = _CJK_CSR_HEADER.pack(
            _CJK_CSR_MAGIC,
            _CJK_CSR_ALGO_SIG,
            digest,
            len(search_index.fields),
            len(csr.keys),
            len(csr.postings),
            len(csr.extra),
            ord(csr.extra.typecode),
        )
        with open(tmp, "wb", buffering=65536) as f:
            f.write(hdr)
            f.write(csr.keys.tobytes())
            f.write(csr.p_off.tobytes())
            f.write(csr.e_off.tobytes())
            f.write(csr.postings.tobytes())
            f.write(csr.extra.tobytes())
        os.replace(tmp, path)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _load_search_index_cache(
    path: Path,
    needed: set[bytes],
) -> tuple[dict[bytes, tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]], int]:
    """Stream matching per-concept entries from ``path``; fail open with ({}, -1) on any error."""
    if not needed:
        return {}, 0
    loaded: dict[bytes, tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]] = {}
    try:
        with open(path, "rb") as f:
            hdr = f.read(_IDX_HEADER.size)
            if len(hdr) != _IDX_HEADER.size:
                return {}, -1
            magic, sig, count = _IDX_HEADER.unpack(hdr)
            if magic != _IDX_MAGIC or sig != _IDX_ALGO_SIG:
                return {}, -1
            rec_hdr_size = _IDX_REC_HEADER.size
            rec_unpack = _IDX_REC_HEADER.unpack
            for _ in range(count):
                rh = f.read(rec_hdr_size)
                if len(rh) != rec_hdr_size:
                    return {}, -1
                vals = rec_unpack(rh)
                key = vals[0]
                lns = vals[1:7]
                blens = vals[7:19]
                total_bytes = sum(blens)
                if total_bytes > _IDX_MAX_ENTRY_BYTES or any(ln < 1 for ln in lns):
                    return {}, -1
                if key not in needed:
                    if total_bytes:
                        f.seek(total_bytes, os.SEEK_CUR)
                    continue
                payload = f.read(total_bytes) if total_bytes else b""
                if len(payload) != total_bytes:
                    return {}, -1
                strs: list[str] = []
                off = 0
                for bl in blens:
                    if bl:
                        strs.append(payload[off : off + bl].decode("utf-8"))
                        off += bl
                    else:
                        strs.append("")
                loaded[key] = (tuple(strs[:6]), tuple(strs[6:]), lns)
    except (OSError, UnicodeDecodeError, struct.error):
        return {}, -1
    return loaded, count


def _persist_search_index_cache(root: Path, search_index: _SearchIndex) -> None:
    """Atomically stream ``search_index`` entries to the per-bundle binary cache (best-effort)."""
    path = _search_index_cache_path(root)
    if path is None:
        return
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    pack_rec = _IDX_REC_HEADER.pack
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        keys = search_index._keys
        if keys is None:
            keys = [_search_entry_key(_raw_search_inputs(rec[1], rec[2], rec[3])) for rec in search_index.records]
        with open(tmp, "wb", buffering=65536) as f:
            f.write(_IDX_HEADER.pack(_IDX_MAGIC, _IDX_ALGO_SIG, len(search_index.records)))
            for key, sfs, cfs, lns in zip(
                keys, search_index.fields, search_index.camel_fields, search_index.lengths, strict=True
            ):
                bstrs = [s.encode("utf-8") for s in (*sfs, *cfs)]
                f.write(pack_rec(key, *lns, *(len(b) for b in bstrs)))
                for b in bstrs:
                    if b:
                        f.write(b)
        os.replace(tmp, path)
    except OSError:
        with suppress(OSError):
            tmp.unlink(missing_ok=True)


def _search_fields(rel: str, fm: dict, body: str) -> tuple[str, ...]:
    """A concept's normalized, space-padded searchable text, one entry per field of ``_SEARCH_WEIGHTS``."""
    return (
        _pad_field(_normalize_search_text(rel.removesuffix(".md"))),
        _pad_field(_normalize_search_text(fm.get("title") or "")),
        _pad_field(_normalize_search_text(" ".join(map(str, fm.get("aliases") or [])))),
        _pad_field(_normalize_search_text(" ".join(map(str, fm.get("tags") or [])))),
        _pad_field(_normalize_search_text(fm.get("description") or "")),
        _pad_field(_normalize_search_text(body)),
    )


_DEFAULT_SEARCH_FIELDS = _search_fields
_DEFAULT_CAMEL_FIELDS = _camel_fields


@dataclass(frozen=True)
class _InvertedIndex:
    """Immutable pure-data inverted index over ``n_docs`` concept field tuples (zero refs to
    ``_Snapshot`` or ``_SearchIndex`` so sharing across pulls never pins old snapshots).

    - ``latin``: ``tok -> entry`` for every ASCII alphanumeric token of length >= 2.
      Each posting packs ``(doc << 16) | (mask << 10) | cnt_slot`` into a uint32: single-field
      hits with ``1 <= count <= 1023`` store ``count`` directly in ``cnt_slot``; multi-field or
      ``count > 1023`` hits set ``cnt_slot = 0`` and append per-field counts (ascending field
      order) to a per-term ``extra_tfs`` array (``'H'``, upgraded to ``'I'`` if any count > 65535).
      Terms with no multi-field/overflow postings store bare ``int`` (DF=1) or ``array('I')``;
      others store ``(int | array('I'), array)``.
    - ``cjk_bm``: ``non_ascii_char -> int`` bitmask (bit ``doc`` set iff char appears in ``fields[doc]``).
    - ``camel``: ``tok -> int | array('I')`` packing ``(doc << 6) | mask`` for CamelCase tokens.
    """

    n_docs: int
    latin: dict[str, int | array | tuple[int | array, array]]
    cjk_bm: dict[str, int]
    camel: dict[str, int | array]
    cjk: _CjkCsrIndex = field(default_factory=_empty_cjk_csr)


def _append_latin_posting(
    latin: dict[str, int | array | tuple[int | array, array]],
    latin_extra: dict[str, array],
    tok: str,
    val: int,
    extra: tuple[int, ...] | list[int] | None = None,
) -> None:
    prev = latin.get(tok)
    if prev is None:
        latin[tok] = val
    elif isinstance(prev, int):
        latin[tok] = array("I", (prev, val))
    else:
        prev.append(val)  # type: ignore[union-attr]
    if extra is not None:
        ex = latin_extra.get(tok)
        if ex is None:
            latin_extra[tok] = array("I" if any(x > 65535 for x in extra) else "H", extra)
        else:
            if ex.typecode == "H" and any(x > 65535 for x in extra):
                ex = array("I", ex)
                latin_extra[tok] = ex
            ex.extend(extra)


def _merge_sorted_by_doc(left: list, right: list) -> list:
    """Two-pointer merge of disjoint lists sorted ascending by element[0] (or element if int)."""
    if not right:
        return left
    if not left:
        return right
    out: list = []
    li = ri = 0
    llen, rlen = len(left), len(right)
    if isinstance(left[0], int):
        while li < llen and ri < rlen:
            if left[li] < right[ri]:
                out.append(left[li])
                li += 1
            else:
                out.append(right[ri])
                ri += 1
    else:
        while li < llen and ri < rlen:
            if left[li][0] < right[ri][0]:
                out.append(left[li])
                li += 1
            else:
                out.append(right[ri])
                ri += 1
    if li < llen:
        out.extend(left[li:])
    elif ri < rlen:
        out.extend(right[ri:])
    return out


def _build_inverted_index(
    fields_all: list[tuple[str, ...]],
    camel_all: list[tuple[str, ...]],
    *,
    cjk_bm: dict[str, int] | None = None,
    cjk_csr: _CjkCsrIndex | None = None,
) -> _InvertedIndex:
    """Build an immutable ``_InvertedIndex`` for ``fields_all`` and ``camel_all``."""
    n_docs = len(fields_all)
    if not n_docs:
        return _InvertedIndex(0, {}, {}, {}, _empty_cjk_csr())

    latin: dict[str, int | array | tuple[int | array, array]] = {}
    latin_extra: dict[str, array] = {}

    for doc, frow in enumerate(fields_all):
        doc_tf: dict[str, tuple[int, int] | list[int]] = {}
        for fi in range(5):
            text = frow[fi]
            if not text:
                continue
            bit = 1 << fi
            fc = Counter(text.split())
            for tok, c in fc.items():
                if len(tok) < 2 or not tok.isascii():
                    continue
                prev = doc_tf.get(tok)
                if prev is None:
                    doc_tf[tok] = (bit, c)
                elif isinstance(prev, tuple):
                    doc_tf[tok] = [prev[0] | bit, prev[1], c]
                else:
                    prev[0] |= bit
                    prev.append(c)
        base = doc << 16
        body = frow[5]
        if body:
            fc = Counter(body.split())
            body_base = base | (32 << 10)
            for tok, c in fc.items():
                if len(tok) < 2 or not tok.isascii():
                    continue
                prev_dt = doc_tf.get(tok)
                if prev_dt is None:
                    if c <= 1023:
                        _append_latin_posting(latin, latin_extra, tok, body_base | c)
                    else:
                        _append_latin_posting(latin, latin_extra, tok, body_base, (c,))
                elif isinstance(prev_dt, tuple):
                    doc_tf[tok] = [prev_dt[0] | 32, prev_dt[1], c]
                else:
                    prev_dt[0] |= 32
                    prev_dt.append(c)
        for tok, entry in doc_tf.items():
            if isinstance(entry, tuple):
                bit, c = entry
                if c <= 1023:
                    _append_latin_posting(latin, latin_extra, tok, base | (bit << 10) | c)
                else:
                    _append_latin_posting(latin, latin_extra, tok, base | (bit << 10), (c,))
            else:
                _append_latin_posting(latin, latin_extra, tok, base | (entry[0] << 10), entry[1:])
    for tok, ex in latin_extra.items():
        latin[tok] = (latin[tok], ex)

    if cjk_bm is None:
        n_bytes = (n_docs + 7) >> 3
        bms: dict[str, bytearray] = {}
        bms_get = bms.get
        for doc, frow in enumerate(fields_all):
            s = set(frow[0])
            s.update(frow[1], frow[2], frow[3], frow[4], frow[5])
            non_ascii = s - _ASCII_CHARS
            if non_ascii:
                byte_idx = doc >> 3
                bit_val = 1 << (doc & 7)
                for ch in non_ascii:
                    ba = bms_get(ch)
                    if ba is None:
                        ba = bytearray(n_bytes)
                        bms[ch] = ba
                    ba[byte_idx] |= bit_val
        cjk_bm = {ch: int.from_bytes(ba, "little") for ch, ba in bms.items()}

    camel: dict[str, int | array] = {}
    camel_get = camel.get
    for doc, cf in enumerate(camel_all):
        doc_masks: dict[str, int] = {}
        for fi, ct in enumerate(cf):
            if not ct:
                continue
            bit = 1 << fi
            for tok in ct.split():
                if tok != "\x00":
                    doc_masks[tok] = doc_masks.get(tok, 0) | bit
        base_c = doc << 6
        for tok, mask in doc_masks.items():
            val_c = base_c | mask
            prev_c = camel_get(tok)
            if prev_c is None:
                camel[tok] = val_c
            elif isinstance(prev_c, int):
                camel[tok] = array("I", (prev_c, val_c))
            else:
                prev_c.append(val_c)

    if cjk_csr is None:
        cjk_csr = _build_cjk_csr(fields_all)

    return _InvertedIndex(n_docs=n_docs, latin=latin, cjk_bm=cjk_bm, camel=camel, cjk=cjk_csr)


def _patch_sub_memo(
    prev_subs: list[tuple[str, tuple[array, array]]],
    prev_to_new: array,
    removed_old_set: set[int],
    changed_new_docs: list[int],
    no_shift: bool,
    fields_all: list[tuple[str, ...]],
    camel_all: list[tuple[str, ...]],
) -> OrderedDict[str, tuple[array, array]]:
    """Delta-patch carried-over ``_sub_memo`` entries across a small incremental pull."""
    weights = tuple(_SEARCH_WEIGHTS.values())
    w0 = weights[0]
    out: OrderedDict[str, tuple[array, array]] = OrderedDict()
    if len(prev_subs) > _SUBPHRASE_MEMO:
        prev_subs = prev_subs[-_SUBPHRASE_MEMO:]
    for sub, entry in prev_subs:
        needle = _phrase_needle(sub)
        if not needle:
            continue
        odocs, oweights = entry
        can_camel = _sub_can_match_camel(sub)
        new_best: list[tuple[int, float]] = []
        for d in changed_new_docs:
            frow = fields_all[d]
            bw = 0.0
            for i in range(6):
                if needle in frow[i]:
                    bw = weights[i]
                    break
            if can_camel and bw < w0:
                cf = camel_all[d]
                for i in range(6):
                    w = weights[i]
                    if w <= bw:
                        break
                    if cf[i] and needle in cf[i]:
                        bw = w
                        break
            if bw > 0.0:
                new_best.append((d, bw))
        if no_shift and not new_best and (not removed_old_set or not any(od in removed_old_set for od in odocs)):
            out[sub] = entry
            continue
        ndocs = array("I")
        nweights = array("d")
        for od, ow in zip(odocs, oweights, strict=True):
            nd = prev_to_new[od]
            if nd >= 0:
                ndocs.append(nd)
                nweights.append(ow)
        for cd, cw in new_best:
            ndocs.append(cd)
            nweights.append(cw)
        out[sub] = (ndocs, nweights)
    return out


def _patch_raw_cjk_memo(
    prev_cjk: list[tuple[str, tuple[array, bytes, array]]],
    prev_to_new: array,
    removed_old_sorted: list[int],
    changed_new_docs: list[int],
    no_shift: bool,
    fields_all: list[tuple[str, ...]],
) -> OrderedDict[str, tuple[array, bytes, array]]:
    """Delta-patch carried-over ``_raw_cjk_memo`` entries across a small incremental pull."""
    changed_non_ascii: set[str] = set()
    for d in changed_new_docs:
        for text in fields_all[d]:
            if text and not text.isascii():
                changed_non_ascii.update(text)
    out: OrderedDict[str, tuple[array, bytes, array]] = OrderedDict()
    if len(prev_cjk) > _CJK_RAW_MEMO:
        prev_cjk = prev_cjk[-_CJK_RAW_MEMO:]
    for term, entry in prev_cjk:
        odocs, omasks, otfs = entry
        can_match_new = bool(changed_new_docs) and all((ch <= "\x7f" or ch in changed_non_ascii) for ch in term)
        new_matches: list[tuple[int, int, list[int]]] = []
        has_big_c = False
        if can_match_new:
            for d in changed_new_docs:
                frow = fields_all[d]
                mask = 0
                row_c: list[int] = []
                for i, text in enumerate(frow):
                    if term in text:
                        c = text.count(term)
                        if c:
                            mask |= 1 << i
                            row_c.append(c)
                            if c > 65535:
                                has_big_c = True
                if mask:
                    new_matches.append((d, mask, row_c))
        if no_shift and not new_matches:
            hit_dead = False
            n_od = len(odocs)
            for rd in removed_old_sorted:
                pos = bisect.bisect_left(odocs, rd)
                if pos < n_od and odocs[pos] == rd:
                    hit_dead = True
                    break
            if not hit_dead:
                out[term] = entry
                continue
        ndocs = array("I")
        nmasks = bytearray()
        need_u32 = otfs.typecode == "I" or has_big_c
        otfs_src = array("I", otfs) if (need_u32 and otfs.typecode != "I") else otfs
        ntfs = array("I" if need_u32 else "H")
        ci = 0
        clen = len(new_matches)
        ti = 0
        run_start = 0
        for od, om in zip(odocs, omasks, strict=True):
            bc = om.bit_count()
            nd = prev_to_new[od]
            if nd >= 0:
                if ci < clen and new_matches[ci][0] < nd:
                    if ti > run_start:
                        ntfs.extend(otfs_src[run_start:ti])
                    while ci < clen and new_matches[ci][0] < nd:
                        cd, cm, rc = new_matches[ci]
                        ndocs.append(cd)
                        nmasks.append(cm)
                        ntfs.extend(rc)
                        ci += 1
                    run_start = ti
                ndocs.append(nd)
                nmasks.append(om)
                ti += bc
            else:
                if ti > run_start:
                    ntfs.extend(otfs_src[run_start:ti])
                ti += bc
                run_start = ti
        if ti > run_start:
            ntfs.extend(otfs_src[run_start:ti])
        while ci < clen:
            cd, cm, rc = new_matches[ci]
            ndocs.append(cd)
            nmasks.append(cm)
            ntfs.extend(rc)
            ci += 1
        out[term] = (ndocs, bytes(nmasks), ntfs)
    return out


class _SearchIndex:
    """What search needs from one snapshot: each concept's normalized fields and their lengths,
    the per-field average lengths, per-character document frequencies, incremental per-day
    metadata/multipliers, compact inverted indexes shared via Base+Overlay across pulls, and
    bounded memos of queried postings and subphrases."""

    def __init__(self, snapshot: _Snapshot) -> None:
        self.records = snapshot.records
        self.path_to_doc: dict[str, int] = {rec[1]: i for i, rec in enumerate(self.records)}
        previous = _previous_derived(snapshot, _SearchIndex)
        # A record the scan carried over (the very tuple) has the same fields: only a pull's changed concepts
        # are normalized again, and the two indexes share the rest while reads still use the previous one.
        known = {id(record): i for i, record in enumerate(previous.records)} if previous is not None else {}
        prev_by_rel = {rec[1]: i for i, rec in enumerate(previous.records)} if previous is not None else {}
        text_prev_to_new: array | None = (
            array("i", [-1]) * len(previous.records) if previous is not None else None
        )
        text_changed_new: list[int] = []
        today = date.today()
        prev_day = (
            previous._day_cache
            if previous is not None and previous._day_cache is not None and previous._day_cache[0] == today
            else None
        )
        # On a cold start with embedding cache configured, stream matching per-concept normalized
        # fields from disk (read-only here; warm() persists updates atomically after handover).
        use_fast_entry = _search_fields is _DEFAULT_SEARCH_FIELDS and _camel_fields is _DEFAULT_CAMEL_FIELDS
        disk_hits: dict[bytes, tuple[tuple[str, ...], tuple[str, ...], tuple[int, ...]]] = {}
        entry_keys: list[bytes] | None = None
        raws_list: list[tuple[str, ...]] | None = None
        disk_count = -1
        if previous is None and self.records and use_fast_entry:
            idx_path = _search_index_cache_path(snapshot.root)
            if idx_path is not None:
                raws_list = [_raw_search_inputs(rec[1], rec[2], rec[3]) for rec in self.records]
                entry_keys = [_search_entry_key(r) for r in raws_list]
                if idx_path.is_file():
                    disk_hits, disk_count = _load_search_index_cache(idx_path, set(entry_keys))

        self.fields, self.camel_fields, self.lengths = [], [], []
        metas: list[dict] = []
        ranks: list[int] = []
        mults: list[float] = []
        disk_misses = 0
        changed_from_prev = previous is not None and len(self.records) != len(previous.records)
        for pos, record in enumerate(self.records):
            i = known.get(id(record))
            if i is not None:
                self.fields.append(previous.fields[i])
                self.camel_fields.append(previous.camel_fields[i])
                self.lengths.append(previous.lengths[i])
                if text_prev_to_new is not None and text_prev_to_new[i] == -1:
                    text_prev_to_new[i] = pos
                elif text_prev_to_new is not None:
                    text_changed_new.append(pos)
                if prev_day is not None:
                    metas.append(prev_day[1][i])
                    ranks.append(prev_day[2][i])
                    mults.append(prev_day[3][i])
                    continue
            else:
                changed_from_prev = True
                cached_entry = disk_hits.pop(entry_keys[pos], None) if entry_keys is not None else None
                if cached_entry is not None:
                    fields, camel, lengths = cached_entry
                else:
                    disk_misses += 1
                    if use_fast_entry:
                        raws = (
                            raws_list[pos]
                            if raws_list is not None
                            else _raw_search_inputs(record[1], record[2], record[3])
                        )
                        fields, camel, lengths = _compute_search_entry(raws)
                    else:
                        fields = _search_fields(record[1], record[2], record[3])
                        camel = _camel_fields(record[1], record[2], record[3])
                        lengths = tuple(map(_field_length, fields))
                # Frontmatter-only edits (e.g. review: adding verified:) re-parse the file but leave
                # searchable fields identical; reuse previous tuples and treat text as unchanged.
                matched_old_text = False
                if previous is not None and text_prev_to_new is not None:
                    old_i = prev_by_rel.get(record[1])
                    if (
                        old_i is not None
                        and text_prev_to_new[old_i] == -1
                        and fields == previous.fields[old_i]
                        and camel == previous.camel_fields[old_i]
                        and lengths == previous.lengths[old_i]
                    ):
                        fields = previous.fields[old_i]
                        camel = previous.camel_fields[old_i]
                        lengths = previous.lengths[old_i]
                        text_prev_to_new[old_i] = pos
                        matched_old_text = True
                if previous is not None and not matched_old_text:
                    text_changed_new.append(pos)
                self.fields.append(fields)
                self.camel_fields.append(camel)
                self.lengths.append(lengths)
            meta = concept_metadata(record[2])
            metas.append(meta)
            ranks.append(_knowledge_rank(meta))
            mults.append(_quality_multiplier(record[1], meta, today=today))
        self.averages = tuple(
            sum(lengths[i] for lengths in self.lengths) / len(self.lengths) for i in range(len(_SEARCH_WEIGHTS))
        ) if self.lengths else ()

        use_inv = bool(self.fields) and use_fast_entry and len(self.fields) < _INV_MAX_DOCS
        self._inv_base: _InvertedIndex | None = None
        self._inv_base_to_doc: array | None = None
        self._inv_surviving_mask: int = 0
        self._inv_overlay_docs: tuple[int, ...] = ()
        self._inv_overlay: _InvertedIndex | None = None
        cjk_csr_from_disk = False
        rebuilt_cjk_base = False
        self.memo: OrderedDict[str, tuple[array, array, bytes, float]] = OrderedDict()
        self._sub_memo: OrderedDict[str, tuple[array, array]] = OrderedDict()
        self._camel_memo: OrderedDict[str, tuple[array, bytes]] = OrderedDict()
        self._raw_cjk_memo: OrderedDict[str, tuple[array, bytes, array]] = OrderedDict()

        monotonic = False
        text_removed_old: list[int] = []
        text_identical = False
        if previous is not None and text_prev_to_new is not None:
            monotonic = True
            last_nd = -1
            for oi, nd in enumerate(text_prev_to_new):
                if nd < 0:
                    text_removed_old.append(oi)
                else:
                    if nd <= last_nd:
                        monotonic = False
                    last_nd = nd
            text_identical = (
                monotonic
                and not text_changed_new
                and not text_removed_old
                and len(self.fields) == len(previous.fields)
            )

        if previous is not None and text_identical and use_fast_entry:
            self.characters = Counter(previous.characters)
            if use_inv and previous._inv_base is not None:
                self._inv_base = previous._inv_base
                self._inv_base_to_doc = previous._inv_base_to_doc
                self._inv_surviving_mask = previous._inv_surviving_mask
                self._inv_overlay_docs = previous._inv_overlay_docs
                self._inv_overlay = previous._inv_overlay
            elif use_inv:
                self._inv_base = _build_inverted_index(self.fields, self.camel_fields)
                rebuilt_cjk_base = True
            with previous.lock:
                self.memo = OrderedDict(previous.memo)
                self._sub_memo = OrderedDict(previous._sub_memo)
                self._camel_memo = OrderedDict(previous._camel_memo)
                self._raw_cjk_memo = OrderedDict(previous._raw_cjk_memo)
        elif previous is not None and monotonic and text_prev_to_new is not None and use_fast_entry:
            # Incremental character DF update when a small fraction of docs changed.
            if self.fields and (len(text_removed_old) + len(text_changed_new)) * 4 < len(self.fields):
                chars = Counter(previous.characters)
                for oi in text_removed_old:
                    f = previous.fields[oi]
                    s = set(f[0])
                    s.update(f[1], f[2], f[3], f[4], f[5])
                    for ch in s:
                        new_c = chars[ch] - 1
                        if new_c > 0:
                            chars[ch] = new_c
                        else:
                            chars.pop(ch, None)
                upd = chars.update
                for ni in text_changed_new:
                    f = self.fields[ni]
                    s = set(f[0])
                    s.update(f[1], f[2], f[3], f[4], f[5])
                    upd(s)
                self.characters = chars
                built_cjk_bm: dict[str, int] | None = None
            else:
                self.characters, built_cjk_bm = self._build_chars_and_cjk_bm(build_bm=use_inv)

            if use_inv and previous._inv_base is not None:
                base_inv = previous._inv_base
                n_base = base_inv.n_docs
                prev_b2d = previous._inv_base_to_doc
                new_b2d = array("i", [-1]) * n_base
                dead_base = 0
                surviving_ba = bytearray((n_base + 7) >> 3)
                for bd in range(n_base):
                    pd = bd if prev_b2d is None else prev_b2d[bd]
                    nd = text_prev_to_new[pd] if pd >= 0 else -1
                    if nd >= 0:
                        new_b2d[bd] = nd
                        surviving_ba[bd >> 3] |= 1 << (bd & 7)
                    else:
                        dead_base += 1
                surviving_ov = [text_prev_to_new[pd] for pd in previous._inv_overlay_docs if text_prev_to_new[pd] >= 0]
                ov_docs = tuple(sorted((*surviving_ov, *text_changed_new)))
                if len(ov_docs) <= _INV_COMPACT_DOCS and dead_base <= _INV_COMPACT_DOCS:
                    self._inv_base = base_inv
                    self._inv_base_to_doc = new_b2d
                    self._inv_surviving_mask = int.from_bytes(surviving_ba, "little")
                    self._inv_overlay_docs = ov_docs
                    self._inv_overlay = (
                        _build_inverted_index(
                            [self.fields[d] for d in ov_docs],
                            [self.camel_fields[d] for d in ov_docs],
                        )
                        if ov_docs
                        else None
                    )
                else:
                    self._inv_base = _build_inverted_index(self.fields, self.camel_fields, cjk_bm=built_cjk_bm)
                    rebuilt_cjk_base = True
            elif use_inv:
                self._inv_base = _build_inverted_index(self.fields, self.camel_fields, cjk_bm=built_cjk_bm)
                rebuilt_cjk_base = True

            if len(text_removed_old) <= _MEMO_PATCH_MAX_DOCS and len(text_changed_new) <= _MEMO_PATCH_MAX_DOCS:
                with previous.lock:
                    prev_subs = list(previous._sub_memo.items())
                    prev_cjk_raw = list(previous._raw_cjk_memo.items())
                no_shift = len(self.fields) == len(previous.fields) and all(
                    nd == oi for oi, nd in enumerate(text_prev_to_new) if nd >= 0
                )
                if prev_subs:
                    self._sub_memo = _patch_sub_memo(
                        prev_subs,
                        text_prev_to_new,
                        set(text_removed_old),
                        text_changed_new,
                        no_shift,
                        self.fields,
                        self.camel_fields,
                    )
                if prev_cjk_raw:
                    self._raw_cjk_memo = _patch_raw_cjk_memo(
                        prev_cjk_raw,
                        text_prev_to_new,
                        text_removed_old,
                        text_changed_new,
                        no_shift,
                        self.fields,
                    )
        else:
            self.characters, built_cjk_bm = self._build_chars_and_cjk_bm(build_bm=use_inv)
            if use_inv:
                cached_csr: _CjkCsrIndex | None = None
                if previous is None and entry_keys is not None:
                    csr_path = _cjk_csr_cache_path(snapshot.root)
                    if csr_path is not None and csr_path.is_file():
                        cached_csr = _load_cjk_csr_cache(
                            csr_path, _cjk_csr_corpus_digest(entry_keys), len(self.fields)
                        )
                        cjk_csr_from_disk = cached_csr is not None
                self._inv_base = _build_inverted_index(
                    self.fields, self.camel_fields, cjk_bm=built_cjk_bm, cjk_csr=cached_csr
                )
                rebuilt_cjk_base = not cjk_csr_from_disk

        self._day_cache: tuple[date, list[dict], list[int], list[float]] | None = (today, metas, ranks, mults)
        self.lock = threading.Lock()
        self._needs_persist: bool = (
            bool(self.records)
            and use_fast_entry
            and (
                (previous is None and (disk_misses > 0 or disk_count != len(self.records)))
                or changed_from_prev
                or (previous is not None and previous._needs_persist and not previous._persisted)
            )
        )
        self._needs_cjk_persist: bool = (
            use_inv
            and self._inv_base is not None
            and self._inv_overlay is None
            and self._inv_base_to_doc is None
            and self._inv_base.n_docs == len(self.fields)
            and (
                rebuilt_cjk_base
                or (previous is not None and previous._needs_cjk_persist and not previous._cjk_persisted)
            )
        )
        self._keys: list[bytes] | None = entry_keys if (self._needs_persist or self._needs_cjk_persist) else None
        self._persisted: bool = False
        self._cjk_persisted: bool = False

    def _build_chars_and_cjk_bm(self, *, build_bm: bool) -> tuple[Counter, dict[str, int] | None]:
        chars: Counter = Counter()
        upd = chars.update
        if not build_bm or not self.fields:
            for f in self.fields:
                s = set(f[0])
                s.update(f[1], f[2], f[3], f[4], f[5])
                upd(s)
            return chars, None
        n_bytes = (len(self.fields) + 7) >> 3
        bms: dict[str, bytearray] = {}
        bms_get = bms.get
        for doc, f in enumerate(self.fields):
            s = set(f[0])
            s.update(f[1], f[2], f[3], f[4], f[5])
            upd(s)
            non_ascii = s - _ASCII_CHARS
            if non_ascii:
                byte_idx = doc >> 3
                bit_val = 1 << (doc & 7)
                for ch in non_ascii:
                    ba = bms_get(ch)
                    if ba is None:
                        ba = bytearray(n_bytes)
                        bms[ch] = ba
                    ba[byte_idx] |= bit_val
        return chars, {ch: int.from_bytes(ba, "little") for ch, ba in bms.items()}

    def metadata_view(self, today: date | None = None) -> tuple[list[dict], list[int], list[float]]:
        """Precomputed (meta, knowledge_rank, quality_multiplier) per concept for ``today``."""
        day = today or date.today()
        cached = self._day_cache
        if cached is not None and cached[0] == day:
            return cached[1], cached[2], cached[3]
        with self.lock:
            cached = self._day_cache
            if cached is not None and cached[0] == day:
                return cached[1], cached[2], cached[3]
            metas = [concept_metadata(rec[2]) for rec in self.records]
            ranks = [_knowledge_rank(m) for m in metas]
            mults = [_quality_multiplier(rec[1], m, today=day) for rec, m in zip(self.records, metas, strict=True)]
            self._day_cache = (day, metas, ranks, mults)
            return metas, ranks, mults

    def _score_postings(
        self,
        docs: array,
        counts: list[list[int]],
        *,
        term_weight: float = 1.0,
    ) -> tuple[array, array, bytes, float]:
        df = len(docs)
        idf = math.log(1 + (len(self.fields) - df + 0.5) / (df + 0.5))
        weights = tuple(_SEARCH_WEIGHTS.values())
        avgs = self.averages
        lengths = self.lengths
        contributions, matched = array("d"), bytearray()
        for doc, row in zip(docs, counts, strict=True):
            weighted_tf, mask = 0.0, 0
            dl = lengths[doc]
            for i, count in enumerate(row):
                if not count:
                    continue
                mask |= 1 << i
                length_norm = 0.25 + 0.75 * (dl[i] / avgs[i])
                weighted_tf += weights[i] * count / max(length_norm, 0.1)
            contributions.append(term_weight * idf * (weighted_tf * 2.2) / (weighted_tf + 1.2))
            matched.append(mask)
        return docs, contributions, bytes(matched), idf

    def _score_raw_cjk(self, term: str, raw: tuple[array, bytes, array]) -> tuple[array, array, bytes, float]:
        docs, masks, tfs = raw
        df = len(docs)
        idf = math.log(1 + (len(self.fields) - df + 0.5) / (df + 0.5))
        term_weight = 1.0
        if _CJK_BIGRAM_RE.fullmatch(term):
            term_weight = math.sqrt(df / max(1, min(self.characters[char] for char in term)))
        weights = tuple(_SEARCH_WEIGHTS.values())
        avgs = self.averages
        lengths = self.lengths
        contributions = array("d")
        ti = 0
        for doc, mask in zip(docs, masks, strict=True):
            dl = lengths[doc]
            weighted_tf = 0.0
            m = mask
            while m:
                lsb = m & -m
                fi = lsb.bit_length() - 1
                m ^= lsb
                c = tfs[ti]
                ti += 1
                length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                weighted_tf += weights[fi] * c / max(length_norm, 0.1)
            contributions.append(term_weight * idf * (weighted_tf * 2.2) / (weighted_tf + 1.2))
        return docs, contributions, masks, idf

    def _memo_store(self, key: str, entry: tuple[array, array, bytes, float]) -> tuple[array, array, bytes, float]:
        if len(key) > _MEMO_TERM_CHARS:
            return entry
        with self.lock:
            self.memo[key] = entry
            if len(self.memo) > _POSTINGS_MEMO:
                self.memo.popitem(last=False)
        return entry

    def _raw_cjk_store(self, term: str, raw: tuple[array, bytes, array]) -> None:
        if len(term) > _MEMO_TERM_CHARS:
            return
        with self.lock:
            self._raw_cjk_memo[term] = raw
            while len(self._raw_cjk_memo) > _CJK_RAW_MEMO:
                self._raw_cjk_memo.popitem(last=False)

    def _latin_postings_from_inv(self, term: str) -> tuple[array, array, bytes, float]:
        assert self._inv_base is not None
        n_fields = len(self.fields)
        weights = tuple(_SEARCH_WEIGHTS.values())
        avgs = self.averages
        lengths = self.lengths
        b2d = self._inv_base_to_doc
        ov = self._inv_overlay
        base_raw = self._inv_base.latin.get(term)
        ov_raw = ov.latin.get(term) if ov is not None else None
        if base_raw is None and ov_raw is None:
            return array("I"), array("d"), b"", math.log(1 + (n_fields + 0.5) / 0.5)

        # Zero-remap fast path (cold start or freshly compacted base with no overlay).
        if b2d is None and ov_raw is None:
            if isinstance(base_raw, tuple):
                vals, extra = base_raw
            else:
                vals, extra = base_raw, None
            it = (vals,) if isinstance(vals, int) else vals
            df = 1 if isinstance(vals, int) else len(vals)
            idf = math.log(1 + (n_fields - df + 0.5) / (df + 0.5))
            docs = array("I")
            contributions = array("d")
            matched = bytearray()
            ei = 0
            for val in it:
                doc = val >> 16
                mask = (val >> 10) & 63
                cnt = val & 0x3FF
                dl = lengths[doc]
                if cnt:
                    fi = mask.bit_length() - 1
                    length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                    weighted_tf = weights[fi] * cnt / max(length_norm, 0.1)
                else:
                    assert extra is not None
                    weighted_tf = 0.0
                    m = mask
                    while m:
                        lsb = m & -m
                        fi = lsb.bit_length() - 1
                        m ^= lsb
                        c = extra[ei]
                        ei += 1
                        length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                        weighted_tf += weights[fi] * c / max(length_norm, 0.1)
                docs.append(doc)
                contributions.append(idf * (weighted_tf * 2.2) / (weighted_tf + 1.2))
                matched.append(mask)
            return docs, contributions, bytes(matched), idf

        # Base + Overlay path: collect surviving base & overlay (doc, mask, weighted_tf), merge sorted.
        def _extract(raw: int | array | tuple[int | array, array] | None, doc_map: array | tuple[int, ...] | None):
            out: list[tuple[int, int, float]] = []
            if raw is None:
                return out
            if isinstance(raw, tuple):
                vals, extra = raw
            else:
                vals, extra = raw, None
            it = (vals,) if isinstance(vals, int) else vals
            ei = 0
            for val in it:
                raw_doc = val >> 16
                mask = (val >> 10) & 63
                cnt = val & 0x3FF
                nd = raw_doc if doc_map is None else doc_map[raw_doc]
                if nd < 0:
                    if not cnt:
                        ei += mask.bit_count()
                    continue
                dl = lengths[nd]
                if cnt:
                    fi = mask.bit_length() - 1
                    length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                    weighted_tf = weights[fi] * cnt / max(length_norm, 0.1)
                else:
                    assert extra is not None
                    weighted_tf = 0.0
                    m = mask
                    while m:
                        lsb = m & -m
                        fi = lsb.bit_length() - 1
                        m ^= lsb
                        c = extra[ei]
                        ei += 1
                        length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                        weighted_tf += weights[fi] * c / max(length_norm, 0.1)
                out.append((nd, mask, weighted_tf))
            return out

        base_items = _extract(base_raw, b2d)
        ov_items = _extract(ov_raw, self._inv_overlay_docs) if ov_raw is not None else []
        merged = _merge_sorted_by_doc(base_items, ov_items)

        df = len(merged)
        idf = math.log(1 + (n_fields - df + 0.5) / (df + 0.5))
        docs = array("I")
        contributions = array("d")
        matched = bytearray()
        for doc, mask, weighted_tf in merged:
            docs.append(doc)
            contributions.append(idf * (weighted_tf * 2.2) / (weighted_tf + 1.2))
            matched.append(mask)
        return docs, contributions, bytes(matched), idf

    def _latin_doc_masks(self, term: str) -> tuple[array, bytes]:
        assert self._inv_base is not None
        b2d = self._inv_base_to_doc
        ov = self._inv_overlay
        base_raw = self._inv_base.latin.get(term)
        ov_raw = ov.latin.get(term) if ov is not None else None
        if base_raw is None and ov_raw is None:
            return array("I"), b""

        def _pairs(raw: int | array | tuple[int | array, array] | None, doc_map: array | tuple[int, ...] | None):
            out: list[tuple[int, int]] = []
            if raw is None:
                return out
            vals = raw[0] if isinstance(raw, tuple) else raw
            it = (vals,) if isinstance(vals, int) else vals
            for val in it:
                raw_doc = val >> 16
                nd = raw_doc if doc_map is None else doc_map[raw_doc]
                if nd >= 0:
                    out.append((nd, (val >> 10) & 63))
            return out

        return self._merge_doc_masks(_pairs(base_raw, b2d), _pairs(ov_raw, self._inv_overlay_docs))

    def _camel_doc_masks(self, term: str) -> tuple[array, bytes]:
        assert self._inv_base is not None
        b2d = self._inv_base_to_doc
        ov = self._inv_overlay
        base_raw = self._inv_base.camel.get(term)
        ov_raw = ov.camel.get(term) if ov is not None else None
        if base_raw is None and ov_raw is None:
            return array("I"), b""

        def _pairs(raw: int | array | None, doc_map: array | tuple[int, ...] | None):
            out: list[tuple[int, int]] = []
            if raw is None:
                return out
            it = (raw,) if isinstance(raw, int) else raw
            for val in it:
                raw_doc = val >> 6
                nd = raw_doc if doc_map is None else doc_map[raw_doc]
                if nd >= 0:
                    out.append((nd, val & 63))
            return out

        return self._merge_doc_masks(_pairs(base_raw, b2d), _pairs(ov_raw, self._inv_overlay_docs))

    @staticmethod
    def _merge_doc_masks(
        base_pairs: list[tuple[int, int]],
        ov_pairs: list[tuple[int, int]],
    ) -> tuple[array, bytes]:
        merged = _merge_sorted_by_doc(base_pairs, ov_pairs)
        docs = array("I")
        masks = bytearray()
        for doc, mask in merged:
            docs.append(doc)
            masks.append(mask)
        return docs, bytes(masks)

    def _cjk_candidate_docs(self, non_ascii: tuple[str, ...]) -> list[int]:
        assert self._inv_base is not None
        b2d = self._inv_base_to_doc
        base_bm: int | None = self._inv_surviving_mask if b2d is not None else None
        base_map = self._inv_base.cjk_bm
        for ch in non_ascii:
            cbm = base_map.get(ch, 0)
            if not cbm:
                base_bm = 0
                break
            base_bm = cbm if base_bm is None else (base_bm & cbm)
            if not base_bm:
                break
        base_docs: list[int] = []
        if base_bm:
            bm = base_bm
            if b2d is None:
                while bm:
                    lsb = bm & -bm
                    base_docs.append(lsb.bit_length() - 1)
                    bm ^= lsb
            else:
                while bm:
                    lsb = bm & -bm
                    base_docs.append(b2d[lsb.bit_length() - 1])
                    bm ^= lsb

        ov = self._inv_overlay
        if ov is None:
            return base_docs
        ov_bm: int | None = None
        ov_map = ov.cjk_bm
        for ch in non_ascii:
            cbm = ov_map.get(ch, 0)
            if not cbm:
                ov_bm = 0
                break
            ov_bm = cbm if ov_bm is None else (ov_bm & cbm)
            if not ov_bm:
                break
        if not ov_bm:
            return base_docs
        ov_docs_map = self._inv_overlay_docs
        ov_docs: list[int] = []
        bm = ov_bm
        while bm:
            lsb = bm & -bm
            ov_docs.append(ov_docs_map[lsb.bit_length() - 1])
            bm ^= lsb
        return _merge_sorted_by_doc(base_docs, ov_docs)

    def _cjk_postings_from_inv(self, term: str, key: int) -> tuple[array, array, bytes, float]:
        assert self._inv_base is not None
        n_fields = len(self.fields)
        weights = tuple(_SEARCH_WEIGHTS.values())
        avgs = self.averages
        lengths = self.lengths
        b2d = self._inv_base_to_doc
        ov = self._inv_overlay
        base_csr = self._inv_base.cjk
        b_pos = bisect.bisect_left(base_csr.keys, key)
        has_base = b_pos < len(base_csr.keys) and base_csr.keys[b_pos] == key
        ov_csr = ov.cjk if ov is not None else None
        has_ov = False
        o_pos = 0
        if ov_csr is not None and ov_csr.keys:
            o_pos = bisect.bisect_left(ov_csr.keys, key)
            has_ov = o_pos < len(ov_csr.keys) and ov_csr.keys[o_pos] == key
        if not has_base and not has_ov:
            return array("I"), array("d"), b"", math.log(1 + (n_fields + 0.5) / 0.5)

        is_bigram = len(term) == 2

        # Zero-remap fast path (cold start or freshly compacted base with no overlay).
        if b2d is None and not has_ov:
            p0, p1 = base_csr.p_off[b_pos], base_csr.p_off[b_pos + 1]
            ei = base_csr.e_off[b_pos]
            df = p1 - p0
            idf = math.log(1 + (n_fields - df + 0.5) / (df + 0.5))
            term_weight = (
                math.sqrt(df / max(1, min(self.characters[term[0]], self.characters[term[1]])))
                if is_bigram
                else 1.0
            )
            scale = term_weight * idf
            docs = array("I")
            contributions = array("d")
            matched = bytearray()
            extra = base_csr.extra
            for val in base_csr.postings[p0:p1]:
                doc = val >> 16
                mask = (val >> 10) & 63
                cnt = val & 0x3FF
                dl = lengths[doc]
                if cnt:
                    fi = mask.bit_length() - 1
                    length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                    weighted_tf = weights[fi] * cnt / max(length_norm, 0.1)
                else:
                    weighted_tf = 0.0
                    m = mask
                    while m:
                        lsb = m & -m
                        fi = lsb.bit_length() - 1
                        m ^= lsb
                        c = extra[ei]
                        ei += 1
                        length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                        weighted_tf += weights[fi] * c / max(length_norm, 0.1)
                docs.append(doc)
                contributions.append(scale * (weighted_tf * 2.2) / (weighted_tf + 1.2))
                matched.append(mask)
            return docs, contributions, bytes(matched), idf

        # Base + Overlay path: extract surviving base & overlay (doc, mask, weighted_tf), merge sorted.
        def _extract_csr(
            csr: _CjkCsrIndex, pos: int, doc_map: array | tuple[int, ...] | None
        ) -> list[tuple[int, int, float]]:
            p0, p1 = csr.p_off[pos], csr.p_off[pos + 1]
            ei = csr.e_off[pos]
            extra = csr.extra
            out: list[tuple[int, int, float]] = []
            for val in csr.postings[p0:p1]:
                raw_doc = val >> 16
                mask = (val >> 10) & 63
                cnt = val & 0x3FF
                nd = raw_doc if doc_map is None else doc_map[raw_doc]
                if nd < 0:
                    if not cnt:
                        ei += mask.bit_count()
                    continue
                dl = lengths[nd]
                if cnt:
                    fi = mask.bit_length() - 1
                    length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                    weighted_tf = weights[fi] * cnt / max(length_norm, 0.1)
                else:
                    weighted_tf = 0.0
                    m = mask
                    while m:
                        lsb = m & -m
                        fi = lsb.bit_length() - 1
                        m ^= lsb
                        c = extra[ei]
                        ei += 1
                        length_norm = 0.25 + 0.75 * (dl[fi] / avgs[fi])
                        weighted_tf += weights[fi] * c / max(length_norm, 0.1)
                out.append((nd, mask, weighted_tf))
            return out

        base_items = _extract_csr(base_csr, b_pos, b2d) if has_base else []
        ov_items = _extract_csr(ov_csr, o_pos, self._inv_overlay_docs) if (has_ov and ov_csr is not None) else []
        merged = _merge_sorted_by_doc(base_items, ov_items)
        df = len(merged)
        idf = math.log(1 + (n_fields - df + 0.5) / (df + 0.5))
        term_weight = (
            math.sqrt(df / max(1, min(self.characters[term[0]], self.characters[term[1]])))
            if is_bigram
            else 1.0
        )
        scale = term_weight * idf
        docs = array("I")
        contributions = array("d")
        matched = bytearray()
        for doc, mask, weighted_tf in merged:
            docs.append(doc)
            contributions.append(scale * (weighted_tf * 2.2) / (weighted_tf + 1.2))
            matched.append(mask)
        return docs, contributions, bytes(matched), idf

    def postings(self, term: str) -> tuple[array, array, bytes, float]:
        """The concepts ``term`` matches in record order, its score contribution to each, the
        fields it matches there (bit i for field i of ``_SEARCH_WEIGHTS``), and the term's IDF."""
        with self.lock:
            if term in self.memo:
                self.memo.move_to_end(term)
                return self.memo[term]
        is_latin = bool(_LATIN_TERM_RE.fullmatch(term))
        if is_latin and len(term) >= 2 and self._inv_base is not None:
            return self._memo_store(term, self._latin_postings_from_inv(term))
        if not is_latin:
            if self._inv_base is not None:
                cjk_key = _cjk_csr_key(term)
                if cjk_key is not None:
                    return self._memo_store(term, self._cjk_postings_from_inv(term, cjk_key))
            raw_cached: tuple[array, bytes, array] | None = None
            with self.lock:
                if term in self._raw_cjk_memo:
                    self._raw_cjk_memo.move_to_end(term)
                    raw_cached = self._raw_cjk_memo[term]
            if raw_cached is not None:
                return self._memo_store(term, self._score_raw_cjk(term, raw_cached))
            if self._inv_base is not None:
                non_ascii = tuple(dict.fromkeys(ch for ch in term if ch > "\x7f"))
                if non_ascii:
                    cand_docs = self._cjk_candidate_docs(non_ascii)
                    docs = array("I")
                    masks = bytearray()
                    tfs = array("H")
                    fields_all = self.fields
                    for doc in cand_docs:
                        frow = fields_all[doc]
                        mask = 0
                        for i, text in enumerate(frow):
                            if term in text:
                                c = text.count(term)
                                if c:
                                    mask |= 1 << i
                                    if tfs.typecode == "H" and c > 65535:
                                        tfs = array("I", tfs)
                                    tfs.append(c)
                        if mask:
                            docs.append(doc)
                            masks.append(mask)
                    raw_entry = (docs, bytes(masks), tfs)
                    self._raw_cjk_store(term, raw_entry)
                    return self._memo_store(term, self._score_raw_cjk(term, raw_entry))
        docs, counts = array("I"), []
        if is_latin:
            needle = f" {term} "
            double = f" {term} {term} "
            for doc, fields in enumerate(self.fields):
                row = None
                for i, text in enumerate(fields):
                    if needle in text:
                        c = text.count(needle) if double not in text else text.split().count(term)
                        if row is None:
                            row = [0, 0, 0, 0, 0, 0]
                        row[i] = c
                if row is not None:
                    docs.append(doc)
                    counts.append(row)
        else:
            for doc, fields in enumerate(self.fields):
                row = None
                for i, text in enumerate(fields):
                    if term in text:
                        c = text.count(term)
                        if c:
                            if row is None:
                                row = [0, 0, 0, 0, 0, 0]
                            row[i] = c
                if row is not None:
                    docs.append(doc)
                    counts.append(row)
        df = len(docs)
        # A CJK bigram is only a guess at a word.  A real word (``冻结``) holds most uses of its
        # rarer character; a bigram straddling two words (``费多`` of ``免费多少``) holds few, so
        # its weight is the square root of that share and filler bigrams count for little.
        term_weight = 1.0
        if not is_latin and _CJK_BIGRAM_RE.fullmatch(term):
            term_weight = math.sqrt(df / max(1, min(self.characters[char] for char in term)))
        return self._memo_store(term, self._score_postings(docs, counts, term_weight=term_weight))

    def phrase_postings(self, phrase: str) -> tuple[array, array, bytes, float]:
        """Contiguous multi-word Latin phrase postings across both ``self.fields`` and
        ``self.camel_fields`` (used for zero-posting CamelCase identifier fallback)."""
        key = f"\x01p:{phrase}"
        with self.lock:
            if key in self.memo:
                self.memo.move_to_end(key)
                return self.memo[key]
        needle = f" {phrase} "
        double = f" {phrase} {phrase} "
        overlap_re = None
        docs, counts = array("I"), []
        if self._inv_base is not None:
            parts = phrase.split()
            latin_ge2 = tuple(dict.fromkeys(p for p in parts if len(p) >= 2 and _LATIN_TERM_RE.fullmatch(p)))
            if latin_ge2:
                f_cand = _intersect_field_masks([self._latin_doc_masks(p) for p in latin_ge2])
                if parts and all(len(p) >= 2 and _LATIN_TERM_RE.fullmatch(p) for p in parts):
                    c_cand = _intersect_field_masks([self._camel_doc_masks(p) for p in dict.fromkeys(parts)])
                else:
                    c_cand = {}
                cand_docs = sorted(set(f_cand) | set(c_cand))
                fields_all = self.fields
                camel_all = self.camel_fields
                for doc in cand_docs:
                    fm = f_cand.get(doc, 0)
                    cm = c_cand.get(doc, 0)
                    um = fm | cm
                    bf = fields_all[doc]
                    cf = camel_all[doc]
                    row = None
                    for i in range(6):
                        if not ((um >> i) & 1):
                            continue
                        c = 0
                        if (fm >> i) & 1:
                            text = bf[i]
                            if text and needle in text:
                                if double not in text:
                                    c += text.count(needle)
                                else:
                                    if overlap_re is None:
                                        overlap_re = re.compile(rf"(?<= ){re.escape(phrase)}(?= )")
                                    c += len(overlap_re.findall(text))
                        if (cm >> i) & 1:
                            text = cf[i]
                            if text and needle in text:
                                if double not in text:
                                    c += text.count(needle)
                                else:
                                    if overlap_re is None:
                                        overlap_re = re.compile(rf"(?<= ){re.escape(phrase)}(?= )")
                                    c += len(overlap_re.findall(text))
                        if c:
                            if row is None:
                                row = [0, 0, 0, 0, 0, 0]
                            row[i] = c
                    if row is not None:
                        docs.append(doc)
                        counts.append(row)
                return self._memo_store(key, self._score_postings(docs, counts))
        for doc, (bf, cf) in enumerate(zip(self.fields, self.camel_fields, strict=True)):
            row = None
            for i in range(6):
                c = 0
                for text in (bf[i], cf[i]):
                    if text and needle in text:
                        if double not in text:
                            c += text.count(needle)
                        else:
                            if overlap_re is None:
                                overlap_re = re.compile(rf"(?<= ){re.escape(phrase)}(?= )")
                            c += len(overlap_re.findall(text))
                if c:
                    if row is None:
                        row = [0, 0, 0, 0, 0, 0]
                    row[i] = c
            if row is not None:
                docs.append(doc)
                counts.append(row)
        return self._memo_store(key, self._score_postings(docs, counts))

    def camel_term_postings(self, term: str) -> tuple[array, array, bytes, float]:
        """Single-word Latin postings across both ``self.fields`` and ``self.camel_fields``
        (secondary fallback when a CamelCase query's contiguous phrase also has 0 hits)."""
        key = f"\x01c:{term}"
        with self.lock:
            if key in self.memo:
                self.memo.move_to_end(key)
                return self.memo[key]
        needle = f" {term} "
        double = f" {term} {term} "
        docs, counts = array("I"), []
        if self._inv_base is not None and len(term) >= 2 and _LATIN_TERM_RE.fullmatch(term):
            fd, fm_b = self._latin_doc_masks(term)
            cd, cm_b = self._camel_doc_masks(term)
            f_cand = dict(zip(fd, fm_b, strict=True))
            c_cand = dict(zip(cd, cm_b, strict=True))
            fields_all = self.fields
            camel_all = self.camel_fields
            for doc in sorted(set(f_cand) | set(c_cand)):
                fm = f_cand.get(doc, 0)
                cm = c_cand.get(doc, 0)
                um = fm | cm
                bf = fields_all[doc]
                cf = camel_all[doc]
                row = None
                for i in range(6):
                    if not ((um >> i) & 1):
                        continue
                    c = 0
                    if (fm >> i) & 1:
                        text = bf[i]
                        if text and needle in text:
                            c += text.count(needle) if double not in text else text.split().count(term)
                    if (cm >> i) & 1:
                        text = cf[i]
                        if text and needle in text:
                            c += text.count(needle) if double not in text else text.split().count(term)
                    if c:
                        if row is None:
                            row = [0, 0, 0, 0, 0, 0]
                        row[i] = c
                if row is not None:
                    docs.append(doc)
                    counts.append(row)
            return self._memo_store(key, self._score_postings(docs, counts))
        for doc, (bf, cf) in enumerate(zip(self.fields, self.camel_fields, strict=True)):
            row = None
            for i in range(6):
                c = 0
                for text in (bf[i], cf[i]):
                    if text and needle in text:
                        c += text.count(needle) if double not in text else text.split().count(term)
                if c:
                    if row is None:
                        row = [0, 0, 0, 0, 0, 0]
                    row[i] = c
            if row is not None:
                docs.append(doc)
                counts.append(row)
        return self._memo_store(key, self._score_postings(docs, counts))

    def camel_field_postings(self, term: str) -> tuple[array, bytes]:
        """Single-word Latin ``(docs, field_masks)`` across ``self.camel_fields`` only (bounded LRU)."""
        with self.lock:
            if term in self._camel_memo:
                self._camel_memo.move_to_end(term)
                return self._camel_memo[term]
        if self._inv_base is not None and _LATIN_TERM_RE.fullmatch(term):
            entry = self._camel_doc_masks(term)
        else:
            needle = f" {term} "
            docs, masks = array("I"), bytearray()
            for doc, cf in enumerate(self.camel_fields):
                mask = 0
                for i in range(6):
                    ct = cf[i]
                    if ct and needle in ct:
                        mask |= 1 << i
                if mask:
                    docs.append(doc)
                    masks.append(mask)
            entry = (docs, bytes(masks))
        if len(term) <= _MEMO_TERM_CHARS:
            with self.lock:
                self._camel_memo[term] = entry
                while len(self._camel_memo) > _CAMEL_POSTINGS_MEMO:
                    self._camel_memo.popitem(last=False)
        return entry

    def subphrase_weights(
        self,
        sub: str,
        base_postings: dict[str, tuple[array, array, bytes, float]] | None = None,
    ) -> tuple[array, array]:
        """Best matching field weight per concept for compound subphrase ``sub`` across
        ``self.fields`` and ``self.camel_fields``, prefiltered by postings+field-mask intersection
        and cached in a bounded per-snapshot LRU memo."""
        with self.lock:
            if sub in self._sub_memo:
                self._sub_memo.move_to_end(sub)
                return self._sub_memo[sub]
        needle = _phrase_needle(sub)
        if not needle:
            return array("I"), array("d")
        parts = sub.split()
        toks = tuple(dict.fromkeys(p for p in parts if len(p) >= 2))
        weights = tuple(_SEARCH_WEIGHTS.values())
        fields_all = self.fields
        camel_all = self.camel_fields
        best: dict[int, float] = {}
        bmap = base_postings or {}
        tok_df: dict[str, int] = {}
        # 1. Exact dfields match: intersect constituent postings + field bitmasks so only candidate
        #    docs/fields carrying every len>=2 token in the same field are substring-checked.
        if toks:
            d_entries: list[tuple[array, bytes]] = []
            missing = False
            for t in toks:
                pe = bmap.get(t)
                if pe is None:
                    pe = self.postings(t)
                df = len(pe[0])
                tok_df[t] = df
                if df == 0:
                    missing = True
                    break
                d_entries.append((pe[0], pe[2]))
            if not missing:
                for d, cm in _intersect_field_masks(d_entries).items():
                    df_row = fields_all[d]
                    for i in range(6):
                        if (cm >> i) & 1 and needle in df_row[i]:
                            best[d] = weights[i]
                            break
        else:
            for d, df_row in enumerate(fields_all):
                for i in range(6):
                    if needle in df_row[i]:
                        best[d] = weights[i]
                        break
        # 2. Exact cfields match: only when CamelCase splits can mathematically produce ``sub``.
        #    Scan rarest token first (by base postings DF) and short-circuit as soon as empty.
        if _sub_can_match_camel(sub):
            fallback_df = len(fields_all) + 1
            utoks = sorted(
                dict.fromkeys(parts),
                key=lambda t: tok_df[t] if t in tok_df else (len(bmap[t][0]) if t in bmap else fallback_df),
            )
            cand: dict[int, int] | None = None
            for t in utoks:
                cdocs, cmasks = self.camel_field_postings(t)
                if len(cdocs) == 0:
                    cand = {}
                    break
                if cand is None:
                    cand = dict(zip(cdocs, cmasks, strict=True))
                else:
                    nxt: dict[int, int] = {}
                    for d, m in zip(cdocs, cmasks, strict=True):
                        pm = cand.get(d)
                        if pm is not None:
                            cm = pm & m
                            if cm:
                                nxt[d] = cm
                    cand = nxt
                    if not cand:
                        break
            if cand:
                for d, cm in cand.items():
                    cur = best.get(d, 0.0)
                    if cur >= weights[0]:
                        continue
                    cf = camel_all[d]
                    for i in range(6):
                        w = weights[i]
                        if w <= cur:
                            break
                        if (cm >> i) & 1 and needle in cf[i]:
                            best[d] = w
                            break
        entry = (array("I", best.keys()), array("d", best.values()))
        if len(sub) <= _MEMO_TERM_CHARS:
            with self.lock:
                self._sub_memo[sub] = entry
                while len(self._sub_memo) > _SUBPHRASE_MEMO:
                    self._sub_memo.popitem(last=False)
        return entry


def search(root: Path, query: str, top_k: int | None = 10) -> list[dict]:
    """Explainable multi-field BM25-style retrieval with identity-field exact-phrase priority.

    Directory depth is irrelevant: every valid concept is searched.  The scoring is
    domain-agnostic: an active exact phrase in an identity field (path, title, aliases)
    ranks first, then the score, in which each term
    counts by its rarity and a CJK bigram also by how word-like it is in the bundle, so
    a long document matching the filler bigrams of a natural question does not outrank
    one matching its distinctive terms.  Coverage explains a hit but no longer ranks it.
    Trust/freshness remains a tie-breaker, never a recall filter.
    """
    return search_page(root, query, top_k)[0]


def search_page(root: Path, query: str, top_k: int | None = 10) -> tuple[list[dict], int]:
    """The first ``top_k`` results of ``search`` and the number of concepts that matched; only the
    rows returned get a snippet."""
    return hybrid_search_page(root, query, top_k)[:2]


def _attach_navigation(
    rows: list[dict],
    snapshot: _Snapshot,
    records: dict[str, tuple[dict, str]] | None = None,
    path_to_doc: dict[str, int] | None = None,
) -> None:
    """Annotate returned search rows with optional ``superseded_by`` and inbound ``hub`` pointers."""
    if not rows:
        return
    graph = snapshot.derived.get(_LinkGraph)
    if graph is None and any(rec[1].startswith("hubs/") for rec in snapshot.records):
        graph = _derived(snapshot, _LinkGraph)
    p2d = path_to_doc
    if records is None and p2d is None:
        si = snapshot.derived.get(_SearchIndex)
        if si is not None:
            p2d = si.path_to_doc
    rec_map = (
        records
        if records is not None
        else (None if p2d is not None else {rel: (fm, body) for _path, rel, fm, body, _text in snapshot.records})
    )
    snap_records = snapshot.records
    for row in rows:
        rel = str(row.get("path") or "")
        if rec_map is not None:
            fm = rec_map[rel][0] if rel in rec_map else None
        elif p2d is not None:
            di = p2d.get(rel)
            fm = snap_records[di][2] if di is not None else None
        else:
            fm = None
        if isinstance(fm, dict):
            sup = fm.get("superseded_by")
            if isinstance(sup, str) and sup.strip():
                row["superseded_by"] = sup.strip()
        if graph is not None and not rel.startswith("hubs/") and rel in graph.concepts:
            hubs = [src for src in graph.inbound_of(rel) if src.startswith("hubs/")]
            if hubs:
                row["hub"] = hubs[0]


def hybrid_search_page(root: Path, query: str, top_k: int | None = 10) -> tuple[list[dict], int, dict | None]:
    """``search_page`` plus how it was retrieved. With embedding configured (``vectors.settings``)
    the lexical ranking is fused with the concepts' semantic ranking; whenever that is not
    available the lexical rows come back unchanged and ``retrieval`` says why. Without it, rows
    and total are exactly the lexical search's and ``retrieval`` is None.

    ``total`` stays the number of lexical matches either way (plus the concepts only the semantic
    side found), so it never depends on the embedder's health: the fused order comes first, then
    every remaining lexical match in lexical order."""
    vstore = _vectors.store(root)
    if vstore is None:
        rows, total = _lexical_search_page(root, query, top_k)
        return rows, total, None
    snapshot, index = _vector_view(root, vstore)
    effective_query, _ = _strip_boolean_operators(query)
    vec_future = _VECTOR_POOL.submit(vstore.rank, index, effective_query) if effective_query.strip() else None
    lex_eval = _lexical_eval(root, query, snapshot)
    vector, why = vec_future.result() if vec_future is not None else ([], "empty query")
    state = _vector_state(vstore.state(index))
    if not vector:
        if lex_eval is None:
            return [], 0, {"mode": "lexical", "reason": why, **state}
        ranked, total = lex_eval.top_lexical(top_k=top_k, apply_active_quality=True, query=effective_query)
        rows = _lexical_rows(ranked, query)
        _attach_navigation(rows, snapshot, path_to_doc=lex_eval.index.path_to_doc)
        for row in rows:
            row["retrieval"] = "lexical"
        return rows, total, {"mode": "lexical", "reason": why, **state}
    # Hybrid path applies damped active quality only to active identity-field exact-phrase hits
    # (which fuse() keeps in lexical order without scaling); all other active hits stay at 1.0 and
    # are scaled once in fuse().
    search_index = lex_eval.index if lex_eval is not None else _derived(snapshot, _SearchIndex)
    p2d = search_index.path_to_doc
    snap_records = search_index.records
    _metas, _ranks, all_mults = search_index.metadata_view()
    if lex_eval is not None:
        rrf_lexical, phrase, rest_hyb = lex_eval.hybrid_candidates()
    else:
        rrf_lexical, phrase, rest_hyb = [], set(), []
    multipliers: dict[str, float] = {}
    for path in (*rrf_lexical[:_vectors.CANDIDATES], *vector[:_vectors.CANDIDATES]):
        if path in multipliers:
            continue
        di = p2d.get(path)
        if di is not None:
            multipliers[path] = all_mults[di]
    fused = _vectors.fuse(rrf_lexical, phrase, vector, effective_query, multipliers=multipliers)
    if lex_eval is not None:
        vector_only_in_fused = sum(1 for p in fused if lex_eval.matched_doc_for_path(p) is None)
        total = lex_eval.total + vector_only_in_fused
    else:
        total = len(fused)

    if top_k is not None and top_k <= 0:
        return [], total, {"mode": "hybrid", **state}
    if top_k is not None and top_k <= len(fused):
        order_slice = fused[:top_k]
    elif lex_eval is None:
        order_slice = fused if top_k is None else fused[:top_k]
    else:
        placed = set(fused)
        if top_k is None:
            rest_hyb.sort(reverse=True)
            extra_docs = rest_hyb
        else:
            extra_docs = heapq.nlargest(top_k, rest_hyb)
        order_slice = list(fused)
        for item in extra_docs:
            p = snap_records[item[4]][1]
            if p not in placed:
                order_slice.append(p)
                if top_k is not None and len(order_slice) >= top_k:
                    break

    vector_rank = {path: i + 1 for i, path in enumerate(vector)}
    rows = []
    for path in order_slice:
        matched_doc = lex_eval.matched_doc_for_path(path) if lex_eval is not None else None
        if matched_doc is not None and lex_eval is not None:
            entry = lex_eval.materialize_doc(matched_doc, apply_active_quality=False)
            (row,) = _lexical_rows([entry], query)
            row["retrieval"] = "both" if path in vector_rank else "lexical"
        else:
            di = p2d.get(path)
            if di is None:
                continue
            _p, _rel, fm, body, _t = snap_records[di]
            row = _vector_only_row(path, fm, body)
            row["retrieval"] = "vector"
        if path in vector_rank:
            row["vector_rank"] = vector_rank[path]
        rows.append(row)
    _attach_navigation(rows, snapshot, path_to_doc=p2d)
    return rows, total, {"mode": "hybrid", **state}


def embedding_state(root: Path) -> dict | None:
    """The semantic index's state for /health (None when embedding is not configured): the prepared
    snapshot's while the warmer serves one (``_vector_view``), else the current snapshot's, whose
    background build it starts, so a fresh mirror embeds before its first search. Never waits."""
    vstore = _vectors.store(root)
    if vstore is None:
        return None
    _snapshot_unused, index = _vector_view(root, vstore)
    return vstore.state(index)


def prepared_ready(root: Path) -> bool:
    """Whether the warmer currently serves a live prepared snapshot with its search index, link
    graph, listing and (when embedding is configured) a complete built chunk matrix."""
    view = _ready_view(root)
    if view is None:
        return False
    derived = view.snapshot.derived
    if _SearchIndex not in derived or _LinkGraph not in derived or _Listing not in derived:
        return False
    if _vectors.settings() is not None:
        index = view.index
        if index is None or index.pending:
            return False
        if index.owners and index.matrix is None:
            return False
    return True


def _vector_view(root: Path, vstore) -> tuple[_Snapshot, object]:
    """The snapshot and chunk index a read uses: the prepared pair (``_ready_view``), never moving
    the builder off the warmer's newer snapshot; else the current snapshot's index, which starts
    its build. A builder that gave up on a failing endpoint is restarted by a read either way."""
    view = _ready_view(root)
    if view is not None and view.index is not None:
        if view.index.pending:
            vstore.retry()
        return view.snapshot, view.index
    snapshot = _snapshot(root)
    return snapshot, vstore.ensure(snapshot, _embedding_inputs(snapshot))


def warm(root: Path) -> bool:
    """Prepare the bundle's next snapshot before a read asks, then hand it to reads (``_ready_view``).

    The service's warmer calls it every EMBED_WARM_S. A pass whose files match the prepared
    snapshot costs one stat walk. Otherwise it scans them (``_snapshot``), registers/starts
    embedding changed chunks (unless the builder gave up on a failing endpoint, left to the next
    search), and builds the search index, link graph and listing (~0.7, ~0.2 and ~0.01 s on this
    Mac for the production bundle, 2026-11-13). It hands the new snapshot over only once it is
    settled and, with embedding, its chunks are embedded and their matrix built, or the builder has
    given up; until then reads keep the previous one. True when it left a pull to hand over later,
    so the warmer looks again soon instead of a whole EMBED_WARM_S later."""
    generation = _generation
    now = time.monotonic()
    view = _prepared.get(root)
    if view is not None and view.generation == generation and _expired(view, now):
        # Reads have already moved past it to newer files: a later pass must never hand it back.
        with _snapshot_guard:
            if _prepared.get(root) is view:
                del _prepared[root]
        view = None
        _malloc.trim()  # its snapshot, indexes and matrix were freed with the last reference
    if view is not None and view.generation == generation:
        view.checked_at = now
        if view.snapshot.fingerprint == _fingerprint(root):
            view.changed_at = None
            if view.index is not None and view.index.owners and not view.index.pending:
                view.index.ready_matrix()  # a builder a search restarted has finished: build it here
            return False
        if view.changed_at is None:
            view.changed_at = now
    snapshot = _snapshot(root)
    if not snapshot.settled:
        return True  # a file changed within the racy window: the next pass scans it again
    vstore = _vectors.store(root)
    index = None
    if vstore is not None:
        index = vstore.ensure(snapshot, _embedding_inputs(snapshot), restart=False)
    search_index = _derived(snapshot, _SearchIndex)
    _derived(snapshot, _LinkGraph)
    _derived(snapshot, _Listing)
    # Incremental pull: previous snapshot already has _GrepIndex (~22 ms Base+Overlay) -> build
    # before handover so the first grep after a pull hits a hot index with zero wait.
    if _previous_derived(snapshot, _GrepIndex) is not None:
        _derived(snapshot, _GrepIndex)
    if vstore is not None and index is not None:
        if not index.pending:
            if index.owners:
                index.ready_matrix()
        elif not vstore.gave_up:
            return True  # the builder is embedding the pull: a later pass hands it over
    handover = time.monotonic()
    with _snapshot_guard:
        if generation != _generation:
            return False  # a writer mutation overlapped this pass: its snapshot is never read
        replaced = _prepared.get(root)
        _prepared[root] = _Prepared(snapshot, index, generation, handover)
    freed = replaced is not None and replaced.snapshot is not snapshot
    view = replaced = None  # the last references to the previous generation (its snapshot, indexes, matrix)
    if freed:
        _malloc.trim()  # once they are gone: the trims at its scan and matrix ran while reads still held it
    if vstore is not None:
        need_idx = search_index._needs_persist and not search_index._persisted
        need_cjk = search_index._needs_cjk_persist and not search_index._cjk_persisted
        if need_idx or need_cjk:
            shared_keys = search_index._keys
            if shared_keys is None and need_idx and need_cjk:
                shared_keys = [
                    _search_entry_key(_raw_search_inputs(rec[1], rec[2], rec[3])) for rec in search_index.records
                ]
                search_index._keys = shared_keys
            if need_idx:
                _persist_search_index_cache(root, search_index)
                search_index._persisted = True
            if need_cjk:
                _persist_cjk_csr_cache(root, search_index, keys=shared_keys)
                search_index._cjk_persisted = True
            search_index._keys = None
    # Cold start (no prior _GrepIndex to reuse): build after handover so cold-start /health
    # readiness and /search never wait for the full bitset build, then trim temporary buffers.
    if _GrepIndex not in snapshot.derived and generation == _generation:
        _derived(snapshot, _GrepIndex)
        with _snapshot_guard:
            cur_view = _prepared.get(root)
            if cur_view is not None and cur_view.snapshot is snapshot:
                cur_view.checked_at = time.monotonic()
        _malloc.trim()
    return False


def _embedding_inputs(snapshot: _Snapshot) -> list[tuple[str, str, str, str]]:
    return [(rel, fm.get("title") or "", fm.get("description") or "", body)
            for _path, rel, fm, body, _text in snapshot.records]


def _vector_state(state: dict) -> dict:
    return {"embedding": {k: state[k] for k in ("model", "chunks", "embedded", "ready", "error") if k in state}}


def _vector_only_row(rel: str, fm: dict, body: str) -> dict:
    """A search row for a concept only the semantic ranking found: the lexical row's fields, no
    lexical score or matched terms; the description already explains it, so the snippet is empty
    unless there is no description (then the body's opening line)."""
    meta = concept_metadata(fm)
    description = str(fm.get("description") or "")
    return {"path": rel, "title": fm.get("title"), "type": fm.get("type"),
            "tags": list(fm.get("tags") or []), "score": None,
            "match": {"phrase": False, "coverage": 0.0, "fields": [], "terms": []},
            "description": fm.get("description"),
            "snippet": "" if description else _snippet(body, "", ()), **meta}


def _lexical_search_page(root: Path, query: str, top_k: int | None = 10) -> tuple[list[dict], int]:
    """The lexical ranking: every concept matching a query term, best first."""
    snapshot = _read_snapshot(root)
    lex_eval = _lexical_eval(root, query, snapshot)
    if lex_eval is None:
        return [], 0
    effective_query, _ = _strip_boolean_operators(query)
    ranked, total = lex_eval.top_lexical(top_k=top_k, apply_active_quality=True, query=effective_query)
    rows = _lexical_rows(ranked, query)
    _attach_navigation(rows, snapshot, path_to_doc=lex_eval.index.path_to_doc)
    return rows, total


_LEXICAL_ACTIVE_DAMP = 0.15  # active quality spread (~±3-4%) for pure lexical & hybrid identity-phrase hits
_WIDE_DENSE_POSTINGS_MIN = 512  # switch to dense array accumulation when total postings across query terms >= this


class _LexicalEval:
    """Intermediate lexical scoring state: avoids allocating 5,000+ ``match`` dicts & term lists
    on wide queries while preserving 100% bit-identical Top-K selection, exact ``total``,
    ``top_base``, dated-series crowding thresholds, and O(1) materialization for vector hits."""

    __slots__ = (
        "index",
        "records",
        "metas",
        "ranks",
        "mults",
        "term_names",
        "effective_n_terms",
        "matched_docs",
        "total",
        "top_base",
        "dense",
        "tbits_arr",
        "fmask_arr",
        "raw_arr",
        "nps_arr",
        "tbits_dict",
        "fmask_dict",
        "raw_dict",
        "nps_dict",
        "has_phrase_docs",
        "active_phrase_docs",
    )

    def __init__(
        self,
        *,
        index: _SearchIndex,
        metas: list[dict],
        ranks: list[int],
        mults: list[float],
        term_names: list[str],
        effective_n_terms: int,
        matched_docs: list[int],
        top_base: float,
        dense: bool,
        tbits_arr: list[int] | None,
        fmask_arr: list[int] | None,
        raw_arr: list[float] | None,
        nps_arr: list[float] | None,
        tbits_dict: dict[int, int] | None,
        fmask_dict: dict[int, int] | None,
        raw_dict: dict[int, float] | None,
        nps_dict: dict[int, float] | None,
        has_phrase_docs: set[int],
        active_phrase_docs: set[int],
    ) -> None:
        self.index = index
        self.records = index.records
        self.metas = metas
        self.ranks = ranks
        self.mults = mults
        self.term_names = term_names
        self.effective_n_terms = effective_n_terms
        self.matched_docs = matched_docs
        self.total = len(matched_docs)
        self.top_base = top_base
        self.dense = dense
        self.tbits_arr = tbits_arr
        self.fmask_arr = fmask_arr
        self.raw_arr = raw_arr
        self.nps_arr = nps_arr
        self.tbits_dict = tbits_dict
        self.fmask_dict = fmask_dict
        self.raw_dict = raw_dict
        self.nps_dict = nps_dict
        self.has_phrase_docs = has_phrase_docs
        self.active_phrase_docs = active_phrase_docs

    def matched_doc_for_path(self, path: str) -> int | None:
        di = self.index.path_to_doc.get(path)
        if di is None:
            return None
        if self.dense:
            assert self.tbits_arr is not None
            return di if self.tbits_arr[di] else None
        assert self.tbits_dict is not None
        return di if di in self.tbits_dict else None

    def _build_match(self, doc: int) -> dict:
        field_names = tuple(_SEARCH_WEIGHTS.keys())
        if self.dense:
            assert self.tbits_arr is not None and self.fmask_arr is not None
            tb = self.tbits_arr[doc]
            mask = self.fmask_arr[doc]
        else:
            assert self.tbits_dict is not None and self.fmask_dict is not None
            tb = self.tbits_dict[doc]
            mask = self.fmask_dict[doc]
        term_names = self.term_names
        mterms: list[str] = []
        t = tb
        while t:
            lsb = t & -t
            mterms.append(term_names[lsb.bit_length() - 1])
            t ^= lsb
        return {
            "phrase": doc in self.has_phrase_docs,
            "coverage": round(len(mterms) / self.effective_n_terms, 3),
            "fields": [name for i, name in enumerate(field_names) if mask >> i & 1],
            "terms": mterms,
        }

    def materialize_doc(
        self,
        doc: int,
        *,
        apply_active_quality: bool,
        eff_score: float | None = None,
    ) -> tuple:
        _path, rel, fm, body, _text = self.records[doc]
        meta = self.metas[doc]
        active_phrase = doc in self.active_phrase_docs
        if self.dense:
            assert self.raw_arr is not None and self.nps_arr is not None
            raw_score = self.raw_arr[doc]
            nps = self.nps_arr[doc]
        else:
            assert self.raw_dict is not None and self.nps_dict is not None
            raw_score = self.raw_dict[doc]
            nps = self.nps_dict[doc]
        if eff_score is None:
            mult = self.mults[doc]
            if mult <= _vectors.RRF_INACTIVE_CAP:
                eff = mult
            elif apply_active_quality or active_phrase:
                eff = 1.0 + _LEXICAL_ACTIVE_DAMP * (mult - 1.0)
            else:
                eff = 1.0
            eff_score = round(raw_score * eff, 4)
        match = self._build_match(doc)
        return (active_phrase, eff_score, self.ranks[doc], meta["generated_at"], (rel, fm, body, match, meta), nps)

    def materialize_all_raw(self) -> list[tuple]:
        """Full raw tuples for ``_lexical_scored`` compatibility in ascending ``doc`` order."""
        records = self.records
        metas = self.metas
        ranks = self.ranks
        mults = self.mults
        ap_docs = self.active_phrase_docs
        raw_src = self.raw_arr if self.dense else self.raw_dict
        nps_src = self.nps_arr if self.dense else self.nps_dict
        assert raw_src is not None and nps_src is not None
        out: list[tuple] = []
        for doc in sorted(self.matched_docs):
            _path, rel, fm, body, _text = records[doc]
            meta = metas[doc]
            match = self._build_match(doc)
            out.append(
                (
                    doc in ap_docs,
                    raw_src[doc],
                    mults[doc],
                    ranks[doc],
                    meta["generated_at"],
                    (rel, fm, body, match, meta),
                    nps_src[doc],
                )
            )
        return out

    def top_lexical(
        self,
        *,
        top_k: int | None,
        apply_active_quality: bool,
        query: str = "",
    ) -> tuple[list[tuple], int]:
        """Exact top-``top_k`` lexical entries matching ``_rank_lexical_scored(...)[:top_k]`` bit-for-bit."""
        if top_k is not None and top_k <= 0:
            return [], self.total
        metas = self.metas
        ranks = self.ranks
        mults = self.mults
        records = self.records
        ap_docs = self.active_phrase_docs
        inactive_cap = _vectors.RRF_INACTIVE_CAP
        damp = _LEXICAL_ACTIVE_DAMP
        raw_src = self.raw_arr if self.dense else self.raw_dict
        assert raw_src is not None

        ap_cands: list[tuple[float, int, str, int, int]] = []
        rest_scores: list[tuple[float, int]] = []
        for doc in self.matched_docs:
            mult = mults[doc]
            ap = doc in ap_docs
            if mult <= inactive_cap:
                eff = mult
            elif apply_active_quality or ap:
                eff = 1.0 + damp * (mult - 1.0)
            else:
                eff = 1.0
            sc = round(raw_src[doc] * eff, 4)
            if ap:
                ap_cands.append((sc, ranks[doc], metas[doc]["generated_at"], -doc, doc))
            else:
                rest_scores.append((sc, doc))

        ap_cands.sort(reverse=True)
        if top_k is not None and len(ap_cands) >= top_k:
            return [
                self.materialize_doc(x[4], apply_active_quality=apply_active_quality, eff_score=x[0])
                for x in ap_cands[:top_k]
            ], self.total

        need = None if top_k is None else (top_k - len(ap_cands))
        do_crowd = apply_active_quality and bool(query) and self.total > 1 and not _vectors.query_mentions_date(query)

        if need is None or len(rest_scores) <= need:
            pool = [
                (sc, ranks[d], metas[d]["generated_at"], -d, d)
                for sc, d in rest_scores
            ]
            pool.sort(reverse=True)
            if do_crowd and pool:
                first_paths = [records[x[4]][1] for x in ap_cands]
                rest_paths = [records[x[4]][1] for x in pool]
                inactive = {records[x[4]][1] for x in pool if mults[x[4]] <= inactive_cap}
                penalties = _vectors.series_crowd_penalties(
                    rest_paths, query, seed_paths=first_paths, inactive_paths=inactive,
                )
                if penalties:
                    # Preserve Timsort stability from the initial sort by sorting on (sc, rank, gen_at) only.
                    pool = [
                        (round(sc * penalties[records[d][1]], 4), rk, ga, nd, d)
                        if records[d][1] in penalties
                        else (sc, rk, ga, nd, d)
                        for sc, rk, ga, nd, d in pool
                    ]
                    pool.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            top_rest = pool if need is None else pool[:need]
        else:
            top_need = heapq.nlargest(
                need,
                ((sc, ranks[d], metas[d]["generated_at"], -d, d) for sc, d in rest_scores),
            )
            if do_crowd:
                # Any doc with pre-penalty score < round(cutoff * SERIES_CROWD_FLOOR, 4) can neither
                # overtake the top-`need` docs (whose post-penalty scores are all >= thresh) nor
                # affect series_crowd_penalties counts of any higher-scoring doc.
                thresh = round(top_need[-1][0] * _vectors.SERIES_CROWD_FLOOR, 4)
                pool = [
                    (sc, ranks[d], metas[d]["generated_at"], -d, d)
                    for sc, d in rest_scores
                    if sc >= thresh
                ]
                pool.sort(reverse=True)
                first_paths = [records[x[4]][1] for x in ap_cands]
                rest_paths = [records[x[4]][1] for x in pool]
                inactive = {records[x[4]][1] for x in pool if mults[x[4]] <= inactive_cap}
                penalties = _vectors.series_crowd_penalties(
                    rest_paths, query, seed_paths=first_paths, inactive_paths=inactive,
                )
                if penalties:
                    pool = [
                        (round(sc * penalties[records[d][1]], 4), rk, ga, nd, d)
                        if records[d][1] in penalties
                        else (sc, rk, ga, nd, d)
                        for sc, rk, ga, nd, d in pool
                    ]
                    pool.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
                top_rest = pool[:need]
            else:
                top_rest = top_need

        out = [
            self.materialize_doc(x[4], apply_active_quality=apply_active_quality, eff_score=x[0])
            for x in ap_cands
        ]
        out.extend(
            self.materialize_doc(x[4], apply_active_quality=apply_active_quality, eff_score=x[0])
            for x in top_rest
        )
        return out, self.total

    def hybrid_candidates(self) -> tuple[list[str], set[str], list[tuple[float, int, str, int, int]]]:
        """Exact ``(rrf_lexical, phrase_set, rest_hyb_tuples)`` for ``hybrid_search_page``."""
        metas = self.metas
        ranks = self.ranks
        mults = self.mults
        records = self.records
        ap_docs = self.active_phrase_docs
        inactive_cap = _vectors.RRF_INACTIVE_CAP
        damp = _LEXICAL_ACTIVE_DAMP
        raw_src = self.raw_arr if self.dense else self.raw_dict
        nps_src = self.nps_arr if self.dense else self.nps_dict
        assert raw_src is not None and nps_src is not None

        score_floor = self.top_base * _RRF_LEX_SCORE_FLOOR if self.top_base > 0.0 else 0.0
        ap_cands: list[tuple[float, int, str, int, int]] = []
        rest_all: list[tuple[float, int, str, int, int]] = []
        rest_elig: list[tuple[float, int, str, int, int]] = []
        for doc in self.matched_docs:
            mult = mults[doc]
            ap = doc in ap_docs
            if mult <= inactive_cap:
                eff = mult
            elif ap:
                eff = 1.0 + damp * (mult - 1.0)
            else:
                eff = 1.0
            sc = round(raw_src[doc] * eff, 4)
            tup = (sc, ranks[doc], metas[doc]["generated_at"], -doc, doc)
            if ap:
                ap_cands.append(tup)
            else:
                rest_all.append(tup)
                if score_floor == 0.0 or nps_src[doc] >= score_floor:
                    rest_elig.append(tup)

        ap_cands.sort(reverse=True)
        top_elig = (
            sorted(rest_elig, reverse=True)
            if len(rest_elig) <= _vectors.CANDIDATES
            else heapq.nlargest(_vectors.CANDIDATES, rest_elig)
        )
        ap_paths = [records[x[4]][1] for x in ap_cands]
        rrf_lexical = ap_paths + [records[x[4]][1] for x in top_elig]
        return rrf_lexical, set(ap_paths), rest_all


def _lexical_eval(root: Path, query: str, snapshot: _Snapshot | None = None) -> _LexicalEval | None:
    """Fast single-pass BM25-style lexical evaluation using dense/sparse bitmask accumulation."""
    cleaned_query, stripped_bool = _strip_boolean_operators(query)
    phrase = "" if stripped_bool else _normalize_search_text(query)
    terms = _tokens(cleaned_query)
    if not terms:
        return None
    index = _derived(snapshot or _read_snapshot(root), _SearchIndex)
    if not index.records:
        return None

    subphrases = _subphrases(cleaned_query, phrase)
    n_terms = len(terms)
    use_idf_cov = n_terms >= 9
    raw_nfkc = unicodedata.normalize("NFKC", cleaned_query)
    camel_by_low: dict[str, tuple[str, ...]] = {}
    if _CAMEL_BOUNDARY_RE.search(raw_nfkc):
        for w in _CAMEL_WORD_RE.findall(raw_nfkc):
            parts = _camel_parts(w)
            if parts:
                camel_by_low.setdefault(w.lower(), parts)

    # First fetch base postings; only CamelCase tokens with 0 exact postings fall back to
    # contiguous-phrase (then individual-part) lookup across fields + camel_fields.
    base_entries = [(term, index.postings(term)) for term in terms]
    base_postings = dict(base_entries)
    base_present = {term for term, entry in base_entries if len(entry[0]) > 0 or term not in camel_by_low}
    scored_terms: list[tuple[str, tuple[array, array, bytes, float]]] = []
    seen_keys: set[str] = set()
    expanded_any = False
    for term, entry in base_entries:
        if len(entry[0]) == 0 and term in camel_by_low:
            expanded_any = True
            parts = camel_by_low[term]
            cph = " ".join(parts)
            pentry = index.phrase_postings(cph)
            if len(pentry[0]) > 0:
                if cph not in seen_keys:
                    seen_keys.add(cph)
                    scored_terms.append((cph, pentry))
            else:
                for part in parts:
                    if part not in base_present and part not in seen_keys:
                        seen_keys.add(part)
                        scored_terms.append((part, index.camel_term_postings(part)))
        elif term not in seen_keys:
            seen_keys.add(term)
            scored_terms.append((term, entry))

    effective_n_terms = max(1, len(scored_terms))
    term_names = [t for t, _ in scored_terms]
    n_docs = len(index.records)
    total_postings = sum(len(entry[0]) for _, entry in scored_terms)
    if total_postings == 0:
        return None
    dense = total_postings >= _WIDE_DENSE_POSTINGS_MIN
    total_idf = 0.0

    # Accumulate term contributions in query order using an integer bitmask per doc instead of
    # allocating thousands of per-doc Python lists.
    tbits_arr: list[int] | None = None
    fmask_arr: list[int] | None = None
    lex_arr: list[float] | None = None
    midf_arr: list[float] | None = None
    tbits_dict: dict[int, int] | None = None
    fmask_dict: dict[int, int] | None = None
    lex_dict: dict[int, float] | None = None
    midf_dict: dict[int, float] | None = None
    matched_docs: list[int] = []

    if dense:
        lex_arr = [0.0] * n_docs
        tbits_arr = [0] * n_docs
        fmask_arr = [0] * n_docs
        if use_idf_cov:
            midf_arr = [0.0] * n_docs
        for ti, (_term, (docs, contributions, masks, idf)) in enumerate(scored_terms):
            total_idf += idf
            tbit = 1 << ti
            if use_idf_cov and midf_arr is not None:
                for doc, contribution, mask in zip(docs, contributions, masks, strict=True):
                    tb = tbits_arr[doc]
                    if not tb:
                        matched_docs.append(doc)
                    tbits_arr[doc] = tb | tbit
                    lex_arr[doc] += contribution
                    fmask_arr[doc] |= mask
                    midf_arr[doc] += idf
            else:
                for doc, contribution, mask in zip(docs, contributions, masks, strict=True):
                    tb = tbits_arr[doc]
                    if not tb:
                        matched_docs.append(doc)
                    tbits_arr[doc] = tb | tbit
                    lex_arr[doc] += contribution
                    fmask_arr[doc] |= mask
    else:
        lex_dict = {}
        tbits_dict = {}
        fmask_dict = {}
        if use_idf_cov:
            midf_dict = {}
        for ti, (_term, (docs, contributions, masks, idf)) in enumerate(scored_terms):
            total_idf += idf
            tbit = 1 << ti
            if use_idf_cov and midf_dict is not None:
                for doc, contribution, mask in zip(docs, contributions, masks, strict=True):
                    if doc in tbits_dict:
                        lex_dict[doc] += contribution
                        tbits_dict[doc] |= tbit
                        fmask_dict[doc] |= mask
                        midf_dict[doc] += idf
                    else:
                        matched_docs.append(doc)
                        lex_dict[doc] = contribution
                        tbits_dict[doc] = tbit
                        fmask_dict[doc] = mask
                        midf_dict[doc] = idf
            else:
                for doc, contribution, mask in zip(docs, contributions, masks, strict=True):
                    if doc in tbits_dict:
                        lex_dict[doc] += contribution
                        tbits_dict[doc] |= tbit
                        fmask_dict[doc] |= mask
                    else:
                        matched_docs.append(doc)
                        lex_dict[doc] = contribution
                        tbits_dict[doc] = tbit
                        fmask_dict[doc] = mask

    if not matched_docs:
        return None

    sub_scores: dict[int, float] = {}
    if subphrases:
        for sub in subphrases:
            sdocs, sweights = index.subphrase_weights(sub, base_postings)
            if dense and tbits_arr is not None:
                for d, bw in zip(sdocs, sweights, strict=True):
                    tb = tbits_arr[d]
                    if tb and (tb & (tb - 1)):
                        sub_scores[d] = sub_scores.get(d, 0.0) + bw * 0.6
            elif tbits_dict is not None:
                for d, bw in zip(sdocs, sweights, strict=True):
                    tb = tbits_dict.get(d, 0)
                    if tb and (tb & (tb - 1)):
                        sub_scores[d] = sub_scores.get(d, 0.0) + bw * 0.6

    metas, ranks, mults = index.metadata_view()
    check_phrase = (not expanded_any) and n_terms > 1 and bool(phrase)
    padded_phrase = _phrase_needle(phrase) if check_phrase else ""
    all_terms_mask = (1 << n_terms) - 1
    weights = tuple(_SEARCH_WEIGHTS.values())
    field_names = tuple(_SEARCH_WEIGHTS.keys())
    identity_fields = tuple(name in _IDENTITY_PHRASE_FIELDS for name in field_names)
    fields_all = index.fields
    inactive_cap = _vectors.RRF_INACTIVE_CAP
    sub_get = sub_scores.get
    apply_idf_cov = use_idf_cov and total_idf > 0.0

    has_phrase_docs: set[int] = set()
    active_phrase_docs: set[int] = set()
    top_base = 0.0
    raw_arr: list[float] | None = [0.0] * n_docs if dense else None
    nps_arr: list[float] | None = [0.0] * n_docs if dense else None
    raw_dict: dict[int, float] | None = None if dense else {}
    nps_dict: dict[int, float] | None = None if dense else {}

    if dense:
        assert lex_arr is not None and tbits_arr is not None and raw_arr is not None and nps_arr is not None
        for doc in matched_docs:
            base_lex = lex_arr[doc]
            if apply_idf_cov and midf_arr is not None:
                base_lex *= 0.75 + 0.25 * (midf_arr[doc] / total_idf)
            sub_score = sub_get(doc, 0.0)
            nps = round(base_lex + sub_score, 4)
            nps_arr[doc] = nps
            if nps > top_base:
                top_base = nps
            phrase_score = 0.0
            if check_phrase and tbits_arr[doc] == all_terms_mask:
                has_phrase = False
                has_identity_phrase = False
                for is_identity, w, text in zip(identity_fields, weights, fields_all[doc], strict=True):
                    if padded_phrase in text:
                        phrase_score += w * 2.0
                        has_phrase = True
                        if is_identity:
                            has_identity_phrase = True
                if has_phrase:
                    has_phrase_docs.add(doc)
                    if has_identity_phrase and mults[doc] > inactive_cap:
                        active_phrase_docs.add(doc)
            raw_arr[doc] = base_lex + phrase_score + sub_score
    else:
        assert lex_dict is not None and tbits_dict is not None and raw_dict is not None and nps_dict is not None
        for doc in matched_docs:
            base_lex = lex_dict[doc]
            if apply_idf_cov and midf_dict is not None:
                base_lex *= 0.75 + 0.25 * (midf_dict[doc] / total_idf)
            sub_score = sub_get(doc, 0.0)
            nps = round(base_lex + sub_score, 4)
            nps_dict[doc] = nps
            if nps > top_base:
                top_base = nps
            phrase_score = 0.0
            if check_phrase and tbits_dict[doc] == all_terms_mask:
                has_phrase = False
                has_identity_phrase = False
                for is_identity, w, text in zip(identity_fields, weights, fields_all[doc], strict=True):
                    if padded_phrase in text:
                        phrase_score += w * 2.0
                        has_phrase = True
                        if is_identity:
                            has_identity_phrase = True
                if has_phrase:
                    has_phrase_docs.add(doc)
                    if has_identity_phrase and mults[doc] > inactive_cap:
                        active_phrase_docs.add(doc)
            raw_dict[doc] = base_lex + phrase_score + sub_score

    return _LexicalEval(
        index=index,
        metas=metas,
        ranks=ranks,
        mults=mults,
        term_names=term_names,
        effective_n_terms=effective_n_terms,
        matched_docs=matched_docs,
        top_base=top_base,
        dense=dense,
        tbits_arr=tbits_arr,
        fmask_arr=fmask_arr,
        raw_arr=raw_arr,
        nps_arr=nps_arr,
        tbits_dict=tbits_dict,
        fmask_dict=fmask_dict,
        raw_dict=raw_dict,
        nps_dict=nps_dict,
        has_phrase_docs=has_phrase_docs,
        active_phrase_docs=active_phrase_docs,
    )


def _lexical_scored(root: Path, query: str, snapshot: _Snapshot | None = None) -> list[tuple]:
    """Raw BM25-style lexical scores and precomputed multipliers per matching concept (one postings pass)."""
    lex_eval = _lexical_eval(root, query, snapshot)
    return [] if lex_eval is None else lex_eval.materialize_all_raw()


def _rank_lexical_scored(scored: list[tuple], *, apply_active_quality: bool, query: str = "") -> list[tuple]:
    """Scale raw lexical scores once: full demotion for inactive concepts (<= RRF_INACTIVE_CAP),
    damped active quality for pure lexical search and active identity-field exact-phrase hits
    (which fuse() preserves in lexical order), or 1.0 for remaining active concepts before RRF.
    When ``apply_active_quality`` is true (final pure-lexical ranking), also apply dated-series
    de-crowding so multiple snapshots of one series do not crowd out distinct concepts."""
    ranked = []
    inactive: set[str] = set()
    for active_phrase, raw_score, mult, knowledge_rank, generated_at, payload, non_phrase_score in scored:
        if mult <= _vectors.RRF_INACTIVE_CAP:
            eff = mult
            inactive.add(payload[0])
        elif apply_active_quality or active_phrase:
            eff = 1.0 + _LEXICAL_ACTIVE_DAMP * (mult - 1.0)
        else:
            eff = 1.0
        ranked.append((active_phrase, round(raw_score * eff, 4), knowledge_rank, generated_at, payload,
                       non_phrase_score))
    # Active identity-field exact-phrase hits secure recall first; lifecycle-weighted score ranks everything else.
    ranked.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    if apply_active_quality and query and len(ranked) > 1:
        first_paths = [entry[4][0] for entry in ranked if entry[0]]
        rest_paths = [entry[4][0] for entry in ranked if not entry[0]]
        penalties = _vectors.series_crowd_penalties(
            rest_paths, query, seed_paths=first_paths, inactive_paths=inactive,
        )
        if penalties:
            ranked = [
                (ap, round(sc * penalties[pl[0]], 4), kr, ga, pl, nps)
                if (not ap and pl[0] in penalties)
                else (ap, sc, kr, ga, pl, nps)
                for ap, sc, kr, ga, pl, nps in ranked
            ]
            ranked.sort(key=lambda x: (x[0], x[1], x[2], x[3]), reverse=True)
    return ranked


def _lexical_ranking(root: Path, query: str, snapshot: _Snapshot | None = None) -> list[tuple]:
    """Every concept matching a query term, best first, as ``(phrase, score, rank, generated,
    (rel, fm, body, match, meta), non_phrase_score)`` without snippets: building a row's snippet
    is the costly part, so only the rows a caller returns get one (``_lexical_rows``)."""
    effective_query, _ = _strip_boolean_operators(query)
    return _rank_lexical_scored(
        _lexical_scored(root, query, snapshot),
        apply_active_quality=True,
        query=effective_query,
    )


def _lexical_rows(ranked: list[tuple], query: str) -> list[dict]:
    """Search rows for ``ranked`` entries of ``_lexical_ranking``, each with its snippet."""
    cleaned_query, stripped_bool = _strip_boolean_operators(query)
    phrase = "" if stripped_bool else _normalize_search_text(query)
    base_terms = _tokens(cleaned_query)
    base_term_set = set(base_terms)
    rows = []
    for _phrase, score, _rank, _generated, (rel, fm, body, match, meta), _nps in ranked:
        mterms = tuple(match["terms"])
        use_camel_snip = any(t not in base_term_set for t in mterms)
        snippet = (
            _snippet(body, phrase, mterms, 160, True)
            if use_camel_snip
            else _snippet(body, phrase, mterms or base_terms)
        )
        rows.append({
            "path": rel, "title": fm.get("title"), "type": fm.get("type"),
            "tags": list(fm.get("tags") or []), "score": score,
            "match": match,
            "description": fm.get("description"),
            "snippet": snippet,
            **meta,
        })
    return rows


def _knowledge_rank(meta: dict) -> int:
    """Fail-closed read priority requested by the AI Wiki consumer contract."""
    status, fresh, trust = meta["status"], meta["freshness"], meta["trust"]
    if status == "deprecated" or fresh == FRESHNESS_STALE:
        return 0
    if status == "draft":
        return 1
    if status == "stable" and fresh == "fresh" and trust == TRUST_HUMAN_REVIEWED:
        return 4
    if status == "stable" and fresh == "fresh" and trust == TRUST_MACHINE_CONFIRMED:
        return 3
    return 2 if status == "stable" else 1


_DATED_SLUG_RE = re.compile(
    r"(?:^|[-/])(20\d{2})-(0[1-9]|1[0-2])(?:-(0[1-9]|[12]\d|3[01])(?=[-.]))?(?:-[^/]+)?\.md$"
)


def _slug_date(rel: str, generated_at: str) -> date | None:
    match = _DATED_SLUG_RE.search(rel)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        day = int(match.group(3)) if match.group(3) else 15
        try:
            return date(year, month, day)
        except ValueError:
            pass
    if len(generated_at) >= 10:
        try:
            return date.fromisoformat(generated_at[:10])
        except ValueError:
            pass
    return None


def _quality_multiplier(rel: str, meta: dict, *, today: date | None = None) -> float:
    """Lifecycle, verification, evergreen/hub authority, and dated-snapshot recency multiplier.

    Inactive concepts return fixed demotion caps (deprecated=0.20, stale=0.60, draft/other=0.65)
    without evergreen or hub boosts so they stay strictly below active stable concepts (>= 0.704).
    """
    status, fresh, trust = meta["status"], meta["freshness"], meta["trust"]
    current = bool(meta.get("verification_current"))

    if status == "deprecated":
        return 0.20
    if fresh == FRESHNESS_STALE:
        return 0.60
    if status != "stable":
        return 0.65
    if fresh == "fresh" and current:
        base = 1.10 if trust == TRUST_HUMAN_REVIEWED else (1.05 if trust == TRUST_MACHINE_CONFIRMED else 0.90)
    elif current:
        base = 1.05 if trust == TRUST_HUMAN_REVIEWED else (1.00 if trust == TRUST_MACHINE_CONFIRMED else 0.88)
    else:
        base = 0.86 if fresh == "fresh" else 0.80

    if rel.startswith("hubs/"):
        return round(base * 1.12, 4)
    if _DATED_SLUG_RE.search(rel):
        stamped = _slug_date(rel, str(meta.get("generated_at") or ""))
        if stamped is not None:
            age_days = max(0, ((today or date.today()) - stamped).days)
            recency = max(0.88, 1.00 - 0.12 * min(age_days, 90) / 90.0)
            return round(base * recency, 4)
        return round(base, 4)
    return round(base * 1.10, 4)


_LINK_RE = re.compile(r"\]\(([^)\s]+\.md)(?:#[^)]*)?\)")


def _outbound(root: Path, body: str, rel: str, ids: set[str]) -> list[str]:
    """Concept paths this concept's body links to (relative markdown links only)."""
    out: list[str] = []
    cdir: Path | None = None
    cdir_posix = posixpath.dirname(rel)
    root_resolved: Path | None = None
    for m in _LINK_RE.finditer(body):
        target = m.group(1)
        if "://" in target:
            continue
        if _lexical_link(rel, target):
            raw = target.lstrip("/")
            if not raw:
                continue
            resolved = posixpath.normpath(raw if target.startswith("/") else posixpath.join(cdir_posix, raw))
            if resolved in ids and resolved != rel and resolved not in out:
                out.append(resolved)
            continue
        try:
            if cdir is None:
                cdir = (root / rel).parent
            if root_resolved is None:
                root_resolved = root.resolve()
            base = root if target.startswith("/") else cdir
            candidate = base / target.lstrip("/")
            if has_symlink_component(root, candidate):
                continue
            resolved = candidate.resolve().relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        if resolved in ids and resolved != rel and resolved not in out:
            out.append(resolved)
    return out


def _lexical_link(rel: str, target: str) -> bool:
    """Whether a link resolves by its text alone: ``..`` only leading and never above the root,
    so every path it can traverse lies where the fingerprint watches for symlinks."""
    parts = Path(target.lstrip("/")).parts
    ups = next((i for i, part in enumerate(parts) if part != ".."), len(parts))
    depth = 0 if target.startswith("/") else len(Path(rel).parts) - 1
    return ups <= depth and ".." not in parts[ups:]


class _LinkGraph:
    """One snapshot's concept link graph in both directions. A concept with a link that is not
    lexical is resolved again per request, as that can follow a symlink the fingerprint skips."""

    def __init__(self, snapshot: _Snapshot) -> None:
        self.root = snapshot.root
        self.concepts = {rel: (fm, body) for _path, rel, fm, body, _text in snapshot.records}
        self.ids = set(self.concepts)
        self.volatile = {
            rel for rel, (_fm, body) in self.concepts.items()
            if not all(_lexical_link(rel, m.group(1)) for m in _LINK_RE.finditer(body))
        }
        self.outbound = {
            rel: _outbound(self.root, body, rel, self.ids)
            for rel, (_fm, body) in self.concepts.items() if rel not in self.volatile
        }
        self.inbound: dict[str, list[str]] = {rel: [] for rel in self.concepts}
        for source in sorted(self.outbound):
            for target in self.outbound[source]:
                self.inbound[target].append(source)

    def outbound_of(self, rel: str) -> list[str]:
        if rel in self.volatile:
            return _outbound(self.root, self.concepts[rel][1], rel, self.ids)
        return self.outbound[rel]

    def inbound_of(self, rel: str) -> list[str]:
        volatile = [r for r in self.volatile if r != rel and rel in self.outbound_of(r)]
        return sorted(self.inbound[rel] + volatile) if volatile else self.inbound[rel]


def links(root: Path, rel: str) -> dict:
    """Both directions of the concept link graph for `rel`: outbound (what it
    references) and inbound (what references it — the backlinks `# Related concepts`
    alone cannot give, since concept links are forward-only)."""
    rel = rel.strip("/")
    target = safe_resolve(root, rel)  # ValueError (escape) handled by caller
    if not target.is_file():
        raise FileNotFoundError(rel)
    graph = _derived(_read_snapshot(root), _LinkGraph)
    if rel not in graph.concepts:
        raise FileNotFoundError(rel)  # reserved/structural files have no link graph

    def entry(r: str) -> dict:
        fm, _body = graph.concepts[r]
        return {"path": r, "title": fm.get("title"), "type": fm.get("type"),
                "description": fm.get("description")}

    return {"path": rel, "title": graph.concepts[rel][0].get("title"),
            "outbound": [entry(r) for r in graph.outbound_of(rel)],
            "inbound": [entry(r) for r in graph.inbound_of(rel)]}
