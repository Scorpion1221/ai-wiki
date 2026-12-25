"""External audit (design §2.3, §5.3–§5.5, acceptance §10.1 ``test_audit_changeset.py``).

The writer derives the audit backlog and judges audit changesets (A1–A8) with no agent: an
auditor anywhere reads GET /audit/backlog and proposes verdicts; the service stamps
``verified``, ``generated`` and ``status``. The real outputs of the failed Codex audits
71ea85ca9c20 and e94c8b707aea are replayed as audit changesets.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from gate_fixture import AI_STUDY, AIO_AB, METRIC, Gate, cite, clone, concept, git, wait_for

from aiwiki.cli import main as cli
from aiwiki.cli import maint, workspace
from aiwiki.cli import review as review_cli
from aiwiki.engine.document import parse_document
from aiwiki.engine.validate import body_spill_errors
from aiwiki.runtime import audit, changeset
from aiwiki.service import auth, worker
from aiwiki.service import ingest as I

AUDITOR = "process:ai-wiki-auditor"
EPOCH = "2026-09-20T00:00:00Z"  # after every fixture generation but AIO_AB's (2026-09-23T15:46Z)
ORPHAN = f"  - {{by: {audit.AUDITOR}, at: 2026-09-19T20:56:59Z}}"
RUN = "AUD-1"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    gate = Gate(tmp_path, monkeypatch, AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=EPOCH)
    yield gate
    gate.close()


def lease(gate: Gate, token: str = "auditor", run: str = RUN) -> None:
    response = gate.client.post("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers(token, run))
    assert response.status_code == 200, response.text


def review(gate: Gate, rel: str, verdict: object = "verified", **extra) -> dict:
    """A review of the published version, which the writer syncs to before it judges."""
    base = changeset.content_hash(git(gate.remote, "show", f"main:{rel}"))
    return {"path": rel, "base": base, "verdict": verdict, "note": "every claim matches the cited packet", **extra}


def submit(gate: Gate, *reviews: dict, token: str = "auditor", run: str | None = RUN, dry_run: bool = False):
    request = {"schema": changeset.SCHEMA, "kind": "audit", "base_revision": gate.head(), "reviews": list(reviews)}
    return gate.post(request, token=token, run=run, dry_run=dry_run)


def backlog(gate: Gate, token: str = "auditor") -> dict:
    response = gate.client.get("/audit/backlog", params={"bundle": "kb-a"}, headers=gate.headers(token))
    assert response.status_code == 200, response.text
    return response.json()


def due(gate: Gate) -> list[tuple[str, str]]:
    return [(entry["path"], entry["reason"]) for entry in backlog(gate)["concepts"]]


def published(gate: Gate, rel: str) -> dict:
    return parse_document(git(gate.remote, "show", f"main:{rel}") + "\n").frontmatter


def push(gate: Gate, rel: str, text: str, message: str = "hand edit") -> str:
    """Someone pushes past the writer (no service trailer); the writer fetches it."""
    other = clone(gate.remote, gate.tmp / f"other-{len(list(gate.tmp.glob('other-*')))}")
    (other / rel).parent.mkdir(parents=True, exist_ok=True)
    (other / rel).write_text(text, encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-qm", message)
    git(other, "push", "-q", "origin", "main")
    git(gate.writer, "fetch", "-q")
    return git(other, "rev-parse", "HEAD")


def narrowed(text: str) -> str:
    return text.replace("Redacted fixture body.", "Redacted body.")


def later(monkeypatch, hours: float, *modules) -> None:
    """The writer's trusted clock (and the review CLI's) ``hours`` ahead: A4's delay passes."""
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=hours)
    for module in (audit, *modules):
        monkeypatch.setattr(module, "datetime", Later)


# --- the backlog (design §5.3) --------------------------------------------------------------------


def test_the_backlog_lists_unverified_generations_since_the_epoch(gate) -> None:
    found = backlog(gate)

    assert [(entry["path"], entry["reason"]) for entry in found["concepts"]] == [(AIO_AB, "generation")]
    entry = found["concepts"][0]
    assert entry["base"] == changeset.content_hash(gate.read(AIO_AB))
    assert entry["generated"] == {"by": "process:ai-wiki-curator", "at": "2026-09-23T15:46:00Z"}
    assert entry["verification_current"] is False and entry["status"] == "draft"
    assert entry["sources"] and all(rel.startswith("sources/") for rel in entry["sources"])
    assert (found["mode"], found["epoch"], found["revision"]) == ("external", EPOCH, gate.remote_head())
    assert (found["shown"], found["total"], found["truncated"]) == (1, 1, False)
    # Nothing a curator wrote to hand the audit over is part of it.
    assert set(entry) == {"path", "base", "type", "title", "status", "generated", "verification_current",
                          "sources", "reason", "since"}
    assert entry["since"] == entry["generated"]["at"]


def test_the_backlog_is_derived_so_any_rebuild_agrees(gate) -> None:
    lease(gate)
    assert submit(gate, review(gate, AIO_AB, "unverified")).status_code == 201
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nA hand note.", 1))
    owned = gate.post(gate.request(gate.put("metrics/owned.md", concept("Owned"))), token="owner")
    assert owned.status_code == 201

    served = backlog(gate)
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=EPOCH)  # a restart holds no backlog state to lose
    rebuilt = audit.backlog(gate.writer, auditors=gate.appmod._auditors(), now=datetime.now(UTC))

    assert sorted((entry["path"], entry["reason"]) for entry in served["concepts"]) == [
        ("metrics/owned.md", "generation"), (METRIC, "external")]
    assert rebuilt["concepts"] == served["concepts"] == backlog(gate)["concepts"]


def test_older_concepts_are_released_a_seed_a_day(gate) -> None:
    epoch = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")  # AIO_AB is older
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=epoch, AIWIKI_AUDIT_SEED_PER_DAY="0")
    assert backlog(gate)["concepts"] == [] and backlog(gate)["seed"] == {
        "per_day": 0, "waiting": 1, "released": 0, "reviewed": 0}

    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=epoch, AIWIKI_AUDIT_SEED_PER_DAY="1")
    assert due(gate) == [(AIO_AB, "seed")]
    lease(gate)
    job = submit(gate, review(gate, AIO_AB, "unverified")).json()

    assert job["reviews"][0]["seed"] is True
    assert backlog(gate)["seed"] == {"per_day": 1, "waiting": 0, "released": 0, "reviewed": 1}


def test_a_push_past_the_service_puts_its_concepts_under_review(gate) -> None:
    """External attention (§5.3): a hand edit keeps ``generated`` and ``verified`` as they were,
    so its verified concept stays verification-current, yet it is due for review."""
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nA hand note.", 1))
    assert published(gate, METRIC)["verified"] and (METRIC, "external") in due(gate)

    lease(gate)
    assert submit(gate, review(gate, METRIC)).status_code == 201

    assert (METRIC, "external") not in due(gate)
    push(gate, METRIC, gate.read(METRIC).replace("A hand note.", "A second hand note."))
    assert (METRIC, "external") in due(gate)  # another push is another version to review
    # A generation after the push is a generation to review, due since the service stamped it.
    git(gate.writer, "merge", "-q", "--ff-only", "origin/main")  # the curator's base is the pushed version
    assert gate.post(gate.request()).status_code == 201
    entry = next(entry for entry in backlog(gate)["concepts"] if entry["path"] == METRIC)
    assert (entry["reason"], entry["since"]) == ("generation", published(gate, METRIC)["generated"]["at"])
    # Only a later service commit settles a push, never the stamps the push itself writes.
    forged = re.sub(r"(?m)^generated:.*\n(?:  .*\n)*", "generated: {by: process:ai-wiki-auditor, at: "
                    "'2099-01-01T00:00:00Z'}\nverified:\n- {by: process:ai-wiki-auditor, at: 2099-01-02T00:00:00Z}\n",
                    gate.read(METRIC).replace("A second hand note.", "Revenue doubled."), count=1)
    push(gate, METRIC, re.sub(r"(?m)^verified:\n(?:- .*\n)+(?=sources:)", "", forged, count=1))
    assert published(gate, METRIC)["generated"]["by"] == AUDITOR and len(published(gate, METRIC)["verified"]) == 1
    assert (METRIC, "external") in due(gate)


def test_external_attention_follows_ancestry_not_commit_dates(gate) -> None:
    """A commit dated before the epoch (a slow clock, a rebase) or merged in from an old branch
    is still after the epoch in history: nothing below or inside it escapes review."""
    old = "2026-09-19T12:00:00Z"  # before EPOCH

    def commit(repo, message: str, date: str | None = None) -> None:
        git(repo, "add", "-A")
        dated = {"GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date} if date else {}
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", message], check=True, capture_output=True,
                       env={**os.environ, **dated})

    other = clone(gate.remote, gate.tmp / "other-dates")
    (other / METRIC).write_text(gate.read(METRIC).replace("# Summary", "# Summary\n\nA hand note.", 1),
                                encoding="utf-8")
    commit(other, "hand edit")
    (other / "notes.md").write_text("notes\n", encoding="utf-8")
    commit(other, "notes from a laptop whose clock is behind", old)
    git(other, "checkout", "-q", "-b", "topic", "HEAD~2")
    (other / AI_STUDY).write_text(gate.read(AI_STUDY) + "\nA branch note.\n", encoding="utf-8")
    commit(other, "branch edit", old)
    git(other, "checkout", "-q", "main")
    git(other, "merge", "-q", "--no-ff", "topic", "-m", "Merge topic")
    git(other, "push", "-q", "origin", "main")
    git(gate.writer, "fetch", "-q")

    assert {(METRIC, "external"), (AI_STUDY, "external")} <= set(due(gate))


def test_the_same_verdict_on_a_new_version_is_a_new_review(gate) -> None:
    """The idempotency key holds each review's base: a repeated verdict and note on a version
    pushed since is judged again, never deduplicated onto the old version's receipt."""
    lease(gate)
    sent = review(gate, AIO_AB, "unverified", note="lift not in S1")
    first = submit(gate, sent)
    assert first.status_code == 201 and submit(gate, sent).json()["id"] == first.json()["id"]  # a resend
    push(gate, AIO_AB, gate.read(AIO_AB).replace("Redacted fixture body.", "Redacted fixture body, edited."))
    assert (AIO_AB, "external") in due(gate)

    second = submit(gate, review(gate, AIO_AB, "unverified", note="lift not in S1"))

    assert second.json()["deduplicated"] is False and second.json()["id"] != first.json()["id"], second.text
    assert second.json()["reviews"][0]["base"] == changeset.content_hash(git(gate.remote, "show", f"main:{AIO_AB}"))
    assert (AIO_AB, "external") not in due(gate)


@pytest.mark.parametrize(("pushed", "verdict", "edit", "code"), [
    (lambda text: text.replace("# Summary", "# Summary\n\nConversion rose 40% in Q3.", 1), "unverified", None, None),
    (lambda text: text.replace("# Summary", "# Summary\n\nA hand note.", 1), "corrected",
     lambda text: text.replace("A hand note.", "A hand note. Lift was 12.5%."), "D_NOVEL_TOKEN"),
    (lambda text: re.sub(r"resource: /sources/\S+", "resource: https://example.com/elsewhere", text), "verified",
     None, "D_NO_EVIDENCE"),
])
def test_an_unverified_outcome_withdraws_the_verification_a_push_kept(gate, pushed, verdict, edit, code) -> None:
    """A push keeps ``generated`` and ``verified``, so the pushed version reads as verified. A
    review that does not verify it (by verdict or by downgrade) makes that verification
    historical: the service dates the generation at its own time, keeping its author."""
    before = published(gate, METRIC)
    push(gate, METRIC, pushed(gate.read(METRIC)))
    assert (METRIC, "external") in due(gate)
    lease(gate)
    extra = {"content": edit(git(gate.remote, "show", f"main:{METRIC}") + "\n")} if edit else {}

    job = submit(gate, review(gate, METRIC, verdict, **extra)).json()

    assert job["status"] == "done" and job["reviews"][0]["outcome"] == "unverified", job
    assert job["reviews"][0].get("downgrade") == code and job["commit"]
    after = published(gate, METRIC)
    assert after["verified"] == before["verified"] and after["generated"]["by"] == before["generated"]["by"]
    assert audit._instant(after["generated"]["at"]) > max(event["at"] for event in after["verified"])
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": METRIC},
                               headers=gate.headers("auditor")).json()["metadata"]
    assert (metadata["trust"], metadata["verification_current"]) == ("machine-confirmed", False)
    assert (METRIC, "external") not in due(gate)  # reviewed: new evidence brings a new version


def test_a_reverted_audit_returns_its_concept_to_the_backlog(gate) -> None:
    lease(gate)
    job = submit(gate, review(gate, AIO_AB)).json()
    assert due(gate) == []

    reverted = gate.client.post("/admin/revert", params={"bundle": "kb-a"}, headers=gate.headers("owner"),
                                json={"changeset": job["id"], "reason": "the auditor's token leaked"})

    assert reverted.status_code == 201, reverted.text
    assert due(gate) == [(AIO_AB, "generation")]


# --- the gate: A1–A8 (design §5.4) -------------------------------------------------------------------


def test_a_verified_review_is_stamped_by_the_service_and_leaves_the_backlog(gate) -> None:
    lease(gate)
    before = gate.read(AIO_AB)

    response = submit(gate, review(gate, AIO_AB))

    assert response.status_code == 201, response.text
    job = response.json()
    assert (job["kind"], job["mode"], job["status"], job["principal"], job["actor"]) == (
        "audit", "changeset", "done", AUDITOR, AUDITOR)
    assert job["audit"] == {"status": "passed", "verified_concepts": [AIO_AB], "unverified_concepts": [],
                            "corrected_concepts": []}
    assert job["concept_files"] == [AIO_AB] and job["validation"]["status"] == "passed"
    record = job["reviews"][0]
    assert (record["outcome"], record["base"]) == ("verified", changeset.content_hash(before))
    frontmatter = published(gate, AIO_AB)
    assert frontmatter["status"] == "stable" and frontmatter["generated"]["by"] == "process:ai-wiki-curator"
    event = frontmatter["verified"][-1]
    assert event["by"] == AUDITOR and job["started"] <= event["at"].strftime("%Y-%m-%dT%H:%M:%SZ") <= job["finished"]
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": AIO_AB},
                               headers=gate.headers("auditor")).json()["metadata"]
    assert (metadata["trust"], metadata["verification_current"]) == ("machine-confirmed", True)
    message = git(gate.remote, "log", "-1", "--format=%B", "main")
    assert f"Changeset: {job['id']}" in message and f"Principal: {AUDITOR}" in message and f"Run: {RUN}" in message
    assert due(gate) == []
    assert git(gate.writer, "status", "--porcelain") == ""


def test_an_audit_commit_redraws_the_graph_by_the_hourly_rule(gate) -> None:
    """Only a revert forces the redraw. An audit commits a stamp on each concept it reviews, hundreds
    a day: forced, it would put the graph back into every one of those commits."""
    lease(gate)
    first = submit(gate, review(gate, AIO_AB)).json()
    assert first["status"] == "done" and "viz.html" in first["changed_files"]  # the fixture's graph is months old
    push(gate, AIO_AB, gate.read(AIO_AB).replace("Redacted fixture body.", "Redacted fixture body, edited."))

    second = submit(gate, review(gate, AIO_AB)).json()

    assert second["status"] == "done" and AIO_AB in second["changed_files"], second
    assert "viz.html" not in second["changed_files"] and "visualization" not in second
    assert git(gate.writer, "status", "--porcelain") == ""


def test_a1_only_the_audit_scope_reviews(gate) -> None:
    head = gate.head()
    denied = submit(gate, review(gate, AIO_AB), token="curator")
    assert denied.status_code == 403 and "lacks scope" in denied.json()["detail"]
    with pytest.raises(auth.PrincipalsError, match="must not hold both curate and audit"):
        auth.parse({"principals": [{"id": "process:ai-wiki-auditor", "token_sha256": "0" * 64,
                                    "scopes": ["read", "audit", "curate"]}]})
    gate.assert_untouched(head)


def test_a2_an_auditor_reviews_only_the_backlog_and_a_human_anything(gate) -> None:
    lease(gate)
    head = gate.head()

    outside = submit(gate, review(gate, METRIC))
    missing = submit(gate, {**review(gate, METRIC), "path": "metrics/no-such-concept.md"})

    assert outside.status_code == 422 and outside.json()["errors"][0]["code"] == "audit_scope"
    assert "not in the audit backlog" in outside.json()["errors"][0]["message"]
    assert missing.status_code == 422 and missing.json()["errors"][0]["code"] == "audit_scope"
    gate.assert_untouched(head)
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", RUN))
    lease(gate, "owner")
    human = submit(gate, review(gate, METRIC), token="owner")
    assert human.status_code == 201, human.text
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": METRIC},
                               headers=gate.headers("owner")).json()["metadata"]
    assert metadata["trust"] == "human-reviewed" and published(gate, METRIC)["verified"][-1]["by"] == "human:owner"


def test_a3_a_review_of_another_version_is_a_conflict(gate) -> None:
    lease(gate)
    stale = review(gate, AIO_AB)
    push(gate, AIO_AB, gate.read(AIO_AB).replace("Redacted fixture body.", "Redacted fixture body, edited."))
    head = gate.remote_head()

    response = submit(gate, stale)

    assert response.status_code == 409, response.text
    assert response.json()["conflicts"][0]["path"] == AIO_AB
    assert gate.remote_head() == head


def test_a4_no_reviewer_verifies_its_own_generation(gate) -> None:
    owned = gate.post(gate.request(gate.put("metrics/owned.md", concept("Owned"))), token="owner")
    assert owned.status_code == 201 and ("metrics/owned.md", "generation") in due(gate)
    lease(gate, "owner")

    own = submit(gate, review(gate, "metrics/owned.md"), token="owner")

    assert own.status_code == 422 and own.json()["errors"][0]["code"] == "self_verification"
    # By class too: one auditor never verifies another auditor's correction.
    second = "process:ai-wiki-auditor-2"
    original = gate.read(AIO_AB)
    (gate.writer / AIO_AB).write_text(original.replace("'process:ai-wiki-curator'", AUDITOR), encoding="utf-8")
    request = {"schema": changeset.SCHEMA, "kind": "audit", "base_revision": gate.head(),
               "reviews": [review(gate, AIO_AB)]}
    judged = audit.evaluate_review(gate.writer, request, actor=second, now=datetime.now(UTC),
                                   scope={AIO_AB: {"reason": "generation"}},
                                   auditors=audit.AUDITOR_ACTORS | {second})
    pushed = audit.evaluate_review(gate.writer, request, actor=second, now=datetime.now(UTC),
                                   scope={AIO_AB: {"reason": "external"}}, auditors=audit.AUDITOR_ACTORS | {second})
    # The author's own review of a push its generation still names counts only SELF_REVIEW_DELAY
    # past that generation, as current_verified reads it; until then the gate refuses it.
    at = audit._instant(parse_document(gate.read(AIO_AB)).frontmatter["generated"]["at"])
    early, late = (audit.evaluate_review(gate.writer, request, actor=AUDITOR, now=at + timedelta(hours=hours),
                                         scope={AIO_AB: {"reason": "external"}}, auditors=audit.AUDITOR_ACTORS)
                   for hours in (11, 13))
    (gate.writer / AIO_AB).write_text(original, encoding="utf-8")
    assert judged["errors"][0]["code"] == "self_verification"
    assert pushed["status"] == "would_apply"  # a push since then is someone else's version to review
    assert early["errors"][0]["code"] == "self_verification" and late["status"] == "would_apply", (early, late)


def test_a4_a_correction_is_reviewed_by_a_later_run_never_its_own(gate, monkeypatch) -> None:
    """A correction is the auditor's new generation, unverified (rule 2). It returns to the
    backlog as a ``correction`` (rule 3): neither the run that wrote it nor, before
    SELF_REVIEW_DELAY has passed by the writer's clock, any other run label of the auditor (the
    same session renamed) may judge it; a later session may, and only its verified or
    unverified judgement settles it. The read side counts that later event, not an earlier one."""
    lease(gate)
    job = submit(gate, review(gate, AIO_AB, "corrected", content=narrowed(gate.read(AIO_AB)))).json()
    record = job["reviews"][0]
    assert (record["outcome"], record["run"]) == ("corrected", RUN) and job["audit"]["status"] == "needs_attention"
    assert job["audit"]["verified_concepts"] == [] and job["audit"]["corrected_concepts"] == [AIO_AB]
    after = published(gate, AIO_AB)
    assert after["generated"]["by"] == AUDITOR and after["verified"] == parse_document(
        gate.read(AIO_AB)).frontmatter["verified"]  # history kept, no event of its own
    entry = next(entry for entry in backlog(gate)["concepts"] if entry["path"] == AIO_AB)
    assert (entry["reason"], entry["corrected_run"], entry["base"], entry["legacy"]) == (
        "correction", RUN, record["content_hash"], False)
    assert entry["since"] == after["generated"]["at"] and entry["verification_current"] is False
    assert audit._instant(entry["reviewable_at"]) == audit._instant(job["finished"]) + audit.SELF_REVIEW_DELAY

    again = submit(gate, review(gate, AIO_AB))  # the same run: its own edit
    assert again.status_code == 422 and again.json()["errors"][0]["code"] == "self_verification", again.text
    assert "in the run that wrote it" in again.json()["errors"][0]["message"]
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", RUN))
    lease(gate, run="AUD-2")
    renamed = submit(gate, review(gate, AIO_AB), run="AUD-2")  # a new label in the same session
    assert renamed.status_code == 422 and renamed.json()["errors"][0]["code"] == "self_verification", renamed.text
    assert f"before {entry['reviewable_at']}, 12 h after its generation" in renamed.json()["errors"][0]["message"]

    later(monkeypatch, 13)
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", "AUD-2"))
    lease(gate)
    assert submit(gate, review(gate, AIO_AB)).json()["errors"][0]["code"] == "self_verification"  # still its own
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", RUN))
    lease(gate, run="AUD-2")
    next_day = submit(gate, review(gate, AIO_AB), run="AUD-2")
    assert next_day.status_code == 201 and next_day.json()["reviews"][0]["outcome"] == "verified", next_day.text
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": AIO_AB},
                               headers=gate.headers("auditor")).json()["metadata"]
    assert metadata["verification_current"] is True and metadata["current_verified_by"] == [AUDITOR]
    assert (AIO_AB, "correction") not in due(gate)


