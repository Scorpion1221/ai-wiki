#!/usr/bin/env python3
"""Deterministic AI Wiki maintenance watchdog. Stdlib only, read-only, no LLM.

Each check group is opt-in:

  --multica        Multica (via the `multica` CLI): latest autopilot run status/age, age of the
                   newest checkpoint `completed_at` in run-issue metadata (not with
                   --no-checkpoint), run issues stuck in todo/in_progress, and runs stuck before
                   a terminal state.
  --ledger PATH    `ai-wiki maintain` state.json (or its state directory): pending ages and
                   needs_repair entries.
  --bundle PATH    Writer host bundle (repeatable): last Git commit age, the worker's job files in
                   <bundle>/.okf/jobs (unresolved failures, queue depth, stuck jobs), and the
                   maintainer queue in <bundle>/.okf/maint (needs_human and corrupt items, stale
                   ready items and member submissions, collector cursors that stopped advancing
                   once they exist, stuck run leases). With --writer-url, also the external audit
                   backlog each bundle's writer reports on GET /maint/status (AIWIKI_AUDIT=external;
                   token in $AIWIKI_WATCHDOG_TOKEN): an alert when its oldest entry waits past 72h.

Prints one JSON document. Exit 0 = ok, 1 = alert, 2 = error (a check or the notification
failed, or bad usage). With --feishu-webhook, a Feishu card (red alert, grouped by check, with
Beijing times) is posted only when the alert fingerprint changes (deduplicated through
--state-file), plus one green recovery card when every alert clears. If Feishu rejects the
card itself, the same content is sent as plain text.

--now replays the Multica checks at a past instant: runs created later are ignored, runs that
completed later count as still open, checkpoints written later are ignored, and issue status
is rebuilt from the status_changed timeline. Ledger, writer and maint checks read the files as
they are now and only measure ages from --now.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Not `from datetime import UTC`: an older python3 must still import this file, so main() can
# refuse it with exit 2 instead of an ImportError whose exit 1 would read as "alert".
UTC = timezone.utc  # noqa: UP017

DEFAULT_AUTOPILOT = "5c80732b-67a6-4e33-ba22-c620a94e27c1"
DEFAULT_CHECKPOINT_KEY = "ai_wiki_incremental_checkpoint_v4"
STUCK_ISSUE_STATUSES = ("todo", "in_progress")
# The writer's run lease (service/maint_state.py): live until min(expires_at, renewed_at + TTL),
# and a renewal stamped further ahead than the clock skew is forged.
DEFAULT_LEASE_TTL = timedelta(minutes=45)
LEASE_TTL = DEFAULT_LEASE_TTL
MIN_LEASE_TTL_S = 600
MAX_LEASE_TTL_S = 86400
LEASE_CLOCK_SKEW = timedelta(minutes=5)
MAINT_ROLES = ("maintainer", "auditor")
STATUS_TIMEOUT_S = 120  # GET /maint/status, direct to the writer (no Cloudflare 100 s limit)
MAINT_CURSORS = ("repos", "issues")
READY_BUCKETS = (1, 25, 50, 100, 200, 400, 800)  # maint_ready_stale pages again at each
MEMBER_ORIGIN = "member"  # origin.kind of a member submission (service/inbox.py, AIWIKI_INTAKE=inbox)
MAINT_ITEM = re.compile(r"it_[0-9a-f]{12}")
# service/maint_state._valid: an item.json that fails it is invisible to the writer.
MAINT_FIELDS = {"id": str, "status": str, "origin": dict, "topic_key": str, "item_key": str, "priority": int,
                "brief": str, "files": list, "attempts": dict, "versions": list, "created_at": str}
SHA256 = re.compile(r"[0-9a-f]{64}")
CLOSED_ISSUE_STATUSES = ("done", "cancelled", "canceled")
MAX_MESSAGE_LINES = 12
CST = timezone(timedelta(hours=8))
RUNBOOK_URL = "https://github.com/Scorpion1221/ai-wiki/blob/main/docs/maintenance-watchdog.md"
# Card sections by alert-key prefix: (prefixes, title, what to do). Order is display order.
CARD_GROUPS = (
    (("checkpoint_", "latest_run_failed", "run_", "runs_missing", "issue_stuck"), "🗓️ 每日维护",
     "看当天 autopilot issue 的报告；下一次定时运行会从 ledger 自动续跑"),
    (("ledger_",), "📒 待处理来源",
     "pending 会跨天自动重试；needs_repair 需要新证据、新 build，或由 owner 执行 maintain --drop"),
    (("job_",), "✍️ Writer 任务",
     "maintain 管理的来源会自动重试；成员手动 ingest 的失败需要重新提交"),
    (("bundle_commit_",), "📦 Bundle 提交", "确认 writer 服务和每日维护是否仍在产出提交"),
    (("disk_low",), "💾 磁盘", "清理 docker 构建缓存和旧镜像（docker builder prune -a），再看 journald 和备份目录"),
    (("audit_",), "🔎 外部审计",
     "查 auditor agent 最近的运行（`ai-wiki review begin` 预检或 lease 失败会让 issue blocked）和它的 token；"
     "`GET /audit/backlog` 列出待审概念"),
    (("error:",), "⚠️ 检查本身失败", "watchdog 无法完成这项检查，先修复访问或权限"),
    # Last, so a backlog of per-item maint alerts cannot crowd the older groups off the card.
    (("maint_",), "🧭 Maintainer 队列",
     "needs_human 的原因见 `ai-wiki maint status --json`（尝试明细见 `GET /maint/items/<id>`），修好后 owner 调 "
     "`POST /admin/items/<id>/retry`（或 `/resolve` 结案）；损坏的条目要恢复或修好它的 item.json；"
     "ready 超时查 maintainer 定时运行；游标超时查 `maint collect` 和失败的仓库；"
     "lease 卡住查该 run 的 issue，下一次 `maint begin` 会接管过期的 lease"),
)
_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z)")


class CheckError(RuntimeError):
    """A check could not read its source; reported as an error, never as healthy."""


def parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def iso(ts: datetime | None) -> str | None:
    return ts.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else None


def age_h(now: datetime, ts: datetime | None) -> float | None:
    return round((now - ts).total_seconds() / 3600, 1) if ts else None


def short(text: object, limit: int = 80) -> str:
    value = " ".join(str(text or "").split())
    return value if len(value) <= limit else value[: limit - 1] + "…"


def alert(check: str, key: str, message: str) -> dict:
    return {"check": check, "key": key, "message": message}


def read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def lease_ttl() -> timedelta:
    """Idle TTL for writer run leases ($AIWIKI_LEASE_TTL_S in 600..86400 s, else LEASE_TTL)."""
    raw = os.environ.get("AIWIKI_LEASE_TTL_S", "").strip()
    if not raw:
        return LEASE_TTL
    try:
        seconds = int(raw)
    except ValueError:
        return LEASE_TTL
    if not MIN_LEASE_TTL_S <= seconds <= MAX_LEASE_TTL_S:
        return LEASE_TTL
    return timedelta(seconds=seconds)


def lease_until(lease: dict | None, now: datetime) -> datetime | None:
    """When a writer run lease lapses; None for no lease, a malformed one or a forged renewal."""
    if not lease:
        return None
    expires, renewed = parse_ts(lease.get("expires_at")), parse_ts(lease.get("renewed_at"))
    if expires and renewed and renewed <= now + LEASE_CLOCK_SKEW:
        return min(expires, renewed + lease_ttl())
    return None


def run_json(cmd: list[str], *, timeout: float = 60) -> object:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"{shlex.join(cmd[:4])}: {exc}") from None
    if proc.returncode != 0:
        raise CheckError(f"{shlex.join(cmd[:4])} exit {proc.returncode}: {short(proc.stderr or proc.stdout, 300)}")
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CheckError(f"{shlex.join(cmd[:4])}: output is not JSON") from None


# --- Multica -------------------------------------------------------------------------------


def multica(argv: list[str], *args: str) -> object:
    return run_json([*argv, *args, "--output", "json"])


def issue_status_at(issue: dict, changes: list[dict], now: datetime) -> tuple[str | None, datetime | None]:
    """Rebuild an issue's status (and since when) at ``now`` from status_changed activities."""
    dated = sorted(
        ((ts, c) for c in changes if (ts := parse_ts(c.get("created_at")))), key=lambda item: item[0]
    )
    status = issue.get("status")
    if dated:
        status = (dated[0][1].get("details") or {}).get("from") or status
    since = parse_ts(issue.get("created_at"))
    for ts, change in dated:
        if ts > now:
            break
        status = (change.get("details") or {}).get("to") or status
        since = ts
    return status, since


