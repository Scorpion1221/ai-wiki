"""The curation worker drains its queue strictly one job at a time (serialization is what
makes concurrent ingests safe), in FIFO order, and survives a failing job."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from aiwiki.service import maint_state as M
from aiwiki.service import worker


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
    )
    return result.stdout.strip()


def _repo(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(remote)], check=True)
    repo = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(remote), str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    bundle = repo
    (bundle / ".okf" / "jobs").mkdir(parents=True)
    (bundle / "sources" / "inbox").mkdir(parents=True)
    (bundle / "index.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "push", "-q", "origin", "main")
    return repo, bundle, remote, _git(repo, "rev-parse", "HEAD")


def test_serial_fifo_and_survives_failure(monkeypatch) -> None:
    order: list[str] = []
    state = {"n": 0, "max": 0}
    lock = threading.Lock()

    def fake_run(bundle: Path, source: str, job_path: Path) -> None:
        with lock:
            state["n"] += 1
            state["max"] = max(state["max"], state["n"])  # observed concurrency
        try:
            order.append(source)
            if source == "boom":
                raise RuntimeError("curate blew up")  # worker must not die
            time.sleep(0.02)
        finally:
            with lock:
                state["n"] -= 1

    monkeypatch.setattr(worker.curate, "run", fake_run)
    worker.ensure_started()
    for s in ["s0", "s1", "boom", "s2", "s3"]:
        worker.submit(Path("/b"), s, Path(f"/j/{s}.json"))
    worker._q.join()

    assert state["max"] == 1                       # never two at once
    assert order == ["s0", "s1", "boom", "s2", "s3"]  # FIFO; queue kept going past the failure


def test_a_pushed_job_packs_loose_objects_after_its_waiter_is_released(tmp_path: Path, monkeypatch) -> None:
    """Loose objects never pile up to Git's own gc.auto: the worker runs `git gc --auto` after a
    job that pushed, under the writer lock but once the request waiting on the job is answered."""
    seen: list[tuple] = []

    def fake_changeset(bundle: Path, job_path: Path) -> None:
        pushed = job_path.stem == "pushed"
        job_path.write_text(json.dumps({"status": "done" if pushed else "rejected", "git": {"pushed": pushed}}))

    def gc_auto(root: Path) -> None:
        seen.append((root.name, worker._mutation_lock.locked(), all(event.is_set() for event in waiters)))

    monkeypatch.setattr(worker, "_run_changeset", fake_changeset)
    monkeypatch.setattr(worker.curate, "_gc_auto", gc_auto)
    worker.ensure_started()
    jobs = [tmp_path / "rejected.json", tmp_path / "pushed.json"]
    waiters = [worker._finished.setdefault(job, threading.Event()) for job in jobs]
    for job in jobs:
        worker.submit_changeset(tmp_path, job)
    worker._q.join()

    assert seen == [(tmp_path.name, True, True)]
    assert worker.curate._git(tmp_path, "config", "gc.auto").stdout.strip() == "0"  # no gc inside a transaction


@pytest.mark.parametrize("audits", ["auto", "manual", "off"])
def test_one_serial_queue_runs_changesets_then_audits_then_ingests(monkeypatch, audits: str) -> None:
    # Codex audits go ahead of Codex ingests only in a bundle whose changesets commit (the flag)
    # and queue their own audits: a manual (shadow) bundle's requested audits keep the FIFO.
    commits = audits == "auto"
    monkeypatch.setattr(worker, "COMMIT_BUNDLES", frozenset({"b"} if audits != "off" else ()))
    monkeypatch.setattr(worker, "AUDIT_BUNDLES", frozenset({"b"} if commits else ()))
    events = []
    state = {"active": 0, "max": 0}
    lock = threading.Lock()
    release = threading.Event()

    def record(kind):
        def _run(_bundle, subject, *_job_path):
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            try:
                if subject == "running":
                    release.wait(5)  # a Codex pass holds the lock while the others queue
                events.append((kind, subject))
                time.sleep(0.01)
            finally:
                with lock:
                    state["active"] -= 1
        return _run

    monkeypatch.setattr(worker.curate, "run", record("ingest"))
    monkeypatch.setattr(worker.audit, "run", record("audit"))
    monkeypatch.setattr(worker, "_run_changeset", lambda bundle, job_path: record("changeset")(bundle, job_path.stem))
    worker.ensure_started()
    worker.submit(Path("/b"), "running", Path("/j/running.json"))
    deadline = time.monotonic() + 5
    while not state["active"] and time.monotonic() < deadline:
        time.sleep(0.01)
    worker.submit(Path("/b"), "source-a", Path("/j/a.json"))
    worker.submit_audit(Path("/b"), "parent-a", Path("/j/audit-a.json"))
    worker.submit(Path("/b"), "source-b", Path("/j/b.json"))
    worker.submit_changeset(Path("/b"), Path("/j/cs-a.json"))
    worker.submit_audit(Path("/b"), "parent-b", Path("/j/audit-b.json"))
    release.set()
    worker._q.join()

    # Never two at once, the running pass is not preempted, then design §2.6's order:
    # changesets, Codex audits, Codex ingests, each first in first out. Otherwise legacy
    # Codex work keeps today's single FIFO.
    assert state["max"] == 1
    codex = [("audit", "parent-a"), ("audit", "parent-b"), ("ingest", "source-a"), ("ingest", "source-b")] \
        if commits else [("ingest", "source-a"), ("audit", "parent-a"), ("ingest", "source-b"), ("audit", "parent-b")]
    assert events == [("ingest", "running"), ("changeset", "cs-a"), *codex]


def test_codex_audits_wait_while_a_maintainer_run_holds_the_lease(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(worker, "DEFER_POLL_S", 0.02)
    monkeypatch.setattr(worker, "COMMIT_BUNDLES", frozenset({tmp_path.name}))
    events = []
    monkeypatch.setattr(worker.curate, "run", lambda _bundle, subject, _job: events.append(("ingest", subject)))
    monkeypatch.setattr(worker.audit, "run", lambda _bundle, subject, _job: events.append(("audit", subject)))
    run = {"principal": "process:ai-wiki-maintainer", "run": "WAIO-1"}
    M.acquire_lease(tmp_path, "maintainer", **run)
    worker.ensure_started()
    worker.submit_audit(tmp_path, "parent-a", tmp_path / "audit-a.json")
    worker.submit(tmp_path, "source-a", tmp_path / "a.json")
    deadline = time.monotonic() + 5
    while not events and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)  # many polls later, the audit still waits for the run
    assert events == [("ingest", "source-a")]

    M.release_lease(tmp_path, "maintainer", **run)
    worker._q.join()
    assert events == [("ingest", "source-a"), ("audit", "parent-a")]

    # An expired lease (a run that died) does not hold audits back either.
    M.acquire_lease(tmp_path, "maintainer", **run)
    worker.submit_audit(tmp_path, "parent-b", tmp_path / "audit-b.json")
    time.sleep(0.1)
    assert events[-1] == ("audit", "parent-a")
    later = M._now() + M.LEASE_TTL
    monkeypatch.setattr(M, "_now", lambda: later)
    worker._q.join()
    assert events[-1] == ("audit", "parent-b")



def test_a_lease_on_a_bundle_that_commits_no_changesets_defers_no_audit(tmp_path: Path, monkeypatch) -> None:
    # Today's writer, or the phase 1 production bundle: whoever holds a maintainer lease
    # there (a shared legacy token could take one) never holds the P0 audits back.
    monkeypatch.setattr(worker, "DEFER_POLL_S", 0.02)
    monkeypatch.setattr(worker, "COMMIT_BUNDLES", frozenset({"solvely-wiki-shadow"}))
    events = []
    monkeypatch.setattr(worker.audit, "run", lambda _bundle, subject, _job: events.append(("audit", subject)))
    M.acquire_lease(tmp_path, "maintainer", principal="member:legacy-token", run="anyone-1")
    worker.ensure_started()

    worker.submit_audit(tmp_path, "parent-a", tmp_path / "audit-a.json")
    worker._q.join()

    assert events == [("audit", "parent-a")] and worker._deferred == []
    assert M.active_lease(tmp_path, "maintainer") is not None

def test_recover_rolls_back_precommit_tree_and_restores_ignored_inbox(tmp_path: Path) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    source_rel = "sources/inbox/raw.md.source"
    raw = b"immutable raw\n"
    recovery = bundle / ".okf" / "recovery" / "job1.source"
    recovery.parent.mkdir(parents=True)
    recovery.write_bytes(raw)
    (bundle / "index.md").write_text("half written\n", encoding="utf-8")
    (bundle / "features").mkdir()
    (bundle / "features" / "half.md").write_text("half\n", encoding="utf-8")
    job_path = bundle / ".okf" / "jobs" / "job1.json"
    job_path.write_text(json.dumps({
        "id": "job1", "kind": "ingest", "status": "running", "phase": "prepared",
        "base_revision": base, "base_branch": "main", "source": source_rel,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "recovery_source": ".okf/recovery/job1.source",
    }), encoding="utf-8")

    ready = worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert ready is True
    assert job["status"] == "failed" and job["phase"] == "rolled_back"
    assert "rolled back to base revision" in job["error"]
    assert _git(repo, "rev-parse", "HEAD") == base
    status = _git(repo, "status", "--porcelain", "--untracked-files=all").splitlines()
    assert "?? .okf/jobs/job1.json" in status
    assert all("features/half.md" not in line for line in status)
    assert (bundle / source_rel).read_bytes() == raw
    assert not recovery.exists()
    assert not (bundle / "features" / "half.md").exists()


def test_recover_rolls_back_local_unpushed_commit(tmp_path: Path) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("local job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "job commit")
    commit = _git(repo, "rev-parse", "HEAD")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")

    worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "failed" and job["phase"] == "rolled_back"
    assert _git(repo, "rev-parse", "HEAD") == base
    assert (bundle / "index.md").read_text(encoding="utf-8") == "base\n"


def test_recover_keeps_commit_already_pushed_before_final_job_save(tmp_path: Path) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("published job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published job")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "validation": {"status": "passed", "error_count": 0},
        "audit": {"status": "passed", "verified_concepts": [], "unverified_concepts": []},
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")

    worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "done" and job["phase"] == "done"
    assert job["git"]["pushed"] is True
    assert job["recovered"] == "remote_contains_commit"
    assert _git(repo, "rev-parse", "HEAD") == commit
    assert (bundle / "index.md").read_text(encoding="utf-8") == "published job\n"


def test_recover_keeps_valid_durable_commit_without_remote(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    bundle = repo
    (bundle / ".okf" / "jobs").mkdir(parents=True)
    (bundle / "index.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (bundle / "index.md").write_text("local durable job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "local job")
    commit = _git(repo, "rev-parse", "HEAD")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "validation": {"status": "passed", "error_count": 0},
        "audit": {"status": "passed", "verified_concepts": [], "unverified_concepts": []},
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")

    assert worker.recover([bundle]) is True

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "done" and job["phase"] == "done"
    assert job["git"]["pushed"] is False
    assert job["recovered"] == "local_contains_commit"
    assert _git(repo, "rev-parse", "HEAD") == commit


def test_recover_pushed_job_fast_forwards_to_newer_remote_head(tmp_path: Path) -> None:
    repo, bundle, remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("published job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "job C")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")

    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    _git(other, "config", "user.name", "Other")
    _git(other, "config", "user.email", "other@example.com")
    (other / "later.md").write_text("remote D\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "later D")
    remote_head = _git(other, "rev-parse", "HEAD")
    _git(other, "push", "-q", "origin", "main")

    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "validation": {"status": "passed", "error_count": 0},
        "audit": {"status": "passed", "verified_concepts": [], "unverified_concepts": []},
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")

    ready = worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert ready is True
    assert job["status"] == "done" and job["git"]["commit"] == commit
    assert _git(repo, "rev-parse", "HEAD") == remote_head
    assert (repo / "later.md").read_text(encoding="utf-8") == "remote D\n"


def test_recover_keeps_running_when_remote_containment_is_unknown(
    tmp_path: Path, monkeypatch,
) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("published job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published job")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")
    real_git = worker.curate._git

    def fail_fetch(root: Path, *args: str, **kwargs):
        if args[:2] == ("fetch", "--quiet"):
            return subprocess.CompletedProcess(["git", "fetch"], 1, "", "network down")
        return real_git(root, *args, **kwargs)

    monkeypatch.setattr(worker.curate, "_git", fail_fetch)

    ready = worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert ready is False
    assert job["status"] == "running" and job["phase"] == "committed"
    assert "retry recovery" in job["recovery_pending"]
    assert "finished" not in job
    assert _git(repo, "rev-parse", "HEAD") == commit
    assert (bundle / "index.md").read_text(encoding="utf-8") == "published job\n"


def test_recover_does_not_reset_when_durable_branch_mismatches(tmp_path: Path) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("do not erase\n", encoding="utf-8")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "prepared",
        "base_revision": base, "base_branch": "different-branch",
    }), encoding="utf-8")

    worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "failed"
    assert "branch does not match" in job["error"]
    assert (bundle / "index.md").read_text(encoding="utf-8") == "do not erase\n"


def test_recover_never_resets_enclosing_repository_for_subdir_bundle(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")
    bundle = repo / "kb"
    (bundle / ".okf" / "jobs").mkdir(parents=True)
    (repo / "sibling.md").write_text("base\n", encoding="utf-8")
    (bundle / "index.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "sibling.md").write_text("must survive\n", encoding="utf-8")
    job_path = bundle / ".okf" / "jobs" / "job.json"
    job_path.write_text(json.dumps({
        "id": "job", "kind": "audit", "status": "running", "phase": "prepared",
        "base_revision": base, "base_branch": "main",
    }), encoding="utf-8")

    assert worker.recover([bundle]) is True

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "failed"
    assert "does not own its Git repository" in job["error"]
    assert (repo / "sibling.md").read_text(encoding="utf-8") == "must survive\n"


def test_recover_does_not_finish_pushed_commit_without_durable_audit_report(tmp_path: Path) -> None:
    repo, bundle, _remote, base = _repo(tmp_path)
    (bundle / "index.md").write_text("published job\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "published job")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "push", "-q", "origin", "main")
    job_path = bundle / ".okf" / "jobs" / "audit1.json"
    job_path.write_text(json.dumps({
        "id": "audit1", "kind": "audit", "status": "running", "phase": "committed",
        "base_revision": base, "base_branch": "main", "commit": commit,
        "git": {"committed": True, "pushed": False, "commit": commit},
    }), encoding="utf-8")

    worker.recover([bundle])

    job = json.loads(job_path.read_text(encoding="utf-8"))
    assert job["status"] == "failed"
    assert "durable audit result is incomplete" in job["error"]
    # Published state is retained even though orchestration must not treat the
    # incomplete job record as a successful audit.
    assert _git(repo, "rev-parse", "HEAD") == commit


def test_recover_reconciles_all_running_jobs_before_enqueuing_queued(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "kb"
    jobs = bundle / ".okf" / "jobs"
    jobs.mkdir(parents=True)
    # Filename order deliberately puts the queued job first; the old one-pass
    # recovery could start it before resetting the later interrupted transaction.
    (jobs / "a-queued.json").write_text(json.dumps({
        "id": "a-queued", "kind": "ingest", "status": "queued",
        "source": "sources/inbox/a.md.source",
    }), encoding="utf-8")
    (jobs / "z-running.json").write_text(json.dumps({
        "id": "z-running", "kind": "audit", "status": "running",
    }), encoding="utf-8")
    events = []
    monkeypatch.setattr(
        worker, "_reconcile_running",
        lambda _bundle, _job: events.append("reconcile") or "rolled back",
    )
    monkeypatch.setattr(
        worker, "submit",
        lambda _bundle, _source, _path: events.append("enqueue"),
    )

    worker.recover([bundle])

    assert events == ["reconcile", "enqueue"]


def test_gc_auto_config_enforces_memory_and_pack_bounds(tmp_path: Path) -> None:
    """GC_AUTO must bound delta window, delta cache, big-pack preservation, and packed-git mmap
    without lowering core.bigFileThreshold or pack.depth (which cause severe pack bloat)."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    # Set conflicting local repo config to prove GC_AUTO -c flags override it.
    _git(repo, "config", "gc.auto", "0")
    _git(repo, "config", "pack.threads", "8")

    expected = {
        "gc.auto": "256",
        "gc.autoPackLimit": "10",
        "gc.autoDetach": "false",
        "gc.bigPackThreshold": "128m",
        "pack.threads": "1",
        "pack.windowMemory": "128m",
        "pack.deltaCacheSize": "64m",
        "core.packedGitLimit": "128m",
        "core.packedGitWindowSize": "32m",
    }
    for key, value in expected.items():
        res = subprocess.run(
            ["git", "-C", str(repo), *worker.curate.GC_AUTO, "config", "--get", key],
            check=True, capture_output=True, text=True,
        )
        assert res.stdout.strip() == value, f"{key}: expected {value!r}, got {res.stdout.strip()!r}"

    joined = " ".join(worker.curate.GC_AUTO).lower()
    assert "bigfilethreshold" not in joined
    assert "pack.depth" not in joined
    assert worker.curate.GC_TIMEOUT_S >= 300
    assert worker.curate.GC_TIMEOUT_S > worker.curate.GIT_TIMEOUT_S