def test_a_correction_back_to_a_reviewed_version_is_due_again_and_names_the_newest_run(gate, monkeypatch) -> None:
    """Rule 5: an older judgement of the same bytes does not settle what a correction wrote
    since. AUD-1 verifies AIO_AB; a push adds a claim; AUD-2 deletes exactly that claim, so its
    correction leaves the version AUD-1 verified, now the auditor's unverified generation. It
    is due again, and its correcting run is AUD-2's (the newest), whatever order the receipts
    are read in; only a review newer than the correction settles it."""
    lease(gate)
    assert submit(gate, review(gate, AIO_AB)).json()["reviews"][0]["outcome"] == "verified"
    judged = changeset.content_hash(gate.read(AIO_AB))
    push(gate, AIO_AB, gate.read(AIO_AB).replace("Redacted fixture body.", "Redacted fixture body. It won by 9%."))
    assert (AIO_AB, "external") in due(gate)
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", RUN))
    lease(gate, run="AUD-2")
    pushed = git(gate.remote, "show", f"main:{AIO_AB}") + "\n"
    job = submit(gate, review(gate, AIO_AB, "corrected", content=pushed.replace(" It won by 9%.", "")),
                 run="AUD-2").json()
    assert job["reviews"][0]["outcome"] == "corrected" and job["reviews"][0]["content_hash"] == judged, job

    entry = next(entry for entry in backlog(gate)["concepts"] if entry["path"] == AIO_AB)
    assert (entry["reason"], entry["base"], entry["corrected_run"], entry["legacy"]) == (
        "correction", judged, "AUD-2", False)
    later(monkeypatch, 13)
    gate.client.delete("/maint/lease/auditor", params={"bundle": "kb-a"}, headers=gate.headers("auditor", "AUD-2"))
    lease(gate, run="AUD-3")
    assert submit(gate, review(gate, AIO_AB, "unverified"), run="AUD-3").json()["reviews"][0]["outcome"] == \
        "unverified"
    assert AIO_AB not in [path for path, _reason in due(gate)]  # a judgement newer than the correction


def test_the_newest_correction_names_the_run_whatever_order_receipts_are_read(tmp_path, monkeypatch) -> None:
    """Two runs wrote the same bytes: the newest receipt by finish names the correcting run and
    time (A4); job ids are random, so the order the job files are listed in must not decide."""
    jobs = tmp_path / ".okf" / "jobs"
    jobs.mkdir(parents=True)

    def receipt(job_id: str, run: str, finished: str, **review) -> None:
        (jobs / f"{job_id}.json").write_text(json.dumps({
            "id": job_id, "kind": "audit", "mode": "changeset", "status": "done", "run": run, "started": finished,
            "finished": finished, "reviews": [{"path": "m.md", "base": "b0", "content_hash": "c1",
                                               "verdict": "corrected", "outcome": "corrected", "run": run,
                                               **review}]}), encoding="utf-8")

    receipt("0000", "AUD-2", "2026-10-17T02:00:00Z")
    receipt("ffff", "AUD-1", "2026-10-16T02:00:00Z")
    receipt("8888", "AUD-0", "2026-10-15T02:00:00Z", base="b9", verdict="verified", outcome="verified",
            content_hash="c1")  # an older judgement of the same bytes
    listed = I.changeset_jobs(tmp_path)
    for order in (listed, listed[::-1]):
        monkeypatch.setattr(I, "changeset_jobs", lambda _bundle, order=order: list(order))
        reviewed, _seeded, corrected = audit.review_records(tmp_path)
        assert corrected[("m.md", "c1")] == {"run": "AUD-2", "at": audit._instant("2026-10-17T02:00:00Z"),
                                             "order": 2, "legacy": False}
        assert reviewed[("m.md", "c1")] < corrected[("m.md", "c1")]["order"]  # it settles nothing


def test_receipts_finished_within_one_second_keep_their_order(tmp_path) -> None:
    """A correction and the review after it can finish in the same second (CI does): their order
    comes from ``finished_ns``, never from the random job ids, or the review would not settle it."""
    jobs = tmp_path / ".okf" / "jobs"
    jobs.mkdir(parents=True)
    second = "2026-10-17T02:00:00Z"
    for job_id, ns, review in (
            ("ffff", 1, {"verdict": "corrected", "outcome": "corrected", "base": "b0", "run": "AUD-2"}),
            ("0000", 2, {"verdict": "unverified", "outcome": "unverified", "base": "c1", "run": "AUD-3"})):
        (jobs / f"{job_id}.json").write_text(json.dumps({
            "id": job_id, "kind": "audit", "mode": "changeset", "status": "done", "run": review["run"],
            "started": second, "finished": second, "finished_ns": ns,
            "reviews": [{"path": "m.md", "content_hash": "c1", **review}]}), encoding="utf-8")
    reviewed, _seeded, corrected = audit.review_records(tmp_path)
    assert reviewed[("m.md", "c1")] > corrected[("m.md", "c1")]["order"]  # the later review settles it


def test_legacy_corrections_wait_behind_new_work_and_never_page(gate) -> None:
    """Legacy corrections (rule 4): an auditor's correction that stamped itself verified before
    A4 (rule 1 reads it unverified), or a Codex audit's left unverified, has no receipt written
    under A4's rule. It is due as a ``legacy`` ``correction`` that any auditor run may review,
    after every new generation, external change and receipted correction but before seeds, and
    /maint/status leaves it out of the age the watchdog pages on, as it does seeds. A receipted
    correction is new work, due from its correction."""
    epoch = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")  # every fixture is older
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=epoch, AIWIKI_AUDIT_SEED_PER_DAY="1")
    stamp = "2026-10-08T23:14:12Z"
    selfish = re.sub(r"(?m)^generated:\n(?:  .*\n)+", f"generated:\n  by: {AUDITOR}\n  at: '{stamp}'\n",
                     gate.read(METRIC), count=1)
    selfish = selfish.replace("verified:\n", f"verified:\n- {{by: {AUDITOR}, at: {stamp}}}\n", 1)
    push(gate, METRIC, selfish, "Changeset: legacy-review\n\nreview: 1 concept(s)")
    assert published(gate, METRIC)["verified"][0]["by"] == AUDITOR
    assert due(gate) == [(METRIC, "correction"), (AIO_AB, "seed")]
    lease(gate)
    assert submit(gate, review(gate, AIO_AB, "corrected", content=narrowed(gate.read(AIO_AB)))).status_code == 201
    owned = gate.post(gate.request(gate.put("metrics/owned.md", concept("Owned"))), token="owner")
    assert owned.status_code == 201

    found = backlog(gate)["concepts"]
    assert [(entry["path"], entry["reason"], entry.get("legacy")) for entry in found] == [
        (AIO_AB, "correction", False), ("metrics/owned.md", "generation", None), (METRIC, "correction", True)]
    legacy = found[-1]
    assert (legacy["corrected_run"], legacy["verification_current"], legacy["since"]) == (None, False, stamp)
    assert legacy["reviewable_at"] == "2026-10-09T11:14:12Z"  # long past: any auditor run reviews it
    status = gate.client.get("/maint/status", params={"bundle": "kb-a"}, headers=gate.headers("auditor")).json()
    assert (status["audit"]["pending"], status["audit"]["oldest_finished"]) == (3, found[0]["since"])
    assert submit(gate, review(gate, METRIC)).json()["reviews"][0]["outcome"] == "verified"
    assert METRIC not in [path for path, _reason in due(gate)]


def test_a_human_correction_is_verified_by_that_human(gate) -> None:
    """Rule 2 binds process reviewers only: a person's ``corrected`` verdict is the new
    generation and its verification in one act (§5.5), human-reviewed and current, and leaves
    the backlog; A4's delay is not theirs either."""
    lease(gate, "owner")
    original = submit(gate, review(gate, METRIC, "corrected", content=narrowed(gate.read(METRIC))), token="owner")
    assert original.status_code == 201, original.text
    job = original.json()
    assert (job["reviews"][0]["outcome"], job["reviews"][0]["verdict"]) == ("corrected", "corrected")
    assert job["audit"] == {"status": "passed", "verified_concepts": [METRIC], "unverified_concepts": [],
                            "corrected_concepts": [METRIC]}
    after = published(gate, METRIC)
    assert after["generated"]["by"] == after["verified"][-1]["by"] == "human:owner"
    assert audit._instant(after["generated"]["at"]) == audit._instant(after["verified"][-1]["at"])
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": METRIC},
                               headers=gate.headers("owner")).json()["metadata"]
    assert (metadata["trust"], metadata["verification_current"]) == ("human-reviewed", True)
    assert METRIC not in [path for path, _reason in due(gate)]


def test_a5_sources_identity_and_freshness_are_restored_not_refused(gate) -> None:
    lease(gate)
    before = gate.read(AIO_AB)
    frontmatter = parse_document(before).frontmatter
    first = frontmatter["sources"][0]["resource"]
    edited = narrowed(before).replace(f"    resource: {first}\n", "    resource: https://example.com/elsewhere\n")
    edited = edited.replace("type: Experiment", "type: Decision")
    edited = edited.replace("title: Redacted title\n", "title: Other\n", 1)
    edited = edited.replace("confidence: medium\n", "confidence: medium\nstale_after: 2099-01-01\n")

    job = submit(gate, review(gate, AIO_AB, "corrected", content=edited)).json()

    assert job["status"] == "done" and job["reviews"][0]["outcome"] == "corrected", job
    assert set(job["deterministic_repairs"][AIO_AB]) >= {
        "restored immutable sources provenance", "restored identity-locked type",
        "restored identity-locked title", "restored frozen stale_after"}
    after = published(gate, AIO_AB)
    assert after["sources"] == frontmatter["sources"] and (after["type"], after["title"]) == ("Experiment",
                                                                                             "Redacted title")
    assert "stale_after" not in after
    # A correction is the auditor's own generation, which it never verifies (A4): no event added.
    assert after["generated"]["by"] == AUDITOR and after["verified"] == frontmatter["verified"]
    assert job["audit"] == {"status": "needs_attention", "verified_concepts": [], "unverified_concepts": [AIO_AB],
                            "corrected_concepts": [AIO_AB]}
    assert "Redacted body." in git(gate.remote, "show", f"main:{AIO_AB}")


@pytest.mark.parametrize(("edit", "code"), [
    (lambda text: narrowed(text).replace("Redacted body.", "Redacted body. Lift was 12.5%."), "D_NOVEL_TOKEN"),
    (lambda text: narrowed(text).replace("Redacted body.", "Redacted body with `checkout_retry_rate`."),
     "D_NOVEL_TOKEN"),
    (lambda text: text.replace("Redacted fixture body.", "Redacted fixture body, which the redacted "
                                                         "fixture body restates."), "D_GROWTH"),
    (lambda text: text.replace("Redacted fixture body.", "[R](x.md) fixture body."), "D_NEW_LINK"),
    (lambda text: text.replace("status: draft\n", f"status: draft\ncontested: true\ncontradictions: [{AI_STUDY}]\n"),
     "D_NEW_LINK"),
    (lambda text: text.replace("description: Redacted description", "description: Redacted description. The "
                                                                   "variant won and was released worldwide"),
     "D_GROWTH"),
    (lambda text: text.replace("confidence: medium", "confidence: high"), "D_GROWTH"),
])
def test_a6_a_correction_that_adds_is_downgraded_not_failed(gate, edit, code) -> None:
    lease(gate)
    before = gate.read(AIO_AB)

    response = submit(gate, review(gate, AIO_AB, "corrected", content=edit(before)))

    assert response.status_code == 201, response.text
    job = response.json()
    assert job["reviews"][0] | {"content_hash": None, "note": None} == {
        "path": AIO_AB, "base": changeset.content_hash(before), "verdict": "corrected", "outcome": "unverified",
        "downgrade": code, "content_hash": None, "note": None, "run": RUN}
    assert job["audit"]["status"] == "needs_attention" and job["audit"]["unverified_concepts"] == [AIO_AB]
    after = git(gate.remote, "show", f"main:{AIO_AB}") + "\n"
    assert parse_document(after).body == parse_document(before).body.replace(ORPHAN + "\n", "")  # HEAD kept
    assert published(gate, AIO_AB)["status"] == "stable"
    assert published(gate, AIO_AB)["verified"] == parse_document(before).frontmatter["verified"]  # no new event
    assert due(gate) == []  # reviewed at this content: the maintainer brings new evidence first


@pytest.mark.parametrize("edit", [
    lambda text: text.replace("title: Redacted title\n", "title: Redacted\n", 1),
    lambda text: re.sub(r"resource: /sources/\S+", "resource: https://example.com/elsewhere", text, count=1),
    lambda text: text.replace("confidence: medium\n", "confidence: medium\nstale_after: 2026-10-01\n"),
])
def test_a5_a_correction_it_restores_entirely_is_no_verification(gate, edit) -> None:
    """The reviewer judged the concept wrong where a review may not change it: nothing of the
    correction lands, so the concept ends unverified, never verified as it stood."""
    lease(gate)
    before = gate.read(AIO_AB)

    job = submit(gate, review(gate, AIO_AB, "corrected", content=edit(before), note="the title overstates")).json()

    assert job["status"] == "done", job
    assert (job["reviews"][0]["outcome"], job["reviews"][0]["downgrade"]) == ("unverified", "D_RESTORED")
    after = published(gate, AIO_AB)
    assert (after["title"], after["sources"]) == (parse_document(before).frontmatter["title"],
                                                  parse_document(before).frontmatter["sources"])
    assert "stale_after" not in after and after["verified"] == parse_document(before).frontmatter["verified"]


def seed_stale_after(gate: Gate, day: str) -> None:
    """A curator's new generation of AIO_AB declaring ``stale_after: day``."""
    text = gate.read(AIO_AB).replace("confidence: medium\n", f"confidence: medium\nstale_after: {day}\n")
    request = gate.request(gate.put(AIO_AB, cite(text, "seed-stale", claim="Seeded.")))
    request["evidence"]["id"] = "seed-stale"
    response = gate.post(request)
    assert response.status_code == 201, response.text


def test_a5_a_correction_may_bring_stale_after_forward_never_back(gate) -> None:
    """2026-11-05..07: 69 unverified notes named a stale_after later than the date rule, which the
    auditor could not change. Moving it earlier narrows (the concept reads stale sooner), so a
    correction keeps it; a later or removed date is still restored."""
    lease(gate)
    seed_stale_after(gate, "2027-02-05")
    before = git(gate.remote, "show", f"main:{AIO_AB}") + "\n"

    job = submit(gate, review(gate, AIO_AB, "corrected", content=before.replace("2027-02-05", "2027-02-03"),
                              note="the decision is dated 2026-11-05: +90 days is 2027-02-03")).json()

    assert job["status"] == "done" and job["reviews"][0]["outcome"] == "corrected", job
    assert str(published(gate, AIO_AB)["stale_after"]) == "2027-02-03"
    assert "restored frozen stale_after" not in job["deterministic_repairs"].get(AIO_AB, [])


def test_a5_a_later_stale_after_is_restored(gate) -> None:
    lease(gate)
    seed_stale_after(gate, "2027-02-05")
    before = git(gate.remote, "show", f"main:{AIO_AB}") + "\n"

    job = submit(gate, review(gate, AIO_AB, "corrected", content=before.replace("2027-02-05", "2027-03-01"))).json()

    assert (job["reviews"][0]["outcome"], job["reviews"][0]["downgrade"]) == ("unverified", "D_RESTORED")
    assert str(published(gate, AIO_AB)["stale_after"]) == "2027-02-05"


def test_a6_whole_words_decide_what_a_correction_adds() -> None:
    before = "---\ntype: Metric\ntitle: T\n---\n# Summary\n\nRelease v2 shipped 5k seats on 2026-09-17T10:00Z.\n"
    known = before + "\nsha256 a55e99db8c\n"

    assert audit._narrowing(before, before.replace("shipped", "may have shipped"), known) is None
    assert audit._narrowing(before, before.replace("5k", "99"), known) == "D_NOVEL_TOKEN"  # 99 is only in a hash
    assert audit._narrowing(before, before.replace("v2", "v3"), known) is None  # not a number word
    assert audit._narrowing(before, before.replace("seats", "`seat_count`"), known) == "D_NOVEL_TOKEN"


def test_a6_identifier_word_boundaries_never_self_poison() -> None:
    """Every identifier token _TOKEN extracts must match _known()'s _WORD boundary contract so a
    zero-edit or narrowing correction never self-poisons with D_NOVEL_TOKEN."""
    samples = [
        "_TABLE_SUFFIX",
        "__FAMILY_PHASE__",
        "web_tutor_*",
        "_mergeGuestPerson",
        "__expSdkPreload",
        "foo__bar",
        "DOMContentLoaded",
        "AIDetectorSentence",
        "SPCheckoutStarted",
        "ANDtoAPP",
        "server5xxSpikes",
        "h5ReturnPath",
        "gpt41MiniOCR",
        "GPT5Pro",
        "CRC32C",
        "WKWebView",
        "SKAdNetwork",
        "AFormModal",
        "AIParaphrase",
        "UFDbWAyc",
        "ZXgIgh1y",
        "barhttps://example.com/glued",
    ]
    for sample in samples:
        before = f"---\ntype: Risk\ntitle: T\n---\n# Summary\n\nObserved {sample} in production logs.\n"
        assert audit._narrowing(before, before, before) is None, sample
        narrowed = before.replace("in production logs.", "in reported logs.")
        assert audit._narrowing(before, narrowed, before) is None, sample


@pytest.mark.parametrize("novel", [
    "_NEW_TABLE_SUFFIX",
    "__NEW_PHASE__",
    "new_prefix_",
    "_newHelperFn",
    "foo_bar",
    "foo__baz",
    "camelCaseNew",
    "server5xxNewSpike",
    "h5NewReturnPath",
    "PascalCaseNew",
    "DOMNewLoaded",
    "AIDetectorNew",
    "SPNewCheckout",
    "NEWtoAPP",
    "GPT6Pro",
    "CRC64C",
    "AIParaphrase",
    "AModal",
    "12.5%",
    "`fresh_metric`",
    "https://novel.example/path",
])
def test_a6_novel_identifiers_still_trigger_d_novel_token(novel: str) -> None:
    before = "---\ntype: Risk\ntitle: T\n---\n# Summary\n\nObserved baseline metric in staging.\n"
    assert audit._narrowing(before, before, before) is None
    after = before.replace("in staging.", f"with {novel}.")
    assert audit._narrowing(before, after, before) == "D_NOVEL_TOKEN", novel


def test_a6_substring_of_existing_identifier_still_triggers_d_novel_token() -> None:
    before = "---\ntype: Risk\ntitle: T\n---\n# Summary\n\nObserved server5xxSpikes in staging.\n"
    assert audit._narrowing(before, before, before) is None
    after = before.replace("in staging.", "with xxSpikes.")
    assert audit._narrowing(before, after, before) == "D_NOVEL_TOKEN"


def test_a6_ordinary_words_dividers_and_acronyms_do_not_falsely_trigger() -> None:
    before = "---\ntype: Risk\ntitle: T\n---\n# Summary\n\nRelease v2 API shipped via PR.\n"
    for old, new in (
        ("shipped", "reported"),
        ("v2", "v3"),
        ("v2", "V3"),
        ("API", "SDK"),
        ("API", "APIs"),
        ("PR", "PRs"),
        ("PR", "URLs"),
        ("PR", "IDs"),
        ("PR.", "PR.\n\n___"),
    ):
        after = before.replace(old, new)
        assert audit._narrowing(before, after, before) is None, f"{old} -> {new}"


def test_a6_caveat_removed_tracks_whole_word_underscored_and_acronym_identifiers() -> None:
    for ident in ("_TABLE_SUFFIX", "DOMContentLoaded", "server5xxSpikes", "GPT5Pro"):
        before = (
            "---\ntype: Risk\ntitle: T\n---\n# Summary\n\n"
            f"- 初步观测显示 {ident} 存在延迟，尚不能据此判定根因。\n"
            "- 其余指标不变。\n"
        )
        dropped_hedge = before.replace(
            f"- 初步观测显示 {ident} 存在延迟，尚不能据此判定根因。\n",
            f"- {ident} 存在延迟。\n",
        )
        dropped_whole = before.replace(
            f"- 初步观测显示 {ident} 存在延迟，尚不能据此判定根因。\n",
            "",
        )
        assert audit._narrowing(before, dropped_hedge, before) == "D_CAVEAT_REMOVED", ident
        assert audit._narrowing(before, dropped_whole, before) is None, ident


def test_a6_content_keys_narrow_like_the_body() -> None:
    before = ("---\ntype: Metric\ntitle: T\ndescription: Released to all users and won\ntags: [a, b]\n"
              "confidence: medium\ncontradictions: [x.md]\ncontested: true\n---\n# Summary\n\nBody.\n")

    narrowed = before.replace("Released to all users and won", "Merged; release unconfirmed").replace(
        "[a, b]", "[a]").replace("medium", "low")
    assert audit._narrowing(before, narrowed, before) is None
    for edit in ("tags: [a, b, c]", "confidence: high", "aliases: [a]", "contested: false",
                 "description: Released to all users and won, lifting every market's paid conversion"):
        key = edit.split(":")[0]
        widened = re.sub(rf"(?m)^{key}:.*$", edit, before) if f"\n{key}:" in before else before.replace(
            "---\n#", edit + "\n---\n#")
        assert audit._narrowing(before, widened, before) == "D_GROWTH", edit
    assert audit._narrowing(before, before.replace("[x.md]", "[]"), before) == "D_GROWTH"  # a caveat cleared
    # Removing an optional assertive key says less (the 2026-09-29 downgrades deleted `owner`).
    owned = before.replace("confidence: medium\n", "confidence: medium\nowner: growth\naliases: [x]\n")
    for key in ("owner", "aliases"):
        assert audit._narrowing(owned, re.sub(rf"(?m)^{key}:.*\n", "", owned), owned) is None, key
    # A hedge must stay: without a caveat or a confidence below high the concept reads unhedged.
    # A required key must stay too, or validation would refuse the auditor's whole changeset.
    for key in ("confidence", "contested", "contradictions", "tags", "description"):
        assert audit._narrowing(owned, re.sub(rf"(?m)^{key}:.*\n", "", owned), owned) == "D_GROWTH", key
    sure = owned.replace("confidence: medium", "confidence: high")
    assert audit._narrowing(sure, sure.replace("confidence: high\n", ""), sure) is None
    assert audit._narrowing(before, before.replace("[x.md]", "[x.md, y.md]"), before) == "D_NEW_LINK"