def load_checkpoint(value: object) -> dict | None:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


def check_multica(args: argparse.Namespace, now: datetime) -> tuple[dict, list[dict]]:
    argv = shlex.split(args.multica_bin)
    ap = args.autopilot_id
    runs = multica(argv, "autopilot", "runs", ap, "--limit", str(args.runs_limit))
    runs = [r for r in (runs.get("runs") or []) if (ts := parse_ts(r.get("created_at"))) and ts <= now]
    runs.sort(key=lambda r: parse_ts(r["created_at"]))

    issues: dict[str, dict] = {}
    assignee = (multica(argv, "autopilot", "get", ap).get("autopilot") or {}).get("assignee_id")
    if assignee:  # one listing carries status and metadata for every run issue
        offset = 0
        for _page in range(20):
            page = multica(argv, "issue", "list", "--assignee-id", assignee,
                           "--limit", "100", "--offset", str(offset))
            batch = page.get("issues") or []
            issues.update((i["id"], i) for i in batch if isinstance(i, dict) and i.get("id"))
            if not page.get("has_more") or not batch:
                break
            offset += len(batch)
    for run in runs:  # reassigned issues are not in the assignee listing
        issue_id = run.get("issue_id")
        if issue_id and issue_id not in issues:
            issues[issue_id] = multica(argv, "issue", "get", issue_id)
    run_issues = {r["issue_id"]: issues[r["issue_id"]] for r in runs if r.get("issue_id") in issues}

    alerts: list[dict] = []
    newest = None
    for issue in run_issues.values():
        for key in args.checkpoint_key:
            checkpoint = load_checkpoint((issue.get("metadata") or {}).get(key))
            completed = parse_ts(checkpoint.get("completed_at")) if checkpoint else None
            if completed and completed <= now and (newest is None or completed > newest[0]):
                newest = (completed, key, issue)
    if newest is None:
        checkpoint_fact = None
        if args.checkpoint_key:  # none with --no-checkpoint
            alerts.append(alert("multica", "checkpoint_missing",
                                f"最近 {len(runs)} 个 run 的 issue 里没有 {'/'.join(args.checkpoint_key)} checkpoint"))
    else:
        completed, key, issue = newest
        checkpoint_fact = {"key": key, "issue": issue.get("identifier") or issue["id"],
                           "completed_at": iso(completed), "age_hours": age_h(now, completed)}
        if checkpoint_fact["age_hours"] > args.checkpoint_max_age_hours:
            alerts.append(alert("multica", f"checkpoint_stale:{iso(completed)}",
                                f"checkpoint 已 {checkpoint_fact['age_hours']}h 未推进（{checkpoint_fact['issue']} "
                                f"completed_at {iso(completed)}，阈值 {args.checkpoint_max_age_hours:g}h）"))

    states: dict[str, tuple[str | None, datetime | None]] = {}
    for issue_id, issue in run_issues.items():
        changed = max(filter(None, (parse_ts(issue.get("updated_at")), parse_ts(issue.get("last_activity_at")))),
                      default=None)
        if issue.get("status") in STUCK_ISSUE_STATUSES or (changed and changed > now):
            changes = multica(argv, "issue", "timeline", issue_id, "--action", "status_changed")
            states[issue_id] = issue_status_at(issue, changes if isinstance(changes, list) else [], now)
        else:
            states[issue_id] = (issue.get("status"), None)

    def name(issue_id: str) -> str:
        return run_issues[issue_id].get("identifier") or issue_id[:8]

    stuck_issues = []
    for issue_id, (status, since) in states.items():
        age = age_h(now, since)
        if status in STUCK_ISSUE_STATUSES and age is not None and age > args.stuck_hours:
            stuck_issues.append({"issue": name(issue_id), "status": status, "since": iso(since), "age_hours": age})
            alerts.append(alert("multica", f"issue_stuck:{issue_id}:{status}",
                                f"{name(issue_id)} 停在 {status} 已 {age}h（阈值 {args.stuck_hours:g}h）"))

    stuck_runs = []
    for run in runs:
        created, completed = parse_ts(run["created_at"]), parse_ts(run.get("completed_at"))
        if completed is not None and completed <= now:
            continue
        status = run.get("status") if completed is None else "issue_created"  # replay: not yet terminal
        issue_state = states.get(run.get("issue_id"), (None, None))[0]
        age = age_h(now, created)
        if age > args.stuck_hours and issue_state not in CLOSED_ISSUE_STATUSES:
            label = name(run["issue_id"]) if run.get("issue_id") in run_issues else run["id"][:8]
            stuck_runs.append({"run": run["id"], "issue": label, "status": status, "age_hours": age})
            alerts.append(alert("multica", f"run_stuck:{run['id']}",
                                f"autopilot run（{label}）停在 {status} 已 {age}h（阈值 {args.stuck_hours:g}h）"))

    latest_fact = None
    if not runs:
        alerts.append(alert("multica", "runs_missing", f"autopilot {ap[:8]} 没有任何 run"))
    else:
        latest = runs[-1]
        created, completed = parse_ts(latest["created_at"]), parse_ts(latest.get("completed_at"))
        terminal = completed is not None and completed <= now
        status = latest.get("status") if terminal or completed is None else "issue_created"
        label = name(latest["issue_id"]) if latest.get("issue_id") in run_issues else latest["id"][:8]
        latest_fact = {"run": latest["id"], "issue": label, "created_at": iso(created), "status": status,
                       "age_hours": age_h(now, created),
                       "failure_reason": latest.get("failure_reason") if terminal else None}
        if latest_fact["age_hours"] > args.run_max_age_hours:
            alerts.append(alert("multica", f"run_overdue:{latest['id']}",
                                f"autopilot 已 {latest_fact['age_hours']}h 没有新 run"
                                f"（阈值 {args.run_max_age_hours:g}h）"))
        # A failed run that a later checkpoint closed out (manual recovery on the same issue) is healthy.
        if status == "failed" and not (newest and newest[0] >= created):
            alerts.append(alert("multica", f"latest_run_failed:{latest['id']}",
                                f"最新 autopilot run（{label}，{iso(created)}）失败且之后无新 checkpoint："
                                f"{short(latest.get('failure_reason'), 60) or '无原因'}"))

    facts = {"autopilot": ap, "runs_checked": len(runs), "latest_run": latest_fact, "checkpoint": checkpoint_fact,
             "stuck_issues": stuck_issues, "stuck_runs": stuck_runs}
    return facts, alerts


