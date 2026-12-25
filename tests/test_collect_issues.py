"""The Multica issues collector against the fake multica CLI (design §4.3, §10.1, W8).

Covers the exclusion rules, redaction before freezing, splitting by comment window, and the
``unavailable``/``failed`` paths that must leave the issues cursor where it was. Response
shapes follow multica 0.4.35 as read on 2026-09-24 (comment ``type`` is ``comment`` or
``system``; ``issue timeline --action a,b`` returns activity rows, and ``description_updated``
has empty ``details``).
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from aiwiki.maint import collect_issues, planner
from aiwiki.service import maint_state

FAKE = Path(__file__).with_name("fake_multica.py")
AUTOPILOT = "5c80732b-67a6-4e33-ba22-c620a94e27c1"
MAINTAINER = "1dcccd34-e9e4-48c7-a0a3-32c061d4c284"
AUDITOR = "a0d17000-0000-4000-8000-000000000001"
ANALYST = "1ef2f6e3-738f-406b-87f9-5632bff6115a"
MEMBER = "m-0001"
CURSOR = {"updated_at": "2026-09-19T16:40:04Z", "id": "01a0a49d-579b-7379-9d1a-ada7254035f8"}


@pytest.fixture
def multica(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put tests/fake_multica.py on PATH as ``multica``; returns its state file."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "multica"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    state = tmp_path / "multica-state.json"
    state.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("FAKE_MULTICA_STATE", str(state))
    monkeypatch.delenv("MULTICA_ISSUE_ID", raising=False)
    return state


def save(state_path: Path, state: dict[str, Any]) -> None:
    state_path.write_text(json.dumps(state), encoding="utf-8")


def calls(state_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in Path(f"{state_path}.calls").read_text(encoding="utf-8").splitlines()]


def issue(number: int, created: str, updated: str, **extra: Any) -> dict[str, Any]:
    return {"id": f"issue-{number}", "identifier": f"WAIO-{number}", "title": f"title {number}",
            "status": "in_review", "description": f"description {number}", "created_at": created,
            "updated_at": updated, "last_activity_at": updated, "metadata": {}, "parent_issue_id": None,
            "assignee_type": "agent", "assignee_id": ANALYST, **extra}


def comment(comment_id: str, created: str, content: str, author: str = MEMBER, **extra: Any) -> dict[str, Any]:
    return {"id": comment_id, "author_id": author, "author_type": "member" if author == MEMBER else "agent",
            "content": content, "created_at": created, "revision": 1, "type": "comment", **extra}


def status_change(created: str, old: str, new: str) -> dict[str, Any]:
    return {"action": "status_changed", "actor_type": "member", "created_at": created,
            "details": {"from": old, "to": new}, "type": "activity"}


def edit(created: str, action: str, **details: str) -> dict[str, Any]:
    return {"action": action, "actor_type": "member", "created_at": created, "details": details, "type": "activity"}


def run(tmp_path: Path, **kwargs: Any) -> dict[str, Any]:
    return collect_issues.collect(CURSOR, autopilot=AUTOPILOT, cache_dir=tmp_path / "cache",
                                  exclude_agents=[MAINTAINER, AUDITOR], **kwargs)


def test_collect_excludes_maintenance_issues_and_agent_output(multica: Path, tmp_path: Path) -> None:
    save(multica, {
        "runs": [{"issue_id": "issue-600", "status": "completed"}],
        "issues": [
            issue(600, "2026-09-20T20:00:00Z", "2026-09-20T21:00:00Z", assignee_id=MAINTAINER),  # autopilot run
            issue(601, "2026-09-01T00:00:00Z", "2026-09-21T00:00:00Z",
                  metadata={"ai_wiki_incremental_checkpoint_v4": "{}"}),  # a maintenance report
            issue(602, "2026-09-20T00:00:00Z", "2026-09-20T01:00:00Z", assignee_id=MAINTAINER),
            issue(603, "2026-09-20T00:00:00Z", "2026-09-20T01:00:00Z", assignee_id=AUDITOR),
            issue(604, "2026-09-20T00:00:00Z", "2026-09-20T01:00:00Z", assignee_type="member", assignee_id=MEMBER,
                  creator_type="agent", creator_id=MAINTAINER),  # its description is the Maintainer's text
            issue(610, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z", assignee_type="member", assignee_id=MEMBER,
                  creator_type="agent", creator_id=ANALYST),  # an agent drafted its description
            issue(611, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z"),  # only a system comment in the window
            issue(612, "2026-09-21T00:00:00Z", "2026-09-21T00:00:00Z"),  # new, nothing else yet
            issue(613, "2026-09-01T00:00:00Z", "2026-09-10T00:00:00Z"),  # unchanged since the cursor
        ],
        "comments": {
            "issue-610": [
                comment("c-old", "2026-09-18T00:00:00Z", "before the cursor"),
                comment("c-member", "2026-09-20T01:00:00Z", "Decision: pin the release to master."),
                comment("c-analyst", "2026-09-20T02:00:00Z", "结论：已按 master 发布。", author=ANALYST,
                        parent_id="c-member"),
                comment("c-maintainer", "2026-09-20T03:00:00Z", "wiki updated", author=MAINTAINER),
                comment("c-system", "2026-09-20T04:00:00Z", "You've hit your usage limit.", author=ANALYST,
                        type="system"),
            ],
            "issue-611": [comment("c-limit", "2026-09-22T00:00:00Z", "usage limit", author=ANALYST, type="system")],
        },
        "timelines": {"issue-610": [status_change("2026-09-11T00:00:00Z", "todo", "in_progress"),
                                    status_change("2026-09-21T00:00:00Z", "in_review", "done")]},
    })

    result = run(tmp_path)

    assert result["status"] == "ok" and result["error"] is None
    assert result["next_cursor"] == {"updated_at": "2026-09-22T00:00:00Z", "id": "issue-611"}
    assert result["counts"] == {
        "listed": 9, "changed": 8, "deferred": 0,
        "excluded": {"agent_assignee": 2, "agent_creator": 1, "autopilot_run": 1, "maintenance_metadata": 1},
        "quiet": 1, "comments": 2, "system_comments": 2, "agent_comments_excluded": 1, "items": 2,
    }
    # In window order (changed_at, id), like issue_delta's candidates.
    second, first = result["candidates"]
    assert (second["topic_key"], first["topic_key"]) == ("issue:WAIO-612", "issue:WAIO-610")
    assert {key: value for key, value in first["origin"].items() if key != "until"} == {
        "kind": "issue", "issue_id": "issue-610", "identifier": "WAIO-610", "status": "in_review",
        "after": CURSOR["updated_at"], "deferred": False}
    assert first["signals"] == {"decision": True, "status_changes": 1, "settled": True,
                                "comments": 2, "member_comments": 1, "edits": 0}  # → done in window
    assert first["brief"] == ("WAIO-610 [in_review] title 610; 2 comments (1 by members); "
                              "status in_review → done; decision")
    [file] = first["files"]
    text = file["data"].decode()
    assert file["name"] == "WAIO-610-20260919T164004Z.md"
    assert file["origin"] == {"kind": "issue", "issue_id": "issue-610", "identifier": "WAIO-610",
                              "comments": ["c-member", "c-analyst"], "truncated": False, "redactions": 0}
    # The description is signed like a comment: who wrote it (an agent's draft is no member's word) and when.
    assert f"## Description · created by agent {ANALYST} · 2026-09-10T00:00:00Z\n\ndescription 610" in text
    assert "- 2026-09-21T00:00:00Z in_review → done (member)" in text and "todo → in_progress" not in text
    assert "Decision: pin the release to master." in text and "结论：已按 master 发布。" in text
    assert "reply to c-member" in text
    for dropped in ("before the cursor", "wiki updated", "usage limit"):
        assert dropped not in text
    assert second["signals"] == {"decision": False, "status_changes": 0, "settled": False,
                                 "comments": 0, "member_comments": 0, "edits": 0}
    assert [(item["topic_key"], item["priority"]) for item in planner.plan(result["candidates"])] == [
        ("issue:WAIO-610", 60), ("issue:WAIO-612", 40),
    ]

    commands = [call[:2] for call in calls(multica)]
    assert set(map(tuple, commands)) == {("autopilot", "runs"), ("issue", "list"), ("issue", "comment"),
                                         ("issue", "timeline")}, "the collector only reads, never run messages"
    assert (tmp_path / "cache" / "timelines" / "issue-610.json").is_file()


def test_issue_evidence_refuses_the_issues_the_collector_excludes(multica: Path, tmp_path: Path) -> None:
    at = ("2026-09-20T00:00:00Z", "2026-09-20T01:00:00Z")
    save(multica, {
        "runs": [{"issue_id": "issue-600", "status": "completed"}],
        "issues": [
            issue(600, *at, assignee_type="member", assignee_id=MEMBER),  # an autopilot run's issue
            issue(601, *at, metadata={"ai_wiki_incremental_checkpoint_v4": "{}"}),  # a maintenance report
            issue(602, *at, assignee_id=AUDITOR),  # a handoff issue
            issue(604, *at, assignee_type="member", assignee_id=MEMBER, creator_type="agent", creator_id=MAINTAINER),
            issue(605, *at), issue(606, *at),
            issue(610, *at),
        ],
        "comments": {"issue-610": [comment("c-member", at[1], "Decision: ship it."),
                                   comment("c-maintainer", at[1], "wiki updated", author=MAINTAINER)]},
    })

    def evidence(identifier: str, **config: Any) -> dict[str, Any]:
        settings = {"autopilot": AUTOPILOT, "exclude_agents": [MAINTAINER, AUDITOR], **config}
        return collect_issues.issue_evidence(identifier, None, cache_dir=tmp_path / identifier,
                                             current_issue="issue-605", exclude_issues=["issue-606"], **settings)

    for number, reason in ((600, "autopilot_run"), (601, "maintenance_metadata"), (602, "agent_assignee"),
                           (604, "agent_creator"), (605, "current_issue"), (606, "explicit")):
        with pytest.raises(ValueError, match=reason):
            evidence(f"WAIO-{number}")
    text = evidence("WAIO-610")["data"].decode()
    assert "Decision: ship it." in text and "wiki updated" not in text
    for unset in ({"autopilot": None}, {"exclude_agents": []}):  # nothing to check against: fail closed
        with pytest.raises(ValueError, match="issues.autopilot and issues.exclude_agents"):
            evidence("WAIO-610", **unset)


def test_collect_keeps_title_and_description_edits(multica: Path, tmp_path: Path) -> None:
    rewritten = "REWRITTEN SPEC: we decided to drop the weekly plan"
    save(multica, {
        "issues": [issue(701, "2026-09-01T00:00:00Z", "2026-09-20T01:00:00Z", description=rewritten),
                   issue(702, "2026-09-01T00:00:00Z", "2026-09-20T02:00:00Z", title="Weekly plan v2")],
        "timelines": {
            "issue-701": [edit("2026-09-02T00:00:00Z", "title_changed", **{"from": "a", "to": "b"}),
                          edit("2026-09-20T01:00:00Z", "description_updated")],
            "issue-702": [
                edit("2026-09-20T02:00:00Z", "title_changed", **{"from": "Weekly plan", "to": "Weekly plan v2"}),
                edit("2026-09-20T02:00:00Z", "priority_changed", **{"from": "low", "to": "high"}),
            ],
        },
    })

    result = run(tmp_path)

    assert (result["counts"]["quiet"], result["counts"]["items"]) == (0, 2)
    assert result["next_cursor"] == {"updated_at": "2026-09-20T02:00:00Z", "id": "issue-702"}
    description, title = result["candidates"]
    assert description["brief"] == "WAIO-701 [in_review] title 701; 0 comments (0 by members); edited description"
    text = description["files"][0]["data"].decode()
    # The text as it stands is the editor's, not the creator's: signed with the latest edit.
    assert f"## Description · edited by member · 2026-09-20T01:00:00Z\n\n{rewritten}" in text
    assert "## Edits\n\n- 2026-09-20T01:00:00Z description_updated (member)\n" in text
    assert "title_changed" not in text, "the edit before the cursor is out of the window"
    assert title["brief"].endswith("; edited title")
    text = title["files"][0]["data"].decode()
    assert "- 2026-09-20T02:00:00Z title_changed: Weekly plan → Weekly plan v2 (member)" in text
    assert "priority_changed" not in text
    assert ["issue", "timeline", "issue-701", "--action", "status_changed,title_changed,description_updated",
            "--output", "json"] in calls(multica)


def test_collect_redacts_secrets_before_freezing(multica: Path, tmp_path: Path) -> None:
    token, key = "ghp_" + "Z" * 36, "sk-" + "b" * 32
    save(multica, {"issues": [issue(620, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z",
                                    title=f"Rotate leaked key {key}", description=f"deploy with {token}")],
                   "comments": {"issue-620": [comment("c1", "2026-09-21T00:00:00Z",
                                                      "https://deploy:s3cr3t-pass@git.example.com/x\n"
                                                      "Refresh token:\nrotate every 30 days")]}})

    [candidate] = run(tmp_path)["candidates"]

    [file] = candidate["files"]
    text = file["data"].decode()
    for secret in (token, key, "s3cr3t-pass"):
        assert secret not in text and secret not in planner.plan([candidate])[0]["brief"]
    assert file["origin"]["redactions"] == 3  # title, description, and the URL credential in the comment
    assert "Refresh token:\nrotate every 30 days" in text


def test_an_edit_inside_the_settle_margin_signs_the_text_it_wrote(multica: Path, tmp_path: Path) -> None:
    """The listing serves the current description while the window ends 120 s before the run: an
    agent's rewrite 20 s ago is the text frozen, so it signs it, though the Edits list (the window)
    leaves it to the next run."""
    now = datetime.now(UTC).replace(microsecond=0)
    recent = (now - timedelta(seconds=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rewrite = {**edit(recent, "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    save(multica, {
        "issues": [issue(950, "2026-09-01T00:00:00Z", recent, description="REWRITTEN by the agent",
                         creator_type="member", creator_id=MEMBER, assignee_type="member", assignee_id=MEMBER)],
        "comments": {"issue-950": [comment("c-old", "2026-09-20T00:00:00Z", "Decision: keep the weekly plan.")]},
        "timelines": {"issue-950": [rewrite]},
    })

    [candidate] = run(tmp_path)["candidates"]

    text = candidate["files"][0]["data"].decode()
    assert f"## Description · edited by agent {ANALYST} · {recent}\n\nREWRITTEN by the agent" in text
    assert "created by member" not in text and "## Edits" not in text  # the edit itself is the next window's


def test_added_issue_evidence_signs_its_description_too(multica: Path, tmp_path: Path) -> None:
    """`maint add-evidence issue:<id>` freezes the same header: signed from the issue's whole timeline."""
    rewrite = {**edit("2026-09-12T00:00:00Z", "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    save(multica, {
        "issues": [issue(960, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z", creator_type="member",
                         creator_id=MEMBER, assignee_type="member", assignee_id=MEMBER)],
        "comments": {"issue-960": [comment("c1", "2026-09-20T00:00:00Z", "Decision: ship it.")]},
        "timelines": {"issue-960": [rewrite]},
    })
    file = collect_issues.issue_evidence("WAIO-960", None, cache_dir=tmp_path / "add", autopilot=AUTOPILOT,
                                         exclude_agents=[MAINTAINER, AUDITOR])
    assert f"## Description · edited by agent {ANALYST} · 2026-09-12T00:00:00Z\n\ndescription 960" in file[
        "data"].decode()