def test_gc_auto_runs_cleanly_and_packs_real_repo(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """_gc_auto packs loose objects on a real repo using GC_AUTO, returns True, and emits no warnings."""
    repo, _bundle, _remote, _base = _repo(tmp_path)
    # Commit reachable files until objects/17 holds >=2 loose objects so gc.auto=256 triggers.
    d17 = repo / ".git" / "objects" / "17"
    i = 0
    while not d17.is_dir() or len(list(d17.iterdir())) < 2:
        i += 1
        assert i < 5000
        candidate = f"gc-pack-file-{i}\n"
        oid = subprocess.check_output(
            ["git", "-C", str(repo), "hash-object", "--stdin"], input=candidate, text=True,
        ).strip()
        if oid.startswith("17"):
            (repo / f"f{i}.txt").write_text(candidate, encoding="utf-8")
            _git(repo, "add", f"f{i}.txt")
            _git(repo, "-c", "gc.auto=0", "-c", "maintenance.auto=false", "commit", "-q", "-m", f"add f{i}")

    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok = worker.curate._gc_auto(repo)

    assert ok is True
    assert not caplog.records
    counts = dict(
        line.split(": ", 1)
        for line in _git(repo, "count-objects", "-v").splitlines()
        if ": " in line
    )
    assert int(counts["packs"]) >= 1
    assert int(counts["count"]) == 0
    assert worker.curate._git(repo, "config", "gc.auto").stdout.strip() == "0"


def test_gc_auto_logs_warning_and_returns_false_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Non-zero git gc exit returns False, passes every GC_AUTO flag, and logs a redacted WARNING."""
    argv_file = tmp_path / "argv.txt"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text(
        f"#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {shlex.quote(str(argv_file))}\n"
        f"echo 'fatal: pack failed Authorization: Bearer secret-tok-12345' >&2\n"
        f"exit 128\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    repo = tmp_path / "my-bundle"
    repo.mkdir()
    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok = worker.curate._gc_auto(repo)

    assert ok is False
    assert argv_file.read_text(encoding="utf-8").splitlines() == [
        "-C", str(repo), *worker.curate.GC_AUTO, "gc", "--auto", "--quiet",
    ]
    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.levelno == logging.WARNING
    assert "my-bundle" in rec.message
    assert "rc=128" in rec.message
    assert "fatal: pack failed" in rec.message
    assert "<redacted>" in rec.message
    assert "secret-tok-12345" not in rec.message

    # Whitespace-only stderr must not mask stdout, and non-UTF-8 bytes must not raise.
    caplog.clear()
    py_emit = "import sys; sys.stderr.buffer.write(b'   \\n'); sys.stdout.buffer.write(b'stdout-msg \\xff ok\\n')"
    fake_git.write_text(
        f"#!/bin/sh\n"
        f"{shlex.quote(sys.executable)} -c {shlex.quote(py_emit)}\n"
        f"exit 1\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok_bin = worker.curate._gc_auto(repo)
    assert ok_bin is False
    assert len(caplog.records) == 1
    assert "stdout-msg" in caplog.records[0].message


def test_gc_auto_timeout_kills_process_group_and_logs_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Timeout kills both git child and spawned grandchild processes and logs a redacted WARNING."""
    pid_file = tmp_path / "grandchild.pid"
    pid_tmp = tmp_path / "grandchild.pid.tmp"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    q_tmp = shlex.quote(str(pid_tmp))
    q_pid = shlex.quote(str(pid_file))
    fake_git.write_text(
        f"#!/bin/sh\n"
        f"echo 'repacking Authorization: Bearer timeout-secret-77' >&2\n"
        f"sleep 60 &\n"
        f"printf '%s\\n' \"$!\" > {q_tmp} && mv {q_tmp} {q_pid}\n"
        f"exec sleep 60\n",
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    repo = tmp_path / "slow-bundle"
    repo.mkdir()
    grandchild_pid: int | None = None
    try:
        with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
            ok = worker.curate._gc_auto(repo, timeout=1.0)

        assert ok is False
        assert len(caplog.records) == 1
        msg = caplog.records[0].message
        assert caplog.records[0].levelno == logging.WARNING
        assert "timed out" in msg
        assert "slow-bundle" in msg
        assert "limit=1.0s" in msg
        assert "repacking" in msg
        assert "<redacted>" in msg
        assert "timeout-secret-77" not in msg

        assert pid_file.is_file()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                alive = False
                break
        assert not alive, f"grandchild pid {grandchild_pid} survived _gc_auto timeout"
    finally:
        if grandchild_pid is not None:
            try:
                os.kill(grandchild_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_gc_auto_timeout_cleanup_handles_killpg_eperm_and_closes_pipes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """PermissionError from os.killpg or post-SIGKILL wait timeout must not escape _gc_auto or leak pipes."""
    closed: list[str] = []
    calls: list[str] = []

    class FakeStream:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    class FakeProc:
        pid = 999999
        returncode = None

        def __init__(self) -> None:
            self.stdout = FakeStream("stdout")
            self.stderr = FakeStream("stderr")
            self._comm = 0

        def poll(self):
            return self.returncode

        def terminate(self) -> None:
            calls.append("terminate")

        def kill(self) -> None:
            calls.append("kill")

        def wait(self, timeout=None):
            calls.append(f"wait:{timeout}")
            raise subprocess.TimeoutExpired(["git"], timeout or 0)

        def communicate(self, timeout=None):
            self._comm += 1
            raise subprocess.TimeoutExpired(
                ["git"], timeout or 0, output=b"", stderr=b"partial Authorization: Bearer leak-42",
            )

    monkeypatch.setattr(worker.curate.subprocess, "Popen", lambda *_a, **_kw: FakeProc())
    monkeypatch.setattr(worker.curate.os, "killpg", lambda *_a: (_ for _ in ()).throw(PermissionError("EPERM")))

    repo = tmp_path / "eperm-bundle"
    repo.mkdir()
    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok = worker.curate._gc_auto(repo, timeout=0.1)

    assert ok is False
    assert "terminate" in calls
    assert "kill" in calls
    assert sorted(closed) == ["stderr", "stdout"]
    assert len(caplog.records) == 1
    msg = caplog.records[0].message
    assert "eperm-bundle" in msg
    assert "partial" in msg
    assert "<redacted>" in msg
    assert "leak-42" not in msg


def test_gc_auto_communicate_oserror_terminates_and_logs_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """An OSError during communicate() cleans up the process group, closes pipes, and returns False."""
    terminated: list[int] = []
    closed: list[str] = []

    class FakeStream:
        def __init__(self, name: str) -> None:
            self.name = name

        def close(self) -> None:
            closed.append(self.name)

    class FakeProc:
        pid = 888888
        returncode = None

        def __init__(self) -> None:
            self.stdout = FakeStream("stdout")
            self.stderr = FakeStream("stderr")

        def communicate(self, timeout=None):
            raise OSError("broken pipe")

    monkeypatch.setattr(worker.curate.subprocess, "Popen", lambda *_a, **_kw: FakeProc())
    monkeypatch.setattr(worker.curate, "_terminate_agent_group", lambda proc: terminated.append(proc.pid))

    repo = tmp_path / "ioerr-bundle"
    repo.mkdir()
    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok = worker.curate._gc_auto(repo)

    assert ok is False
    assert terminated == [888888]
    assert sorted(closed) == ["stderr", "stdout"]
    assert len(caplog.records) == 1
    assert "io error" in caplog.records[0].message
    assert "broken pipe" in caplog.records[0].message


def test_gc_auto_logs_warning_on_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("git executable missing")

    monkeypatch.setattr(worker.curate.subprocess, "Popen", boom)
    repo = tmp_path / "missing-git-bundle"
    repo.mkdir()
    with caplog.at_level(logging.WARNING, logger="aiwiki.runtime.curate"):
        ok = worker.curate._gc_auto(repo)

    assert ok is False
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "missing-git-bundle" in caplog.records[0].message
    assert "failed to start" in caplog.records[0].message


def test_pack_after_push_logs_warning_instead_of_swallowing_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Housekeeping exceptions in _pack_after_push must log WARNING rather than silently passing."""
    job_path = tmp_path / "j1.json"
    job_path.write_text(json.dumps({"status": "done", "git": {"pushed": True}}), encoding="utf-8")

    def boom(_bundle: Path) -> bool:
        raise RuntimeError("disk full Authorization: Bearer topsecret-999")

    monkeypatch.setattr(worker.curate, "_gc_auto", boom)
    with caplog.at_level(logging.WARNING, logger="aiwiki.service.worker"):
        worker._pack_after_push(tmp_path, job_path)

    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.levelno == logging.WARNING
    assert tmp_path.name in rec.message
    assert "j1.json" in rec.message
    assert "disk full" in rec.message
    assert "topsecret-999" not in rec.message

    # Missing job file or non-pushed job should not emit warnings.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="aiwiki.service.worker"):
        worker._pack_after_push(tmp_path, tmp_path / "does-not-exist.json")
        unpushed = tmp_path / "unpushed.json"
        unpushed.write_text(json.dumps({"status": "done", "git": {"pushed": False}}), encoding="utf-8")
        worker._pack_after_push(tmp_path, unpushed)
    assert not caplog.records

    # Corrupt JSON should log a WARNING rather than crashing or failing silently.
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="aiwiki.service.worker"):
        worker._pack_after_push(tmp_path, corrupt)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "corrupt.json" in caplog.records[0].message

    # Non-ENOENT OSError from Path.is_file() must also be caught inside try/except so the worker thread survives.
    caplog.clear()
    orig_is_file = Path.is_file
    monkeypatch.setattr(
        Path, "is_file",
        lambda self: (_ for _ in ()).throw(PermissionError("EACCES")) if self == job_path else orig_is_file(self),
    )
    with caplog.at_level(logging.WARNING, logger="aiwiki.service.worker"):
        worker._pack_after_push(tmp_path, job_path)
    assert len(caplog.records) == 1
    assert caplog.records[0].levelno == logging.WARNING
    assert "EACCES" in caplog.records[0].message