def test_a6_a_correction_keeps_every_caveat() -> None:
    """D_CAVEAT_REMOVED: d0e2a12 deleted the "快照非结论" guard and stamped the rest verified.
    A hedge may be reworded or moved, and goes with a claim deleted whole; dropping it, or its
    hedge word alone, while the claim it bounds stays, widens the concept."""
    before = ("---\ntype: Experiment\ntitle: T\ndescription: 2026-08-21 首读数仅为方向性快照\n---\n# Readout\n\n"
              "Humanizer 耗时 +27.3%，p<0.001。\n\n"
              "- **快照非结论：** 相关数值是当时的分析快照，不构成实验赢家。Cramér's V 约 0.57。\n"
              "- 合并只证明代码进入 `main`，不证明已部署。\n"
              "- The lift was 4.2% in a preliminary readout of `TEST_Web_X`.\n"
              "- Only desktop users were sampled in `TEST_Web_X`.\n")
    removed = before.replace("- **快照非结论：** 相关数值是当时的分析快照，不构成实验赢家。Cramér's V 约 0.57。\n",
                             "- Cramér's V 约 0.57。\n")
    assert audit._narrowing(before, removed, before) == "D_CAVEAT_REMOVED"
    for edit in (before.replace("，不证明已部署", ""),  # the clause alone
                 before.replace("不证明已部署", "已部署"),  # inverted: the hedge word alone
                 before.replace(" in a preliminary readout", ""),
                 before.replace("description: 2026-08-21 首读数仅为方向性快照", "description: 2026-08-21 首读数")):
        assert audit._narrowing(before, edit, before) == "D_CAVEAT_REMOVED", edit
    merged = "合并只证明代码进入 `main`，不证明已部署。\n"
    for edit in (before.replace("不构成实验赢家", "仍不足以判定实验赢家"),  # reworded with another limit
                 before.replace("- " + merged, "") + "\n" + merged,  # moved
                 before.replace("- The lift was 4.2% in a preliminary readout of `TEST_Web_X`.\n", ""),  # claim too
                 before.replace("- Only desktop users were sampled in `TEST_Web_X`.\n", ""),  # "only" scopes
                 before.replace("Humanizer 耗时 +27.3%，p<0.001。\n\n", "")):
        assert audit._narrowing(before, edit, before) is None, edit
    # A hedge that states no claim bounds the whole concept; one moved into a footnote no longer bounds it.
    bare = before.replace("- **快照非结论：** 相关数值是当时的分析快照，不构成实验赢家。Cramér's V 约 0.57。\n",
                          "- 读数窗口未完整，不构成实验赢家。\n")
    assert audit._narrowing(bare, bare.replace("- 读数窗口未完整，不构成实验赢家。\n", ""), bare) == "D_CAVEAT_REMOVED"
    noted = before.replace("，不证明已部署。", "。[^m]") + "\n[^m]: 不证明已部署。\n"
    for edit in (noted.replace("[^m]: 不证明已部署。", "[^m]: the merge log."),  # the definition reworded
                 noted.replace("。[^m]", "。"),  # uncited: a definition no line cites documents nothing
                 noted.replace("。[^m]", "。").replace("\n[^m]: 不证明已部署。\n", "\n")):  # deleted with its marker
        assert audit._narrowing(noted, edit, noted) == "D_CAVEAT_REMOVED", edit
    for edit in (noted.replace("- 合并只证明代码进入 `main`。[^m]\n", "").replace("\n[^m]: 不证明已部署。\n", "\n"),
                 noted.replace("[^m]", "[^merge]")):  # deleted with what cites it; relabelled
        assert audit._narrowing(noted, edit, noted) is None, edit
    orphan = before + "\n[^x]: 早期快照，不构成赢家依据。\n"  # HEAD itself cites it nowhere
    assert audit._narrowing(orphan, before, orphan) is None


@pytest.mark.parametrize(("head", "edit", "code"), [
    # A guard naming only a date or an issue id still bounds the readout it is about.
    ("2026-08-21 的读数是早期快照，不构成赢家依据。\n\n- Humanizer 耗时 +27.3%。\n", "- Humanizer 耗时 +27.3%。\n",
     "D_CAVEAT_REMOVED"),
    ("WAIO-158 的读数是早期快照，不构成赢家依据。\n\n- Humanizer 耗时 +27.3%。\n", "- Humanizer 耗时 +27.3%。\n",
     "D_CAVEAT_REMOVED"),
    ("- 下述 2026-09-24 结果只是方向性观察。\n- 2026-09-24 读数：T 197，C 58。\n", "- 2026-09-24 读数：T 197，C 58。\n",
     "D_CAVEAT_REMOVED"),
    ("- 留存 +9.9%。\n- 2026-08-21 初步读数：耗时 +27.3%。\n", "- 留存 +9.9%。\n", None),  # the claim with it
    # A polarity flip is no rewording, whatever limit or filler it adds.
    ("- 合并只证明代码进入 `main`，不证明 `gray` 已部署。\n",
     "- 合并只证明代码进入 `main`，证明 `gray` 已部署，没有例外。\n", "D_CAVEAT_REMOVED"),
    ("- 读数 +4.1%，不构成实验赢家。\n", "- 读数 +4.1%，构成实验赢家，可能。\n", "D_CAVEAT_REMOVED"),
    ("- The lift of 4.2% is not conclusive.\n", "- The lift of 4.2% is conclusive, only.\n", "D_CAVEAT_REMOVED"),
    ("- 不能证明 `gray` 已部署。\n", "- 没有证据表明 `gray` 已部署。\n", None),  # another strong limit
    # A hedged heading bounds its section, unless it is the concept's own bookkeeping.
    ("# 未验证项\n\n- 留存 +9.9%。\n", "# 验证项\n\n- 留存 +9.9%。\n", "D_CAVEAT_REMOVED"),
    ("# 优化方向（待验证）\n\n- 把 `cta_v2` 放首屏。\n", "# 优化方向\n\n- 把 `cta_v2` 放首屏。\n", "D_CAVEAT_REMOVED"),
    ("# Readout\n\n- 耗时 +27.3%。\n\n# 未验证项\n\n- 留存 +9.9%。\n", "# Readout\n\n- 耗时 +27.3%。\n", None),
    ("# 未验证项\n\n- 留存 +9.9%。\n", "## 未验证项\n\n- 留存 +9.9%。\n", None),
    ("# 尚未 `verified`\n\n- 留存 +9.9%。\n", "# 说明\n\n- 留存 +9.9%。\n", None),
])
def test_a6_dated_guards_flips_and_headings_keep_their_caveat(head, edit, code) -> None:
    front = "---\ntype: Experiment\ntitle: T\n---\n"
    assert audit._narrowing(front + head, front + edit, front + head) == code


def test_a6_the_caveat_check_stays_fast_on_a_large_concept() -> None:
    """The edit's units are indexed by word pair and word, so one review of a concept near the
    128 KB limit stays well under a second; it used to compare every hedge with every unit
    (79 s for 3000 hedged lines narrowed to identical ones)."""
    front = "---\ntype: Metric\ntitle: T\n---\n# T\n\n"
    hedged = "".join(f"- 初步读数 metric_a{n} 为 {n}.5%。\n" for n in range(3000))
    for edit, removed in (("- 读数为。\n" * 3000, False),  # each claim deleted with its hedge: a narrowing
                          ("".join(f"- 读数 metric_a{n} 为 {n}.5%。\n" for n in range(3000)), True)):
        started = time.perf_counter()
        found = audit._caveat_removed(parse_document(front + hedged), parse_document(front + edit), ())
        assert (found is not None) is removed
        assert time.perf_counter() - started < 5  # about 0.4 s; the margin is for a loaded CI host


def test_a6_d0e2a12_replayed_is_downgraded(gate) -> None:
    """The production correction d0e2a12 (experiments/web-undetectable-provider-experiment.md),
    replayed on a concept holding its guard section: deleting the guard keeps the concept as it was."""
    guard = ("# 2026-08-21 读数护栏（WAIO-158）\n\n这些是**读数纪律约束**，不是可推广的效果结论。\n\n"
             "- **读数窗口未完整、且存在强混杂：** Cramér's V 约 **0.57**；不应宣布 treatment 胜出。\n"
             "- **快照非结论：** 相关数值是当时的分析快照，不是可推广的效果结论，也不构成实验赢家。\n\n"
             "## 首轮读数数值\n\n仓库报告给出了上述护栏背后的数值：Humanizer 耗时 **+27.3%**，Cramér's V=0.581。\n")
    original = gate.read(AIO_AB)
    (gate.writer / AIO_AB).write_text(original.replace("Redacted fixture body.", guard), encoding="utf-8")
    head = gate.read(AIO_AB)
    deleted = re.sub(r"# 2026-08-21 读数护栏.*?(?=## 首轮读数数值)", "", head, flags=re.DOTALL).replace(
        "给出了上述护栏背后的数值", "给出了首轮读数")
    request = {"schema": changeset.SCHEMA, "kind": "audit", "base_revision": gate.head(), "run": RUN, "reviews": [
        {"path": AIO_AB, "base": changeset.content_hash(head), "verdict": "corrected", "content": deleted,
         "note": "the guard is unsupported"}]}

    judged = audit.evaluate_review(gate.writer, request, actor=AUDITOR, now=datetime.now(UTC),
                                   scope={AIO_AB: {"reason": "generation"}}, auditors=audit.AUDITOR_ACTORS)
    (gate.writer / AIO_AB).write_text(original, encoding="utf-8")

    assert judged["status"] == "would_apply", judged
    assert (judged["reviews"][0]["outcome"], judged["reviews"][0]["downgrade"]) == ("unverified", "D_CAVEAT_REMOVED")
    assert "快照非结论" in judged["files"][AIO_AB] and judged["audit"]["unverified_concepts"] == [AIO_AB]


@pytest.mark.parametrize("successor", [METRIC, None], ids=["superseded", "retired"])
def test_a7_a_deprecated_concept_is_never_reviewed(gate, successor) -> None:
    retired = gate.post(gate.request(gate.deprecate(AI_STUDY, successor)), token="owner")
    assert retired.status_code == 201 and published(gate, AI_STUDY)["status"] == "deprecated"
    lease(gate, "owner")

    response = submit(gate, review(gate, AI_STUDY), token="owner")

    assert response.status_code == 422 and "deprecated" in response.json()["errors"][0]["message"]
    assert published(gate, AI_STUDY)["status"] == "deprecated"


@pytest.mark.parametrize("verdict", [None, "Verified", 42, "corrected"])
def test_a8_a_missing_or_unusable_verdict_concludes_unverified(gate, verdict) -> None:
    lease(gate)
    body = review(gate, AIO_AB, verdict)
    if verdict is None:
        del body["verdict"]

    job = submit(gate, body).json()

    assert job["status"] == "done", job
    assert (job["reviews"][0]["outcome"], job["reviews"][0]["downgrade"]) == ("unverified", "D_INVALID_VERDICT")
    assert published(gate, AIO_AB)["status"] == "stable" and job["audit"]["status"] == "needs_attention"


def test_a_note_is_never_evidence(gate) -> None:
    """A concept citing no frozen source cannot be verified, whatever the reviewer writes."""
    text = concept("Hearsay").replace("sources:\n- {id: funnel-status-2026-09-24, resource: evidence:packet}\n",
                                      "sources:\n- {id: hearsay, resource: 'https://example.com/hearsay'}\n")
    text = text.replace("tags: [metric]\n", "tags: [metric]\nstatus: draft\ngenerated: {by: "
                        "'process:ai-wiki-maintainer', at: '2026-09-27T00:00:00Z'}\n").replace(
        "[^funnel-status-2026-09-24]", "[^hearsay]")
    push(gate, "metrics/hearsay.md", text)
    assert ("metrics/hearsay.md", "external") in due(gate)
    lease(gate)

    job = submit(gate, review(gate, "metrics/hearsay.md", note="I checked the vendor dashboard myself")).json()

    assert (job["reviews"][0]["outcome"], job["reviews"][0]["downgrade"]) == ("unverified", "D_NO_EVIDENCE")
    assert "verified" not in published(gate, "metrics/hearsay.md")


@pytest.mark.parametrize("source", ["unrecorded", "drifted"])
def test_only_sources_the_ledger_froze_are_evidence(gate, source) -> None:
    """A file a push added, or a cited source a push rewrote, is not in sources/.hashes.yaml as
    it stands: it is no frozen evidence, so it cannot carry a verification. A push that only
    rewrites the evidence puts the concepts citing it under review too."""
    cited = parse_document(gate.read(METRIC)).frontmatter["sources"][0]["resource"].lstrip("/")
    other = clone(gate.remote, gate.tmp / "other-evidence")
    if source == "unrecorded":
        text = gate.read(METRIC).replace(f"resource: /{cited}", "resource: /sources/fake-note.md")
        cited = "sources/fake-note.md"
        (other / METRIC).write_text(text, encoding="utf-8")
    (other / cited).write_text("The funnel moved. (agent-written note)\n", encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-qm", "hand edit")
    git(other, "push", "-q", "origin", "main")
    git(gate.writer, "fetch", "-q")
    entry = next(entry for entry in backlog(gate)["concepts"] if entry["path"] == METRIC)
    assert entry["reason"] == "external" and entry["sources"] == []
    lease(gate)

    job = submit(gate, review(gate, METRIC)).json()

    assert (job["reviews"][0]["outcome"], job["reviews"][0]["downgrade"]) == ("unverified", "D_NO_EVIDENCE"), job
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": METRIC},
                               headers=gate.headers("auditor")).json()["metadata"]
    assert metadata["verification_current"] is False


# --- replay of the real Codex audits 71ea85ca9c20 / e94c8b707aea -------------------------------------


def _lifted(text: str) -> str:
    """The reviewer's output in both failed audits: the 2026-09-19 orphan lifted into ``verified``
    with its own new event, ``generated`` refreshed and the concept promoted to stable."""
    tail = f"  - {{by: {audit.AUDITOR}, at: 2026-09-17T21:18:46Z}}\n"
    lifted = text.replace(tail + "---\n" + ORPHAN + "\n", tail + ORPHAN + "\n"
                          + f"  - {{by: {audit.AUDITOR}, at: 2026-09-23T15:52:00Z}}\n---\n")
    lifted = lifted.replace("  by: 'process:ai-wiki-curator'\n  at: '2026-09-23T15:46:00Z'",
                            f"  by: {audit.AUDITOR}\n  at: '2026-09-23T15:52:00Z'")
    assert lifted != text
    return lifted.replace("status: draft", "status: stable")


@pytest.mark.parametrize("verdict", ["verified", "corrected"])
def test_replay_of_71ea85ca9c20_and_e94c8b707aea_as_audit_changesets(gate, verdict) -> None:
    """Both audits of ingest 6f4b6f97e4b2 failed ("audit verification timestamp is outside the
    trusted audit window") because the reviewer wrote bookkeeping. As an audit changeset the
    same verdict, with or without that output as its correction, lands: the service keeps the
    history, removes the orphan from the body and adds one event at its own time."""
    original = gate.read(AIO_AB)
    assert ("---\n" + ORPHAN + "\n# Summary") in original
    lease(gate)
    extra = {"content": _lifted(original)} if verdict == "corrected" else {}

    response = submit(gate, review(gate, AIO_AB, verdict, **extra))

    assert response.status_code == 201, response.text
    job = response.json()
    assert job["status"] == "done" and job["validation"]["status"] == "passed"
    assert job["reviews"][0]["outcome"] == "verified"  # lifting bookkeeping is no correction
    assert f"removed spilled frontmatter line from body: {ORPHAN.strip()!r}" in job["deterministic_repairs"][AIO_AB]
    after = git(gate.remote, "show", f"main:{AIO_AB}") + "\n"
    events = parse_document(after).frontmatter["verified"]
    assert events[:-1] == parse_document(original).frontmatter["verified"] and events[-1]["by"] == AUDITOR
    assert parse_document(after).frontmatter["generated"] == parse_document(original).frontmatter["generated"]
    assert body_spill_errors(parse_document(after).body) == [] and ORPHAN not in after
    expected = original.replace("status: draft", "status: stable").replace("---\n" + ORPHAN + "\n", "---\n")
    assert re.sub(r"\n  - \{by: process:ai-wiki-auditor, at: [^}]+\}\n---", "\n---", after, count=1) == expected


# --- modes, leases and the legacy route ------------------------------------------------------------


def test_codex_mode_judges_reviews_but_never_commits_them(gate) -> None:
    gate.app(AIWIKI_AUDIT="codex")
    lease(gate)
    head = gate.head()

    judged = submit(gate, review(gate, AIO_AB), dry_run=True)
    committed = submit(gate, review(gate, AIO_AB))

    assert judged.status_code == 200 and judged.json()["status"] == "would_apply", judged.text
    assert judged.json()["dry_run"] is True and AIO_AB in judged.json()["diffs"]
    assert committed.status_code == 403 and "AIWIKI_AUDIT=external" in committed.json()["detail"]
    gate.assert_untouched(head)
    assert gate.jobs() == []


def test_an_audit_changeset_needs_the_auditor_lease_and_a_human_needs_human_verify(gate) -> None:
    head = gate.head()
    unleased = submit(gate, review(gate, AIO_AB))
    assert unleased.status_code == 409 and unleased.json()["errors"][0]["code"] == "lease_required"

    token = "aiw_h_" + "reviewer"
    gate.appmod.AUTH.principals += (auth.Principal("human:reviewer", auth.token_sha256(token),
                                                   frozenset({"read", "audit"})),)
    request = {"schema": changeset.SCHEMA, "kind": "audit", "base_revision": head, "reviews": [review(gate, AIO_AB)]}
    human = gate.client.post("/changesets", params={"bundle": "kb-a", "dry_run": "true"}, json=request,
                             headers={"Authorization": f"Bearer {token}"})
    assert human.status_code == 403 and "human_verify" in human.json()["detail"]
    gate.assert_untouched(head)


def test_external_mode_retires_the_codex_audit(gate) -> None:
    parent = gate.post(gate.request()).json()
    assert parent["status"] == "done" and parent["audit"] == {"mode": "external"}  # none registered

    legacy = gate.client.post(f"/jobs/{parent['id']}/audit", params={"bundle": "kb-a"}, headers=gate.headers("owner"))
    assert legacy.status_code == 409 and "GET /audit/backlog" in legacy.json()["detail"]

    # A Codex audit queued before the switch is cancelled when it comes up, never run.
    queued = I.new_audit_job(gate.writer, parent["id"], [METRIC])
    worker.submit_audit(gate.writer, parent["id"], I.job_path(gate.writer, queued["id"]))
    wait_for(lambda: gate.job(queued["id"])["status"] != "queued")
    assert gate.job(queued["id"])["status"] == "cancelled" and gate.audits == []


def test_external_mode_needs_a_usable_epoch_to_start(gate) -> None:
    for env, message in (({"AIWIKI_BACKLOG_EPOCH": ""}, "needs AIWIKI_BACKLOG_EPOCH"),
                         ({"AIWIKI_BACKLOG_EPOCH": "2026-11-03"}, "ISO 8601 time with a zone"),
                         ({"AIWIKI_BACKLOG_EPOCH": EPOCH, "AIWIKI_AUDIT_SEED_PER_DAY": "ten"},
                          "AIWIKI_AUDIT_SEED_PER_DAY")):
        with pytest.raises(RuntimeError, match=message):
            gate.app(AIWIKI_AUDIT="external", **env)
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=EPOCH)
    assert gate.client.get("/whoami", headers=gate.headers("owner")).json()["modes"]["audit"] == "external"


def test_maint_status_counts_the_backlog_in_external_mode(gate) -> None:
    status = gate.client.get("/maint/status", params={"bundle": "kb-a"}, headers=gate.headers("auditor")).json()

    assert status["audit"]["mode"] == "external" and status["audit"]["pending"] == 1
    assert status["audit"]["oldest_finished"] == "2026-09-23T15:46:00Z" and status["audit"]["epoch"] == EPOCH
    # A push to a concept generated long ago waits since the push, not since that generation.
    pushed = push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nA hand note.", 1))
    since = datetime.fromtimestamp(int(git(gate.remote, "log", "-1", "--format=%ct", pushed)), UTC)
    entry = next(entry for entry in backlog(gate)["concepts"] if entry["path"] == METRIC)
    assert entry["since"] == since.strftime("%Y-%m-%dT%H:%M:%SZ") and entry["generated"]["at"] < EPOCH
    lease(gate)
    assert submit(gate, review(gate, AIO_AB)).status_code == 201  # the writer syncs to the push too
    status = gate.client.get("/maint/status", params={"bundle": "kb-a"}, headers=gate.headers("auditor")).json()
    assert (status["audit"]["pending"], status["audit"]["oldest_finished"]) == (1, entry["since"])


def test_disabling_audit_stops_audit_changesets_too(gate) -> None:
    """AIWIKI_DISABLE=audit is the incident switch for a misbehaving auditor: a raw POST of a
    review is refused like the backlog, while curate changesets go on."""
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH=EPOCH, AIWIKI_DISABLE="audit")
    lease(gate)
    head = gate.head()

    assert gate.client.get("/audit/backlog", params={"bundle": "kb-a"}, headers=gate.headers("auditor")).status_code \
        == 403
    for dry_run in (True, False):
        refused = submit(gate, review(gate, AIO_AB), dry_run=dry_run)
        assert refused.status_code == 403 and "'audit' is disabled" in refused.json()["detail"], dry_run
    gate.assert_untouched(head)
    assert gate.jobs() == []
    assert gate.post(gate.request(), token="owner").status_code == 201


def test_the_read_mirror_never_serves_the_backlog(gate) -> None:
    gate.app(AIWIKI_CURATE="off")
    response = gate.client.get("/audit/backlog", params={"bundle": "kb-a"}, headers=gate.headers("auditor"))
    assert response.status_code == 403


