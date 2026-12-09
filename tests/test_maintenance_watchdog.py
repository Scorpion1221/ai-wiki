"""Maintenance watchdog: replays recorded production data (Multica runs/issues/timelines and
writer job receipts) and checks alerting, exit codes and Feishu deduplication."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import threading
import types
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from aiwiki.service import maint_state as M

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "maintenance_watchdog.py"
FIXTURES = ROOT / "tests" / "fixtures" / "maintenance_watchdog"
SNAPSHOT = FIXTURES / "multica_snapshot_20260923.json"
READ_ONLY = {("autopilot", "runs"), ("autopilot", "get"), ("issue", "list"), ("issue", "get"), ("issue", "timeline")}
REPLAY = ["--runs-limit", "100", "--checkpoint-key", "ai_wiki_incremental_checkpoint_v4",
          "--checkpoint-key", "ai_wiki_incremental_checkpoint_v3"]


def run(*args: str, env: dict | None = None) -> tuple[int, dict]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("AIWIKI_WATCHDOG_")}
    if "--bundle" in args and "--min-free-gb" not in args:
        args = (*args, "--min-free-gb", "0")  # the test host's own free space is not under test
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True,
                          env={**base, **(env or {})}, timeout=120)
    assert proc.stdout, proc.stderr
    return proc.returncode, json.loads(proc.stdout)


def multica_bin(snapshot: Path = SNAPSHOT) -> str:
    return shlex.join([sys.executable, str(FIXTURES / "fake_multica.py"), str(snapshot)])


def load_watchdog():
    spec = importlib.util.spec_from_file_location("maintenance_watchdog", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def keys(result: dict) -> set[str]:
    return {a["key"] for a in result["alerts"]}


def iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Multica: historical replay of production data --------------------------------------------

RUN_146 = "latest_run_failed:0972f9a4-2792-401e-9b1a-feb5febf5a1e"
RUN_499 = "latest_run_failed:01a0a6a7-d34d-7548-aff4-ce9d56875037"
RUN_559 = "latest_run_failed:01a0c068-03b5-70a2-a68c-a28623e43d13"
STUCK_499 = "issue_stuck:01a0a6a7-d356-7134-9d86-f970cc471e1d:in_progress"
STUCK_512 = "issue_stuck:01a0abce-41ea-7886-bb8c-77da80785671:todo"
STUCK_545 = "issue_stuck:01a0b61b-169e-78e1-a6b5-8d7641bcf205:todo"
RUN_STUCK_545 = "run_stuck:01a0b61b-1695-74ef-b093-e3bbf6c3aa0f"


# 07:00 and 08:00 Asia/Shanghai on the mornings the diagnosis says should have paged someone.
@pytest.mark.parametrize(("now", "expected"), [
    # WAIO-146: 08-18 run blocked (audit c5a7bd974164 hit the 900s timeout); 9-day freeze began.
    ("2026-08-18T23:00:00Z", {RUN_146}),
    ("2026-08-19T00:00:00Z", {RUN_146}),
    # WAIO-499: "Selected model is at capacity"; the issue was then orphaned in in_progress.
    ("2026-09-15T23:00:00Z", {RUN_499}),
    ("2026-09-16T00:00:00Z", {RUN_499, STUCK_499}),
    # WAIO-545 never left todo (9Router gave the agent no tools); 499/512 were already orphaned.
    ("2026-09-18T23:00:00Z", {STUCK_499, STUCK_512}),
    ("2026-09-19T00:00:00Z", {STUCK_499, STUCK_512, STUCK_545, RUN_STUCK_545}),
    # WAIO-559: ingest 02325bea5bc3 failed validation; the ledger deadlock began.
    ("2026-09-20T23:00:00Z", {RUN_559, STUCK_499, STUCK_512, STUCK_545, RUN_STUCK_545}),
    ("2026-09-21T00:00:00Z", {RUN_559, STUCK_499, STUCK_512, STUCK_545, RUN_STUCK_545}),
])
def test_replay_alerts_on_mornings_that_needed_a_human(now: str, expected: set[str]) -> None:
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", now, *REPLAY)
    assert (code, keys(result), result["errors"]) == (1, expected, [])


@pytest.mark.parametrize("now", [
    "2026-08-17T23:00:00Z", "2026-08-28T23:00:00Z", "2026-09-12T23:00:00Z",
    "2026-09-13T23:00:00Z", "2026-09-14T23:00:00Z",
])
def test_replay_is_quiet_on_healthy_mornings(now: str) -> None:
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", now, *REPLAY)
    assert (code, result["alerts"], result["errors"]) == (0, [], [])
    assert result["checks"]["multica"]["latest_run"]["status"] == "completed"
    assert result["checks"]["multica"]["checkpoint"]["age_hours"] < 3


@pytest.mark.parametrize(("now", "issue"), [
    ("2026-09-20T12:00:00Z", "WAIO-547"),  # 09-19 run failed; checkpoint written 09-20T10:35:37Z
    ("2026-09-10T13:00:00Z", "WAIO-427"),  # 09-09 run failed; checkpoint written 09-10T12:40:32Z
])
def test_failed_run_recovered_by_a_later_checkpoint_does_not_alert(now: str, issue: str) -> None:
    _code, result = run("--multica", "--multica-bin", multica_bin(), "--now", now, *REPLAY)
    facts = result["checks"]["multica"]
    assert facts["latest_run"]["status"] == "failed"
    assert facts["checkpoint"]["issue"] == issue
    assert not any(k.startswith("latest_run_failed") for k in keys(result))


def test_replay_reports_the_august_checkpoint_freeze() -> None:
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", "2026-08-22T00:00:00Z", *REPLAY)
    assert code == 1
    assert "checkpoint_stale:2026-08-17T21:10:10Z" in keys(result)
    assert result["checks"]["multica"]["checkpoint"] == {
        "key": "ai_wiki_incremental_checkpoint_v3", "issue": "WAIO-143",
        "completed_at": "2026-08-17T21:10:10Z", "age_hours": 98.8,
    }


def test_snapshot_state_at_capture_time_and_calls_are_read_only(tmp_path: Path) -> None:
    log = tmp_path / "calls.jsonl"
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", "2026-09-23T19:03:07Z",
                       env={"FAKE_MULTICA_LOG": str(log)})
    assert code == 1
    assert keys(result) == {
        "checkpoint_stale:2026-09-20T10:35:37Z",
        "issue_stuck:01a0a6a7-d356-7134-9d86-f970cc471e1d:in_progress",  # WAIO-499
        "issue_stuck:01a0abce-41ea-7886-bb8c-77da80785671:todo",  # WAIO-512
        "issue_stuck:01a0b61b-169e-78e1-a6b5-8d7641bcf205:todo",  # WAIO-545
        "run_stuck:01a0b61b-1695-74ef-b093-e3bbf6c3aa0f",
        "latest_run_failed:01a0cab4-a405-7cfd-baff-8dbcdfb7ac69",  # WAIO-587
    }
    assert result["checks"]["multica"]["checkpoint"]["issue"] == "WAIO-547"
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    assert {tuple(c[:2]) for c in calls} <= READ_ONLY
    assert sum(c[:2] == ["issue", "list"] for c in calls) == 3  # 49 issues, 20 per page
    # Timelines are only needed for issues that could be stuck (todo/in_progress now).
    assert sum(c[:2] == ["issue", "timeline"] for c in calls) == 3


def test_reassigned_run_issue_is_fetched_individually(tmp_path: Path) -> None:
    snapshot = json.loads(SNAPSHOT.read_text())
    target = next(i for i in snapshot["issues"] if i["identifier"] == "WAIO-547")
    target["_reassigned"] = True
    path = tmp_path / "snapshot.json"
    path.write_text(json.dumps(snapshot))
    log = tmp_path / "calls.jsonl"
    _code, result = run("--multica", "--multica-bin", multica_bin(path), "--now", "2026-09-23T19:03:07Z",
                        env={"FAKE_MULTICA_LOG": str(log)})
    assert result["checks"]["multica"]["checkpoint"]["issue"] == "WAIO-547"
    assert ["issue", "get", target["id"], "--output", "json"] in [json.loads(x) for x in log.read_text().splitlines()]


def test_without_a_checkpoint_the_multica_side_still_watches_runs_and_issues() -> None:
    """The final state: the curating maintainer writes no v4 checkpoint (its cursors live on the
    writer), so --no-checkpoint drops only the checkpoint checks; failed and stuck runs still page."""
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", "2026-09-23T19:03:07Z",
                       "--no-checkpoint")
    assert (code, result["checks"]["multica"]["checkpoint"], result["errors"]) == (1, None, [])
    assert keys(result) == {STUCK_499, STUCK_512, STUCK_545, RUN_STUCK_545,
                            "latest_run_failed:01a0cab4-a405-7cfd-baff-8dbcdfb7ac69"}  # WAIO-587
    code, result = run("--multica", "--multica-bin", multica_bin(), "--now", "2026-09-13T23:00:00Z",
                       "--no-checkpoint")
    assert (code, result["alerts"], result["errors"]) == (0, [], [])
    both = subprocess.run([sys.executable, str(SCRIPT), "--multica", "--no-checkpoint", "--checkpoint-key", "k"],
                          capture_output=True, text=True, timeout=60)
    assert both.returncode == 2 and "exclude each other" in both.stderr


def test_unreachable_multica_is_an_error_not_healthy() -> None:
    code, result = run("--multica", "--multica-bin", shlex.join([sys.executable, "-c", "raise SystemExit(3)"]))
    assert code == 2
    assert result["status"] == "error"
    assert result["errors"][0]["check"] == "multica"
    assert result["notify"]["fingerprint"]  # a blind watchdog must still be able to page


# --- maintain ledger --------------------------------------------------------------------------


def write_ledger(tmp_path: Path, now: datetime) -> Path:
    """The 2026-09-23 ledger shape: old versions stuck behind real failed receipts, newer
    versions of the same identities blocked with no attempt, plus the new contract statuses."""
    jobs = {j["id"]: j for j in json.loads((FIXTURES / "writer_jobs_20260923.json").read_text())["jobs"]}
    frozen = tmp_path / "sources"
    frozen.mkdir()

    def evidence(name: str, mtime: datetime) -> str:
        path = frozen / name
        path.write_text(name)
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
        return str(path)

    old = now - timedelta(days=5)
    state = {"version": 1, "endpoint": "https://writer.invalid", "bundle": "solvely-wiki", "sources": [
        {"identity": "solvely/daily/done-source", "sha256": "d" * 64, "status": "done",
         "ingest": [jobs["6f4b6f97e4b2"]], "audit": [jobs["f7dddac6e389"]]},
        {"identity": "solvely/daily/experiment-measurement-20260920", "sha256": jobs["02325bea5bc3"]["sha256"],
         "status": "pending", "path": evidence("em-old", old), "error": "ingest requires repair",
         "ingest": [jobs["02325bea5bc3"], jobs["a658b12f157b"]], "audit": []},
        {"identity": "solvely/daily/h5-checkout-recovery-20260920", "sha256": jobs["3399e2a8cea8"]["sha256"],
         "status": "pending", "path": evidence("h5-old", old), "ingest": [jobs["3399e2a8cea8"]], "audit": []},
        {"identity": "solvely/daily/h5-checkout-recovery-20260920", "sha256": "e" * 64, "status": "pending",
         "path": evidence("h5-new", now - timedelta(hours=10)), "ingest": [], "audit": [],
         "error": "an earlier version of this source is unfinished"},
        {"identity": "solvely/daily/broken", "sha256": "f" * 64, "status": "needs_repair",
         "path": evidence("broken", now - timedelta(hours=2)), "error": "auth: 401", "ingest": [], "audit": []},
        {"identity": "solvely/daily/replaced", "sha256": "a" * 64, "status": "superseded",
         "path": evidence("replaced", old), "ingest": [], "audit": []},
    ]}
    path = tmp_path / "state.json"
    path.write_text(json.dumps(state))
    return path


def test_ledger_flags_stale_pending_and_needs_repair(tmp_path: Path) -> None:
    now = datetime(2026, 9, 23, 19, 0, tzinfo=UTC)
    write_ledger(tmp_path, now)
    code, result = run("--ledger", str(tmp_path), "--now", iso(now))  # a state directory works too
    assert code == 1
    assert keys(result) == {
        "ledger_pending_stale:solvely/daily/experiment-measurement-20260920@95498733626b",
        "ledger_pending_stale:solvely/daily/h5-checkout-recovery-20260920@1fcfb67cec6e",
        "ledger_needs_repair:solvely/daily/broken@ffffffffffff",
    }
    facts = result["checks"]["ledger"]
    assert facts["counts"] == {"done": 1, "pending": 3, "needs_repair": 1, "superseded": 1}
    by_sha = {row["sha256"]: row for row in facts["open"]}
    # Age comes from the frozen evidence (5 days) since it predates the first job 02325bea5bc3.
    assert by_sha["95498733626b"]["age_hours"] == 120.0
    assert by_sha["eeeeeeeeeeee"]["age_hours"] == 10.0  # blocked newer version, still within 48h
    assert by_sha["95498733626b"]["error"] == "ingest requires repair"


def test_ledger_age_falls_back_to_first_job_when_evidence_is_missing(tmp_path: Path) -> None:
    now = datetime(2026, 9, 23, 19, 0, tzinfo=UTC)
    path = write_ledger(tmp_path, now)
    for evidence in (tmp_path / "sources").iterdir():
        evidence.unlink()
    _code, result = run("--ledger", str(path), "--now", iso(now))
    rows = {row["sha256"]: row for row in result["checks"]["ledger"]["open"]}
    assert rows["95498733626b"]["since"] == "2026-09-20T20:07:11Z"  # 02325bea5bc3 created
    assert rows["eeeeeeeeeeee"]["age_hours"] is None
    assert "ledger_pending_stale:solvely/daily/h5-checkout-recovery-20260920@eeeeeeeeeeee" not in keys(result)


def test_unreadable_ledger_is_an_error(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text("{not json")
    code, result = run("--ledger", str(tmp_path / "state.json"))
    assert code == 2
    assert result["errors"][0]["check"] == "ledger"


# --- writer host ------------------------------------------------------------------------------


def make_bundle(tmp_path: Path, committed_at: str, jobs: list[dict]) -> Path:
    bundle = tmp_path / "solvely-wiki"
    (bundle / ".okf" / "jobs").mkdir(parents=True)
    (bundle / "SCHEMA.md").write_text("# schema\n")
    env = {**os.environ, "GIT_AUTHOR_DATE": committed_at, "GIT_COMMITTER_DATE": committed_at}
    for args in (["init", "-q"], ["add", "SCHEMA.md"],
                 ["-c", "user.name=t", "-c", "user.email=t@local", "commit", "-qm", "audit: ingest 6f4b6f97e4b2"]):
        subprocess.run(["git", "-C", str(bundle), *args], check=True, env=env)
    for job in jobs:
        (bundle / ".okf" / "jobs" / f"{job['id']}.json").write_text(json.dumps(job))
    return bundle


def real_jobs() -> list[dict]:
    return json.loads((FIXTURES / "writer_jobs_20260923.json").read_text())["jobs"]


def test_writer_failures_resolved_by_later_attempts_do_not_alert(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, "2026-09-23T17:42:15Z", real_jobs())
    code, result = run("--bundle", str(bundle), "--now", "2026-09-23T19:00:00Z")
    # Only 3399e2a8cea8 (09-20, h5-checkout-recovery, never retried) is still unresolved.
    assert (code, keys(result)) == (1, {"job_failed:solvely-wiki:3399e2a8cea8"})
    facts = result["checks"]["writer:solvely-wiki"]
    assert {row["id"]: row["resolved_by"] for row in facts["failed_in_window"]} == {
        "a658b12f157b": "6f4b6f97e4b2",  # same sha retried and done
        "71ea85ca9c20": "f7dddac6e389",  # same parent audited and done
        "e94c8b707aea": "f7dddac6e389",
    }
    assert facts["last_commit"]["age_hours"] == 1.3
    assert facts["status_counts"] == {"failed": 5, "done": 2}


def test_newer_version_of_the_same_identity_resolves_an_old_failure(tmp_path: Path) -> None:
    # 2026-09-24: maintain superseded 3399e2a8cea8 (h5 old bytes) and ingested the newer
    # version as f45f96502984 under the same identity; the old failure is no longer actionable.
    newer = {"id": "f45f96502984", "kind": "ingest", "status": "done",
             "title": "solvely/daily/h5-checkout-recovery-20260920", "sha256": "c8ccdc14" + "0" * 56,
             "created": "2026-09-24T04:54:26Z", "finished": "2026-09-24T05:04:29Z"}
    other = {"id": "0000aaaa0000", "kind": "ingest", "status": "done", "title": "another/identity",
             "sha256": "d" * 64, "created": "2026-09-24T05:00:00Z", "finished": "2026-09-24T05:05:00Z"}
    jobs = real_jobs()
    bundle = make_bundle(tmp_path, "2026-09-24T05:04:30Z", jobs + [other])
    code, result = run("--bundle", str(bundle), "--now", "2026-09-24T06:00:00Z")
    assert "job_failed:solvely-wiki:3399e2a8cea8" in keys(result)  # a different identity resolves nothing
    bundle = make_bundle(tmp_path / "b", "2026-09-24T05:04:30Z", jobs + [newer])
    code, result = run("--bundle", str(bundle), "--now", "2026-09-24T06:00:00Z")
    assert "job_failed:solvely-wiki:3399e2a8cea8" not in keys(result)


def test_repacked_changeset_retry_resolves_failed_job_by_work_items(tmp_path: Path) -> None:
    # 2026-12-01 production shape: two changeset ingests for it_f4154ea88ece failed with no title;
    # a later run repacked the same work item with a new sha256 and succeeded.
    failed_1 = {"id": "f1b57143b3a2", "kind": "ingest", "status": "failed",
                "sha256": "6cf5a515" + "0" * 56, "work_items": ["it_f4154ea88ece"],
                "created": "2026-12-01T07:10:34Z", "finished": "2026-12-01T07:10:34Z",
                "failure": {"class": "internal"}, "error": "working tree is not clean before curation"}
    failed_2 = {**failed_1, "id": "0b0fe5ed67eb",
                "created": "2026-12-01T07:10:59Z", "finished": "2026-12-01T07:10:59Z"}
    retried = {"id": "472328efffe8", "kind": "ingest", "status": "done",
               "sha256": "5b357ce1" + "0" * 56, "work_items": ["it_f4154ea88ece"],
               "created": "2026-12-01T09:28:44Z", "finished": "2026-12-01T09:29:28Z"}
    bundle = make_bundle(tmp_path, "2026-12-01T07:00:00Z", [failed_1, failed_2, retried])

    # Before the retry was created, both failures still alert.
    code, before = run("--bundle", str(bundle), "--now", "2026-12-01T08:00:00Z")
    assert (code, keys(before)) == (
        1, {"job_failed:solvely-wiki:f1b57143b3a2", "job_failed:solvely-wiki:0b0fe5ed67eb"})

    # Once the repacked retry exists, both failures resolve (within 24h listing and days later inside 168h).
    code, after = run("--bundle", str(bundle), "--now", "2026-12-01T23:00:00Z")
    assert (code, keys(after)) == (0, set())
    assert {row["id"]: row["resolved_by"] for row in after["checks"]["writer:solvely-wiki"]["failed_in_window"]} == {
        "f1b57143b3a2": "472328efffe8", "0b0fe5ed67eb": "472328efffe8"}

    code, days_later = run("--bundle", str(bundle), "--now", "2026-12-05T23:00:00Z", "--commit-max-age-hours", "200")
    assert (code, keys(days_later)) == (0, set())

    # A later superset batch or in-flight (queued/running) ingest also resolves the failed item,
    # including jobs omitting kind (which defaults to ingest).
    for status in ("queued", "running"):
        superset = {"id": f"retry_{status}", "status": status,
                    "sha256": "99999999" + "0" * 56, "work_items": ["it_other", "it_f4154ea88ece"],
                    "created": "2026-12-01T09:00:00Z"}
        failed_no_kind = {k: v for k, v in failed_1.items() if k != "kind"}
        b = make_bundle(tmp_path / status, "2026-12-01T09:00:00Z", [failed_no_kind, superset])
        code, res = run("--bundle", str(b), "--now", "2026-12-01T09:30:00Z")
        assert (code, keys(res)) == (0, set())
        assert {r["id"]: r["resolved_by"] for r in res["checks"]["writer:solvely-wiki"]["failed_in_window"]} == {
            "f1b57143b3a2": f"retry_{status}"}


def test_split_changeset_retries_resolve_multi_item_failure_only_when_all_covered(tmp_path: Path) -> None:
    failed = {"id": "batch_fail", "kind": "ingest", "status": "failed",
              "sha256": "11111111" + "0" * 56, "work_items": ["it_alpha", "it_beta"],
              "created": "2026-12-01T07:00:00Z", "finished": "2026-12-01T07:01:00Z",
              "failure": {"class": "transient"}, "error": "git timeout"}
    cover_a = {"id": "zzzz_cover_a", "kind": "ingest", "status": "done",
               "sha256": "22222222" + "0" * 56, "work_items": ["it_alpha"],
               "created": "2026-12-01T08:00:00Z", "finished": "2026-12-01T08:01:00Z"}
    # Filename sorts before zzzz_cover_a, but created later: must still win as completing resolved_by.
    cover_b = {"id": "0000_cover_b", "kind": "ingest", "status": "done",
               "sha256": "33333333" + "0" * 56, "work_items": ["it_beta"],
               "created": "2026-12-01T09:00:00Z", "finished": "2026-12-01T09:01:00Z"}

    # Partial coverage (only it_alpha retried) must still alert.
    b_partial = make_bundle(tmp_path / "partial", "2026-12-01T09:30:00Z", [failed, cover_a])
    code, res = run("--bundle", str(b_partial), "--now", "2026-12-01T10:00:00Z")
    assert (code, keys(res)) == (1, {"job_failed:solvely-wiki:batch_fail"})
    assert res["checks"]["writer:solvely-wiki"]["failed_in_window"][0]["resolved_by"] is None

    # Full split coverage across two later ingests resolves it with the chronologically completing job id.
    # Even if an even later job re-ingests it_alpha, the earliest per-item covering jobs determine resolved_by.
    cover_a_later = {"id": "late_cover_a", "kind": "ingest", "status": "done",
                     "sha256": "44444444" + "0" * 56, "work_items": ["it_alpha"],
                     "created": "2026-12-01T09:30:00Z", "finished": "2026-12-01T09:31:00Z"}
    b_full = make_bundle(tmp_path / "full", "2026-12-01T09:30:00Z", [failed, cover_a, cover_b, cover_a_later])
    code, res = run("--bundle", str(b_full), "--now", "2026-12-01T10:00:00Z")
    assert (code, keys(res)) == (0, set())
    assert res["checks"]["writer:solvely-wiki"]["failed_in_window"][0]["resolved_by"] == "0000_cover_b"

    # Same-timestamp split retries tie-break deterministically by job id.
    cover_b_tie = {**cover_b, "created": cover_a["created"]}
    b_tie = make_bundle(tmp_path / "tie", "2026-12-01T09:30:00Z", [failed, cover_a, cover_b_tie])
    code, res = run("--bundle", str(b_tie), "--now", "2026-12-01T10:00:00Z")
    assert (code, keys(res)) == (0, set())
    assert res["checks"]["writer:solvely-wiki"]["failed_in_window"][0]["resolved_by"] == "zzzz_cover_a"


def test_work_items_resolution_fails_closed_on_ineligible_jobs_and_malformed_fields(tmp_path: Path) -> None:
    t0 = "2026-12-01T07:00:00Z"
    base_fail = {"id": "fail_valid", "kind": "ingest", "status": "failed",
                 "sha256": "aaaaaaaa" + "0" * 56, "work_items": ["it_one"],
                 "created": t0, "finished": t0, "failure": {"class": "internal"}, "error": "boom"}
    # None of these candidates may resolve fail_valid.
    ineligible = [
        {"id": "c_earlier", "kind": "ingest", "status": "done", "sha256": "1" * 64,
         "work_items": ["it_one"], "created": "2026-12-01T06:59:59Z"},
        {"id": "c_same_ts", "kind": "ingest", "status": "done", "sha256": "2" * 64,
         "work_items": ["it_one"], "created": t0},
        {"id": "c_failed", "kind": "ingest", "status": "failed", "sha256": "3" * 64,
         "work_items": ["it_one"], "created": "2026-12-01T08:00:00Z", "finished": "2026-12-01T08:00:00Z"},
        {"id": "c_rejected", "kind": "ingest", "status": "rejected", "sha256": "4" * 64,
         "work_items": ["it_one"], "created": "2026-12-01T08:01:00Z"},
        {"id": "c_inbox", "kind": "ingest", "status": "inbox", "sha256": "5" * 64,
         "work_items": ["it_one"], "created": "2026-12-01T08:02:00Z"},
        {"id": "c_audit", "kind": "audit", "status": "done", "parent_job": "other",
         "work_items": ["it_one"], "created": "2026-12-01T08:03:00Z"},
        {"id": "c_revert", "kind": "revert", "status": "done", "reverted": [],
         "work_items": ["it_one"], "created": "2026-12-01T08:04:00Z"},
        {"id": "c_intake", "kind": "intake", "status": "done", "sha256": "6" * 64,
         "work_items": ["it_one"], "created": "2026-12-01T08:05:00Z"},
        {"id": "c_malformed", "kind": "ingest", "status": "done", "sha256": "7" * 64,
         "work_items": ["it_one", None], "created": "2026-12-01T08:06:00Z"},
    ]
    b1 = make_bundle(tmp_path / "ineligible", "2026-12-01T09:00:00Z", [base_fail, *ineligible])
    code, res = run("--bundle", str(b1), "--now", "2026-12-01T10:00:00Z")
    assert code == 1
    assert {"job_failed:solvely-wiki:fail_valid", "job_failed:solvely-wiki:c_failed"} == keys(res)

    # Non-work_items / malformed failed jobs and failed audit jobs never match a later work_items ingest.
    later_ok = {"id": "later_ok", "kind": "ingest", "status": "done", "sha256": "f" * 64,
                "work_items": ["it_one"], "created": "2026-12-01T08:00:00Z", "finished": "2026-12-01T08:01:00Z"}
    malformed_fails = [
        {**base_fail, "id": "f_empty", "sha256": "b1" + "0" * 62, "work_items": []},
        {**base_fail, "id": "f_absent", "sha256": "b2" + "0" * 62},
        {**base_fail, "id": "f_str", "sha256": "b3" + "0" * 62, "work_items": "it_one"},
        {**base_fail, "id": "f_blank", "sha256": "b4" + "0" * 62, "work_items": ["it_one", "   "]},
        {**base_fail, "id": "f_non_str", "sha256": "b5" + "0" * 62, "work_items": ["it_one", 123]},
        {"id": "f_audit", "kind": "audit", "parent_job": "p1", "status": "failed",
         "work_items": ["it_one"], "created": t0, "finished": t0, "error": "audit failed"},
    ]
    malformed_fails[1].pop("work_items")
    b2 = make_bundle(tmp_path / "malformed", "2026-12-01T09:00:00Z", [*malformed_fails, later_ok])
    code, res = run("--bundle", str(b2), "--now", "2026-12-01T10:00:00Z")
    assert (code, keys(res)) == (1, {f"job_failed:solvely-wiki:{j['id']}" for j in malformed_fails})

    # Exact sha256 match retains precedence over work_items fallback.
    sha_retry = {"id": "sha_retry", "kind": "ingest", "status": "done", "sha256": base_fail["sha256"],
                 "work_items": ["it_one"], "created": "2026-12-01T08:30:00Z"}
    b3 = make_bundle(tmp_path / "precedence", "2026-12-01T09:00:00Z", [base_fail, later_ok, sha_retry])
    code, res = run("--bundle", str(b3), "--now", "2026-12-01T10:00:00Z")
    assert (code, keys(res)) == (0, set())
    assert res["checks"]["writer:solvely-wiki"]["failed_in_window"][0]["resolved_by"] == "sha_retry"


def test_writer_alerts_on_unresolved_failures_inside_the_window(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, "2026-09-20T12:00:00Z", real_jobs())
    # 17:20Z: e94c8b707aea had failed and f7dddac6e389 was not yet created.
    code, result = run("--bundle", str(bundle), "--now", "2026-09-23T17:20:00Z")
    assert code == 1
    assert keys(result) == {
        "job_failed:solvely-wiki:71ea85ca9c20", "job_failed:solvely-wiki:e94c8b707aea",
        "job_failed:solvely-wiki:3399e2a8cea8",  # 09-20, outside the 24h listing but never retried
        "bundle_commit_stale:solvely-wiki:" + result["checks"]["writer:solvely-wiki"]["last_commit"]["commit"],
    }
    # 09-21 morning: both 09-20 validation failures were still unresolved.
    _code, result = run("--bundle", str(bundle), "--now", "2026-09-21T00:00:00Z")
    assert {"job_failed:solvely-wiki:02325bea5bc3", "job_failed:solvely-wiki:3399e2a8cea8"} <= keys(result)


@pytest.mark.parametrize(("now", "expected"), [
    # 09-21 evening: both 09-20 failures are past the 24h listing window but nothing retried them.
    ("2026-09-21T21:07:00Z", {"job_failed:solvely-wiki:02325bea5bc3", "job_failed:solvely-wiki:3399e2a8cea8"}),
    # 02325bea5bc3's sha was retried and done on 09-23 (6f4b6f97e4b2); 3399e2a8cea8 never was.
    ("2026-09-27T20:00:00Z", {"job_failed:solvely-wiki:3399e2a8cea8"}),
    # 7 days (--unresolved-failure-hours) after 3399e2a8cea8 failed, the writer stops reporting it.
    ("2026-09-27T21:00:00Z", set()),
])
def test_unretried_writer_failure_alerts_past_the_listing_window(tmp_path: Path, now: str, expected: set) -> None:
    bundle = make_bundle(tmp_path, "2026-09-20T12:00:00Z", real_jobs())
    _code, result = run("--bundle", str(bundle), "--now", now, "--commit-max-age-hours", "1000")
    assert keys(result) == expected
    assert result["checks"]["writer:solvely-wiki"]["failed_in_window"] == []


def test_failure_leaving_the_listing_window_is_not_announced_as_recovery(tmp_path: Path) -> None:
    now = datetime.now(UTC)
    job = next(j for j in real_jobs() if j["id"] == "3399e2a8cea8")  # never retried in production
    bundle = make_bundle(tmp_path, iso(now - timedelta(hours=1)), [])
    job_file = bundle / ".okf" / "jobs" / "3399e2a8cea8.json"
    state = tmp_path / "watchdog.json"
    args = ("--bundle", str(bundle), "--state-file", str(state))

    for failed_hours_ago, action in ((23, "alert"), (47, "unchanged")):  # a day later, still unretried
        at = now - timedelta(hours=failed_hours_ago)
        job_file.write_text(json.dumps({**job, "created": iso(at - timedelta(minutes=4)),
                                        "started": iso(at - timedelta(minutes=4)), "finished": iso(at)}))
        code, result = run(*args)
        assert (code, keys(result), result["notify"]["action"]) == (
            1, {"job_failed:solvely-wiki:3399e2a8cea8"}, action)


def test_a_done_revert_settles_the_skipped_audit_of_the_changeset_it_reverted(tmp_path: Path) -> None:
    now = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)
    at = iso(now - timedelta(hours=2))
    skipped = {"id": "a1", "kind": "audit", "parent_job": "cs1", "status": "failed", "created": at, "finished": at,
               "error": "changeset cs1 was reverted before its audit ran", "failure": {"class": "input"}}
    unrelated = {**skipped, "id": "a2", "parent_job": "cs2", "error": "audit timed out"}
    reverts = [{"id": "r1", "kind": "revert", "status": "done", "created": at, "reverted": ["cs1"]},
               {"id": "r2", "kind": "revert", "status": "rejected", "created": at, "reverted": ["cs2"]}]
    bundle = make_bundle(tmp_path, iso(now - timedelta(hours=1)), [skipped, unrelated, *reverts])

    code, result = run("--bundle", str(bundle), "--now", iso(now))

    assert (code, keys(result)) == (1, {"job_failed:solvely-wiki:a2"})  # only a done revert settles an audit
    assert {row["id"]: row["resolved_by"] for row in result["checks"]["writer:solvely-wiki"]["failed_in_window"]} == {
        "a1": "r1", "a2": None}


def test_writer_reports_queue_depth_and_stuck_jobs(tmp_path: Path) -> None:
    now = datetime(2026, 9, 23, 19, 0, tzinfo=UTC)
    jobs = [
        {"id": "queued000001", "kind": "ingest", "status": "queued", "created": iso(now - timedelta(hours=5))},
        {"id": "queued000002", "kind": "ingest", "status": "queued", "created": iso(now - timedelta(minutes=5))},
        {"id": "running00001", "kind": "audit", "status": "running", "created": iso(now - timedelta(hours=9)),
         "started": iso(now - timedelta(minutes=30))},
    ]
    bundle = make_bundle(tmp_path, iso(now - timedelta(hours=1)), jobs)
    (bundle / ".okf" / "jobs" / "torn.json").write_text("{")
    code, result = run("--bundle", str(bundle), "--now", iso(now))
    assert code == 1
    assert keys(result) == {"job_stuck:solvely-wiki:queued000001:queued"}
    facts = result["checks"]["writer:solvely-wiki"]
    assert (facts["queue_depth"], facts["oldest_queued_age_hours"], facts["unreadable_jobs"]) == (2, 5.0, 1)



@pytest.mark.parametrize(("lease_ago", "renewed_in", "stuck"), [
    (None, None, True),  # no run holds the lease: 5h queued is stuck
    (timedelta(minutes=20), None, False),  # held back by a live run
    (timedelta(hours=2), None, True),  # the run died 1h15m ago: waiting since, still past 1h
    (timedelta(minutes=75), None, False),  # lapsed only 30m ago
    (timedelta(minutes=20), timedelta(hours=10), True),  # a renewal from the future is forged
])
def test_a_queued_audit_waits_out_the_maintainer_lease(tmp_path: Path, lease_ago, renewed_in, stuck) -> None:
    now = datetime(2026, 9, 23, 19, 0, tzinfo=UTC)
    jobs = [{"id": "audit0000001", "kind": "audit", "parent_job": "cs0000000001", "status": "queued",
             "created": iso(now - timedelta(hours=5))},
            {"id": "ingest000001", "kind": "ingest", "status": "queued", "created": iso(now - timedelta(hours=5))}]
    bundle = make_bundle(tmp_path, iso(now - timedelta(hours=1)), jobs)
    if lease_ago is not None:  # last renewed then, so it lives 45m from there
        renewed = now + renewed_in if renewed_in else now - lease_ago
        (bundle / ".okf" / "maint").mkdir()
        (bundle / ".okf" / "maint" / "lease-maintainer.json").write_text(json.dumps({
            "holder": "process:ai-wiki-maintainer", "run": "WAIO-1", "renewed_at": iso(renewed),
            "expires_at": iso(renewed + timedelta(minutes=45))}))

    code, result = run("--bundle", str(bundle), "--now", iso(now), "--stuck-hours", "1")

    audit = "job_stuck:solvely-wiki:audit0000001:queued"
    assert code == 1 and "job_stuck:solvely-wiki:ingest000001:queued" in keys(result)  # a lease defers no ingest
    assert (audit in keys(result)) is stuck

def test_missing_job_directory_is_an_error(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, "2026-09-23T17:42:15Z", [])
    (bundle / ".okf" / "jobs").rmdir()
    code, result = run("--bundle", str(bundle))
    assert code == 2
    assert "job directory" in result["errors"][0]["error"]


def card_text_of(card: dict) -> str:
    return "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")


# --- maintainer queue (<bundle>/.okf/maint, written by service/maint_state.py) ------------------

MAINTAINER = "process:ai-wiki-maintainer"


def maint_item(topic: str, priority: int) -> dict:
    return {"origin": {"kind": "repo"}, "topic_key": topic, "priority": priority,
            "files": [{"name": "S1-README.md", "content_b64": base64.b64encode(topic.encode()).decode()}]}


def maint_keys(result: dict) -> set[str]:
    return {k for k in keys(result) if k.startswith("maint_")}


def test_maint_queue_is_quiet_before_cursors_exist(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, iso(datetime.now(UTC)), [])  # production today: no .okf/maint at all
    code, result = run("--bundle", str(bundle))
    assert (code, result["alerts"], result["errors"]) == (0, [], [])
    facts = result["checks"]["maint:solvely-wiki"]
    assert (facts["items"], facts["cursors"], facts["leases"]) == (
        {}, {"repos": None, "issues": None}, {"maintainer": None, "auditor": None})

    # Items without any cursor, say import-ledger before the first collect.
    M.enqueue(bundle, [maint_item("repo:x#a", 40)], principal=MAINTAINER)
    code, result = run("--bundle", str(bundle))
    assert (code, result["alerts"], result["errors"]) == (0, [], [])
    facts = result["checks"]["maint:solvely-wiki"]
    assert (facts["items"], facts["corrupt_items"]) == ({"ready": 1}, [])


def test_maint_queue_alerts_follow_the_design_slos(tmp_path: Path, monkeypatch) -> None:
    t0 = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(M, "_now", lambda: clock[0])
    monkeypatch.setattr(M, "build", lambda: "build-1")
    bundle = make_bundle(tmp_path, iso(t0), [])
    a, b = (row["id"] for row in M.enqueue(bundle, [maint_item("repo:x#a", 100), maint_item("repo:x#b", 40)],
                                           principal=MAINTAINER)["items"])
    repos = {"https://git.invalid/x.git": {"branch": "main", "sha": "0" * 40, "stale_since": None, "error": None}}
    cursor = M.put_cursor(bundle, "repos", repos, if_match=None, if_none_match="*", principal=MAINTAINER, run="WAIO-1")
    M.acquire_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-1")
    assert M.next_item(bundle, principal=MAINTAINER, run="WAIO-1")["item"]["id"] == a
    M.resolve(bundle, a, {"outcome": "parked", "class": "input", "reason": "binary evidence"},
              principal=MAINTAINER, run="WAIO-1")  # not retryable: needs_human at once
    for mins in (30, 60, 90, 120):
        clock[0] = t0 + timedelta(minutes=mins)
        M.renew(bundle, principal=MAINTAINER, run="WAIO-1")  # renewed up to +2h, live until +2h45m

    def at(hours: float) -> dict:
        _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=hours)))
        assert result["errors"] == []
        return result

    human = f"maint_needs_human:solvely-wiki:{a}"
    lease = "maint_lease_stuck:solvely-wiki:maintainer:WAIO-1"
    cursor_stale = "maint_cursor_stale:solvely-wiki:repos"  # never issues: that cursor does not exist
    assert maint_keys(at(2.5)) == {human}
    for mins in (150, 180, 210):
        clock[0] = t0 + timedelta(minutes=mins)
        M.renew(bundle, principal=MAINTAINER, run="WAIO-1")  # live until +4h15m, held since +0h; then it dies
    held = at(4)
    assert maint_keys(held) == {human, lease}
    # Its lapse at +4h15m fixed nothing: the same key stays, so no recovery card goes out.
    assert maint_keys(at(7)) == {human, lease}
    assert maint_keys(at(31)) == {human, lease, cursor_stale}
    stale = at(73)
    assert maint_keys(stale) == {human, lease, cursor_stale, "maint_ready_stale:solvely-wiki:1"}
    facts = stale["checks"]["maint:solvely-wiki"]
    assert facts["needs_human"] == [{"id": a, "topic_key": "repo:x#a", "since": iso(t0),
                                     "reason": "not_retryable/input"}]
    assert (facts["oldest_ready"], facts["ready_stale"]) == ({"id": b, "since": iso(t0), "age_hours": 73.0}, 1)
    assert facts["cursors"]["repos"] == {"updated_at": iso(t0), "age_hours": 73.0, "stale_repos": []}

    script = load_script()
    assert "有效至 10-17 08:15，最后续期 10-17 07:30" in card_text_of(script.render_card("alert", "w", held, {}))
    text = card_text_of(script.render_card("alert", "aliyun-jp-writer", stale, {}))
    assert "**🧭 Maintainer 队列**" in text and "POST /admin/items/<id>/retry" in text
    assert "`ai-wiki maint status --json`" in text
    assert "lease 已 73.0h（阈值 3h），于 10-17 08:15 过期，没有 maint end" in text  # +4h15m in Beijing time

    # The next run takes over the lapsed lease, collects and closes b; the owner reopens a.
    clock[0] = t0 + timedelta(hours=80)
    M.acquire_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-2")
    M.put_cursor(bundle, "repos", repos, if_match=cursor["etag"], if_none_match=None, principal=MAINTAINER,
                 run="WAIO-2")
    assert M.next_item(bundle, principal=MAINTAINER, run="WAIO-2")["item"]["id"] == b
    M.resolve(bundle, b, {"outcome": "skipped", "reason": "no_durable_knowledge"}, principal=MAINTAINER, run="WAIO-2")
    M.admin_retry(bundle, a, principal="human:owner", reason="evidence converted to text")
    recovered = at(81)
    assert maint_keys(recovered) == set()  # a waits in ready since its reopen, not since t0
    assert recovered["checks"]["maint:solvely-wiki"]["oldest_ready"]["age_hours"] == 1.0


def test_a_repository_that_stopped_advancing_makes_the_repos_cursor_stale(tmp_path: Path, monkeypatch) -> None:
    t0 = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(M, "_now", lambda: clock[0])
    bundle = make_bundle(tmp_path, iso(t0), [])
    good = {"branch": "main", "sha": "1" * 40, "stale_since": None, "error": None}
    failing = {**good, "stale_since": iso(t0), "error": "fetch failed"}
    record = M.put_cursor(bundle, "repos", {"git.invalid/a": good, "git.invalid/b": failing}, if_match=None,
                          if_none_match="*", principal=MAINTAINER, run="WAIO-1")
    # Every later collect still rewrites the cursor and carries b's stale_since forward.
    clock[0] = t0 + timedelta(hours=29)
    record = M.put_cursor(bundle, "repos", {"git.invalid/a": good, "git.invalid/b": failing},
                          if_match=record["etag"], if_none_match=None, principal=MAINTAINER, run="WAIO-4")

    _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=31)))
    assert maint_keys(result) == {"maint_cursor_stale:solvely-wiki:repos"}
    assert result["checks"]["maint:solvely-wiki"]["cursors"]["repos"] == {
        "updated_at": iso(t0 + timedelta(hours=29)), "age_hours": 31.0, "stale_repos": ["git.invalid/b"]}
    [message] = [a["message"] for a in result["alerts"] if a["key"].startswith("maint_")]
    assert "1 个仓库未能扫描，最老 git.invalid/b 自 2026-10-16T20:00:00Z 起" in message

    clock[0] = t0 + timedelta(hours=32)  # b is readable again
    M.put_cursor(bundle, "repos", {"git.invalid/a": good, "git.invalid/b": good}, if_match=record["etag"],
                 if_none_match=None, principal=MAINTAINER, run="WAIO-5")
    _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=33)))
    assert maint_keys(result) == set()


def test_a_build_retry_restarts_the_ready_wait(tmp_path: Path, monkeypatch) -> None:
    t0 = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    clock, build = [t0], ["build-1"]
    monkeypatch.setattr(M, "_now", lambda: clock[0])
    monkeypatch.setattr(M, "build", lambda: build[0])
    bundle = make_bundle(tmp_path, iso(t0), [])
    [row] = M.enqueue(bundle, [maint_item("repo:x#a", 40)], principal=MAINTAINER)["items"]
    for n in range(1, 4):  # three counted failures cap the item
        clock[0] = t0 + timedelta(hours=8 * n)
        M.acquire_lease(bundle, "maintainer", principal=MAINTAINER, run=f"WAIO-{n}")  # unparks it
        assert M.next_item(bundle, principal=MAINTAINER, run=f"WAIO-{n}")["item"]["id"] == row["id"]
        M.resolve(bundle, row["id"], {"outcome": "parked", "class": "model_output", "reason": "yaml_parse"},
                  principal=MAINTAINER, run=f"WAIO-{n}")
        M.release_lease(bundle, "maintainer", principal=MAINTAINER, run=f"WAIO-{n}")
    assert M.get_item(bundle, row["id"])["resolution"]["reason"] == "attempt_cap"

    clock[0], build[0] = t0 + timedelta(hours=120), "build-2"
    assert M.acquire_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-4")["build_retry"] == [row["id"]]
    M.release_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-4")  # max-items reached first

    _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=121)))
    assert maint_keys(result) == set()  # ready for 1h, not since its creation 121h ago
    assert result["checks"]["maint:solvely-wiki"]["oldest_ready"] == {
        "id": row["id"], "since": iso(t0 + timedelta(hours=120)), "age_hours": 1.0}
    _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=193)))
    assert maint_keys(result) == {"maint_ready_stale:solvely-wiki:1"}


def test_a_growing_ready_backlog_pages_again_at_each_size_bucket(tmp_path: Path, monkeypatch) -> None:
    """One constant key would page once and then stay silent while the backlog grows; a key per
    bucket must page only upward, not again as the backlog drains back below a boundary."""
    t0 = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    monkeypatch.setattr(M, "_now", lambda: t0)
    bundle = make_bundle(tmp_path, iso(t0), [])
    later = iso(t0 + timedelta(hours=73))

    M.enqueue(bundle, [maint_item(f"repo:x#t{n}", 40) for n in range(24)], principal=MAINTAINER)
    _code, result = run("--bundle", str(bundle), "--now", later)
    assert maint_keys(result) == {"maint_ready_stale:solvely-wiki:1"}
    M.enqueue(bundle, [maint_item(f"repo:x#u{n}", 40) for n in range(2)], principal=MAINTAINER)
    _code, result = run("--bundle", str(bundle), "--now", later)
    assert maint_keys(result) == {"maint_ready_stale:solvely-wiki:25"}  # 26 stale: a new key, a new page

    watchdog = load_watchdog()
    args = types.SimpleNamespace(state_file=str(tmp_path / "state.json"), feishu_webhook=None,
                                 feishu_secret=None, label="t")

    def announce(*stale_keys: str) -> dict:
        return watchdog.notify(args, {"now": later, "alerts": [{"key": k, "message": k} for k in stale_keys],
                                      "errors": []})

    assert announce("maint_ready_stale:solvely-wiki:1")["action"] == "alert"
    assert announce("maint_ready_stale:solvely-wiki:25")["action"] == "alert"  # grew: pages
    assert announce("maint_ready_stale:solvely-wiki:1")["action"] == "unchanged"  # drained: quiet
    assert announce("maint_ready_stale:solvely-wiki:25")["action"] == "unchanged"  # back up: no repeat
    assert announce("maint_ready_stale:solvely-wiki:50")["action"] == "alert"
    assert announce()["action"] == "recovery"
    assert announce("maint_ready_stale:solvely-wiki:1")["action"] == "alert"  # a new episode starts low


def test_low_disk_on_the_bundle_filesystem_pages(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, "2026-09-23T18:00:00Z", [])
    _code, result = run("--bundle", str(bundle), "--now", "2026-09-23T19:00:00Z", "--min-free-gb", "1000000")
    assert {a["key"] for a in result["alerts"]} >= {"disk_low:solvely-wiki"}
    assert result["checks"]["disk:solvely-wiki"]["free_gb"] > 0
    _code, result = run("--bundle", str(bundle), "--now", "2026-09-23T19:00:00Z", "--min-free-gb", "0")
    assert "disk_low:solvely-wiki" not in {a["key"] for a in result["alerts"]}


def test_a_member_submission_pages_after_a_day_in_ready(tmp_path: Path, monkeypatch) -> None:
    t0 = datetime(2026, 10, 16, 20, 0, tzinfo=UTC)
    monkeypatch.setattr(M, "_now", lambda: t0)
    bundle = make_bundle(tmp_path, iso(t0), [])
    member = {**maint_item("member:0123456789abcdef", 100), "origin": {"kind": "member"}}
    _repo, submitted = (row["id"] for row in M.enqueue(bundle, [maint_item("repo:x#a", 40), member],
                                                       principal=MAINTAINER)["items"])

    def at(hours: float, *extra: str) -> dict:
        _code, result = run("--bundle", str(bundle), "--now", iso(t0 + timedelta(hours=hours)), *extra)
        assert result["errors"] == []
        return result

    assert maint_keys(at(23)) == set()
    late = at(25)
    assert maint_keys(late) == {"maint_member_ready_stale:solvely-wiki"}  # the repo item has 72h
    assert late["checks"]["maint:solvely-wiki"]["member_ready_stale"] == 1
    [message] = [a["message"] for a in late["alerts"]]
    assert f"1 个成员投递 ready 超过 24h（最老 {submitted}，已 25.0h）" in message
    assert maint_keys(at(25, "--member-ready-max-age-hours", "48")) == set()


def corrupt(bundle: Path, item_id: str, text: str) -> None:
    (bundle / ".okf" / "maint" / "items" / item_id / "item.json").write_text(text)


def test_the_watchdog_flags_exactly_the_items_the_writer_cannot_read(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, iso(datetime.now(UTC)), [])
    damage = {
        "torn": lambda item: "{",
        "not_an_object": lambda item: "[1]",
        "empty": lambda item: "{}",
        "other_id": lambda item: {**item, "id": "it_000000000000"},
        "reopened_int": lambda item: {**item, "reopened": 1},
        "resolution_str": lambda item: {**item, "resolution": "done"},
        "priority_str": lambda item: {**item, "priority": "high"},
        "file_without_sha": lambda item: {**item, "files": [{"name": "S1-README.md", "bytes": 1}]},
        "history_str": lambda item: {**item, "attempts": {**item["attempts"], "history": "x"}},
        "version_int": lambda item: {**item, "versions": [1]},
        "origin_without_kind": lambda item: {**item, "origin": {}},
    }
    rows = M.enqueue(bundle, [maint_item(f"repo:x#{label}", 40) for label in [*damage, "healthy"]],
                     principal=MAINTAINER)["items"]
    for spoil, row in zip(damage.values(), rows, strict=False):  # the last row stays healthy
        spoiled = spoil(M.get_item(bundle, row["id"]))
        corrupt(bundle, row["id"], spoiled if isinstance(spoiled, str) else json.dumps(spoiled))

    code, result = run("--bundle", str(bundle))
    assert (code, result["errors"]) == (1, [])  # reopened: 1 no longer crashes the whole check
    writer = M.status(bundle)["corrupt_items"]
    assert len(writer) == len(damage)
    assert result["checks"]["maint:solvely-wiki"]["corrupt_items"] == writer
    assert maint_keys(result) == {f"maint_item_corrupt:solvely-wiki:{item_id}" for item_id in writer}
    assert result["checks"]["maint:solvely-wiki"]["items"] == {"ready": 1}


def test_a_corrupted_needs_human_item_alerts_instead_of_reading_as_recovered(tmp_path: Path) -> None:
    bundle = make_bundle(tmp_path, iso(datetime.now(UTC)), [])
    [row] = M.enqueue(bundle, [maint_item("repo:x#a", 40)], principal=MAINTAINER)["items"]
    M.acquire_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-1")
    M.next_item(bundle, principal=MAINTAINER, run="WAIO-1")
    M.resolve(bundle, row["id"], {"outcome": "parked", "class": "auth", "reason": "401"}, principal=MAINTAINER,
              run="WAIO-1")
    M.release_lease(bundle, "maintainer", principal=MAINTAINER, run="WAIO-1")
    args = ("--bundle", str(bundle), "--state-file", str(tmp_path / "state.json"))

    code, first = run(*args)
    assert (code, maint_keys(first), first["notify"]["action"]) == (
        1, {f"maint_needs_human:solvely-wiki:{row['id']}"}, "alert")
    corrupt(bundle, row["id"], "{}")  # e.g. an in-place Codex audit wrote .okf
    code, second = run(*args)
    assert (code, maint_keys(second), second["notify"]["action"]) == (
        1, {f"maint_item_corrupt:solvely-wiki:{row['id']}"}, "alert")


def test_a_maintainer_backlog_cannot_hide_what_changed_on_the_card() -> None:
    def needs_human(n: int) -> dict:
        return {"check": "maint:w", "key": f"maint_needs_human:w:it_{n:012x}",
                "message": f"maint w：条目 it_{n:012x}（repo:x#{n}）转为 needs_human：attempt_cap/model_output"}

    backlog = [needs_human(n) for n in range(12)]
    previous = {"fingerprint": "f", "keys": sorted(a["key"] for a in backlog), "alerting_since": "2026-10-20T00:00:00Z"}
    job = {"check": "writer:w", "key": "job_failed:w:9b21b986d4df",
           "message": "writer w：ingest job 9b21b986d4df 于 2026-10-24T04:49:15Z 失败且未重试成功"}
    result = {"now": "2026-10-24T08:52:05Z", "errors": [], "alerts": [job, *backlog, needs_human(12)]}
    text = card_text_of(load_script().render_card("alert", "w", result, previous))
    assert "job 9b21b986d4df" in text and "it_00000000000c" in text
    assert "……另有 2 项" in text


# --- external audit backlog -------------------------------------------------------------------


class Writer:
    """Local stand-in for the writer's GET /maint/status."""

    def __init__(self) -> None:
        self.audit: dict = {"mode": "codex", "pending": 0, "oldest_finished": None}
        self.status, self.requests = 200, []
        writer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                writer.requests.append((self.path, self.headers.get("Authorization")))
                body = json.dumps({"audit": writer.audit} if writer.status == 200 else {"detail": "no"}).encode()
                self.send_response(writer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_the_external_audit_backlog_alerts_past_its_slo(tmp_path: Path) -> None:
    """Design §5.2: the backlog is derived by the writer, so the watchdog asks it; an auditor that
    stopped running shows as the oldest entry waiting past 72h."""
    bundle = make_bundle(tmp_path, iso(datetime.now(UTC)), [])
    writer = Writer()
    token = "reader-" + "token"
    args = ("--bundle", str(bundle), "--writer-url", writer.url)
    try:
        code, result = run(*args, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert (code, result["alerts"], result["errors"]) == (0, [], [])  # Codex audits are writer jobs
        assert writer.requests == [("/maint/status?bundle=solvely-wiki", f"Bearer {token}")]

        writer.audit = {"mode": "external", "pending": 3, "seed": {"waiting": 5},
                        "oldest_finished": iso(datetime.now(UTC) - timedelta(hours=71))}
        assert run(*args, env={"AIWIKI_WATCHDOG_TOKEN": token})[0] == 0
        writer.audit["oldest_finished"] = iso(datetime.now(UTC) - timedelta(hours=80))
        code, result = run(*args, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert (code, keys(result)) == (1, {"audit_backlog_stale:solvely-wiki"})
        assert "3 个概念待审" in result["alerts"][0]["message"]
        assert result["checks"]["audit:solvely-wiki"]["age_hours"] >= 80

        writer.audit = {"mode": "external", "pending": None, "error": "cannot read the history"}
        assert keys(run(*args, env={"AIWIKI_WATCHDOG_TOKEN": token})[1]) == {"audit_backlog_error:solvely-wiki"}
        writer.status = 401
        code, result = run(*args, env={"AIWIKI_WATCHDOG_TOKEN": token})
        assert code == 2 and result["errors"][0]["check"] == "audit:solvely-wiki" and "401" in result["errors"][0][
            "error"]
    finally:
        writer.close()
    assert token not in json.dumps(result)
    proc = subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, timeout=60,
                          env={k: v for k, v in os.environ.items() if not k.startswith("AIWIKI_WATCHDOG_")})
    assert proc.returncode == 2 and "AIWIKI_WATCHDOG_TOKEN" in proc.stderr


def test_the_status_read_waits_for_a_busy_writer(monkeypatch) -> None:
    # 2026-11-18 23:01Z: with a maintainer run live, GET /maint/status took longer than the 30 s the
    # watchdog waited, so the night's check failed. Direct to the writer, it may take its time.
    watchdog = load_script()
    seen = []

    def urlopen(request, timeout):
        seen.append(timeout)
        raise TimeoutError("timed out")

    monkeypatch.setattr(watchdog.urllib.request, "urlopen", urlopen)
    args = types.SimpleNamespace(writer_url="http://127.0.0.1:1", writer_token="t")
    with pytest.raises(watchdog.CheckError, match="timed out"):
        watchdog.check_audit("solvely-wiki", args, datetime.now(UTC))
    assert seen == [watchdog.STATUS_TIMEOUT_S] and watchdog.STATUS_TIMEOUT_S >= 120


# --- Feishu notification and deduplication ----------------------------------------------------


class Webhook:
    """Local stand-in for a Feishu custom bot webhook."""

    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.reply = {"code": 0, "msg": "success"}
        self.card_reply: dict | None = None  # a different reply for interactive cards
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server API
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                hook.messages.append(message)
                reply = hook.card_reply if message.get("msg_type") == "interactive" and hook.card_reply else hook.reply
                body = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/open-apis/bot/v2/hook/test"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def webhook():
    hook = Webhook()
    yield hook
    hook.close()


def card_text(message: dict) -> str:
    assert message["msg_type"] == "interactive" and message["card"]["schema"] == "2.0"
    elements = message["card"]["body"]["elements"]
    return "\n".join(e["content"] for e in elements if e["tag"] == "markdown")


def test_feishu_alert_is_deduplicated_and_recovery_is_sent_once(tmp_path: Path, webhook: Webhook) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    state = tmp_path / "watchdog" / "state.json"
    args = ("--ledger", str(ledger), "--state-file", str(state), "--label", "runtime")
    env = {"AIWIKI_WATCHDOG_FEISHU_WEBHOOK": webhook.url, "AIWIKI_WATCHDOG_FEISHU_SECRET": "s3cret"}

    code, first = run(*args, env=env)
    assert (code, first["notify"]["action"], first["notify"]["sent"], first["notify"]["format"]) == (
        1, "alert", True, "card")
    [message] = webhook.messages
    header = message["card"]["header"]
    assert (header["template"], header["title"]["content"], header["subtitle"]["content"]) == (
        "red", "🚨 AI Wiki 维护告警", "runtime")
    text = card_text(message)
    assert "**📒 待处理来源**" in text and "项需要关注" in text
    assert any(e["tag"] == "button" for e in message["card"]["body"]["elements"])
    # The age is the earlier of real-clock evidence (now - 5 days) and the fixed receipt 3399e2a8cea8
    # created 2026-09-20T20:42:36Z, so it depends on today's date: read it back instead of hardcoding.
    h5_age = next(row["age_hours"] for row in first["checks"]["ledger"]["open"] if row["sha256"] == "1fcfb67cec6e")
    assert h5_age >= 120.0
    assert f"h5-checkout-recovery-20260920 已 pending {h5_age}h（阈值 48h）" in text
    assert "需要人工修复" in text
    expected = hmac.new(f"{message['timestamp']}\ns3cret".encode(), b"", hashlib.sha256).digest()
    assert message["sign"] == base64.b64encode(expected).decode()
    assert webhook.url not in json.dumps(first)

    code, second = run(*args, env=env)
    assert (code, second["notify"]["action"], len(webhook.messages)) == (1, "unchanged", 1)

    data = json.loads(ledger.read_text())
    data["sources"] = [s for s in data["sources"] if s["status"] != "needs_repair"]
    ledger.write_text(json.dumps(data))
    code, changed = run(*args, env=env)
    assert (code, changed["notify"]["action"], len(webhook.messages)) == (1, "alert", 2)
    assert "需要人工修复" not in card_text(webhook.messages[-1])

    for source in data["sources"]:
        source["status"] = "done"
    ledger.write_text(json.dumps(data))
    code, recovered = run(*args, env=env)
    assert (code, recovered["notify"]["action"], len(webhook.messages)) == (0, "recovery", 3)
    recovery = webhook.messages[-1]
    assert recovery["card"]["header"]["template"] == "green"
    assert "告警已全部解除" in card_text(recovery) and "`ledger_pending_stale:" in card_text(recovery)
    assert json.loads(state.read_text())["fingerprint"] is None

    code, quiet = run(*args, env=env)
    assert (code, quiet["notify"]["action"], len(webhook.messages)) == (0, "unchanged", 3)


def test_a_rejected_card_falls_back_to_the_plain_text_alert(tmp_path: Path, webhook: Webhook) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    webhook.card_reply = {"code": 11246, "msg": "card content is invalid"}
    code, result = run("--ledger", str(ledger), "--state-file", str(tmp_path / "s.json"),
                       "--feishu-webhook", webhook.url, "--label", "runtime")
    assert (code, result["notify"]["sent"], result["notify"]["format"]) == (1, True, "text")
    assert [m["msg_type"] for m in webhook.messages] == ["interactive", "text"]
    assert webhook.messages[1]["content"]["text"].startswith("【AI Wiki 维护告警】runtime\n1. ")


def test_card_times_are_beijing_time() -> None:
    result = {"now": "2026-09-24T08:52:05Z", "errors": [],
              "alerts": [{"check": "writer:w", "key": "job_failed:w:9b21b986d4df",
                          "message": "writer w：ingest job 9b21b986d4df 于 2026-09-19T04:49:15Z 失败且未重试成功"}]}
    card = load_script().render_card("alert", "aliyun-jp-writer", result, {})
    text = "\n".join(e["content"] for e in card["body"]["elements"] if e["tag"] == "markdown")
    assert "于 09-19 12:49 失败" in text and "**✍️ Writer 任务**" in text and "检查于 09-24 16:52" in text


def test_rejected_webhook_is_an_error_and_retried_next_run(tmp_path: Path, webhook: Webhook) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    state = tmp_path / "state.json.watchdog"
    args = ("--ledger", str(ledger), "--state-file", str(state), "--feishu-webhook", webhook.url)
    webhook.reply = {"code": 19021, "msg": "sign match fail or timestamp is not within one hour from current time"}
    code, result = run(*args)
    assert (code, result["status"], result["notify"]["sent"]) == (2, "error", False)
    assert "19021" in result["notify"]["error"]
    assert not state.exists()

    webhook.reply = {"StatusCode": 0, "StatusMessage": "success"}
    code, result = run(*args)
    assert (code, result["notify"]["action"], result["notify"]["sent"]) == (1, "alert", True)
    assert len(webhook.messages) == 2


def test_malformed_webhook_is_an_error_and_is_not_echoed(tmp_path: Path) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    hook = "open.feishu.cn/open-apis/bot/v2/hook/SECRET-HOOK-ID"  # scheme missing
    proc = subprocess.run([sys.executable, str(SCRIPT), "--ledger", str(ledger), "--state-file",
                           str(tmp_path / "s.json"), "--feishu-webhook", hook], capture_output=True, text=True)
    assert proc.returncode == 2
    assert "SECRET-HOOK-ID" not in proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert (result["status"], result["notify"]["sent"]) == ("error", False)
    assert "ValueError" in result["notify"]["error"]
    assert not (tmp_path / "s.json").exists()


@pytest.mark.parametrize("reply", [None, ["ok"]])
def test_non_object_webhook_reply_is_an_error(tmp_path: Path, webhook: Webhook, reply: object) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    state = tmp_path / "state.json.watchdog"
    webhook.reply = reply
    code, result = run("--ledger", str(ledger), "--state-file", str(state), "--feishu-webhook", webhook.url)
    assert (code, result["status"], result["notify"]["sent"]) == (2, "error", False)
    assert "unexpected reply" in result["notify"]["error"]
    assert not state.exists()


def test_unwritable_state_file_is_an_error_not_an_alert(tmp_path: Path, webhook: Webhook) -> None:
    ledger = write_ledger(tmp_path, datetime.now(UTC))
    (tmp_path / "not-a-dir").write_text("")
    state = tmp_path / "not-a-dir" / "state.json"  # fails for root too, unlike chmod
    code, result = run("--ledger", str(ledger), "--state-file", str(state), "--feishu-webhook", webhook.url)
    assert (code, result["status"], result["notify"]["sent"]) == (2, "error", True)
    assert "cannot write state file" in result["notify"]["error"]


def load_script():
    spec = importlib.util.spec_from_file_location("maintenance_watchdog", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_unexpected_crash_exits_2_without_leaking_the_webhook(tmp_path: Path, monkeypatch, capsys) -> None:
    watchdog = load_script()
    hook = "https://open.feishu.cn/open-apis/bot/v2/hook/SECRET-HOOK-ID"

    def boom(args, result):
        raise RuntimeError(f"bug near {args.feishu_webhook}")

    monkeypatch.setattr(watchdog, "notify", boom)
    code = watchdog.main(["--ledger", str(write_ledger(tmp_path, datetime.now(UTC))),
                          "--state-file", str(tmp_path / "s.json"), "--feishu-webhook", hook])
    out, err = capsys.readouterr()
    assert code == 2
    assert json.loads(out)["errors"] == [{"check": "watchdog", "error": "unexpected RuntimeError: bug near <redacted>"}]
    assert "SECRET-HOOK-ID" not in out + err
    assert "Traceback" in err


def test_unexpected_check_failure_is_an_error_and_other_checks_still_run(tmp_path: Path) -> None:
    ledger = tmp_path / "state.json"
    corrupt = {"identity": "x", "status": "pending", "ingest": [{"created": "0001-01-01T00:00:00+01:00"}]}
    ledger.write_text(json.dumps({"sources": [corrupt]}))  # OverflowError when converted to UTC
    bundle = make_bundle(tmp_path, iso(datetime.now(UTC) - timedelta(hours=1)), [])
    code, result = run("--ledger", str(ledger), "--bundle", str(bundle))
    assert code == 2
    assert result["errors"][0]["check"] == "ledger"
    assert "writer:solvely-wiki" in result["checks"]


def test_old_python_is_refused_with_exit_2(monkeypatch, capsys) -> None:
    watchdog = load_script()  # must stay importable there, or the ImportError would exit 1 (= alert)
    monkeypatch.setattr(sys, "version_info", (3, 10, 19, "final", 0))
    assert watchdog.main(["--ledger", "state.json"]) == 2
    assert "Python 3.11+ required" in json.loads(capsys.readouterr().out)["errors"][0]["error"]


@pytest.mark.parametrize("argv", [
    [],
    ["--ledger", "state.json", "--feishu-webhook", "http://127.0.0.1:9/hook"],
    ["--ledger", "state.json", "--now", "2026-09-19T00:00:00Z", "--state-file", "s.json"],
    ["--ledger", "state.json", "--now", "yesterday"],
])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    proc = subprocess.run([sys.executable, str(SCRIPT), *argv], capture_output=True, text=True,
                          env={k: v for k, v in os.environ.items() if not k.startswith("AIWIKI_WATCHDOG_")})
    assert proc.returncode == 2
    assert "error:" in proc.stderr
