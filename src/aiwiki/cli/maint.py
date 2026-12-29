"""The maintainer's loop (design §3, §4): ``ai-wiki maint …``.

    begin          doctor, the maintainer lease, Codex audit resubmission, workspace pull, collect
    collect        run the collectors; freeze their evidence as work items, then move the cursors
    next           claim the next work item and fetch its evidence into the workspace; a member's
                   Feishu/Lark link sent alone is read first, as the wiki's app (lark-cli --as bot)
    add-evidence   freeze one more file into the item: a Git blob at a commit, a Multica issue, or
                   a source the bundle already froze (source:sources/<file>)
    skip | park | split   close the item without a changeset, hand it back, or divide it
    end            release the lease and render the run's deterministic report
    status         the writer's SLO snapshot
    import-v4 | export-v4 | import-ledger   migrate from and back to the P0 checkpoint and ledger

A run keeps one directory, ``<state-dir>/runs/<run>/``: ``run.json`` (budget, taken items,
collection results), ``proposals.jsonl`` (what ``ai-wiki propose`` sent during the run) and
the workspace ``ws/``. ``<state-dir>/runs/current-<bundle>.json`` names the bundle's run the
other verbs act on: the one of ``-b``, else the only one begun here (two agents sharing a
state directory, say production and its shadow canary, pass ``-b``). Progress itself lives
on the writer (items and cursors), so any host can take over.
The collectors read ``--config`` (default ``~/.ai-wiki/maint.json``)::

    {"repos": {"root": "/srv/reference", "exclude_remotes": ["<the bundle's own repo>"],
               "registry": "multica", "required_remotes": [], "branch_overrides": {},
               "priority_prefixes": ["tasks", "memory", "docs/solutions"], "git_timeout": 120},
     "issues": {"autopilot": "<id>", "exclude_agents": ["<maintainer>", "<auditor>"],
                "exclude_issues": [], "exclude_parent_issues": [],
                "since": {"updated_at": "…", "id": "0"}},
     "audits": {"resubmit": true}}

``audits.resubmit: false`` keeps ``begin`` from resubmitting Codex audits (a shadow bundle).

Exit codes: 0 ok, 1 an unexpected failure, 2 usage, 3 ``end`` saw new needs_human items,
4 preflight failed, 5 a collector failed, 10 the queue is empty, 11 the run's budget is
spent, 12 the workspace holds changes.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import quote

from aiwiki.cli import main as cli
from aiwiki.cli.toon import emit, object_lines, table_lines

OK, FAILED, USAGE, NEEDS_HUMAN, PREFLIGHT, PARTIAL, EMPTY, BUDGET, DIRTY = 0, 1, 2, 3, 4, 5, 10, 11, 12
COLLECTORS = ("repos", "issues")
COLLECT_RETRY_S = 60  # before the one rerun of a collector the network failed
# ``--only inbox``: the writer queues member submissions as they arrive, so the inbox needs no
# collecting; a run begun with only it just drains the member queue (the design's inbox trigger).
INBOX = "inbox"
LINK = "link.txt"  # the one file of a member's link sent without its content
PACKET_HEADROOM = 16 * 1024  # the evidence packet's header beside a frozen member doc
CONFIG = Path("~/.ai-wiki/maint.json")  # expanded when used
AUDIT_ATTEMPTS = 3  # failed Codex audits of one parent before it needs a human (design §4.7)
BATCH = 20  # items per POST /maint/items
LIST_LIMIT = 1000  # the most items GET /maint/items returns at once
BRIEF_BYTES = 2048
MAINT_END_MARGIN_S = 600  # allow maint end within 10 minutes of deadline without exit 10/11
TAIL_PARK_STOP_CLASSES = frozenset({"timeout", "context"})
TAIL_PARK_STOP_LIMIT = 2  # consecutive timeout/context parks in <=MAINT_END_MARGIN_S stop maint next
STOPPED_TERMINAL = frozenset({"queue_empty", "budget", "deadline"})
FAULT_KINDS = frozenset({"quota_exhausted", "auth_failed", "service_error"})
TRANSIENT_FAULT_KINDS = frozenset({"auth_failed", "service_error"})
LOOP_FAULT_VERBS = frozenset({"next", "add-evidence", "skip", "park", "split"})
CHANGESET_QUOTA_KEYS = ("changesets_per_hour", "changesets_per_day")
STALE_SKIP_NOTE_MIN = 40  # matches maint_state.TRIAGE_NOTE
STALE_SKIP_SPECIFIC_MIN = 2  # concept-specific non-boilerplate tokens required after stripping path/id
BATCH_TARGET_MIN = 3
BATCH_TARGET_MAX = 6
BATCH_MAX_FILES = 16
BATCH_MAX_DEPRECATIONS = 3
BATCH_ENFORCE_READY = 100  # deterministically gate under-sized proposes once backlog reaches this level
BATCH_ENFORCE_MAX_EVIDENCE_BYTES = 512 * 1024  # half of changeset packet_text_bytes (1 MiB)
BATCH_ENFORCE_MAX_AGE_S = 900  # 15 min open-batch escape so complex items or skip streaks never stall
SKIP_REASONS = ("no_durable_knowledge", "insufficient_evidence", "out_of_scope")
# The writer's retryable park classes; a non-retryable one (auth, disk, input) is not the agent's call.
PARK_CLASSES = ("model_output", "context", "transient", "capacity", "conflict", "timeout", "internal")
UNFINISHED = ("ready", "parked", "in_progress", "needs_human")  # what export-v4 hands back to ``maintain``
# Neither may start with "-": git and multica would read it as an option.
_GIT_REF = re.compile(
    r"(?P<remote>[^-].*)@(?P<commit>[0-9a-f]{7,40}):(?P<path>[^#]+)(?:#L(?P<first>\d+)(?:-L?(?P<last>\d+))?)?")
_ISSUE_REF = re.compile(r"issue:(?P<issue>[^#\s-][^#\s]*)(?:#(?P<comment>[^\s-]\S*))?")
_SOURCE_REF = re.compile(r"source:(?P<path>sources/[^\s]+)")
_STALE_NOTICE_REASON = re.compile(r"(?m)^-\s*reason:\s*stale\s*$")
_STALE_NOTICE_CONCEPT = re.compile(r"(?m)^-\s*concept:\s*`([^`]+)`\s*$")
_ITEM_ID_RE = re.compile(r"\bit_[0-9a-f]{12}\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b|\b\d{2}-\d{2}\b")
_LATIN_TOKEN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")
_CJK_BOILERPLATE_RE = re.compile(
    r"已过期|到达过期日?|超过有效期|无新证据|没有新证据|暂无新证据|无更新证据|未发现更新|未找到更新|"
    r"暂无更新|不批量续期|批量续期|跳过|外部记录|外部证据|引用来源|原文|已核对|概念|页面|本轮|保持原状|保留原状"
)
# Generic phrases observed in shell-loop stale blind skips (2026-12-01..16 backtest: 98/98 caught, 0/231 FP).
_STALE_BOILERPLATE_WORDS = frozenset({
    "stale", "stale_after", "reached", "declared", "default", "date", "expired", "lapsed",
    "per", "its", "by", "on", "of", "in", "to", "for", "and", "or", "the", "a", "an", "is", "are",
    "was", "were", "be", "not", "no", "none", "only", "this", "that", "these", "those", "with", "without",
    "as", "at", "from", "than", "so", "it", "they", "them", "their", "has", "have", "had",
    "newer", "new", "evidence", "frozen", "non", "bundle", "non-bundle", "outside", "external",
    "hand", "run", "item", "attention", "notice", "notice.md", "carries", "holds", "page", "pages",
    "concept", "claims", "claim", "refreshed", "refresh", "re-check", "recheck", "check", "checked",
    "contradicted", "contradict", "contradicting", "bulk", "renewed", "bulk-renewed", "renew",
    "gathered", "collected", "found", "available", "unchanged", "left", "stays", "kept", "keep",
    "neither", "nor", "generation", "generated", "git", "file", "files", "issue", "issues",
    "topic", "deadline", "near", "dated", "reading", "readings", "readout", "snapshot", "plan",
    "since", "past", "due", "review", "skip", "skipped", "skipping", "insufficient", "insufficient_evidence",
    "path", "still", "more", "other", "cannot", "can", "could", "would", "nothing", "else", "here",
    "been", "being", "any", "all", "into", "about", "after", "before", "when", "where", "which",
    "source", "sources", "md", "never",
})
# Maintainer time/deadline/budget/deferral excuses on `maint skip` (2026-12-22 backtest across all 8,789
# historical skipped+duplicate items: 31/31 recall, 0/8,758 FP; 10/10 WAIO-10040 caught, 9 parked pages).
_QUOTED_SPAN_RE = re.compile(
    r"(?<![A-Za-z0-9])'((?:[^'\n]|(?<=[A-Za-z0-9])'(?=[A-Za-z0-9]))*)'(?![A-Za-z0-9])"
    r'|"([^"\n]*)"'
    r"|“([^“”\n]*)”"
    r"|‘([^‘’\n]*)’"
    r"|「([^「」\n]*)」"
    r"|『([^『』\n]*)』"
)
_INLINE_CODE_RE = re.compile(r"(?<!`)`++([^`\n]++)`++")
_EXPLICIT_RUN_DEADLINE = r"(?:(?:the|this)\s+)?(?:run['’]?s?\s+deadline(?:\s+guard)?|deadline\s+guard)"
_BARE_DEADLINE = (
    r"(?:(?:the|this)\s+)?(?:run['’]?s?\s+)?deadline(?:\s+guard)?"
    r"(?![\s-]+(?:exceeded|timeout)|\s+\d{4}-\d{2})"
)
_ZH_DEADLINE = (
    r"(?<![A-Za-z0-9_])deadline(?:\s*guard)?(?![A-Za-z0-9_])"
    r"(?![\s-]+(?:exceeded|timeout)|\s+\d{4}-\d{2})"
)
_ZH_PREMATURE = r"(?<![A-Za-z0-9_])premature[_\s]end(?![A-Za-z0-9_])"
_SKIP_TIME_EXCUSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "en_no_time",
        re.compile(
            r"(?:^|[.;,!?:—–(，。；：！？\n][ \t]*)ran\s+out\s+of\s+time\b|"
            r"\b(?:"
            r"(?:(?:don['’]?t|doesn['’]?t|didn['’]?t|won['’]?t)|(?:do|does|did|will|would|could|may|might)\s+not)"
            r"\s+have\s+enough\s+time"
            r"|(?:not|wasn['’]?t|isn['’]?t|aren['’]?t|weren['’]?t|hadn['’]?t|hasn['’]?t|haven['’]?t|without)"
            r"\s+enough\s+time"
            r"|insufficient\s+time"
            r"|too\s+little\s+time"
            r"|(?:short|low)\s+on\s+time"
            r"|(?:there\s+(?:is|was|were)\s+|have\s+|had\s+|with\s+)?no\s+time\s+"
            r"(?:left|remaining|before|to|for|in\s+this\s+run|this\s+run)"
            r"|running\s+(?:out\s+of|low\s+on)\s+time"
            r"|(?:i|we|maintainer|this\s+(?:maintenance\s+)?run)\s+ran\s+out\s+of\s+time"
            rf"|(?<!ran )out\s+of\s+time\s+(?:in\s+this\s+run|before\s+{_BARE_DEADLINE}|to)"
            r"|(?:can['’]?t|cannot|won['’]?t|unable\s+to)\s+(?!be\b)[a-z0-9_-]+(?:\s+[a-z0-9_-]+){0,4}\s+in\s+time"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_deadline_excuse",
        re.compile(
            r"\b(?:"
            rf"(?:triggered|tripped|at|past|before)\s+{_EXPLICIT_RUN_DEADLINE}"
            rf"|(?:hit|hitting|reached|reaching|blocked\s+by|near|nearing|approaching|"
            rf"(?:too\s+)?close\s+to|due\s+to|because\s+of|against)\s+{_BARE_DEADLINE}"
            r"|(?:skipped|deferred|unfinished|unverified|not\s+(?:feasible|checked|verified|researched|re-?cited)|"
            rf"cannot|can['’]?t|won['’]?t|unable\s+to)[^.;,\n]{{0,40}}\bbefore\s+{_BARE_DEADLINE}"
            r"|deadline\s+(?:is\s+)?(?:near|approaching|imminent|reached|hit|pressure)"
            r"|(?:hit|hitting|blocked\s+by|refused\s+by)\s+premature[_\s]end"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_run_budget_excuse",
        re.compile(
            r"\b(?:"
            r"(?:within|in|beyond|outside|exceed(?:s|ed|ing)?|out\s+of)\s+"
            r"(?:this\s+|the\s+)?(?:run['’]?s?|item['’]?s?)\s+(?:time\s+)?budget"
            r"|(?:run['’]?s?|item['’]?s?)\s+(?:time\s+)?budget\s+(?:is\s+|was\s+)?(?:exhausted|spent|reached|near|tight)"
            r")\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_defer_later_run",
        re.compile(
            r"(?:(?:^|[.;,!?:—–(\n][ \t]*)"
            r"|(?:\b(?:this|it|item|task|work|page|concept|fix|check|update)\s+(?:is\s+|was\s+)?)"
            r"|\bso\s+(?:this|it)\s+(?:is\s+|was\s+)?)"
            r"(?:left|leave|leaving|defer(?:red|ring)?|push(?:ed|ing)?|postpon(?:e[ds]?|ing))\s+"
            r"(?:(?:(?:(?:this|the|that)\s+)?(?:item|page|concept|task|work|fix|check|update)|this|it|them|unchanged)"
            r"(?:\s+unchanged)?\s+)?"
            r"(?:for|to|until)\s+(?:a\s+|the\s+)?(?:later|next|future|another|subsequent)\s+run\b"
            r"(?!\s+(?:with\s+(?:new|fresh|primary|current|newer)"
            r"|that\s+can\s+(?:freeze|read|fetch|access|pull)\s+"
            r"(?:the\s+)?(?:new|fresh|primary|current|newer|original)))",
            re.IGNORECASE,
        ),
    ),
    (
        "zh_time_deadline_defer",
        re.compile(
            r"时间不够|时间不足|没时间|没有时间|时间来不及|本轮来不及|时间紧张|时间所剩无几|剩余时间不足|"
            r"(?:还?没|未(?:能)?)来得及(?:处理|冻结|核对|核验|修改|检查|完成|验证|更新|收窄)|"
            r"来不及(?:处理|冻结|核对|核验|修改|检查|完成|验证|更新|收窄)|"
            rf"(?:快到|临近|接近|已到|撞上?|触发)[^，。；;\n]{{0,6}}"
            rf"(?:截止(?!日期)|{_ZH_DEADLINE}|{_ZH_PREMATURE}|(?:本轮|运行)时间(?:上限|限制))|"
            rf"(?:因|由于)[^，。；;\n]{{0,6}}"
            rf"(?:截止(?!日期)|{_ZH_DEADLINE}|{_ZH_PREMATURE}|本轮(?:时间|预算)|时间(?:不够|不足|紧张|上限))|"
            r"截止(?:时间|前)(?:没时间|无法|来不及)|"
            r"(?:本轮|单条)(?:时间)?预算(?:不足|不够|用尽|超限)|超出本轮时间|"
            r"(?:留给|留到|推给|推迟到|延后到|交由)(?:下一轮|下轮|后续轮次)|"
            r"(?:下一轮|下轮)(?:再处理|再做|再修|再看|再核)",
            re.IGNORECASE,
        ),
    ),
)


class MaintError(Exception):
    """A verb that cannot go on; ``code`` is its exit code and ``status`` the writer's answer."""

    def __init__(self, message: str, code: int = FAILED, *, status: int | None = None, detail: object = None):
        super().__init__(message)
        self.code, self.status, self.detail = code, status, detail


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _iso(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _read(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _write(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


# --- the writer --------------------------------------------------------------------------------


def _call(method: str, route: str, *, bundle: str | None, run: str | None = None, body: object = None,
          params: dict | None = None, headers: dict | None = None, ok: tuple[int, ...] = (200,)) -> tuple[int, dict]:
    """One request to the writer: its status and JSON object. A status outside ``ok`` raises."""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    sent = {**({"X-AIWiki-Run": run} if run else {}), **(headers or {})}
    retry_statuses = (cli._TRANSIENT_GET_STATUSES - set(ok)) if method == "GET" else ()
    try:
        status, _headers, raw = cli._http(method, route, bundle=bundle, params=params, data=data,
                                          headers=sent or None, timeout=300, retry_statuses=retry_statuses)
    except OSError as exc:
        raise MaintError(f"{method} {route}: the writer is unreachable ({exc})") from None
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {"detail": raw.decode("utf-8", errors="replace")[:500]}
    payload = payload if isinstance(payload, dict) else {"detail": payload}
    if status not in ok:
        detail = payload.get("detail")
        message = detail.get("message") if isinstance(detail, dict) else detail
        code = PREFLIGHT if status in (401, 403) else USAGE if status == 400 else FAILED  # 400: the input
        raise MaintError(f"{method} {route} answered {status}" + (f": {message}" if message else ""), code,
                         status=status, detail=detail)
    return status, payload


def _status(bundle: str | None, unread: list[str]) -> dict | None:
    """GET /maint/status, or None with its error added to ``unread``: what a run's summary or
    report reads from it never fails the run, and never keeps the lease (2026-11-18/19: a 524
    on this one read left the maintainer lease held for hours)."""
    try:
        return _call("GET", "/maint/status", bundle=bundle)[1]
    except MaintError as exc:
        unread.append(str(exc)[:300])
        return None


def _network(exc: Exception) -> bool:
    """A failure of the connection, never of the answer: ``_call`` raises it for an OSError."""
    return isinstance(exc, OSError) or (isinstance(exc, MaintError) and exc.status is None
                                        and "the writer is unreachable" in str(exc))


def _cursor(bundle: str, name: str) -> dict | None:
    status, record = _call("GET", f"/maint/cursors/{name}", bundle=bundle, ok=(200, 404))
    return record if status == 200 else None


def _move(bundle: str, run: str | None, name: str, record: dict | None, value: dict) -> dict:
    """Compare-and-swap the cursor from ``record`` (None: it must not exist yet) to ``value``."""
    condition = {"If-Match": f'"{record["etag"]}"'} if record else {"If-None-Match": "*"}
    return _call("PUT", f"/maint/cursors/{name}", bundle=bundle, run=run, body={"value": value}, headers=condition)[1]


def _held_all(bundle: str, run: str) -> list[str]:
    """Every item ``run`` currently has in progress on the writer."""
    rows = _call("GET", "/maint/items", bundle=bundle, params={"status": "in_progress", "limit": LIST_LIMIT})[1]
    return [row["id"] for row in rows.get("items") or [] if row.get("current_run") == run]


def _held(bundle: str, run: str) -> str | None:
    """The item ``run`` has in progress on the writer, if any."""
    ids = _held_all(bundle, run)
    return ids[0] if ids else None


def _reconcile_open(existing: list[str] | None, held: list[str]) -> list[str]:
    """Keep existing batch ordering for items still held on the writer, plus any other held items."""
    held_set = set(held)
    ordered = [item_id for item_id in (existing or ()) if item_id in held_set]
    seen = set(ordered)
    for item_id in held:
        if item_id not in seen:
            ordered.append(item_id)
            seen.add(item_id)
    return ordered


def _enqueue(bundle: str, run: str | None, items: list[dict]) -> dict:
    """POST planned items with their bytes, in batches; the writer dedupes by item_key."""
    counts = {"created": 0, "merged": 0, "duplicate": 0}
    for start in range(0, len(items), BATCH):
        body = [{"origin": item["origin"], "topic_key": item["topic_key"], "priority": item["priority"],
                 "brief": item["brief"], "files": [{"name": file["name"], "origin": file["origin"],
                                                    "content_b64": base64.b64encode(file["data"]).decode()}
                                                   for file in item["files"]]}
                for item in items[start:start + BATCH]]
        answer = _call("POST", "/maint/items", bundle=bundle, run=run, body={"items": body})[1]
        for key in counts:
            counts[key] += int(answer.get(key) or 0)
    return counts


# --- the run on this host ------------------------------------------------------------------------


def _slug(run: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", run)[:80] + "-" + hashlib.sha256(run.encode()).hexdigest()[:8]


def run_dir(state_dir: Path, run: str) -> Path:
    return state_dir / "runs" / _slug(run)


def _pointer(state_dir: Path, bundle: str) -> Path:
    return state_dir / "runs" / f"current-{_slug(bundle)}.json"


KEEP_WORKSPACES = 3  # finished runs of a kind whose workspace (a full bundle checkout, ~340 MB) stays for a look


def prune_workspaces(state_dir: Path, folder: str, keep: int | None = None) -> dict:
    """Delete the ``ws/`` of finished runs under ``state_dir/folder`` (``runs`` or ``reviews``), newest
    ``keep`` kept (``AIWIKI_KEEP_WORKSPACES``, default ``KEEP_WORKSPACES``; a negative value keeps all).

    Each run left a full checkout there, about 340 MB, which no later run reads: a run pulls into its
    own folder. 2026-11-18 on the Multica runtime they were 26 of 28 GB of state and grew ~2.5 GB a
    day. A run a ``current-*.json`` pointer names, or one any file of which changed within the lease
    TTL, is never touched; its records (run.json, report, proposals) always stay.
    """
    from aiwiki.service.maint_state import lease_ttl

    if keep is None:
        raw = os.environ.get("AIWIKI_KEEP_WORKSPACES", "").strip()
        keep = int(raw) if raw.lstrip("-").isdigit() else KEEP_WORKSPACES
    root = state_dir / folder
    if keep < 0 or not root.is_dir():
        return {"removed": 0, "freed_mb": 0}
    live = {_slug(str(current["run"])) for path in root.glob("current-*.json")
            if isinstance(current := _read(path) or {}, dict) and isinstance(current.get("run"), str)}
    now, ttl_s, done = time.time(), lease_ttl().total_seconds(), []
    for run in root.iterdir():
        ws = run / "ws"
        if run.name in live or not ws.is_dir() or ws.is_symlink():
            continue
        try:
            touched = max(path.stat().st_mtime for path in run.iterdir())
        except (OSError, ValueError):
            continue
        if now - touched >= ttl_s:
            done.append((touched, run.name, ws))
    done.sort(reverse=True)
    removed, freed = 0, 0
    for _touched, _name, ws in done[keep:]:
        size = sum(path.stat().st_size for path in ws.rglob("*") if path.is_file() and not path.is_symlink())
        shutil.rmtree(ws, ignore_errors=True)
        if not ws.exists():
            removed, freed = removed + 1, freed + size
    return {"removed": removed, "freed_mb": freed // (1024 * 1024)}


def _currents(state_dir: Path) -> list[dict]:
    """``{run, bundle}`` of every run begun here and not yet ended, one per bundle."""
    return [current for path in sorted((state_dir / "runs").glob("current-*.json")) if (current := _read(path))]


def _current(state_dir: Path, bundle: str | None) -> dict:
    """The run of ``bundle`` (``-b``), else of the only bundle with a run here; ``{}`` for none."""
    if bundle:
        return _read(_pointer(state_dir, bundle)) or {}
    currents = _currents(state_dir)
    if len(currents) > 1:
        raise MaintError("runs of " + ", ".join(sorted(str(c.get("bundle")) for c in currents))
                         + " are active here; pass -b <bundle>", USAGE)
    return currents[0] if currents else {}


def load_run(state_dir: Path, run: str | None = None, bundle: str | None = None) -> dict:
    """The run's record; without ``run`` the current run's. ``bundle`` (``-b``) must match it."""
    if run is None:
        run = _current(state_dir, bundle).get("run")
        if not run:
            raise MaintError("no maintenance run is active here; run: ai-wiki maint begin --run <id>", USAGE)
    state = _read(run_dir(state_dir, run) / "run.json")
    if state is None:
        raise MaintError(f"run {run} has not begun here; run: ai-wiki maint begin --run {run}", USAGE)
    if bundle and bundle != state["bundle"]:
        raise MaintError(f"run {run} maintains bundle {state['bundle']!r}, not {bundle!r}", USAGE)
    return state


def _save_run(state_dir: Path, state: dict) -> None:
    _write(run_dir(state_dir, state["run"]) / "run.json", state)


def _touch_run(state_dir: Path, run: str) -> None:
    """Refresh ``run.json`` mtime so ``ai-wiki update`` and workspace pruning see live activity."""
    path = run_dir(state_dir, run) / "run.json"
    if path.is_file():
        with contextlib.suppress(OSError):
            os.utime(path, None)


def _dep_remaining(state: dict) -> int | None:
    quotas = state.get("quotas")
    dep = quotas.get("deprecations_per_day") if isinstance(quotas, dict) else None
    if isinstance(dep, dict) and isinstance(dep.get("remaining"), int):
        return max(0, dep["remaining"])
    return None


def _validate_duplicate_target(root: Path, reason: str) -> None:
    """Verify ``duplicate_of:<path>`` points to an existing, non-deprecated concept inside ``root``."""
    from aiwiki.cli import workspace
    from aiwiki.engine.document import OKFDocumentError, parse_document
    from aiwiki.runtime import changeset

    if not (root / workspace.META / "workspace.json").is_file():
        return
    target = reason[len("duplicate_of:"):].strip()
    parts = PurePosixPath(target).parts if target else ()
    if not target or not parts or target.startswith("/") or ".." in parts or parts[0] == workspace.META:
        raise MaintError(f"duplicate_of target {target!r} must be a concept path inside the workspace", USAGE)
    path_err = changeset._path_error(target)
    if path_err is not None:
        raise MaintError(f"duplicate_of target {target!r} is not a valid concept path: {path_err['message']}", USAGE)
    ws_root = root.resolve()
    candidate = (ws_root / target).resolve()
    if not candidate.is_relative_to(ws_root) or candidate == ws_root:
        raise MaintError(f"duplicate_of target {target!r} must be a concept path inside the workspace", USAGE)
    resolved_parts = candidate.relative_to(ws_root).parts
    if not resolved_parts or resolved_parts[0] == workspace.META:
        raise MaintError(f"duplicate_of target {target!r} must be a concept path inside the workspace", USAGE)
    if not candidate.is_file():
        raise MaintError(f"duplicate_of target {target!r} does not exist in workspace; verify the concept path or "
                         "curate instead", USAGE)
    try:
        doc = parse_document(candidate.read_text(encoding="utf-8"))
    except (OKFDocumentError, OSError, UnicodeDecodeError):
        return
    if doc.frontmatter.get("status") == "deprecated":
        raise MaintError(f"duplicate_of target {target!r} is deprecated; cite its active replacement or curate "
                         "instead", USAGE)


def _is_stale_attention(item: dict) -> str | None:
    """Return the concept path when ``item`` is a stale attention work item, else None."""
    origin = item.get("origin") or {}
    if origin.get("kind") != "attention":
        return None
    brief = item.get("brief") or ""
    if origin.get("reason") != "stale" and not brief.startswith("Stale since"):
        return None
    path = origin.get("path")
    if isinstance(path, str) and path.strip():
        return path.strip()
    topic = item.get("topic_key") or ""
    return topic[len("attention:"):].strip() if topic.startswith("attention:") else ""


def _stale_item_path(state: dict, item_id: str) -> str | None:
    """Resolve whether ``item_id`` is a stale attention item via ``run.json`` or workspace ``notice.md``."""
    from aiwiki.cli import workspace

    stale_map = state.get("stale_items")
    if isinstance(stale_map, dict) and item_id in stale_map:
        cached = stale_map[item_id]
        return cached if isinstance(cached, str) else ""
    if not isinstance(item_id, str) or not item_id or "/" in item_id or "\\" in item_id or "\0" in item_id:
        return None
    if item_id in (".", ".."):
        return None
    try:
        items_dir = Path(state["workspace"]) / workspace.META / "items"
        if items_dir.is_symlink():
            return None
        items_root = items_dir.resolve()
        item_dir = items_dir / item_id
        if item_dir.is_symlink():
            return None
        notice = item_dir / "notice.md"
        if notice.is_symlink() or not notice.is_file():
            return None
        resolved_notice = notice.resolve()
        if not resolved_notice.is_relative_to(items_root):
            return None
        text = resolved_notice.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return None
    if not _STALE_NOTICE_REASON.search(text):
        return None
    match = _STALE_NOTICE_CONCEPT.search(text)
    return match.group(1).strip() if match else ""


def _strip_stale_identity(note: str, concept_path: str) -> str:
    """Strip concept path, filename, stem (>=6 chars) and item ids so path-templated loops normalize alike."""
    text = note.lower()
    if concept_path:
        text = text.replace(concept_path.lower(), " ")
        pure = PurePosixPath(concept_path)
        if len(pure.name) >= 6:
            text = text.replace(pure.name.lower(), " ")
        if len(pure.stem) >= 6:
            text = text.replace(pure.stem.lower(), " ")
    return _ITEM_ID_RE.sub(" ", text)


def _stale_note_template(note: str, concept_path: str) -> str:
    return re.sub(r"\s+", " ", _strip_stale_identity(note, concept_path)).strip()


def _stale_specific_tokens(note: str, concept_path: str) -> list[str]:
    """Extract unique concept-specific non-boilerplate tokens remaining after stripping path and item id."""
    stripped = _strip_stale_identity(note, concept_path)
    seen: set[str] = set()
    specific: list[str] = []

    def add(tok: str) -> None:
        if tok not in seen:
            seen.add(tok)
            specific.append(tok)

    # Preserve ISO/short dates as single atomic tokens so a bare date alone never counts as >=2 tokens.
    dates: list[str] = []

    def _stash_date(match: re.Match) -> str:
        dates.append(match.group(0))
        return " "

    without_dates = _ISO_DATE_RE.sub(_stash_date, stripped)
    for dt in dates:
        add(dt)
    # Split Latin text on whitespace and punctuation (including :, ., /, _) so 'stale_after:reached' or
    # 'no.newer' cannot evade boilerplate filtering, while long hyphenated source slugs contribute parts.
    for raw in _LATIN_TOKEN_RE.findall(re.sub(r"[_.:/\\]+", " ", without_dates)):
        if len(raw) < 2 or raw in _STALE_BOILERPLATE_WORDS:
            continue
        parts = [part for part in raw.split("-") if part]
        if parts and all(part in _STALE_BOILERPLATE_WORDS for part in parts):
            continue
        if len(parts) >= 3:
            for part in parts:
                if len(part) >= 2 and part not in _STALE_BOILERPLATE_WORDS:
                    add(part)
        else:
            add(raw)
    # Handle CJK clauses: strip generic CJK boilerplate phrases and chunk remaining text into 4-char units
    # so legitimate unpunctuated Chinese explanations are not collapsed into a single token.
    for run in _CJK_RUN_RE.findall(without_dates):
        cleaned = _CJK_BOILERPLATE_RE.sub(" ", run)
        for seg in _CJK_RUN_RE.findall(cleaned):
            for idx in range(0, len(seg), 4):
                chunk = seg[idx:idx + 4]
                if len(chunk) >= 2:
                    add(chunk)
    return specific


def _strip_short_quoted(match: re.Match[str]) -> str:
    """Replace <=60-char quoted snippets with a space while preserving longer spans intact (prevents cross-pairing)."""
    inner = next((g for g in match.groups() if g is not None), "")
    return " " if len(inner) <= 60 else match.group(0)


def _prepare_skip_note(note: str) -> str:
    """Normalize whitespace, unwrap inline code, and strip short quoted snippets when context remains."""
    collapsed = re.sub(r"[ \t\r\f\v]+", " ", note)
    collapsed = re.sub(r"\n+", "\n", collapsed)
    unwrapped = _INLINE_CODE_RE.sub(r"\1", collapsed)
    unquoted = _QUOTED_SPAN_RE.sub(_strip_short_quoted, unwrapped)
    unquoted_norm = re.sub(r"[ \t]+", " ", unquoted).strip()
    stripped = re.sub(r"[\s.,;:!?()（）—–\-，。；：！？、]", "", unquoted_norm)
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", stripped))
    alpha_words = re.findall(r"[A-Za-z]{2,}", unquoted_norm)
    if cjk_count >= 4 or (len(alpha_words) >= 2 and len(stripped) >= 8):
        return unquoted_norm
    return unwrapped.strip()


def _skip_time_excuse_matches(note: object) -> list[str]:
    """Return rule names matched when ``note`` cites lack of time, deadline pressure, or deferral to a later run."""
    if not isinstance(note, str) or not note.strip():
        return []
    prepared = _prepare_skip_note(note)
    return [name for name, pattern in _SKIP_TIME_EXCUSE_PATTERNS if pattern.search(prepared)]


def _validate_skip_no_time_excuse(state: dict, state_dir: Path, item_id: str, note: object) -> None:
    """Refuse ``maint skip`` notes citing lack of time/deadline/later-run deferral (keeps item in_progress).

    ``maint skip`` permanently closes an item (and permanently parks ``audit_unverified``/``audit_held``
    attention items as unverified); agents short on time must use ``maint park --class timeout`` (or
    ``--class context``) or finish via ``maint end`` once <=10m remain.
    """
    matched = _skip_time_excuse_matches(note)
    if not matched:
        return
    rem_s = _remaining_seconds(state.get("deadline"))
    in_tail = rem_s is not None and rem_s <= MAINT_END_MARGIN_S
    bname = state.get("bundle")
    bundle_flag = f"-b {shlex.quote(bname)} " if isinstance(bname, str) and bname else ""
    tail = _state_dir_tail(state_dir)
    park_detail = "deferred near deadline" if in_tail else "deferred for next run"
    park_cmd = (
        f"ai-wiki {bundle_flag}maint park {shlex.quote(item_id)} "
        f"--class timeout --detail {shlex.quote(park_detail)}{tail}"
    )
    end_cmd = f"ai-wiki {bundle_flag}maint end --run {shlex.quote(str(state['run']))}{tail} --format md"
    other_open = [oid for oid in (state.get("open_items") or ()) if isinstance(oid, str) and oid and oid != item_id]
    ws = state.get("workspace")
    if in_tail and other_open and isinstance(ws, str) and ws:
        flags = " ".join(f"--item {shlex.quote(oid)}" for oid in other_open)
        then_cmd = f"ai-wiki {bundle_flag}propose --dir {shlex.quote(ws)} {flags}{tail}"
        tail_note = (
            f" <=10m remain ([WRAP UP]): park {item_id} with `{park_cmd}`, then propose the remaining open "
            f"batch item(s) with `{then_cmd}` before calling `{end_cmd}`."
        )
    elif in_tail:
        then_cmd = end_cmd
        tail_note = f" <=10m remain ([WRAP UP]): park it with `{park_cmd}` and then call `{end_cmd}` directly."
    else:
        then_cmd = None
        tail_note = (
            f" To defer an item when short on time, park it with `{park_cmd}` (or `--class context`), "
            "or wait for the <=10m [WRAP UP] window to call `maint end` directly."
        )
    detail: dict = {
        "code": "skip_time_excuse",
        "item": item_id,
        "matched_rules": matched,
        "in_tail_window": in_tail,
        "next": park_cmd,
        **({"then": then_cmd} if then_cmd else {}),
    }
    raise MaintError(
        f"refusing skip for {item_id}: --note cites time/deadline/later-run deferral ({', '.join(matched)}). "
        "`maint skip` permanently closes this item (for audit_unverified/audit_held attention items, it "
        "permanently parks the page as unverified—it does NOT return to the queue)." + tail_note,
        USAGE,
        detail=detail,
    )


def _validate_stale_skip(state: dict, item_id: str, concept_path: str, note: object) -> str:
    """Guard stale attention skips against shell-loop blind skipping and repeated boilerplate notes.

    Returns the normalized template string so ``resolve()`` records it after the writer accepts the skip.
    """
    target = concept_path or "the concept"
    guidance = (
        "Do not use a for/while shell loop around `maint next` + `maint skip`. "
        f"Open {target} and its cited sources (notice.md), check the workspace and referenced issues/repos "
        "for superseding concepts, retirements, or omitted boundaries, and skip only with a unique --note "
        f"(>={STALE_SKIP_NOTE_MIN} chars) naming the specific source, issue, date, or claim checked."
    )
    text = note.strip() if isinstance(note, str) else ""
    if len(text) < STALE_SKIP_NOTE_MIN:
        raise MaintError(
            f"refusing stale attention skip for {item_id} ({target}): --note must be at least "
            f"{STALE_SKIP_NOTE_MIN} characters (got {len(text)}). {guidance}",
            USAGE,
        )
    template = _stale_note_template(text, concept_path)
    seen = state.get("stale_skip_templates")
    if isinstance(seen, dict) and template:
        prev = seen.get(template)
        if isinstance(prev, str) and prev != item_id:
            raise MaintError(
                f"refusing stale attention skip for {item_id} ({target}): --note duplicates an earlier "
                f"stale skip template in this run ({prev}). {guidance}",
                USAGE,
            )
    if len(_stale_specific_tokens(text, concept_path)) < STALE_SKIP_SPECIFIC_MIN:
        raise MaintError(
            f"refusing stale attention skip for {item_id} ({target}): --note is generic boilerplate "
            f"without concept-specific verification details. {guidance}",
            USAGE,
        )
    return template


def _remaining_seconds(deadline_iso: object) -> int | None:
    """Whole seconds left until ``deadline_iso`` (negative once past); None when missing or invalid."""
    if not isinstance(deadline_iso, str) or not deadline_iso:
        return None
    try:
        target = datetime.fromisoformat(deadline_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if target.tzinfo is None:
        return None
    return int((target - _now()).total_seconds())


def _remaining_minutes(deadline_iso: object) -> int | None:
    rem_s = _remaining_seconds(deadline_iso)
    return None if rem_s is None else max(0, rem_s // 60)


def _has_budget(state: dict) -> bool:
    return (len(state.get("taken") or ()) < state.get("max_items", 0)
            and _iso(_now()) < state.get("deadline", ""))


def _state_dir_tail(state_dir: Path) -> str:
    default_dir = cli._STATE_DIR.expanduser().resolve()
    resolved = state_dir.expanduser().resolve()
    return "" if resolved == default_dir else f" --state-dir {shlex.quote(str(resolved))}"


def _batch_hint_text(state: dict, state_dir: Path, *, open_count: int, ready: int, phase: str,
                     source_id: str | None = None, reuse_source_id: bool = False) -> str | None:
    """Concise, context-compaction-resistant batching cue emitted by maint next, validate, and propose."""
    rem_s = _remaining_seconds(state.get("deadline"))
    if ready <= 0 or not _has_budget(state) or rem_s is None or rem_s <= MAINT_END_MARGIN_S:
        return None
    bundle = state.get("bundle")
    bundle_flag = f"-b {bundle} " if isinstance(bundle, str) and bundle else ""
    tail = _state_dir_tail(state_dir)
    cmd = f"ai-wiki {bundle_flag}maint next --batch{tail} --json"
    eff_min = _effective_min_batch(state, open_count=open_count)
    high_backlog = _batch_guard_enforced(state, ready=ready) and eff_min > open_count
    if phase == "next":
        if open_count < BATCH_TARGET_MIN:
            guard_note = f", min={eff_min}" if high_backlog else ""
            sid_part = f"reuse source-id `{source_id}`" if (source_id and reuse_source_id) else "share batch source-id"
            return (f"Batch {open_count}/{BATCH_TARGET_MIN}..{BATCH_TARGET_MAX} (ready={ready}{guard_note}): "
                    f"run `{cmd}` before proposing; {sid_part}.")
        if open_count < BATCH_TARGET_MAX:
            sid_part = f" (`{source_id}`)" if (source_id and reuse_source_id) else ""
            return (f"Batch {open_count}/{BATCH_TARGET_MIN}..{BATCH_TARGET_MAX} (ready={ready}): "
                    f"propose now or run `{cmd}` with the same batch evidence id{sid_part}; "
                    "verify every touched title & description.")
        return (f"Batch full ({open_count}/{BATCH_TARGET_MAX}, ready={ready}): "
                "validate and propose now (verify every touched title & description) before claiming more.")
    if phase == "validate":
        if open_count < BATCH_TARGET_MIN:
            guard_note = f"; propose requires >={eff_min} items under high backlog" if high_backlog else ""
            sid_note = (f"reuse source-id `{source_id}`" if (source_id and reuse_source_id)
                        else f"use shared batch source-id `{source_id}`" if source_id
                        else "reuse the same batch evidence id")
            return (f"Batch {open_count}/{BATCH_TARGET_MIN}..{BATCH_TARGET_MAX} (ready={ready}, ~65s/commit fixed "
                    f"cost{guard_note}): before proposing, claim the next item with `{cmd}` and {sid_note}.")
        return None
    if phase == "propose":
        if open_count == 1:
            return (f"Committed 1-item changeset (ready={ready}, ~65s/commit fixed cost): batch "
                    f"{BATCH_TARGET_MIN}-{BATCH_TARGET_MAX} items next time via `{cmd}` with one shared batch "
                    "evidence id.")
        return None
    return None


def _suggested_batch_source_id(state: dict) -> str:
    """Run-unique shared batch evidence id (``batch-YYYY-MM-DD-<run4>-<seq>``) that never collides across runs."""
    run = str(state.get("run") or "run")
    tag = hashlib.sha256(run.encode("utf-8")).hexdigest()[:4]
    raw_seq = state.get("batch_seq")
    seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 1 else 1
    return f"batch-{_now().strftime('%Y-%m-%d')}-{tag}-{seq:02d}"


def _active_workspace_source_id(root: Path) -> str | None:
    """Single ``evidence:packet`` source id already cited by modified/new concepts in ``root``, else None."""
    from aiwiki.cli import workspace

    try:
        ws_state = workspace.load(root)
        changed, _local = workspace.changes(root, ws_state)
    except (workspace.WorkspaceError, OSError, ValueError):
        return None
    if not changed:
        return None
    files: list[dict] = []
    for rel, change in changed.items():
        if change == "deleted":
            continue
        try:
            content = (root / rel).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        files.append({"path": rel, "op": "put", "content": content})
    if not files:
        return None
    cited = workspace._cited(files)
    return cited[0] if len(cited) == 1 else None


def _effective_min_batch(state: dict, *, open_count: int) -> int:
    """Target batch floor clamped by remaining run budget so final items never stall."""
    max_items = state.get("max_items")
    taken_raw = state.get("taken")
    taken = len(taken_raw) if isinstance(taken_raw, list) else 0
    if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items <= 0:
        return 1
    rem_budget = max(0, max_items - taken)
    return min(BATCH_TARGET_MIN, open_count + rem_budget)


def _batch_age_seconds(opened_iso: object) -> float | None:
    """Seconds elapsed since ``opened_iso`` (UTC ISO-8601); None when missing or invalid."""
    if not isinstance(opened_iso, str) or not opened_iso:
        return None
    try:
        opened = datetime.fromisoformat(opened_iso.replace("Z", "+00:00"))
    except ValueError:
        return None
    if opened.tzinfo is None:
        return None
    return (_now() - opened).total_seconds()


def _batch_guard_enforced(state: dict, *, ready: int | None = None) -> bool:
    """True when high-backlog batch enforcement is active (ready >= 100 and no run-level escape applies)."""
    eff_ready = ready if isinstance(ready, int) and not isinstance(ready, bool) else state.get("last_ready")
    if not isinstance(eff_ready, int) or isinstance(eff_ready, bool) or eff_ready < BATCH_ENFORCE_READY:
        return False
    if state.get("stopped") in STOPPED_TERMINAL:
        return False
    fault = state.get("active_fault")
    if isinstance(fault, dict) and fault.get("kind") in FAULT_KINDS:
        return False
    rem_s = _remaining_seconds(state.get("deadline"))
    if rem_s is None or rem_s <= MAINT_END_MARGIN_S:
        return False
    if state.get("batch_parked"):
        return False
    age_s = _batch_age_seconds(state.get("batch_opened_at"))
    return not (age_s is not None and age_s >= BATCH_ENFORCE_MAX_AGE_S)


def _has_prior_failed_propose(state_dir: Path, run: str, items: list[str], *,
                              run_folder: Path | None = None) -> bool:
    """True when any item in ``items`` already had a sent non-OK ``propose`` record in this run."""
    item_set = set(items)
    if not item_set:
        return False
    paths: list[Path] = [run_dir(state_dir, run) / "proposals.jsonl"]
    if run_folder is not None:
        alt = run_folder / "proposals.jsonl"
        if alt != paths[0]:
            paths.append(alt)
    for path in paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(row, dict) or row.get("exit") == OK or row.get("sent") is False:
                continue
            row_items = row.get("items")
            if isinstance(row_items, list) and any(item_id in item_set for item_id in row_items):
                return True
    return False


def check_propose_batch_guard(root: Path, bundle: str | None, request: dict, evidence, *,
                              state_dir: Path | None = None, local_status: str | None = None) -> dict | None:
    """Deterministically refuse under-sized ``propose`` calls under high backlog before hitting the writer.

    Returns ``None`` (allow) whenever outside an active run, local validation is not ``would_apply``,
    ``last_ready < BATCH_ENFORCE_READY``, budget/deadline/queue/fault/size/deprecation/evidence-size/
    conflict/park/age/retry escape conditions apply, or ``len(work_items)`` meets the effective floor.
    """
    from aiwiki.cli import workspace

    if local_status != "would_apply":
        return None
    items = request.get("work_items") or []
    if not isinstance(items, list) or not items or request.get("close_items", True) is False:
        return None
    found = _run_for_workspace(root, bundle, state_dir)
    if found is None:
        return None
    state, resolved_dir = found
    if "collect" not in state or state.get("stopped") in STOPPED_TERMINAL:
        return None
    fault = state.get("active_fault")
    if isinstance(fault, dict) and fault.get("kind") in FAULT_KINDS:
        return None
    ready = state.get("last_ready")
    if not isinstance(ready, int) or isinstance(ready, bool) or ready < BATCH_ENFORCE_READY:
        return None
    max_items = state.get("max_items")
    taken_raw = state.get("taken")
    taken = len(taken_raw) if isinstance(taken_raw, list) else 0
    if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items <= 0:
        return None
    rem_budget = max(0, max_items - taken)
    if rem_budget <= 0:
        return None
    rem_s = _remaining_seconds(state.get("deadline"))
    if rem_s is None or rem_s <= MAINT_END_MARGIN_S:
        return None
    eff_min = min(BATCH_TARGET_MIN, len(items) + rem_budget)
    if len(items) >= eff_min:
        return None
    files = request.get("files") or ()
    if len(files) >= BATCH_MAX_FILES:
        return None
    dep_ops = sum(1 for entry in files if isinstance(entry, dict) and entry.get("op") == "deprecate")
    dep_rem = _dep_remaining(state)
    if dep_ops >= BATCH_MAX_DEPRECATIONS or (dep_ops > 0 and dep_rem is not None and dep_ops >= dep_rem):
        return None
    ev_bytes = sum(len(file.data) for file in evidence)
    if ev_bytes >= BATCH_ENFORCE_MAX_EVIDENCE_BYTES:
        return None
    if workspace.conflicts(root):
        return None
    if state.get("batch_parked"):
        return None
    age_s = _batch_age_seconds(state.get("batch_opened_at"))
    if age_s is not None and age_s >= BATCH_ENFORCE_MAX_AGE_S:
        return None
    run_id = state.get("run")
    resolved_root = root.resolve()
    direct_folder = resolved_root.parent if (resolved_root.parent / "run.json").is_file() else None
    if isinstance(run_id, str) and run_id and _has_prior_failed_propose(
        resolved_dir, run_id, items, run_folder=direct_folder
    ):
        return None

    active_sid = ((request.get("evidence") or {}).get("id")
                  or _active_workspace_source_id(root)
                  or _suggested_batch_source_id(state))
    bundle_name = state.get("bundle")
    bundle_flag = f"-b {bundle_name} " if isinstance(bundle_name, str) and bundle_name else ""
    tail = _state_dir_tail(resolved_dir)
    next_cmd = f"ai-wiki {bundle_flag}maint next --batch{tail} --json"
    open_items = [item_id for item_id in (state.get("open_items") or ()) if isinstance(item_id, str) and item_id]
    unlisted_open = [item_id for item_id in open_items if item_id not in set(items)]
    rem_min = max(0, rem_s // 60)
    l_hint = _loop_hint_text(state, ready=ready, open_count=len(open_items) or len(items))
    item_flags = " ".join(f"--item {item_id}" for item_id in items)
    if unlisted_open:
        extra = ", ".join(unlisted_open)
        all_flags = " ".join(f"--item {item_id}" for item_id in open_items)
        hint = (f"Finish/include already-open batch item(s) ({extra}) or claim more with `{next_cmd}`, "
                f"reusing source-id `{active_sid}`, then propose with `{all_flags}`.")
        error = (
            f"refusing {len(items)}-item propose under high backlog (ready={ready} >= {BATCH_ENFORCE_READY}, "
            f"need >={eff_min} items in batch): already holding open item(s) {extra}; pass all open `--item` "
            f"flags (`{all_flags}`) or claim more with `{next_cmd}` (reuse source-id `{active_sid}`)"
        )
    else:
        hint = (f"Run `{next_cmd}` to claim another item (keep current edits, reuse source-id `{active_sid}`), "
                f"then propose `{item_flags} --item <next> ...` once >= {eff_min} items are ready.")
        error = (
            f"refusing {len(items)}-item propose under high backlog (ready={ready} >= {BATCH_ENFORCE_READY}, "
            f"need >={eff_min} items in batch; ~65s fixed commit cost): run `{next_cmd}` and reuse "
            f"source-id `{active_sid}`"
        )
    detail = {
        "code": "batch_required",
        "batch_size": len(items),
        "min_batch": eff_min,
        "ready": ready,
        "threshold_ready": BATCH_ENFORCE_READY,
        "items": list(items),
        "open_items": open_items,
        "active_source_id": active_sid,
        "next": next_cmd,
        "remaining_min": rem_min,
        "remaining_budget": rem_budget,
    }
    return {
        "status": "batch_required",
        "error": error,
        "hint": hint,
        "detail": detail,
        "remaining_min": rem_min,
        **({"loop_hint": l_hint} if l_hint else {}),
    }


def emit_batch_refusal(message: str | None, *, as_json: bool) -> None:
    """Mirror a ``batch_required`` refusal to stderr whenever stdout and stderr are distinct."""
    del as_json  # distinct streams never collide with stdout JSON; same stream already shows stdout payload
    if not message or _same_stream(sys.stdout, sys.stderr):
        return
    print(message, file=sys.stderr)


def _run_for_workspace(root: Path, bundle: str | None, state_dir: Path | None) -> tuple[dict, Path] | None:
    """Locate the currently active run record and state_dir for ``root`` without network calls."""
    resolved_root = root.resolve()
    direct = _read(resolved_root.parent / "run.json")
    if isinstance(direct, dict):
        ws, run_id, run_bundle = direct.get("workspace"), direct.get("run"), direct.get("bundle")
        if (isinstance(ws, str) and isinstance(run_id, str) and run_id
                and isinstance(run_bundle, str) and run_bundle
                and Path(ws).resolve() == resolved_root
                and (not bundle or run_bundle == bundle)):
            inferred = (resolved_root.parent.parent.parent
                        if resolved_root.parent.parent.name == "runs"
                        else (state_dir or cli._STATE_DIR.expanduser()))
            cur = _read(_pointer(inferred, run_bundle))
            if isinstance(cur, dict) and cur.get("run") == run_id:
                return direct, inferred
    eff_state_dir = state_dir or cli._STATE_DIR.expanduser()
    try:
        current = _current(eff_state_dir, bundle)
    except MaintError:
        return None
    run = current.get("run")
    if not isinstance(run, str) or not run:
        return None
    state = _read(run_dir(eff_state_dir, run) / "run.json")
    if not isinstance(state, dict):
        return None
    ws = state.get("workspace")
    if not isinstance(ws, str) or Path(ws).resolve() != resolved_root:
        return None
    if bundle and state.get("bundle") != bundle:
        return None
    return state, eff_state_dir


def batch_hint(root: Path, bundle: str | None, *, items: list[str], phase: str,
               state_dir: Path | None = None, changed_files: int = 0, deprecations: int = 0,
               source_id: str | None = None) -> str | None:
    """Compute a batching hint for ``validate`` or ``propose`` from the local ``run.json``."""
    if phase == "validate" and (changed_files >= BATCH_MAX_FILES or deprecations >= BATCH_MAX_DEPRECATIONS):
        return None
    found = _run_for_workspace(root, bundle, state_dir)
    if found is None:
        return None
    state, resolved_state_dir = found
    ready = state.get("last_ready")
    if not isinstance(ready, int) or ready <= 0:
        return None
    if phase == "validate":
        if state.get("batch_parked") or state.get("stopped") in STOPPED_TERMINAL:
            return None
        fault = state.get("active_fault")
        if isinstance(fault, dict) and fault.get("kind") in FAULT_KINDS:
            return None
        rem_s = _remaining_seconds(state.get("deadline"))
        if rem_s is None or rem_s <= MAINT_END_MARGIN_S:
            return None
        age_s = _batch_age_seconds(state.get("batch_opened_at"))
        if age_s is not None and age_s >= BATCH_ENFORCE_MAX_AGE_S:
            return None
        dep_rem = _dep_remaining(state)
        if deprecations > 0 and dep_rem is not None and deprecations >= dep_rem:
            return None
    active_sid = source_id if phase == "validate" else None
    if phase == "validate" and not active_sid:
        active_sid = _active_workspace_source_id(root)
    return _batch_hint_text(state, resolved_state_dir, open_count=len(items), ready=ready, phase=phase,
                            source_id=active_sid, reuse_source_id=bool(active_sid))


def run_remaining_min(root: Path, bundle: str | None, *, state_dir: Path | None = None) -> int | None:
    """Remaining minutes until the active run's deadline for ``root``, without network calls."""
    found = _run_for_workspace(root, bundle, state_dir)
    if found is None:
        return None
    return _remaining_minutes(found[0].get("deadline"))


def _tail_parked_items(state: dict) -> list[str]:
    raw = state.get("tail_parked_items")
    if not isinstance(raw, list):
        return []
    return [item_id for item_id in raw if isinstance(item_id, str) and item_id]


def _loop_hint_text(state: dict, *, ready: int | None = None, open_count: int | None = None) -> str | None:
    """Concise, context-compaction-resistant anti-text-drop guard (and <=10m wrap-up cue)."""
    if "collect" not in state or state.get("stopped") in STOPPED_TERMINAL:
        return None
    fault = state.get("active_fault")
    if isinstance(fault, dict) and fault.get("kind") in FAULT_KINDS:
        return None
    max_items = state.get("max_items")
    if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items <= 0:
        return None
    rem_s = _remaining_seconds(state.get("deadline"))
    if rem_s is None:
        return None
    taken = len(state.get("taken") or ())
    eff_open = open_count if open_count is not None else len(state.get("open_items") or ())
    rem_min = max(0, rem_s // 60)
    if rem_s <= MAINT_END_MARGIN_S:
        if eff_open > 0:
            return (
                f"[WRAP UP] <=10m left ({rem_min}m, {taken}/{max_items} taken): "
                "finish/propose or park current item (never maint skip for lack of time), "
                "then call maint end directly; "
                "NEVER emit text without a tool call or loop maint park+next."
            )
        return (
            f"[WRAP UP] <=10m left ({rem_min}m, {taken}/{max_items} taken): "
            "call maint end directly now (no exit 10/11 needed); "
            "NEVER emit text without a tool call or loop maint park+next."
        )
    eff_ready = ready if isinstance(ready, int) and not isinstance(ready, bool) else state.get("last_ready")
    has_ready = isinstance(eff_ready, int) and not isinstance(eff_ready, bool) and eff_ready > 0
    if eff_open <= 0 and (taken >= max_items or not has_ready):
        return None
    ready_part = f", ready={eff_ready}" if isinstance(eff_ready, int) and not isinstance(eff_ready, bool) else ""
    return (
        f"[KEEP LOOPING] status=running ({rem_min}m left, {taken}/{max_items} taken{ready_part}): "
        "NEVER emit text without a tool call (locks Auditor 6h); "
        "call next tool; maint end at exit 10/11 or [WRAP UP] (<=10m left)."
    )


def loop_hint(root: Path, bundle: str | None, *, state_dir: Path | None = None) -> str | None:
    """Compute the active run's anti-text-drop ``loop_hint`` for ``validate`` or ``propose`` locally."""
    found = _run_for_workspace(root, bundle, state_dir)
    if found is None:
        return None
    return _loop_hint_text(found[0])


def _same_stream(a, b) -> bool:
    """True when two Python streams share the same underlying OS file/pipe (e.g. shell ``2>&1``)."""
    if a is b:
        return True
    try:
        fa, fb = a.fileno(), b.fileno()
    except (AttributeError, OSError, ValueError):
        return False
    if fa == fb:
        return True
    try:
        sa, sb = os.fstat(fa), os.fstat(fb)
    except OSError:
        return False
    return sa.st_ino != 0 and (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def emit_loop_hint(hint: str | None, *, as_json: bool, in_stdout: bool) -> None:
    """Mirror ``loop_hint`` to stderr whenever safe: survives stdout pipes/captures (``| python3``,
    ``out=$(...)``, ``> file``) while never corrupting ``--json 2>&1`` or duplicating TOON stdout."""
    if not hint:
        return
    same = _same_stream(sys.stdout, sys.stderr)
    if same and (as_json or in_stdout):
        return
    if same:
        with contextlib.suppress(OSError):
            sys.stdout.flush()
    print(hint, file=sys.stderr)


def _detect_previous_unended(state_dir: Path, bundle: str, run: str) -> dict | None:
    """Record read-only telemetry when ``current-<bundle>.json`` still names a different prior run
    that never finished ``maint end`` (e.g. a post-compaction plain-text drop or crash)."""
    prev = _read(_pointer(state_dir, bundle))
    if not isinstance(prev, dict):
        return None
    prev_run = prev.get("run")
    if not isinstance(prev_run, str) or not prev_run or prev_run == run:
        return None
    prev_dir = run_dir(state_dir, prev_run)
    prev_state = _read(prev_dir / "run.json")
    info: dict[str, object] = {"run": prev_run, "has_report": (prev_dir / "report.json").is_file()}
    if isinstance(prev_state, dict):
        raw_taken = prev_state.get("taken")
        info.update(
            started_at=prev_state.get("started_at"),
            taken=len(raw_taken) if isinstance(raw_taken, list) else None,
            max_items=prev_state.get("max_items"),
            deadline=prev_state.get("deadline"),
            stopped=prev_state.get("stopped"),
            had_fault=bool(prev_state.get("active_fault")),
        )
    return info


def _set_fault(state: dict, *, kind: str, verb: str, code: int, status: int | None, error: str) -> None:
    state["active_fault"] = {
        "kind": kind,
        "verb": verb,
        "code": code,
        "status": status,
        "error": error[:300],
        "at": _iso(_now()),
    }


def _clear_transient_fault(state: dict) -> bool:
    """Drop a recovered service/auth fault while preserving a run-terminal quota_exhausted fault."""
    fault = state.get("active_fault")
    if isinstance(fault, dict) and fault.get("kind") in TRANSIENT_FAULT_KINDS:
        state.pop("active_fault", None)
        return True
    return False


def _fault_text(result: dict, fallback: str) -> str:
    for key in ("error", "detail"):
        val = result.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:300]
    for err in result.get("errors") or ():
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"].strip():
            return err["message"].strip()[:300]
    return fallback


def _fault_kind_for(code: int, status: object) -> str | None:
    """Map an exit code + HTTP status to an unrecoverable fault kind, excluding 4xx client errors."""
    if code == PREFLIGHT:
        return "auth_failed"
    is_5xx = isinstance(status, int) and not isinstance(status, bool) and status >= 500
    if code == FAILED and (status is None or is_5xx):
        return "service_error"
    return None


def _record_cli_fault(state_dir: Path, bundle: str | None, *, verb: str, code: int, status: int | None,
                      error: str) -> None:
    """Persist an unrecovered loop-verb service/auth failure into the active run's ``run.json``."""
    kind = _fault_kind_for(code, status)
    if kind is None:
        return
    with contextlib.suppress(Exception):
        current = _current(state_dir, bundle)
        run = current.get("run")
        if not isinstance(run, str) or not run:
            return
        state = _read(run_dir(state_dir, run) / "run.json")
        if state is None or "collect" not in state:
            return
        _set_fault(state, kind=kind, verb=verb, code=code, status=status, error=error)
        _save_run(state_dir, state)


def record_propose_exception(state_dir: Path, request: dict, exc: Exception, *,
                             root: Path | None = None, bundle: str | None = None) -> None:
    """Persist a pre-response ``propose`` service/auth exception so ``maint end`` stays unblocked."""
    from aiwiki.cli import workspace

    code = FAILED if isinstance(exc, OSError) else getattr(exc, "code", FAILED)
    status = None if isinstance(exc, OSError) else getattr(exc, "status", None)
    kind = _fault_kind_for(PREFLIGHT if code == workspace.PREFLIGHT else code, status)
    if kind is None:
        return
    with contextlib.suppress(Exception):
        resolved_dir, run = state_dir, request.get("run")
        current = next((c for c in _currents(state_dir) if c.get("run") and c["run"] == run), None)
        if current is None and root is not None:
            found = _run_for_workspace(root, bundle, state_dir)
            if found is not None and (not run or found[0].get("run") == run):
                resolved_dir, run = found[1], found[0].get("run")
        elif current is not None:
            run = current["run"]
        else:
            return
        if not isinstance(run, str) or not run:
            return
        state = _read(run_dir(resolved_dir, run) / "run.json")
        if state is None or "collect" not in state:
            return
        _set_fault(state, kind=kind, verb="propose", code=code, status=status, error=str(exc))
        _save_run(resolved_dir, state)


def record(state_dir: Path, request: dict, code: int, result: dict, *,
           root: Path | None = None, bundle: str | None = None) -> None:
    """Note what ``propose`` sent during a current run, for its report; outside a run, nothing."""
    from aiwiki.cli import workspace

    resolved_dir = state_dir
    current = next((c for c in _currents(state_dir) if c.get("run") and c["run"] == request.get("run")), None)
    if current is None and root is not None:
        found = _run_for_workspace(root, bundle, state_dir)
        if found is not None and (not request.get("run") or found[0].get("run") == request.get("run")):
            resolved_dir = found[1]
            current = {"run": found[0]["run"], "bundle": found[0].get("bundle")}
    if current is None:
        return
    row = {"at": _iso(_now()), "items": request.get("work_items") or [], "exit": code, "job": result.get("id"),
           "status": result.get("status"), "http_status": result.get("http_status"),
           # A local rejection (never sent) is the gate's own verdict: no job id, a validation block.
           "sent": bool(result.get("id")) or "validation" not in result,
           "errors": sorted({error["code"] for error in result.get("errors") or []
                             if isinstance(error, dict) and isinstance(error.get("code"), str)})}
    path = run_dir(resolved_dir, current["run"]) / "proposals.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(json.dumps(row, ensure_ascii=False) + "\n")
    state = _read(run_dir(resolved_dir, current["run"]) / "run.json")
    if state is None:
        return
    dirty = False
    committed = code == OK or (code == workspace.CONFLICT and result.get("status") == "done")
    if committed:
        if state.pop("active_fault", None) is not None:
            dirty = True
        if state.pop("tail_parked_items", None) is not None:
            dirty = True
        if isinstance(result.get("closed_items"), list):
            closed = set(result["closed_items"])
        elif request.get("close_items", True) is False:
            closed = set()
        else:
            closed = set(request.get("work_items") or [])
        if closed and isinstance(state.get("open_items"), list):
            remaining_open = [item_id for item_id in state["open_items"] if item_id not in closed]
            if remaining_open != state["open_items"]:
                state["open_items"] = remaining_open
                dirty = True
            if not remaining_open:
                if state.pop("batch_opened_at", None) is not None:
                    dirty = True
                if state.pop("batch_parked", None) is not None:
                    dirty = True
        if not result.get("deduplicated"):
            raw_seq = state.get("batch_seq")
            seq = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) and raw_seq >= 1 else 1
            state["batch_seq"] = seq + 1
            dirty = True
        if closed and isinstance(state.get("stale_items"), dict):
            stale_before = len(state["stale_items"])
            for item_id in closed:
                state["stale_items"].pop(item_id, None)
            if len(state["stale_items"]) != stale_before:
                dirty = True
        dep_count = sum(1 for entry in request.get("files") or []
                        if isinstance(entry, dict) and entry.get("op") == "deprecate")
        dep = (state.get("quotas") or {}).get("deprecations_per_day") if isinstance(state.get("quotas"), dict) else None
        if dep_count and not result.get("deduplicated") and isinstance(dep, dict) and isinstance(dep.get("limit"), int):
            dep["used"] = int(dep.get("used") or 0) + dep_count
            dep["remaining"] = max(0, dep["limit"] - dep["used"])
            dirty = True
    elif code == workspace.TRANSIENT:
        parked = set(request.get("work_items") or [])
        if parked and isinstance(state.get("open_items"), list):
            remaining_open = [item_id for item_id in state["open_items"] if item_id not in parked]
            if remaining_open != state["open_items"]:
                state["open_items"] = remaining_open
                dirty = True
            if not remaining_open:
                if state.pop("batch_opened_at", None) is not None:
                    dirty = True
                if state.pop("batch_parked", None) is not None:
                    dirty = True
    elif result.get("quota_scope") == "deprecations_per_day":
        dep = (state.get("quotas") or {}).get("deprecations_per_day") if isinstance(state.get("quotas"), dict) else None
        if isinstance(dep, dict):
            dep["remaining"] = 0
            if isinstance(dep.get("limit"), int):
                dep["used"] = max(int(dep.get("used") or 0), dep["limit"])
            dirty = True
    elif code == workspace.RATE_LIMITED:
        _set_fault(state, kind="quota_exhausted", verb="propose", code=code,
                   status=result.get("http_status") or 429, error=_fault_text(result, "propose rate limited"))
        dirty = True
    elif (kind := _fault_kind_for(PREFLIGHT if code == workspace.PREFLIGHT else code,
                                  result.get("http_status"))) is not None:
        fallback = "propose authentication failed" if kind == "auth_failed" else "propose failed"
        _set_fault(state, kind=kind, verb="propose", code=code,
                   status=result.get("http_status"), error=_fault_text(result, fallback))
        dirty = True
    if dirty:
        _save_run(resolved_dir, state)


def _proposals(state_dir: Path, run: str) -> list[dict]:
    path = run_dir(state_dir, run) / "proposals.jsonl"
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else ():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue  # a line cut short by a crash
    return rows


def _config(path: Path) -> dict:
    if not path.is_file():
        return {}
    value = _read(path)
    if value is None:
        raise MaintError(f"{path} is not a JSON object", USAGE)
    return value


def _resolve_config(config: Path | None, state: dict | None = None) -> Path:
    """Explicit ``--config``, else the active run's saved ``config``, else ``CONFIG``."""
    if config is not None:
        return config.expanduser().resolve()
    saved = state.get("config") if isinstance(state, dict) else None
    if isinstance(saved, str) and saved.strip():
        return Path(saved).expanduser().resolve()
    return CONFIG.expanduser().resolve()


def _config_hint(path: Path) -> str:
    """Name the actual config file read and whether it exists, so agents do not misdiagnose a default fallback."""
    if path.is_file():
        return f"config {path} exists"
    return f"config {path} not found; pass --config <path>"


# --- collection ----------------------------------------------------------------------------------


def _collect_repos(bundle: str, run: str | None, work: Path, cache: Path, config: object,
                   config_path: Path | None = None) -> dict:
    from aiwiki.maint import collect_issues, collect_repos, planner

    if not isinstance(config, dict) or not config.get("root"):
        hint = f" ({_config_hint(config_path)})" if config_path is not None else ""
        raise MaintError(f"repos: set repos.root in the maint config{hint}")
    record_ = _cursor(bundle, "repos")
    previous = (record_ or {}).get("value") or None
    prefixes = tuple(config.get("priority_prefixes") or planner.TOPIC_PREFIXES)
    work.mkdir(parents=True, exist_ok=True)
    argv = ["--root", str(Path(config["root"]).expanduser()), "--cache-dir", str(cache / "repos"),
            "--output", str(work / "scan.json"), "--quiet", "--git-timeout", str(config.get("git_timeout", 120))]
    if previous:
        _write(work / "checkpoint.json", collect_repos.checkpoint_from_cursor(previous))
        argv += ["--checkpoint-json", str(work / "checkpoint.json")]
    if config.get("registry") == "multica":
        argv += ["--registered-json", str(collect_issues.repo_registry(work / "registry.json"))]
    elif config.get("registered_json"):
        argv += ["--registered-json", str(Path(config["registered_json"]).expanduser())]
    for url in config.get("required_remotes") or ():
        argv += ["--required-remote", url]
    for url, branch in (config.get("branch_overrides") or {}).items():
        argv += ["--branch-override", f"{url}={branch}"]
    for prefix in prefixes:
        argv += ["--priority-prefix", prefix]
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stderr(stderr):
            code = collect_repos.main(argv)
    except SystemExit as exc:  # the scanner's usage errors
        code = exc.code
    if code not in (collect_repos.EXIT_OK, collect_repos.EXIT_PARTIAL):
        detail = stderr.getvalue().strip().splitlines()
        raise MaintError(f"repos: the scanner exited {code}: {detail[-1] if detail else ''}".strip())
    report = json.loads((work / "scan.json").read_text(encoding="utf-8"))
    collected = collect_repos.collect(report, previous=previous, exclude_remotes=config.get("exclude_remotes") or (),
                                      prefixes=prefixes)
    items = planner.plan(collected["candidates"])
    enqueued = _enqueue(bundle, run, items)  # the evidence is frozen before the cursor moves
    after = _move(bundle, run, "repos", record_, collected["cursor"])
    counts = report["counts"]
    failures = [{"remote": row.get("remote_url"), "error": row.get("error")}
                for row in report["repos"] if row.get("state") == "failed"] + [
        {"remote": warning.get("remote_url"), "error": collect_repos.UNLISTED_ERROR}
        for warning in report["warnings"] if warning.get("type") == "checkpoint_repo_unlisted"] + [
        {"remote": row["remote_url"], "error": row["error"]} for row in collected["failed"]]
    return {"status": "partial" if code == collect_repos.EXIT_PARTIAL or failures else "ok",
            **{key: counts.get(key, 0) for key in ("scanned", "changed", "new", "rebaselined", "unchanged")},
            "failed": len(failures), "failures": failures, "noise": collected["counts"]["noise"],
            "candidates": len(items), **enqueued, "cursor": after["updated_at"]}


def _collect_issues(bundle: str, run: str | None, work: Path, _cache: Path, config: object,
                    config_path: Path | None = None) -> dict:
    from aiwiki.maint import collect_issues, planner

    if not isinstance(config, dict) or not config.get("autopilot"):
        hint = f" ({_config_hint(config_path)})" if config_path is not None else ""
        raise MaintError(f"issues: set issues.autopilot in the maint config{hint}")
    record_ = _cursor(bundle, "issues")
    cursor = (record_ or {}).get("value") or config.get("since")
    if not cursor:
        raise MaintError("issues: no issues cursor yet; run ai-wiki maint import-v4, or set issues.since")
    cache_dir = work / _iso(_now()).replace(":", "")  # a fresh cache per listing
    result = collect_issues.collect(
        cursor, autopilot=config["autopilot"], cache_dir=cache_dir, exclude_agents=config.get("exclude_agents") or (),
        current_issue=run, exclude_issues=config.get("exclude_issues") or (),
        exclude_parent_issues=config.get("exclude_parent_issues") or (),
        settle_seconds=int(config.get("settle_seconds", 120)))
    if result["status"] != "ok":
        return {"status": result["status"], "error": result["error"]}
    items = planner.plan(result["candidates"])
    enqueued = _enqueue(bundle, run, items)
    after = _move(bundle, run, "issues", record_, result["next_cursor"])
    return {"status": "ok", **{key: result["counts"].get(key, 0) for key in ("listed", "changed", "deferred")},
            "candidates": len(items), **enqueued, "cursor": after["updated_at"]}


def collect(bundle: str, *, run: str | None, work: Path, state_dir: Path, config: dict,
            only: tuple[str, ...], config_path: Path | None = None) -> dict:
    """Each requested collector's result. A collector that fails leaves its cursor where it was.

    A collector the network failed (the writer unreachable, a timeout) runs once more after
    ``COLLECT_RETRY_S``: a day's issues hang on one GET, and the cursor CAS makes a rerun safe."""
    results = {}
    for name in COLLECTORS:
        if name not in only:
            continue
        collector = _collect_repos if name == "repos" else _collect_issues
        for attempt in (1, 2):
            try:
                results[name] = collector(bundle, run, work / name, state_dir / "cache", config.get(name),
                                          config_path=config_path)
            except (MaintError, OSError, ValueError, KeyError) as exc:
                results[name] = {"status": "failed", "error": str(exc)[:500]}
                if attempt == 1 and _network(exc):
                    time.sleep(COLLECT_RETRY_S)
                    continue
            break
    if INBOX in only:
        try:
            members = _call("GET", "/maint/items", bundle=bundle, params={"status": "ready", "origin": "member",
                                                                         "limit": 1})[1]
            results[INBOX] = {"status": "ok", "ready": members.get("total", 0)}
        except MaintError as exc:
            results[INBOX] = {"status": "failed", "error": str(exc)[:500]}
    return results


SUMMED = ("changed", "new", "rebaselined", "deferred", "candidates", "created", "merged", "duplicate")


def _merged(earlier: dict, latest: dict) -> dict:
    """A run's collection over repeated begins: each collector's latest outcome, with what the
    collections found and enqueued summed."""
    merged = dict(earlier)
    for name, result in latest.items():
        before = earlier.get(name) or {}
        merged[name] = {**result, **{key: result.get(key, 0) + before.get(key, 0) for key in SUMMED
                                     if isinstance(result.get(key, 0), int) and isinstance(before.get(key, 0), int)
                                     and (key in result or key in before)}}
    return merged


def _collect_code(results: dict) -> int:
    return OK if all(result.get("status") == "ok" for result in results.values()) else PARTIAL


# --- begin ---------------------------------------------------------------------------------------


def _audits(bundle: str) -> dict:
    """Phase 1–3: resubmit the Codex audits of done ingests still unaudited after an hour.

    As in P0 ``maintain``, a capacity failure never counts and a non-retryable one (auth,
    disk, input) needs a human at once. A parent gets AUDIT_ATTEMPTS counted failures, plus
    one more on each writer build none of them ran on (a fix may be deployed); past that it
    needs a human.
    """
    from aiwiki.runtime.failure import classify

    who = _call("GET", "/whoami", bundle=bundle)[1]
    modes = who.get("modes") or {}
    mode = "llm_off" if modes.get("llm") == "off" else modes.get("audit")  # a writer without Codex audits nothing
    if mode != "codex":
        return {"mode": mode, "resubmitted": [], "needs_human": []}
    build = (who.get("service") or {}).get("build")
    pending = _call("GET", "/jobs/pending-audit", bundle=bundle, params={"older_than_hours": 1, "limit": 100})[1]
    resubmitted, needs_human, refused = [], [], []
    for job in pending.get("jobs") or []:
        failed = job.get("failed_audit_attempts") or []  # oldest first
        counted = [attempt for attempt in failed if classify(attempt)["class"] != "capacity"]
        builds = {(attempt.get("service") or {}).get("build") for attempt in counted}
        if (failed and not classify(failed[-1])["retryable"]) or (
                len(counted) >= AUDIT_ATTEMPTS and (not build or build in builds)):
            needs_human.append(job["id"])
            continue
        try:
            _call("POST", f"/jobs/{quote(job['id'], safe='')}/audit", bundle=bundle)
        except MaintError as exc:  # one parent the writer refuses never stops the others
            refused.append({"id": job["id"], "error": str(exc)[:300]})
            continue
        resubmitted.append(job["id"])
    return {"mode": "codex", "pending": pending.get("total"), "resubmitted": resubmitted, "needs_human": needs_human,
            "refused": refused}


def begin(bundle: str, *, run: str, state_dir: Path, config: Path | None, max_items: int, deadline_s: int,
          only: tuple[str, ...], workspace_dir: Path | None) -> tuple[int, dict]:
    """doctor → lease → audit resubmission → workspace pull → collect (design §3)."""
    from aiwiki.cli import doctor, update, workspace

    folder = run_dir(state_dir, run)
    state = _read(folder / "run.json")
    if state and state.get("bundle") != bundle:
        raise MaintError(f"run {run} maintains bundle {state['bundle']!r}, not {bundle!r}", USAGE)
    cfg = _resolve_config(config, state)
    settings = _config(cfg)
    # Only the issues collector and the repos collector's Multica registry run `multica`: a run
    # that drains the member inbox needs no Multica host (design §7, the owner's laptop).
    repos = settings.get("repos")
    multica = "issues" in only or ("repos" in only and isinstance(repos, dict) and repos.get("registry") == "multica")
    checked = doctor.run("curator", bundle=bundle, state_dir=state_dir, skills_dir=None,
                         tools=tuple(tool for tool in doctor.TOOLS["curator"] if multica or tool != "multica"))
    if not checked["ok"]:
        failed = [row for row in checked["checks"] if not row["ok"]]
        return PREFLIGHT, {"run": run, "failed": "doctor", "checks": failed}
    # Shared update.lock until the run pointer is written: `ai-wiki update` never installs under a beginning run.
    started = update.UpdateLock(shared=True)
    try:
        acquired = started.acquire()
    except update.StateUnwritable as exc:
        return PREFLIGHT, {"run": run, "failed": "state_unwritable", "error": f"{exc}; no lease was taken"}
    if not acquired:
        return PREFLIGHT, {"run": run, "failed": "update_running", "error": f"{started.path} stayed held for "
                           f"{update.LOCK_TIMEOUT} s by an `ai-wiki update`; no lease was taken"}
    try:
        lease = _call("POST", "/maint/lease/maintainer", bundle=bundle, run=run)[1]
    except MaintError as exc:
        started.release()
        return PREFLIGHT, {"run": run, "failed": "lease", "error": str(exc), "holder": exc.detail}
    now = _now()
    if state is None:  # a begin repeated within the run keeps its clock, budget and taken items
        state = {"run": run, "bundle": bundle, "started_at": _iso(now),
                 "deadline": _iso(now + timedelta(seconds=deadline_s)), "max_items": max_items, "taken": [],
                 "stopped": None}
    # The writer's clock when the run first took the lease: its sweep and every later
    # needs_human item are stamped at or after it, whatever this host's clock says.
    state["acquired_at"] = state.get("acquired_at") or (lease.get("lease") or {}).get("acquired_at")
    state.update(workspace=str((workspace_dir or folder / "ws").expanduser().resolve()),
                 config=str(cfg),
                 swept={key: lease.get(key) or [] for key in ("interrupted", "unparked", "build_retry")})
    if isinstance(lease.get("quotas"), dict):
        state["quotas"] = lease["quotas"]
    state.setdefault("open_items", [])
    state.setdefault("batch_seq", 1)
    # What the run start queued (design §5.3); a begin repeated within the run keeps those counts.
    if (lease.get("attention") or {}).get("status") != "not_run" or "attention" not in state:
        state["attention"] = lease.get("attention")
    try:
        if "previous_unended_run" not in state:
            prev_unended = _detect_previous_unended(state_dir, bundle, run)
            if prev_unended is not None:
                state["previous_unended_run"] = prev_unended
        if "cursors_before" not in state:  # where the run found the cursors, over repeated begins
            state["cursors_before"] = {name: _cursor(bundle, name) for name in COLLECTORS}
        _save_run(state_dir, state)
        _write(_pointer(state_dir, bundle), {"run": run, "bundle": bundle})
        started.release()
        try:  # a shadow bundle leaves its audits to the admin cron (design §9, phase 2)
            state["audits"] = _audits(bundle) if (settings.get("audits") or {}).get("resubmit", True) else {
                "mode": "skipped", "resubmitted": [], "needs_human": []}
        except MaintError as exc:  # the audit backlog never holds curation back
            state["audits"] = {"error": str(exc), "resubmitted": [], "needs_human": []}
        reclaimed = []
        if (Path(state["workspace"]) / workspace.META / "workspace.json").is_file() and _held(bundle, run) is None:
            reclaimed = _reset(state)  # edits of an item the writer took back (an expired lease)
            state["open_items"] = []
            state.pop("batch_opened_at", None)
            state.pop("batch_parked", None)
        pulled = workspace.pull(Path(state["workspace"]), bundle)
    except (MaintError, workspace.WorkspaceError, OSError) as exc:
        with contextlib.suppress(MaintError):  # let the next run take the lease at once
            _call("DELETE", "/maint/lease/maintainer", bundle=bundle, run=run)
        if (_read(_pointer(state_dir, bundle)) or {}).get("run") == run:
            with contextlib.suppress(OSError):
                _pointer(state_dir, bundle).unlink(missing_ok=True)
        return PREFLIGHT, {
            "run": run, "failed": "workspace", "error": str(exc),
            **({"previous_unended_run": state["previous_unended_run"]} if state.get("previous_unended_run") else {}),
        }
    finally:
        started.release()
    collected = collect(bundle, run=run, work=folder / "collect", state_dir=state_dir, config=settings, only=only,
                        config_path=cfg)
    state["collect"] = _merged(state.get("collect") or {}, collected)
    unread: list[str] = []
    queue = _status(bundle, unread)  # only the summary's ready counts: unread, they are null
    if isinstance((queue or {}).get("quotas"), dict) and "quotas" not in state:
        state["quotas"] = queue["quotas"]
    state.pop("active_fault", None)
    _save_run(state_dir, state)
    rem_min = _remaining_minutes(state.get("deadline"))
    # A summary of at most ~2 KB; the lists behind its counts are in run.json.
    return _collect_code(collected), {
        "run": run, "bundle": bundle, "workspace": state["workspace"], "base_revision": pulled["base_revision"],
        "lease_expires_at": (lease.get("lease") or {}).get("expires_at"),
        "swept": {key: len(ids) for key, ids in state["swept"].items()}, "reclaimed": len(reclaimed),
        "audits": {key: len(value) if isinstance(value, list) else value for key, value in state["audits"].items()},
        "attention": state["attention"],
        "collect": {name: {key: value for key, value in result.items() if key not in ("failures", "noise")}
                    | ({"failures": result["failures"][:3]} if result.get("failures") else {})
                    for name, result in collected.items()},
        "ready": None if queue is None else {
            kind: group["count"] for kind, group in sorted((queue.get("ready_by_origin") or {}).items())},
        **({"quotas": state["quotas"]} if isinstance(state.get("quotas"), dict) else {}),
        **({"status_error": unread[0]} if unread else {}),
        **({"previous_unended_run": state["previous_unended_run"]} if state.get("previous_unended_run") else {}),
        "budget": {"max_items": state["max_items"], "deadline": state["deadline"], "taken": len(state["taken"]),
                   **({"remaining_min": rem_min} if rem_min is not None else {})},
        "record": str(folder / "run.json"),
        "next": f"ai-wiki maint next --state-dir {state_dir} --json",
    }


# --- the item loop -------------------------------------------------------------------------------


def _commands(state: dict, state_dir: Path, item_id: str, *, open_items: list[str] | None = None,
              ready: int | None = None) -> list[str]:
    tail = _state_dir_tail(state_dir)
    ws = state["workspace"]
    items = open_items if open_items else [item_id]
    flags = " ".join(f"--item {i}" for i in items)
    val_cmd = f"ai-wiki validate --dir {ws} {flags}"
    prop_cmd = f"ai-wiki propose --dir {ws} {flags}{tail}"
    skip_cmd = f"ai-wiki maint skip {item_id} --reason <reason>{tail}"
    batch_cmd = f"ai-wiki maint next --batch{tail} --json"
    rem_s = _remaining_seconds(state.get("deadline"))
    can_batch = (bool(ready) and len(items) < BATCH_TARGET_MAX and _has_budget(state)
                 and rem_s is not None and rem_s > MAINT_END_MARGIN_S)
    if (can_batch and _batch_guard_enforced(state, ready=ready)
            and len(items) < _effective_min_batch(state, open_count=len(items))):
        return [val_cmd, batch_cmd, prop_cmd, skip_cmd]
    cmds = [val_cmd, prop_cmd, skip_cmd]
    if can_batch:
        cmds.append(batch_cmd)
    return cmds


def _triage_hints(item: dict, files_total: int) -> list[str]:
    """Short data-backed hints for the two highest-overturn duplicate_of patterns (2026-12-12 backtest)."""
    origin = item.get("origin") or {}
    kind = origin.get("kind")
    hints: list[str] = []
    if kind == "repo" and files_total >= 3:
        hints.append(f"Multi-file repo ({files_total} files): check every frozen file before duplicate_of.")
    if kind == "issue" and origin.get("after"):
        hints.append("Issue item: citing this WAIO ID != duplicate_of; check new boundaries/rulings/QA limits.")
    return hints


def _fit_brief(brief: dict) -> dict:
    """Keep the next_item() payload <= BRIEF_BYTES without starving files behind hints or long prose."""
    def size() -> int:
        return len(json.dumps(brief, ensure_ascii=False).encode("utf-8"))

    if size() > BRIEF_BYTES and len(brief.get("brief", "")) > 120:
        brief["brief"] = brief["brief"][:120]
    if size() > BRIEF_BYTES and "loop_hint" in brief:
        brief.pop("loop_hint", None)
    if size() > BRIEF_BYTES and "batch_hint" in brief:
        brief.pop("batch_hint", None)
    if size() > BRIEF_BYTES and "triage_hints" in brief:
        brief.pop("triage_hints", None)
    while size() > BRIEF_BYTES and len(brief.get("files") or []) > 1:
        brief["files"].pop()  # the rest are in evidence_dir
    if size() > BRIEF_BYTES and len(brief.get("brief", "")) > 40:
        brief["brief"] = brief["brief"][:40]
    if size() > BRIEF_BYTES and "deprecation_hint" in brief:
        brief.pop("deprecation_hint", None)
    while size() > BRIEF_BYTES and brief.get("files"):
        brief["files"].pop()
    return brief


def next_item(state_dir: Path, bundle: str | None, *, batch: bool = False,
              loop_hint_out: list[str] | None = None) -> tuple[int, dict]:
    """Claim the next item within the run's budget and fetch its evidence into the workspace.

    ``batch`` claims one more beside the items the run already holds, with their edits still in
    the workspace: one changeset (``propose --item A --item B …``) then curates them together."""
    from aiwiki.cli import workspace

    state = load_run(state_dir, bundle=bundle)
    root = Path(state["workspace"])
    changed = workspace.changes(root, workspace.load(root))[0]
    pending = workspace.conflicts(root)
    if (changed or pending) and not batch:
        held_all = _held_all(state["bundle"], state["run"])
        held = held_all[0] if held_all else None
        if held:
            last_ready = state.get("last_ready")
            rem_s_dirty = _remaining_seconds(state.get("deadline"))
            batch_add = ""
            open_existing = _reconcile_open(state.get("open_items"), held_all)
            if (isinstance(last_ready, int) and not isinstance(last_ready, bool)
                    and last_ready > 0 and _has_budget(state)
                    and rem_s_dirty is not None and rem_s_dirty > MAINT_END_MARGIN_S
                    and len(open_existing) < BATCH_TARGET_MAX and len(changed) < BATCH_MAX_FILES):
                bname = state.get("bundle")
                bundle_flag = f"-b {bname} " if isinstance(bname, str) and bname else ""
                tail = _state_dir_tail(state_dir)
                batch_add = f", or claim another batch item with `ai-wiki {bundle_flag}maint next --batch{tail} --json`"
            err = f"the workspace holds changes of item {held}: propose them, skip or park it{batch_add}"
        else:
            err = (f"the workspace holds changes but run {state['run']} has no item in progress; "
                   f"run ai-wiki maint begin --run {state['run']} to reset it")
        return DIRTY, {"error": err, "item": held, "changes": sorted(changed), "conflicts": pending}
    closed = []  # member links this host could not read, closed (or parked) on the way
    while True:
        rem_s = _remaining_seconds(state.get("deadline"))
        tail_parked = _tail_parked_items(state)
        tail_park_stop = (
            rem_s is not None and rem_s <= MAINT_END_MARGIN_S
            and len(tail_parked) >= TAIL_PARK_STOP_LIMIT
        )
        past_deadline = _iso(_now()) >= state["deadline"]
        stop = ("budget" if len(state["taken"]) >= state["max_items"]
                else "deadline" if past_deadline or tail_park_stop else None)
        if stop:
            state["stopped"] = stop
            _save_run(state_dir, state)
            open_batch = (_reconcile_open(state.get("open_items"), _held_all(state["bundle"], state["run"]))
                          if batch else [])
            end_cmd = "ai-wiki maint end --run " + state["run"]
            stop_extra = ({"reason": "tail_park_limit", "tail_parked": tail_parked}
                          if stop == "deadline" and not past_deadline and tail_park_stop else {})
            if open_batch:
                propose_cmd = _commands(state, state_dir, open_batch[0], open_items=open_batch, ready=0)[1]
                return BUDGET, {"stopped": stop, **stop_extra, "taken": len(state["taken"]),
                                "max_items": state["max_items"], "deadline": state["deadline"],
                                "open_items": open_batch, "propose_first": True,
                                "next": propose_cmd, "then": end_cmd, **({"closed": closed} if closed else {})}
            return BUDGET, {"stopped": stop, **stop_extra, "taken": len(state["taken"]),
                            "max_items": state["max_items"], "deadline": state["deadline"], "next": end_cmd,
                            **({"closed": closed} if closed else {})}
        if batch and (len(state.get("open_items") or ()) >= BATCH_TARGET_MAX or len(changed) >= BATCH_MAX_FILES):
            open_batch = _reconcile_open(state.get("open_items"), _held_all(state["bundle"], state["run"]))
            if open_batch != (state.get("open_items") or []):
                state["open_items"] = open_batch
                _save_run(state_dir, state)
            if open_batch and (len(open_batch) >= BATCH_TARGET_MAX or len(changed) >= BATCH_MAX_FILES):
                val_cmd, prop_cmd = _commands(state, state_dir, open_batch[0], open_items=open_batch, ready=0)[:2]
                why = (f"{len(open_batch)}/{BATCH_TARGET_MAX} open items"
                       if len(open_batch) >= BATCH_TARGET_MAX
                       else f"{len(changed)}/{BATCH_MAX_FILES} changed files")
                raise MaintError(
                    f"batch is full ({why}); validate and propose open items before claiming more",
                    USAGE,
                    detail={
                        "code": "batch_full",
                        "open_items": open_batch,
                        "max_items": BATCH_TARGET_MAX,
                        "changed_files": len(changed),
                        "max_files": BATCH_MAX_FILES,
                        "next": val_cmd,
                        "then": prop_cmd,
                    },
                )
        answer = _call("POST", "/maint/items/next", bundle=state["bundle"], run=state["run"],
                       params={"more": "true"} if batch else None)[1]
        item = answer.get("item")
        if not item:
            state["stopped"] = "queue_empty"
            state["last_ready"] = 0
            _save_run(state_dir, state)
            open_batch = (_reconcile_open(state.get("open_items"), _held_all(state["bundle"], state["run"]))
                          if batch else [])
            end_cmd = "ai-wiki maint end --run " + state["run"]
            if open_batch:
                propose_cmd = _commands(state, state_dir, open_batch[0], open_items=open_batch, ready=0)[1]
                return EMPTY, {"stopped": "queue_empty", "ready": 0, "open_items": open_batch, "propose_first": True,
                               "next": propose_cmd, "then": end_cmd, **({"closed": closed} if closed else {})}
            return EMPTY, {"stopped": "queue_empty", "ready": 0, "next": end_cmd,
                           **({"closed": closed} if closed else {})}
        if item["id"] not in state["taken"]:
            state["taken"].append(item["id"])
            _save_run(state_dir, state)
        else:
            _touch_run(state_dir, state["run"])
        resolution = _read_link(state, item)
        if resolution is None:
            break
        _call("POST", f"/maint/items/{quote(item['id'], safe='')}/resolve", bundle=state["bundle"], run=state["run"],
              body=resolution)
        closed.append({"item": item["id"], "status": resolution["outcome"]})
    if batch:
        open_items = list(state.get("open_items") or [])
        if item["id"] not in open_items:
            open_items.append(item["id"])
    elif answer.get("resumed"):
        open_items = _reconcile_open(state.get("open_items"), _held_all(state["bundle"], state["run"]))
        if item["id"] not in open_items:
            open_items.insert(0, item["id"])
    else:
        open_items = [item["id"]]
    dirty = False
    prev_open = state.get("open_items") or []
    if state.get("stopped") is not None:
        state["stopped"] = None
        dirty = True
    if _clear_transient_fault(state):
        dirty = True
    if state.get("open_items") != open_items:
        state["open_items"] = open_items
        dirty = True
    if open_items and (not prev_open or not state.get("batch_opened_at")):
        state["batch_opened_at"] = _iso(_now())
        if not prev_open:
            state.pop("batch_parked", None)
        dirty = True
    ready = answer.get("ready")
    if isinstance(ready, int) and state.get("last_ready") != ready:
        state["last_ready"] = ready
        dirty = True
    stale_path = _is_stale_attention(item)
    if stale_path is not None:
        stale_items = state.setdefault("stale_items", {})
        if isinstance(stale_items, dict) and stale_items.get(item["id"]) != stale_path:
            stale_items[item["id"]] = stale_path
            dirty = True
    if dirty:
        _save_run(state_dir, state)
    files, _claimed = workspace._item_evidence(root, state["bundle"], item["id"])
    history = item["attempts"]["history"]
    dep_rem = _dep_remaining(state)
    hints = _triage_hints(item, len(files))
    active_sid = _active_workspace_source_id(root)
    batch_sid = active_sid or _suggested_batch_source_id(state)
    eff_min = _effective_min_batch(state, open_count=len(open_items))
    b_hint = (_batch_hint_text(state, state_dir, open_count=len(open_items), ready=ready, phase="next",
                               source_id=batch_sid, reuse_source_id=bool(active_sid))
              if isinstance(ready, int) else None)
    l_hint = _loop_hint_text(state, ready=ready, open_count=len(open_items))
    if l_hint and loop_hint_out is not None:
        loop_hint_out.append(l_hint)
    rem_min = _remaining_minutes(state.get("deadline"))
    batch_info: dict = {"open": open_items, "size": len(open_items), "source_id": batch_sid}
    if _batch_guard_enforced(state, ready=ready):
        batch_info["min"] = eff_min
    brief = {
        "item": item["id"], "topic_key": item["topic_key"], "origin": item["origin"].get("kind"),
        "priority": item["priority"], "brief": item["brief"][:300], "resumed": answer.get("resumed"),
        "attempts": {"started": item["attempts"]["started"], "counted": item["attempts"]["counted"],
                     **({"last_class": history[-1].get("class")} if history else {})},
        "ready": ready, "budget": {"taken": len(state["taken"]), "max_items": state["max_items"],
                                   "deadline": state["deadline"],
                                   **({"remaining_min": rem_min} if rem_min is not None else {})},
        "batch": batch_info,
        **({"batch_hint": b_hint} if b_hint else {}),
        **({"loop_hint": l_hint} if l_hint else {}),
        **({"quotas": {"deprecations_remaining": dep_rem}} if dep_rem is not None else {}),
        **({"deprecation_hint": ("deprecations_per_day=0: omit --deprecate/--retire "
                                 "(park deprecation-only items as capacity; keep running).")} if dep_rem == 0 else {}),
        **({"triage_hints": hints} if hints else {}),
        "evidence_dir": str(root / workspace.META / "items" / item["id"]), "files_total": len(files),
        "files": [{"name": file.name.split("/", 1)[1], "bytes": len(file.data)} for file in files],
        "commands": _commands(state, state_dir, item["id"], open_items=open_items, ready=ready),
        **({"closed": closed} if closed else {}),
    }
    return OK, _fit_brief(brief)


def _read_link(state: dict, item: dict) -> dict | None:
    """A member's Feishu/Lark link sent without its content (design §6): read here as the wiki's
    read-only Feishu app and frozen into the item beside the link. None when the item needs no
    reading or its content is now frozen; else the resolution that closes it with the reason, or
    parks it for the next run when lark-cli timed out (a slow network says nothing about access)."""
    from aiwiki.runtime import changeset, secrets

    url = item["origin"].get("url")
    if (item["origin"].get("kind") != "member" or not isinstance(url, str)
            or [file.get("name") for file in item["files"]] != [LINK]):
        return None
    fetched, why = cli._lark_fetch(url, "bot")
    if why == cli.LARK_TIMEOUT:
        return {"outcome": "parked", "class": "transient", "reason": f"the wiki's Feishu app could not read it ({why})"}
    if fetched is None:
        return {"outcome": "needs_access", "reason": f"the wiki's Feishu app cannot read it ({why}): ingest the link "
                                                     "where lark-cli reads it as you, or export it and ingest the "
                                                     "file; once the app can read it, the same link sent again "
                                                     "reopens this"}
    text, redactions = secrets.redact(fetched["text"])
    data = text.encode()
    if len(data) > changeset.limits()["packet_text_bytes"] - PACKET_HEADROOM:
        return {"outcome": "needs_conversion", "reason": f"{len(data)} bytes of text is more than one evidence "
                                                         "packet holds: export it in parts and ingest each"}
    _call("POST", f"/maint/items/{quote(item['id'], safe='')}/files", bundle=state["bundle"], run=state["run"],
          body={"name": "source.md", "content_b64": base64.b64encode(data).decode(),
                "origin": {"kind": "member-source", "url": url, "fetched": fetched["fetched"],
                           "redactions": redactions}})
    return None


def _reset(state: dict) -> list[str]:
    """Put every local change of the workspace back to its pulled base, ``.mine`` copies too."""
    from aiwiki.cli import workspace

    root = Path(state["workspace"])
    changed = workspace.changes(root, workspace.load(root))[0]
    reverted = workspace._revert(root, [{"path": rel, "op": "put"} for rel in changed])
    for rel in workspace.conflicts(root):
        (root / (rel + workspace.MINE)).unlink(missing_ok=True)
    return reverted


def _resolved(item: dict, run: str, body: dict) -> bool:
    """Whether ``run`` already resolved ``item`` as ``body`` asks: a retry after a lost answer."""
    if item["status"] == "in_progress":
        return False
    if body["outcome"] == "parked":
        last = (item["attempts"]["history"] or [{}])[-1]
        return (last.get("run"), last.get("class")) == (run, body["class"])
    return item["status"] == body["outcome"] and (item.get("resolution") or {}).get("run") == run


def resolve(state_dir: Path, bundle: str | None, item_id: str, body: dict) -> tuple[int, dict]:
    """Close, park or split the run's item; its edits leave the workspace with it.

    Repeating the verb after its answer was lost finds the item resolved and only resets.
    """
    state = load_run(state_dir, bundle=bundle)
    if (body.get("outcome") in ("duplicate", "skipped")
            and isinstance(body.get("reason"), str) and body["reason"].startswith("duplicate_of:")):
        _validate_duplicate_target(Path(state["workspace"]), body["reason"])
    if body.get("outcome") in ("skipped", "duplicate"):
        _validate_skip_no_time_excuse(state, state_dir, item_id, body.get("note"))
    stale_template: str | None = None
    if body.get("outcome") == "skipped":
        stale_path = _stale_item_path(state, item_id)
        if stale_path is not None:
            stale_template = _validate_stale_skip(state, item_id, stale_path, body.get("note"))
    route = f"/maint/items/{quote(item_id, safe='')}"
    try:
        item = _call("POST", f"{route}/resolve", bundle=state["bundle"], run=state["run"], body=body)[1]
    except MaintError as exc:
        if not (isinstance(exc.detail, dict) and exc.detail.get("code") == "item_not_in_progress"):
            raise
        item = _call("GET", route, bundle=state["bundle"])[1]
        if not _resolved(item, state["run"], body):
            raise
    resolution = item.get("resolution") or {}
    held = _held_all(state["bundle"], state["run"])
    open_items = _reconcile_open(state.get("open_items"), held) if held else []
    dirty = False
    if state.get("open_items") != open_items:
        state["open_items"] = open_items
        dirty = True
    if not open_items:
        if state.pop("batch_opened_at", None) is not None:
            dirty = True
        if state.pop("batch_parked", None) is not None:
            dirty = True
    elif body.get("outcome") == "parked" and not state.get("batch_parked"):
        state["batch_parked"] = True
        dirty = True
    if stale_template is not None:
        templates = state.setdefault("stale_skip_templates", {})
        if isinstance(templates, dict) and templates.get(stale_template) != item_id:
            templates[stale_template] = item_id
            dirty = True
    if isinstance(state.get("stale_items"), dict) and item_id in state["stale_items"]:
        state["stale_items"].pop(item_id, None)
        dirty = True
    eff_ready: int | None = None
    if body.get("outcome") == "split":
        children = resolution.get("children")
        child_count = len(children) if isinstance(children, list) else 0
        last_ready = state.get("last_ready")
        base_ready = last_ready if isinstance(last_ready, int) and not isinstance(last_ready, bool) else 0
        if child_count > 0:
            eff_ready = max(base_ready, child_count)
            if state.get("last_ready") != eff_ready:
                state["last_ready"] = eff_ready
                dirty = True
    rem_s = _remaining_seconds(state.get("deadline"))
    if (body.get("outcome") == "parked"
            and body.get("class") in TAIL_PARK_STOP_CLASSES
            and rem_s is not None and rem_s <= MAINT_END_MARGIN_S):
        tail_parked = _tail_parked_items(state)
        if item["id"] not in tail_parked:
            tail_parked.append(item["id"])
            state["tail_parked_items"] = tail_parked
            dirty = True
    # Preserve active_fault across `maint park` (SKILL.md §3.4: propose exit 11/4/1 -> park -> maint end).
    if body.get("outcome") != "parked" and _clear_transient_fault(state):
        dirty = True
    if dirty:
        _save_run(state_dir, state)
    else:
        _touch_run(state_dir, state["run"])
    # An item closed out of a batch leaves the edits of the items the run still holds.
    reverted = [] if held else _reset(state)
    rem_min = None if rem_s is None else max(0, rem_s // 60)
    l_hint = _loop_hint_text(state, ready=eff_ready, open_count=len(open_items))
    bname = state.get("bundle")
    bundle_flag = f"-b {bname} " if isinstance(bname, str) and bname else ""
    tail = _state_dir_tail(state_dir)
    if open_items:
        in_tail = rem_s is not None and rem_s <= MAINT_END_MARGIN_S
        if ((body.get("outcome") == "parked" or in_tail)
                and isinstance(state.get("workspace"), str) and state["workspace"]):
            flags = " ".join(f"--item {oid}" for oid in open_items)
            next_cmd = f"ai-wiki {bundle_flag}propose --dir {state['workspace']} {flags}{tail}"
        else:
            next_cmd = f"ai-wiki {bundle_flag}maint next --batch{tail} --json"
        active_sid = _active_workspace_source_id(Path(state["workspace"]))
    else:
        should_end = (
            rem_s is not None and (
                rem_s <= 0
                or (rem_s <= MAINT_END_MARGIN_S
                    and body.get("outcome") == "parked"
                    and body.get("class") in TAIL_PARK_STOP_CLASSES)
                or (rem_s <= MAINT_END_MARGIN_S
                    and len(_tail_parked_items(state)) >= TAIL_PARK_STOP_LIMIT)
            )
        )
        if should_end:
            next_cmd = f"ai-wiki {bundle_flag}maint end --run {state['run']}{tail} --format md"
        else:
            next_cmd = "ai-wiki maint next --json"
        active_sid = None
    return OK, {"item": item["id"], "status": item["status"], "reverted": reverted,
                **{key: resolution[key] for key in ("reason", "children") if resolution.get(key)},
                **({"open_items": open_items} if open_items else {}),
                **({"batch_source_id": active_sid} if active_sid else {}),
                **({"remaining_min": rem_min} if rem_min is not None else {}),
                **({"loop_hint": l_hint} if l_hint else {}),
                "next": next_cmd}


def _git_evidence(bundle: str, state_dir: Path, match: re.Match, repos: object,
                  config_path: Path | None = None) -> dict:
    """A file at a commit of a tracked repository: from its reference checkout under
    ``repos.root`` as the scanner reads it, else from the repo cache, fetching into the cache
    through the checkout's own remote (its credentials) only when neither holds the commit."""
    from aiwiki.maint import collect_repos, planner

    remote, commit, path = match["remote"], match["commit"], match["path"]
    if path.startswith("/") or ".." in path.split("/"):
        raise MaintError(f"{path}: name a path inside the repository", USAGE)
    try:
        identity = collect_repos.canonical_remote(remote)
    except ValueError:
        raise MaintError(f"{remote} is not a repository URL", USAGE) from None
    if identity not in ((_cursor(bundle, "repos") or {}).get("value") or {}):
        raise MaintError(f"{remote} is not a repository the repos collector tracks", USAGE)
    cache = state_dir / "cache" / "repos" / f"{collect_repos.repo_id(identity)}.git"
    try:
        checkouts = []
        if isinstance(repos, dict) and repos.get("root"):
            for checkout in collect_repos.discover_repositories(Path(repos["root"]).expanduser())[0]:
                with contextlib.suppress(collect_repos.ScanError):
                    url = collect_repos.local_remote(checkout)
                    if collect_repos.remote_identity(url)[0] == identity:
                        checkouts.append((checkout, url))
        source = next((checkout for checkout, _url in checkouts if collect_repos.has_commit(checkout, commit)), None)
        if source is None:
            source = cache
            if not (cache / "HEAD").exists():
                cache.mkdir(parents=True, exist_ok=True)
                collect_repos.run_git("init", "--bare", str(cache))
            fetch = checkouts[0][1] if checkouts else remote
            for refspec in (commit, "+refs/heads/*:refs/heads/*"):  # a server may refuse a bare sha
                if collect_repos.has_commit(cache, commit):
                    break
                collect_repos.run_git("fetch", "--quiet", "--no-tags", "--force", fetch, refspec, cwd=cache,
                                      check=False)
        full = collect_repos.run_git("rev-parse", "--verify", f"{commit}^{{commit}}", cwd=source)
        blob = collect_repos.run_git("rev-parse", "--verify", f"{full}:{path}", cwd=source)
        data = collect_repos.read_blob(source, blob)
    except collect_repos.ScanError as exc:
        hint = (f" ({_config_hint(config_path)})"
                if config_path is not None and not (isinstance(repos, dict) and repos.get("root")) else "")
        raise MaintError(f"{remote}@{commit}:{path} cannot be read: {exc}{hint}", USAGE) from None
    if b"\0" in data:
        raise MaintError(f"{path} is binary; cite a text file", USAGE)
    text, lines = data.decode(errors="replace"), None
    # The collector never freezes a credential store; neither does an explicit request for one.
    if planner.noise(path) == "secret" or planner.SECRET_MANIFEST.search(text):
        raise MaintError(f"{path} is a credential store (a secret file or a Kubernetes Secret) and is never "
                         "frozen; cite the commit message or a document that describes the change", USAGE)
    if match["first"]:
        first, last = int(match["first"]), int(match["last"] or match["first"])
        rows = text.splitlines(keepends=True)
        if not 1 <= first <= last <= len(rows):
            raise MaintError(f"{path} has {len(rows)} lines; L{first}-{last} is outside them", USAGE)
        text, lines = "".join(rows[first - 1:last]), [first, last]
    span = f"-L{lines[0]}-{lines[1]}" if lines else ""
    return planner.evidence_file(
        f"add-{full[:7]}{span}-{collect_repos.snapshot_name(path)}"[:128], text,
        {"kind": "git-file", "remote": collect_repos.display_remote(remote), "commit": full, "path": path,
         "blob": blob, **({"lines": lines} if lines else {})})


def _source_name(rel: str) -> str:
    """``src-<path hash>-<stem><ext>`` within the queue's 128: the stem is cut, never the extension,
    which a one-part packet keeps when it is committed. A ``.md.source`` is Markdown: named ``.md``,
    it commits as ``.md.source`` like any Markdown packet."""
    name = PurePosixPath(rel).name
    name = name.removesuffix(".source") if name.endswith(".md.source") else name
    ext = re.sub(r"[^A-Za-z0-9.]", "", PurePosixPath(name).suffix)[:16]
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", name[:len(name) - len(PurePosixPath(name).suffix)])
    return f"src-{hashlib.sha256(rel.encode()).hexdigest()[:8]}-{stem[:64]}{ext}"


def _source_evidence(state: dict, rel: str) -> dict:
    """A source the bundle already froze, byte for byte: from the run's pulled workspace, else
    from the writer's published tree. The writer stores it only if its sha256 is the one
    ``sources/.hashes.yaml`` records for ``rel`` (422 otherwise), so a maintainer can cite what the
    auditor pointed at -- the source that contradicts a claim -- and nothing the bundle never froze.
    Only a file directly under sources/ is a curated source (inbox/, _rejected/ and the ledger are not)."""
    from aiwiki.cli import workspace
    from aiwiki.runtime import changeset

    if not changeset.top_level_source(rel):
        raise MaintError(f"{rel}: name a frozen file directly under sources/", USAGE)
    root = Path(state["workspace"])
    cached = root / workspace.META / "base" / rel
    if cached.is_file() and not cached.is_symlink():
        data = cached.read_bytes()
    else:
        data = _published_source(state, rel, root)
    limit = changeset.limits()["packet_text_bytes"] - PACKET_HEADROOM
    if len(data) > limit:
        raise MaintError(f"{rel} holds {len(data)} bytes, more than one evidence packet takes ({limit})", USAGE)
    sha = hashlib.sha256(data).hexdigest()
    # Stored whole and unredacted: these are the bytes the bundle published, and only they match.
    return {"name": _source_name(rel), "data": data, "bytes": len(data),
            "sha256": sha, "origin": {"kind": changeset.SOURCE_KIND, "path": rel, "sha256": sha,
                                      "truncated": False, "redactions": 0}}


def _published_source(state: dict, rel: str, root: Path) -> bytes:
    """A source frozen after the run's pull, through ``/cat``. That serves text with its line ends
    normalised, so the bytes are checked against the writer's ledger here: a CRLF or non-UTF-8
    source needs the pull, rather than a POST the writer is sure to refuse."""
    import yaml

    def cat(path: str) -> tuple[int, str | None]:
        status, _headers, body = cli._http("GET", "/cat", bundle=state["bundle"], params={"path": path},
                                           retry_statuses=cli._TRANSIENT_GET_STATUSES)
        try:
            return status, json.loads(body)["content"] if status == 200 else None
        except (ValueError, KeyError, TypeError):
            return status, None

    (status, text), (_status, ledger) = cat(rel), cat("sources/.hashes.yaml")
    try:
        recorded = yaml.safe_load(ledger or "")
    except yaml.YAMLError:
        recorded = None
    recorded = recorded.get(rel) if isinstance(recorded, dict) else None
    pull = f"run ai-wiki workspace pull --dir {root}, then add it again"
    if text is None or recorded is None:
        raise MaintError(f"{rel} is not a frozen source the writer serves as text ({status}); {pull}", USAGE)
    data = text.encode("utf-8")
    if hashlib.sha256(data).hexdigest() != recorded:
        raise MaintError(f"{rel}: the writer serves it as text that differs from the bytes sources/.hashes.yaml "
                         f"records (line ends or encoding); {pull}", USAGE)
    return data


def add_evidence(state_dir: Path, bundle: str | None, item_id: str, ref: str,
                 config: Path | None = None) -> tuple[int, dict]:
    """Extract evidence deterministically and freeze it into the run's item; no agent text."""
    from aiwiki.cli import workspace
    from aiwiki.maint import collect_issues
    from aiwiki.maint.checkpoint import MulticaError

    state = load_run(state_dir, bundle=bundle)
    cfg = _resolve_config(config, state)
    settings = _config(cfg)
    if match := _GIT_REF.fullmatch(ref):
        file = _git_evidence(state["bundle"], state_dir, match, settings.get("repos"), config_path=cfg)
    elif match := _ISSUE_REF.fullmatch(ref):
        issues = settings.get("issues") if isinstance(settings.get("issues"), dict) else {}
        exclude_agents = issues.get("exclude_agents") or ()
        missing_issue_cfg = not issues.get("autopilot") or not exclude_agents
        try:
            file = collect_issues.issue_evidence(
                match["issue"], match["comment"], autopilot=issues.get("autopilot"),
                exclude_agents=exclude_agents, current_issue=state["run"],
                exclude_issues=issues.get("exclude_issues") or (),
                cache_dir=run_dir(state_dir, state["run"]) / "evidence" / _iso(_now()))
        except (MulticaError, ValueError, OSError) as exc:
            detail = f"{exc} ({_config_hint(cfg)})" if isinstance(exc, ValueError) and missing_issue_cfg else str(exc)
            raise MaintError(f"{ref}: {detail}", USAGE) from None
    elif match := _SOURCE_REF.fullmatch(ref):
        file = _source_evidence(state, match["path"])
    else:
        raise MaintError("evidence is <remote>@<commit>:<path>[#Lx-y], issue:<id>[#<comment>] or "
                         "source:sources/<file>", USAGE)
    _call("POST", f"/maint/items/{quote(item_id, safe='')}/files", bundle=state["bundle"], run=state["run"],
          body={"name": file["name"], "origin": file["origin"], "content_b64": base64.b64encode(file["data"]).decode()})
    if _clear_transient_fault(state):
        _save_run(state_dir, state)
    else:
        _touch_run(state_dir, state["run"])
    root = Path(state["workspace"])
    workspace._item_evidence(root, state["bundle"], item_id)
    result = {"item": item_id, "file": file["name"], "bytes": file["bytes"], "sha256": file["sha256"],
              "truncated": file["origin"]["truncated"], "redactions": file["origin"]["redactions"],
              "path": str(root / workspace.META / "items" / item_id / file["name"])}
    if file.get("left_out"):  # an issue cut at the file limit: the comments it does not hold whole
        tail = "" if state_dir == cli._STATE_DIR.expanduser() else f" --state-dir {state_dir}"
        result["left_out"] = file["left_out"]  # ``next`` freezes one of them alone: run it with the comment's id
        result["next"] = (f"ai-wiki maint add-evidence {item_id} issue:{file['origin']['identifier']}#<comment> "
                          f"--config {cfg}{tail}")
    return OK, result


# --- end and status ------------------------------------------------------------------------------


def _workspace_has_changes(state: dict) -> bool:
    """True when the run's local workspace holds uncommitted edits or unresolved conflicts."""
    from aiwiki.cli import workspace

    ws = state.get("workspace")
    if not isinstance(ws, str) or not ws:
        return False
    root = Path(ws)
    if not (root / workspace.META / "workspace.json").is_file():
        return False
    try:
        changed = workspace.changes(root, workspace.load(root))[0]
        pending = workspace.conflicts(root)
    except (workspace.WorkspaceError, OSError, ValueError):
        return False
    return bool(changed or pending)


def _live_changeset_quota_exhausted(snapshot: dict) -> bool:
    quotas = snapshot.get("quotas")
    if not isinstance(quotas, dict):
        return False
    for key in CHANGESET_QUOTA_KEYS:
        row = quotas.get(key)
        if isinstance(row, dict):
            rem = row.get("remaining")
            if isinstance(rem, int) and not isinstance(rem, bool) and rem <= 0:
                return True
    return False


def _check_end_guard(state: dict, state_dir: Path, run: str, bundle: str | None,
                     snapshot: dict, unread: list[str]) -> None:
    """Refuse a voluntary premature ``maint end`` while budget, queue work and deadline margin remain.

    Never traps a lease on incomplete begin, genuine terminal stops, near-deadline close-out
    (<= ``MAINT_END_MARGIN_S``), empty clean queue, live status outage (0.3.38), expired/moved lease,
    exhausted changeset quotas, or a deterministically recorded CLI fault in ``run.json``.
    """
    if "collect" not in state:
        return
    max_items = state.get("max_items")
    if not isinstance(max_items, int) or isinstance(max_items, bool) or max_items <= 0:
        return
    if state.get("stopped") in STOPPED_TERMINAL:
        return
    taken = len(state.get("taken") or ())
    if taken >= max_items:
        return
    rem_s = _remaining_seconds(state.get("deadline"))
    if rem_s is None or rem_s <= MAINT_END_MARGIN_S:
        return
    fault = state.get("active_fault")
    if isinstance(fault, dict) and fault.get("kind") in FAULT_KINDS:
        return
    if unread:
        return
    if "leases" in snapshot and isinstance(snapshot.get("leases"), dict):
        lease = snapshot["leases"].get("maintainer")
        if not isinstance(lease, dict) or not lease.get("active") or lease.get("run") != run:
            return
    if _live_changeset_quota_exhausted(snapshot):
        return
    items_map = snapshot.get("items") if isinstance(snapshot.get("items"), dict) else {}
    live_ready = int(((items_map.get("ready") or {}).get("count")) or 0)
    open_items = [item_id for item_id in (state.get("open_items") or ()) if isinstance(item_id, str) and item_id]
    dirty_ws = _workspace_has_changes(state) if open_items else False
    if live_ready <= 0 and not (dirty_ws and open_items):
        return
    rem_min = max(0, rem_s // 60)
    bundle_flag = f"-b {bundle} " if isinstance(bundle, str) and bundle else ""
    tail = _state_dir_tail(state_dir)
    if dirty_ws and open_items and isinstance(state.get("workspace"), str) and state["workspace"]:
        flags = " ".join(f"--item {item_id}" for item_id in open_items)
        next_cmd = f"ai-wiki {bundle_flag}propose --dir {state['workspace']} {flags}{tail}"
    else:
        next_cmd = f"ai-wiki {bundle_flag}maint next{tail} --json"
    detail = {
        "code": "premature_end",
        "run": run,
        "bundle": bundle,
        "taken": taken,
        "max_items": max_items,
        "remaining_budget": max(0, max_items - taken),
        "deadline": state.get("deadline"),
        "remaining_min": rem_min,
        "remaining_s": rem_s,
        "margin_s": MAINT_END_MARGIN_S,
        "ready": live_ready,
        "open_items": open_items,
        "dirty_workspace": dirty_ws,
        "next": next_cmd,
    }
    dirty_note = (f", {len(open_items)} open item(s) with uncommitted workspace edits"
                  if dirty_ws and open_items else "")
    rem_label = f"{rem_min}m{rem_s % 60:02d}s" if rem_s < MAINT_END_MARGIN_S + 60 else f"~{rem_min}m"
    raise MaintError(
        f"refusing to end run {run} early (lease kept): {taken}/{max_items} items taken "
        f"({max_items - taken} budget left), {rem_label} remaining before deadline {state.get('deadline')} "
        f"(guard margin {MAINT_END_MARGIN_S // 60}m), {live_ready} ready in queue{dirty_note}; "
        f"continue with `{next_cmd}`; NEVER use maint skip for lack of time (skip permanently closes items and "
        f"parks unverified pages—use `maint park --class timeout` if an item cannot finish before wrap-up)",
        USAGE, detail=detail,
    )


def end(state_dir: Path, bundle: str | None, run: str | None = None) -> tuple[int, dict, str]:
    """Release the lease and report the run from the writer's receipts (design §4.9)."""
    from aiwiki.maint import report

    current: dict = {}
    if run is None:
        current = _current(state_dir, bundle)
        raw_run = current.get("run")
        if not isinstance(raw_run, str) or not raw_run.strip():
            raise MaintError("no maintenance run is active here; pass --run <id> to end a specific run", USAGE)
        if bundle and current.get("bundle") and current["bundle"] != bundle:
            raise MaintError(f"run {raw_run} maintains bundle {current['bundle']!r}, not {bundle!r}", USAGE)
        try:
            run = cli._run(raw_run)
        except argparse.ArgumentTypeError as exc:
            raise MaintError(f"active run pointer holds invalid run id: {exc}; pass --run <id>", USAGE) from None
    state = _read(run_dir(state_dir, run) / "run.json")
    if state is None:
        # begin never got this far: blocked
        state = {"run": run, "bundle": bundle or current.get("bundle"), "taken": []}
    if bundle and state.get("bundle") and bundle != state["bundle"]:
        raise MaintError(f"run {run} maintains bundle {state['bundle']!r}, not {bundle!r}", USAGE)
    bundle = state.get("bundle")
    # The backlog as the run leaves it: the Codex audits deferred behind its lease start on release.
    # Neither status read may stop the release: an unread one leaves its fields unknown in the report.
    unread: list[str] = []
    snapshot = _status(bundle, unread) or {}
    _check_end_guard(state, state_dir, run, bundle, snapshot, unread)
    lease_delete_failed = False
    try:
        released = _call("DELETE", "/maint/lease/maintainer", bundle=bundle, run=run)[1]
    except MaintError as exc:
        lease_delete_failed = True
        released = {"released": False, "error": str(exc)}
        kind = _fault_kind_for(exc.code, exc.status)
        if kind is not None and "collect" in state:
            _set_fault(state, kind=kind, verb="end", code=exc.code, status=exc.status, error=str(exc))
            with contextlib.suppress(OSError):
                _save_run(state_dir, state)
    # needs_human as the release leaves it: an interrupted item may reach its attempt cap there.
    # Not after a failed read: a writer that just took ~100 s to answer 524 would take as long
    # again, and the report would wait on it (round-1 review R1-1).
    after = None if (unread or lease_delete_failed) else _status(bundle, unread)
    snapshot["needs_human"] = None if after is None else after.get("needs_human") or []
    items = []
    for item_id in state["taken"]:
        status, item = _call("GET", f"/maint/items/{quote(item_id, safe='')}", bundle=bundle, ok=(200, 404))
        if status == 200:
            items.append(item)
    proposals = _proposals(state_dir, run)
    job_ids = {row["job"] for row in proposals if row.get("job") and row.get("status") == "done"}
    job_ids |= {(item.get("resolution") or {}).get("job") for item in items if item["status"] == "curated"} - {None}
    jobs = [job for job_id in sorted(job_ids) for status, job in [
        _call("GET", f"/jobs/{quote(job_id, safe='')}", bundle=bundle, ok=(200, 404))] if status == 200]
    built = report.build(state, items=items, proposals=proposals, jobs=jobs,
                         cursors={name: _cursor(bundle, name) for name in COLLECTORS}, status=snapshot,
                         released=released, ended_at=_iso(_now()), unread=unread)
    markdown = report.render(built)
    folder = run_dir(state_dir, run)
    _write(folder / "report.json", built)
    (folder / "report.md").write_text(markdown, encoding="utf-8")
    if not lease_delete_failed:
        if "collect" in state and state.pop("active_fault", None) is not None:
            with contextlib.suppress(OSError):
                _save_run(state_dir, state)
        if bundle and (_read(_pointer(state_dir, bundle)) or {}).get("run") == run:
            with contextlib.suppress(OSError):
                _pointer(state_dir, bundle).unlink(missing_ok=True)
    with contextlib.suppress(OSError):  # disk housekeeping never fails the run's report
        built["workspaces_pruned"] = prune_workspaces(state_dir, "runs")
    code = PREFLIGHT if "collect" not in state else NEEDS_HUMAN if built["needs_human"] else OK
    return code, built, markdown


def _status_lines(status: dict) -> list[list[str]]:
    audit = status.get("audit") or {}
    return [
        object_lines("cursors", {name: cursor and {"updated_at": cursor.get("updated_at"), "age_s": cursor.get("age_s")}
                                 for name, cursor in (status.get("cursors") or {}).items()}),
        table_lines("items", ({"status": name, "count": group.get("count"), "oldest_age_s": group.get("oldest_age_s")}
                              for name, group in sorted((status.get("items") or {}).items())),
                    ("status", "count", "oldest_age_s")),
        table_lines("needs_human", status.get("needs_human") or [], ("id", "topic_key", "since")),
        table_lines("leases", ({"role": role, **(lease or {})} for role, lease in (status.get("leases") or {}).items()),
                    ("role", "holder", "run", "expires_at", "active")),
        object_lines("audit", {key: audit.get(key) for key in ("mode", "pending", "oldest_finished", "queued")}),
        object_lines("triage", status.get("triage") or {}),
        *([table_lines("quotas", ({"name": name, **vals} for name, vals in sorted(status["quotas"].items())),
                       ("name", "used", "limit", "remaining", "retry_after_s"))]
          if isinstance(status.get("quotas"), dict) and status["quotas"] else []),
    ]


# --- migration -----------------------------------------------------------------------------------


def v4_cursors(value: object) -> dict[str, dict]:
    """The server cursors ``{repos, issues}`` a P0 v4 (or v3) checkpoint holds."""
    from aiwiki.maint import checkpoint, collect_repos

    found = collect_repos.unwrap_checkpoint(value)
    checkpoint.validate(found, found.get("version") if found.get("version") in checkpoint.KEYS else 4)
    repos = {collect_repos.canonical_remote(row["remote_url"]): {
        "branch": row["branch"], "sha": row["sha"], "stale_since": row.get("stale_since"),
        "error": row.get("last_error")} for row in found["repos"].values()}
    return {"repos": dict(sorted(repos.items())),
            "issues": {"updated_at": found["issues"]["updated_at"], "id": found["issues"]["id"]}}


def import_v4(bundle: str, path: Path, *, replace: bool, run: str, as_json: bool) -> int:
    from aiwiki.cli import admin

    try:
        values = v4_cursors(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MaintError(f"{path} holds no usable v4 checkpoint: {exc}", USAGE) from None
    rows = admin.put_cursors(bundle, values, replace=replace, run=run)
    return admin.show_cursors(rows, as_json=as_json, replace_command=f"ai-wiki maint import-v4 {path} --replace")


def export_v4(bundle: str, *, repo_root: str | None, completed_at: str | None) -> dict:
    """A v4 checkpoint of the server cursors, validated as ``checkpoint.py write`` would."""
    from aiwiki.maint import checkpoint, collect_repos

    repos, issues = _cursor(bundle, "repos"), _cursor(bundle, "issues")
    if not repos or not issues:
        raise MaintError("the writer holds no repos and issues cursors to export", USAGE)
    if not repo_root:
        raise MaintError("name the reference root: --repo-root, or repos.root in the maint config", USAGE)
    found = collect_repos.checkpoint_from_cursor(repos["value"])
    found.update(repo_root=repo_root, issues={key: issues["value"].get(key) for key in ("updated_at", "id")},
                 completed_at=completed_at or _iso(_now()))
    try:
        return checkpoint.validate(found)
    except checkpoint.CheckpointError as exc:
        raise MaintError(f"the cursors make no valid v4 checkpoint: {exc}", USAGE) from None


def export_manifest(bundle: str, path: Path) -> dict:
    """Unfinished items as a P0 ``maintain`` manifest, one source per item (design §9 rollback).

    Several text files become one evidence packet, as the gate assembles it; files that do
    not fit one packet become one source each. Each identity names its item: ``maintain``
    treats sources of one identity as versions and would supersede the older of two
    unfinished items of one topic unread. More unfinished items than one listing returns
    fail the export rather than leave some out. An attention notice is no source P0 may
    ingest: it is left out, and an item of nothing else is counted as ``attention_only``
    (the next writer run start derives it again).
    """
    from aiwiki.runtime import changeset

    folder = path.with_name(path.stem + "-files")
    sources, items, attention_only = [], [], 0
    for state in UNFINISHED:
        listing = _call("GET", "/maint/items", bundle=bundle, params={"status": state, "limit": LIST_LIMIT})[1]
        if listing.get("truncated"):
            raise MaintError(f"the writer holds {listing.get('total')} {state} items, more than the {LIST_LIMIT} "
                             "one listing returns; the manifest would leave some out")
        items += listing.get("items") or []
    for item in sorted(items, key=lambda item: (item["created_at"], item["id"])):
        files = []
        for entry in item["files"]:
            if (entry.get("origin") or {}).get("kind") in changeset.NON_EVIDENCE:
                continue
            status, _headers, data = cli._http(
                "GET", f"/maint/items/{item['id']}/files/{quote(entry['name'], safe='')}", bundle=bundle,
                retry_statuses=cli._TRANSIENT_GET_STATUSES)
            if status != 200 or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise MaintError(f"{item['id']}/{entry['name']} could not be fetched intact ({status})")
            files.append(changeset.EvidenceFile(f"{item['id']}/{entry['name']}", data, entry.get("origin") or {}))
        if not files:
            attention_only += 1
            continue
        packet, errors = changeset.build_packet({"id": item["id"], "item_files": [file.name for file in files]}, files)
        identity = f"{item['topic_key']}@{item['id']}"
        parts = [(identity, packet.filename, packet.data)] if packet and not errors else [
            (f"{identity}#{file.name.split('/', 1)[1]}", file.name.replace("/", "-"), file.data) for file in files]
        for identity, name, data in parts:
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            sources.append({"identity": identity, "path": str(target.resolve()),
                            "sha256": hashlib.sha256(data).hexdigest()})
    _write(path, {"sources": sources})
    return {"manifest": str(path), "items": len(items) - attention_only, "sources": len(sources),
            "attention_only": attention_only}


def _settled(job: dict) -> bool:
    """A P0 ingest attempt that can no longer land: it needed conversion, or failed and rolled back."""
    return job.get("status") == "needs-conversion" or (job.get("status") == "failed"
                                                       and job.get("phase") == "rolled_back")


def _ledger_ingest(bundle: str, entry: dict) -> str | None:
    """``done`` when a P0 ingest of the entry landed, ``in_flight`` when one may still land or
    may have landed unrolled-back, else None. The writer's job decides, not the ledger's last poll."""
    unsettled = entry.get("submitting") == "ingest"  # a lost POST may have created a job
    for job in entry.get("ingest") or []:
        if not isinstance(job, dict) or _settled(job):
            continue
        if job.get("status") != "done" and isinstance(job.get("id"), str):
            status, live = _call("GET", f"/jobs/{quote(job['id'], safe='')}", bundle=bundle, ok=(200, 404))
            job = live if status == 200 else job
        if job.get("status") == "done":
            return "done"
        unsettled = unsettled or not _settled(job)
    return "in_flight" if unsettled else None


def import_ledger(bundle: str, ledger_dir: Path) -> dict:
    """The P0 ledger's unfinished sources as ready items (design §9 day 0).

    A pending or needs_repair source none of whose ingests can land becomes an item under
    ``ledger:<identity>``; versions of one identity fold into one item, the newest bytes on
    top. Text is redacted as collected evidence is, but never clipped, and the ledger's sha256
    stays in the origin. A source whose ingest is done waits for its Codex audit instead
    (``maint begin`` resubmits it), and one whose ingest may still land is left out as
    ``in_flight`` (finish the P0 run first), so no source is curated twice.
    """
    from aiwiki.maint import planner
    from aiwiki.runtime import secrets

    ledger = _read(ledger_dir / "state.json")
    if ledger is None or not isinstance(ledger.get("sources"), list):
        raise MaintError(f"{ledger_dir} holds no ai-wiki maintain state.json", USAGE)
    if ledger.get("bundle") not in (None, bundle):
        raise MaintError(f"the ledger belongs to bundle {ledger['bundle']!r}, not {bundle!r}", USAGE)
    candidates, audit_pending, in_flight, unreadable, redactions = [], [], [], [], 0
    for entry in ledger["sources"]:
        identity, sha = str(entry.get("identity")), entry.get("sha256")
        if entry.get("status") not in ("pending", "needs_repair"):
            continue
        landed = _ledger_ingest(bundle, entry)
        if landed:
            (audit_pending if landed == "done" else in_flight).append(identity)
            continue
        frozen = Path(str(entry.get("path") or ""))
        if not frozen.is_file() and isinstance(sha, str):  # a ledger moved with its state directory
            frozen = ledger_dir / "sources" / sha / frozen.name
        try:
            data = frozen.read_bytes()
        except OSError:
            data = b""
        if not data or hashlib.sha256(data).hexdigest() != sha:
            unreadable.append(identity)
            continue
        suffix = re.sub(r"[^A-Za-z0-9.]", "", frozen.suffix)[:16]
        origin = {"kind": "ledger", "identity": identity[:500], "sha256": sha, "ledger_status": entry["status"]}
        count = 0
        with contextlib.suppress(UnicodeDecodeError):  # binary sources stay verbatim
            text, count = secrets.redact(data.decode("utf-8"))
            data = text.encode()
        redactions += count
        candidates.append({
            "collector": "ledger", "topic_key": f"ledger:{identity}"[:500], "origin": origin,
            "brief": f"P0 ledger source {identity} ({entry['status']})"
                     + (f": {entry['error']}" if entry.get("error") else ""),
            "files": [{"name": f"source{suffix}", "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
                       "data": data, "origin": {**origin, "kind": "ledger-source", "redactions": count}}],
            "signals": {}})
    enqueued = _enqueue(bundle, None, planner.plan(candidates))
    return {"ledger": str(ledger_dir), "imported": len(candidates), **enqueued, "redactions": redactions,
            "audit_pending": audit_pending, "in_flight": in_flight, "unreadable": unreadable}


# --- the command line ----------------------------------------------------------------------------


def _duration(value: str) -> int:
    match = re.fullmatch(r"(\d+)([smh]?)", value.strip())
    if not match or int(match[1]) == 0:
        raise argparse.ArgumentTypeError("a positive duration such as 100m, 2h or 5400s")
    return int(match[1]) * {"": 60, "s": 1, "m": 60, "h": 3600}[match[2]]


def _only(value: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(name.strip() for name in value.split(",") if name.strip()))
    if not names or set(names) - {*COLLECTORS, INBOX}:
        raise argparse.ArgumentTypeError("a comma-separated subset of " + ",".join((*COLLECTORS, INBOX)))
    return names


def _group(value: str) -> list[str]:
    names = [name.strip() for name in value.split(",") if name.strip()]
    if not names:
        raise argparse.ArgumentTypeError("a comma-separated list of the item's file names")
    return names


def add_parser(sub, common: dict) -> None:
    """Register ``ai-wiki maint`` and its verbs on the root parser's subcommands."""
    maint = sub.add_parser(
        "maint", help="the maintainer loop: begin, next, skip/park/split, end; migration verbs",
        command_path="ai-wiki maint", epilog=cli._examples(
            "ai-wiki -b solvely-wiki maint begin --run <issue-uuid>", "ai-wiki maint next --json",
            "ai-wiki maint end --run <issue-uuid> --format md"), **common)
    verbs = maint.add_subparsers(dest="action", required=True)

    def verb(name: str, help_: str, *examples: str) -> argparse.ArgumentParser:
        parser = verbs.add_parser(name, help=help_, command_path=f"ai-wiki maint {name}",
                                  epilog=cli._examples(*examples), **common)
        parser.add_argument("--state-dir", type=Path, default=cli._STATE_DIR, help=f"default: {cli._STATE_DIR}")
        return parser

    begin_ = verb("begin", "doctor, lease, audit resubmission, workspace pull and collect (exit 4 fails closed)",
                  "ai-wiki -b solvely-wiki maint begin --run <issue-uuid>",
                  "ai-wiki maint begin --run WAIO-612 --max-items 3 --only repos",
                  "ai-wiki maint begin --run WAIO-613 --max-items 3 --only inbox")
    begin_.add_argument("--run", required=True, type=cli._run,
                        help="the run id (X-AIWiki-Run), e.g. explicit issue UUID")
    begin_.add_argument("--max-items", type=cli._positive, default=6, help="items this run may take (default: 6)")
    begin_.add_argument("--deadline", type=_duration, default=100 * 60, help="stop taking items after (default: 100m)")
    begin_.add_argument("--dir", type=Path, help="the workspace (default: <state-dir>/runs/<run>/ws)")
    collect_ = verb("collect", "run the collectors, enqueue their evidence, then move the cursors",
                    "ai-wiki maint collect --only issues")
    for parser in (begin_, collect_):
        parser.add_argument("--only", type=_only, default=COLLECTORS,
                            help="collectors (default: repos,issues); inbox alone just drains the member queue")
    next_ = verb("next", "claim the next work item (exit 10 queue empty, 11 budget spent, 12 workspace dirty)",
                 "ai-wiki maint next --json", "ai-wiki maint next --batch --json  # one more for the open batch")
    next_.add_argument("--batch", action="store_true",
                       help="claim one more item beside the run's open ones (their edits stay); propose them together")
    evidence = verb("add-evidence", "freeze a Git file, a Multica issue or a bundle source into the item",
                    "ai-wiki maint add-evidence it_3f2a9c1b7d10 https://code.example/web.git@1a2b3c4:docs/x.md#L10-40",
                    "ai-wiki maint add-evidence it_3f2a9c1b7d10 issue:WAIO-587#01a0c068",
                    "ai-wiki maint add-evidence it_3f2a9c1b7d10 source:sources/funnel-2026-09-<sha>.md.source")
    evidence.add_argument("item")
    evidence.add_argument("ref", help="<remote>@<commit>:<path>[#Lx-y], issue:<id>[#<comment>] or "
                                      "source:sources/<file>")
    skip = verb("skip", "close the item without a changeset",
                "ai-wiki maint skip it_3f2a9c1b7d10 --reason out_of_scope")
    skip.add_argument("item")
    skip.add_argument("--reason", required=True, help=", ".join(SKIP_REASONS) + " or duplicate_of:<path>")
    skip.add_argument("--note")
    park = verb("park", "hand the item back to the queue; its edits leave the workspace",
                "ai-wiki maint park it_3f2a9c1b7d10 --class model_output --detail 'yaml_parse twice'")
    park.add_argument("item")
    park.add_argument("--class", dest="cls", required=True, choices=PARK_CLASSES)
    park.add_argument("--detail", required=True)
    split = verb("split", "close the item as split; each --group of its files becomes an item",
                 "ai-wiki maint split it_3f2a9c1b7d10 --group S1-README.md,S2-status.md --group S3-notes.md")
    split.add_argument("item")
    split.add_argument("--group", action="append", type=_group, required=True, metavar="FILE[,FILE…]")
    split.add_argument("--reason")
    end_ = verb("end", "release the lease and print the run's report (exit 3: new needs_human)",
                "ai-wiki maint end --run <issue-uuid> --format md", "ai-wiki maint end --format md",
                "ai-wiki maint end --run WAIO-612 --json")
    end_.add_argument("--run", type=cli._run, help="the run id (default: active run from current-<bundle>.json)")
    end_.add_argument("--format", choices=("md", "json"), default="md")
    status = verb("status", "the writer's maintenance snapshot", "ai-wiki maint status --json")
    import_v4_ = verb("import-v4", "seed the writer's cursors from a P0 v4 checkpoint (find output too)",
                      "ai-wiki maint import-v4 find.json", "ai-wiki maint import-v4 v4.json --replace")
    import_v4_.add_argument("checkpoint", type=Path)
    import_v4_.add_argument("--replace", action="store_true", help="overwrite cursors the writer already holds")
    import_v4_.add_argument("--run", default="maint:import-v4", type=cli._run, help="run recorded on each cursor")
    export = verb("export-v4", "print the writer's cursors as a v4 checkpoint; optionally unfinished items",
                  "ai-wiki maint export-v4 --output v4.json --pending-manifest sources.json")
    export.add_argument("--output", type=Path, help="write the checkpoint here instead of stdout")
    export.add_argument("--pending-manifest", type=Path, help="write unfinished items as a maintain manifest")
    export.add_argument("--repo-root", help="the checkpoint's repo_root (default: repos.root of the config)")
    export.add_argument("--completed-at", help="RFC 3339 completion time (default: now)")
    ledger = verb("import-ledger", "turn the P0 maintain ledger's unfinished sources into work items",
                  "ai-wiki maint import-ledger --ledger ~/.ai-wiki/maintenance/solvely-wiki")
    ledger.add_argument("--ledger", type=Path, required=True, help="the maintain --state-dir holding state.json")
    for parser in (begin_, collect_, evidence):
        parser.add_argument("--config", type=Path, default=None,
                            help=f"collector settings (default: active run's --config, else {CONFIG})")
    export.add_argument("--config", type=Path, default=CONFIG, help=f"collector settings (default: {CONFIG})")
    for parser in (begin_, collect_, next_, evidence, skip, park, split, end_, status, import_v4_, export, ledger):
        parser.add_argument("--json", action="store_true", help="emit JSON instead of TOON")


def _bundle(selected: str | None) -> str:
    """A concrete bundle name: ``-b``, the active bundle, else the server's default."""
    name = selected or cli._active() or _call("GET", "/health", bundle=None)[1].get("bundle")
    if not name:
        raise MaintError("no bundle selected: pass -b <bundle> or run ai-wiki bundle use <name>", USAGE)
    return name


def _print(result: dict, as_json: bool, name: str) -> None:
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    scalars = {key: value for key, value in result.items() if not isinstance(value, (dict, list))}
    nested = [object_lines(key, value) for key, value in result.items() if isinstance(value, dict)]
    lists = [table_lines(key, value, sorted({field for row in value for field in row}))
             if value and all(isinstance(row, dict) for row in value) else object_lines(None, {key: value})
             for key, value in result.items() if isinstance(value, list)]
    emit(object_lines(name, scalars), *nested, *lists)


def command(a: argparse.Namespace, selected: str | None) -> int:
    from aiwiki.cli import workspace

    state_dir = Path(a.state_dir).expanduser().resolve()
    as_json = getattr(a, "json", False)
    stderr_loop_hint: str | None = None
    try:
        if a.action == "begin":
            code, result = begin(_bundle(selected), run=a.run, state_dir=state_dir, config=a.config,
                                 max_items=a.max_items, deadline_s=a.deadline, only=a.only, workspace_dir=a.dir)
        elif a.action == "collect":
            current = _current(state_dir, selected)
            bundle = _bundle(selected or current.get("bundle"))
            run = current.get("run") if current.get("bundle") == bundle else None
            saved_state = _read(run_dir(state_dir, run) / "run.json") if run else None
            cfg = _resolve_config(a.config, saved_state)
            folder = run_dir(state_dir, run) if run else state_dir / "collect"
            results = collect(bundle, run=run, work=folder / "collect", state_dir=state_dir,
                              config=_config(cfg), only=a.only, config_path=cfg)
            if run:  # the run's report counts it
                state = load_run(state_dir, run)
                state["collect"] = _merged(state.get("collect") or {}, results)
                _save_run(state_dir, state)
            code, result = _collect_code(results), {"bundle": bundle, "run": run, "collect": results}
        elif a.action == "next":
            hint_out: list[str] = []
            code, result = next_item(state_dir, selected, batch=a.batch, loop_hint_out=hint_out)
            if code == OK and hint_out:
                stderr_loop_hint = hint_out[0]
        elif a.action == "add-evidence":
            code, result = add_evidence(state_dir, selected, a.item, a.ref, a.config)
        elif a.action == "skip":
            duplicate = a.reason.startswith("duplicate_of:")
            if not duplicate and a.reason not in SKIP_REASONS:
                raise MaintError("--reason is one of " + ", ".join(SKIP_REASONS) + " or duplicate_of:<path>", USAGE)
            code, result = resolve(state_dir, selected, a.item, {
                "outcome": "duplicate" if duplicate else "skipped", "reason": a.reason,
                **({"note": a.note} if a.note else {})})
            if code == OK and isinstance(result.get("loop_hint"), str):
                stderr_loop_hint = result["loop_hint"]
        elif a.action == "park":
            code, result = resolve(state_dir, selected, a.item,
                                   {"outcome": "parked", "class": a.cls, "reason": a.detail})
            if code == OK and isinstance(result.get("loop_hint"), str):
                stderr_loop_hint = result["loop_hint"]
        elif a.action == "split":
            code, result = resolve(state_dir, selected, a.item, {
                "outcome": "split", "children": [{"files": group} for group in a.group],
                **({"reason": a.reason} if a.reason else {})})
            if code == OK and isinstance(result.get("loop_hint"), str):
                stderr_loop_hint = result["loop_hint"]
        elif a.action == "end":
            code, result, markdown = end(state_dir, selected, a.run)
            if a.json or a.format == "json":
                print(json.dumps({**result, "report": markdown}, ensure_ascii=False, indent=2))
            else:
                print(markdown, end="")
            return code
        elif a.action == "status":
            result = _call("GET", "/maint/status", bundle=_bundle(selected))[1]
            if as_json:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                emit(*_status_lines(result))
            return OK
        elif a.action == "import-v4":
            return import_v4(_bundle(selected), a.checkpoint.expanduser(), replace=a.replace, run=a.run,
                             as_json=as_json)
        elif a.action == "export-v4":
            bundle = _bundle(selected)
            found = export_v4(bundle, completed_at=a.completed_at,
                              repo_root=a.repo_root or (_config(a.config.expanduser()).get("repos") or {}).get("root"))
            text = json.dumps(found, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            manifest = export_manifest(bundle, a.pending_manifest.expanduser()) if a.pending_manifest else None
            if a.output:
                a.output.expanduser().write_text(text, encoding="utf-8")
                _print({"checkpoint": str(a.output), **({"manifest": manifest} if manifest else {})}, as_json,
                       "export")
            else:
                print(text, end="")
            return OK
        else:  # import-ledger
            code, result = OK, import_ledger(_bundle(selected), a.ledger.expanduser())
    except (MaintError, workspace.WorkspaceError, OSError) as exc:  # OSError: the writer or a file unreachable
        code = FAILED if isinstance(exc, OSError) else exc.code
        if a.action in LOOP_FAULT_VERBS:
            _record_cli_fault(state_dir, selected, verb=a.action, code=code,
                              status=getattr(exc, "status", None), error=str(exc))
        detail = getattr(exc, "detail", None)
        if as_json:
            print(json.dumps({"error": str(exc), "status": getattr(exc, "status", None),
                              "detail": detail}, ensure_ascii=False))
            return code
        if isinstance(detail, dict) and detail.get("code") == "premature_end":
            print(f"ai-wiki: {exc}", file=sys.stderr)
        help_cmd = (detail["next"] if isinstance(detail, dict) and isinstance(detail.get("next"), str)
                    and detail["next"] else f"ai-wiki maint {a.action} --help")
        cli._fail(str(exc), help_command=help_cmd, code=code)
    _print(result, as_json, a.action.replace("-", "_"))
    emit_loop_hint(stderr_loop_hint, as_json=as_json, in_stdout=isinstance(result, dict) and "loop_hint" in result)
    return code
