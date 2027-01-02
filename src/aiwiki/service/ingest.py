"""Receive side of the write path: land a submitted source in sources/inbox/ and track a job.

Sources are stored **as-is** — original bytes and original extension (Markdown and pasted
text use a ``.md.source`` suffix so they cannot be mistaken for concept documents). We
never mutate the file; provenance (sha, title, original name, time) lives on the job
record, and content-drift on sources/.hashes.yaml
(written by scan_sources). The actual curation is delegated to runtime/curate.py.

Deterministic, stdlib only.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from datetime import UTC, datetime
from pathlib import Path

from aiwiki.version import service_identity

MAX_BYTES = 25_000_000
_SLUG_RE = re.compile(r"[^\w一-鿿.-]+")

# Sources Codex can curate directly: anything decodable as UTF-8 text (markdown, code,
# csv, json, html, …) plus image inputs. PDFs and other opaque binaries are stored but
# flagged needs-conversion rather than guessed (the writer has no PDF converter contract).
_READABLE_BINARY_EXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
_NEEDS_CONVERSION_EXT = {".pdf"}
# An "inbox" job (AIWIKI_INTAKE=inbox, service/inbox.py) answers from its work item, whatever its state.
_REUSABLE_JOB_STATUSES = {"queued", "running", "done", "needs-conversion", "inbox"}
_REUSABLE_AUDIT_STATUSES = {"queued", "running", "done"}
# A rejected or failed changeset frees its idempotency key, so a fixed resubmission runs (§2.7).
_REUSABLE_CHANGESET_STATUSES = {"queued", "running", "done"}
# A done audit whose reviewer omitted or garbled its verdict judged no evidence. It stays a
# durable receipt, but the parent may be re-audited until this many such attempts exist.
_VERDICT_FORMAT_REASONS = {"verdict_missing", "verdict_invalid"}
MAX_VERDICT_FORMAT_AUDITS = 2
_JOB_LOCK = threading.Lock()
# Per-file parsed job cache validated on every scandir by (dev, ino, size, mtime_ns, ctime_ns).
# Files whose ctime is within _RACY_NS of now are always read fresh (racy-clean guard, like Git),
# so in-place rewrites within one filesystem tick never hit a stale entry.
_JOB_CACHE: OrderedDict[str, tuple[tuple[int, int, int, int, int], dict]] = OrderedDict()
_JOB_CACHE_LOCK = threading.Lock()
_JOB_CACHE_MAX = 65536
_RACY_NS = 2_000_000_000
_SLIM_JOB_STATUSES = frozenset({"done", "failed", "rejected", "needs-conversion"})
_SLIM_JOB_KEEP = (
    "id", "kind", "mode", "status", "principal", "actor", "run",
    "created", "started", "finished", "finished_ns", "commit", "noop",
    "sha256", "changeset_sha256", "parent_job", "via", "submitter",
    "deprecations", "reviews_requested",
    "work_items", "concept_files", "deprecated_files", "content_hashes",
    "reverted",
)
_SLIM_REVIEW_KEEP = ("path", "base", "content_hash", "outcome", "verdict", "downgrade", "run", "seed")


def _slim_job(job: dict) -> dict:
    """Compact read-only projection for terminal non-intake jobs kept in ``_JOB_CACHE``.

    Live jobs (queued/running/inbox) and ``intake`` jobs stay full; terminal historical jobs keep
    all fields read by scan-based callers (quotas, admin listings, audit backlog/refusals/answers,
    attention, pending_audits, reverts, sha dedup) while dropping diagnostic payloads (git, closeout,
    normalizations, changed_files, bookkeeping_preview, source_snapshot, evidence, service).
    Lookup helpers hydrate matched jobs from disk via ``_hydrate_job``.
    """
    status = job.get("status")
    if not isinstance(status, str) or status not in _SLIM_JOB_STATUSES or job.get("kind") == "intake":
        return job
    slim: dict = {"_slim": True}
    for key in _SLIM_JOB_KEEP:
        if key in job:
            slim[key] = job[key]
    validation = job.get("validation")
    if isinstance(validation, dict) and "status" in validation:
        slim["validation"] = {"status": validation["status"]}
    audit = job.get("audit")
    if isinstance(audit, dict) and "reason" in audit:
        slim["audit"] = {"reason": audit["reason"]}
    reviews = job.get("reviews")
    if status == "done" and isinstance(reviews, list):
        projected = []
        for entry in reviews:
            if not isinstance(entry, dict):
                projected.append(entry)
                continue
            row = {key: entry[key] for key in _SLIM_REVIEW_KEEP if key in entry}
            if entry.get("outcome") == "unverified" and "note" in entry:
                row["note"] = entry["note"]
            projected.append(row)
        slim["reviews"] = projected
    return slim


def _hydrate_job(bundle: Path, stem: str, job: dict) -> dict:
    """Return a full unslimmed job dict from disk when ``job`` is a slim cache projection."""
    if not job.get("_slim"):
        return copy.deepcopy(job)
    try:
        full = read_job(bundle, stem)
    except (OSError, ValueError):
        full = None
    if isinstance(full, dict):
        return full
    return copy.deepcopy({key: value for key, value in job.items() if key != "_slim"})


def _stat_key(st: os.stat_result) -> tuple[int, int, int, int, int]:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _invalidate_job(path: Path) -> None:
    with _JOB_CACHE_LOCK:
        _JOB_CACHE.pop(os.fspath(path), None)


def _scan_job_entries(bundle: Path, *, sort_mtime_desc: bool = False) -> list[tuple[str, dict]]:
    """Read every valid job JSON under ``.okf/jobs/`` as ``(stem, job)`` using a stat-validated
    per-file cache. Callers MUST treat returned dicts as read-only."""
    jobs_dir = bundle / ".okf" / "jobs"
    try:
        with os.scandir(jobs_dir) as listing:
            entries = [e for e in listing if e.name.endswith(".json")]
    except OSError:
        return []
    stated: list[tuple[str, str, os.stat_result]] = []
    for entry in entries:
        try:
            st = entry.stat()
        except OSError:
            continue
        stated.append((entry.path, entry.name[:-5], st))
    if sort_mtime_desc:
        stated.sort(key=lambda item: item[2].st_mtime_ns, reverse=True)
    now_ns = time.time_ns()
    found: list[tuple[str, dict]] = []
    for path_str, stem, st in stated:
        key = _stat_key(st)
        cacheable = (now_ns - st.st_ctime_ns) > _RACY_NS
        if cacheable:
            with _JOB_CACHE_LOCK:
                hit = _JOB_CACHE.get(path_str)
                if hit is not None and hit[0] == key:
                    _JOB_CACHE.move_to_end(path_str)
                    found.append((stem, hit[1]))
                    continue
        try:
            with open(path_str, encoding="utf-8") as handle:
                job = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict):
            continue
        job = _slim_job(job)
        if cacheable:
            try:
                after = _stat_key(os.stat(path_str))
            except OSError:
                after = None
            if after == key:
                with _JOB_CACHE_LOCK:
                    _JOB_CACHE[path_str] = (key, job)
                    _JOB_CACHE.move_to_end(path_str)
                    while len(_JOB_CACHE) > _JOB_CACHE_MAX:
                        _JOB_CACHE.popitem(last=False)
        found.append((stem, job))
    return found


def _scan_jobs(bundle: Path, *, sort_mtime_desc: bool = False) -> list[dict]:
    return [job for _stem, job in _scan_job_entries(bundle, sort_mtime_desc=sort_mtime_desc)]


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def slugify(title: str | None, fallback: str) -> str:
    s = _SLUG_RE.sub("-", (title or "").strip().lower()).strip("-.")
    return (s or fallback)[:60]


def is_curatable(filename: str, data: bytes) -> bool:
    extension = Path(filename).suffix.lower()
    if extension in _NEEDS_CONVERSION_EXT:
        return False
    if extension in _READABLE_BINARY_EXT:
        return True
    try:
        data.decode("utf-8")  # text / code / markup / csv / json / …
        return True
    except UnicodeDecodeError:
        return False


def source_name(data: bytes, filename: str | None = None, title: str | None = None) -> str:
    """The stored name of a source: ``<slug>-<sha256><ext>``, under its original extension.

    The name carries the content sha, so two concurrent uploads of *different* content can
    never map to the same path (kills the same-filename TOCTOU race), while an exact re-upload
    maps to the same path and just rewrites identical bytes (idempotent). Markdown/pasted text
    use a ``.md.source`` suffix to keep source evidence outside OKF concept discovery.
    """
    sha = hashlib.sha256(data).hexdigest()
    if not filename:  # pasted text, no filename → raw Markdown source (not a concept document)
        return f"{slugify(title, 'ingest')}-{sha}.md.source"
    # A dot, then only letters and digits: the name may be committed (service/inbox.py), and a
    # name ending in a dot is one Windows cannot check out.
    ext = re.sub(r"[^a-z0-9]", "", Path(filename).suffix.lower())[:15]
    ext = f".{ext}" if ext else ".source"
    # Raw Markdown is source evidence, not an OKF concept. Keep the submitted bytes
    # verbatim but prevent generic ``**/*.md`` tooling from parsing it as a concept.
    if ext == ".md":
        ext = ".md.source"
    return f"{slugify(Path(filename).stem, 'ingest')}-{sha}{ext}"


def write_source(bundle: Path, data: bytes, filename: str | None = None,
                 title: str | None = None) -> tuple[str, str]:
    """Snapshot a submitted source (raw bytes) into sources/inbox/. Returns (bundle-path, sha256).

    The file is stored verbatim, named by ``source_name``.
    """
    if not data or not data.strip():
        raise ValueError("empty source")
    if len(data) > MAX_BYTES:
        raise ValueError(f"source exceeds {MAX_BYTES} bytes")
    inbox = bundle / "sources" / "inbox"
    inbox.mkdir(parents=True, exist_ok=True)
    dest = inbox / source_name(data, filename, title)
    dest.write_bytes(data)
    return dest.relative_to(bundle).as_posix(), hashlib.sha256(data).hexdigest()


def job_path(bundle: Path, job_id: str) -> Path:
    return bundle / ".okf" / "jobs" / f"{job_id}.json"


def new_job(bundle: Path, source_rel: str, sha: str, curatable: bool,
            title: str | None = None, filename: str | None = None) -> dict:
    (bundle / ".okf" / "jobs").mkdir(parents=True, exist_ok=True)
    job = {
        "id": uuid.uuid4().hex[:12], "kind": "ingest", "source": source_rel, "sha256": sha,
        "status": "queued" if curatable else "needs-conversion",
        "created": _now(),
        "service": service_identity(),
    }
    if title:
        job["title"] = title
    if filename:
        job["original_name"] = filename
    path = job_path(bundle, job["id"])
    path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    _invalidate_job(path)
    return job


def find_job_by_sha(bundle: Path, sha: str) -> dict | None:
    """Return the newest reusable job for this exact source content.

    A changeset job names its packet's sha too, but it is no receipt for an upload: it may
    be a noop that stored nothing, or be rejected later. So an upload only reuses ingests.
    """
    for stem, job in _scan_job_entries(bundle, sort_mtime_desc=True):
        if (job.get("kind", "ingest") == "ingest" and job.get("mode") != "changeset" and job.get("sha256") == sha
                and job.get("status") in _REUSABLE_JOB_STATUSES):
            return _hydrate_job(bundle, stem, job)
    return None


def receive_source(bundle: Path, data: bytes, filename: str | None = None,
                   title: str | None = None) -> tuple[dict, bool]:
    """Store new source content and create its job atomically; failed jobs remain retryable."""
    sha = hashlib.sha256(data).hexdigest()
    with _JOB_LOCK:
        existing = find_job_by_sha(bundle, sha)
        if existing is not None:
            return existing, True
        source_rel, sha = write_source(bundle, data, filename, title)
        curatable = is_curatable(source_rel, data)
        return new_job(bundle, source_rel, sha, curatable, title, filename), False


def _verdict_format_failure(job: dict) -> bool:
    audit = job.get("audit") if isinstance(job.get("audit"), dict) else {}
    return job.get("status") == "done" and audit.get("reason") in _VERDICT_FORMAT_REASONS


def _reusable_audit(attempts: list[dict]) -> dict | None:
    """The attempt a new audit request reuses, given one parent's attempts newest first."""
    for job in attempts:
        if job.get("status") not in _REUSABLE_AUDIT_STATUSES:
            continue
        if (_verdict_format_failure(job)
                and sum(map(_verdict_format_failure, attempts)) < MAX_VERDICT_FORMAT_AUDITS):
            return None
        return job
    return None


