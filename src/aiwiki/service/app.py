"""FastAPI read API over OKF bundles. Bearer-token authed, scoped per principal.

One server can host *many* bundles (knowledge bases) under a single URL. Clients pick a
bundle per request with `?bundle=<name>`; `GET /bundles` lists them.

Config via env (read at import):
  AIWIKI_BUNDLES         root dir holding one bundle per subdirectory (multi-bundle mode)
  AIWIKI_BUNDLE          a single bundle dir (single-bundle mode; back-compat)
  AIWIKI_DEFAULT_BUNDLE  bundle used when a request omits ?bundle= (optional)
  AIWIKI_PRINCIPALS      principals file (hashed tokens + scopes, see auth.py); SIGHUP reloads it
  AIWIKI_TOKEN           legacy shared bearer token with every scope, used when no principals file
  AIWIKI_DISABLE         comma-list of endpoints to 403 (ingest, audit, search, grep, create, delete,
                         maint, admin, changesets, workspace); audit covers audit changesets too
  AIWIKI_LLM             ``codex`` (default) or ``off``: off, the writer never starts an agent process
                         and ignores config.agent; the legacy Codex routes answer 409 (runtime/config.py).
                         off refuses to start without AIWIKI_AUDIT=external: nothing else would verify
  AIWIKI_INTAKE, AIWIKI_AUDIT, AIWIKI_CHANGESETS_COMMIT, AIWIKI_RESTRUCTURE, AIWIKI_CODEX_AUDIT_MANUAL
                         rollout switches reported by /whoami; unset keeps today's behaviour.
                         AIWIKI_INTAKE=inbox turns /ingest and the inbox sweep of each bundle in
                         AIWIKI_CHANGESETS_COMMIT into member work items for the curating
                         maintainer instead of Codex curation, each committed to Git at once
                         (other bundles keep Codex). Only
                         bundles listed in AIWIKI_CHANGESETS_COMMIT commit changesets (none while
                         AIWIKI_DISABLE=changesets); every bundle may dry-run. A committed changeset
                         queues its Codex audit unless its bundle is listed in
                         AIWIKI_CODEX_AUDIT_MANUAL (a shadow bundle), whose audits run on request only
  AIWIKI_CHANGESET_WAIT_S  seconds POST /changesets waits for its receipt before a 202 (default 60)
  AIWIKI_BACKLOG_EPOCH, AIWIKI_AUDIT_SEED_PER_DAY
                         the audit backlog's start and how many older concepts it releases a day
                         (design §5.3); AIWIKI_AUDIT=external refuses to start without an epoch
  AIWIKI_CHANGESETS_PER_HOUR, AIWIKI_CHANGESETS_PER_DAY, AIWIKI_DEPRECATIONS_PER_DAY, AIWIKI_REVIEWS_PER_DAY
                         default changeset quotas of a principal without its own `limits`
  AIWIKI_SUBMISSIONS_PER_DAY  default member submissions a principal may queue into one bundle a
                         day under inbox intake (30); its own `limits.submissions_per_day` wins
  AIWIKI_TRIAGE_EPOCH    the auditor's triage review of maintainer skips and duplicates resolved
                         from this time on (service/triage.py); unset, it is off and lists nothing

The writer must receive /whoami, /workspace, /changesets, /maint, /audit/backlog and /admin
as well as /ingest and /jobs (the Cloudflare route regex of design §2.1); a read mirror
disables changesets, workspace, maint and admin.
"""
from __future__ import annotations

import base64
import binascii
import difflib
import gzip
import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from aiwiki.version import VERSION, build, service_identity

from ..runtime import audit as audit_runtime
from ..runtime import changeset, secrets
from ..runtime import curate as curate_runtime
from ..runtime.config import LLM_MODES
from ..runtime.failure import failure
from . import attention, auth, inbox, read_log, triage, vectors, worker
from . import bundle as B
from . import ingest as I
from . import maint_state as M

# --- bundle root ---------------------------------------------------------------------
# Multi-bundle: AIWIKI_BUNDLES points at a dir of bundles. Single-bundle (back-compat):
# AIWIKI_BUNDLE points at one bundle, served under its own directory name.
_root = os.environ.get("AIWIKI_BUNDLES")
_single = os.environ.get("AIWIKI_BUNDLE")
if _root:
    ROOT: Path = Path(_root).expanduser().resolve()
    SINGLE: Path | None = None
elif _single:
    SINGLE = Path(_single).expanduser().resolve()
    ROOT = SINGLE.parent
else:
    raise RuntimeError("set AIWIKI_BUNDLES (multi-bundle root) or AIWIKI_BUNDLE (single bundle)")

DEFAULT = os.environ.get("AIWIKI_DEFAULT_BUNDLE") or None

# Refuses to start on an invalid principals file (e.g. a process holding curate and audit).
AUTH = auth.Registry.from_env()

# Endpoints listed (comma-separated) in AIWIKI_DISABLE return 403 — e.g. a read-only deploy uses
# AIWIKI_DISABLE=ingest,audit,create,delete,changesets,workspace,maint,admin; a "drill-only" one
# adds search,grep.
DISABLED = {x.strip() for x in os.environ.get("AIWIKI_DISABLE", "").split(",") if x.strip()}
CURATE_ON = os.environ.get("AIWIKI_CURATE", "auto") != "off"


def _mode(name: str, choices: tuple[str, ...]) -> str:
    value = os.environ.get(name, "").strip() or choices[0]
    if value not in choices:
        raise RuntimeError(f"{name} must be one of {', '.join(choices)}; got {value!r}")
    return value


def _bundles(name: str) -> list[str]:
    return sorted({x.strip() for x in os.environ.get(name, "").split(",") if x.strip()})


# Rollout switches; the defaults keep the pre-changeset behaviour. A value is accepted only
# once the service honours it, so a premature flip fails at startup and /whoami never
# misreports one: AIWIKI_RESTRUCTURE=on waits for the restructure intent (phase 4b).
# AIWIKI_INTAKE=inbox queues member submissions as work items for the committing bundles
# (phase 3b). AIWIKI_AUDIT=external hands every audit to external auditors (phase 4a): audit
# changesets commit, and no Codex audit is queued or runs.
MODES = {
    "intake": _mode("AIWIKI_INTAKE", ("curate", "inbox")),
    "audit": _mode("AIWIKI_AUDIT", ("codex", "external")),
    # The bundles that commit, as the worker applies it: none while the route is disabled.
    "changesets_commit": [] if "changesets" in DISABLED else _bundles("AIWIKI_CHANGESETS_COMMIT"),
    "restructure": _mode("AIWIKI_RESTRUCTURE", ("off",)),
    "codex_audit_manual": _bundles("AIWIKI_CODEX_AUDIT_MANUAL"),
    "llm": _mode("AIWIKI_LLM", LLM_MODES),  # off: no agent process, ever (the final state)
}
try:  # an unusable epoch or seed rate refuses to start, like an unknown mode
    _EPOCH = audit_runtime.backlog_settings()[0]
    audit_runtime.hold_after()
    TRIAGE_EPOCH = triage.settings()
except ValueError as exc:
    raise RuntimeError(str(exc)) from None
if MODES["audit"] == "external" and _EPOCH is None:
    raise RuntimeError("AIWIKI_AUDIT=external needs AIWIKI_BACKLOG_EPOCH, the time external auditors took over "
                       "(design §5.3), e.g. 2026-11-03T00:00:00Z")
if MODES["llm"] == "off" and MODES["audit"] != "external":  # else nothing would ever verify, silently
    raise RuntimeError("AIWIKI_LLM=off runs no Codex audit: it needs AIWIKI_AUDIT=external (and "
                       "AIWIKI_BACKLOG_EPOCH), so the external auditor verifies what this writer commits")
API = {"changesets": 1}
CLIENT_MIN = "0.3.0"
# A changeset answers synchronously within this, well inside Cloudflare's ~100s origin timeout.
WAIT_S = float(os.environ.get("AIWIKI_CHANGESET_WAIT_S", "60"))
INTAKE_WAIT_S = min(WAIT_S, 20.0)  # an ingest answers within the CLI's 30 s request timeout
# Changeset quotas of a principal (design §2.2): its own `limits` override these defaults.
QUOTAS = {
    "changesets_per_hour": (timedelta(hours=1), "AIWIKI_CHANGESETS_PER_HOUR", 30),
    "changesets_per_day": (timedelta(days=1), "AIWIKI_CHANGESETS_PER_DAY", 150),
    "deprecations_per_day": (timedelta(days=1), "AIWIKI_DEPRECATIONS_PER_DAY", 10),
    "reviews_per_day": (timedelta(days=1), "AIWIKI_REVIEWS_PER_DAY", 200),
}
_COUNTED = {"deprecations_per_day": "deprecations", "reviews_per_day": "reviews_requested"}  # job field


# How often a pull is prepared for reads on its own: otherwise the first search after each pull starts
# the embedding and is answered lexically (2026-11-05; A2 never waits for it), and builds the search
# index itself (~2 s, 2026-11-06). Reads keep the previous snapshot until the pass has prepared the
# pull (bundle.warm): on 0.3.27 they waited for it, 4.8-8.3 s after each production pull
# (2026-11-13). A pass with nothing changed costs one stat walk (~10 ms).
EMBED_WARM_S = 5.0
# While a pass has left a pull to hand over (its chunks are being embedded), the next one comes this
# soon, so a pull reaches reads about when its preparation ends, not up to EMBED_WARM_S after it.
PREPARE_POLL_S = 0.5


_log = logging.getLogger(__name__)
_WARMER_ACTIVE = False
_WARMER_WAKE: threading.Event | None = None


def _default_bundle_paths() -> tuple[Path, ...]:
    """The single or default bundle to seed at startup (never unsolicited sibling bundles)."""
    reg = _registry()
    name = _default_name(reg)
    return (reg[name],) if name is not None else ()


