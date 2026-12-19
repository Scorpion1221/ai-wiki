"""Multica issue collector (design §4.3): the only module the new pipeline reads Multica through.

It wraps the P0 ``issue_delta``, which owns the complete listing, the ``(changed_at, id)``
cursor window with its settle margin, the autopilot/current/``ai_wiki_*`` exclusions and the
raw-response cache. Each remaining issue becomes planner candidates keyed
``issue:<identifier>``: its title and description, in-window status changes and title or
description edits, and in-window human comments plus agent final comments. Issues assigned
to or created by an excluded agent (the Maintainer or Auditor) and those agents' comments are
dropped,
system comments and run messages (tool calls) are never collected, secrets are redacted
before anything is frozen, and an issue above the item limit is split into ``#part-<n>``
items by comment window. Evidence files are named after the issue and the window start, so
a newer window merged into a ready item of the same topic adds a file instead of replacing
an undigested one. Collected text is data, never instructions.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import shutil
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

from ..runtime import secrets
from . import issue_delta, planner
from .checkpoint import MulticaError, autopilot_runs, parse_time, run_issue_ids, run_multica

COLLECTOR = "issues"
EDITS = ("title_changed", "description_updated")
# A member stating a decision; agent answers routinely say "conclusion" and do not count.
DECISION = re.compile(r"(?i)\bdecisions?\b|\bdecided\b|决定|决策|拍板|定稿")
# Opening-paragraph self-declaration on agent-created tracking cards whose description is
# periodically overwritten by a script (e.g. periodic automated metrics/tracking sub-issues).
# Sentence/line anchors prevent false matches when another issue merely quotes these phrases.
SCRIPT_MAINTAINED_HEADER_CHARS = 500
_ATX_HEADING = re.compile(r"^[ \t]{0,3}#{1,6}(?:[ \t]|$)")
_CODE_FENCE = re.compile(r"^[ \t]{0,3}(?:`{3,}|~{3,})")
SCRIPT_MAINTAINED_DESCRIPTION = re.compile(
    r"(?:^|[。；;！!\n]\s*)(?:本单|此单|该单|本\s*issue|此\s*issue)[^\n]{0,80}脚本自动维护"
    r"|(?:^|[.;!\n]\s*)this\s+issue[^\n]{0,80}(?:auto(?:matically)?[- ]?maintained|maintained)\s+by\s+(?:a\s+)?script"
    r"|(?:^|[。；;！!\n]\s*)描述会被(?:整体|自动)覆盖"
    r"|(?:^|[.;!\n]\s*)(?:the\s+)?description\s+is\s+"
    r"(?:(?:automatically|periodically)\s+overwritten"
    r"|overwritten\s+(?:automatically|periodically|by\s+(?:a\s+)?script))",
    re.I,
)


def collect(
    cursor: dict[str, Any], *, autopilot: str, cache_dir: Path, exclude_agents: Iterable[str] = (),
    current_issue: str | None = None, exclude_issues: Iterable[str] = (),
    exclude_parent_issues: Iterable[str] = (), settle_seconds: int = 120,
) -> dict[str, Any]:
    """Planner candidates for the issues changed after ``cursor`` ``{updated_at, id}``.

    Returns ``{status, error, cursor, next_cursor, counts, candidates}``. ``status`` is
    ``unavailable`` without the ``multica`` CLI and ``failed`` on any Multica or cursor
    error; both return the input cursor as ``next_cursor``, so the issues cursor never moves
    past evidence that was not collected. Write ``next_cursor`` only after the candidates are
    enqueued. Use a fresh ``cache_dir`` per run: it keeps the raw responses.
    """
    result: dict[str, Any] = {"status": "ok", "error": None, "cursor": cursor, "next_cursor": cursor,
                              "counts": {}, "candidates": []}
    if shutil.which("multica") is None:
        return {**result, "status": "unavailable", "error": "multica CLI not found on PATH"}
    if isinstance(exclude_parent_issues, (str, bytes)):
        return {**result, "status": "failed", "error": "exclude_parent_issues must be a list of issue ids"}
    try:
        parent_ids = list(exclude_parent_issues)
    except TypeError:
        return {**result, "status": "failed", "error": "exclude_parent_issues must be a list of issue ids"}
    if any(not isinstance(pid, str) for pid in parent_ids):
        return {**result, "status": "failed", "error": "exclude_parent_issues entries must be strings"}
    agents = set(exclude_agents)
    counts: Counter[str] = Counter()
    candidates: list[dict[str, Any]] = []
    try:
        delta = run_delta(
            cursor, autopilot=autopilot, cache_dir=cache_dir, current_issue=current_issue,
            exclude_issues=exclude_issues, exclude_parent_issues=parent_ids, settle_seconds=settle_seconds,
        )
        excluded = Counter(delta["counts"]["excluded_by_reason"])
        issues = cached_issues(cache_dir)
        for row in delta["candidates"]:
            issue = issues[row["id"]]
            if reason := agent_exclusion(issue, agents):
                excluded[reason] += 1
                continue
            candidates += issue_candidates(issue, row, delta, agents, cache_dir, counts)
    except (MulticaError, OSError, ValueError, KeyError) as exc:  # CheckpointError and JSON errors are ValueErrors
        return {**result, "status": "failed", "error": str(exc)}
    return {**result, "next_cursor": delta["next_cursor"], "candidates": candidates, "counts": {
        **{key: delta["counts"][key] for key in ("listed", "changed", "deferred")},
        "excluded": dict(sorted(excluded.items())),
        **{key: counts[key] for key in ("quiet", "comments", "system_comments", "agent_comments_excluded")},
        "items": len(candidates),
    }}


def repo_registry(cache: Path) -> Path:
    """``multica repo list`` saved to ``cache``: the registry the repository scanner unions."""
    run_multica(["repo", "list", "--output", "json"], cache=cache)
    return cache


def agent_exclusion(issue: dict[str, Any], agents: set[str]) -> str | None:
    """Why an issue an excluded agent is assigned or created is not evidence: its text is theirs."""
    if issue.get("assignee_id") in agents:
        return "agent_assignee"
    if issue.get("creator_id") in agents:
        return "agent_creator"
    return None


def issue_evidence(identifier: str, comment_id: str | None, *, autopilot: str | None, exclude_agents: Iterable[str],
                   cache_dir: Path, current_issue: str | None = None,
                   exclude_issues: Iterable[str] = ()) -> dict[str, Any]:
    """One frozen evidence file for ``maint add-evidence issue:<identifier>[#<comment>]``.

    The issue header, then its human comments and agent final comments (or the one comment
    named), redacted and clipped like collected evidence. An issue the collector excludes
    (assigned to or created by an excluded agent, an autopilot run's issue, the current or an
    explicitly excluded issue, a maintenance report) is refused with ValueError, and so is
    any call without the autopilot and the excluded agents to check against. Comments of
    the excluded agents (the Maintainer and Auditor) are never evidence. ``exclude_parent_issues``
    applies only to periodic ``collect()`` bulk scanning (like script-maintained description
    suppression), so an explicit ``maint add-evidence`` can still freeze a cited child issue.
    """
    agents = set(exclude_agents)
    if not autopilot or not agents:
        raise ValueError("set issues.autopilot and issues.exclude_agents in the maint config: "
                         "they decide which issues are evidence")
    issue = run_multica(["issue", "get", identifier, "--output", "json"], cache=cache_dir / "issue.json")
    if not isinstance(issue, dict) or not isinstance(issue.get("id"), str):
        raise MulticaError(f"unexpected `multica issue get` response for {identifier}")
    reason = agent_exclusion(issue, agents) or issue_delta.exclusion(
        issue, current=current_issue, explicit=set(exclude_issues),
        run_issues=set(run_issue_ids(autopilot_runs(autopilot, cache_dir))))
    if reason:
        raise ValueError(f"{identifier} is not an issue a maintainer may cite ({reason})")
    comments_file = cache_dir / "comments.json"
    run_multica(["issue", "comment", "list", issue["id"], "--full", "--compact", "--output", "json"],
                cache=comments_file)
    counts: Counter[str] = Counter()
    kept = kept_comments(comments_file, lambda _created: True, agents, counts)
    if comment_id is not None:
        kept = [comment for comment in kept if comment.get("id") == comment_id]
        if not kept:
            raise MulticaError(f"{identifier} has no comment {comment_id} a maintainer may cite")
    name = issue.get("identifier") or issue["id"]
    written = description_author(issue, history(issue["id"], cache_dir))
    blocks = evidence_blocks(issue, name, str(issue.get("created_at")), kept, [], [], written)
    origin = {"kind": "issue", "issue_id": issue["id"], "identifier": name,
              "comments": [comment.get("id") for comment in kept]}
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", f"{name}-{comment_id}" if comment_id else name)[:100]
    file = planner.evidence_file(f"add-{stem}.md", "".join(block for block, _id in blocks), origin)
    file["left_out"] = left_out(file, blocks, kept) if comment_id is None else []  # one comment: nothing to name
    return file


def left_out(file: dict[str, Any], blocks: list[tuple[str, str | None]],
             kept: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The comments a clipped freeze does not hold whole, oldest first: ``{comment, author,
    created_at, bytes}``, ``bytes`` the comment's own size as frozen. The clip keeps the start, so
    a long issue loses its latest comments, often the final report (2026-11-06..15: 112 whole-issue
    freezes of 87 issues were cut and left out 71% of their comments). Each can be frozen alone
    with ``issue:<identifier>#<comment>``; that file opens with the issue header too, so a comment
    past the file limit, or one behind a description near it, is clipped there as well.

    A freeze that is not cut names nothing, even where a redaction took text out of it (a private
    key block that opens in one comment and closes in a later one takes the comments between).
    """
    if not file["origin"]["truncated"]:
        return []
    frozen, by_id = file["data"].decode(), {comment.get("id"): comment for comment in kept}
    rows = []
    for block, comment_id in blocks:
        redacted = secrets.redact(block)[0]
        if comment_id is not None and redacted not in frozen:
            comment = by_id[comment_id]
            rows.append({"comment": comment_id, "author": comment.get("author_type"),
                         "created_at": comment.get("created_at"), "bytes": len(redacted.encode())})
    return rows


def run_delta(
    cursor: dict[str, Any], *, autopilot: str, cache_dir: Path, current_issue: str | None,
    exclude_issues: Iterable[str], settle_seconds: int,
    exclude_parent_issues: Iterable[str] = (),
) -> dict[str, Any]:
    """Run ``issue_delta`` in-process and return its JSON result; its errors raise ``MulticaError``."""
    if not isinstance(cursor, dict) or not cursor.get("updated_at") or not cursor.get("id"):
        raise ValueError("issues cursor {updated_at, id} is required")
    output = cache_dir / "issue-delta.json"
    argv = ["--autopilot", autopilot, "--since-updated-at", str(cursor["updated_at"]), "--since-id",
            str(cursor["id"]), "--cache-dir", str(cache_dir), "--settle-seconds", str(settle_seconds),
            "--output", str(output), "--quiet"]
    if current_issue:
        argv += ["--current-issue", current_issue]
    for issue_id in exclude_issues:
        argv += ["--exclude-issue", issue_id]
    for parent_id in exclude_parent_issues:
        if parent_id:
            argv.append(f"--exclude-parent-issue={parent_id}")
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        code = issue_delta.main(argv)
    if code:
        detail = stderr.getvalue().strip().removeprefix("issue_delta: ")
        raise MulticaError(detail or f"issue_delta exited {code}")
    return json.loads(output.read_text(encoding="utf-8"))


def cached_issues(cache_dir: Path) -> dict[str, dict[str, Any]]:
    """Full issue rows from the listing ``issue_delta`` just cached (lowest offset wins)."""
    issues: dict[str, dict[str, Any]] = {}
    for page in sorted((cache_dir / "issues").glob("offset-*.json")):
        for row in json.loads(page.read_text(encoding="utf-8")).get("issues", []):
            issues.setdefault(row["id"], row)
    return issues


def _opening_paragraph(description: Any) -> str:
    """First non-empty paragraph (bounded) with leading blockquote/emphasis markers stripped.

    Stops at CommonMark block boundaries: ATX headings, fenced code blocks, and a blockquote
    opening after a non-blockquote intro line without a blank line.
    """
    if not isinstance(description, str):
        return ""
    text = re.sub(r"^(?:[ \t]*\n)+", "", description.replace("\r\n", "\n").replace("\r", "\n"))
    if not text:
        return ""
    raw_lines = re.split(r"\n[ \t]*\n", text, maxsplit=1)[0][:SCRIPT_MAINTAINED_HEADER_CHARS].splitlines()
    if not raw_lines:
        return ""
    quoted = bool(re.match(r"^[ \t]{0,3}>", raw_lines[0]))
    kept: list[str] = []
    for line in raw_lines:
        if _ATX_HEADING.match(line) or _CODE_FENCE.match(line):
            break
        is_quote = bool(re.match(r"^[ \t]{0,3}>", line))
        if not quoted and is_quote:
            break
        if quoted and is_quote:
            inner = line.lstrip(" \t>")
            if _ATX_HEADING.match(inner) or _CODE_FENCE.match(inner):
                break
        kept.append(line.lstrip(" \t>*_" if quoted else " \t*_"))
    return "\n".join(kept)


def ignore_description_edits_mode(issue: dict[str, Any]) -> str | None:
    """Return why pure description refreshes on this issue should be quiet, or None.

    - ``"metadata"``: explicit opt-in via ``metadata.ai_wiki_ignore_description_edits``
      (bool ``True`` or case-insensitive ``"true"``). Suppresses initial creation and any
      description-only edit regardless of actor type; comments, status changes, and title
      changes still collect. Explicit ``False`` / ``"false"`` opts out and overrides the
      opening-paragraph banner heuristic.
    - ``"banner"``: ``creator_type == "agent"`` and the opening paragraph declares script
      auto-maintenance / automatic full-description overwrite. Suppresses initial creation and
      non-member description-only edits; comments, status/title changes, and member edits still
      collect.
    """
    metadata = issue.get("metadata")
    if isinstance(metadata, dict) and issue_delta.IGNORE_DESCRIPTION_EDITS_KEY in metadata:
        flag = metadata.get(issue_delta.IGNORE_DESCRIPTION_EDITS_KEY)
        if flag is True or (isinstance(flag, str) and flag.strip().lower() == "true"):
            return "metadata"
        if flag is False or (isinstance(flag, str) and flag.strip().lower() == "false"):
            return None
    if issue.get("creator_type") == "agent" and SCRIPT_MAINTAINED_DESCRIPTION.search(
        _opening_paragraph(issue.get("description"))
    ):
        return "banner"
    return None


def issue_candidates(
    issue: dict[str, Any], row: dict[str, Any], delta: dict[str, Any], agents: set[str], cache_dir: Path,
    counts: Counter[str],
) -> list[dict[str, Any]]:
    after, until = parse_time(delta["cursor"]["updated_at"]), parse_time(delta["as_of"])

    def in_window(value: Any) -> bool:
        return after < parse_time(value, "created_at") <= until

    kept = kept_comments(Path(row["comments_file"]), in_window, agents, counts)
    past = history(issue["id"], cache_dir)
    events = [event for event in past if in_window(event.get("created_at"))]
    changes = [event for event in events if event["action"] == "status_changed"]
    edits = [event for event in events if event["action"] in EDITS]
    meaningful_edits = edits
    refresh_mode = ignore_description_edits_mode(issue)
    if refresh_mode is not None:
        meaningful_edits = [
            event for event in edits
            if event["action"] != "description_updated"
            or (refresh_mode == "banner" and event.get("actor_type") == "member")
        ]
        if not (kept or changes or meaningful_edits):
            counts["quiet"] += 1  # script-maintained description refresh or blank card creation
            return []
    elif not (row["new"] or kept or events):
        counts["quiet"] += 1  # e.g. only a system or excluded-agent comment moved last_activity_at
        return []
    counts["comments"] += len(kept)

    identifier = issue.get("identifier") or issue["id"]
    origin = {"kind": "issue", "issue_id": issue["id"], "identifier": identifier}
    # Redact before packing, so packing measures what is frozen and a longer marker never clips.
    blocks = [(*secrets.redact(text), comment_id) for text, comment_id
              in evidence_blocks(issue, identifier, delta["cursor"]["updated_at"], kept, changes, edits,
                                 description_author(issue, past))]
    groups = planner.pack(blocks, planner.FILE_TEXT_LIMIT, size=lambda block: planner.utf8_size(block[0]))
    stem = f"{identifier}-{stamp(after)}"
    files = [
        planner.evidence_file(
            f"{stem}.md" if len(groups) == 1 else f"{stem}-{index}.md",
            "".join(text for text, _, _ in group),
            {**origin, "comments": [comment_id for _, _, comment_id in group if comment_id]},
            redactions=sum(count for _, count, _ in group),
        )
        for index, group in enumerate(groups, 1)
    ]
    parts = planner.pack(files, planner.ITEM_TEXT_LIMIT, size=lambda file: file["bytes"])

    members = sum(comment.get("author_type") == "member" for comment in kept)
    decision = any(DECISION.search(comment.get("content") or "") for comment in kept
                   if comment.get("author_type") == "member")
    brief = (f"{identifier} [{issue.get('status')}] {issue.get('title') or ''}; "
             f"{len(kept)} comments ({members} by members)")
    if changes:
        brief += f"; status {transition(changes[0])[0]} → {transition(changes[-1])[1]}"
    if edits:
        brief += "; edited " + " and ".join(sorted({event["action"].split("_")[0] for event in edits}))
    if decision:
        brief += "; decision"
    # Evidence names the window start but not its end: re-collecting a window keeps its item keys.
    window = {"after": delta["cursor"]["updated_at"], "until": delta["as_of"], "deferred": row["deferred"]}
    return [
        {
            "collector": COLLECTOR,
            "topic_key": f"issue:{identifier}" if len(parts) == 1 else f"issue:{identifier}#part-{number}",
            "origin": {**origin, "status": issue.get("status"), **window,
                       **({"part": number, "parts": len(parts)} if len(parts) > 1 else {})},
            "brief": brief if len(parts) == 1 else f"part {number}/{len(parts)} · {brief}",
            "files": part,
            "signals": {"decision": decision, "status_changes": len(changes),
                        "settled": bool(changes) and transition(changes[-1])[1] in planner.SETTLED_STATUSES,
                        "comments": len(kept), "member_comments": members, "edits": len(meaningful_edits)},
        }
        for number, part in enumerate(parts, 1)
    ]


def kept_comments(
    comments_file: Path, in_window: Callable[[Any], bool], agents: set[str], counts: Counter[str]
) -> list[dict[str, Any]]:
    """In-window human comments and agent final comments; system and excluded-agent ones are counted."""
    raw = json.loads(comments_file.read_text(encoding="utf-8"))
    rows = raw.get("comments") if isinstance(raw, dict) else raw
    kept = []
    for comment in sorted((row for row in rows if isinstance(row, dict) and in_window(row.get("created_at"))),
                          key=lambda row: (parse_time(row["created_at"]), str(row.get("id")))):
        if comment.get("type", "comment") != "comment":
            counts["system_comments"] += 1
        elif comment.get("author_id") in agents:
            counts["agent_comments_excluded"] += 1
        else:
            kept.append(comment)
    return kept


def history(issue_id: str, cache_dir: Path) -> list[dict[str, Any]]:
    """Every status change and title or description edit of the issue the server still serves."""
    actions = ("status_changed", *EDITS)
    events = run_multica(["issue", "timeline", issue_id, "--action", ",".join(actions), "--output", "json"],
                         cache=cache_dir / "timelines" / f"{issue_id}.json")
    if not isinstance(events, list):
        raise MulticaError(f"unexpected `multica issue timeline` response for {issue_id}")
    return [event for event in events if isinstance(event, dict) and event.get("action") in actions]


def timeline(issue_id: str, in_window: Callable[[Any], bool], cache_dir: Path) -> list[dict[str, Any]]:
    """In-window status changes and title or description edits, oldest first."""
    return [event for event in history(issue_id, cache_dir) if in_window(event.get("created_at"))]


def description_author(issue: dict[str, Any], events: Iterable[dict[str, Any]]) -> str:
    """Who wrote the description as it stands, and when: ``edited by <type> <id> · <time>`` for its
    latest ``description_updated``, else ``created by <type> <id> · <time>``. An issue a member
    opened and an agent rewrote is the agent's text: 10 of 40 recent issues had their description
    edited (2026-11-13). Empty when the issue says neither.

    Every edit counts, the ones past the window's end too: the text frozen is the listing's current
    description, and the timeline is read after the listing, so an edit made inside the settle
    margin wrote the very text this signs (the window bounds comments and the Edits list, not this).
    """
    edits = [event for event in events if event.get("action") == "description_updated" and event.get("created_at")]
    if edits:
        last = max(edits, key=lambda event: parse_time(event["created_at"], "created_at"))
        who, verb, when = (last.get("actor_type"), last.get("actor_id")), "edited", last["created_at"]
    else:
        who, verb, when = (issue.get("creator_type"), issue.get("creator_id")), "created", issue.get("created_at")
    by = " ".join(str(part) for part in who if part)
    if not (by or when):
        return ""
    # An edit with no actor on record still says it was edited: never a bare time that reads as the creation.
    return " · ".join(part for part in (f"{verb} by {by}" if by else verb, str(when or "")) if part)


def stamp(moment: datetime) -> str:
    """A UTC time for file names, which the queue limits to ``[A-Za-z0-9._-]``."""
    fraction = f".{moment.microsecond:06d}" if moment.microsecond else ""
    return f"{moment:%Y%m%dT%H%M%S}{fraction}Z"


def transition(event: dict[str, Any]) -> tuple[Any, Any]:
    details = event.get("details") or {}
    return details.get("from"), details.get("to")


def evidence_blocks(
    issue: dict[str, Any], identifier: str, since: str, kept: list[dict[str, Any]], changes: list[dict[str, Any]],
    edits: list[dict[str, Any]], written: str = "",
) -> list[tuple[str, str | None]]:
    """(text, comment id) blocks: the issue header, then one block per kept comment."""
    header = [f"# {identifier} · {issue.get('title') or ''}", "", f"- issue: {issue['id']}",
              f"- status: {issue.get('status')}", f"- created_at: {issue.get('created_at')}",
              f"- activity since: {since}"]
    if issue.get("description"):
        # Signed as each comment's title is (``written``: description_author): the description is
        # often an agent's draft, and an unsigned one read as fact (the auditor refuses a claim that
        # only "an unsigned Description" holds).
        header += ["", f"## Description · {written}" if written else "## Description", "", issue["description"]]
    if changes:
        header += ["", "## Status changes", ""]
        header += [f"- {event['created_at']} {transition(event)[0]} → {transition(event)[1]} "
                   f"({event.get('actor_type')})" for event in changes]
    if edits:  # the header above already holds the current title and description
        header += ["", "## Edits", ""]
    for event in edits:
        title = f": {transition(event)[0]} → {transition(event)[1]}" if event["action"] == "title_changed" else ""
        header.append(f"- {event['created_at']} {event['action']}{title} ({event.get('actor_type')})")
    blocks: list[tuple[str, str | None]] = [("\n".join(header) + "\n", None)]
    for comment in kept:
        title = (f"## Comment {comment.get('id')} · {comment.get('author_type')} {comment.get('author_id')} · "
                 f"{comment['created_at']}")
        if comment.get("parent_id"):
            title += f" · reply to {comment['parent_id']}"
        blocks.append((f"\n{title}\n\n{comment.get('content') or ''}\n", comment.get("id")))
    return blocks