def find_audit_job(bundle: Path, parent_job: str) -> dict | None:
    """Return the newest reusable audit attempt for an ingest job.

    Queued/running attempts and terminal successful business results are
    idempotent. A technically failed attempt remains durable for diagnosis but
    must not permanently block a fresh retry; neither does a bounded number of done
    attempts whose verdict was missing or invalid.
    """
    entries = [
        (stem, job) for stem, job in _scan_job_entries(bundle, sort_mtime_desc=True)
        if job.get("kind") == "audit" and job.get("parent_job") == parent_job
    ]
    found = _reusable_audit([job for _stem, job in entries])
    if found is None:
        return None
    stem = next(s for s, j in entries if j is found)
    return _hydrate_job(bundle, stem, found)


def new_audit_job(bundle: Path, parent_job: str, concept_files: list[str]) -> dict:
    """Create the queued adversarial-review job for a completed ingest job."""
    (bundle / ".okf" / "jobs").mkdir(parents=True, exist_ok=True)
    job = {
        "id": uuid.uuid4().hex[:12],
        "kind": "audit",
        "parent_job": parent_job,
        "concept_files": concept_files,
        "status": "queued",
        "created": _now(),
        "service": service_identity(),
    }
    if not concept_files:
        job.update({
            "status": "done",
            "finished": _now(),
            "reason": "no_concepts_to_audit",
            "validation": {"status": "passed", "error_count": 0},
            "commit": None,
            "changed_files": [],
            "audit": {
                "status": "passed",
                "verified_concepts": [],
                "unverified_concepts": [],
                "corrected_concepts": [],
            },
        })
    path = job_path(bundle, job["id"])
    path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    _invalidate_job(path)
    return job