def _warm_embeddings(
    stop: threading.Event,
    wake: threading.Event | None = None,
    initial: tuple[Path, ...] = (),
) -> None:
    """Prepare seeded and already-embedded bundles for reads without waiting on the first pass:
    start embedding what a pull changed, build the new snapshot's search index, link graph and
    listing, and hand it to reads once its chunks are embedded (bundle.warm). A builder that gave
    up on a failing endpoint is left to the next search, as before; the snapshot is then handed
    over without it."""
    pending = False
    first = True
    seeded = list(initial)
    while not stop.is_set():
        if not first:
            timeout = min(PREPARE_POLL_S, EMBED_WARM_S) if pending else EMBED_WARM_S
            if wake is not None:
                wake.wait(timeout)
                wake.clear()
            else:
                stop.wait(timeout)
            if stop.is_set():
                break
        first = False
        pending = False
        active_stores = set(vectors.stores())
        seeded = [p for p in seeded if p not in active_stores and (p == SINGLE or B.is_bundle(p))]
        for path in dict.fromkeys((*seeded, *vectors.stores())):
            if stop.is_set():
                break
            try:
                with worker.serialized_read():
                    pending |= B.warm(path)
            except worker.ReadBusy:
                pending = True  # a writer mutation: retry promptly once it ends
            except Exception:  # noqa: BLE001 - the warmer must outlive a bad bundle; say why
                _log.warning("embedding warmer: %s", path, exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # On a writer (curation enabled): start the serial worker, recover prior jobs, and
    # sweep the inbox on a timer to pick up sources dropped out-of-band.
    global _WARMER_ACTIVE, _WARMER_WAKE
    stop = threading.Event()
    wake: threading.Event | None = None
    with auth.reload_on_sighup(AUTH):
        if CURATE_ON:
            if not worker.recover(list(_registry().values())):
                raise RuntimeError(
                    "curation recovery is awaiting remote commit confirmation; retry startup",
                )
            worker.ensure_started()
            worker.start_sweeper(lambda: list(_registry().values()))
        try:
            if vectors.settings() is not None:
                wake = threading.Event()
                initial = _default_bundle_paths()
                _WARMER_WAKE = wake
                _WARMER_ACTIVE = True
                threading.Thread(
                    target=_warm_embeddings,
                    args=(stop, wake, initial),
                    name="embedding-warmer",
                    daemon=True,
                ).start()
            yield
        finally:
            stop.set()
            if wake is not None:
                wake.set()
            _WARMER_ACTIVE = False
            _WARMER_WAKE = None


app = FastAPI(title="ai-wiki", version=VERSION, lifespan=lifespan)


def _auth(authorization: str | None, *scopes: str) -> auth.Principal:
    """The caller's principal, holding any of `scopes` (none: any valid token) — else 401/403."""
    try:
        return AUTH.authorize(authorization, *scopes)
    except auth.AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from None


def _allow(principal: auth.Principal, name: str) -> None:
    if not principal.allows(name):
        raise HTTPException(status_code=403, detail=f"principal {principal.id} may not access bundle '{name}'")


def _enabled(name: str) -> None:
    if name in DISABLED:
        raise HTTPException(status_code=403, detail=f"endpoint '{name}' is disabled in this deployment")


@contextmanager
def _read_window():
    """Keep the entire semantic filesystem read outside a writer mutation."""
    try:
        with worker.serialized_read():
            yield
    except worker.ReadBusy:
        raise HTTPException(
            status_code=503, detail="bundle mutation in progress; retry",
        ) from None


def _registry() -> dict[str, Path]:
    """Live map of bundle-name -> path (recomputed per call so newly added bundles appear)."""
    return {SINGLE.name: SINGLE} if SINGLE is not None else B.discover(ROOT)


def _resolve(name: str | None, principal: auth.Principal) -> tuple[str, Path]:
    """Pick the bundle for a request: explicit name, else the default, else the only one."""
    reg = _registry()
    if not reg:
        raise HTTPException(status_code=503, detail="no bundles available on this server")
    if name is None:
        name = _default_name(reg)
        if name is None or not principal.allows(name):  # as GET /bundles, never name a hidden default
            raise HTTPException(status_code=400,
                                detail="no bundle selected — pass ?bundle=<name>; see GET /bundles")
    _allow(principal, name)  # before the lookup, so a disallowed name reveals nothing
    p = reg.get(name)
    if p is None:
        raise HTTPException(status_code=404, detail=f"no such bundle '{name}'; see GET /bundles")
    return name, p


def _default_name(reg: dict[str, Path]) -> str | None:
    if DEFAULT and DEFAULT in reg:
        return DEFAULT
    return next(iter(reg)) if len(reg) == 1 else None


@app.get("/bundles")
def bundles(authorization: str | None = Header(default=None)):
    """List the bundles this server hosts (name + concept count) and which is the default."""
    principal = _auth(authorization, "read")
    with _read_window():
        reg = _registry()
        default = _default_name(reg)
        return {
            "bundles": [{"name": n, "concepts": B.count_concepts(p)} for n, p in reg.items() if principal.allows(n)],
            "default": default if default and principal.allows(default) else None,
        }


class BundleBody(BaseModel):
    name: str


@app.post("/bundles", status_code=201)
def create_bundle(body: BundleBody, authorization: str | None = Header(default=None)):
    """Create a new empty bundle on this server (scaffolds a minimal, valid bundle)."""
    principal = _auth(authorization, "admin")
    _enabled("create")
    if SINGLE is not None:
        raise HTTPException(status_code=400, detail="server is in single-bundle mode (no AIWIKI_BUNDLES)")
    name = body.name.strip()
    _allow(principal, name)
    if not B.NAME_RE.match(name):
        raise HTTPException(status_code=400,
                            detail="invalid bundle name (use a-z 0-9 . _ - , starting alphanumeric)")
    target = (ROOT / name).resolve()
    created = False
    try:
        with worker.serialized_lifecycle():
            with worker.serialized_mutation(blocking=False):
                if target.parent != ROOT or target.exists():
                    raise HTTPException(status_code=409, detail=f"bundle '{name}' already exists")
                B.scaffold(target, name)
                created = True
                git = B.commit_scaffold(target, name)
    except worker.MutationBusy:
        raise HTTPException(status_code=409, detail="another bundle mutation is in progress; retry") from None
    except (OSError, RuntimeError) as exc:
        if created:
            shutil.rmtree(target, ignore_errors=True)
        raise HTTPException(status_code=500, detail=f"bundle creation failed: {exc}") from None
    return {"name": name, "created": True, "concepts": 0, "git": git}


@app.delete("/bundles/{name}")
def delete_bundle(name: str, authorization: str | None = Header(default=None)):
    """Delete a bundle and all its contents. Gated by AIWIKI_DISABLE=delete."""
    principal = _auth(authorization, "admin")
    _enabled("delete")
    if SINGLE is not None:
        raise HTTPException(status_code=400, detail="server is in single-bundle mode (no AIWIKI_BUNDLES)")
    try:
        with worker.serialized_lifecycle():
            _name, p = _resolve(name, principal)  # resolve while deletion is protected from ingest/create
            if (ROOT / _name).is_symlink():  # a linked bundle lives elsewhere (B.discover): not this server's to delete
                raise HTTPException(status_code=409, detail=f"bundle '{_name}' is linked into the bundles root; "
                                                            "remove the link on the host instead")
            active = I.active_jobs(p)
            if active:
                raise HTTPException(
                    status_code=409,
                    detail=f"bundle has queued/running jobs: {', '.join(active[:5])}",
                )
            with worker.serialized_mutation(blocking=False):
                shutil.rmtree(p)
    except worker.MutationBusy:
        raise HTTPException(status_code=409, detail="another bundle mutation is in progress; retry") from None
    return {"name": _name, "deleted": True}


@app.get("/whoami")
def whoami(authorization: str | None = Header(default=None)):
    """Who this token is on the writer; clients check `api` and `client.min` for compatibility.

    ``writer`` is false on a read mirror (AIWIKI_CURATE=off), so a /whoami the mirror answers
    by mistake never passes for the writer's.
    """
    principal = _auth(authorization)
    body = {
        "writer": CURATE_ON,
        "principal": principal.id,
        "actor": principal.actor,
        "role": principal.role,
        "scopes": sorted(principal.scopes),
        "bundles": sorted(principal.bundles) if principal.bundles is not None else None,
        "limits": dict(principal.limits),
        "remaining_today": None,  # per-principal quotas are not metered yet
        "api": API,
        "client": {"min": CLIENT_MIN},
        "service": service_identity(),
        "modes": MODES,
    }
    if "admin" in principal.scopes:
        body["auth"] = AUTH.receipt()  # confirms a SIGHUP reload took; a refused one only logs
    return body


@app.get("/health")
def health(bundle: str | None = None, authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        result = {"bundle": name, "service_version": VERSION, "build": build(), **B.health(BUNDLE)}
        embedding = B.embedding_state(BUNDLE)
        if embedding is not None:
            if _WARMER_ACTIVE:
                prepared = B.prepared_ready(BUNDLE)
                if not prepared and _WARMER_WAKE is not None:
                    _WARMER_WAKE.set()
                embedding = {**embedding, "ready": bool(embedding["ready"]) and prepared, "prepared": prepared}
                result["search_ready"] = prepared
            result["embedding"] = embedding
        if CURATE_ON:
            result["writer_agent"] = curate_runtime._agent_metadata()
        return result


@app.get("/ls")
def ls(dir: str | None = None, recursive: bool = False, show_all: bool = False,
       kind: str | None = None, paths_only: bool = False, exclude_sources: bool = False,
       bundle: str | None = None, authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    try:
        kinds = B.parse_ls_kinds(kind)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    t0 = time.monotonic()
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        try:
            items = B.list_dir(
                BUNDLE, dir, recursive=recursive, show_all=show_all,
                kinds=kinds, paths_only=paths_only, exclude_sources=exclude_sources,
            )
        except ValueError:
            raise HTTPException(status_code=400, detail="path escapes bundle") from None
        read_log.record("ls", bundle=name, actor=principal.id, ms=(time.monotonic() - t0) * 1000,
                        path=dir or "", total=len(items))
        return {"items": items}


@app.get("/cat")
def cat(path: str = Query(...), bundle: str | None = None, authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    t0 = time.monotonic()
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        try:
            p = B.safe_resolve(BUNDLE, path)
        except ValueError:
            raise HTTPException(status_code=400, detail="path escapes bundle") from None
        if not p.is_file():
            raise HTTPException(status_code=404, detail=f"not found: {path}")
        content = p.read_text(encoding="utf-8")
        result = {"path": path, "content": content}
        metadata = B.metadata_for_path(BUNDLE, p, content)
        if metadata is not None:
            result["metadata"] = metadata
        read_log.record("cat", bundle=name, actor=principal.id, ms=(time.monotonic() - t0) * 1000,
                        path=path, top1_status=(metadata or {}).get("status"),
                        top1_freshness=(metadata or {}).get("freshness"))
        return result


@app.get("/grep")
def grep(q: str = Query(...), dir: str | None = None, fixed: bool = False,
         bundle: str | None = None, authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    _enabled("grep")
    t0 = time.monotonic()
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        try:
            hits = B.grep(BUNDLE, q, dir, fixed=fixed)
        except re.error as e:
            raise HTTPException(
                status_code=400,
                detail=f"invalid regex: {e}. Pass fixed=true for a literal search.",
            ) from None
        read_log.record("grep", bundle=name, actor=principal.id, ms=(time.monotonic() - t0) * 1000,
                        q=q, path=dir, total=len(hits))
        return {"hits": hits}


@app.get("/search")
def search(q: str = Query(...), top_k: int = Query(10, gt=0, le=1000), bundle: str | None = None,
           authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    _enabled("search")
    t0 = time.monotonic()
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        results, total, retrieval = B.hybrid_search_page(BUNDLE, q, top_k)
        top = results[0] if results else {}
        read_log.record("search", bundle=name, actor=principal.id, ms=(time.monotonic() - t0) * 1000,
                        q=q, total=total, top1=top.get("path"), top1_status=top.get("status"),
                        top1_freshness=top.get("freshness"),
                        mode=(retrieval or {}).get("mode", "lexical"))
        answer = {"results": results, "total": total}
        if retrieval is not None:  # only with embedding configured: without it the answer is as before
            answer["retrieval"] = retrieval
        return answer


@app.get("/links")
def links(path: str = Query(...), bundle: str | None = None,
          authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    t0 = time.monotonic()
    with _read_window():
        name, BUNDLE = _resolve(bundle, principal)
        try:
            res = B.links(BUNDLE, path)
        except ValueError:
            raise HTTPException(status_code=400, detail="path escapes bundle") from None
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"not a concept: {path}") from None
        read_log.record("links", bundle=name, actor=principal.id, ms=(time.monotonic() - t0) * 1000, path=path)
        return res


@app.get("/log")
def log(tail: int = Query(30, ge=0), bundle: str | None = None,
        authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    with _read_window():
        _name, BUNDLE = _resolve(bundle, principal)
        f = BUNDLE / "log.md"
        lines = (
            f.read_text(encoding="utf-8").splitlines()
            if f.is_file() and not B.has_symlink_component(BUNDLE, f)
            else []
        )
        # append_log prepends new dated sections, so the start of the file is the newest.
        return {"lines": lines[:tail] if tail else [], "total": len(lines)}


class IngestBody(BaseModel):
    text: str | None = None            # pasted text → stored as raw .md.source evidence
    content_b64: str | None = None     # any file (binary-safe), base64-encoded
    filename: str | None = None        # original name (drives the stored extension)
    title: str | None = None
    url: str | None = None             # inbox intake: where the content came from, or a link alone
    fetched: dict | None = None        # inbox intake: how the member's CLI read it (lark-cli)


@app.post("/ingest")
def ingest(body: IngestBody, bundle: str | None = None, authorization: str | None = Header(default=None)):
    """Land a submitted source (any type) in the bundle's sources/inbox/, then queue curation.

    Accepts pasted `text` (stored as raw .md.source evidence) or any file as
    `content_b64`+`filename` (stored
    verbatim). Sources Codex can read (text/code/image) are queued for curation — a
    single serial worker processes one at a time, so concurrent ingests never race on the
    bundle/git. Other types are stored but flagged `needs-conversion`. Disabled with
    AIWIKI_CURATE=off; the whole endpoint is gated by AIWIKI_DISABLE=ingest.
    Under inbox intake (``worker.inbox_intake``) it queues a member work item instead
    (``_ingest_inbox``).
    """
    principal = _auth(authorization, "submit")
    _enabled("ingest")
    inbox_on = worker.inbox_intake(_resolve(bundle, principal)[1])
    # Only Codex curates a submission outside inbox intake, so without it nothing would ever
    # take this one: refuse it before anything is stored or queued.
    if not inbox_on and CURATE_ON and not curate_runtime.agents_enabled():
        raise HTTPException(status_code=409, detail="this writer runs no LLM (AIWIKI_LLM=off), so it curates no "
                                                    "submission; it takes them with AIWIKI_INTAKE=inbox for the "
                                                    "bundles in AIWIKI_CHANGESETS_COMMIT")
    if body.content_b64 is not None:
        try:
            data = base64.b64decode(body.content_b64, validate=True)
        except (ValueError, binascii.Error):
            raise HTTPException(status_code=400, detail="content_b64 is not valid base64") from None
        filename = body.filename or "upload"
    elif body.text is not None:
        data, filename = body.text.encode("utf-8"), body.filename
    elif inbox_on and body.url is not None:
        data, filename = None, None  # a link alone: recorded, never fetched
    else:
        raise HTTPException(status_code=400, detail="provide `text` or `content_b64`")
    if inbox_on:
        return _ingest_inbox(body, data, filename, bundle, principal)
    try:
        with worker.serialized_lifecycle():
            _name, BUNDLE = _resolve(bundle, principal)  # re-resolve inside the delete exclusion window
            job, deduplicated = I.receive_source(BUNDLE, data, filename, body.title)
            if deduplicated:  # possibly a member item's job, from before a rollback to Codex
                return {**inbox.view(BUNDLE, job), "deduplicated": True}
            source_rel = job["source"]
            curatable = job["status"] == "queued"
            if curatable and CURATE_ON:
                job["curation"] = "queued"
            elif not curatable:
                job["curation"] = "needs-conversion"  # stored, not auto-curated
            else:
                job["curation"] = "off"
            I.save_job(BUNDLE, job)
            if curatable and CURATE_ON:
                worker.ensure_started()
                worker.submit(BUNDLE, source_rel, I.job_path(BUNDLE, job["id"]))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return {**job, "deduplicated": False}


_URL = re.compile(r"https?://[^\s\x00-\x1f\x7f]{1,2040}")
_FETCHED = frozenset({"tool", "document_id", "revision_id"})


def _ingest_inbox(body: IngestBody, data: bytes | None, filename: str | None, bundle: str | None,
                  principal: auth.Principal) -> dict:
    """Inbox intake: store the submission, queue its member work item and commit its redacted
    copy to the bundle's Git (service/inbox.py).

    The answer waits up to INTAKE_WAIT_S for that commit and names it under ``intake``; one
    still running or failed says so, and the writer retries a failed one. The
    job answers ``GET /jobs/<id>`` from the item until the maintainer's changeset curates
    it. The writer never fetches ``url``: the maintainer reads a Feishu/Lark link sent alone,
    any other is needs_access. New submissions count against the principal's
    ``submissions_per_day`` for the bundle (429 past it), so a leaked member token can only
    queue that much. A process never submits here: its item's frozen file would be text the
    agent wrote, citable as evidence (design §5.6); an agent's evidence is what ``maint`` collects.
    """
    if principal.id.startswith("process:"):
        raise HTTPException(status_code=403, detail=f"{principal.id} may not submit to the member inbox; an "
                                                    "agent's evidence is what `ai-wiki maint` collects")
    if not CURATE_ON:
        raise HTTPException(status_code=403, detail="inbox intake requires the writer (AIWIKI_CURATE enabled)")
    if body.url is not None and (not _URL.fullmatch(body.url) or secrets.scan(body.url)):
        raise HTTPException(status_code=400, detail="url must be an http(s) link of at most 2048 characters, "
                                                    "without credentials")
    if body.title is not None and (len(body.title) > 500 or secrets.scan(body.title)):
        raise HTTPException(status_code=400, detail="title must be at most 500 characters, without secrets")
    fetched = body.fetched
    if fetched is not None and (not fetched or set(fetched) - _FETCHED or not all(
            isinstance(value, str | int) and not isinstance(value, bool) and len(str(value)) <= 200
            for value in fetched.values())):
        raise HTTPException(status_code=400, detail="fetched takes tool, document_id and revision_id, each a short "
                                                    "string or number")
    quota = principal.limits.get("submissions_per_day", int(os.environ.get("AIWIKI_SUBMISSIONS_PER_DAY", "30")))
    try:
        with worker.serialized_lifecycle():
            _name, path = _resolve(bundle, principal)
            job, deduplicated = inbox.receive(path, data, filename=filename, title=body.title, url=body.url,
                                              fetched=fetched, submitter=principal.id, quota=quota)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except M.MaintError as exc:
        retry = exc.extra.get("retry_after_s")
        raise HTTPException(status_code=exc.status, detail=str(exc),
                            headers={"Retry-After": str(retry)} if retry else None) from None
    intake = job.get("intake") or {}
    if not deduplicated and intake.get("status") == "queued":  # committed at once, answered with its commit
        pending = I.job_path(path, intake["job"])
        worker.ensure_started()
        worker.submit_intake(path, pending)
        worker.wait(pending, INTAKE_WAIT_S)
        job = inbox.view(path, I.read_job(path, job["id"]) or job)
    return {**job, "deduplicated": deduplicated}


@app.get("/jobs/pending-audit")
def list_pending_audits(
    bundle: str | None = None,
    older_than_hours: float = Query(default=24, ge=0, le=87600),
    limit: int = Query(default=20, ge=1, le=100),
    authorization: str | None = Header(default=None),
):
    """Read-only discovery of completed ingests still missing a terminal audit."""
    principal = _auth(authorization, "read")
    _name, BUNDLE = _resolve(bundle, principal)
    return I.pending_audits(BUNDLE, older_than_hours=older_than_hours, limit=limit)


@app.get("/jobs/{job_id}")
def get_job(job_id: str, bundle: str | None = None, authorization: str | None = Header(default=None)):
    principal = _auth(authorization, "read")
    _name, BUNDLE = _resolve(bundle, principal)
    job = I.read_job(BUNDLE, job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"no such job: {job_id}")
    return inbox.view(BUNDLE, job)  # an inbox job answers from its work item


@app.post("/jobs/{ingest_job_id}/audit")
def audit(ingest_job_id: str, bundle: str | None = None,
          authorization: str | None = Header(default=None)):
    """Queue one idempotent adversarial review for a completed ingest job.

    The server-side reviewer does the verifying, so the curator may request it too: the
    maintenance loop re-submits Codex audits until the external auditor takes over
    (AIWIKI_AUDIT=external), after which this route answers 409 and points at the backlog.
    """
    principal = _auth(authorization, "audit", "curate")
    _enabled("audit")
    if MODES["audit"] == "external":
        raise HTTPException(status_code=409, detail=EXTERNAL_AUDIT)
    if not curate_runtime.agents_enabled():
        raise HTTPException(status_code=409, detail="this writer runs no LLM (AIWIKI_LLM=off): no server audit")
    if not CURATE_ON:
        raise HTTPException(status_code=403, detail="audit requires AIWIKI_CURATE to be enabled")
    with worker.serialized_lifecycle():
        _name, BUNDLE = _resolve(bundle, principal)
        parent = I.read_job(BUNDLE, ingest_job_id)
        if parent is None:
            raise HTTPException(status_code=404, detail=f"no such ingest job: {ingest_job_id}")
        if parent.get("kind", "ingest") != "ingest":
            raise HTTPException(status_code=400, detail=f"job is not an ingest job: {ingest_job_id}")
        if parent.get("status") != "done":
            raise HTTPException(
                status_code=409,
                detail=f"ingest job must be done before audit (current: {parent.get('status')})",
            )
        if (parent.get("validation") or {}).get("status") != "passed":
            raise HTTPException(status_code=409, detail="ingest job did not pass deterministic validation")
        declared = parent.get("concept_files")
        try:
            # The no-concept decision reads the live knowledge tree. Keep it in a read
            # window so an in-flight content pass cannot turn a real audit into a false
            # no-op success.
            with worker.serialized_read():
                concepts = audit_runtime.concept_files(BUNDLE, parent)
                if isinstance(declared, list) and declared and len(concepts) != len(set(declared)):
                    missing = sorted(set(str(value) for value in declared) - set(concepts))
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "ingest audit scope is missing or invalid; retry after bundle repair: "
                            + ", ".join(missing[:10])
                        ),
                    )
                job, deduplicated = I.receive_audit(BUNDLE, ingest_job_id, concepts)
        except worker.ReadBusy:
            # A long agent pass owns the live tree. The durable parent receipt already
            # scopes the audit, and the queued runtime re-checks that scope on the live
            # tree under its own serialized mutation, so enqueue instead of failing.
            if not isinstance(declared, list):
                raise HTTPException(
                    status_code=409,
                    detail="bundle mutation in progress; unscoped legacy ingest audit not created; retry",
                ) from None
            concepts = sorted({value for value in declared if isinstance(value, str)})
            job, deduplicated = I.receive_audit(BUNDLE, ingest_job_id, concepts)
        if deduplicated:
            return {**job, "deduplicated": True}
        if job["status"] == "queued":
            worker.ensure_started()
            worker.submit_audit(BUNDLE, ingest_job_id, I.job_path(BUNDLE, job["id"]))
    return {**job, "deduplicated": False}


# --- the published workspace and curate changesets (design §2.1–§2.9) ---------------------
# The gate itself (G6–G14) is runtime/changeset.py and curate.run_changeset; this section only
# admits a request (G0–G4), queues it on the serial worker and answers with its receipt.

_CHANGESET_SCOPES = {"curate": ("curate", "admin"), "audit": ("audit", "admin")}
EXTERNAL_AUDIT = ("audit is external: an auditor reviews what GET /audit/backlog lists "
                  "(ai-wiki review next) and proposes an audit changeset")


def _actor_of(principal_id: str, bundle: str, kind: str = "curate") -> str | None:
    """The actor a principal now in force (a SIGHUP may have removed it) stamps on a ``kind``
    changeset to ``bundle``, or None when it may no longer propose one."""
    today = datetime.now(UTC).date()
    return next((p.actor for p in AUTH.principals
                 if p.id == principal_id and p.allows(bundle) and not p.scopes.isdisjoint(_CHANGESET_SCOPES[kind])
                 and (p.expires is None or today <= p.expires)), None)


def _may_submit(principal_id: str, bundle: str) -> bool:
    """Whether a principal now in force may still submit to ``bundle`` (its queued intake commit)."""
    today = datetime.now(UTC).date()
    return any(p.id == principal_id and p.allows(bundle) and "submit" in p.scopes
               and (p.expires is None or today <= p.expires) for p in AUTH.principals)


def _auditors() -> frozenset[str]:
    """Auditor-class actors (design §5.3): the known ids and every process now holding audit."""
    return audit_runtime.AUDITOR_ACTORS | {p.id for p in AUTH.principals
                                           if p.id.startswith("process:") and "audit" in p.scopes}


# The worker admits a queued changeset again as it runs (design §2.11 rollback, §8.5 revocation).
worker.COMMIT_BUNDLES = frozenset(MODES["changesets_commit"])
worker.INTAKE = MODES["intake"]
# Phase 2 (design §9): the shadow bundle's Codex audits wait for the admin cron's request, so
# they neither queue by themselves nor jump ahead of production's Codex work.
worker.AUDIT_BUNDLES = worker.COMMIT_BUNDLES - set(MODES["codex_audit_manual"])
worker.actor_of = _actor_of
worker.may_submit = _may_submit
worker.auditors = _auditors


class _Rejected(Exception):
    """A changeset refused before it has a job: the gate's rejection body and HTTP status."""

    def __init__(self, result: dict, headers: dict | None = None):
        super().__init__(result["http_status"])
        self.result, self.headers = result, headers or {}


_REVISION = re.compile(r"[0-9a-f]{7,64}")
_WORKSPACE_CACHE_KEEP = 3
_WORKSPACE_CACHE_LOCKS_GUARD = threading.Lock()
_WORKSPACE_CACHE_LOCKS: dict[str, threading.Lock] = {}
_DELTA_MAX_PATHS = 200
_DELTA_MAX_BYTES = 32 * 1024 * 1024


def _published_revision(bundle: Path, at: str | None = None) -> tuple[Path, str, str, str]:
    """Return ``(repo_root, revision, prefix, tree_spec)`` without running ``git archive``."""
    root = curate_runtime._repo_root(bundle)
    if root is None:
        raise HTTPException(status_code=503, detail="the bundle has no Git repository to publish from")
    revision = ""
    for ref in (f"refs/remotes/origin/{curate_runtime._branch(root)}", "HEAD"):
        revision = curate_runtime._git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}").stdout.strip()
        if revision:
            break
    if not revision:
        raise HTTPException(status_code=503, detail="the published revision could not be read; retry")
    if at is not None:
        earlier = curate_runtime._git(root, "rev-parse", "--verify", "-q", f"{at}^{{commit}}").stdout.strip() \
            if _REVISION.fullmatch(at) else ""
        if not earlier or curate_runtime._git(root, "merge-base", "--is-ancestor", earlier, revision).returncode:
            raise HTTPException(status_code=404, detail=f"{at} is not a published revision of this bundle")
        revision = earlier
    prefix = os.path.relpath(bundle.resolve(), root.resolve())
    tree = revision if prefix == "." else f"{revision}:{prefix}"
    return root, revision, prefix, tree


def _published(bundle: Path, at: str | None = None, paths: tuple[str, ...] = ()) -> tuple[Path, str, bytes]:
    """The repository, the published revision and its bundle tree as a tar (design §2.1).

    That is the pushed commit (origin/<branch>, or HEAD without a remote) read from the
    object store, so no lock is needed and no transaction in progress is ever seen. ``at``
    names an earlier published revision instead (the base of ``admin compare``); anything
    that is not an ancestor of the published one is a 404. ``paths`` are git pathspecs, relative
    to the bundle, that narrow the tar (``_PUBLISHED``, ``_CONCEPTS``).
    """
    root, revision, _prefix, tree = _published_revision(bundle, at)
    archive = subprocess.run(
        ["git", "-C", str(root), "archive", "--format=tar", tree, *(("--", *paths) if paths else ())],
        capture_output=True, timeout=curate_runtime.GIT_TIMEOUT_S,
    )
    if archive.returncode != 0 and paths and b"did not match any files" in archive.stderr:
        archive = subprocess.CompletedProcess(archive.args, 0, stdout=_EMPTY_TAR)  # nothing but what paths leave out
    if archive.returncode != 0:
        raise HTTPException(status_code=503, detail="the published revision could not be read; retry")
    return root, revision, archive.stdout


_EMPTY_TAR = bytes(10240)  # what git archive writes for an empty tree
# A workspace: the published tree but viz.html, generated on the writer, and the intake copies of
# member submissions, which no curation reads (a maintainer reads an item's files from its work item).
_PUBLISHED = (".", ":(exclude,literal)viz.html", ":(exclude,literal)sources/inbox")
# What the backlog and the attention plan read from a published tree when
# audit_runtime.published_frozen answers for its sources from the object store: no sources/
# (195 MB of 246 MB on 2026-11-18, ~15 s to unpack for each call).
_CONCEPTS = (".", ":(exclude,literal)viz.html", ":(exclude,literal)sources")


def _tree(archive: bytes) -> tarfile.TarFile:
    return tarfile.open(fileobj=io.BytesIO(archive))


def _unpublished(member: tarfile.TarInfo) -> bool:
    """viz.html, generated on the writer, and the intake copies of member submissions, which no
    curation reads (a maintainer reads an item's files from its work item), are never part of a
    workspace."""
    return member.name == "viz.html" or member.name.split("/")[:2] == ["sources", "inbox"]


def _workspace_cache_lock(key: str) -> threading.Lock:
    with _WORKSPACE_CACHE_LOCKS_GUARD:
        lock = _WORKSPACE_CACHE_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _WORKSPACE_CACHE_LOCKS[key] = lock
            if len(_WORKSPACE_CACHE_LOCKS) > 256:
                for old in list(_WORKSPACE_CACHE_LOCKS):
                    if old != key and not _WORKSPACE_CACHE_LOCKS[old].locked():
                        _WORKSPACE_CACHE_LOCKS.pop(old, None)
                        if len(_WORKSPACE_CACHE_LOCKS) <= 128:
                            break
        return lock


def _prune_workspace_cache(cache_dir: Path, *, keep: Path) -> None:
    try:
        entries = []
        for path in cache_dir.glob("workspace-*.tar.gz"):
            if path == keep:
                continue
            try:
                entries.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
        entries.sort(reverse=True)
        for _mtime, old in entries[max(0, _WORKSPACE_CACHE_KEEP - 1):]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def _stream_published_gzip(root: Path, tree: str, target: Path, paths: tuple[str, ...] = _PUBLISHED) -> None:
    """Stream ``git archive`` directly into a gzip file on disk (~15 MiB peak RAM vs ~372 MiB)."""
    cmd = ["git", "-C", str(root), "archive", "--format=tar", tree, *(("--", *paths) if paths else ())]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    written = 0
    try:
        with target.open("wb") as raw_out, gzip.GzipFile(filename="", mode="wb", compresslevel=1,
                                                         fileobj=raw_out, mtime=0) as gz:
            while chunk := proc.stdout.read(1 << 20):
                gz.write(chunk)
                written += len(chunk)
            stderr = proc.stderr.read()
            rc = proc.wait(timeout=curate_runtime.GIT_TIMEOUT_S)
            if rc != 0:
                if written == 0 and paths and b"did not match any files" in stderr:
                    gz.write(_EMPTY_TAR)
                else:
                    raise HTTPException(status_code=503, detail="the published revision could not be read; retry")
    except Exception:
        with suppress(Exception):
            proc.kill()
            proc.wait(timeout=5)
        target.unlink(missing_ok=True)
        raise


def _cached_workspace_archive(bundle: Path, root: Path, revision: str, tree: str) -> Path:
    """Build (once per revision) and cache the full published workspace ``.tar.gz`` on disk."""
    cache_dir = bundle / ".okf" / "cache"
    cache_path = cache_dir / f"workspace-{revision}.tar.gz"
    with _workspace_cache_lock(os.fspath(cache_path)):
        if cache_path.is_file():
            with suppress(OSError):
                os.utime(cache_path, None)
            return cache_path
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f".workspace-{revision}.{os.getpid()}.{threading.get_ident()}.tmp"
        _stream_published_gzip(root, tree, tmp, _PUBLISHED)
        os.replace(tmp, cache_path)
        _prune_workspace_cache(cache_dir, keep=cache_path)
        return cache_path


def _workspace_delta(root: Path, prefix: str, base_rev: str, revision: str) -> bytes | None:
    """Build a gzipped delta tar (``manifest.json`` + ``tree/<rel>``) from ``base_rev`` to
    ``revision`` for the published workspace subset, or ``None`` to fall back to a full archive."""
    if not _REVISION.fullmatch(base_rev) or len(base_rev) < 40 or base_rev == revision:
        return None
    resolved = curate_runtime._git(root, "rev-parse", "--verify", "-q", f"{base_rev}^{{commit}}").stdout.strip()
    if resolved != base_rev:
        return None
    if curate_runtime._git(root, "merge-base", "--is-ancestor", base_rev, revision).returncode != 0:
        return None
    base_tree = base_rev if prefix == "." else f"{base_rev}:{prefix}"
    cur_tree = revision if prefix == "." else f"{revision}:{prefix}"
    diff = subprocess.run(
        ["git", "-C", str(root), "diff-tree", "-r", "--raw", "-z", "--no-renames", base_tree, cur_tree,
         "--", *_PUBLISHED],
        capture_output=True, timeout=curate_runtime.GIT_TIMEOUT_S,
    )
    if diff.returncode != 0:
        return None
    updated: list[str] = []
    deleted: list[str] = []
    updated_oids: list[str] = []
    if diff.stdout:
        tokens = diff.stdout.split(b"\x00")
        if tokens and tokens[-1] == b"":
            tokens.pop()
        if len(tokens) % 2 != 0:
            return None
        for idx in range(0, len(tokens), 2):
            try:
                meta = tokens[idx].decode("ascii", errors="strict")
                rel = tokens[idx + 1].decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                return None
            if not meta.startswith(":"):
                return None
            parts = meta[1:].split(" ")
            if len(parts) != 5:
                return None
            old_mode, new_mode, _old_oid, new_oid, status = parts
            # Fall back to full tarball on symlinks, gitlinks, typechanges, or unexpected statuses.
            if old_mode not in ("000000", "100644", "100755") or new_mode not in ("000000", "100644", "100755"):
                return None
            if status in ("A", "M"):
                updated.append(rel)
                updated_oids.append(new_oid)
            elif status == "D":
                deleted.append(rel)
            else:
                return None
    if len(updated) + len(deleted) > _DELTA_MAX_PATHS:
        return None
    if updated_oids:
        sizes = subprocess.run(
            ["git", "-C", str(root), "cat-file", "--batch-check=%(objectsize)"],
            input=("\n".join(updated_oids) + "\n").encode("ascii"),
            capture_output=True, timeout=curate_runtime.GIT_TIMEOUT_S,
        )
        if sizes.returncode != 0:
            return None
        try:
            total_bytes = sum(int(line) for line in sizes.stdout.decode("ascii").splitlines() if line.strip())
        except ValueError:
            return None
        if total_bytes > _DELTA_MAX_BYTES:
            return None
    updated.sort()
    deleted.sort()
    manifest = {
        "version": 1,
        "base_revision": base_rev,
        "revision": revision,
        "updated": updated,
        "deleted": deleted,
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=1, fileobj=out, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            info = tarfile.TarInfo("manifest.json")
            info.size = len(manifest_bytes)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(manifest_bytes))
            if updated:
                pathspecs = [f":(literal){rel}" for rel in updated]
                arch = subprocess.run(
                    ["git", "-C", str(root), "archive", "--format=tar", "--prefix=tree/", cur_tree,
                     "--", *pathspecs],
                    capture_output=True, timeout=curate_runtime.GIT_TIMEOUT_S,
                )
                if arch.returncode != 0:
                    return None
                with tarfile.open(fileobj=io.BytesIO(arch.stdout), mode="r:") as src_tar:
                    for member in src_tar:
                        if member.type == tarfile.XGLTYPE:
                            continue
                        if member.isfile():
                            extracted = src_tar.extractfile(member)
                            if extracted is None:
                                return None
                            tar.addfile(member, extracted)
                        elif member.isdir():
                            tar.addfile(member)
                        else:
                            return None
    return out.getvalue()


@app.get("/workspace")
def workspace(bundle: str | None = None, revision: str | None = None, since: str | None = None,
              if_none_match: str | None = Header(default=None),
              authorization: str | None = Header(default=None)):
    """The published bundle, sources/ included but for sources/inbox/ (the intake copies), and
    viz.html left out, as a gzipped tar.

    ``X-AIWiki-Revision`` (also the ETag) names the commit; ``If-None-Match`` on it is a 304
    resolved from Git without building any archive. When ``since`` names an ancestor full commit
    SHA of the current published revision (and ``revision`` is omitted), a compact delta tar
    (``X-AIWiki-Workspace-Mode: delta``) is returned whenever safe; otherwise a full cached
    archive is streamed from disk.
    ``revision`` asks for an earlier published commit instead; that needs the admin scope of a
    named principal, since history still holds what a revert or a removal took out of the
    bundle, and a shared legacy token (every scope, no actor) is in every member's hands.
    """
    principal = _auth(authorization, "read" if revision is None else "admin")
    _enabled("workspace")
    if revision is not None:
        _enabled("admin")
        if principal.actor is None:
            raise HTTPException(status_code=403, detail=f"{principal.id} has no actor; an earlier revision "
                                                        "needs a named admin principal")
    _name, path = _resolve(bundle, principal)
    root, resolved, prefix, tree = _published_revision(path, revision)
    headers = {"X-AIWiki-Revision": resolved, "ETag": f'"{resolved}"'}
    if if_none_match and resolved in {tag.strip().removeprefix("W/").strip('"') for tag in if_none_match.split(",")}:
        return Response(status_code=304, headers=headers)
    if since is not None and revision is None:
        delta = _workspace_delta(root, prefix, since, resolved)
        if delta is not None:
            return Response(
                content=delta,
                media_type="application/gzip",
                headers={**headers, "X-AIWiki-Workspace-Mode": "delta", "X-AIWiki-Base-Revision": since},
            )
    archive_path = _cached_workspace_archive(path, root, resolved, tree)
    return FileResponse(archive_path, media_type="application/gzip", headers=headers)


def _evidence(path: Path, request: dict) -> list[changeset.EvidenceFile]:
    """The frozen bytes of ``evidence.item_files`` from the work-item store."""
    files = []
    for name in request["evidence"].get("item_files") or []:
        item_id, file = name.split("/", 1)
        try:
            meta, data = M.evidence(path, item_id, file)
        except M.MaintError as exc:
            if exc.status != 404:
                raise HTTPException(status_code=exc.status, detail=exc.detail()) from None
            raise _Rejected(changeset._rejected({}, [changeset._error(
                "input", f"evidence {name} is not a frozen file of its work item")])) from None
        files.append(changeset.EvidenceFile(name, data, meta.get("origin") or {}))
    return files


def _instant(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _retry_after(used: list[tuple[datetime, int]], excess: int, window: timedelta, now: datetime) -> int:
    """Seconds until enough oldest rolling-window uses age out for ``excess`` units to fit."""
    if excess <= 0:
        return 0
    ages_out = now
    for created, count in sorted(used):
        excess, ages_out = excess - count, created
        if excess <= 0:
            break
    return max(1, int((ages_out + window - now).total_seconds()))


def _quota_usage(principal: auth.Principal, now: datetime,
                 names: tuple[str, ...] | None = None) -> dict[str, tuple[int, list[tuple[datetime, int]], timedelta]]:
    """Rolling-window usage per quota for ``principal`` across all its allowed bundles."""
    selected = tuple(QUOTAS) if names is None else tuple(n for n in names if n in QUOTAS)
    if not selected:
        return {}
    allowed = [path for name, path in _registry().items() if principal.allows(name)]
    jobs = [job for path in allowed for job in I.changeset_jobs(path, principal.id)]
    result: dict[str, tuple[int, list[tuple[datetime, int]], timedelta]] = {}
    for name in selected:
        window, env, default = QUOTAS[name]
        limit = principal.limits.get(name, int(os.environ.get(env, default)))
        used: list[tuple[datetime, int]] = []
        if name == "reviews_per_day":  # a triage review is a review too: one budget (service/triage.py)
            used += [(created, 1) for path in allowed for receipt in triage.receipts(path, principal.id)
                     if receipt.get("status") in ("applying", "done")
                     and (created := _instant(receipt.get("at"))) is not None and created > now - window]
        for job in jobs:
            created = _instant(job.get("created"))
            if created is None or created <= now - window:
                continue
            if name not in _COUNTED:
                used.append((created, 1))
            elif job.get("status") not in ("rejected", "failed") and job.get(_COUNTED[name]):
                used.append((created, int(job[_COUNTED[name]])))  # rejected and failed changed nothing
        result[name] = (limit, used, window)
    return result


def _quota_snapshot(principal: auth.Principal, now: datetime | None = None) -> dict[str, dict]:
    """Caller's live rolling-window quota snapshot (exact same accounting as ``_throttle``)."""
    instant = now or datetime.now(UTC)
    snapshot: dict[str, dict] = {}
    for name, (limit, used, window) in _quota_usage(principal, instant).items():
        total = sum(count for _created, count in used)
        remaining = max(0, limit - total)
        snapshot[name] = {
            "limit": limit,
            "used": total,
            "remaining": remaining,
            "retry_after_s": _retry_after(used, total + 1 - limit, window, instant),
        }
    return snapshot


def _throttle(principal: auth.Principal, request: dict, wanted: dict[str, int] | None = None) -> None:
    """G2: the principal's changeset and deprecation quotas over all its bundles, else 429.
    ``wanted`` replaces what ``request`` asks for (a triage review asks reviews_per_day only)."""
    now = datetime.now(UTC)
    wanted = wanted or {
        "changesets_per_hour": 1, "changesets_per_day": 1,
        "deprecations_per_day": sum(entry.get("op") == "deprecate" for entry in request.get("files") or []),
        "reviews_per_day": len(request.get("reviews") or [])}
    active = tuple(name for name in QUOTAS if wanted.get(name))
    for name, (limit, used, window) in _quota_usage(principal, now, active).items():
        excess = sum(count for _created, count in used) + wanted[name] - limit
        if excess > 0:
            retry = _retry_after(used, excess, window, now)
            message = f"{name} quota of {limit} is used up"
            raise _Rejected({"status": "rejected", "http_status": 429,
                             "errors": [{"code": "rate_limited", "limit": name, "message": message}],
                             "failure": {**failure("capacity", stage="intake", detail=message),
                                         "retry_after_s": retry}},
                            headers={"Retry-After": str(retry)})


def _check_items(path: Path, request: dict, principal: str, run: str | None) -> None:
    """G3b: every work item exists and is open, and the caller's run holds the maintainer lease;
    an audit changeset's run holds the auditor lease, which serializes reviewers. Like every
    write call of a run, the changeset renews the leases that run holds."""
    if request["kind"] == "audit":
        try:
            M.require_lease(path, "auditor", principal=principal, run=run)
        except M.MaintError as exc:
            raise _Rejected(changeset._rejected({}, [changeset._error("lease_required", str(exc), **exc.extra)])) \
                from None
        return
    items = []
    for item_id in request.get("work_items") or []:
        try:
            items.append(M.get_item(path, item_id))
        except M.MaintError as exc:
            if exc.status != 404:
                raise HTTPException(status_code=exc.status, detail=exc.detail()) from None
            raise _Rejected(changeset._rejected({}, [changeset._error("input", f"no such work item: {item_id}")])) \
                from None
    closed = [item for item in items if item["status"] in M.TERMINAL]
    if closed:
        raise _Rejected(worker.closed_rejection(closed))
    if items:
        try:
            M.require_lease(path, "maintainer", principal=principal, run=run)
        except M.MaintError as exc:
            raise _Rejected(changeset._rejected({}, [changeset._error("lease_required", str(exc), **exc.extra)])) \
                from None
    else:
        M.renew(path, principal=principal, run=run)


def _published_tree(path: Path, tree: Path) -> tuple[str, Callable[[str], bool] | None]:
    """Unpack the published revision into ``tree`` for the backlog or the attention plan; answer
    the revision and the frozen check to judge it with. That check reads the sources from the
    object store (``audit_runtime.published_frozen``), so ``tree`` holds no ``sources/``; where
    it cannot promise the same answer (a bundle below its repository's root, a link, an export
    attribute, a ``.md`` under ``sources/``), the whole published tree is unpacked and the check
    is None (``_frozen(tree)``)."""
    root, revision, archive = _published(path, None, _CONCEPTS)
    frozen = audit_runtime.published_frozen(root, revision) \
        if os.path.relpath(path.resolve(), root.resolve()) == "." else None
    if frozen is None:
        root, revision, archive = _published(path, revision)  # the whole tree, at the same revision
    _unpack(archive, tree)
    return revision, frozen


def _unpack(archive: bytes, tree: Path) -> None:
    """The published bundle of ``_published`` as files, as a workspace pull sees them."""
    with _tree(archive) as source:
        for member in source:
            if not _unpublished(member):
                try:
                    source.extract(member, tree, filter="data")
                except tarfile.FilterError:
                    continue  # a link out of the tree: never follow it


def _scope(path: Path, actor: str, **backlog) -> dict | None:
    """The audit backlog by path (design §5.4 A2), or None for a human, whom it does not limit."""
    if actor.startswith("human:"):
        return None
    try:
        found = audit_runtime.backlog(path, auditors=_auditors(), now=datetime.now(UTC), **backlog)
    except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        raise HTTPException(status_code=503, detail=f"the audit backlog cannot be derived: {exc}") from None
    return {entry["path"]: entry for entry in found["concepts"]}


def _answers(path: Path, request: dict) -> list[str]:
    """The concept paths the changeset's attention items name (an unknown item: none; G3b refuses
    it on a commit). The gate exempts those pages from the source cap."""
    items = []
    for item_id in request.get("work_items") or []:
        try:
            items.append(M.get_item(path, item_id))
        except M.MaintError:
            continue
    return changeset.answered_paths(items)


def _git_blob(root: Path, revision: str, rel: str) -> bytes:
    """Read one published file's exact bytes from Git (used by lean dry-run review checks)."""
    proc = subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", f"{revision}:{rel}"],
        capture_output=True, timeout=curate_runtime.GIT_TIMEOUT_S,
    )
    if proc.returncode != 0:
        raise FileNotFoundError(f"{rel} not found at {revision}")
    return proc.stdout


def _git_source_paths(root: Path, revision: str) -> frozenset[str]:
    """Regular non-inbox files under ``sources/`` in ``revision`` (used by lean dry-run)."""
    proc = curate_runtime._git(root, "ls-tree", "-r", "-z", revision, "--", "sources")
    if proc.returncode != 0:
        return frozenset()
    found: set[str] = set()
    for entry in proc.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, rel = entry.split("\t", 1)
        mode = meta.split(" ", 1)[0]
        if mode not in ("100644", "100755"):
            continue
        if "inbox" in Path(rel).parts:
            continue
        found.add(rel)
    return frozenset(found)


def _dry_run(path: Path, request: dict, actor: str, evidence: list[changeset.EvidenceFile]) -> JSONResponse:
    """Judge the request against the published revision in a scratch copy; write nothing."""
    root = curate_runtime._repo_root(path)
    if root is None:
        raise HTTPException(status_code=503, detail="the bundle has no Git repository to publish from")
    with tempfile.TemporaryDirectory(prefix="aiwiki-dry-run-") as scratch:
        tree = Path(scratch) / "bundle"
        revision, frozen = _published_tree(path, tree)
        now = datetime.now(UTC)
        if curate_runtime._git(root, "merge-base", "--is-ancestor", request["base_revision"], revision).returncode:
            result = changeset._rejected({"warnings": [], "validation": {"status": "not_run"}}, [changeset._error(
                "unknown_base", "base_revision is not an ancestor of the published branch",
                hint="workspace pull, then propose again from the published revision")])
        elif request["kind"] == "audit":
            reader = (lambda rel: _git_blob(root, revision, rel)) if frozen is not None else None
            result = audit_runtime.evaluate_review(
                tree, request, actor=actor, now=now, auditors=_auditors(),
                scope=_scope(path, actor, tree=tree, revision=revision, frozen=frozen),
                frozen=frozen, source_reader=reader,
            )
        else:
            existing_sources = None
            if frozen is not None:
                existing_sources = _git_source_paths(root, revision)
                if not changeset.check_request(request):
                    packet, pkt_errors = changeset.build_packet(request["evidence"], evidence)
                    if packet is not None and not pkt_errors:
                        rel = "sources/" + I.source_name(packet.data, packet.filename)
                        if rel in existing_sources:
                            target = tree / rel
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(_git_blob(root, revision, rel))
            result = changeset.evaluate(tree, request, actor=actor, now=now, evidence_files=evidence,
                                        answers=_answers(path, request), existing_sources=existing_sources)
        diffs = {}
        for rel, after in (result.pop("files", None) or {}).items():
            before = (tree / rel).read_text(encoding="utf-8") if (tree / rel).is_file() else ""
            diffs[rel] = "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                                      f"a/{rel}", f"b/{rel}"))
    result.update(dry_run=True, published_revision=revision, diffs=diffs)
    return JSONResponse(status_code=result["http_status"] if result["status"] == "rejected" else 200, content=result)


def _receipt(job: dict, deduplicated: bool, bundle: str) -> JSONResponse:
    """A changeset job as the HTTP answer of design §2.8."""
    status, headers = job.get("status"), {}
    if status in ("queued", "running"):
        code = 202
        headers["Location"] = f"/jobs/{job['id']}?bundle={quote(bundle)}"
    elif status == "done":
        code = 200 if deduplicated or job.get("noop") else 201
    elif status == "rejected":
        code = int(job.get("http_status") or 422)
    else:
        cause = job.get("failure") if isinstance(job.get("failure"), dict) else {}
        code = 503 if cause.get("class") in ("transient", "capacity", "timeout", "interrupted") else 500
        if code == 503:
            headers["Retry-After"] = str(cause.get("retry_after_s") or 60)
    return JSONResponse(status_code=code, content={**job, "deduplicated": deduplicated}, headers=headers)


async def _raw_body(request: Request) -> bytes:
    """The body unparsed, so a malformed one is a G1 400 after the token check, not a 422."""
    return await request.body()


@app.post("/changesets")
def changesets(raw: bytes = Depends(_raw_body), bundle: str | None = None, dry_run: bool = False,
               x_aiwiki_run: str | None = Header(default=None), authorization: str | None = Header(default=None)):
    """Propose a curate or audit changeset: G0–G4 here, G5–G15 on the serial worker (design §2.5).

    Answers with the receipt once it is final, or 202 with ``Location`` after
    AIWIKI_CHANGESET_WAIT_S. ``dry_run`` judges the published revision and writes nothing.
    Only bundles in AIWIKI_CHANGESETS_COMMIT commit; every bundle may dry-run. An audit
    changeset (design §2.3, §5.4) commits only once AIWIKI_AUDIT=external, from the run that
    holds the auditor lease.
    """
    try:
        body = json.loads(raw) if raw else None
    except ValueError:
        body = None  # G1 answers: a changeset must be a JSON object
    kind = body.get("kind") if isinstance(body, dict) else None
    principal = _auth(authorization, *_CHANGESET_SCOPES.get(kind if isinstance(kind, str) else "",
                                                            ("curate", "audit", "admin")))
    _enabled("changesets")
    if kind == "audit":  # AIWIKI_DISABLE=audit stops reviews, not only the routes that list them
        _enabled("audit")
    if not dry_run and not CURATE_ON:
        raise HTTPException(status_code=403, detail="committing a changeset requires the writer (AIWIKI_CURATE)")
    if principal.actor is None:
        raise HTTPException(status_code=403, detail=f"{principal.id} has no actor to stamp as generated.by")
    try:
        if dry_run:
            _name, path = _resolve(bundle, principal)
            body, evidence = _intake(path, body, x_aiwiki_run, principal)
            _throttle(principal, body)
            return _dry_run(path, body, principal.actor, evidence)
        with worker.serialized_lifecycle():  # dedup and create atomically, never in a deleted bundle
            name, path = _resolve(bundle, principal)
            if name not in MODES["changesets_commit"]:
                raise HTTPException(status_code=403, detail=f"bundle '{name}' takes dry-run changesets only "
                                                            "(AIWIKI_CHANGESETS_COMMIT)")
            if kind == "audit" and MODES["audit"] != "external":
                raise HTTPException(status_code=403, detail="audit changesets commit once AIWIKI_AUDIT=external; "
                                                            "until then the writer's Codex audits and a review may "
                                                            "only dry-run")
            body, evidence = _intake(path, body, x_aiwiki_run, principal)
            digest = changeset.changeset_sha256(body, {item.name: hashlib.sha256(item.data).hexdigest()
                                                       for item in evidence})
            job = I.find_changeset_job(path, principal.id, digest)
            deduplicated = job is not None
            if job is None:  # a resend after a lost answer returns its receipt, never a 429 or 409
                _throttle(principal, body)
                _check_items(path, body, principal.id, body.get("run"))
                record = {"request": body, "evidence_files": [
                    {"name": item.name, "sha256": hashlib.sha256(item.data).hexdigest(), "origin": dict(item.origin)}
                    for item in evidence]}
                # base_revision becomes the head the writer applies it on (what recovery resets
                # to); the authored base is kept apart, so a file-level rebase shows (§2.6).
                fields = {"kind": "audit", "reviews_requested": len(body["reviews"])} if kind == "audit" else {
                    "work_items": list(body.get("work_items") or []), "close_items": body.get("close_items", True),
                    "deprecations": sum(file.get("op") == "deprecate" for file in body["files"])}
                job = I.new_changeset_job(
                    path, record, principal=principal.id, actor=principal.actor, run=body.get("run"),
                    request_base_revision=body["base_revision"], changeset_sha256=digest, **fields,
                )
                worker.ensure_started()
                worker.submit_changeset(path, I.job_path(path, job["id"]), principal=principal.id, digest=digest)
    except _Rejected as rejected:
        return JSONResponse(status_code=rejected.result["http_status"], content=rejected.result,
                            headers=rejected.headers)
    if job["status"] in ("queued", "running") and not deduplicated:  # a resend polls its Location instead
        worker.wait(I.job_path(path, job["id"]), WAIT_S)
        job = I.read_job(path, job["id"]) or job
    return _receipt(job, deduplicated, name)


def _intake(path: Path, request: object, header_run: str | None,
            principal: auth.Principal) -> tuple[dict, list[changeset.EvidenceFile]]:
    """G1 (schema, limits, paths, the evidence packet) and the frozen evidence it names.

    The request comes back with its effective ``run`` (X-AIWiki-Run, else the body's), so the
    lease check, the receipt, the gate's secret scan and the commit trailer all name one run.
    Only a human uploads a packet (design §2.2 rule 1, §5.6): a process cites frozen item
    files, so text an agent wrote never becomes evidence.
    """
    errors = changeset.check_request(request)
    if errors:
        raise _Rejected(changeset._rejected({}, errors))
    human = principal.id.startswith("human:")
    if request["kind"] == "audit" and human and "human_verify" not in principal.scopes:
        raise HTTPException(status_code=403, detail=f"{principal.id} lacks scope human_verify: a person's review "
                                                    "makes a concept human-reviewed (design §5.5)")
    if request["kind"] == "curate" and request["evidence"].get("upload") is not None and not human:
        raise HTTPException(status_code=403, detail=f"{principal.id} may not upload evidence; cite the frozen "
                                                    "files of a work item (evidence.item_files)")
    run = header_run or request.get("run")
    if run is not None and (not M._RUN.fullmatch(run) or request.get("run", run) != run):
        raise _Rejected(changeset._rejected({}, [changeset._error(
            "input", "X-AIWiki-Run and run must name the same run (1-128 of A-Z a-z 0-9 _ . : @ / -)")]))
    if run is not None and secrets.scan(run):  # the receipt shows the run to every reader
        raise _Rejected(changeset._rejected({}, [changeset._error("secret_detected", "run carries a secret")]))
    if request["kind"] == "audit":
        return ({**request, "run": run} if run else request), []
    evidence = _evidence(path, request)
    _packet, errors = changeset.build_packet(request["evidence"], evidence)
    if errors:
        raise _Rejected(changeset._rejected({}, errors))
    return ({**request, "run": run} if run else request), evidence


# --- maintenance state: leases, cursors and work items (design §2.10) -------------------
# Writes serialize on maint_state's own lock, never on the curation mutation lock, so a
# long Codex pass does not stall the maintainer loop. Principals and scopes come from auth.py.


@contextmanager
def _maint_principal(bundle: str | None, authorization: str | None, scope: str, *, area: str = "maint",
                     write: bool = False):
    """Authorize, resolve the bundle inside the lifecycle window, and map state errors to HTTP.

    The state lives on the writer's disk, so a read deployment (AIWIKI_CURATE=off) refuses
    rather than answering from an empty or read-only ``.okf/maint``. A ``write`` needs a
    principal with an actor: a shared member token never holds a run, feeds the queue or
    closes an item under nobody's name.
    """
    principal = _auth(authorization, scope)
    _enabled(area)
    if not CURATE_ON:
        raise HTTPException(status_code=403, detail=f"/{area} requires the writer (AIWIKI_CURATE enabled)")
    if write and principal.actor is None:
        raise HTTPException(status_code=403, detail=f"{principal.id} has no actor; /{area} writes need a "
                                                    "process: or human: principal")
    try:
        with worker.serialized_lifecycle():  # a bundle being deleted never regains .okf/maint
            _name, path = _resolve(bundle, principal)
            yield path, principal
    except M.MaintError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail()) from None


@contextmanager
def _maint(bundle: str | None, authorization: str | None, scope: str, *, area: str = "maint",
           write: bool = False):
    with _maint_principal(bundle, authorization, scope, area=area, write=write) as (path, principal):
        yield path, principal.id


def _lease_scope(role: str) -> str:
    if role not in M.ROLES:
        raise HTTPException(status_code=404, detail=f"unknown lease role '{role}'")
    return M.ROLES[role]


def _attention(path: Path) -> list[dict]:
    """The attention items due (design §5.3), judged on the published revision as the audit
    backlog is: the content hashes are those of the workspace the maintainer pulls. A bundle
    without Git publishes its live tree."""
    if curate_runtime._repo_root(path) is None:
        return attention.plan(path, today=attention.today(), held=_held(path, path),
                              body_chars=changeset.limits()["body_chars"])
    with tempfile.TemporaryDirectory(prefix="aiwiki-attention-") as scratch:
        tree = Path(scratch) / "bundle"
        revision, frozen = _published_tree(path, tree)
        return attention.plan(path, tree=tree, today=attention.today(), held=_held(path, tree, revision, frozen),
                              body_chars=changeset.limits()["body_chars"])


def _held(path: Path, tree: Path, revision: str = "HEAD", frozen: Callable[[str], bool] | None = None) -> list[dict]:
    """The versions the audit backlog holds for the maintainer's answer; none without an external audit."""
    if MODES["audit"] != "external":
        return []
    return audit_runtime.backlog(path, tree=tree, revision=revision, auditors=_auditors(),
                                 now=datetime.now(UTC), frozen=frozen)["held"]["concepts"]


def _frozen_sources(path: Path, files: object) -> None:
    """A ``bundle-source`` file must name a file directly under ``sources/`` (never inbox/,
    _rejected/ or another folder, nor the ledger itself) and hold the bytes
    ``sources/.hashes.yaml`` records for it (design §5.6): the label says the bundle froze them,
    so the writer checks it before storing. Anything malformed is left to maint_state (400)."""
    ledger = None
    for raw in files if isinstance(files, list) else ():
        origin = raw.get("origin") if isinstance(raw, dict) else None
        if not isinstance(origin, dict) or origin.get("kind") != changeset.SOURCE_KIND:
            continue
        try:
            data = base64.b64decode(raw.get("content_b64"), validate=True)
        except (TypeError, ValueError, binascii.Error):
            continue
        ledger = attention.ledger(path) if ledger is None else ledger
        rel = origin.get("path")
        if not isinstance(rel, str) or not changeset.top_level_source(rel) \
                or hashlib.sha256(data).hexdigest() != ledger.get(rel):
            raise M.MaintError(422, "not_frozen", f"{rel!r} is not a source of this bundle at these bytes "
                                                  "(sources/.hashes.yaml); workspace pull and cite it again")


@app.post("/maint/lease/{role}")
def maint_lease_acquire(role: str, bundle: str | None = None, x_aiwiki_run: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)):
    """Take the role's run-level lease (idle TTL 45m, $AIWIKI_LEASE_TTL_S); another live run gets
    409 {holder, run, expires_at}.

    A new maintainer run also queues the attention items due; ``attention`` counts them.
    """
    with _maint_principal(bundle, authorization, _lease_scope(role), write=True) as (path, principal):
        result = M.acquire_lease(path, role, principal=principal.id, run=x_aiwiki_run,
                                 attention=(lambda: _attention(path)) if role == "maintainer" else None)
    if role == "maintainer":
        result["quotas"] = _quota_snapshot(principal)
    return result


@app.delete("/maint/lease/{role}")
def maint_lease_release(role: str, bundle: str | None = None, x_aiwiki_run: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, _lease_scope(role), write=True) as (path, principal):
        return M.release_lease(path, role, principal=principal, run=x_aiwiki_run)


@app.get("/maint/cursors/{name}")
def maint_cursor_get(name: str, response: Response, bundle: str | None = None,
                     authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, "read") as (path, _principal_id):
        cursor = M.get_cursor(path, name)
    response.headers["ETag"] = f'"{cursor["etag"]}"'
    return cursor


@app.put("/maint/cursors/{name}")
def maint_cursor_put(name: str, response: Response, body: dict, bundle: str | None = None,
                     if_match: str | None = Header(default=None), if_none_match: str | None = Header(default=None),
                     x_aiwiki_run: str | None = Header(default=None),
                     authorization: str | None = Header(default=None)):
    """Compare-and-swap a collector cursor: body ``{value}``; If-Match or If-None-Match: * required."""
    with _maint(bundle, authorization, "curate", write=True) as (path, principal):
        cursor = M.put_cursor(path, name, body.get("value"), if_match=if_match, if_none_match=if_none_match,
                              principal=principal, run=x_aiwiki_run)
    response.headers["ETag"] = f'"{cursor["etag"]}"'
    return cursor


@app.post("/maint/items")
def maint_items_enqueue(body: dict, bundle: str | None = None,
                        x_aiwiki_run: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)):
    """Enqueue collected items with their evidence bytes; idempotent by item_key, merged by topic."""
    with _maint(bundle, authorization, "curate", write=True) as (path, principal):
        for raw in body.get("items") if isinstance(body.get("items"), list) else ():
            _frozen_sources(path, raw.get("files") if isinstance(raw, dict) else None)
        return M.enqueue(path, body.get("items"), principal=principal, run=x_aiwiki_run)


@app.get("/maint/items")
def maint_items_list(status: str | None = None, origin: str | None = None,
                     limit: int = Query(default=50, ge=1, le=1000), bundle: str | None = None,
                     authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, "read") as (path, _principal_id):
        return M.list_items(path, status=status, origin=origin, limit=limit)


@app.post("/maint/items/next")
def maint_items_next(bundle: str | None = None, more: bool = False, x_aiwiki_run: str | None = Header(default=None),
                     authorization: str | None = Header(default=None)):
    """Claim the highest-priority ready item for the lease-holding run (``item`` is null when empty);
    ``more`` claims one more beside the run's open items, for a batch changeset."""
    with _maint(bundle, authorization, "curate", write=True) as (path, principal):
        return M.next_item(path, principal=principal, run=x_aiwiki_run, more=more)


@app.get("/maint/items/{item_id}")
def maint_item_get(item_id: str, bundle: str | None = None, authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, "read") as (path, _principal_id):
        return M.get_item(path, item_id)


@app.post("/maint/items/{item_id}/files")
def maint_item_add_file(item_id: str, body: dict, bundle: str | None = None,
                        x_aiwiki_run: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)):
    """Freeze one more evidence file ``{name, content_b64, origin}`` into the run's item; a
    ``bundle-source`` one only at the bytes the bundle's ledger records (422 otherwise)."""
    with _maint(bundle, authorization, "curate", write=True) as (path, principal):
        _frozen_sources(path, [body])
        return M.add_file(path, item_id, body, principal=principal, run=x_aiwiki_run)