# --- maintain ledger -----------------------------------------------------------------------


def pending_since(entry: dict) -> datetime | None:
    """Earliest evidence of the entry: its first job or the frozen evidence file's mtime."""
    stamps = [parse_ts(job.get("created")) for stage in ("ingest", "audit")
              for job in entry.get(stage) or [] if isinstance(job, dict)]
    frozen = entry.get("path")
    if isinstance(frozen, str) and frozen:
        try:
            stamps.append(datetime.fromtimestamp(Path(frozen).stat().st_mtime, UTC))
        except OSError:
            pass
    return min(filter(None, stamps), default=None)


def check_ledger(args: argparse.Namespace, now: datetime) -> tuple[dict, list[dict]]:
    path = Path(args.ledger).expanduser()
    if path.is_dir():
        path = path / "state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CheckError(f"cannot read ledger {path}: {exc}") from None
    sources = state.get("sources") if isinstance(state, dict) else None
    if not isinstance(sources, list):
        raise CheckError(f"ledger {path} has no sources list")

    counts: dict[str, int] = {}
    open_entries, alerts = [], []
    for entry in sources:
        status = entry.get("status") or "pending"
        counts[status] = counts.get(status, 0) + 1
        if status in ("done", "superseded", "dropped"):
            continue
        identity, sha = str(entry.get("identity")), str(entry.get("sha256") or "")[:12]
        since = pending_since(entry)
        row = {"identity": identity, "sha256": sha, "status": status, "since": iso(since),
               "age_hours": age_h(now, since), "retry_at": (entry.get("retry") or {}).get("after"),
               "submitting": entry.get("submitting"), "error": short(entry.get("error"), 200) or None}
        open_entries.append(row)
        if status == "needs_repair":
            alerts.append(alert("ledger", f"ledger_needs_repair:{identity}@{sha}",
                                f"ledger {identity} 需要人工修复：{short(entry.get('error'), 60) or status}"))
        elif row["age_hours"] is not None and row["age_hours"] > args.pending_max_age_hours:
            alerts.append(alert("ledger", f"ledger_pending_stale:{identity}@{sha}",
                                f"ledger {identity} 已 pending {row['age_hours']}h"
                                f"（阈值 {args.pending_max_age_hours:g}h）"))
    open_entries.sort(key=lambda r: r["since"] or "")
    facts = {"path": str(path), "counts": counts, "open": open_entries,
             "writer_retry_after": (state.get("writer_retry") or {}).get("after")}
    return facts, alerts


# --- writer host ---------------------------------------------------------------------------