def test_a_cut_issue_freeze_names_the_comments_it_left_out(multica: Path, tmp_path: Path) -> None:
    """2026-11-06..15: 112 whole-issue freezes (87 issues) were cut at 24 KB and left out 71% of their
    comments; 10 skips looked for a final report the cut had dropped. The freeze names each comment
    it does not hold whole, so the maintainer can freeze it alone. What is frozen stays as it was."""
    secret = "ghp_" + "Z" * 36
    pad = "x" * 9000
    row = issue(970, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z")
    kept = [comment("c1", "2026-09-02T00:00:00Z", "one " + pad),
            comment("c2", "2026-09-03T00:00:00Z", f"two {secret} " + pad, author=ANALYST),
            comment("c3", "2026-09-04T00:00:00Z", "three " + pad),  # clipped mid-comment
            comment("c4", "2026-09-05T00:00:00Z", "Final report: 374/374 passed.")]
    by_maintainer = comment("c-maint", "2026-09-03T12:00:00Z", "wiki updated " + pad, author=MAINTAINER)
    key = ("-----BEGIN RSA PRIVATE KEY-----\nabc", "-----END RSA PRIVATE KEY-----")
    save(multica, {
        "issues": [row, issue(971, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z"),
                   issue(972, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z"),
                   issue(973, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z", description="d" * 25000),
                   issue(974, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z")],
        "comments": {
            "issue-970": [*kept[:2], by_maintainer, *kept[2:]],
            "issue-971": [comment("c5", "2026-09-02T00:00:00Z", "short")],
            "issue-972": [comment("c9", "2026-09-02T00:00:00Z", "y" * 30000)],
            "issue-973": [comment("c7", "2026-09-02T00:00:00Z", "结论：全部通过。"),
                          comment("c8", "2026-09-03T00:00:00Z", f"token {secret}", author=ANALYST)],
            "issue-974": [comment("k1", "2026-09-02T00:00:00Z", key[0]), comment("k2", "2026-09-03T00:00:00Z", "mid"),
                          comment("k3", "2026-09-04T00:00:00Z", "xyz\n" + key[1])],
        },
    })

    def evidence(identifier: str, comment_id: str | None = None) -> dict[str, Any]:
        return collect_issues.issue_evidence(identifier, comment_id, cache_dir=tmp_path / f"{identifier}-{comment_id}",
                                             autopilot=AUTOPILOT, exclude_agents=[MAINTAINER, AUDITOR])

    whole = evidence("WAIO-970")
    text = whole["data"].decode()
    assert whole["origin"]["truncated"] and "## Comment c3" in text and "Final report" not in text
    assert [(row["comment"], row["author"], row["created_at"]) for row in whole["left_out"]] == [
        ("c3", "member", "2026-09-04T00:00:00Z"), ("c4", "member", "2026-09-05T00:00:00Z")]
    # The file the writer stores is the one frozen before `left_out` existed: name, bytes, hash, origin.
    blocks = collect_issues.evidence_blocks(row, "WAIO-970", row["created_at"], kept, [], [],
                                            collect_issues.description_author(row, []))
    before = planner.evidence_file("add-WAIO-970.md", "".join(block for block, _ in blocks), {
        "kind": "issue", "issue_id": "issue-970", "identifier": "WAIO-970", "comments": ["c1", "c2", "c3", "c4"]})
    assert {name: whole[name] for name in before} == before and set(whole) == {*before, "left_out"}
    assert "two <redacted:github_token>" in text and whole["origin"]["redactions"] == 1

    alone = evidence("WAIO-970", "c4")  # what the maintainer adds next: the one comment, whole
    assert "Final report: 374/374 passed." in alone["data"].decode() and alone["left_out"] == []
    assert evidence("WAIO-970", "c3")["left_out"] == []  # a named comment is never "left out" of its own freeze
    huge = evidence("WAIO-972", "c9")
    assert huge["origin"]["truncated"] and huge["left_out"] == []  # even when the limit clips it
    complete = evidence("WAIO-971")
    assert not complete["origin"]["truncated"] and complete["left_out"] == []

    # A description past the limit: no comment is held, each is named; `bytes` is the comment's own
    # size as frozen (UTF-8, after redaction), without the header.
    behind = evidence("WAIO-973")
    assert behind["origin"]["truncated"] and "## Comment" not in behind["data"].decode()
    as_frozen = (f"\n## Comment c7 · member {MEMBER} · 2026-09-02T00:00:00Z\n\n结论：全部通过。\n",
                 f"\n## Comment c8 · agent {ANALYST} · 2026-09-03T00:00:00Z\n\ntoken <redacted:github_token>\n")
    sizes = [len(block.encode()) for block in as_frozen]
    assert behind["left_out"] == [
        {"comment": "c7", "author": "member", "created_at": "2026-09-02T00:00:00Z", "bytes": sizes[0]},
        {"comment": "c8", "author": "agent", "created_at": "2026-09-03T00:00:00Z", "bytes": sizes[1]}]
    assert sizes[0] > len(as_frozen[0])  # bytes, not characters

    # Not cut: nothing is named, though the key block's redaction took the comments between with it.
    spanned = evidence("WAIO-974")
    text = spanned["data"].decode()
    assert not spanned["origin"]["truncated"] and "mid" not in text and "<redacted:private_key>" in text
    assert spanned["left_out"] == []


def test_the_description_is_signed_by_whoever_wrote_it_last() -> None:
    """2026-11-13: 10 of 40 recent issues had their description edited. A member's issue an agent
    rewrote is the agent's text; an unsigned or creator-signed Description read as the member's."""
    row = issue(900, "2026-09-01T00:00:00Z", "2026-09-22T00:00:00Z", creator_type="member", creator_id=MEMBER)
    sign = collect_issues.description_author
    assert sign(row, []) == f"created by member {MEMBER} · 2026-09-01T00:00:00Z"
    by_agent = {**edit("2026-09-05T00:00:00Z", "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    later = {**edit("2026-09-25T00:00:00Z", "description_updated"), "actor_type": "member", "actor_id": MEMBER}
    events = [edit("2026-09-03T00:00:00Z", "description_updated"), by_agent,
              edit("2026-09-06T00:00:00Z", "title_changed", **{"from": "a", "to": "b"}), later]
    # The latest description edit wins, whatever the order and even before the collected window.
    assert sign(row, list(reversed(events[:3]))) == f"edited by agent {ANALYST} · 2026-09-05T00:00:00Z"
    assert sign(row, events) == f"edited by member {MEMBER} · 2026-09-25T00:00:00Z"
    assert sign({"description": "x"}, []) == ""  # an old row with neither: the title stays bare
    # An edit with no actor on record is still an edit, never a bare time that reads as the creation.
    anonymous = {"action": "description_updated", "created_at": "2026-09-07T00:00:00Z"}
    assert sign(row, [by_agent, anonymous]) == "edited · 2026-09-07T00:00:00Z"
    blocks = collect_issues.evidence_blocks(row, "WAIO-900", "2026-09-01T00:00:00Z", [], [], [], sign(row, [by_agent]))
    assert f"\n## Description · edited by agent {ANALYST} · 2026-09-05T00:00:00Z\n\ndescription 900" in blocks[0][0]
    assert "\n## Description\n\ndescription 900" in collect_issues.evidence_blocks(
        row, "WAIO-900", "2026-09-01T00:00:00Z", [], [], [])[0][0]


def test_collect_packs_redacted_text_so_a_longer_marker_never_clips(multica: Path, tmp_path: Path) -> None:
    row = issue(800, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z")
    first = comment("c1", "2026-09-20T01:00:00Z", "clone https://u:abc@git.example.com/x\n")
    last = comment("c2", "2026-09-20T02:00:00Z", "FINAL CONCLUSION: ship on Friday")
    raw = collect_issues.evidence_blocks(row, "WAIO-800", CURSOR["updated_at"], [first, last], [], [])
    # One byte under the file limit as written; the redaction marker is 21 bytes longer than u:abc.
    first["content"] += "p" * (planner.FILE_TEXT_LIMIT - 1 - sum(planner.utf8_size(text) for text, _ in raw))
    save(multica, {"issues": [row], "comments": {"issue-800": [first, last]}})

    [candidate] = run(tmp_path)["candidates"]

    assert [file["name"] for file in candidate["files"]] == ["WAIO-800-20260919T164004Z-1.md",
                                                             "WAIO-800-20260919T164004Z-2.md"]
    assert [(file["origin"]["truncated"], file["origin"]["redactions"]) for file in candidate["files"]] == [
        (False, 1), (False, 0)]
    assert all(file["bytes"] <= planner.FILE_TEXT_LIMIT for file in candidate["files"])
    assert candidate["files"][1]["data"].decode().endswith("FINAL CONCLUSION: ship on Friday\n")


def test_collect_splits_a_long_issue_into_parts_by_comment_window(multica: Path, tmp_path: Path) -> None:
    comments = [comment(f"c{index:02d}", f"2026-09-20T{index:02d}:00:00Z", f"{index} " + "x" * 10_000)
                for index in range(12)]
    comments.append(comment("c-huge", "2026-09-20T13:00:00Z", "y" * 100_000))
    save(multica, {"issues": [issue(630, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z")],
                   "comments": {"issue-630": comments}})

    candidates = run(tmp_path)["candidates"]

    assert [candidate["topic_key"] for candidate in candidates] == [
        "issue:WAIO-630#part-1", "issue:WAIO-630#part-2", "issue:WAIO-630#part-3"]
    files = [file for candidate in candidates for file in candidate["files"]]
    assert [file["name"] for file in files] == [f"WAIO-630-20260919T164004Z-{index}.md" for index in range(1, 8)]
    assert [file["origin"]["comments"] for file in files] == [
        ["c00", "c01"], ["c02", "c03"], ["c04", "c05"], ["c06", "c07"], ["c08", "c09"], ["c10", "c11"], ["c-huge"]]
    assert [file["origin"]["truncated"] for file in files] == [False] * 6 + [True]
    assert all(file["bytes"] <= planner.FILE_TEXT_LIMIT for file in files)
    assert all(sum(file["bytes"] for file in candidate["files"]) <= planner.ITEM_TEXT_LIMIT
               for candidate in candidates)
    assert candidates[1]["origin"]["part"] == 2 and candidates[1]["origin"]["parts"] == 3
    assert candidates[1]["brief"].startswith("part 2/3 · WAIO-630 [in_review]")
    assert "## Description" in files[0]["data"].decode() and "## Description" not in files[1]["data"].decode()
    # Collecting the same window again yields the same evidence, so the writer keys the same items.
    again = collect_issues.collect(CURSOR, autopilot=AUTOPILOT, cache_dir=tmp_path / "cache-2")["candidates"]

    def keys(found: list[dict]) -> list[str]:
        return [maint_state.item_key(item["origin"]["kind"], item["topic_key"], [f["sha256"] for f in item["files"]])
                for item in planner.plan(found)]

    assert keys(again) == keys(candidates)


def test_consecutive_windows_freeze_distinct_files_so_a_merge_keeps_both(multica: Path, tmp_path: Path) -> None:
    decision = comment("c-decision", "2026-09-20T01:00:00Z", "Decision: pin the release to master.")
    state = {"issues": [issue(700, "2026-09-10T00:00:00Z", "2026-09-20T01:00:00Z")],
             "comments": {"issue-700": [decision]}}
    save(multica, state)
    first = run(tmp_path)
    state["issues"] = [issue(700, "2026-09-10T00:00:00Z", "2026-09-21T00:00:00.25Z")]
    state["comments"]["issue-700"].append(comment("c-ok", "2026-09-21T00:00:00.25Z", "ok"))
    save(multica, state)

    second = collect_issues.collect(first["next_cursor"], autopilot=AUTOPILOT, cache_dir=tmp_path / "cache-2",
                                    exclude_agents=[MAINTAINER, AUDITOR])
    third = collect_issues.collect(second["next_cursor"] | {"updated_at": "2026-09-20T12:00:00.5Z"},
                                   autopilot=AUTOPILOT, cache_dir=tmp_path / "cache-3")

    [[old]], [[new]], [[later]] = ([c["files"] for c in result["candidates"]] for result in (first, second, third))
    assert first["candidates"][0]["topic_key"] == second["candidates"][0]["topic_key"] == "issue:WAIO-700"
    assert (old["name"], new["name"]) == ("WAIO-700-20260919T164004Z.md", "WAIO-700-20260920T010000Z.md")
    assert later["name"] == "WAIO-700-20260920T120000.500000Z.md"
    assert all(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", file["name"]) for file in (old, new, later))
    # The queue merges a ready item's same-topic collection by file name: both windows survive.
    merged = {file["name"]: file["data"].decode() for file in (old, new)}
    assert "Decision: pin the release to master." in merged[old["name"]]
    assert "ok" in merged[new["name"]] and "Decision" not in merged[new["name"]]


def test_collect_is_unavailable_without_multica(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", str(tmp_path))

    result = run(tmp_path)

    assert result == {"status": "unavailable", "error": "multica CLI not found on PATH", "cursor": CURSOR,
                      "next_cursor": CURSOR, "counts": {}, "candidates": []}


@pytest.mark.parametrize(("fail", "message"), [
    ("issue list", "503 Service Unavailable"),
    ("issue timeline issue-640", "503 Service Unavailable"),
])
def test_collect_failure_keeps_the_issues_cursor(multica: Path, tmp_path: Path, fail: str, message: str) -> None:
    save(multica, {"issues": [issue(640, "2026-09-10T00:00:00Z", "2026-09-22T00:00:00Z")],
                   "comments": {"issue-640": [comment("c1", "2026-09-21T00:00:00Z", "hello")]},
                   "fail": {fail: f"Error: request failed: {message}"}})

    result = run(tmp_path)

    assert (result["status"], result["next_cursor"], result["candidates"]) == ("failed", CURSOR, [])
    assert message in result["error"]


def test_collect_requires_a_cursor(multica: Path, tmp_path: Path) -> None:
    result = collect_issues.collect({}, autopilot=AUTOPILOT, cache_dir=tmp_path / "cache")

    assert result["status"] == "failed"
    assert result["error"] == "issues cursor {updated_at, id} is required"


AUTO_BANNER = (
    "> 本单由脚本自动维护（WAIO-800），每 2 小时更新一次。描述会被整体覆盖，请不要手改；讨论请写评论。\n\n"
    "## Metrics\n\n| key | value |\n|---|---|\n| spend | $12.34 |"
)


def test_collect_suppresses_script_maintained_description_refreshes_and_initial_creation(
    multica: Path, tmp_path: Path,
) -> None:
    """2026-12-05 (0.3.54): script-auto-maintained tracking cards (overwritten periodically by a
    script, or carrying metadata.ai_wiki_ignore_description_edits=true) must be treated as quiet
    on initial creation and automated description overwrites so they do not flood maintainer and
    auditor triage queues, while advancing next_cursor normally."""
    agent_edit = {**edit("2026-09-20T01:00:00Z", "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    member_edit = {**edit("2026-09-20T02:00:00Z", "description_updated"), "actor_type": "member", "actor_id": MEMBER}
    en_banner = (
        "> This issue is auto-maintained by a script.\n"
        "> Description is automatically overwritten every 2 hours; use comments for discussion.\n\n"
        "## Snapshot\n\nspend: $5"
    )
    save(multica, {
        "issues": [
            # 1) Existing ZH banner card with periodic agent description_updated only -> quiet
            issue(801, "2026-09-10T00:00:00Z", "2026-09-20T01:00:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST, assignee_type=None, assignee_id=None,
                  description=AUTO_BANNER),
            # 2) Brand-new ZH banner card (row["new"] == True, 0 comments, 0 edits) -> quiet
            issue(802, "2026-09-20T01:05:00Z", "2026-09-20T01:05:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST, assignee_type=None, assignee_id=None,
                  description=AUTO_BANNER),
            # 3) EN auto-maintained banner with CRLF + leading blank line and agent edit -> quiet
            issue(803, "2026-09-10T00:00:00Z", "2026-09-20T01:10:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST,
                  description="\r\n" + en_banner.replace("\n", "\r\n")),
            # 4) Explicit metadata flag (bool True) with script running as member token -> quiet
            issue(804, "2026-09-10T00:00:00Z", "2026-09-20T02:00:00Z", status="in_progress",
                  creator_type="member", creator_id=MEMBER, description="## Live metrics\n\nrow=1",
                  metadata={"ai_wiki_ignore_description_edits": True}),
            # 5) Explicit metadata flag (string "true") brand-new creation -> quiet
            issue(805, "2026-09-20T02:05:00Z", "2026-09-20T02:05:00Z", status="in_progress",
                  creator_type="member", creator_id=MEMBER, description="## Live metrics\n\nrow=2",
                  metadata={"ai_wiki_ignore_description_edits": "true"}),
            # 6) Explicit metadata flag False on an agent-created banner card -> overrides banner (keep)
            issue(806, "2026-09-10T00:00:00Z", "2026-09-20T02:10:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST, description=AUTO_BANNER,
                  metadata={"ai_wiki_ignore_description_edits": False}),
            # 7) Explicit metadata flag "false" on an agent-created banner card -> overrides banner (keep)
            issue(807, "2026-09-10T00:00:00Z", "2026-09-20T02:15:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST, description=AUTO_BANNER,
                  metadata={"ai_wiki_ignore_description_edits": "false"}),
            # 8) Latest settled issue is a quiet EN "overwritten by a script" card -> proves cursor advances past it
            issue(808, "2026-09-10T00:00:00Z", "2026-09-20T02:20:00Z", status="in_progress",
                  creator_type="agent", creator_id=ANALYST,
                  description="> Description is overwritten by a script every hour.\n\n## Table"),
        ],
        "timelines": {
            "issue-801": [agent_edit],
            "issue-803": [agent_edit],
            "issue-804": [member_edit],
            "issue-806": [agent_edit],
            "issue-807": [agent_edit],
            "issue-808": [agent_edit],
        },
    })

    result = run(tmp_path)

    assert result["status"] == "ok" and result["error"] is None
    assert [c["topic_key"] for c in result["candidates"]] == ["issue:WAIO-806", "issue:WAIO-807"]
    assert result["counts"]["quiet"] == 6
    assert result["counts"]["items"] == 2
    assert result["counts"]["excluded"] == {}
    assert result["next_cursor"] == {"updated_at": "2026-09-20T02:20:00Z", "id": "issue-808"}


def test_collect_keeps_discussions_status_title_human_edits_and_non_banner_issues(
    multica: Path, tmp_path: Path,
) -> None:
    """Comments, status changes, title changes, human edits on banner issues, member-created issues,
    meta-issues quoting the banner phrase, recurring experiment dashboards without the banner, and
    explicit `maint add-evidence` must all continue working without suppression."""
    agent_edit = {**edit("2026-09-20T01:00:00Z", "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    member_edit = {**edit("2026-09-20T01:00:00Z", "description_updated"), "actor_type": "member", "actor_id": MEMBER}
    title_edit = {**edit("2026-09-20T01:00:00Z", "title_changed", **{"from": "old", "to": "new"}),
                  "actor_type": "member", "actor_id": MEMBER}
    save(multica, {
        "issues": [
            # Banner issue WITH member comment -> keep
            issue(811, "2026-09-10T00:00:00Z", "2026-09-20T01:00:00Z", creator_type="agent", creator_id=ANALYST,
                  description=AUTO_BANNER),
            # Banner issue WITH non-excluded agent comment -> keep
            issue(812, "2026-09-10T00:00:00Z", "2026-09-20T01:01:00Z", creator_type="agent", creator_id=ANALYST,
                  description=AUTO_BANNER),
            # Banner issue WITH status_changed -> keep
            issue(813, "2026-09-10T00:00:00Z", "2026-09-20T01:02:00Z", status="done",
                  creator_type="agent", creator_id=ANALYST, description=AUTO_BANNER),
            # Banner issue WITH title_changed -> keep
            issue(814, "2026-09-10T00:00:00Z", "2026-09-20T01:03:00Z", creator_type="agent", creator_id=ANALYST,
                  description=AUTO_BANNER),
            # Banner issue WITH member-authored description_updated -> keep
            issue(815, "2026-09-10T00:00:00Z", "2026-09-20T01:04:00Z", creator_type="agent", creator_id=ANALYST,
                  description=AUTO_BANNER),
            # Metadata opt-in issue WITH member comment -> keep
            issue(816, "2026-09-10T00:00:00Z", "2026-09-20T01:05:00Z", creator_type="member", creator_id=MEMBER,
                  description="auto metrics", metadata={"ai_wiki_ignore_description_edits": True}),
            # Metadata opt-in issue WITH status_changed -> keep
            issue(817, "2026-09-10T00:00:00Z", "2026-09-20T01:06:00Z", status="done",
                  creator_type="member", creator_id=MEMBER, description="auto metrics",
                  metadata={"ai_wiki_ignore_description_edits": True}),
            # Member-created issue containing banner text (no metadata) -> keep
            issue(818, "2026-09-10T00:00:00Z", "2026-09-20T01:07:00Z", creator_type="member", creator_id=MEMBER,
                  description=AUTO_BANNER),
            # Agent-created bug report quoting the full banner verbatim in a second paragraph -> keep
            issue(819, "2026-09-10T00:00:00Z", "2026-09-20T01:08:00Z", creator_type="agent", creator_id=ANALYST,
                  description=(
                      "## User request\n   \n"
                      "> 本单由脚本自动维护（WAIO-800），每 2 小时更新一次。描述会被整体覆盖，请不要手改。"
                  )),
            # Agent-created issue quoting the phrase mid-sentence on line 1 -> keep
            issue(820, "2026-09-10T00:00:00Z", "2026-09-20T01:09:00Z", creator_type="agent", creator_id=ANALYST,
                  description="排查为什么「本单由脚本自动维护」和「描述会被整体覆盖」被跳过"),
            # Agent-created recurring dashboard card without overwrite banner -> keep
            issue(821, "2026-09-10T00:00:00Z", "2026-09-20T01:10:00Z", creator_type="agent", creator_id=ANALYST,
                  description=(
                      "母单 WAIO-700：固定读数卡，每天 10:00 前更新到前一天 24:00。"
                      "有问题直接在本卡评论里问。"
                  )),
            # Metadata opt-in issue WITH title_changed -> keep
            issue(822, "2026-09-10T00:00:00Z", "2026-09-20T01:11:00Z", creator_type="member", creator_id=MEMBER,
                  description="auto metrics", metadata={"ai_wiki_ignore_description_edits": True}),
            # Agent-created issue with None description -> keep (no crash)
            issue(823, "2026-09-10T00:00:00Z", "2026-09-20T01:12:00Z", creator_type="agent", creator_id=ANALYST,
                  description=None),
            # Ordinary EN bug report mentioning "description is overwritten" without automation qualifier -> keep
            issue(824, "2026-09-10T00:00:00Z", "2026-09-20T01:13:00Z", creator_type="agent", creator_id=ANALYST,
                  description="Bug in editor sync. The description is overwritten when two tabs save."),
            # ATX headings containing punctuation before banner phrases -> keep
            issue(825, "2026-09-10T00:00:00Z", "2026-09-20T01:14:00Z", creator_type="agent", creator_id=ANALYST,
                  description="## 1. This issue is auto-maintained by a script"),
            issue(826, "2026-09-10T00:00:00Z", "2026-09-20T01:15:00Z", creator_type="agent", creator_id=ANALYST,
                  description="# Alert! 本单由脚本自动维护触发刷屏"),
            # Heading or plain intro immediately followed by quoted banner without blank line -> keep
            issue(827, "2026-09-10T00:00:00Z", "2026-09-20T01:16:00Z", creator_type="agent", creator_id=ANALYST,
                  description="## User request\n> 本单由脚本自动维护（WAIO-800），描述会被整体覆盖。"),
            issue(828, "2026-09-10T00:00:00Z", "2026-09-20T01:17:00Z", creator_type="agent", creator_id=ANALYST,
                  description="Observed banner:\n> 本单由脚本自动维护（WAIO-800），描述会被整体覆盖。"),
            # Fenced code block quoting the banner -> keep
            issue(829, "2026-09-10T00:00:00Z", "2026-09-20T01:18:00Z", creator_type="agent", creator_id=ANALYST,
                  description="```markdown\n> 本单由脚本自动维护（WAIO-800），描述会被整体覆盖。\n```"),
        ],
        "comments": {
            "issue-811": [comment("c-811", "2026-09-20T01:00:00Z", "Decision: pause this item.")],
            "issue-812": [comment("c-812", "2026-09-20T01:01:00Z", "Anomaly found in readout.", author=ANALYST)],
            "issue-816": [comment("c-816", "2026-09-20T01:05:00Z", "Confirmed root cause.")],
        },
        "timelines": {
            "issue-811": [agent_edit],
            "issue-812": [agent_edit],
            "issue-813": [agent_edit, status_change("2026-09-20T01:02:00Z", "in_progress", "done")],
            "issue-814": [agent_edit, title_edit],
            "issue-815": [member_edit],
            "issue-816": [agent_edit],
            "issue-817": [agent_edit, status_change("2026-09-20T01:06:00Z", "in_progress", "done")],
            "issue-818": [agent_edit],
            "issue-819": [agent_edit],
            "issue-820": [agent_edit],
            "issue-821": [agent_edit],
            "issue-822": [agent_edit, title_edit],
            "issue-823": [agent_edit],
            "issue-824": [agent_edit],
            "issue-825": [agent_edit],
            "issue-826": [agent_edit],
            "issue-827": [agent_edit],
            "issue-828": [agent_edit],
            "issue-829": [agent_edit],
        },
    })

    result = run(tmp_path)

    assert result["status"] == "ok" and result["error"] is None
    assert [c["topic_key"] for c in result["candidates"]] == [f"issue:WAIO-{n}" for n in range(811, 830)]
    assert result["counts"]["quiet"] == 0

    # Explicit `maint add-evidence` must still work on both banner and metadata opt-in issues.
    for ident in ("WAIO-811", "WAIO-816"):
        ev = collect_issues.issue_evidence(
            ident, None, autopilot=AUTOPILOT, exclude_agents=[MAINTAINER, AUDITOR],
            cache_dir=tmp_path / f"add-{ident}",
        )
        assert ev["origin"]["identifier"] == ident


def test_collect_excludes_parent_issue_children_pre_fetch_and_cli_forwards_config(
    multica: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-12-09 (0.3.59): issues.exclude_parent_issues skips children before comment/timeline calls,
    leaves the parent issue collectable, keeps explicit add-evidence working, fails closed on a bare
    string misconfiguration, and is forwarded end-to-end by aiwiki.cli.maint._collect_issues."""
    from aiwiki.cli import maint as maint_cli

    save(multica, {
        "runs": [],
        "issues": [
            issue(900, "2026-09-10T00:00:00Z", "2026-09-21T00:00:00Z", parent_issue_id=None),
            issue(901, "2026-09-10T00:00:00Z", "2026-09-21T01:00:00Z", parent_issue_id="issue-900"),
            issue(902, "2026-09-10T00:00:00Z", "2026-09-21T02:00:00Z", parent_issue_id="issue-other"),
        ],
        "comments": {
            "issue-900": [comment("c-900", "2026-09-21T00:00:00Z", "Parent daily summary.")],
            "issue-901": [comment("c-901", "2026-09-21T01:00:00Z", "Child ad metric.")],
            "issue-902": [comment("c-902", "2026-09-21T02:00:00Z", "Unrelated child update.")],
        },
        "timelines": {
            "issue-900": [],
            "issue-902": [],
        },
    })

    result = run(tmp_path, exclude_parent_issues=["issue-900"])
    assert result["status"] == "ok" and result["error"] is None
    assert [c["topic_key"] for c in result["candidates"]] == ["issue:WAIO-900", "issue:WAIO-902"]
    assert result["counts"]["excluded"] == {"excluded_parent": 1}
    assert result["next_cursor"] == {"updated_at": "2026-09-21T02:00:00Z", "id": "issue-902"}
    all_calls = calls(multica)
    assert not any(c[:3] == ["issue", "comment", "list"] and c[3] == "issue-901" for c in all_calls)
    assert not any(c[:2] == ["issue", "timeline"] and c[2] == "issue-901" for c in all_calls)

    # Explicit `maint add-evidence` can still freeze a specific child issue on demand.
    ev = collect_issues.issue_evidence(
        "WAIO-901", None, autopilot=AUTOPILOT, exclude_agents=[MAINTAINER, AUDITOR],
        cache_dir=tmp_path / "add-WAIO-901",
    )
    assert ev["origin"]["identifier"] == "WAIO-901"

    # Misconfigured bare string fails closed without moving the cursor.
    bad = run(tmp_path / "bad", exclude_parent_issues="issue-900")  # type: ignore[arg-type]
    assert bad["status"] == "failed" and bad["next_cursor"] == CURSOR
    assert "exclude_parent_issues" in (bad["error"] or "")

    # CLI _collect_issues forwards config["exclude_parent_issues"] end-to-end.
    enqueued_topics: list[str] = []
    monkeypatch.setattr(maint_cli, "_cursor", lambda _b, _n: {"value": CURSOR, "etag": "e1"})
    monkeypatch.setattr(
        maint_cli, "_enqueue",
        lambda _b, _r, items: enqueued_topics.extend(i["topic_key"] for i in items)
        or {"created": len(items), "merged": 0, "duplicate": 0},
    )
    monkeypatch.setattr(maint_cli, "_move", lambda _b, _r, _n, _rec, val: {"updated_at": val["updated_at"]})
    cli_res = maint_cli._collect_issues(
        "solvely-wiki", "run-1", tmp_path / "cli-work", tmp_path / "cli-cache",
        {
            "autopilot": AUTOPILOT,
            "exclude_agents": [MAINTAINER, AUDITOR],
            "exclude_parent_issues": ["issue-900"],
        },
    )
    assert cli_res["status"] == "ok"
    assert enqueued_topics == ["issue:WAIO-900", "issue:WAIO-902"]


def test_collect_issues_emits_content_counts_and_demotes_status_only_settled_issues(
    multica: Path, tmp_path: Path,
) -> None:
    """2026-12-19 (0.3.76): pure status-only settled issues (0 kept comments, 0 meaningful edits,
    no decision) are still collected and queued (never dropped) at delta (40) instead of
    issue_signal (60), while substantive settled issues stay 60 and same-topic ready merges
    upgrade 40 -> 60 when comments or decisions arrive later."""
    import base64

    agent_edit = {**edit("2026-09-20T01:00:00Z", "description_updated"), "actor_type": "agent", "actor_id": ANALYST}
    member_edit = {**edit("2026-09-20T01:00:00Z", "description_updated"), "actor_type": "member", "actor_id": MEMBER}
    title_edit = {**edit("2026-09-20T01:00:00Z", "title_changed", **{"from": "old", "to": "new"}),
                  "actor_type": "member", "actor_id": MEMBER}
    close_done = status_change("2026-09-20T02:00:00Z", "in_review", "done")
    close_cancelled = status_change("2026-09-20T02:01:00Z", "in_progress", "cancelled")

    save(multica, {
        "issues": [
            # 1) Pure status-only close -> done (0 comments, 0 edits) -> demoted to 40
            issue(951, "2026-09-10T00:00:00Z", "2026-09-20T02:00:00Z", status="done"),
            # 2) Pure status-only close -> cancelled (0 comments, 0 edits) -> demoted to 40
            issue(952, "2026-09-10T00:00:00Z", "2026-09-20T02:01:00Z", status="cancelled"),
            # 3) Status-only close + ONLY system & excluded-agent comments -> still 0 kept -> demoted to 40
            issue(953, "2026-09-10T00:00:00Z", "2026-09-20T02:02:00Z", status="done"),
            # 4) Settled + non-excluded agent comment (0 member comments) -> stays 60
            issue(954, "2026-09-10T00:00:00Z", "2026-09-20T02:03:00Z", status="done"),
            # 5) Settled + member comment (no decision keyword) -> stays 60
            issue(955, "2026-09-10T00:00:00Z", "2026-09-20T02:04:00Z", status="done"),
            # 6) Settled + description edit (0 comments) -> stays 60
            issue(956, "2026-09-10T00:00:00Z", "2026-09-20T02:05:00Z", status="done"),
            # 7) Settled + title edit (0 comments) -> stays 60
            issue(957, "2026-09-10T00:00:00Z", "2026-09-20T02:06:00Z", status="done"),
            # 8) Unsettled + member decision -> stays 60
            issue(958, "2026-09-10T00:00:00Z", "2026-09-20T02:07:00Z", status="in_progress"),
            # 9) Script-maintained banner card closed alongside automated agent description overwrite -> 40
            issue(959, "2026-09-10T00:00:00Z", "2026-09-20T02:08:00Z", status="done",
                  creator_type="agent", creator_id=ANALYST, description=AUTO_BANNER),
            # 10) Script-maintained banner card closed alongside MEMBER description edit -> 60
            issue(960, "2026-09-10T00:00:00Z", "2026-09-20T02:09:00Z", status="done",
                  creator_type="agent", creator_id=ANALYST, description=AUTO_BANNER),
            # 11) Metadata opt-in card closed alongside member description edit (suppressed) -> 40
            issue(961, "2026-09-10T00:00:00Z", "2026-09-20T02:10:00Z", status="done",
                  creator_type="member", creator_id=MEMBER, description="auto metrics",
                  metadata={"ai_wiki_ignore_description_edits": True}),
            # 12) Metadata opt-in card closed alongside title edit (meaningful) -> 60
            issue(962, "2026-09-10T00:00:00Z", "2026-09-20T02:11:00Z", status="done",
                  creator_type="member", creator_id=MEMBER, description="auto metrics",
                  metadata={"ai_wiki_ignore_description_edits": True}),
        ],
        "comments": {
            "issue-953": [
                comment("c-sys", "2026-09-20T01:30:00Z", "system notice", author=ANALYST, type="system"),
                comment("c-ex", "2026-09-20T01:31:00Z", "maintainer note", author=MAINTAINER),
            ],
            "issue-954": [comment("c-ag", "2026-09-20T01:30:00Z", "Final report attached.", author=ANALYST)],
            "issue-955": [comment("c-mem", "2026-09-20T01:30:00Z", "Looks good, shipping now.", author=MEMBER)],
            "issue-958": [comment("c-dec", "2026-09-20T01:30:00Z", "Decision: keep rollout at 50%.", author=MEMBER)],
        },
        "timelines": {
            "issue-951": [close_done],
            "issue-952": [close_cancelled],
            "issue-953": [close_done],
            "issue-954": [close_done],
            "issue-955": [close_done],
            "issue-956": [member_edit, close_done],
            "issue-957": [title_edit, close_done],
            "issue-958": [status_change("2026-09-20T02:07:00Z", "todo", "in_progress")],
            "issue-959": [agent_edit, close_done],
            "issue-960": [member_edit, close_done],
            "issue-961": [member_edit, close_done],
            "issue-962": [title_edit, close_done],
        },
    })

    result = run(tmp_path)
    assert result["status"] == "ok" and result["error"] is None
    by_topic = {c["topic_key"]: c for c in result["candidates"]}
    assert set(by_topic) == {f"issue:WAIO-{n}" for n in range(951, 963)}  # none dropped

    assert by_topic["issue:WAIO-951"]["signals"] == {
        "decision": False, "status_changes": 1, "settled": True,
        "comments": 0, "member_comments": 0, "edits": 0,
    }
    assert by_topic["issue:WAIO-954"]["signals"] == {
        "decision": False, "status_changes": 1, "settled": True,
        "comments": 1, "member_comments": 0, "edits": 0,
    }
    assert by_topic["issue:WAIO-955"]["signals"] == {
        "decision": False, "status_changes": 1, "settled": True,
        "comments": 1, "member_comments": 1, "edits": 0,
    }
    assert by_topic["issue:WAIO-956"]["signals"]["edits"] == 1
    assert by_topic["issue:WAIO-959"]["signals"]["edits"] == 0
    assert by_topic["issue:WAIO-960"]["signals"]["edits"] == 1
    assert by_topic["issue:WAIO-961"]["signals"]["edits"] == 0
    assert by_topic["issue:WAIO-962"]["signals"]["edits"] == 1

    planned = {item["topic_key"]: item for item in planner.plan(result["candidates"])}
    expected_priorities = {
        "issue:WAIO-951": 40,
        "issue:WAIO-952": 40,
        "issue:WAIO-953": 40,
        "issue:WAIO-954": 60,
        "issue:WAIO-955": 60,
        "issue:WAIO-956": 60,
        "issue:WAIO-957": 60,
        "issue:WAIO-958": 60,
        "issue:WAIO-959": 40,
        "issue:WAIO-960": 60,
        "issue:WAIO-961": 40,
        "issue:WAIO-962": 60,
    }
    assert {k: planned[k]["priority"] for k in expected_priorities} == expected_priorities

    # Same-topic ready merge upgrades 40 -> 60 when a follow-up window adds a decision/comment,
    # and keeps 60 if a 60 item later gets a status-only update.
    def wire(item: dict[str, Any]) -> dict[str, Any]:
        return {
            **item,
            "files": [
                {"name": f["name"], "origin": f["origin"],
                 "content_b64": base64.b64encode(f["data"]).decode()}
                for f in item["files"]
            ],
        }

    bundle = tmp_path / "bundle"
    (bundle / ".okf").mkdir(parents=True)
    res1 = maint_state.enqueue(bundle, [wire(planned["issue:WAIO-951"])], principal="process:maint")
    item_id = res1["items"][0]["id"]
    assert maint_state.get_item(bundle, item_id)["priority"] == 40

    # Window 2: member comments a decision on WAIO-951 -> merges and upgrades ready item to 60.
    save(multica, {
        "issues": [issue(951, "2026-09-10T00:00:00Z", "2026-09-21T03:00:00Z", status="done")],
        "comments": {"issue-951": [comment("c-late", "2026-09-21T03:00:00Z", "Decision: archive v1.", author=MEMBER)]},
        "timelines": {"issue-951": [close_done]},
    })
    res_w2 = collect_issues.collect(
        result["next_cursor"], autopilot=AUTOPILOT, cache_dir=tmp_path / "cache-w2",
        exclude_agents=[MAINTAINER, AUDITOR],
    )
    planned_w2 = planner.plan(res_w2["candidates"])
    assert len(planned_w2) == 1 and planned_w2[0]["priority"] == 60
    res2 = maint_state.enqueue(bundle, [wire(planned_w2[0])], principal="process:maint")
    assert res2["items"][0]["result"] == "merged" and res2["items"][0]["id"] == item_id
    assert maint_state.get_item(bundle, item_id)["priority"] == 60

    # Reverse merge: a 60 item that later gets a status-only close stays at 60.
    res_hi = maint_state.enqueue(bundle, [wire(planned["issue:WAIO-954"])], principal="process:maint")
    hi_id = res_hi["items"][0]["id"]
    assert maint_state.get_item(bundle, hi_id)["priority"] == 60
    save(multica, {
        "issues": [issue(954, "2026-09-10T00:00:00Z", "2026-09-21T04:00:00Z", status="done")],
        "timelines": {"issue-954": [status_change("2026-09-21T04:00:00Z", "in_review", "done")]},
    })
    res_w3 = collect_issues.collect(
        result["next_cursor"], autopilot=AUTOPILOT, cache_dir=tmp_path / "cache-w3",
        exclude_agents=[MAINTAINER, AUDITOR],
    )
    planned_w3 = planner.plan(res_w3["candidates"])
    assert len(planned_w3) == 1 and planned_w3[0]["priority"] == 40
    res3 = maint_state.enqueue(bundle, [wire(planned_w3[0])], principal="process:maint")
    assert res3["items"][0]["result"] == "merged" and res3["items"][0]["id"] == hi_id
    assert maint_state.get_item(bundle, hi_id)["priority"] == 60

    # Triage reopen of a skipped status-only (40) item still assigns priority=45 (triage).
    res_so2 = maint_state.enqueue(bundle, [wire(planned["issue:WAIO-952"])], principal="process:maint")
    so2_id = res_so2["items"][0]["id"]
    maint_state.acquire_lease(bundle, "maintainer", principal="process:maint", run="run-t1")
    while True:
        claimed = maint_state.next_item(bundle, principal="process:maint", run="run-t1", more=True)["item"]
        assert claimed is not None
        if claimed["id"] == so2_id:
            break
    closed = maint_state.resolve(
        bundle, so2_id, {"outcome": "skipped", "reason": "no_durable_knowledge", "note": "status only"},
        principal="process:maint", run="run-t1",
    )
    maint_state.release_lease(bundle, "maintainer", principal="process:maint", run="run-t1")
    triage_bytes = b"# Triage\nmissed fact\n"
    triage_meta = {"name": "triage.md", "sha256": __import__("hashlib").sha256(triage_bytes).hexdigest(),
                   "bytes": len(triage_bytes), "origin": {"kind": "triage", "review": "tr_1", "auditor": "a"}}
    reopened = maint_state.triage_reopen(
        bundle, so2_id, by="process:auditor", review="tr_1",
        decision=(closed["resolution"]["at"], closed["resolution"]["run"]),
        file=(triage_meta, triage_bytes), lead="Triage tr_1: missed",
        priority=planner.PRIORITY["triage"],
    )
    assert reopened["status"] == "ready" and reopened["priority"] == planner.PRIORITY["triage"] == 45