@app.get("/maint/items/{item_id}/files/{name}")
def maint_item_file(item_id: str, name: str, bundle: str | None = None,
                    authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, "read") as (path, _principal_id):
        data = M.read_file(path, item_id, name)
    return Response(content=data, media_type="application/octet-stream")


@app.post("/maint/items/{item_id}/resolve")
def maint_item_resolve(item_id: str, body: dict, bundle: str | None = None,
                       x_aiwiki_run: str | None = Header(default=None),
                       authorization: str | None = Header(default=None)):
    """``{outcome: skipped|duplicate|needs_access|needs_conversion|parked|split, reason, class?, children?}``."""
    with _maint(bundle, authorization, "curate", write=True) as (path, principal):
        return M.resolve(path, item_id, body, principal=principal, run=x_aiwiki_run)


@app.get("/maint/status")
def maint_status(bundle: str | None = None, authorization: str | None = Header(default=None)):
    """SLO snapshot: cursor ages, item counts and oldest ages, needs_human, leases, audit backlog."""
    with _maint_principal(bundle, authorization, "read") as (path, principal):
        # What the triage review (service/triage.py) has yet to judge, and the skips it reopened:
        # from the same scan of the items.
        status = M.status(path, triage=lambda items: triage.summary(path, items, epoch=TRIAGE_EPOCH))
    if status["audit"]["mode"] == "external":  # the backlog, not Codex jobs, is what waits
        try:
            found = audit_runtime.backlog(path, auditors=_auditors(), now=datetime.now(UTC))
        except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            status["audit"]["error"] = str(exc)[:300]
        else:
            # Age from when each version became due: a push to an old concept waits since the push.
            # Seeds and legacy corrections are the pre-rule backlog, drained behind new work: an
            # age of weeks at deploy is no stalled auditor (design §5.2).
            due = [entry["since"] for entry in found["concepts"] if entry["reason"] != "seed"
                   and not entry.get("legacy") and audit_runtime._instant(entry["since"])]
            status["audit"].update(pending=len(found["concepts"]), seed=found["seed"], epoch=found["epoch"],
                                   oldest_finished=min(due, key=audit_runtime._instant, default=None),
                                   held={key: found["held"][key] for key in ("after", "count")})
    status["quotas"] = _quota_snapshot(principal)
    return status