def check_bundle(bundle: Path, args: argparse.Namespace, now: datetime) -> tuple[dict, list[dict]]:
    name = bundle.name
    check = f"writer:{name}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(bundle), "log", "-1", f"--before={iso(now)}", "--format=%H %cI", "--", "."],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CheckError(f"git log in {bundle}: {exc}") from None
    if proc.returncode != 0:
        raise CheckError(f"git log in {bundle} exit {proc.returncode}: {short(proc.stderr, 300)}")
    alerts = []
    commit, _, committed_at = proc.stdout.strip().partition(" ")
    committed = parse_ts(committed_at)
    commit_fact = {"commit": commit[:12] or None, "committed_at": iso(committed), "age_hours": age_h(now, committed)}
    if committed is None:
        alerts.append(alert(check, f"bundle_commit_missing:{name}", f"writer {name}：bundle 没有任何提交"))
    elif commit_fact["age_hours"] > args.commit_max_age_hours:
        alerts.append(alert(check, f"bundle_commit_stale:{name}:{commit[:12]}",
                            f"writer {name}：bundle 已 {commit_fact['age_hours']}h 没有新提交"
                            f"（{commit[:12]}，阈值 {args.commit_max_age_hours:g}h）"))

    jobs_dir = bundle / ".okf" / "jobs"
    if not jobs_dir.is_dir():
        raise CheckError(f"job directory {jobs_dir} does not exist")
    jobs, unreadable = [], 0
    for path in sorted(jobs_dir.glob("*.json")):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            unreadable += 1
            continue
        if isinstance(job, dict) and (created := parse_ts(job.get("created"))) and created <= now:
            jobs.append((created, job))

    def subject(job: dict) -> tuple:
        kind = job.get("kind", "ingest")
        return kind, job.get("parent_job") if kind == "audit" else job.get("sha256")

    def resolves(later: dict, job: dict) -> bool:
        if subject(later) == subject(job):
            return True
        # ai-wiki maintain supersedes an unfinished older version of a source identity (the
        # ingest title) with a newer one; that newer version's success resolves the old failure.
        title = job.get("title")
        return (job.get("kind", "ingest") == "ingest" and later.get("kind", "ingest") == "ingest"
                and isinstance(title, str) and bool(title.strip()) and later.get("title") == title)

    def work_items(job: dict) -> list[str]:
        raw = job.get("work_items")
        if not isinstance(raw, list) or not raw:
            return []
        if not all(isinstance(item, str) and bool(item.strip()) for item in raw):
            return []
        return raw

    # Changeset ingests carry work_items and no title; repacking a failed changeset changes its
    # sha256. Index done/in-flight ingests by work item so a failed changeset resolves once every
    # one of its work items is covered by at least one later ingest (single batch or split retries).
    ingests_by_item: dict[str, list[tuple[datetime, str, dict]]] = {}
    for c, j in jobs:
        if j.get("kind", "ingest") != "ingest" or j.get("status") not in ("done", "queued", "running"):
            continue
        jid = str(j.get("id") or "")
        for item in dict.fromkeys(work_items(j)):
            ingests_by_item.setdefault(item, []).append((c, jid, j))
    for entries in ingests_by_item.values():
        entries.sort(key=lambda entry: (entry[0], entry[1]))

    def resolve_by_work_items(created: datetime, job: dict) -> dict | None:
        if job.get("kind", "ingest") != "ingest":
            return None
        items = work_items(job)
        if not items:
            return None
        hits: list[tuple[datetime, str, dict]] = []
        for item in dict.fromkeys(items):
            hit = next((entry for entry in ingests_by_item.get(item, ()) if entry[0] > created), None)
            if hit is None:
                return None
            hits.append(hit)
        return max(hits, key=lambda entry: (entry[0], entry[1]))[2]

    counts: dict[str, int] = {}
    for _created, job in jobs:
        counts[str(job.get("status"))] = counts.get(str(job.get("status")), 0) + 1
    window_start = now - timedelta(hours=args.failed_window_hours)
    # An unretried failure keeps alerting after it leaves the listing window; otherwise it would
    # silently drop out and read as a recovery while nothing was fixed.
    alert_start = now - timedelta(hours=max(args.failed_window_hours, args.unresolved_failure_hours))
    # An admin revert leaves nothing of a changeset to audit: it settles that audit's failures.
    reverted = {changeset: j for _c, j in jobs if j.get("kind") == "revert" and j.get("status") == "done"
                and isinstance(j.get("reverted"), list) for changeset in j["reverted"] if isinstance(changeset, str)}
    failed = []
    for created, job in jobs:
        finished = parse_ts(job.get("finished")) or created
        if job.get("status") != "failed" or not alert_start <= finished <= now:
            continue
        # A later attempt on the same source (ingest), a newer version of the same source identity
        # (ingest title), full work_items coverage (changeset ingest), or the same parent (audit)
        # that is done or in flight resolves it.
        retry = next((j for c, j in jobs if c > created and resolves(j, job)
                      and j.get("status") in ("done", "queued", "running")), None)
        if retry is None:
            retry = resolve_by_work_items(created, job)
        if retry is None and job.get("kind") == "audit" and isinstance(job.get("parent_job"), str):
            retry = reverted.get(job["parent_job"])
        failure = job.get("failure") if isinstance(job.get("failure"), dict) else {}
        row = {"id": job.get("id"), "kind": job.get("kind", "ingest"), "finished": iso(finished),
               "class": failure.get("class"), "error": short(job.get("error"), 120),
               "resolved_by": retry.get("id") if retry else None}
        if finished >= window_start:
            failed.append(row)
        if retry is None:
            reason = row["class"] or short(job.get("error"), 60) or "unknown"
            alerts.append(alert(check, f"job_failed:{name}:{row['id']}",
                                f"writer {name}：{row['kind']} job {row['id']} 于 {row['finished']} 失败且未重试成功"
                                f"（{reason}）"))

    queued = sorted(created for created, job in jobs if job.get("status") == "queued")
    # The writer holds queued Codex audits back while a maintainer run holds its lease (design
    # §2.6). Such an audit is not stuck until the lease lapses, and its wait counts from then.
    until = lease_until(read_json(bundle / ".okf" / "maint" / "lease-maintainer.json"), now)
    stuck = []
    for created, job in jobs:
        status = job.get("status")
        if status not in ("queued", "running"):
            continue
        since = (parse_ts(job.get("started")) or created) if status == "running" else created
        if status == "queued" and job.get("kind") == "audit" and until is not None:
            if now < until:
                continue
            since = max(since, until)
        age = age_h(now, since)
        if age > args.stuck_hours:
            stuck.append({"id": job.get("id"), "status": status, "age_hours": age})
            alerts.append(alert(check, f"job_stuck:{name}:{job.get('id')}:{status}",
                                f"writer {name}：job {job.get('id')} 停在 {status} 已 {age}h"
                                f"（阈值 {args.stuck_hours:g}h）"))
    facts = {"bundle": str(bundle), "last_commit": commit_fact, "jobs": len(jobs), "unreadable_jobs": unreadable,
             "status_counts": counts, "queue_depth": len(queued), "maintainer_lease_until": iso(until),
             "oldest_queued_age_hours": age_h(now, queued[0]) if queued else None, "stuck_jobs": stuck,
             "failed_in_window": failed, "failed_window_hours": args.failed_window_hours,
             "unresolved_failure_hours": args.unresolved_failure_hours}
    return facts, alerts


# --- maintainer queue ----------------------------------------------------------------------


def check_disk(bundle: Path, args: argparse.Namespace) -> tuple[dict, list[dict]]:
    """Free space on the bundle's filesystem: commits and frozen sources fail once it is full."""
    try:
        free = shutil.disk_usage(bundle).free / 1024 ** 3
    except OSError as exc:
        raise CheckError(f"cannot stat {bundle}: {exc}") from None
    alerts = []
    if free < args.min_free_gb:
        alerts.append(alert(f"disk:{bundle.name}", f"disk_low:{bundle.name}",
                            f"writer {bundle.name}：所在磁盘只剩 {free:.1f}G（阈值 {args.min_free_gb:g}G）"))
    return {"path": str(bundle), "free_gb": round(free, 1)}, alerts