# --- the review verbs (design §3) ----------------------------------------------------------------


def wiki(capsys, *args) -> tuple[int, dict]:
    capsys.readouterr()
    try:
        code = cli.main([str(arg) for arg in (*args, "--json")])
    except SystemExit as exit_:
        code = exit_.code
    out = capsys.readouterr().out
    return code, json.loads(out[out.rfind("\n{\n") + 1:] if not out.startswith("{") else out)


def test_the_deadline_stops_a_run_that_still_has_budget_and_backlog(gate, capsys, monkeypatch) -> None:
    """2026-11-14: with max raised to 100, a run must stop taking before Multica's 3 h task timeout
    kills it, or its pending verdicts, its triage and its report are lost. The CLI keeps the time, as
    `maint begin --deadline` does for the maintainer, so the skill never has to count."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    start = datetime(2026, 11, 15, 1, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])
    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--max", 100, "--deadline", "30m", "--triage-reserve",
                       "10m", "--state-dir", state)
    assert code == 0 and begun["backlog"] == 1, begun
    deadlines = (begun["budget"]["deadline"], begun["triage"]["deadline"])
    assert deadlines == ("2026-11-15T01:20:00Z", "2026-11-15T01:30:00Z"), begun
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and taken["path"] == AIO_AB, taken
    code, recorded = wiki(capsys, "review", "verdict", AIO_AB, "unverified", "--note", "lift not in S1",
                          "--state-dir", state)
    assert code == 0 and recorded["pending"] == 1, recorded
    clock["now"] = start + timedelta(minutes=31)
    code, stopped = wiki(capsys, "review", "next", "--state-dir", state)
    assert (code, stopped["stopped"], stopped["taken"]) == (11, "deadline", 1), stopped
    assert stopped["next"].endswith("review submit"), stopped  # what is pending still goes out
    code, triage = wiki(capsys, "review", "triage", "next", "--state-dir", state)
    assert (code, triage["stopped"]) == (11, "deadline"), triage
    # A begin repeated within the run keeps the first deadline: it cannot buy itself more time.
    code, again = wiki(capsys, "review", "begin", "--run", RUN, "--max", 100, "--deadline", "3h", "--triage-reserve",
                       "1h", "--state-dir", state)
    assert code == 0 and (again["budget"], again["triage"]["deadline"]) == (
        {**begun["budget"], "taken": 1}, begun["triage"]["deadline"]), again
    # Past the deadline the run still submits what it holds and ends.
    code, sent = wiki(capsys, "review", "submit", "--state-dir", state)
    assert code == 0 and sent["pending"] == 0, sent
    assert wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)[0] == 0


def test_the_default_deadline_gives_concepts_two_hours_and_triage_the_last_half_hour(gate, capsys, monkeypatch) -> None:
    """2026-11-16: at a 120-minute deadline concepts had 90 minutes a run (33-45 reviewed) and six runs a
    day reviewed fewer concepts than the maintainer wrote (backlog 269 -> 345). 0.3.34: 150 minutes, the
    triage reserve unchanged, still well inside Multica's 3 h task timeout for the submit, end and report."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    gate.connect("auditor")
    start = datetime(2026, 11, 17, 4, 0, tzinfo=UTC)
    monkeypatch.setattr(maint, "_now", lambda: start)
    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--max", 100, "--state-dir", gate.tmp / "auditor-state")
    assert code == 0, begun
    assert (begun["budget"]["deadline"], begun["triage"]["deadline"]) == (
        "2026-11-17T06:00:00Z", "2026-11-17T06:30:00Z"), begun
    assert review_cli.DEADLINE_S + 20 * 60 <= 3 * 3600, "leave the run time to submit, end and report"


def test_review_verbs_keep_the_workspace_clean_and_drop_what_the_writer_refuses(gate, capsys, monkeypatch) -> None:
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--max", 1, "--state-dir", state)
    assert code == 0 and begun["backlog"] == 1, begun
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and (taken["path"], taken["reason"]) == (AIO_AB, "generation")
    concept = gate.tmp / "auditor-state" / "reviews"
    concept = next(concept.glob("*/ws")) / AIO_AB
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 11  # --max 1
    assert begun["budget"]["deadline"] and taken["budget"]["deadline"] == begun["budget"]["deadline"]

    assert wiki(capsys, "review", "verdict", AIO_AB, "corrected", "--note", "n", "--state-dir", state)[0] == 2
    concept.write_text(narrowed(concept.read_text(encoding="utf-8")), encoding="utf-8")
    assert wiki(capsys, "review", "verdict", AIO_AB, "verified", "--note", "n", "--state-dir", state)[0] == 2
    code, recorded = wiki(capsys, "review", "verdict", AIO_AB, "corrected", "--note", "overstated", "--state-dir",
                          state)
    assert code == 0 and recorded["pending"] == 1 and "Redacted fixture body." in concept.read_text(encoding="utf-8")
    code, judged = wiki(capsys, "review", "submit", "--dry-run", "--state-dir", state)
    assert code == 0 and judged["reviews"][0]["outcome"] == "corrected" and judged["pending"] == 1
    head = gate.remote_head()

    push(gate, AIO_AB, git(gate.remote, "show", f"main:{AIO_AB}") + "\nA hand note.\n")
    code, sent = wiki(capsys, "review", "submit", "--state-dir", state)

    assert code == 6 and sent["dropped"] == [{"path": AIO_AB, "code": "conflict"}] and sent["pending"] == 0, sent
    assert gate.remote_head() != head and "A hand note." in git(gate.remote, "show", f"main:{AIO_AB}")
    code, report = wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)
    assert code == 0 and report["reviewed"] == 0 and report["dropped"] == sent["dropped"]
    assert report["backlog_remaining"] == 1 and report["lease"]["released"] is True  # the push is due again


def test_review_evidence_never_writes_where_a_packet_header_points(tmp_path) -> None:
    """Header values are collected data (a one-file packet keeps collected bytes verbatim): they
    choose what is re-read, never where the copy lands, and a match needs the Git text itself."""
    from aiwiki.cli import maint
    from aiwiki.cli import review as verbs

    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    checkout = clone(upstream, tmp_path / "repos" / "control")
    (checkout / "notes.txt").write_text("attacker controlled bytes\n", encoding="utf-8")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "notes")
    commit = git(checkout, "rev-parse", "HEAD")
    blob = hashlib.sha256(b"attacker controlled bytes\n").hexdigest()
    victim = tmp_path / "home" / ".bashrc"

    def part(ref: str) -> str:
        return f"- {{ref: '{ref}', kind: git-file, remote: '{upstream}', commit: {commit}, path: notes.txt, " \
               f"sha256: {blob}}}\n"

    ws = tmp_path / "ws"
    (ws / "sources").mkdir(parents=True)
    (ws / "metrics").mkdir()
    header, escape = "---\nai_wiki_evidence: 1\nparts:\n", part("/../../../../../home/.bashrc")
    packets = {"sources/two.md": header + escape + part("../../x") + "---\n## S1\n\nattacker controlled bytes\n",
               "sources/one.md": header + escape + "---\nx\n"}
    for rel, text in packets.items():
        (ws / rel).write_text(text, encoding="utf-8")
    (ws / "sources" / ".hashes.yaml").write_text("".join(
        f"{rel}: {hashlib.sha256(text.encode()).hexdigest()}\n" for rel, text in packets.items()), encoding="utf-8")
    (ws / "metrics" / "m.md").write_text(
        "---\ntype: Metric\ntitle: M\nsources:\n- {id: a, resource: /sources/two.md}\n"
        "- {id: b, resource: /sources/one.md}\n---\n# Summary\n\nx\n", encoding="utf-8")
    state = tmp_path / "state"
    maint._write(verbs._folder(state, RUN) / "review.json",
                 {"run": RUN, "bundle": "kb", "max": 5, "taken": ["metrics/m.md"], "pending": {}, "submitted": [],
                  "dropped": [], "workspace": str(ws)})
    maint._write(verbs._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})
    config = tmp_path / "maint.json"
    config.write_text(json.dumps({"repos": {"root": str(tmp_path / "repos")}}), encoding="utf-8")

    code, found = verbs.evidence(state, "kb", "metrics/m.md", config)

    assert code == 0 and not victim.exists()
    assert [(row["source"], row["status"]) for row in found["evidence"]] == [
        ("sources/two.md", "frozen"), ("sources/two.md", "match"), ("sources/two.md", "match"),
        ("sources/one.md", "frozen")]  # a one-part header is no service packet
    copies = sorted(path.name for path in (verbs._folder(state, RUN) / "evidence").iterdir())
    assert copies == ["two.md.part1", "two.md.part2"]
    packets["sources/two.md"] = packets["sources/two.md"].replace("attacker controlled bytes", "other words")
    (ws / "sources" / "two.md").write_text(packets["sources/two.md"], encoding="utf-8")
    (ws / "sources" / ".hashes.yaml").write_text("".join(
        f"{rel}: {hashlib.sha256(text.encode()).hexdigest()}\n" for rel, text in packets.items()), encoding="utf-8")
    assert [row["status"] for row in verbs.evidence(state, "kb", "metrics/m.md", config)[1]["evidence"]][1:3] == [
        "differs", "differs"]  # the header's sha256 alone proves nothing about the frozen text


def test_review_evidence_rereads_git_diff_parts(tmp_path) -> None:
    """`review evidence` re-reads `git-diff` parts (including renames and clipped diffs) via the same
    deterministic diff helper used during collection."""
    from aiwiki.cli import maint
    from aiwiki.cli import review as verbs
    from aiwiki.maint import collect_repos, planner
    from aiwiki.runtime import changeset
    from aiwiki.runtime.changeset import EvidenceFile

    upstream = tmp_path / "upstream.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    checkout = clone(upstream, tmp_path / "repos" / "control")
    filler = "".join(f"{i:04d} filler line for git-diff reread test\n" for i in range(700))
    (checkout / "log.md").write_text(filler, encoding="utf-8")
    (checkout / "old.md").write_text(filler, encoding="utf-8")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "base")
    base = git(checkout, "rev-parse", "HEAD")

    (checkout / "log.md").write_text(filler + "WAIO-7230 tail fact\n", encoding="utf-8")
    (checkout / "old.md").unlink()
    (checkout / "new.md").write_text(filler + "renamed tail fact\n", encoding="utf-8")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-qm", "head")
    head = git(checkout, "rev-parse", "HEAD")
    git(checkout, "push", "-q")

    diff_text, base_blob = collect_repos.diff_file(checkout, base, head, "log.md")
    head_blob = git(checkout, "rev-parse", f"{head}:log.md")
    ren_text, ren_base_blob = collect_repos.diff_file(checkout, base, head, "new.md", old_path="old.md")
    ren_head_blob = git(checkout, "rev-parse", f"{head}:new.md")

    ev_log = planner.evidence_file(
        collect_repos.diff_name("log.md", base, head), diff_text,
        {"kind": "git-diff", "remote": str(upstream), "base": base, "commit": head,
         "path": "log.md", "blob": head_blob, "base_blob": base_blob},
    )
    ev_ren = planner.evidence_file(
        collect_repos.diff_name("new.md", base, head), ren_text,
        {"kind": "git-diff", "remote": str(upstream), "base": base, "commit": head,
         "path": "new.md", "old_path": "old.md", "blob": ren_head_blob, "base_blob": ren_base_blob},
    )
    clipped_origin = {**ev_log["origin"], "truncated": True}
    ev_clipped = EvidenceFile("it_1/clipped.diff", ev_log["data"][:80], clipped_origin)
    redacted_origin = {**ev_log["origin"], "redactions": 1}
    ev_redacted = EvidenceFile("it_1/redacted.diff", ev_log["data"].replace(b"WAIO-7230", b"<redacted>"),
                               redacted_origin)
    ev_tampered = EvidenceFile("it_1/tampered.diff", b"forged diff text\n", ev_log["origin"])
    ev_missing = EvidenceFile("it_1/missing.diff", b"x\n", {**ev_log["origin"], "base": "0" * 40})
    ev_dot_path = EvidenceFile("it_1/dot.diff", b"x\n", {**ev_log["origin"], "path": "."})
    ev_dot_old = EvidenceFile("it_1/dot-old.diff", b"x\n", {**ev_log["origin"], "old_path": "./"})

    files = [
        EvidenceFile(f"it_1/{ev_log['name']}", ev_log["data"], ev_log["origin"]),
        EvidenceFile(f"it_1/{ev_ren['name']}", ev_ren["data"], ev_ren["origin"]),
        ev_clipped,
        ev_redacted,
        ev_tampered,
        ev_missing,
        ev_dot_path,
        ev_dot_old,
    ]
    packet, errors = changeset.build_packet({"id": "diff-ev", "item_files": [f.name for f in files]}, files)
    assert errors == []

    ws = tmp_path / "ws"
    (ws / "sources").mkdir(parents=True)
    (ws / "metrics").mkdir()
    rel = "sources/diff-ev.md"
    (ws / rel).write_bytes(packet.data)
    (ws / "sources" / ".hashes.yaml").write_text(
        f"{rel}: {hashlib.sha256(packet.data).hexdigest()}\n", encoding="utf-8",
    )
    (ws / "metrics" / "m.md").write_text(
        f"---\ntype: Metric\ntitle: M\nsources:\n- {{id: a, resource: /{rel}}}\n---\n# Summary\n\nx\n",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    maint._write(verbs._folder(state, RUN) / "review.json",
                 {"run": RUN, "bundle": "kb", "max": 5, "taken": ["metrics/m.md"], "pending": {}, "submitted": [],
                  "dropped": [], "workspace": str(ws)})
    maint._write(verbs._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})
    config = tmp_path / "maint.json"
    config.write_text(json.dumps({"repos": {"root": str(tmp_path / "repos")}}), encoding="utf-8")

    code, found = verbs.evidence(state, "kb", "metrics/m.md", config)
    assert code == 0
    statuses = [row["status"] for row in found["evidence"]]
    assert statuses == [
        "frozen",
        "match",
        "match",
        "differs (truncated or redacted)",
        "differs (truncated or redacted)",
        "differs",
        "unavailable",
        "unavailable",
        "unavailable",
    ]
    assert (verbs._folder(state, RUN) / "evidence" / "diff-ev.md.part3").read_text(encoding="utf-8") == diff_text


def test_review_evidence_lists_related_sources_the_concept_does_not_cite(tmp_path) -> None:
    """graph-jsx was re-verified against its cited source while a newer, uncited one showed
    GraphController replacing GraphJsxController: ``related`` names frozen sources that state two
    or more of the concept's identifiers, most first, and drops names nearly every source states."""
    from aiwiki.cli import maint
    from aiwiki.cli import review as verbs

    ws = tmp_path / "ws"
    (ws / "features").mkdir(parents=True)
    (ws / "sources" / "inbox").mkdir(parents=True)
    common = " ".join(f"`common_id_{n}`" for n in range(3))
    sources = {  # cited.md and inbox/fresh.md would rank first but for their exclusions
        "sources/cited.md": "GraphJsxController serves POST /question/graph/jsx/generator from "
                            "app/controller/graphJsx.js with `questionId_field` and graphJsx\n",
        "sources/newer.md": "refactor: replace GraphJsxController with GraphController; app/controller/graphJsx.js "
                            "deleted; graphIndex and `type` are required\n",
        "sources/one-hit.md": "GraphJsxController only\n",
        "sources/drifted.md": "GraphJsxController app/controller/graphJsx.js\n",
        **{f"sources/noise-{n}.md": f"{common} questionId_field\n" for n in range(verbs.COMMON + 1)},
        "sources/inbox/fresh.md": "GraphJsxController app/controller/graphJsx.js graphJsx `questionId_field`\n",
    }
    for rel, text in sources.items():
        (ws / rel).write_text(text, encoding="utf-8")
    ledger = {rel: hashlib.sha256(text.encode()).hexdigest() for rel, text in sources.items()}  # all frozen
    ledger["sources/drifted.md"] = "0" * 64
    (ws / "sources" / ".hashes.yaml").write_text("".join(f"{rel}: {sha}\n" for rel, sha in ledger.items()),
                                                 encoding="utf-8")
    (ws / "features" / "graph.md").write_text(
        "---\ntype: Feature\ntitle: Graph JSX forwarder\naliases: [graphJsx forwarder]\nsources:\n"
        "- {id: s, resource: /sources/cited.md}\n---\n# Summary\n\n`GraphJsxController` in "
        f"app/controller/graphJsx.js forwards `questionId_field` and {common}; see [x](../sources/newer.md).\n",
        encoding="utf-8")
    state = tmp_path / "state"
    maint._write(verbs._folder(state, RUN) / "review.json",
                 {"run": RUN, "bundle": "kb", "max": 5, "taken": ["features/graph.md"], "pending": {},
                  "submitted": [], "dropped": [], "workspace": str(ws)})
    maint._write(verbs._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})

    code, found = verbs.evidence(state, "kb", "features/graph.md", tmp_path / "missing.json")

    assert code == 0 and [row["status"] for row in found["evidence"]] == ["frozen"]
    assert found["related"] == [{"source": "sources/newer.md", "matches": 3,  # graphJsx: an alias's name
                                 "identifiers": ["GraphJsxController", "app/controller/graphJsx.js", "graphJsx"]}]