def _resolve_and_renew_auditor(bundle: str | None, principal: auth.Principal, run: str | None) -> Path:
    """Resolve ``bundle`` and, when an auditor actor carries ``X-AIWiki-Run``, renew its live
    auditor lease inside the short lifecycle lock so a concurrent bundle deletion never races
    with ``.okf/maint`` writes; the slower backlog scan itself stays outside the lock."""
    if run and "audit" in principal.scopes and principal.actor:
        with worker.serialized_lifecycle():  # a bundle being deleted never regains .okf/maint
            _name, path = _resolve(bundle, principal)
            M.renew(path, principal=principal.id, run=run, role="auditor")
        return path
    return _resolve(bundle, principal)[1]


@app.get("/audit/backlog")
def audit_backlog(limit: int = Query(default=20, ge=1, le=1000), bundle: str | None = None,
                  x_aiwiki_run: str | None = Header(default=None),
                  authorization: str | None = Header(default=None)):
    """The concepts due for an external review (design §5.3), derived from the published revision.

    Each names its path, the ``base`` content hash a review cites, its generation, why it is due
    (``generation``, ``external``, ``correction`` with the ``corrected_run`` that wrote it, the
    ``reviewable_at`` before which no auditor reviews it, and ``legacy`` when no receipt under
    A4's rule recorded it, or ``seed``) and the frozen sources it cites; never a curator's
    changeset message or hand-off text. New work comes first, then legacy corrections, then
    seeds, each oldest first.
    """
    principal = _auth(authorization, "read")
    _enabled("audit")
    if not CURATE_ON:  # the review receipts live on the writer
        raise HTTPException(status_code=403, detail="/audit/backlog requires the writer (AIWIKI_CURATE enabled)")
    path = _resolve_and_renew_auditor(bundle, principal, x_aiwiki_run)
    with tempfile.TemporaryDirectory(prefix="aiwiki-backlog-") as scratch:
        tree = Path(scratch) / "bundle"
        try:
            revision, frozen = _published_tree(path, tree)
            found = audit_runtime.backlog(path, tree=tree, revision=revision, auditors=_auditors(),
                                          now=datetime.now(UTC), frozen=frozen)
        except (RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            raise HTTPException(status_code=503, detail=f"the audit backlog cannot be derived: {exc}") from None
    concepts = found["concepts"]
    return {"revision": revision, "mode": MODES["audit"], "epoch": found["epoch"], "seed": found["seed"],
            "held": {key: found["held"][key] for key in ("after", "count")}, "concepts": concepts[:limit],
            "shown": min(limit, len(concepts)), "total": len(concepts),
            "truncated": len(concepts) > limit}


# Triage review (service/triage.py): the auditor re-checks the maintainer's skips and duplicates.
# Under /audit/backlog, because the tunnel routes ^/(…|audit/backlog|…) to the writer: a bare
# /audit/triage would reach the read mirror, which refuses it.


@app.get("/audit/backlog/triage")
def audit_triage_backlog(limit: int = Query(default=20, ge=1, le=1000), bundle: str | None = None,
                         x_aiwiki_run: str | None = Header(default=None),
                         authorization: str | None = Header(default=None)):
    """The skipped and duplicate items due for a triage review, the oldest decision first; nothing
    while AIWIKI_TRIAGE_EPOCH is unset. Each names its item, topic_key, origin, brief, status,
    reason (and the ``duplicate_of`` concept), the maintainer's note, when and in which run it was
    resolved, and its evidence files (an attention notice or triage record is none)."""
    principal = _auth(authorization, "read")
    _enabled("audit")
    if not CURATE_ON:  # the items and receipts live on the writer
        raise HTTPException(status_code=403, detail="/audit/backlog/triage requires the writer (AIWIKI_CURATE "
                                                    "enabled)")
    # The triage scan itself reads atomic item/receipt files outside the lifecycle lock (only the
    # optional auditor lease heartbeat takes the brief lifecycle lock, as /audit/backlog does).
    path = _resolve_and_renew_auditor(bundle, principal, x_aiwiki_run)
    return triage.backlog(path, epoch=TRIAGE_EPOCH, limit=limit)


@app.post("/audit/backlog/triage")
def audit_triage_submit(body: dict, bundle: str | None = None, x_aiwiki_run: str | None = Header(default=None),
                        authorization: str | None = Header(default=None)):
    """Record triage reviews ``{reviews: [{item, verdict: upheld|missed, missed?, note}]}``, at most
    10, from the run that holds the auditor lease; each counts against reviews_per_day. A
    ``missed`` review reopens its item for the maintainer with ``triage.md``. All or nothing: a
    refusal names each review's item and code (400, 409 not_due/self_review/lease_required, 413,
    422 evidence/secret_detected, 429). A resend of the same reviews returns their receipts."""
    principal = _auth(authorization, "audit")  # its limits; _maint checks it again and that it has an actor
    try:
        with _maint(bundle, authorization, "audit", area="audit", write=True) as (path, _principal_id):
            if x_aiwiki_run is not None:  # none at all is the lease check's 409, as for an audit changeset
                M._check_run(x_aiwiki_run)
                if secrets.scan(x_aiwiki_run):  # the receipt shows the run to every reader
                    raise M.MaintError(400, "input", "X-AIWiki-Run carries a secret")
            return triage.submit(path, body.get("reviews"), principal=principal.id, actor=principal.actor,
                                 run=x_aiwiki_run, epoch=TRIAGE_EPOCH, charge=lambda count: _throttle(
                                     principal, {}, {"reviews_per_day": count}))
    except triage.Rejected as rejected:
        return JSONResponse(status_code=rejected.status, content=rejected.body())
    except _Rejected as rejected:
        return JSONResponse(status_code=rejected.result["http_status"], content=rejected.result,
                            headers=rejected.headers)


@app.post("/admin/items/{item_id}/retry")
def admin_item_retry(item_id: str, body: dict | None = None, bundle: str | None = None,
                     authorization: str | None = Header(default=None)):
    """Reopen a needs_human (or skipped/parked/…) item as ready with fresh attempt counters."""
    with _maint(bundle, authorization, "admin", area="admin", write=True) as (path, principal):
        reason = (body or {}).get("reason")
        return M.admin_retry(path, item_id, principal=principal, reason=reason if isinstance(reason, str) else None)


@app.post("/admin/items/{item_id}/resolve")
def admin_item_resolve(item_id: str, body: dict, bundle: str | None = None,
                       authorization: str | None = Header(default=None)):
    with _maint(bundle, authorization, "admin", area="admin", write=True) as (path, principal):
        return M.admin_resolve(path, item_id, body, principal=principal)


@app.post("/admin/inbox/requeue")
def admin_inbox_requeue(body: dict | None = None, bundle: str | None = None,
                        authorization: str | None = Header(default=None)):
    """Hand unfinished member items back to Codex curation: the rollback of
    AIWIKI_INTAKE=inbox, valid only while the writer still has the Codex path (else 409).

    Body ``{items?: [<item id>], reason?}``, every unfinished member item by default. Each
    becomes ``requeued`` and its job a queued Codex ingest. Answers ``{requeued, held,
    unavailable}``: an item the live maintainer run holds stays with it, and one Codex cannot
    take says why.
    """
    with _maint(bundle, authorization, "admin", area="admin", write=True) as (path, admin):
        if not curate_runtime.agents_enabled():
            raise HTTPException(status_code=409, detail="the Codex path is gone from this writer (AIWIKI_LLM=off): "
                                                        "member items stay with the maintainer")
        if shutil.which(curate_runtime.AGENT_BIN) is None:
            raise HTTPException(status_code=409, detail="the Codex path is gone from this writer "
                                                        f"({curate_runtime.AGENT_BIN} not found): member items "
                                                        "stay with the maintainer")
        items, reason = (body or {}).get("items"), (body or {}).get("reason")
        if items is not None and not (isinstance(items, list) and len(items) <= 1000
                                      and all(isinstance(item, str) for item in items)):
            raise HTTPException(status_code=400, detail="items must be a list of work item ids")
        if reason is not None and not (isinstance(reason, str) and len(reason) <= 500 and not secrets.scan(reason)):
            raise HTTPException(status_code=400, detail="reason must be a string of at most 500 characters, "
                                                        "without secrets")
        result, queued = inbox.requeue(path, principal=admin, reason=reason, only=items)
        if queued:
            worker.ensure_started()
        for source, job_path in queued:
            worker.submit(path, source, job_path)
    return result


# --- incident response: what a principal changed, and reverting it (design §8.5) --------------

_ROW = ("id", "status", "principal", "actor", "run", "created", "finished", "commit", "noop", "work_items",
        "concept_files", "deprecated_files", "changeset_sha256")
_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _since(value: object) -> datetime | None:
    """An ISO 8601 date or time, UTC unless it names a zone; anything else is a 400."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="since must be an ISO 8601 date or time") from None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _changesets(path: Path, principal: str | None, since: datetime | None) -> list[dict]:
    """The bundle's changeset jobs newest first, of one principal and created at ``since`` or later."""
    jobs = [job for job in I.changeset_jobs(path, principal)
            if since is None or ((created := _instant(job.get("created"))) is not None and created >= since)]
    return sorted(jobs, key=lambda job: (str(job.get("created") or ""), str(job.get("id"))), reverse=True)


@app.get("/admin/changesets")
def admin_changesets(principal: str | None = None, since: str | None = None,
                     limit: int = Query(default=100, ge=1, le=1000), bundle: str | None = None,
                     authorization: str | None = Header(default=None)):
    """Changesets newest first, by principal and ``since``, each with the revert that undid it."""
    with _maint(bundle, authorization, "admin", area="admin") as (path, _admin):
        jobs, reverted = _changesets(path, principal, _since(since)), I.reverted_by(path)
    rows = [{**{key: job.get(key) for key in _ROW}, "reverted_by": reverted.get(job.get("id"))} for job in jobs]
    return {"changesets": rows[:limit], "shown": min(limit, len(rows)), "total": len(rows),
            "truncated": len(rows) > limit}


def _revert_request(body: dict, run: str | None) -> tuple[str | None, str | None, str | None]:
    """``(changeset, principal, reason)`` of a revert request, else a 400."""
    changeset_id, principal, reason = (body.get(key) for key in ("changeset", "principal", "reason"))
    if (changeset_id is None) == (principal is None) or (principal is None) != (body.get("since") is None):
        raise HTTPException(status_code=400, detail="name a changeset, or a principal and since")
    if changeset_id is not None and not (isinstance(changeset_id, str) and _JOB_ID.fullmatch(changeset_id)):
        raise HTTPException(status_code=400, detail="changeset must be a changeset job id")
    if principal is not None and not (isinstance(principal, str) and 0 < len(principal) <= 200):
        raise HTTPException(status_code=400, detail="principal must be a principal id")
    if reason is not None and not (isinstance(reason, str) and len(reason) <= 500):
        raise HTTPException(status_code=400, detail="reason must be a string of at most 500 characters")
    if reason is not None and secrets.scan(reason):  # the receipt shows the reason to every reader
        raise HTTPException(status_code=400, detail="reason carries a secret; describe it without the value")
    if run is not None and (not M._RUN.fullmatch(run) or secrets.scan(run)):
        raise HTTPException(status_code=400, detail="X-AIWiki-Run must name the run (1-128 of A-Z a-z 0-9 _ . : @ / -)")
    return changeset_id, principal, reason


@app.post("/admin/revert")
def admin_revert(body: dict, bundle: str | None = None, x_aiwiki_run: str | None = Header(default=None),
                 authorization: str | None = Header(default=None)):
    """Revert committed changesets on the writer, newest first, stopping at the first conflict.

    Body ``{changeset: <job id>}`` or ``{principal: <id>, since: <ISO time>}``, and an optional
    ``reason``. Answers as POST /changesets does: 201 committed (``stopped`` names a changeset
    the revert could not step over: a conflict, or a problem its undo would leave), 202 with
    ``Location`` while it queues, 409 when the newest changeset already conflicts, 422 when
    undoing the newest already breaks the bundle, 503 on a stale base. A changeset already
    reverted, or held by a queued revert, is never reverted twice; a resend meanwhile gets the
    receipt of the revert that holds it.
    """
    # A shared legacy token never reverts anonymously: the revert commit names its actor.
    with _maint(bundle, authorization, "admin", area="admin", write=True) as (path, admin):
        actor = admin
        changeset_id, principal, reason = _revert_request(body, x_aiwiki_run)
        since = _since(body.get("since"))
        reverted = I.reverted_by(path)
        running = {entry.get("id"): job.get("id") for job in I.revert_jobs(path)
                   if job.get("status") in ("queued", "running")
                   for entry in job.get("changesets") or [] if isinstance(entry, dict)}
        claimed = reverted | running
        if changeset_id in claimed:  # a resend after a lost answer gets the revert it started
            return _receipt(I.read_job(path, claimed[changeset_id]) or {}, True, path.name)
        if changeset_id is not None:
            found = I.read_job(path, changeset_id)
            if not isinstance(found, dict) or found.get("mode") != "changeset":
                raise HTTPException(status_code=404, detail=f"no such changeset: {changeset_id}")
            candidates = [found]
        else:
            candidates = _changesets(path, principal, since)
        targets = [job for job in candidates
                   if job.get("status") == "done" and job.get("commit") and job.get("id") not in claimed]
        if changeset_id is not None and not targets:
            raise HTTPException(status_code=409, detail=f"changeset {changeset_id} committed nothing to revert "
                                                        f"(status {candidates[0].get('status')})")
        waiting = next((running[job["id"]] for job in candidates if job.get("id") in running), None)
        if not targets and waiting:  # a resend while its revert still runs polls that revert
            return _receipt(I.read_job(path, waiting) or {}, True, path.name)
        if not targets:
            return {"status": "noop", "changesets": [], "deduplicated": False,
                    "reverted_by": {job["id"]: reverted[job["id"]] for job in candidates if job.get("id") in reverted}}
        job = I.new_revert_job(
            path, principal=admin, actor=actor, run=x_aiwiki_run, reason=reason,
            selection={"changeset": changeset_id} if changeset_id else {"principal": principal,
                                                                       "since": since.isoformat()},
            changesets=[{"id": job["id"], "commit": job["commit"], "principal": job.get("principal")}
                        for job in targets])
        worker.ensure_started()
        worker.submit_revert(path, I.job_path(path, job["id"]))
    worker.wait(I.job_path(path, job["id"]), WAIT_S)
    return _receipt(I.read_job(path, job["id"]) or job, False, path.name)