def maint_item_ok(item: dict | None, item_id: str) -> bool:
    """The writer's own item check (maint_state._valid), plus a created_at the watchdog can age."""
    if not item or item.get("id") != item_id or not all(
            isinstance(item.get(key), kind) for key, kind in MAINT_FIELDS.items()):
        return False
    attempts = item["attempts"]
    return (isinstance(item["origin"].get("kind"), str)
            and all(isinstance(f, dict) and isinstance(f.get("name"), str) and isinstance(f.get("bytes"), int)
                    and isinstance(f.get("sha256"), str) and SHA256.fullmatch(f["sha256"]) for f in item["files"])
            and all(isinstance(v, dict) for v in item["versions"])
            and isinstance(attempts.get("started"), int) and isinstance(attempts.get("counted"), int)
            and isinstance(attempts.get("history"), list) and all(isinstance(h, dict) for h in attempts["history"])
            and isinstance(item.get("resolution") or {}, dict) and isinstance(item.get("reopened", []), list)
            and parse_ts(item["created_at"]) is not None)


def check_maint(bundle: Path, args: argparse.Namespace, now: datetime) -> tuple[dict, list[dict]]:
    """The writer's maintainer queue in <bundle>/.okf/maint (service/maint_state.py), design §7 SLOs.
    Until the bundle's cursors are seeded the directory is missing or holds no cursor: that is
    quiet, not an error."""
    name, root = bundle.name, bundle / ".okf" / "maint"
    check = f"maint:{name}"
    try:
        dirs = sorted((root / "items").iterdir()) if (root / "items").is_dir() else []
    except OSError as exc:
        raise CheckError(f"cannot list {root / 'items'}: {exc}") from None
    items, corrupt, alerts = [], [], []
    for path in dirs:
        if not MAINT_ITEM.fullmatch(path.name) or not (path / "item.json").exists():
            continue  # an interrupted create, which the writer ignores too
        item = read_json(path / "item.json")
        if maint_item_ok(item, path.name):
            items.append(item)
            continue
        # The writer skips it (maint next, maint status) and its admin routes answer 500
        # item_corrupt: the item has left the queue, which must not read as a recovery.
        corrupt.append(path.name)
        alerts.append(alert(check, f"maint_item_corrupt:{name}:{path.name}",
                            f"maint {name}：条目 {path.name} 的 item.json 已损坏，writer 不再处理它"))

    counts, needs_human, ready, members = {}, [], [], []
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
        if item["status"] == "needs_human":
            resolution = item.get("resolution") if isinstance(item.get("resolution"), dict) else {}
            why = "/".join(str(v) for v in (resolution.get("reason"), resolution.get("class")) if v) or "无原因"
            needs_human.append({"id": item["id"], "topic_key": item.get("topic_key"), "since": item.get("updated_at"),
                                "reason": why})
            alerts.append(alert(check, f"maint_needs_human:{name}:{item['id']}",
                                f"maint {name}：条目 {item['id']}（{short(item.get('topic_key'), 50)}）"
                                f"转为 needs_human：{why}"))
        elif item["status"] == "ready":
            # The wait restarts when the item last came back to ready: an owner retry (reopened),
            # an attempt that handed it back (attempts.history), or a new build re-admitting an
            # attempt-capped item (build_retry, which only updated_at dates). Merged evidence
            # alone does not restart it.
            stamps = [parse_ts(item["created_at"])]
            stamps += [parse_ts(r.get("at")) for r in item.get("reopened") or [] if isinstance(r, dict)]
            stamps += [parse_ts(h.get("at")) for h in item["attempts"]["history"]]
            if item.get("build_retry"):
                stamps.append(parse_ts(item.get("updated_at")))
            ready.append((max(filter(None, stamps)), item["id"]))
            if item["origin"]["kind"] == MEMBER_ORIGIN:
                members.append(ready[-1])
    ready.sort()
    members.sort()
    stale = [(since, item_id) for since, item_id in ready if age_h(now, since) > args.ready_max_age_hours]
    if stale:
        # The key carries the size bucket, so a backlog that keeps growing pages again at each
        # doubling instead of once; the same bucket stays deduplicated.
        bucket = next((b for b in reversed(READY_BUCKETS) if len(stale) >= b), 1)
        alerts.append(alert(check, f"maint_ready_stale:{name}:{bucket}",
                            f"maint {name}：{len(stale)} 个条目 ready 超过 {args.ready_max_age_hours:g}h"
                            f"（最老 {stale[0][1]}，已 {age_h(now, stale[0][0])}h）"))
    late = [(since, item_id) for since, item_id in members if age_h(now, since) > args.member_ready_max_age_hours]
    if late:  # design §7: a member waits one daily run at most
        alerts.append(alert(check, f"maint_member_ready_stale:{name}",
                            f"maint {name}：{len(late)} 个成员投递 ready 超过 {args.member_ready_max_age_hours:g}h"
                            f"（最老 {late[0][1]}，已 {age_h(now, late[0][0])}h）"))

    cursors: dict[str, dict | None] = {}
    for cursor in MAINT_CURSORS:
        path = root / "cursors" / f"{cursor}.json"
        if not path.exists():
            cursors[cursor] = None  # this collector has not run yet: nothing can fall behind
            continue
        record = read_json(path) or {}
        updated = parse_ts(record.get("updated_at"))
        # The repos collector rewrites its cursor even when a repository could not be read; that
        # repository keeps its old row marked stale_since, so it has not advanced since then.
        rows = record.get("value") if cursor == "repos" and isinstance(record.get("value"), dict) else {}
        failing = sorted((ts, remote) for remote, row in rows.items()
                         if isinstance(row, dict) and (ts := parse_ts(row.get("stale_since"))))
        since = min(updated, failing[0][0]) if updated and failing else updated
        cursors[cursor] = {"updated_at": iso(updated), "age_hours": age_h(now, since),
                           "stale_repos": [remote for _ts, remote in failing]}
        if updated is None:
            alerts.append(alert(check, f"maint_cursor_stale:{name}:{cursor}",
                                f"maint {name}：{cursor} 游标文件无法读取（{path}）"))
        elif cursors[cursor]["age_hours"] > args.cursor_max_age_hours:
            where = (f"{len(failing)} 个仓库未能扫描，最老 {failing[0][1]} 自 {iso(since)} 起" if since < updated
                     else iso(updated))
            alerts.append(alert(check, f"maint_cursor_stale:{name}:{cursor}",
                                f"maint {name}：{cursor} 游标已 {cursors[cursor]['age_hours']}h 未推进"
                                f"（{where}，阈值 {args.cursor_max_age_hours:g}h）"))

    leases: dict[str, dict | None] = {}
    for role in MAINT_ROLES:
        lease = read_json(root / f"lease-{role}.json")
        until = lease_until(lease, now)
        acquired = parse_ts(lease.get("acquired_at")) if lease else None
        leases[role] = lease and {"run": lease.get("run"), "holder": lease.get("holder"),
                                  "acquired_at": iso(acquired), "until": iso(until),
                                  "active": until is not None and now < until}
        if until is None:
            continue  # no lease, or one the writer would not honour either
        # One condition for as long as the file names this run: `maint end` deletes it and the
        # next `maint begin` rewrites it. A dead run's lease stays live up to the lease TTL
        # (45 m default) after its last renewal, so its lapse alone must not read as a recovery.
        run, held = lease.get("run"), age_h(now, acquired or parse_ts(lease.get("renewed_at")))
        if held > args.stuck_hours:
            state = (f"有效至 {iso(until)}，最后续期 {iso(parse_ts(lease.get('renewed_at')))}" if now < until
                     else f"于 {iso(until)} 过期，没有 maint end，也没有新 run 接手")
            alerts.append(alert(check, f"maint_lease_stuck:{name}:{role}:{run}",
                                f"maint {name}：run {run} 持有 {role} lease 已 {held}h"
                                f"（阈值 {args.stuck_hours:g}h），{state}"))

    oldest = ready[0] if ready else None
    facts = {"path": str(root), "items": counts, "corrupt_items": corrupt, "needs_human": needs_human,
             "oldest_ready": oldest and {"id": oldest[1], "since": iso(oldest[0]), "age_hours": age_h(now, oldest[0])},
             "ready_stale": len(stale), "member_ready_stale": len(late), "cursors": cursors, "leases": leases}
    return facts, alerts