def receive_audit(bundle: Path, parent_job: str, concept_files: list[str]) -> tuple[dict, bool]:
    """Reuse an active/successful audit, or create a retry after technical failure."""
    with _JOB_LOCK:
        existing = find_audit_job(bundle, parent_job)
        if existing is not None:
            return existing, True
        return new_audit_job(bundle, parent_job, concept_files), False


def changeset_path(bundle: Path, job_id: str) -> Path:
    """The persisted request of a changeset job, re-queued after a restart (§2.10)."""
    return bundle / ".okf" / "changesets" / f"{job_id}.json"


def _write_atomic(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(temporary, path)
    _invalidate_job(path)


def changeset_jobs(bundle: Path, principal: str | None = None) -> list[dict]:
    """The bundle's changeset jobs, or only those one principal submitted."""
    return [
        job for job in _scan_jobs(bundle)
        if job.get("mode") == "changeset" and principal in (None, job.get("principal"))
    ]


def changesets_and_reverts(bundle: Path) -> tuple[list[dict], dict[str, str]]:
    """``changeset_jobs(bundle)`` and ``reverted_by(bundle)`` from one read of the job files, for
    a caller that needs both (the audit backlog read them four times: 7,484 files, ~20 s on the
    writer, 2026-11-18)."""
    jobs = _scan_jobs(bundle)
    return [job for job in jobs if job.get("mode") == "changeset"], _reverted(jobs)


def find_changeset_job(bundle: Path, principal: str, digest: str) -> dict | None:
    """The principal's queued, running or done changeset with this idempotency key (§2.7).

    One an admin reverted is not reused: its content is gone, so proposing it again is new work.
    """
    matches = [
        (stem, job) for stem, job in _scan_job_entries(bundle)
        if job.get("mode") == "changeset" and principal in (None, job.get("principal"))
        and job.get("changeset_sha256") == digest and job.get("status") in _REUSABLE_CHANGESET_STATUSES
    ]
    reverted = reverted_by(bundle) if matches else {}
    found = next(((stem, job) for stem, job in matches if job.get("id") not in reverted), None)
    return _hydrate_job(bundle, found[0], found[1]) if found is not None else None


def new_changeset_job(bundle: Path, record: dict, **fields) -> dict:
    """Persist a changeset request, then its queued job (§2.5 G4). The request is written
    first, so no queued job exists without the payload a restart re-queues."""
    job = {"id": uuid.uuid4().hex[:12], "kind": "ingest", "mode": "changeset", "status": "queued",
           "created": _now(), "service": service_identity(), **fields}
    _write_atomic(changeset_path(bundle, job["id"]), record)
    path = job_path(bundle, job["id"])
    _write_atomic(path, job)
    _invalidate_job(path)
    return job


def new_revert_job(bundle: Path, **fields) -> dict:
    """A queued admin revert (design §8.5). The job holds its whole request, so a restart
    re-queues it from the job alone."""
    job = {"id": uuid.uuid4().hex[:12], "kind": "revert", "status": "queued", "created": _now(),
           "service": service_identity(), **fields}
    path = job_path(bundle, job["id"])
    _write_atomic(path, job)
    _invalidate_job(path)
    return job


def revert_jobs(bundle: Path) -> list[dict]:
    return [job for job in _scan_jobs(bundle) if job.get("kind") == "revert"]


def _reverted(jobs: list[dict]) -> dict[str, str]:
    return {changeset: job["id"] for job in jobs if job.get("kind") == "revert" and job.get("status") == "done"
            and isinstance(job.get("id"), str) for changeset in job.get("reverted") or [] if isinstance(changeset, str)}


def reverted_by(bundle: Path) -> dict[str, str]:
    """Changeset job id -> the done admin revert that reverted it."""
    return _reverted(revert_jobs(bundle))


def save_job(bundle: Path, job: dict) -> None:
    path = job_path(bundle, job["id"])
    _write_atomic(path, job)
    _invalidate_job(path)


def read_job(bundle: Path, job_id: str) -> dict | None:
    p = job_path(bundle, job_id)
    return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None


def pending_audits(bundle: Path, *, older_than_hours: float = 24, limit: int = 20) -> dict:
    """Discover orphaned successful ingests, excluding active or completed audits."""
    entries = _scan_job_entries(bundle)
    jobs = [job for _stem, job in entries]
    attempts: dict = {}
    for job in sorted(jobs, key=lambda j: (j.get("created", ""), j.get("id", "")), reverse=True):
        if job.get("kind") == "audit":
            attempts.setdefault(job.get("parent_job"), []).append(job)
    reviewed = {parent for parent, audits in attempts.items() if _reusable_audit(audits) is not None}
    reviewed |= set(_reverted(jobs))  # nothing of a reverted changeset is left to audit
    failed_audits: dict[object, list[tuple[str, dict]]] = {}
    for stem, job in sorted(entries, key=lambda pair: (pair[1].get("created", ""), pair[1].get("id", ""))):
        if job.get("kind") == "audit" and job.get("status") == "failed":
            failed_audits.setdefault(job.get("parent_job"), []).append((stem, job))
    cutoff = datetime.now(UTC).timestamp() - older_than_hours * 3600
    pending: list[tuple[str, dict]] = []
    unscoped = 0
    for stem, job in entries:
        if (job.get("kind", "ingest") != "ingest" or job.get("status") != "done"
                or job.get("validation", {}).get("status") != "passed" or job.get("id") in reviewed):
            continue
        try:
            finished = datetime.fromisoformat(job.get("finished", job.get("created", "")).replace("Z", "+00:00"))
        except (ValueError, TypeError):
            continue
        if finished.tzinfo is not None and finished.timestamp() <= cutoff:
            if not isinstance(job.get("concept_files"), list):
                unscoped += 1  # legacy receipt: do not falsely declare a no-concept audit
                continue
            pending.append((stem, job))
    pending.sort(key=lambda pair: (pair[1].get("finished", pair[1].get("created", "")), pair[1]["id"]))
    hydrated = [
        {
            **_hydrate_job(bundle, stem, job),
            "failed_audit_attempts": [
                _hydrate_job(bundle, fstem, fjob)
                for fstem, fjob in failed_audits.get(job["id"], [])
            ],
        }
        for stem, job in pending[:limit]
    ]
    return {"jobs": hydrated, "shown": min(limit, len(pending)),
            "total": len(pending), "truncated": len(pending) > limit, "unscoped": unscoped}


def active_jobs(bundle: Path) -> list[str]:
    """IDs of queued/running jobs that make bundle deletion unsafe."""
    active: list[str] = []
    for stem, job in sorted(_scan_job_entries(bundle), key=lambda pair: f"{pair[0]}.json"):
        if job.get("status") in {"queued", "running"}:
            active.append(str(job.get("id") or stem))
    return active