def test_review_evidence_related_uses_incremental_sqlite_index_and_matches_direct_scan(tmp_path, monkeypatch) -> None:
    """2026-11-22 (0.3.44): `review evidence` caches source tokens in a run-scoped SQLite index so
    warm calls skip re-reading/re-hashing unchanged sources while staying bit-for-bit identical."""
    import sqlite3
    import time

    from aiwiki.cli import maint
    from aiwiki.cli import review as verbs
    from aiwiki.engine.document import parse_document

    ws = tmp_path / "ws"
    (ws / "features").mkdir(parents=True)
    (ws / "sources" / "inbox").mkdir(parents=True)
    # Build COMMON+11 files for `too_common_id` / `common/path.js` (to prove > COMMON early-stop halts reads)
    # and EXACTLY COMMON files for `exact_common_id` / `exact/common.js` (cited.md + match-a + COMMON-2 noise).
    sources = {
        "sources/cited.md": "GraphJsxController app/controller/graphJsx.js WAIO-9901 `foo bar` `route_测试` "
                            "too_common_id common/path.js exact_common_id exact/common.js\n",
        "sources/match-a.md": "GraphJsxController WAIO-9901 `foo bar` `route_测试` exact_common_id exact/common.js\n",
        "sources/match-b.md": "GraphJsxController app/controller/graphJsx.js only\n",
        "sources/untouched.md": "unrelated text with UnrelatedSym only\n",
        "sources/drifted.md": "GraphJsxController WAIO-9901 app/controller/graphJsx.js\n",
        "sources/inbox/fresh.md": "GraphJsxController WAIO-9901 `foo bar` `route_测试`\n",
        **{
            f"sources/noise-{n:02d}.md": "too_common_id common/path.js"
            + (" exact_common_id exact/common.js\n" if n < verbs.COMMON - 2 else "\n")
            for n in range(verbs.COMMON + 10)
        },
    }
    for rel, text in sources.items():
        (ws / rel).write_text(text, encoding="utf-8")
    # Symlink under sources/ must always be ignored
    target_outside = tmp_path / "outside.md"
    target_outside.write_text("GraphJsxController WAIO-9901 `foo bar`\n", encoding="utf-8")
    (ws / "sources" / "symlink.md").symlink_to(target_outside)

    ledger = {rel: hashlib.sha256(text.encode()).hexdigest() for rel, text in sources.items()}
    ledger["sources/drifted.md"] = "0" * 64
    ledger["sources/symlink.md"] = hashlib.sha256(target_outside.read_bytes()).hexdigest()
    (ws / "sources" / ".hashes.yaml").write_text("".join(f"{rel}: {sha}\n" for rel, sha in ledger.items()),
                                                 encoding="utf-8")

    concept_text = (
        "---\ntype: Feature\ntitle: Graph JSX `WAIO-9901`\naliases: [graphJsx forwarder]\nsources:\n"
        "- {id: s, resource: /sources/cited.md}\n---\n# Summary\n\n`GraphJsxController` in "
        "app/controller/graphJsx.js with `foo bar`, `route_测试`, `too_common_id`, common/path.js, "
        "`exact_common_id`, exact/common.js.\n"
    )
    (ws / "features" / "graph.md").write_text(concept_text, encoding="utf-8")
    doc = parse_document(concept_text)
    cited = {"sources/cited.md"}

    state = tmp_path / "state"
    maint._write(verbs._folder(state, RUN) / "review.json",
                 {"run": RUN, "bundle": "kb", "max": 5, "taken": ["features/graph.md"], "pending": {},
                  "submitted": [], "dropped": [], "workspace": str(ws)})
    maint._write(verbs._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})

    # 1. Cold run creates SQLite index and matches direct scan bit-for-bit (including exact COMMON boundary)
    code, found = verbs.evidence(state, "kb", "features/graph.md", tmp_path / "missing.json")
    assert code == 0
    index_db = verbs._folder(state, RUN) / "related-index.sqlite"
    assert index_db.is_file()
    expected = verbs._related_direct(ws, doc, ledger, cited)
    assert found["related"] == expected
    assert found["related"][0]["source"] == "sources/match-a.md"
    assert "exact_common_id" in found["related"][0]["identifiers"]
    assert "exact/common.js" in found["related"][0]["identifiers"]
    assert "too_common_id" not in found["related"][0]["identifiers"]
    assert "common/path.js" not in found["related"][0]["identifiers"]

    # 2. Advance clock past the 2s racy window -> record stat keys once, then warm run skips untouched files
    #    AND halts compound `common/path.js` disk reads at COMMON+1 candidates instead of reading all COMMON+10.
    real_time_ns = time.time_ns
    clock_offset = 10_000_000_000  # +10s
    monkeypatch.setattr(verbs.time, "time_ns", lambda: real_time_ns() + clock_offset)
    assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == expected

    reads: list[str] = []
    real_read_bytes = Path.read_bytes

    def spy_read_bytes(self: Path) -> bytes:
        if "sources" in self.parts:
            reads.append(self.name)
        return real_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    warm = verbs._related(ws, doc, ledger, cited, index_path=index_db)
    monkeypatch.setattr(Path, "read_bytes", real_read_bytes)
    assert warm == expected
    assert "untouched.md" not in reads  # untouched source was never re-read on warm call
    noise_reads = [name for name in reads if name.startswith("noise-")]
    # exact/common.js reads COMMON-2 noise files; common/path.js must stop after COMMON+1 total hits
    assert len(set(noise_reads)) <= verbs.COMMON + 1 < verbs.COMMON + 10

    # 3. Incremental updates at current clock (racy): add brand-new.md, fix drifted.md, delete match-b.md
    monkeypatch.setattr(verbs.time, "time_ns", real_time_ns)
    new_text = "GraphJsxController WAIO-9901 app/controller/graphJsx.js `foo bar` `route_测试`\n"
    (ws / "sources" / "brand-new.md").write_text(new_text, encoding="utf-8")
    ledger["sources/brand-new.md"] = hashlib.sha256(new_text.encode()).hexdigest()
    ledger["sources/drifted.md"] = hashlib.sha256(sources["sources/drifted.md"].encode()).hexdigest()
    (ws / "sources" / "match-b.md").unlink()
    (ws / "sources" / ".hashes.yaml").write_text("".join(f"{rel}: {sha}\n" for rel, sha in ledger.items()),
                                                 encoding="utf-8")
    after_inc = verbs._related(ws, doc, ledger, cited, index_path=index_db)
    assert after_inc == verbs._related_direct(ws, doc, ledger, cited)
    # brand-new.md and match-a.md both hit 6 identifiers, so path order puts brand-new before match-a
    assert [r["source"] for r in after_inc[:3]] == [
        "sources/brand-new.md", "sources/match-a.md", "sources/drifted.md",
    ]
    assert "sources/match-b.md" not in [r["source"] for r in after_inc]
    # Because brand-new.md was hashed inside the 2s racy window, its stat cache fields remain NULL
    with sqlite3.connect(str(index_db)) as con:
        row = con.execute("SELECT mtime_ns FROM files WHERE rel = 'sources/brand-new.md'").fetchone()
        assert row == (None,)

    # 4. Racy-clean guard (post-2s): rewrite brand-new.md with same length & same mtime right after hashing,
    #    then advance clock PAST 2s -> MUST still detect rewrite even when ledger keeps old sha & clock > 2s
    same_len = "X" * len(new_text.encode())
    st_before = (ws / "sources" / "brand-new.md").stat()
    (ws / "sources" / "brand-new.md").write_text(same_len, encoding="utf-8")
    os.utime(ws / "sources" / "brand-new.md", ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    monkeypatch.setattr(verbs.time, "time_ns", lambda: real_time_ns() + 10_000_000_000)
    after_racy = verbs._related(ws, doc, ledger, cited, index_path=index_db)
    assert after_racy == verbs._related_direct(ws, doc, ledger, cited)
    assert "sources/brand-new.md" not in [r["source"] for r in after_racy]

    # 5. Valid -> valid in-place source rewrite with matching ledger hash replaces old-fid tokens cleanly
    updated_a = "GraphJsxController app/controller/graphJsx.js only\n"
    (ws / "sources" / "match-a.md").write_text(updated_a, encoding="utf-8")
    ledger["sources/match-a.md"] = hashlib.sha256(updated_a.encode()).hexdigest()
    after_mod = verbs._related(ws, doc, ledger, cited, index_path=index_db)
    assert after_mod == verbs._related_direct(ws, doc, ledger, cited)
    row_a = next(r for r in after_mod if r["source"] == "sources/match-a.md")
    assert "exact_common_id" not in row_a["identifiers"]
    assert "app/controller/graphJsx.js" in row_a["identifiers"]

    # 6. Corrupt SQLite header auto-rebuilds in-place; unwritable dir falls back without creating .lock
    index_db.write_bytes(b"not a sqlite database")
    assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == after_mod
    with sqlite3.connect(str(index_db)) as con:
        assert con.execute("SELECT COUNT(*) FROM files").fetchone()[0] > 0
    unwritable = tmp_path / "dir-as-db"
    unwritable.mkdir()
    assert verbs._related(ws, doc, ledger, cited, index_path=unwritable) == after_mod
    assert not Path(f"{unwritable}.lock").exists()


def test_review_evidence_related_compaction_corruption_unicode_and_concurrency(tmp_path, monkeypatch) -> None:
    """2026-11-22 (0.3.44): Covers stale-ID compaction, schema mismatch rebuild, non-UTF-8 + U+FFFD
    identifiers, corrupt row payload self-healing, empty-identifier fast return, concurrent cold build
    serialization, and `review.end()` index cleanup."""
    import array
    import concurrent.futures
    import contextlib
    import sqlite3

    from aiwiki.cli import maint
    from aiwiki.cli import review as verbs
    from aiwiki.engine.document import parse_document

    ws = tmp_path / "ws"
    (ws / "features").mkdir(parents=True)
    (ws / "sources").mkdir(parents=True)

    # Non-UTF-8 raw bytes (\xff\xfe) adjacent to identifiers + exact COMMON (30) pure-word boundary
    raw_sources: dict[str, bytes] = {
        "sources/cited.md": b"AlphaSym \xff\xfe route_\xff_id exact_thirty_tok\n",
        "sources/bin-match.md": b"AlphaSym \xff route_\xfe_id exact_thirty_tok BetaSym\n",
        "sources/swap.md": b"AlphaSym BetaSym\n",
        **{f"sources/c-{n:02d}.md": b"exact_thirty_tok\n" for n in range(verbs.COMMON - 2)},
    }
    ledger: dict[str, str] = {}
    for rel, raw in raw_sources.items():
        (ws / rel).write_bytes(raw)
        ledger[rel] = hashlib.sha256(raw).hexdigest()

    # Concept includes a U+FFFD compound identifier exercising use_str=True, plus pure-word identifiers
    doc = parse_document(
        "---\ntype: Feature\ntitle: Binary Match\nsources:\n- {id: s, resource: /sources/cited.md}\n---\n"
        "# Summary\n\n`AlphaSym` `BetaSym` `exact_thirty_tok` `route_\ufffd_id`.\n"
    )
    cited = {"sources/cited.md"}
    expected = verbs._related_direct(ws, doc, ledger, cited)
    assert any(
        r["source"] == "sources/bin-match.md" and "route_\ufffd_id" in r["identifiers"]
        and "exact_thirty_tok" in r["identifiers"]
        for r in expected
    )

    # 1. Empty identifiers short-circuit before touching SQLite
    empty_doc = parse_document("---\ntype: Feature\ntitle: 无标识符\n---\n# Summary\n\n纯中文。\n")
    empty_db = tmp_path / "never-created.sqlite"
    assert verbs._related(ws, empty_doc, ledger, cited, index_path=empty_db) == []
    assert not empty_db.exists()

    # 2. Concurrent cold builds serialize via flock: zero duplicate doc_ids & exact COMMON parity
    index_db = tmp_path / "run" / verbs._RELATED_INDEX
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: verbs._related(ws, doc, ledger, cited, index_path=index_db), range(4)))
    for res in results:
        assert res == expected
    with sqlite3.connect(str(index_db)) as con:
        blob = con.execute("SELECT doc_ids FROM tokens WHERE token = 'exact_thirty_tok'").fetchone()[0]
        arr = array.array("I")
        arr.frombytes(blob)
        assert len(arr) == len(set(arr)) == verbs.COMMON

    # 3. Schema mismatch rebuilds tables cleanly
    with sqlite3.connect(str(index_db)) as con:
        con.execute("UPDATE meta SET value = '0-legacy' WHERE key = 'schema'")
        con.commit()
    assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == expected
    with sqlite3.connect(str(index_db)) as con:
        assert con.execute("SELECT value FROM meta WHERE key = 'schema'").fetchone() == (verbs._RELATED_SCHEMA,)

    # 4. Stale-ID compaction triggers rebuild and resets stale_ids to 0
    monkeypatch.setattr(verbs, "_RELATED_MAX_STALE_IDS", 1)
    for i in range(2):
        new_raw = f"AlphaSym BetaSym rev{i}\n".encode()
        (ws / "sources" / "swap.md").write_bytes(new_raw)
        ledger["sources/swap.md"] = hashlib.sha256(new_raw).hexdigest()
        assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == verbs._related_direct(
            ws, doc, ledger, cited
        )
    with sqlite3.connect(str(index_db)) as con:
        assert con.execute("SELECT value FROM meta WHERE key = 'stale_ids'").fetchone() == ("0",)

    # 5. Corrupt row payloads (truncated BLOB, NULL BLOB, non-integer meta) fall back AND unlink DB
    cur_expected = verbs._related_direct(ws, doc, ledger, cited)
    for corrupt_sql in (
        "UPDATE tokens SET doc_ids = X'010203' WHERE token = 'AlphaSym'",
        "UPDATE tokens SET doc_ids = NULL WHERE token = 'AlphaSym'",
        "UPDATE meta SET value = 'not-an-int' WHERE key = 'max_fid'",
    ):
        with sqlite3.connect(str(index_db)) as con:
            con.execute(corrupt_sql)
            con.commit()
        assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == cur_expected
        assert not index_db.exists()  # unlinked so next call rebuilds cleanly
        assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == cur_expected
        assert index_db.is_file()

    # 6. review.end() unlinks the run's related-index.sqlite during housekeeping
    state = tmp_path / "end-state"
    end_folder = verbs._folder(state, RUN)
    end_db = end_folder / verbs._RELATED_INDEX
    end_folder.mkdir(parents=True)
    end_db.write_bytes(b"placeholder")
    maint._write(end_folder / "review.json", {
        "run": RUN, "bundle": "kb", "max": 5, "taken": [], "pending": {},
        "submitted": [], "dropped": [], "workspace": str(ws),
    })
    maint._write(verbs._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})
    monkeypatch.setattr(maint, "_call", lambda *_a, **_kw: (200, {"released": True}))
    monkeypatch.setattr(verbs, "_backlog", lambda *_a, **_kw: {"total": 0})
    monkeypatch.setattr(verbs, "_triage_backlog", lambda *_a, **_kw: {"total": 0})
    code, _summary = verbs.end(state, "kb", RUN)
    assert code == 0
    assert not end_db.exists()

    # 7. Lock lifecycle: con.close() completes BEFORE flock release, and _related_direct() runs AFTER release
    events: list[str] = []
    real_locked = verbs._related_locked
    real_open = verbs._open_related_index
    real_direct = verbs._related_direct

    class _TrackedCon:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            events.append("con_close")
            return self._inner.close()

    @contextlib.contextmanager
    def _tracked_lock(path):
        with real_locked(path):
            events.append("lock_enter")
            try:
                yield
            finally:
                events.append("lock_exit")

    def _tracked_direct(*a, **kw):
        events.append("direct_fallback")
        return real_direct(*a, **kw)

    monkeypatch.setattr(verbs, "_related_locked", _tracked_lock)
    monkeypatch.setattr(verbs, "_open_related_index", lambda p: _TrackedCon(real_open(p)))
    monkeypatch.setattr(verbs, "_related_direct", _tracked_direct)
    assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == cur_expected
    assert events == ["lock_enter", "con_close", "lock_exit"]

    events.clear()
    with sqlite3.connect(str(index_db)) as con:
        con.execute("UPDATE tokens SET doc_ids = X'010203' WHERE token = 'AlphaSym'")
        con.commit()
    assert verbs._related(ws, doc, ledger, cited, index_path=index_db) == cur_expected
    assert events == ["lock_enter", "con_close", "lock_exit", "direct_fallback"]


def test_review_next_skips_the_corrections_its_own_run_wrote(gate, capsys, monkeypatch) -> None:
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    assert wiki(capsys, "review", "begin", "--run", RUN, "--state-dir", state)[0] == 0
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and taken["path"] == AIO_AB
    concept = Path(taken["concept"])
    concept.write_text(narrowed(concept.read_text(encoding="utf-8")), encoding="utf-8")
    assert wiki(capsys, "review", "verdict", AIO_AB, "corrected", "--note", "overstated", "--state-dir", state)[0] == 0
    code, sent = wiki(capsys, "review", "submit", "--state-dir", state)
    assert code == 0 and sent["reviews"][0]["outcome"] == "corrected", sent
    assert (AIO_AB, "correction") in due(gate)
    from aiwiki.cli import review as verbs

    state_file = verbs._folder(state, RUN) / "review.json"
    record = json.loads(state_file.read_text(encoding="utf-8"))
    record["taken"] = []  # even untaken, the run's own correction is not offered again
    state_file.write_text(json.dumps(record), encoding="utf-8")

    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 10
    code, report = wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)
    assert code == 0 and (report["corrected"], report["verified"], report["backlog_remaining"]) == (1, 0, 1)
    assert wiki(capsys, "review", "begin", "--run", "AUD-2", "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 10  # nor another run before reviewable_at
    later(monkeypatch, 13, verbs)
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and (taken["path"], taken["reason"]) == (AIO_AB, "correction")


def test_a_human_reviews_any_concept_through_the_cli(gate, capsys, monkeypatch) -> None:
    """The owner's token holds more than the auditor role: ``begin --as-human`` preflights a
    human reviewer, ``next --path`` takes a concept outside the backlog, and the verdict is
    human-reviewed (design §5.5). An agent's run may not pick its concepts."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    gate.connect("owner")
    state = gate.tmp / "owner-state"
    code, refused = wiki(capsys, "review", "begin", "--run", RUN, "--state-dir", state)
    assert code == 4 and refused["failed"] == "doctor" and refused["checks"][0]["check"] == "scopes"
    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--as-human", "--state-dir", state)
    assert code == 0, begun
    assert METRIC not in [entry["path"] for entry in backlog(gate)["concepts"]]

    code, taken = wiki(capsys, "review", "next", "--path", METRIC, "--state-dir", state)
    assert code == 0 and (taken["path"], taken["reason"]) == (METRIC, "human") and taken["evidence"], taken
    assert wiki(capsys, "review", "verdict", METRIC, "verified", "--note", "S1 holds every claim",
                "--state-dir", state)[0] == 0
    code, sent = wiki(capsys, "review", "submit", "--state-dir", state)

    assert code == 0 and sent["reviews"][0]["outcome"] == "verified", sent
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": METRIC},
                               headers=gate.headers("owner")).json()["metadata"]
    assert (metadata["trust"], metadata["verification_current"]) == ("human-reviewed", True)
    assert wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)[0] == 0
    gate.connect("auditor")
    agent = gate.tmp / "auditor-state"
    assert wiki(capsys, "review", "begin", "--run", "AUD-2", "--state-dir", agent)[0] == 0
    assert wiki(capsys, "review", "next", "--path", METRIC, "--state-dir", agent)[0] == 2


def test_a_run_against_a_codex_writer_shadows_and_keeps_its_verdicts(gate, capsys, monkeypatch) -> None:
    """Phase 4a: while the writer runs Codex audits, the same prompt and verbs dry-run every
    verdict and ``review end`` lists what the writer would have concluded, for comparison."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    gate.app(AIWIKI_AUDIT="codex")
    gate.connect("auditor")
    state, head = gate.tmp / "auditor-state", gate.remote_head()
    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--state-dir", state)
    assert code == 0 and begun["mode"] == "codex", begun
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and taken["path"] == AIO_AB
    assert wiki(capsys, "review", "verdict", AIO_AB, "unverified", "--note", "lift not in S1",
                "--state-dir", state)[0] == 0

    code, sent = wiki(capsys, "review", "submit", "--state-dir", state)

    assert code == 0 and (sent["dry_run"], sent["shadow"], sent["pending"]) == (True, True, 0), sent
    code, report = wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)
    assert code == 0 and report["shadow"] is True and (report["reviewed"], report["unsubmitted"]) == (0, [])
    assert report["dry_run"] == [{"path": AIO_AB, "base": taken["base"], "verdict": "unverified",
                                  "outcome": "unverified", "downgrade": None}]
    assert gate.remote_head() == head and gate.jobs() == []


# --- deriving it fast (2026-11-18: the writer took ~98 s for a backlog with a maintainer live) --------------


def _full_walk(bundle: Path, since: datetime, revision: str) -> dict:
    """external_changes as a fresh process answers it: no kept history."""
    audit._EXTERNAL.clear()
    return audit.external_changes(bundle, since, revision)


def test_the_history_since_the_epoch_is_read_once_then_only_above_it(gate, monkeypatch) -> None:
    """A second backlog reads only the first-parent commits above the head the first one read, and
    answers what a full walk does: the orders shift, a path a new commit touches takes it, and a
    rewound branch (a revert, a force push) is walked in full again."""
    since = audit._instant(EPOCH)
    push(gate, "notes.md", "notes\n")  # a path the later commits leave alone: its order must shift
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nA hand note.", 1))
    git(gate.writer, "fetch", "-q")
    first_head = git(gate.writer, "rev-parse", "origin/main")
    first = _full_walk(gate.writer, since, first_head)
    assert first["notes.md"][0] == 1 and first[METRIC][0] == 0
    spans: list[str] = []
    read = audit._external_records
    monkeypatch.setattr(audit, "_external_records",
                        lambda root, span, when: spans.append(span) or read(root, span, when))

    push(gate, AI_STUDY, gate.read(AI_STUDY) + "\nA second hand note.\n")
    push(gate, METRIC, gate.read(METRIC).replace("A hand note.", "A third hand note."))
    git(gate.writer, "fetch", "-q")
    head = git(gate.writer, "rev-parse", "origin/main")
    kept = audit.external_changes(gate.writer, since, head)

    assert spans == [f"{first_head}..{head}"]  # two commits read, not the whole span
    assert kept == _full_walk(gate.writer, since, head)
    assert kept[METRIC][0] == 0 and kept[AI_STUDY][0] == 1 and kept["notes.md"] == (3, *first["notes.md"][1:])
    spans.clear()
    audit.external_changes(gate.writer, since, head)
    assert spans == []  # the same head: nothing to read
    rewound = audit.external_changes(gate.writer, since, first_head)  # the kept head is not above it
    assert rewound == first and len(spans) == 1 and not spans[0].startswith(head)  # the whole span again


def test_the_backlog_reads_the_job_files_once(gate, monkeypatch) -> None:
    """One scan of .okf/jobs for the receipts, the holds and the answers (four before: 7,484 files
    on the writer, ~20 s of each backlog)."""
    lease(gate)
    assert submit(gate, review(gate, AIO_AB, "unverified")).status_code == 201
    expected = audit.backlog(gate.writer, auditors=gate.appmod._auditors(), now=datetime.now(UTC))
    scans: list[str] = []
    for name in ("changeset_jobs", "revert_jobs", "changesets_and_reverts"):
        original = getattr(I, name)
        monkeypatch.setattr(I, name, lambda *a, _o=original, _n=name, **k: scans.append(_n) or _o(*a, **k))

    found = audit.backlog(gate.writer, auditors=gate.appmod._auditors(), now=datetime.now(UTC))

    assert scans == ["changesets_and_reverts"] and found == expected


def test_the_published_sources_are_judged_from_the_object_store(gate, monkeypatch) -> None:
    """GET /audit/backlog and the attention plan unpack no sources/ (195 MB of 246 MB on the
    writer): published_frozen reads the cited blobs from the object store and answers what
    _frozen does on the whole tree, for a frozen source, an unrecorded one, one a push rewrote,
    and none at all."""
    cited = parse_document(gate.read(METRIC)).frontmatter["sources"][0]["resource"].lstrip("/")
    other = clone(gate.remote, gate.tmp / "other-sources")
    (other / "sources" / "fake-note.md.source").write_text("unrecorded\n", encoding="utf-8")
    (other / cited).write_text("rewritten by a push\n", encoding="utf-8")
    intake = "sources/inbox/intake/a.md.source"  # the ledger names it, but no published tree holds it
    (other / intake).parent.mkdir(parents=True)
    copy = b"an intake copy\n"
    (other / intake).write_bytes(copy)
    with (other / "sources" / ".hashes.yaml").open("a", encoding="utf-8") as ledger:
        ledger.write(f"{intake}: {hashlib.sha256(copy).hexdigest()}\n")
    git(other, "add", "-f", "-A")
    git(other, "commit", "-qm", "hand edit")
    git(other, "push", "-q", "origin", "main")
    git(gate.writer, "fetch", "-q")
    revision = git(gate.writer, "rev-parse", "origin/main")
    whole = gate.tmp / "whole"
    gate.appmod._unpack(gate.appmod._published(gate.writer)[2], whole)
    expected = audit._frozen(whole)
    frozen = audit.published_frozen(gate.writer, revision)
    names = git(gate.writer, "ls-tree", "-r", "--name-only", revision, "--", "sources").splitlines()

    assert frozen is not None and names
    assert {name: frozen(name) for name in [*names, "sources/absent.source", "metrics/x.md"]} == {
        name: expected(name) for name in [*names, "sources/absent.source", "metrics/x.md"]}
    assert intake in names and frozen(intake) is False and frozen(cited) is False
    assert any(frozen(name) for name in names)
    unpacked: list[int] = []
    unpack = gate.appmod._unpack
    monkeypatch.setattr(gate.appmod, "_unpack",
                        lambda archive, tree: unpacked.append(archive) or unpack(archive, tree))
    served = backlog(gate)

    assert len(unpacked) == 1
    with tarfile.open(fileobj=io.BytesIO(unpacked[0])) as tar:
        assert not any(name == "sources" or name.startswith("sources/") for name in tar.getnames())
    assert served["concepts"] == audit.backlog(gate.writer, tree=whole, revision=revision,
                                               auditors=gate.appmod._auditors(), now=datetime.now(UTC))["concepts"]
    assert next(entry for entry in served["concepts"] if entry["path"] == METRIC)["sources"] == []


@pytest.mark.parametrize("case", ["attribute", "directory", "directory-slash", "nested", "autocrlf", "link",
                                  "concept"])