# --- external audit backlog ----------------------------------------------------------------


def check_audit(name: str, args: argparse.Namespace, now: datetime) -> tuple[dict, list[dict]]:
    """The writer's external audit backlog (design §5.2: alert past 72h), from GET /maint/status.
    It is derived from Git and review receipts, never stored, so only the writer can report it.
    Quiet while the writer runs Codex audits: those are writer jobs, which --bundle checks."""
    url = f"{args.writer_url.rstrip('/')}/maint/status?{urllib.parse.urlencode({'bundle': name})}"
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {args.writer_token}"})
    try:
        # 120 s: the writer derives the backlog per call (21-28 s with a maintainer run live on
        # 2026-11-20; 30 s timed out on 2026-11-18). The unit's TimeoutStartSec bounds the whole run.
        with urllib.request.urlopen(request, timeout=STATUS_TIMEOUT_S) as response:  # noqa: S310 - an operator-set URL
            status = json.loads(response.read())
    except (OSError, ValueError) as exc:  # HTTPError and URLError are OSErrors
        raise CheckError(f"GET /maint/status?bundle={name}: {short(exc, 160)}") from None
    audit = status.get("audit") if isinstance(status, dict) else None
    if not isinstance(audit, dict):
        raise CheckError(f"GET /maint/status?bundle={name} has no audit section")
    oldest = parse_ts(audit.get("oldest_finished"))
    facts = {"mode": audit.get("mode"), "pending": audit.get("pending"), "oldest": iso(oldest),
             "age_hours": age_h(now, oldest), "seed": audit.get("seed"),
             "triage": status.get("triage")}  # the skips the auditor re-checks: counted, no alert yet
    alerts: list[dict] = []
    if audit.get("mode") != "external":
        return facts, alerts
    if audit.get("error"):
        alerts.append(alert(f"audit:{name}", f"audit_backlog_error:{name}",
                            f"audit {name}：writer 推导不出审计 backlog：{short(audit['error'], 80)}"))
    elif oldest is not None and facts["age_hours"] > args.audit_max_age_hours:
        alerts.append(alert(f"audit:{name}", f"audit_backlog_stale:{name}",
                            f"audit {name}：{audit.get('pending')} 个概念待审，最老的自 {iso(oldest)} 起已等 "
                            f"{facts['age_hours']}h（阈值 {args.audit_max_age_hours:g}h），auditor 可能没在运行"))
    return facts, alerts


# --- notification --------------------------------------------------------------------------


def render(kind: str, label: str, result: dict, previous: dict) -> str:
    title = "【AI Wiki 维护恢复】" if kind == "recovery" else "【AI Wiki 维护告警】"
    lines = [f"{title}{label}".rstrip()]
    if kind == "recovery":
        lines.append(f"之前的告警已全部解除（始于 {previous.get('alerting_since') or '未知'}）。")
    else:
        items = [a["message"] for a in result["alerts"]]
        items += [f"检查失败 {e['check']}：{short(e['error'], 100)}" for e in result["errors"]]
        lines += [f"{i}. {text}" for i, text in enumerate(items[:MAX_MESSAGE_LINES], 1)]
        if len(items) > MAX_MESSAGE_LINES:
            lines.append(f"……另有 {len(items) - MAX_MESSAGE_LINES} 条，详见 watchdog JSON 输出")
    lines.append(f"检查时间 {result['now']}")
    return "\n".join(lines)


def cst(value: str | None) -> str:
    """UTC ISO timestamp -> short Beijing time for people reading the card."""
    ts = parse_ts(value) if value else None
    return ts.astimezone(CST).strftime("%m-%d %H:%M") if ts else "未知"


def _card_line(message: str) -> str:
    return _ISO.sub(lambda m: cst(m.group(1)), message)


def render_card(kind: str, label: str, result: dict, previous: dict) -> dict:
    """A Feishu interactive card (schema 2.0) for an alert or recovery."""
    now = result["now"]
    footer = f"{label or 'watchdog'} · 检查于 {cst(now)}（北京时间） · 同一组告警只在变化时推送"
    if kind == "recovery":
        since = previous.get("alerting_since")
        start, end = parse_ts(since) if since else None, parse_ts(now)
        lasted = f"约 {round((end - start).total_seconds() / 3600, 1)} 小时" if start and end else "未知时长"
        keys = previous.get("keys") or []
        elements = [
            {"tag": "markdown",
             "content": f"**此前 {len(keys)} 项告警已全部解除**\n持续{lasted}（{cst(since)} → {cst(now)}）"},
            {"tag": "hr"},
            {"tag": "markdown", "content": "**已解除**\n" + "\n".join(f"- `{k}`" for k in keys[:MAX_MESSAGE_LINES])
             + (f"\n- ……另有 {len(keys) - MAX_MESSAGE_LINES} 项" if len(keys) > MAX_MESSAGE_LINES else "")},
        ]
        header = {"title": "✅ AI Wiki 维护已恢复", "template": "green"}
    else:
        items = [(a["key"], a["message"]) for a in result["alerts"]]
        items += [(f"error:{e['check']}", f"{e['check']}：{short(e['error'], 100)}") for e in result["errors"]]
        old = set(previous.get("keys") or [])
        items.sort(key=lambda item: item[0] in old)  # what changed leads its group, never cut off
        since = previous.get("alerting_since") if previous.get("fingerprint") else now
        elements = [{"tag": "markdown", "content": f"**{len(items)} 项需要关注** · 首次发现 {cst(since)}"}]
        shown = 0
        for prefixes, title, hint in CARD_GROUPS + (((), "其他", ""),):
            group = [m for k, m in items if (k.startswith(prefixes) if prefixes else
                                            not any(k.startswith(p) for g in CARD_GROUPS for p in g[0]))]
            group = group[:max(0, MAX_MESSAGE_LINES - shown)]
            if not group:
                continue
            shown += len(group)
            text = f"**{title}**\n" + "\n".join(f"- {_card_line(m)}" for m in group)
            if hint:
                text += f"\n<font color='grey'>处理：{hint}</font>"
            elements += [{"tag": "hr"}, {"tag": "markdown", "content": text}]
        if len(items) > shown:
            elements.append({"tag": "markdown", "content": f"……另有 {len(items) - shown} 项，详见 watchdog JSON 输出"})
        elements.append({"tag": "button", "text": {"tag": "plain_text", "content": "处理指南"}, "type": "default",
                         "behaviors": [{"type": "open_url", "default_url": RUNBOOK_URL}]})
        header = {"title": "🚨 AI Wiki 维护告警", "template": "red"}
    elements.append({"tag": "markdown", "content": f"<font color='grey'>{footer}</font>", "text_size": "notation"})
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": header["title"]},
                   "subtitle": {"tag": "plain_text", "content": label or "AI Wiki watchdog"},
                   "template": header["template"]},
        "body": {"elements": elements},
    }


def redact(text: str, *secrets: str | None) -> str:
    for secret in filter(None, secrets):
        text = text.replace(secret, "<redacted>")
    return text


def post_feishu(url: str, secret: str | None, text: str, card: dict | None = None) -> str:
    """Post the card; if Feishu rejects the card itself, fall back to the plain-text alert."""
    if card is not None:
        try:
            _post_feishu(url, secret, {"msg_type": "interactive", "card": card})
            return "card"
        except CheckError as exc:
            if "rejected the message" not in str(exc) or re.search(r"code 190(?:21|22|24)\b", str(exc)):
                raise  # transport or signature failures would hit the text message too
    _post_feishu(url, secret, {"msg_type": "text", "content": {"text": text}})
    return "text"