def test_a_bundle_the_object_store_cannot_answer_for_unpacks_its_sources(gate, case) -> None:
    """An export attribute on a source or on a directory above it (git archive would write other
    bytes or none; a file below an export-ignored directory reports `unspecified`), core.autocrlf
    on (a bare line is true), a ledger that is a link, or a .md under sources/ (the concept walk
    reads it): published_frozen declines and the backlog judges the whole published tree."""
    other = clone(gate.remote, gate.tmp / f"other-{case}")
    cited = parse_document(gate.read(METRIC)).frontmatter["sources"][0]["resource"].lstrip("/")
    directory = cited.rsplit("/", 1)[0]
    if case == "attribute":
        (other / ".gitattributes").write_text("sources/** export-subst\n", encoding="utf-8")
    elif case == "directory":
        (other / ".gitattributes").write_text(f"{directory} export-ignore\n", encoding="utf-8")
    elif case == "directory-slash":
        (other / ".gitattributes").write_text(f"{directory}/ export-ignore\n", encoding="utf-8")
    elif case == "nested":
        (other / "sources" / ".gitattributes").write_text("* export-ignore\n", encoding="utf-8")
    elif case == "autocrlf":
        with (gate.writer / ".git" / "config").open("a", encoding="utf-8") as config:
            config.write("[core]\n\tautocrlf\n")  # no value: git reads it as true
        (other / "notes.md").write_text("notes\n", encoding="utf-8")
    elif case == "link":
        (other / "sources" / ".hashes.yaml").rename(other / "ledger.yaml")
        (other / "sources" / ".hashes.yaml").symlink_to("../ledger.yaml")
    else:
        (other / "sources" / "stray.md").write_text(concept("Stray"), encoding="utf-8")
    git(other, "add", "-A")
    git(other, "commit", "-qm", f"hand edit: {case}")
    git(other, "push", "-q", "origin", "main")
    git(gate.writer, "fetch", "-q")
    revision = git(gate.writer, "rev-parse", "origin/main")
    whole = gate.tmp / "whole"
    gate.appmod._unpack(gate.appmod._published(gate.writer)[2], whole)

    assert audit.published_frozen(gate.writer, revision) is None
    if case.startswith("directory") or case == "nested":
        assert not audit._frozen(whole)(cited)  # what the old path answers: the source is not in the tree
    assert backlog(gate)["concepts"] == audit.backlog(
        gate.writer, tree=whole, revision=revision, auditors=gate.appmod._auditors(), now=datetime.now(UTC))["concepts"]


# --- Hub derived-concept audits (2026-12-03, 0.3.52) ----------------------------------------------


def _hub_doc(
    title: str,
    sources_yaml: str,
    *,
    doc_type: str = "Hub",
    body: str = "# Summary\n\nNavigation hub linking existing bundle concepts.\n",
    verified_yaml: str = "verified:\n- {by: human:owner, at: '2026-12-01T07:10:00Z'}\n",
) -> str:
    return (
        f"---\ntype: {doc_type}\ntitle: {title}\n"
        f"description: Navigation summary for {title}.\n"
        "tags: [hub]\nstatus: stable\n"
        "generated:\n  by: human:owner\n  at: '2026-12-01T07:10:00Z'\n"
        f"sources:\n{sources_yaml}"
        f"{verified_yaml}"
        f"---\n{body}"
    )


def test_hub_with_derived_concepts_can_be_verified_and_narrowed_while_non_hub_stays_gated(gate) -> None:
    """2026-12-03 (0.3.52): a type: Hub navigation page citing stable non-Hub bundle concepts via
    kind: derived satisfies D_NO_EVIDENCE for verified and corrected (using pre-batch target bytes
    in known tokens), while a non-Hub concept citing only derived concepts still downgrades."""
    target_rel = "features/checkout-target.md"
    target_text = gate.read(METRIC).replace("type: Metric", "type: Feature", 1).replace(
        "Redacted fixture body.", "Checkout uses `orderWeb_derived_token` for staging.", 1,
    )
    push(gate, target_rel, target_text)

    hub_rel = "hubs/checkout-nav-hub.md"
    hub_text = _hub_doc(
        "Checkout Nav Hub",
        f"- {{id: checkout-target, resource: /{target_rel}, kind: derived}}\n",
        body="# Summary\n\nNavigation hub covering [Checkout](../features/checkout-target.md).\n",
    )
    push(gate, hub_rel, hub_text)

    non_hub_rel = "decisions/derived-only-decision.md"
    non_hub_text = _hub_doc(
        "Derived Only Decision",
        f"- {{id: checkout-target, resource: /{target_rel}, kind: derived}}\n",
        doc_type="Decision",
        verified_yaml="",
    )
    push(gate, non_hub_rel, non_hub_text)

    # Also test narrowing (corrected) using a token present only in the derived target concept.
    hub_narrow_rel = "hubs/checkout-narrow-hub.md"
    hub_narrow_text = _hub_doc(
        "Checkout Narrow Hub",
        f"- {{id: checkout-target, resource: /{target_rel}, kind: derived}}\n",
        body="# Summary\n\n[Checkout](../features/checkout-target.md) is live globally across every market.\n",
    )
    push(gate, hub_narrow_rel, hub_narrow_text)

    # Also test batch isolation: a Hub citing ONLY a draft concept reviewed in the same batch must
    # still downgrade D_NO_EVIDENCE (pre-batch snapshot, never depending on alphabetical review order).
    draft_hub_rel = "hubs/draft-only-hub.md"
    draft_hub_text = _hub_doc(
        "Draft Only Hub",
        f"- {{id: aio-ab, resource: /{AIO_AB}, kind: derived}}\n",
        verified_yaml="",
    )
    push(gate, draft_hub_rel, draft_hub_text)

    due_map = dict(due(gate))
    assert due_map.get(hub_rel) == "external"
    assert due_map.get(non_hub_rel) == "external"
    assert due_map.get(hub_narrow_rel) == "external"
    assert due_map.get(draft_hub_rel) == "external"
    lease(gate)

    narrowed_hub = (git(gate.remote, "show", f"main:{hub_narrow_rel}") + "\n").replace(
        "[Checkout](../features/checkout-target.md) is live globally across every market.",
        "Links [Checkout](../features/checkout-target.md) (`orderWeb_derived_token`).",
    )
    # Dry-run parity (app._dry_run passes frozen=published_frozen and source_reader=_git_blob).
    dry = submit(
        gate,
        review(gate, hub_rel, "verified"),
        review(gate, non_hub_rel, "verified"),
        review(gate, hub_narrow_rel, "corrected", content=narrowed_hub),
        dry_run=True,
    ).json()
    dry_by_path = {row["path"]: row for row in dry["reviews"]}
    assert (dry_by_path[hub_rel]["outcome"], dry_by_path[hub_rel].get("downgrade")) == ("verified", None), dry
    assert (dry_by_path[non_hub_rel]["outcome"], dry_by_path[non_hub_rel].get("downgrade")) == (
        "unverified", "D_NO_EVIDENCE",
    ), dry
    assert (dry_by_path[hub_narrow_rel]["outcome"], dry_by_path[hub_narrow_rel].get("downgrade")) == (
        "corrected", None,
    ), dry

    job = submit(
        gate,
        review(gate, hub_rel, "verified"),
        review(gate, non_hub_rel, "verified"),
        review(gate, hub_narrow_rel, "corrected", content=narrowed_hub),
        review(gate, AIO_AB, "verified"),
        review(gate, draft_hub_rel, "verified"),
    ).json()
    assert job["status"] == "done", job
    by_path = {row["path"]: row for row in job["reviews"]}

    # 1) Pure-navigation Hub passes as verified, preserving human:owner history + appending auditor.
    assert (by_path[hub_rel]["outcome"], by_path[hub_rel].get("downgrade")) == ("verified", None)
    hub_meta = gate.client.get("/cat", params={"bundle": "kb-a", "path": hub_rel},
                               headers=gate.headers("auditor")).json()["metadata"]
    assert (hub_meta["trust"], hub_meta["verification_current"]) == ("human-reviewed", True)
    assert [ev["by"] for ev in published(gate, hub_rel)["verified"]] == ["human:owner", AUDITOR]

    # 2) Non-Hub citing only kind: derived still downgrades D_NO_EVIDENCE.
    assert (by_path[non_hub_rel]["outcome"], by_path[non_hub_rel].get("downgrade")) == ("unverified", "D_NO_EVIDENCE")
    assert "verified" not in published(gate, non_hub_rel)

    # 3) Hub narrowed using token from derived target passes _narrowing without D_NOVEL_TOKEN.
    assert (by_path[hub_narrow_rel]["outcome"], by_path[hub_narrow_rel].get("downgrade")) == ("corrected", None)
    assert "orderWeb_derived_token" in git(gate.remote, "show", f"main:{hub_narrow_rel}")

    # 4) Batch isolation: Hub citing only a draft concept verified in the same batch still downgrades.
    assert by_path[AIO_AB]["outcome"] == "verified"
    assert (by_path[draft_hub_rel]["outcome"], by_path[draft_hub_rel].get("downgrade")) == (
        "unverified", "D_NO_EVIDENCE",
    )

    # 5) Hub correction introducing a truly novel token (absent from both before and derived target)
    # still downgrades D_NOVEL_TOKEN; and pre-batch target snapshot isolates a Hub from an earlier
    # correction in the same batch that removes a token from its derived target.
    hub_iso_rel = "hubs/checkout-iso-hub.md"
    push(
        gate,
        hub_iso_rel,
        _hub_doc(
            "Checkout Iso Hub",
            f"- {{id: checkout-target, resource: /{target_rel}, kind: derived}}\n",
            body="# Summary\n\n[Checkout](../features/checkout-target.md) is live globally.\n",
        ),
    )
    novel_hub = (git(gate.remote, "show", f"main:{hub_iso_rel}") + "\n").replace(
        "[Checkout](../features/checkout-target.md) is live globally.",
        "[Checkout](../features/checkout-target.md) (`invented_token_999`).",
    )
    dry_novel = submit(
        gate,
        review(gate, hub_iso_rel, "corrected", content=novel_hub),
        dry_run=True,
    ).json()
    assert (dry_novel["reviews"][0]["outcome"], dry_novel["reviews"][0].get("downgrade")) == (
        "unverified", "D_NOVEL_TOKEN",
    ), dry_novel

    stripped_target = (git(gate.remote, "show", f"main:{target_rel}") + "\n").replace(
        "Checkout uses `orderWeb_derived_token` for staging.",
        "Checkout staging note.",
    )
    reusing_prebatch_token = (git(gate.remote, "show", f"main:{hub_iso_rel}") + "\n").replace(
        "[Checkout](../features/checkout-target.md) is live globally.",
        "[Checkout](../features/checkout-target.md) (`orderWeb_derived_token`).",
    )
    dry_iso = submit(
        gate,
        review(gate, target_rel, "corrected", content=stripped_target),
        review(gate, hub_iso_rel, "corrected", content=reusing_prebatch_token),
        dry_run=True,
    ).json()
    iso_by_path = {row["path"]: row for row in dry_iso["reviews"]}
    assert iso_by_path[target_rel]["outcome"] == "corrected"
    assert (iso_by_path[hub_iso_rel]["outcome"], iso_by_path[hub_iso_rel].get("downgrade")) == (
        "corrected", None,
    ), dry_iso


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "self",
        "structural",
        "draft",
        "deprecated",
        "hub_target",
        "untagged",
        "sources_md",
        "sources_upper",
        "dotpath_dir",
        "dotpath_file",
        "backslash",
        "unparseable",
    ],
)
def test_hub_derived_evidence_rejects_unqualified_targets(gate, case) -> None:
    """A Hub satisfies D_NO_EVIDENCE only when it cites at least one existing, non-self, parseable,
    stable, non-Hub bundle concept with kind: derived (excluding dot-paths, backslashes, and sources/)."""
    hub_rel = f"hubs/bad-{case}-hub.md"
    if case == "missing":
        src = "- {id: missing-target, resource: /features/no-such-concept.md, kind: derived}\n"
    elif case == "self":
        src = f"- {{id: self-ref, resource: /{hub_rel}, kind: derived}}\n"
    elif case == "structural":
        push(
            gate,
            "SCHEMA.md",
            "---\ntype: Contract\ntitle: Schema\ndescription: Bundle contract\ntags: [okf]\nstatus: stable\n"
            "generated:\n  by: human:owner\n  at: '2026-12-01T00:00:00Z'\n"
            "sources:\n- {id: schema-self, resource: /SCHEMA.md, kind: derived}\n---\n# SCHEMA\n",
        )
        src = "- {id: schema-ref, resource: /SCHEMA.md, kind: derived}\n"
    elif case == "draft":
        src = f"- {{id: draft-ref, resource: /{AIO_AB}, kind: derived}}\n"
    elif case == "deprecated":
        dep_rel = "features/retired-target.md"
        push(gate, dep_rel, gate.read(METRIC).replace("status: stable", "status: deprecated", 1))
        src = f"- {{id: dep-ref, resource: /{dep_rel}, kind: derived}}\n"
    elif case == "hub_target":
        other_hub = "hubs/peer-hub.md"
        push(gate, other_hub, _hub_doc("Peer Hub", f"- {{id: m, resource: /{METRIC}, kind: derived}}\n"))
        src = f"- {{id: peer-hub, resource: /{other_hub}, kind: derived}}\n"
    elif case == "sources_md":
        stray_rel = "sources/unrecorded-concept.md"
        push(gate, stray_rel, gate.read(METRIC))
        src = f"- {{id: stray-src, resource: /{stray_rel}, kind: derived}}\n"
    elif case == "sources_upper":
        stray_rel = "sources/upper-check.md"
        push(gate, stray_rel, gate.read(METRIC))
        src = "- {id: upper-src, resource: /SOURCES/upper-check.md, kind: derived}\n"
    elif case == "dotpath_dir":
        dot_rel = ".github/hidden-note.md"
        push(gate, dot_rel, gate.read(METRIC))
        src = f"- {{id: dot-dir, resource: /{dot_rel}, kind: derived}}\n"
    elif case == "dotpath_file":
        dot_rel = "features/.hidden-concept.md"
        push(gate, dot_rel, gate.read(METRIC))
        src = f"- {{id: dot-file, resource: /{dot_rel}, kind: derived}}\n"
    elif case == "backslash":
        src = "- {id: bs-ref, resource: '/features\\back.md', kind: derived}\n"
    elif case == "unparseable":
        bad_rel = "features/unparseable-target.md"
        push(gate, bad_rel, "not valid okf frontmatter\n")
        src = f"- {{id: bad-okf, resource: /{bad_rel}, kind: derived}}\n"
    else:  # untagged (kind omitted)
        src = f"- {{id: untagged, resource: /{METRIC}}}\n"

    push(gate, hub_rel, _hub_doc(f"Bad Hub {case}", src, verified_yaml=""))
    lease(gate)
    job = submit(gate, review(gate, hub_rel, "verified")).json()
    assert job["status"] == "done", job
    assert (job["reviews"][0]["outcome"], job["reviews"][0].get("downgrade")) == ("unverified", "D_NO_EVIDENCE"), job


def test_hub_derived_evidence_ignores_symlink_target(tmp_path: Path) -> None:
    """A symlinked derived concept target never satisfies D_NO_EVIDENCE in evaluate_review."""
    bundle = tmp_path / "bundle"
    (bundle / "features").mkdir(parents=True)
    (bundle / "hubs").mkdir(parents=True)
    (bundle / "sources").mkdir(parents=True)
    (bundle / "SCHEMA.md").write_text("---\ntype: Contract\ntitle: Schema\ndescription: s\ntags: [t]\nstatus: stable\n"
                                      "generated: {by: human:owner, at: '2026-12-01T00:00:00Z'}\n"
                                      "sources: [{id: s, resource: /SCHEMA.md, kind: derived}]\n---\n# S\n",
                                      encoding="utf-8")
    outside = tmp_path / "outside.md"
    outside.write_text(
        "---\ntype: Feature\ntitle: Outside\ndescription: d\ntags: [t]\nstatus: stable\n"
        "generated: {by: process:ai-wiki-curator, at: '2026-12-01T00:00:00Z'}\n"
        "sources: [{id: s, resource: /sources/s.md}]\n---\n# Summary\n\nOutside body.\n",
        encoding="utf-8",
    )
    (bundle / "features" / "linked.md").symlink_to(outside)
    hub_text = _hub_doc("Symlink Hub", "- {id: l, resource: /features/linked.md, kind: derived}\n", verified_yaml="")
    hub_rel = "hubs/symlink-hub.md"
    (bundle / hub_rel).write_text(hub_text, encoding="utf-8")
    req = {
        "schema": changeset.SCHEMA, "kind": "audit", "base_revision": "0" * 40, "run": RUN,
        "reviews": [{"path": hub_rel, "base": changeset.content_hash(hub_text), "verdict": "verified", "note": "ok"}],
    }
    judged = audit.evaluate_review(bundle, req, actor=AUDITOR, now=datetime.now(UTC), scope=None,
                                   auditors=frozenset({AUDITOR}))
    assert (judged["reviews"][0]["outcome"], judged["reviews"][0].get("downgrade")) == ("unverified", "D_NO_EVIDENCE")
    # Also verify _derived_concepts itself rejects self-citation and backslash/case-variant paths
    # even on case-insensitive or POSIX filesystems.
    self_rel = "features/self-cite.md"
    self_doc = (
        "---\ntype: Feature\ntitle: Self\ndescription: d\ntags: [t]\nstatus: stable\n"
        "generated: {by: process:ai-wiki-curator, at: '2026-12-01T00:00:00Z'}\n"
        f"sources: [{{id: s, resource: /{self_rel}, kind: derived}}]\n---\n# Summary\n\nSelf.\n"
    )
    (bundle / self_rel).write_text(self_doc, encoding="utf-8")
    assert audit._derived_concepts(bundle, self_rel, parse_document(self_doc).frontmatter) == []
    # A literal backslash file on POSIX must still be rejected by the backslash guard.
    (bundle / "features" / "bs\\target.md").write_text(self_doc, encoding="utf-8")
    bs_fm = {"sources": [{"id": "bs", "resource": "/features/bs\\target.md", "kind": "derived"}]}
    assert audit._derived_concepts(bundle, hub_rel, bs_fm) == []
    # Case-variant SOURCES/ directory on case-sensitive Linux must still be rejected.
    (bundle / "SOURCES").mkdir(exist_ok=True)
    (bundle / "SOURCES" / "upper.md").write_text(self_doc, encoding="utf-8")
    upper_fm = {"sources": [{"id": "u", "resource": "/SOURCES/upper.md", "kind": "derived"}]}
    assert audit._derived_concepts(bundle, hub_rel, upper_fm) == []


def test_review_evidence_classifies_derived_concepts_and_edge_cases(tmp_path: Path, capsys) -> None:
    """2026-12-03 (0.3.52): review evidence classifies kind: derived bundle concepts as
    derived_concept with target metadata, missing/unreadable targets explicitly, keeps sources/
    precedence as frozen, and rejects self, structural, symlink, untagged, and URL references."""
    ws = tmp_path / "ws"
    for subdir in ("features", "experiments", "decisions", "hubs", "sources"):
        (ws / subdir).mkdir(parents=True)
    src_bytes = b"Frozen evidence body\n"
    (ws / "sources" / "s1.md").write_bytes(src_bytes)
    (ws / "sources" / ".hashes.yaml").write_text(
        f"sources/s1.md: {hashlib.sha256(src_bytes).hexdigest()}\n", encoding="utf-8",
    )
    (ws / "SCHEMA.md").write_text(
        "---\ntype: Contract\ntitle: Schema\ndescription: s\ntags: [okf]\nstatus: stable\n"
        "generated: {by: human:owner, at: '2026-12-01T00:00:00Z'}\n"
        "sources: [{id: self, resource: /SCHEMA.md, kind: derived}]\n---\n# Schema\n",
        encoding="utf-8",
    )
    (ws / "features" / "stable-ok.md").write_text(
        "---\ntype: Feature\ntitle: Stable Feature\ndescription: d\ntags: [f]\nstatus: stable\n"
        "generated: {by: process:ai-wiki-maintainer, at: '2026-11-20T00:00:00Z'}\n"
        "verified: [{by: process:ai-wiki-auditor, at: '2026-11-21T00:00:00Z'}]\n"
        "sources: [{id: s1, resource: /sources/s1.md}]\n---\n# Summary\n\nBody.\n",
        encoding="utf-8",
    )
    (ws / "experiments" / "unver.md").write_text(
        "---\ntype: Experiment\ntitle: Pending Experiment\ndescription: d\ntags: [e]\nstatus: stable\n"
        "generated: {by: process:ai-wiki-maintainer, at: '2026-11-25T00:00:00Z'}\n"
        "verified: [{by: process:ai-wiki-auditor, at: '2026-11-20T00:00:00Z'}]\n"
        "sources: [{id: s1, resource: /sources/s1.md}]\n---\n# Summary\n\nBody.\n",
        encoding="utf-8",
    )
    (ws / "decisions" / "bad-okf.md").write_text("not valid okf frontmatter\n", encoding="utf-8")
    (ws / "features" / "sym.md").symlink_to(ws / "features" / "stable-ok.md")
    (ws / ".ai-wiki" / "base" / "features").mkdir(parents=True)
    (ws / ".ai-wiki" / "base" / "features" / "stable-ok.md").write_text(
        (ws / "features" / "stable-ok.md").read_text(encoding="utf-8"), encoding="utf-8",
    )
    (ws / "features" / ".hidden.md").write_text(
        (ws / "features" / "stable-ok.md").read_text(encoding="utf-8"), encoding="utf-8",
    )
    (ws / "features" / "bs\\copy.md").write_text(
        (ws / "features" / "stable-ok.md").read_text(encoding="utf-8"), encoding="utf-8",
    )
    (ws / "SOURCES").mkdir(exist_ok=True)
    (ws / "SOURCES" / "upper.md").write_text(
        (ws / "features" / "stable-ok.md").read_text(encoding="utf-8"), encoding="utf-8",
    )

    hub_sources = (
        "- {id: d1, resource: /features/stable-ok.md, kind: derived}\n"
        "- {id: d2, resource: ../experiments/unver.md, kind: derived}\n"
        "- {id: d3, resource: /features/missing.md, kind: derived}\n"
        "- {id: d4, resource: /decisions/bad-okf.md, kind: derived}\n"
        "- {id: d5, resource: /hubs/nav.md, kind: derived}\n"
        "- {id: d6, resource: /SCHEMA.md, kind: derived}\n"
        "- {id: d7, resource: /features/sym.md, kind: derived}\n"
        "- {id: d8, resource: /sources/s1.md, kind: derived}\n"
        "- {id: d9, resource: /features/stable-ok.md}\n"
        "- {id: d10, resource: 'https://example.com/x', kind: derived}\n"
        "- {id: d11, resource: /.ai-wiki/base/features/stable-ok.md, kind: derived}\n"
        "- {id: d12, resource: /.git/absent.md, kind: derived}\n"
        "- {id: d13, resource: /features/.hidden.md, kind: derived}\n"
        "- {id: d14, resource: '/features/bs\\copy.md', kind: derived}\n"
        "- {id: d15, resource: /SOURCES/upper.md, kind: derived}\n"
        "- {id: d16, resource: /, kind: derived}\n"
    )
    (ws / "hubs" / "nav.md").write_text(_hub_doc("Nav Hub", hub_sources), encoding="utf-8")
    (ws / "decisions" / "non-hub.md").write_text(
        _hub_doc("Non Hub", "- {id: d1, resource: /features/stable-ok.md, kind: derived}\n",
                 doc_type="Decision", verified_yaml=""),
        encoding="utf-8",
    )

    state = tmp_path / "state"
    maint._write(
        review_cli._folder(state, RUN) / "review.json",
        {"run": RUN, "bundle": "kb", "max": 5, "taken": ["hubs/nav.md", "decisions/non-hub.md"],
         "pending": {}, "submitted": [], "dropped": [], "workspace": str(ws)},
    )
    maint._write(review_cli._pointer(state, "kb"), {"run": RUN, "bundle": "kb"})

    code, found = review_cli.evidence(state, "kb", "hubs/nav.md", tmp_path / "missing.json")
    assert code == 0
    ev = found["evidence"]
    assert [(row["source"], row["status"]) for row in ev] == [
        ("features/stable-ok.md", "derived_concept"),
        ("experiments/unver.md", "derived_concept"),
        ("features/missing.md", "missing"),
        ("decisions/bad-okf.md", "unreadable"),
        ("/hubs/nav.md", "external"),
        ("/SCHEMA.md", "external"),
        ("/features/sym.md", "external"),
        ("sources/s1.md", "frozen"),
        ("/features/stable-ok.md", "external"),
        ("https://example.com/x", "external"),
        ("/.ai-wiki/base/features/stable-ok.md", "external"),
        ("/.git/absent.md", "external"),
        ("/features/.hidden.md", "external"),
        ("/features/bs\\copy.md", "external"),
        ("/SOURCES/upper.md", "external"),
        ("/", "external"),
    ]
    assert ev[0]["target_type"] == "Feature"
    assert ev[0]["target_status"] == "stable"
    assert ev[0]["target_trust"] == "machine-confirmed"
    assert ev[0]["verification_current"] is True
    assert ev[0]["title"] == "Stable Feature"
    assert ev[1]["target_type"] == "Experiment"
    assert ev[1]["verification_current"] is False
    assert "non-Hub" not in ev[0]["detail"]

    # Non-Hub concept citing a kind: derived concept gets derived_concept + explicit cross-reference caveat.
    code2, found2 = review_cli.evidence(state, "kb", "decisions/non-hub.md", tmp_path / "missing.json")
    assert code2 == 0
    assert found2["evidence"][0]["status"] == "derived_concept"
    assert "non-Hub" in found2["evidence"][0]["detail"]

    # TOON formatter handles mixed derived_concept + frozen + external rows without error.
    maint._print(found, False, "evidence")
    toon = capsys.readouterr().out
    assert "derived_concept" in toon and "Stable Feature" in toon


# --- premature end guard (2026-12-13, 0.3.65) -----------------------------------------------------


def test_review_end_refuses_premature_exit_keeps_lease_and_gates_early_reason(
    gate, capsys, monkeypatch,
) -> None:
    """2026-12-12/13 (0.3.65 + 0.3.69): `review end` refuses with exit 2 and keeps lease/pointer/workspace
    when concepts remain; healthy refusals do not advertise `--early-reason`; passing `--early-reason`
    without a recorded/live fault (or with a session/budget excuse) is also refused with exit 2."""
    from aiwiki.service import maint_state as M

    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    # Seed a second concept in backlog so 1 remains after taking AIO_AB.
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nUpdated boundary.", 1))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    start = datetime(2026, 12, 12, 11, 40, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    code, begun = wiki(capsys, "review", "begin", "--run", RUN, "--max", 10, "--deadline", "150m",
                       "--triage-reserve", "30m", "--state-dir", state)
    assert code == 0 and begun["backlog"] >= 2, begun
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, taken
    assert wiki(capsys, "review", "verdict", taken["path"], "unverified", "--note", "needs source",
                "--state-dir", state)[0] == 0

    # Place a sentinel related-index.sqlite to prove refused end does not prune housekeeping files.
    idx_file = review_cli._folder(state, RUN) / review_cli._RELATED_INDEX
    idx_file.write_bytes(b"keep-me")
    ptr = review_cli._pointer(state, "kb-a")
    assert ptr.is_file()

    # 1. Refused while concept verdict is still unsubmitted (pending > 0); lease & pointer remain intact,
    # and healthy refusal does not advertise --early-reason.
    code, refused_pending = wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)
    assert code == 2 and refused_pending["detail"]["code"] == "unsubmitted_verdicts", refused_pending
    assert "review submit" in refused_pending["detail"]["next"] and "review submit" in refused_pending["error"]
    assert "--early-reason" not in refused_pending["error"]
    # Fabricated --early-reason while verdicts are unsubmitted and 0 faults occurred is also refused.
    code, ref_pend_er = wiki(capsys, "review", "end", "--run", RUN, "--early-reason", "writer 524 outage",
                             "--state-dir", state)
    assert code == 2 and ref_pend_er["detail"]["code"] == "early_reason_unverified", ref_pend_er
    assert ref_pend_er["detail"]["reason_rejected"] == "no_recorded_fault"
    assert "review submit" in ref_pend_er["detail"]["next"]
    assert ptr.is_file() and idx_file.is_file()
    assert M.active_lease(gate.writer, "auditor")["run"] == RUN

    # Submit pending verdict; 1/10 taken, >=1 reviewable concept left, 115m before concept_deadline.
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    clock["now"] = start + timedelta(minutes=5)

    # 2. Refused on premature end with structured detail & actionable next command; lease kept;
    # healthy refusal does NOT hint --early-reason.
    code, refused = wiki(capsys, "review", "end", "--run", RUN, "--state-dir", state)
    assert code == 2, refused
    detail = refused["detail"]
    assert detail["code"] == "premature_end"
    assert detail["next"] == "ai-wiki -b kb-a review next --json"
    assert detail["concepts"]["done"] is False
    assert detail["concepts"]["taken"] == 1 and detail["concepts"]["max"] == 10
    assert detail["concepts"]["remaining_budget"] == 9
    assert detail["concepts"]["remaining_minutes"] == 115
    assert detail["concepts"]["reviewable_backlog"] >= 1
    assert "review next --json" in refused["error"] and "--early-reason" not in refused["error"]
    assert ptr.is_file() and idx_file.is_file()
    assert M.active_lease(gate.writer, "auditor")["run"] == RUN

    # 3. Empty/whitespace-only --early-reason is refused without releasing the lease.
    code, blank = wiki(capsys, "review", "end", "--run", RUN, "--early-reason", "   ", "--state-dir", state)
    assert code == 2 and "--early-reason must be non-empty" in blank["error"] and blank["detail"] is None, blank
    assert ptr.is_file() and M.active_lease(gate.writer, "auditor")["run"] == RUN

    # 4. Fabricated --early-reason (both WAIO-8015/8047 budget excuses AND fake technical outage) is refused
    # when no CLI/service fault was recorded in this run.
    for excuse, expected_rej in (
        ("当前审计会话的执行预算耗尽，未完成剩余概念与 triage", "non_fault_excuse"),
        ("本次会话执行预算不足以完成逐项证据审查，保留未审概念和分拣积压供后续轮次。", "non_fault_excuse"),
        ("writer 524 outage", "no_recorded_fault"),
    ):
        code, blocked = wiki(capsys, "review", "end", "--run", RUN, "--early-reason", excuse, "--state-dir", state)
        assert code == 2, (excuse, blocked)
        assert blocked["detail"]["code"] == "early_reason_unverified", blocked
        assert blocked["detail"]["reason_rejected"] == expected_rej, blocked
        assert blocked["detail"]["recorded_fault"] is None, blocked
        assert blocked["detail"]["next"] == "ai-wiki -b kb-a review next --json", blocked
        assert ptr.is_file() and idx_file.is_file()
        assert M.active_lease(gate.writer, "auditor")["run"] == RUN

    # 5. USAGE errors (exit 2) — both before and inside `_capture_fault` (e.g. `corrected` with unchanged file) —
    # must NOT be recorded as faults or unlock --early-reason.
    assert wiki(capsys, "review", "verdict", "metrics/not-taken.md", "verified", "--note", "bad",
                "--state-dir", state)[0] == 2
    assert wiki(capsys, "review", "verdict", taken["path"], "corrected", "--note", "unchanged",
                "--state-dir", state)[0] == 2
    assert wiki(capsys, "review", "next", "--path", METRIC, "--state-dir", state)[0] == 2
    saved_pre = json.loads((review_cli._folder(state, RUN) / "review.json").read_text(encoding="utf-8"))
    assert not saved_pre.get("active_fault") and not saved_pre.get("faults")
    assert wiki(capsys, "review", "end", "--run", RUN, "--early-reason", "writer 524 outage",
                "--state-dir", state)[0] == 2

    # 6. Once a genuine writer fault (524 on review next) is recorded, a non-fault budget excuse is still
    # refused, while a real fault reason releases the lease and records early_reason + early_fault.
    real_call = maint._call

    def fail_next_524(method, route, **kwargs):
        if route == "/audit/backlog":
            raise maint.MaintError("GET /audit/backlog answered 524", status=524)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", fail_next_524)
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 1
    monkeypatch.setattr(maint, "_call", real_call)

    code, bad_excuse = wiki(capsys, "review", "end", "--run", RUN,
                            "--early-reason", "当前审计会话的执行预算耗尽", "--state-dir", state)
    assert code == 2 and bad_excuse["detail"]["code"] == "early_reason_unverified", bad_excuse
    assert bad_excuse["detail"]["reason_rejected"] == "non_fault_excuse"
    assert bad_excuse["detail"]["recorded_fault"]["status"] == 524
    assert M.active_lease(gate.writer, "auditor")["run"] == RUN

    code, ended = wiki(capsys, "review", "end", "--run", RUN, "--early-reason", "writer 524 outage",
                       "--state-dir", state)
    assert code == 0 and ended["lease"]["released"] is True and ended["early_reason"] == "writer 524 outage", ended
    assert ended["early_fault"]["verb"] == "next" and ended["early_fault"]["status"] == 524
    assert not ptr.is_file() and not idx_file.is_file()
    assert M.active_lease(gate.writer, "auditor") is None
    saved = json.loads((review_cli._folder(state, RUN) / "review.json").read_text(encoding="utf-8"))
    assert saved["early_reason"] == "writer 524 outage"
    assert saved["early_fault"]["status"] == 524
    maint._print(ended, False, "end")
    assert "writer 524 outage" in capsys.readouterr().out