def _post_feishu(url: str, secret: str | None, body: dict) -> None:
    if secret:  # Feishu custom bot signature: HMAC-SHA256 keyed by "timestamp\nsecret" over an empty message
        stamp = str(int(time.time()))
        digest = hmac.new(f"{stamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
        body.update(timestamp=stamp, sign=base64.b64encode(digest).decode())
    try:  # Request() itself raises ValueError for a malformed URL
        request = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(),
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            reply = json.loads(response.read() or b"{}")
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        reason = redact(str(getattr(exc, "reason", exc)), url, secret)  # never echo the webhook URL
        raise CheckError(f"feishu webhook failed: {type(exc).__name__}: {reason}") from None
    if not isinstance(reply, dict):
        raise CheckError(f"feishu webhook returned an unexpected reply: {short(json.dumps(reply), 120)}")
    code = reply.get("code", reply.get("StatusCode", 0))
    if code != 0:
        raise CheckError(f"feishu webhook rejected the message: code {code} {short(reply.get('msg'), 120)}")


def _announced(key: str, previous: list[str]) -> str:
    """A size-bucketed key (``maint_ready_stale:<bundle>:<bucket>``) keeps the highest bucket
    already announced while it stays alerting, so a shrinking backlog does not page as a new
    alert and a count around a boundary does not page twice; only a higher bucket pages."""
    stem, _, bucket = key.rpartition(":")
    if not stem.startswith("maint_ready_stale:") or not bucket.isdigit():
        return key
    seen = [int(b) for k in previous for s, _, b in [k.rpartition(":")] if s == stem and b.isdigit()]
    return f"{stem}:{max([int(bucket), *seen])}"


def notify(args: argparse.Namespace, result: dict) -> dict:
    keys = sorted([a["key"] for a in result["alerts"]] + [f"error:{e['check']}" for e in result["errors"]])
    state_path = Path(args.state_file).expanduser() if args.state_file else None
    previous: dict = {}
    if state_path:
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            previous = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            pass  # missing or unreadable state: re-announce rather than stay silent
    keys = sorted(_announced(key, previous.get("keys") or []) for key in keys)
    fingerprint = hashlib.sha256("\n".join(keys).encode()).hexdigest()[:16] if keys else None
    if fingerprint == previous.get("fingerprint"):
        action = "unchanged"
    elif fingerprint:
        action = "alert"
    else:
        action = "recovery" if previous.get("fingerprint") else "none"
    outcome: dict = {"fingerprint": fingerprint, "action": action, "sent": False}
    if action in ("alert", "recovery") and args.feishu_webhook:
        try:
            outcome["format"] = post_feishu(args.feishu_webhook, args.feishu_secret,
                                            render(action, args.label, result, previous),
                                            render_card(action, args.label, result, previous))
        except CheckError as exc:
            outcome["error"] = str(exc)
            return outcome  # keep the old state so the next run retries the message
        outcome["sent"] = True
    if state_path:
        alerting_since = previous.get("alerting_since") if previous.get("fingerprint") else result["now"]
        new_state = {"fingerprint": fingerprint, "keys": keys, "updated_at": result["now"],
                     "alerting_since": alerting_since if fingerprint else None}
        try:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = state_path.with_name(f".{state_path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, state_path)
        except OSError as exc:  # dedup cannot advance: surface it as an error (exit 2), not as an alert
            outcome["error"] = f"cannot write state file {state_path}: {exc}"
    return outcome


# --- entry point ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_argument_group("checks")
    g.add_argument("--multica", action="store_true", help="check the Multica autopilot, issues and checkpoint")
    g.add_argument("--ledger", help="maintain state.json, or the state directory that holds it")
    g.add_argument("--bundle", action="append", default=[], help="writer bundle directory (repeatable)")
    g.add_argument("--writer-url", help="the writer's base URL, e.g. http://127.0.0.1:8000: check each --bundle's "
                                        "external audit backlog (a read token in $AIWIKI_WATCHDOG_TOKEN)")
    m = p.add_argument_group("multica")
    m.add_argument("--autopilot-id", default=DEFAULT_AUTOPILOT)
    m.add_argument("--multica-bin", default="multica", help="command prefix, e.g. 'multica --profile prod'")
    m.add_argument("--runs-limit", type=int, default=30, help="autopilot runs to inspect (default 30)")
    m.add_argument("--no-checkpoint", action="store_true",
                   help="skip the checkpoint checks: the curating maintainer keeps its progress in the writer's "
                        "cursors, which --bundle watches")
    m.add_argument("--checkpoint-key", action="append",
                   help=f"issue metadata key (repeatable; default {DEFAULT_CHECKPOINT_KEY})")
    t = p.add_argument_group("thresholds (hours)")
    t.add_argument("--checkpoint-max-age-hours", type=float, default=30)
    t.add_argument("--run-max-age-hours", type=float, default=26, help="no new autopilot run for this long")
    t.add_argument("--stuck-hours", type=float, default=3, help="issues, runs, writer jobs and maint run leases")
    t.add_argument("--pending-max-age-hours", type=float, default=48)
    t.add_argument("--commit-max-age-hours", type=float, default=48)
    t.add_argument("--ready-max-age-hours", type=float, default=72, help="a maint item waiting in ready")
    t.add_argument("--member-ready-max-age-hours", type=float, default=24,
                   help="a member submission (maint item) waiting in ready")
    t.add_argument("--audit-max-age-hours", type=float, default=72, help="the oldest external audit backlog entry")
    t.add_argument("--cursor-max-age-hours", type=float, default=30,
                   help="a maint collector cursor that exists but has not advanced")
    t.add_argument("--failed-window-hours", type=float, default=24, help="writer failures listed in the output")
    t.add_argument("--min-free-gb", type=float, default=3, help="free space on each --bundle's filesystem (GB)")
    t.add_argument("--unresolved-failure-hours", type=float, default=168,
                   help="keep alerting on a writer failure with no later attempt for this long (default 7 days)")
    n = p.add_argument_group("notification")
    n.add_argument("--state-file", help="dedup state; required with --feishu-webhook")
    n.add_argument("--feishu-webhook", default=os.environ.get("AIWIKI_WATCHDOG_FEISHU_WEBHOOK"),
                   help="Feishu custom bot URL (default: $AIWIKI_WATCHDOG_FEISHU_WEBHOOK)")
    n.add_argument("--feishu-secret", default=os.environ.get("AIWIKI_WATCHDOG_FEISHU_SECRET"),
                   help="signing secret for bots with signature check (default: $AIWIKI_WATCHDOG_FEISHU_SECRET)")
    n.add_argument("--label", default=socket.gethostname(), help="shown in the message title (default: hostname)")
    p.add_argument("--now", help="evaluate at this RFC 3339 instant (historical replay; never notifies)")
    return p


def fail(now: datetime, error: str) -> int:
    print(json.dumps({"status": "error", "now": iso(now), "alerts": [],
                      "errors": [{"check": "watchdog", "error": error}]}, ensure_ascii=False, indent=2))
    return 2


def main(argv: list[str] | None = None) -> int:
    # Installed standalone under the host's python3. 3.10's fromisoformat rejects Multica's 5-digit
    # fractions (…:37.12345Z), so those timestamps would be skipped silently.
    if sys.version_info < (3, 11):  # noqa: UP036
        return fail(datetime.now(UTC), f"Python 3.11+ required, found {sys.version.split()[0]}")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return watch(parser, args)
    except Exception as exc:  # any crash must exit 2: exit 1 means "alert delivered" to systemd
        secrets = (args.feishu_webhook, args.feishu_secret)
        print(redact(traceback.format_exc(), *secrets), file=sys.stderr)
        return fail(datetime.now(UTC), redact(f"unexpected {type(exc).__name__}: {exc}", *secrets))


def watch(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    if not (args.multica or args.ledger or args.bundle):
        parser.error("enable at least one check: --multica, --ledger or --bundle")
    if args.feishu_webhook and not args.state_file:
        parser.error("--feishu-webhook requires --state-file for deduplication")
    args.writer_token = os.environ.get("AIWIKI_WATCHDOG_TOKEN")
    if args.writer_url and not (args.bundle and args.writer_token):
        parser.error("--writer-url checks each --bundle and needs a read token in $AIWIKI_WATCHDOG_TOKEN")
    now = datetime.now(UTC)
    if args.now:
        now = parse_ts(args.now)
        if now is None:
            parser.error("--now must be an RFC 3339 timestamp")
        if args.feishu_webhook or args.state_file:
            parser.error("--now is a dry replay; do not combine it with --feishu-webhook or --state-file")
    if args.no_checkpoint and args.checkpoint_key:
        parser.error("--no-checkpoint and --checkpoint-key exclude each other")
    args.checkpoint_key = [] if args.no_checkpoint else args.checkpoint_key or [DEFAULT_CHECKPOINT_KEY]

    result: dict = {"status": "ok", "now": iso(now), "alerts": [], "errors": [], "checks": {}}
    plan = []
    if args.multica:
        plan.append(("multica", lambda: check_multica(args, now)))
    if args.ledger:
        plan.append(("ledger", lambda: check_ledger(args, now)))
    for bundle in args.bundle:
        path = Path(bundle).expanduser().resolve()
        plan.append((f"writer:{path.name}", lambda path=path: check_bundle(path, args, now)))
        plan.append((f"maint:{path.name}", lambda path=path: check_maint(path, args, now)))
        plan.append((f"disk:{path.name}", lambda path=path: check_disk(path, args)))
        if args.writer_url:
            plan.append((f"audit:{path.name}", lambda path=path: check_audit(path.name, args, now)))
    for name, check in plan:
        try:
            facts, alerts = check()
        except CheckError as exc:
            result["errors"].append({"check": name, "error": str(exc)})
            continue
        except Exception as exc:  # unexpected data or a bug: report it and still run the other checks
            result["errors"].append({"check": name, "error": f"unexpected data: {type(exc).__name__}: {exc}"})
            continue
        result["checks"][name] = facts
        result["alerts"].extend(alerts)

    result["notify"] = notify(args, result)
    if result["errors"] or result["notify"].get("error"):
        result["status"] = "error"
    elif result["alerts"]:
        result["status"] = "alert"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"ok": 0, "alert": 1, "error": 2}[result["status"]]


if __name__ == "__main__":
    sys.exit(main())