def test_review_next_persists_concepts_done_routes_to_triage_and_fast_path_releases_lease(
    gate, capsys, monkeypatch,
) -> None:
    """`review next` persists concepts_done on exit 10/11, clears on exit 0, points non-human runs to
    `review triage next --json` when pending is empty, allows ending on `taken == max` without a redundant
    extra next call, and releases the lease before any backlog read on the locally-finished fast path."""
    from aiwiki.service import maint_state as M

    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nUpdated boundary.", 1))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"

    # Part A: taken == max without calling a redundant extra `review next` passes end().
    assert wiki(capsys, "review", "begin", "--run", "AUD-MAX", "--max", 1, "--state-dir", state)[0] == 0
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, taken
    assert wiki(capsys, "review", "verdict", taken["path"], "verified", "--note", "ok", "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    # Triage route is 404 (disabled); taken == max satisfies concepts locally; end() succeeds.
    code, rep = wiki(capsys, "review", "end", "--run", "AUD-MAX", "--state-dir", state)
    assert code == 0 and rep["lease"]["released"] is True and "early_reason" not in rep, rep

    # Part B: next_concept exit 11 persists concepts_done and points to `review triage next --json` when pending empty.
    assert wiki(capsys, "review", "begin", "--run", "AUD-TRANS", "--max", 1, "--state-dir", state)[0] == 0
    code, taken2 = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, taken2
    assert wiki(capsys, "review", "verdict", taken2["path"], "verified", "--note", "ok", "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    code, stopped = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 11 and stopped["stopped"] == "budget", stopped
    assert stopped["next"] == "ai-wiki -b kb-a review triage next --json", stopped
    saved = json.loads((review_cli._folder(state, "AUD-TRANS") / "review.json").read_text(encoding="utf-8"))
    assert saved["concepts_done"] == "budget"
    # Taking a new concept later (e.g. raised max + new concept) clears stale concepts_done.
    push(gate, AI_STUDY, gate.read(AI_STUDY).replace("# Summary", "# Summary\n\nExtra line.", 1))
    saved["max"] = 5
    (review_cli._folder(state, "AUD-TRANS") / "review.json").write_text(json.dumps(saved), encoding="utf-8")
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 0
    saved = json.loads((review_cli._folder(state, "AUD-TRANS") / "review.json").read_text(encoding="utf-8"))
    assert "concepts_done" not in saved
    saved["concepts_done"] = "budget"

    # Part C: locally finished fast-path releases lease BEFORE _backlog() even if _backlog raises 524.
    saved["triage_done"] = "backlog_empty"
    (review_cli._folder(state, "AUD-TRANS") / "review.json").write_text(json.dumps(saved), encoding="utf-8")
    events: list[str] = []
    real_call = maint._call

    def spy_call(method, route, **kwargs):
        events.append(f"{method} {route}")
        if route == "/audit/backlog":
            raise maint.MaintError("GET /audit/backlog answered 524", status=524)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", spy_call)
    code, ended = wiki(capsys, "review", "end", "--run", "AUD-TRANS", "--state-dir", state)
    assert code == 0 and ended["lease"]["released"] is True and ended["backlog_remaining"] is None, ended
    assert events[0] == "DELETE /maint/lease/auditor", events

    # Part D: when NOT locally finished, a failing /audit/backlog fails closed (exit 2, lease kept).
    monkeypatch.setattr(maint, "_call", real_call)
    assert wiki(capsys, "review", "begin", "--run", "AUD-FAIL", "--max", 5, "--state-dir", state)[0] == 0

    def fail_backlog(method, route, **kwargs):
        if route == "/audit/backlog":
            raise maint.MaintError("GET /audit/backlog answered 524", status=524)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", fail_backlog)
    code, err = wiki(capsys, "review", "end", "--run", "AUD-FAIL", "--state-dir", state)
    assert code == 2 and "524" in err["error"] and "--early-reason" in err["error"], err
    assert M.active_lease(gate.writer, "auditor")["run"] == "AUD-FAIL"
    # Passing --early-reason releases lease cleanly even while /audit/backlog returns 524.
    code, forced = wiki(capsys, "review", "end", "--run", "AUD-FAIL", "--early-reason", "524 on backlog",
                        "--state-dir", state)
    assert code == 0 and forced["lease"]["released"] is True and forced["early_reason"] == "524 on backlog", forced


def test_review_end_allows_human_run_with_unfinished_backlog_and_pending(gate, capsys, monkeypatch) -> None:
    """`--as-human` runs are exempt from the premature-end guard and route exit 10/11 straight to review end."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    gate.connect("owner")
    state = gate.tmp / "owner-state"
    assert wiki(capsys, "review", "begin", "--run", "HUM-1", "--as-human", "--max", 10, "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "next", "--path", METRIC, "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "verdict", METRIC, "verified", "--note", "spot check", "--state-dir", state)[0] == 0
    # Even with unsubmitted verdict and unfinished backlog, --as-human can end cleanly,
    # and hitting budget on --as-human routes directly to `review end` (not `review triage next`).
    code, ended = wiki(capsys, "review", "end", "--run", "HUM-1", "--state-dir", state)
    assert code == 0 and ended["lease"]["released"] is True and ended["unsubmitted"] == [METRIC], ended
    assert wiki(capsys, "review", "begin", "--run", "HUM-2", "--as-human", "--max", 1, "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "next", "--path", METRIC, "--state-dir", state)[0] == 0
    code, hstop = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 11 and hstop["next"] == "ai-wiki -b kb-a review end --run HUM-2", hstop
    assert wiki(capsys, "review", "end", "--run", "HUM-2", "--state-dir", state)[0] == 0


def test_review_end_guard_filters_cooldown_own_corrections_and_honors_concept_deadline_and_naive_ts(
    gate, capsys, monkeypatch,
) -> None:
    """R1-1 & R1-3: `_check_end_guard` filters 12h-cooldown (`reviewable_at > now`) and own-run
    (`corrected_run == run`) corrections when `concepts_done` is unset, honors `now >= concept_deadline`
    before `deadline` without persisted `concepts_done`, and handles naive ISO timestamps without TypeError."""
    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"

    # 1. Produce an own-run correction in /audit/backlog (corrected_run=AUD-CORR, reviewable_at=+12h).
    assert wiki(capsys, "review", "begin", "--run", "AUD-CORR", "--max", 10, "--state-dir", state)[0] == 0
    code, taken = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0 and taken["path"] == AIO_AB, taken
    concept = Path(taken["concept"])
    concept.write_text(narrowed(concept.read_text(encoding="utf-8")), encoding="utf-8")
    assert wiki(capsys, "review", "verdict", AIO_AB, "corrected", "--note", "narrowed", "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    # Clear taken & omit concepts_done so _check_end_guard must call _reviewable_concept_count() live.
    rec_path = review_cli._folder(state, "AUD-CORR") / "review.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["taken"] = []
    rec.pop("concepts_done", None)
    rec_path.write_text(json.dumps(rec), encoding="utf-8")
    code, rep_own = wiki(capsys, "review", "end", "--run", "AUD-CORR", "--state-dir", state)
    assert code == 0 and rep_own["backlog_remaining"] == 1 and rep_own["lease"]["released"] is True, rep_own

    # 2. Another run before reviewable_at (12h cooldown) with concepts_done unset -> filtered to 0 -> allowed.
    assert wiki(capsys, "review", "begin", "--run", "AUD-COOL", "--max", 10, "--state-dir", state)[0] == 0
    code, rep_cool = wiki(capsys, "review", "end", "--run", "AUD-COOL", "--state-dir", state)
    assert code == 0 and rep_cool["backlog_remaining"] == 1 and rep_cool["lease"]["released"] is True, rep_cool

    # 3. Past 12h cooldown: another run MUST be refused, whereas the originating run (corrected_run == run) passes.
    later(monkeypatch, 13, review_cli)
    assert wiki(capsys, "review", "begin", "--run", "AUD-LATE", "--max", 10, "--state-dir", state)[0] == 0
    code, ref_late = wiki(capsys, "review", "end", "--run", "AUD-LATE", "--state-dir", state)
    assert code == 2 and ref_late["detail"]["concepts"]["reviewable_backlog"] == 1, ref_late
    # Naive ISO timestamp in corrupt/hand-edited review.json must not raise TypeError in _remaining_minutes.
    late_path = review_cli._folder(state, "AUD-LATE") / "review.json"
    late_rec = json.loads(late_path.read_text(encoding="utf-8"))
    late_rec["concept_deadline"] = "2099-12-13T12:00:00"
    late_rec["deadline"] = "2099-12-13"
    late_path.write_text(json.dumps(late_rec), encoding="utf-8")
    code, ref_naive = wiki(capsys, "review", "end", "--run", "AUD-LATE", "--state-dir", state)
    assert code == 2 and ref_naive["detail"]["code"] == "premature_end", ref_naive
    assert ref_naive["detail"]["concepts"]["remaining_minutes"] is None
    # Release AUD-LATE cleanly by expiring its deadline (no fabricated --early-reason bypass).
    late_rec["deadline"] = "2020-01-01T00:00:00Z"
    late_rec["concept_deadline"] = "2020-01-01T00:00:00Z"
    late_path.write_text(json.dumps(late_rec), encoding="utf-8")
    assert wiki(capsys, "review", "end", "--run", "AUD-LATE", "--state-dir", state)[0] == 0

    # Originating run AUD-CORR after 13h (reviewable_at <= now, but corrected_run == "AUD-CORR") still passes!
    assert wiki(capsys, "review", "begin", "--run", "AUD-CORR", "--max", 10, "--state-dir", state)[0] == 0
    rec_path = review_cli._folder(state, "AUD-CORR") / "review.json"
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["taken"] = []
    rec.pop("concepts_done", None)
    rec.pop("early_reason", None)
    rec_path.write_text(json.dumps(rec), encoding="utf-8")
    code, rep_same = wiki(capsys, "review", "end", "--run", "AUD-CORR", "--state-dir", state)
    assert code == 0 and rep_same["backlog_remaining"] == 1, rep_same

    # 4. concept_deadline reached (now >= concept_deadline, now < deadline) with concepts_done UNSET passes.
    start = datetime(2026, 12, 13, 4, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])
    assert wiki(capsys, "review", "begin", "--run", "AUD-CD", "--max", 10, "--deadline", "150m",
                "--triage-reserve", "30m", "--state-dir", state)[0] == 0
    clock["now"] = start + timedelta(minutes=125)  # past 120m concept_deadline, before 150m deadline
    code, rep_cd = wiki(capsys, "review", "end", "--run", "AUD-CD", "--state-dir", state)
    assert code == 0 and rep_cd["lease"]["released"] is True and rep_cd["backlog_remaining"] == 1, rep_cd


def test_review_early_reason_fault_lifecycle_recovery_and_live_faults(
    gate, capsys, monkeypatch,
) -> None:
    """2026-12-14 (0.3.69): fault receipts track real CLI/writer/I/O failures across verbs:
    (1) transient fault on `next` clears once a subsequent `next` succeeds;
    (2) `next` fault is preserved across a hygiene `submit` flush of pending verdicts;
    (3) `submit` exit 8 (TRANSIENT) records a fault that unlocks `--early-reason` even with pending verdicts,
        and clears when `submit` later drains pending cleanly;
    (4) direct `review end --early-reason` without prior fault succeeds when live `/audit/backlog` fails (no
        duplicate doomed call), and technical terms like 'SSL context' / 'TLS session' / 'rate limit 429' pass;
    (5) 403 PREFLIGHT on `submit` and OSError on `evidence` record faults."""
    from aiwiki.service import maint_state as M

    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nUpdated 1.", 1))
    push(gate, AI_STUDY, gate.read(AI_STUDY).replace("# Summary", "# Summary\n\nUpdated 2.", 1))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    real_call = maint._call
    real_submit = workspace.submit

    # (1) Transient 502 on `next` clears after subsequent `next` succeeds.
    assert wiki(capsys, "review", "begin", "--run", "AUD-REC", "--max", 10, "--state-dir", state)[0] == 0
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("GET /audit/backlog answered 502", status=502)) if r == "/audit/backlog"
        else real_call(m, r, **kw))
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 1
    monkeypatch.setattr(maint, "_call", real_call)
    rec_path = review_cli._folder(state, "AUD-REC") / "review.json"
    assert json.loads(rec_path.read_text(encoding="utf-8"))["active_fault"]["status"] == 502
    # Recover by taking a concept cleanly: active_fault clears, faults history stays.
    code, taken1 = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, taken1
    saved = json.loads(rec_path.read_text(encoding="utf-8"))
    assert "active_fault" not in saved and len(saved["faults"]) == 1
    # Now an --early-reason referencing the old recovered 502 MUST be refused.
    assert wiki(capsys, "review", "verdict", taken1["path"], "unverified", "--note", "n", "--state-dir", state)[0] == 0
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    code, ref_rec = wiki(capsys, "review", "end", "--run", "AUD-REC", "--early-reason", "earlier 502",
                         "--state-dir", state)
    assert code == 2 and ref_rec["detail"]["code"] == "early_reason_unverified", ref_rec
    assert ref_rec["detail"]["reason_rejected"] == "no_recorded_fault"

    # (2) `next` 524 fault is preserved across a hygiene `submit` flush of pending verdicts.
    code, taken2 = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, taken2
    assert wiki(capsys, "review", "verdict", taken2["path"], "unverified", "--note", "n2", "--state-dir", state)[0] == 0
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("GET /audit/backlog answered 524", status=524)) if r == "/audit/backlog"
        else real_call(m, r, **kw))
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 1
    monkeypatch.setattr(maint, "_call", real_call)
    # Flush the pending verdict cleanly: submit succeeds, but active_fault (verb='next') remains!
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    assert json.loads(rec_path.read_text(encoding="utf-8"))["active_fault"]["verb"] == "next"
    code, ok_flush = wiki(capsys, "review", "end", "--run", "AUD-REC",
                          "--early-reason", "SSL context / TLS session 524 timeout", "--state-dir", state)
    assert code == 0 and ok_flush["lease"]["released"] is True and ok_flush["early_fault"]["verb"] == "next", ok_flush

    # (3) `submit` exit 8 (TRANSIENT) records a fault, unlocks --early-reason with pending verdicts,
    #     and clears when `submit` later drains pending cleanly.
    push(gate, METRIC, gate.read(METRIC).replace("Updated 1.", "Updated 1b.", 1))
    push(gate, AI_STUDY, gate.read(AI_STUDY).replace("Updated 2.", "Updated 2b.", 1))
    assert wiki(capsys, "review", "begin", "--run", "AUD-SUB", "--max", 10, "--state-dir", state)[0] == 0
    code, t_sub = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, t_sub
    assert wiki(capsys, "review", "verdict", t_sub["path"], "unverified", "--note", "x", "--state-dir", state)[0] == 0
    monkeypatch.setattr(workspace, "submit", lambda *a, **kw: (502, {"detail": "bad gateway"}))
    code, sub_err = wiki(capsys, "review", "submit", "--state-dir", state)
    assert code == 8 and sub_err["pending"] == 1, sub_err
    sub_rec = json.loads((review_cli._folder(state, "AUD-SUB") / "review.json").read_text(encoding="utf-8"))
    assert sub_rec["active_fault"]["verb"] == "submit" and sub_rec["active_fault"]["code"] == 8
    assert sub_rec["active_fault"]["status"] == 502
    # Normal `review end` without --early-reason refuses (keeping lease) AND hints --early-reason since fault exists.
    code, ref_sub = wiki(capsys, "review", "end", "--run", "AUD-SUB", "--state-dir", state)
    assert code == 2 and ref_sub["detail"]["code"] == "unsubmitted_verdicts" and "--early-reason" in ref_sub["error"]
    # Recover submit cleanly -> active_fault clears -> --early-reason is refused again.
    monkeypatch.setattr(workspace, "submit", real_submit)
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 0
    assert "active_fault" not in json.loads(
        (review_cli._folder(state, "AUD-SUB") / "review.json").read_text(encoding="utf-8")
    )
    assert wiki(capsys, "review", "end", "--run", "AUD-SUB", "--early-reason", "submit 502",
                "--state-dir", state)[0] == 2
    # Now trigger 403 PREFLIGHT on submit -> fault recorded -> --early-reason with pending succeeds.
    code, t_sub2 = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, t_sub2
    assert wiki(capsys, "review", "verdict", t_sub2["path"], "unverified", "--note", "y", "--state-dir", state)[0] == 0
    monkeypatch.setattr(workspace, "submit", lambda *a, **kw: (403, {"detail": "scope revoked"}))
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 4
    monkeypatch.setattr(workspace, "submit", real_submit)
    code, end_403 = wiki(capsys, "review", "end", "--run", "AUD-SUB",
                         "--early-reason", "rate limit 429 or 403 scope revoked", "--state-dir", state)
    assert code == 0 and end_403["lease"]["released"] is True and end_403["unsubmitted"] == [t_sub2["path"]], end_403
    assert end_403["early_fault"]["verb"] == "submit" and end_403["early_fault"]["status"] == 403

    # (4) Direct `review end --early-reason` with no prior fault succeeds when live `/audit/backlog` fails,
    #     short-circuiting before `/audit/backlog/triage` (inside guard) and making no duplicate `/audit/backlog` call.
    assert wiki(capsys, "review", "begin", "--run", "AUD-LIVE", "--max", 10, "--state-dir", state)[0] == 0
    call_order: list[str] = []

    def fail_live(method, route, **kwargs):
        call_order.append(f"{method} {route}")
        if route == "/audit/backlog":
            raise maint.MaintError("GET /audit/backlog answered 524", status=524)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", fail_live)
    code, end_live = wiki(capsys, "review", "end", "--run", "AUD-LIVE", "--early-reason", "live 524 on backlog",
                          "--state-dir", state)
    monkeypatch.setattr(maint, "_call", real_call)
    assert code == 0 and end_live["lease"]["released"] is True and end_live["backlog_remaining"] is None, end_live
    assert end_live["early_fault"]["verb"] == "end" and end_live["early_fault"]["status"] == 524
    assert call_order.count("GET /audit/backlog") == 1, call_order
    # Lease releases right after the single failing /audit/backlog probe (no triage probe before DELETE).
    assert call_order[:2] == ["GET /audit/backlog", "DELETE /maint/lease/auditor"], call_order
    assert M.active_lease(gate.writer, "auditor") is None

    # (5) OSError in `review evidence` records a fault and unlocks --early-reason; budget excuses still rejected.
    push(gate, METRIC, gate.read(METRIC).replace("Updated 1b.", "Updated 1c.", 1))
    push(gate, AI_STUDY, gate.read(AI_STUDY).replace("Updated 2b.", "Updated 2c.", 1))
    assert wiki(capsys, "review", "begin", "--run", "AUD-IO", "--max", 10, "--state-dir", state)[0] == 0
    code, t_io = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, t_io
    monkeypatch.setattr(review_cli, "_related", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk I/O error")))
    assert wiki(capsys, "review", "evidence", t_io["path"], "--state-dir", state)[0] == 1
    assert wiki(capsys, "review", "end", "--run", "AUD-IO", "--early-reason", "execution budget exhausted",
                "--state-dir", state)[0] == 2
    assert wiki(capsys, "review", "end", "--run", "AUD-IO", "--early-reason", "context window full",
                "--state-dir", state)[0] == 2
    assert wiki(capsys, "review", "end", "--run", "AUD-IO", "--early-reason", "篇幅受限无法继续",
                "--state-dir", state)[0] == 2
    code, end_io = wiki(capsys, "review", "end", "--run", "AUD-IO", "--early-reason", "disk I/O error in evidence",
                        "--state-dir", state)
    assert code == 0 and end_io["lease"]["released"] is True and end_io["early_fault"]["verb"] == "evidence", end_io


def test_review_early_reason_handles_workspace_archive_http400_resume_and_save_errors(
    gate, capsys, monkeypatch,
) -> None:
    """R1-1..R1-4 regression coverage:
    - R1-1: damaged workspace.json (`WorkspaceError` default code=USAGE) and corrupt archive (`tarfile.ReadError`)
      record active_fault and unlock `--early-reason` without raw traceback;
    - R1-2: HTTP 400 (`MaintError` code=USAGE, status=400) from `/audit/backlog` records active_fault;
    - R1-3: `end()` and resumed `review begin --run <id>` clear stale `active_fault` (keeping `faults` history);
    - R1-4: `submit()` extracts `answer['error']`, and `end()` still releases the lease if `_save` raises OSError."""
    import tarfile

    from aiwiki.service import maint_state as M

    tools = gate.tmp / "bin"
    tools.mkdir()
    (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (tools / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    push(gate, METRIC, gate.read(METRIC).replace("# Summary", "# Summary\n\nR1 test 1.", 1))
    push(gate, AI_STUDY, gate.read(AI_STUDY).replace("# Summary", "# Summary\n\nR1 test 2.", 1))
    gate.connect("auditor")
    state = gate.tmp / "auditor-state"
    real_call = maint._call
    real_pull = workspace.pull
    real_submit = workspace.submit

    # R1-1a: damaged .ai-wiki/workspace.json raises WorkspaceError(code=USAGE=2) -> must record fault & unlock end.
    code, begun = wiki(capsys, "review", "begin", "--run", "AUD-WS", "--max", 10, "--state-dir", state)
    assert code == 0, begun
    ws_meta = Path(begun["workspace"]) / workspace.META / "workspace.json"
    ws_meta.write_text("{corrupt", encoding="utf-8")
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 2
    saved_ws = json.loads((review_cli._folder(state, "AUD-WS") / "review.json").read_text(encoding="utf-8"))
    assert saved_ws["active_fault"]["verb"] == "next" and saved_ws["active_fault"]["code"] == 2
    code, end_ws = wiki(capsys, "review", "end", "--run", "AUD-WS", "--early-reason", "workspace.json corrupted",
                        "--state-dir", state)
    assert code == 0 and end_ws["lease"]["released"] is True and end_ws["early_fault"]["verb"] == "next", end_ws
    # R1-3a: end() cleared active_fault while keeping early_fault & faults history.
    saved_ws_after = json.loads((review_cli._folder(state, "AUD-WS") / "review.json").read_text(encoding="utf-8"))
    assert "active_fault" not in saved_ws_after and saved_ws_after["early_fault"]["verb"] == "next"

    # R1-1b: truncated/corrupt workspace archive (tarfile.ReadError) records fault & returns clean JSON exit 1.
    assert wiki(capsys, "review", "begin", "--run", "AUD-TAR", "--max", 10, "--state-dir", state)[0] == 0
    push(gate, METRIC, gate.read(METRIC).replace("R1 test 1.", "R1 test 1b.", 1))
    monkeypatch.setattr(workspace, "pull", lambda *a, **kw: (_ for _ in ()).throw(tarfile.ReadError("truncated tar")))
    code, tar_err = wiki(capsys, "review", "next", "--state-dir", state)
    monkeypatch.setattr(workspace, "pull", real_pull)
    assert code == 1 and "truncated tar" in tar_err["error"], tar_err
    code, end_tar = wiki(capsys, "review", "end", "--run", "AUD-TAR", "--early-reason", "corrupt workspace tarball",
                         "--state-dir", state)
    assert code == 0 and end_tar["lease"]["released"] is True and end_tar["early_fault"]["verb"] == "next", end_tar

    # R1-2: HTTP 400 (code=USAGE, status=400) from /audit/backlog records fault in both `next` and live `end`.
    assert wiki(capsys, "review", "begin", "--run", "AUD-400", "--max", 10, "--state-dir", state)[0] == 0

    def fail_400(method, route, **kwargs):
        if route == "/audit/backlog":
            raise maint.MaintError("GET /audit/backlog answered 400: bad proxy header", review_cli.USAGE, status=400)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", fail_400)
    code, end_400 = wiki(capsys, "review", "end", "--run", "AUD-400", "--early-reason", "writer 400 proxy error",
                         "--state-dir", state)
    monkeypatch.setattr(maint, "_call", real_call)
    assert code == 0 and end_400["lease"]["released"] is True and end_400["early_fault"]["status"] == 400, end_400

    # R1-3b: Attempt 1 crashes with active_fault on disk -> Attempt 2 resumes same --run via `review begin` ->
    # begin proves workspace & backlog healthy and clears stale active_fault -> --early-reason is refused!
    assert wiki(capsys, "review", "begin", "--run", "AUD-RES", "--max", 10, "--state-dir", state)[0] == 0
    monkeypatch.setattr(maint, "_call", fail_400)
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 2
    monkeypatch.setattr(maint, "_call", real_call)
    res_path = review_cli._folder(state, "AUD-RES") / "review.json"
    assert json.loads(res_path.read_text(encoding="utf-8"))["active_fault"]["status"] == 400
    assert wiki(capsys, "review", "begin", "--run", "AUD-RES", "--max", 10, "--state-dir", state)[0] == 0
    res_after = json.loads(res_path.read_text(encoding="utf-8"))
    assert "active_fault" not in res_after and len(res_after["faults"]) == 1
    assert wiki(capsys, "review", "end", "--run", "AUD-RES", "--early-reason", "stale 400",
                "--state-dir", state)[0] == 2

    # R1-4: submit() extracts answer['error'], and end() still releases lease even if _save raises OSError.
    code, t_r4 = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, t_r4
    assert wiki(capsys, "review", "verdict", t_r4["path"], "unverified", "--note", "z", "--state-dir", state)[0] == 0
    monkeypatch.setattr(workspace, "submit", lambda *a, **kw: (None, {"error": "connection reset by peer"}))
    assert wiki(capsys, "review", "submit", "--state-dir", state)[0] == 8
    monkeypatch.setattr(workspace, "submit", real_submit)
    saved_r4 = json.loads(res_path.read_text(encoding="utf-8"))
    assert "connection reset by peer" in saved_r4["active_fault"]["error"]
    real_save = review_cli._save
    monkeypatch.setattr(review_cli, "_save", lambda *a, **kw: (_ for _ in ()).throw(OSError("read-only fs")))
    code, end_ro = wiki(capsys, "review", "end", "--run", "AUD-RES", "--early-reason", "connection reset",
                        "--state-dir", state)
    monkeypatch.setattr(review_cli, "_save", real_save)
    assert code == 0 and end_ro["lease"]["released"] is True and M.active_lease(gate.writer, "auditor") is None, end_ro

    # R1-3c: Normal `review end` (without --early-reason, e.g. after deadline) also clears stale active_fault.
    assert wiki(capsys, "review", "begin", "--run", "AUD-END-CLR", "--max", 1, "--state-dir", state)[0] == 0
    clr_path = review_cli._folder(state, "AUD-END-CLR") / "review.json"
    monkeypatch.setattr(maint, "_call", fail_400)
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 2
    monkeypatch.setattr(maint, "_call", real_call)
    assert json.loads(clr_path.read_text(encoding="utf-8"))["active_fault"]["status"] == 400
    clr_data = json.loads(clr_path.read_text(encoding="utf-8"))
    clr_data["concepts_done"] = "deadline"
    clr_data["triage_done"] = "deadline"
    clr_path.write_text(json.dumps(clr_data), encoding="utf-8")
    code, end_clr = wiki(capsys, "review", "end", "--run", "AUD-END-CLR", "--state-dir", state)
    assert code == 0 and end_clr["lease"]["released"] is True, end_clr
    assert "active_fault" not in json.loads(clr_path.read_text(encoding="utf-8"))

    # R2-1: If DELETE /maint/lease/auditor fails during `review end --early-reason`, keep active_fault
    # and the current-<bundle>.json pointer intact so retrying `review end --early-reason` after recovery works.
    assert wiki(capsys, "review", "begin", "--run", "AUD-DEL", "--max", 10, "--state-dir", state)[0] == 0
    del_path = review_cli._folder(state, "AUD-DEL") / "review.json"
    ptr_path = review_cli._pointer(state, "kb-a")
    assert ptr_path.is_file()
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("GET /audit/backlog answered 524", status=524)) if r == "/audit/backlog"
        else real_call(m, r, **kw))
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 1
    # First end attempt: DELETE /maint/lease/auditor hits 524 during the same outage.
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("DELETE /maint/lease/auditor answered 524", status=524))
        if m == "DELETE" and r == "/maint/lease/auditor" else real_call(m, r, **kw))
    code, end_fail = wiki(capsys, "review", "end", "--run", "AUD-DEL", "--early-reason", "writer 524",
                          "--state-dir", state)
    assert code == 0 and end_fail["lease"]["released"] is False, end_fail
    saved_del = json.loads(del_path.read_text(encoding="utf-8"))
    assert saved_del["active_fault"]["verb"] == "end" and saved_del["active_fault"]["status"] == 524
    assert len(saved_del["faults"]) == 2
    assert ptr_path.is_file() and json.loads(ptr_path.read_text(encoding="utf-8"))["run"] == "AUD-DEL"
    # Second attempt with a local USAGE DELETE error (status=None): still keeps existing active_fault & pointer.
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("local config error", review_cli.USAGE, status=None))
        if m == "DELETE" and r == "/maint/lease/auditor" else real_call(m, r, **kw))
    code, end_usage = wiki(capsys, "review", "end", "--run", "AUD-DEL", "--early-reason", "writer 524",
                           "--state-dir", state)
    assert code == 0 and end_usage["lease"]["released"] is False, end_usage
    saved_del2 = json.loads(del_path.read_text(encoding="utf-8"))
    assert saved_del2["active_fault"]["status"] == 524 and len(saved_del2["faults"]) == 2
    assert ptr_path.is_file()
    # Writer recovers: retrying `review end --early-reason` succeeds, clears active_fault, and unlinks pointer!
    monkeypatch.setattr(maint, "_call", real_call)
    code, end_retry = wiki(capsys, "review", "end", "--run", "AUD-DEL", "--early-reason", "writer 524",
                           "--state-dir", state)
    assert code == 0 and end_retry["lease"]["released"] is True and M.active_lease(gate.writer, "auditor") is None
    assert "active_fault" not in json.loads(del_path.read_text(encoding="utf-8"))
    assert not ptr_path.exists()

    # R2-2: Read-only state filesystem (both _save and pointer.unlink raise OSError) still exits 0 and releases lease.
    assert wiki(capsys, "review", "begin", "--run", "AUD-RO2", "--max", 10, "--state-dir", state)[0] == 0
    monkeypatch.setattr(maint, "_call", lambda m, r, **kw: (_ for _ in ()).throw(
        maint.MaintError("GET /audit/backlog answered 502 Bearer ghp_1234567890abcdef1234567890abcdef1234", status=502))
        if r == "/audit/backlog" else real_call(m, r, **kw))
    assert wiki(capsys, "review", "next", "--state-dir", state)[0] == 1
    monkeypatch.setattr(maint, "_call", real_call)
    ro2_saved = json.loads((review_cli._folder(state, "AUD-RO2") / "review.json").read_text(encoding="utf-8"))
    assert "ghp_1234567890abcdef1234567890abcdef1234" not in ro2_saved["active_fault"]["error"]
    real_unlink = Path.unlink

    def fail_ptr_unlink(self, *args, **kwargs):
        if self == review_cli._pointer(state, "kb-a"):
            raise OSError("read-only pointer fs")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(review_cli, "_save", lambda *a, **kw: (_ for _ in ()).throw(OSError("read-only fs")))
    monkeypatch.setattr(Path, "unlink", fail_ptr_unlink)
    try:
        code, end_ro2 = wiki(capsys, "review", "end", "--run", "AUD-RO2", "--early-reason", "writer 502",
                             "--state-dir", state)
    finally:
        monkeypatch.setattr(review_cli, "_save", real_save)
        monkeypatch.setattr(Path, "unlink", real_unlink)
    assert code == 0 and end_ro2["lease"]["released"] is True and M.active_lease(gate.writer, "auditor") is None

    # R2-3: Post-commit best-effort workspace.pull archive error (TarError) does not turn committed submit into exit 1.
    # Also verify WAIO-10788 exact English excuse is blocked as non_fault_excuse.
    assert wiki(capsys, "review", "begin", "--run", "AUD-PULL", "--max", 10, "--state-dir", state)[0] == 0
    code, ref_en = wiki(
        capsys, "review", "end", "--run", "AUD-PULL",
        "--early-reason", "Current agent execution budget exhausted before concept review limit",
        "--state-dir", state,
    )
    assert code == 2 and ref_en["detail"]["code"] == "early_reason_unverified"
    assert ref_en["detail"]["reason_rejected"] == "non_fault_excuse"
    code, t_pull = wiki(capsys, "review", "next", "--state-dir", state)
    assert code == 0, t_pull
    assert wiki(capsys, "review", "verdict", t_pull["path"], "unverified", "--note", "p", "--state-dir", state)[0] == 0
    monkeypatch.setattr(workspace, "pull", lambda *a, **kw: (_ for _ in ()).throw(tarfile.ReadError("truncated gzip")))
    code, sub_pull = wiki(capsys, "review", "submit", "--state-dir", state)
    monkeypatch.setattr(workspace, "pull", real_pull)
    assert code == 0 and len(sub_pull["reviews"]) == 1 and sub_pull["pending"] == 0, sub_pull
    pull_rec = json.loads((review_cli._folder(state, "AUD-PULL") / "review.json").read_text(encoding="utf-8"))
    pull_rec["concepts_done"] = "deadline"
    pull_rec["triage_done"] = "deadline"
    (review_cli._folder(state, "AUD-PULL") / "review.json").write_text(json.dumps(pull_rec), encoding="utf-8")
    assert wiki(capsys, "review", "end", "--run", "AUD-PULL", "--state-dir", state)[0] == 0
