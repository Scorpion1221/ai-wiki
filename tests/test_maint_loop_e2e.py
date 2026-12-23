"""The maintainer loop end to end (design §4, §10.4; acceptance §13 W9).

A temporary bundle behind a bare remote is served by the real gate through a TestClient;
the collectors scan a real reference repository and the fake ``multica``. A deterministic
fake agent drives ``maint begin/next/add-evidence/skip/park/split/end`` and ``propose``
through the CLI in-process, choosing each item's fate by its topic, as the Maintainer's
triage would. The run's report is compared with a golden file after its ids, commit shas
and times are replaced by stable placeholders.
"""
from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from gate_fixture import CURATOR, METRIC, Gate, git

from aiwiki import version
from aiwiki.cli import main as cli
from aiwiki.cli import maint, workspace
from aiwiki.cli.maint import MaintError
from aiwiki.engine.document import parse_document
from aiwiki.maint import collect_repos
from aiwiki.runtime import failure

FAKE = Path(__file__).with_name("fake_multica.py")
GOLDEN = Path(__file__).parent / "fixtures" / "maint_loop_report.md"
RUN = "WAIO-9"
T0 = "2026-01-01T00:00:00Z"
PROBE = "metrics/probe-retry-cap.md"


@pytest.fixture
def loop(tmp_path, monkeypatch):
    gate = Gate(tmp_path, monkeypatch)
    gate.calls = gate.connect()
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    monkeypatch.setattr(workspace, "POLL_S", 0.02)
    tools = tmp_path / "bin"
    tools.mkdir()
    for name, script in (("multica", f'exec "{sys.executable}" "{FAKE}" "$@"'), ("uv", "exit 0")):
        (tools / name).write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_MULTICA_STATE", str(tmp_path / "multica.json"))
    monkeypatch.delenv("MULTICA_ISSUE_ID", raising=False)
    multica({"runs": [], "issues": [issue()], "comments": {"issue-7": [
        {"id": "c-1", "author_id": "m-1", "author_type": "member", "type": "comment",
         "created_at": "2026-01-02T00:00:00Z", "content": "We decided to keep the retry cap at 3."},
        {"id": "c-2", "author_id": "agent-maintainer", "author_type": "agent", "type": "comment",
         "created_at": "2026-01-02T00:05:00Z", "content": "maintenance report"}]}}, tmp_path)
    reference = tmp_path / "reference"
    reference.mkdir()
    remote, work, first = control_repo(tmp_path)
    (reference / "control").symlink_to(work, target_is_directory=True)
    config = tmp_path / "maint.json"
    config.write_text(json.dumps({"repos": {"root": str(reference)},
                                  "issues": {"autopilot": "ap-maint", "exclude_agents": ["agent-maintainer"]}}),
                      encoding="utf-8")
    yield {"gate": gate, "tmp": tmp_path, "remote": remote, "work": work, "first": first, "config": config,
           "st": tmp_path / "st", "identity": collect_repos.canonical_remote(str(remote))}
    gate.close()


def multica(state: dict, tmp_path: Path) -> None:
    (tmp_path / "multica.json").write_text(json.dumps(state), encoding="utf-8")


def issue() -> dict:
    return {"id": "issue-7", "identifier": "WAIO-7", "title": "Retry cap", "status": "done",
            "description": "Should retries be capped?", "created_at": "2026-01-01T12:00:00Z",
            "updated_at": "2026-01-02T00:05:00Z", "last_activity_at": "2026-01-02T00:05:00Z", "metadata": {},
            "assignee_type": "member", "assignee_id": "m-1"}


def commit(work: Path, message: str, files: dict[str, str]) -> str:
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text, encoding="utf-8")
    git(work, "add", "-A")
    git(work, "commit", "-qm", message)
    git(work, "push", "-q", "origin", "HEAD:main")
    return git(work, "rev-parse", "HEAD")


def control_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    remote = tmp_path / "control.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "control-work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    git(work, "config", "user.email", "t@local")
    git(work, "config", "user.name", "t")
    first = commit(work, "initial", {
        "README.md": "control\n", "tasks/funnel/README.md": "# Funnel task\n\nOwner: web team\n",
        "memory/learnings.md": "- first lesson\n", "docs/a.md": "# A\n", "docs/b.md": "# B\n",
        "src/app.ts": "export {}\n",
        "deploy/app.secret.yaml": "kind: Secret\nstringData:\n  JWT_SECRET: a1b2c3d4e5f6\n",
        "deploy/config.yaml": "apiVersion: v1\nkind: Secret\nstringData:\n  E2B_API_KEY: e2b0f1e2d3c4\n"})
    return remote, work, first


def wiki(capsys, *args) -> tuple[int, str]:
    capsys.readouterr()
    try:
        code = cli.main([str(arg) for arg in args])
    except SystemExit as exit_:
        code = exit_.code
    return code, capsys.readouterr().out


def wiki_json(capsys, *args) -> tuple[int, dict]:
    """The command's JSON, after whatever the in-process writer printed while it ran."""
    code, out = wiki(capsys, *args, "--json")
    return code, json.loads(out[out.rfind("\n{\n") + 1:] if not out.startswith("{") else out)


def v4(loop: dict, sha: str) -> Path:
    """A P0 v4 checkpoint naming the control repository at ``sha`` and the issues cursor at T0."""
    path = loop["tmp"] / "v4.json"
    path.write_text(json.dumps({"checkpoint": {
        "version": 4, "repo_root": str(loop["tmp"] / "reference"), "completed_at": T0,
        "issues": {"updated_at": T0, "id": "0"},
        "repos": {collect_repos.repo_id(loop["identity"]): {
            "name": "control", "remote_url": str(loop["remote"]), "branch": "main", "sha": sha}}}}),
        encoding="utf-8")
    return path


def normalized(text: str, tmp_path: Path) -> str:
    """Ids, shas and times as placeholders numbered by first appearance; the temp dir as <tmp>."""
    for path in sorted({str(tmp_path.resolve()), str(tmp_path)}, key=len, reverse=True):
        text = text.replace(path, "<tmp>")
    text = re.sub(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", "<time>", text)
    names: dict[str, str] = {}
    return re.sub(r"(?<![0-9A-Za-z])[0-9a-f]{7,64}(?![0-9A-Za-z])",
                  lambda match: names.setdefault(match[0], f"<h{len(names) + 1}>"), text)


def item(loop: dict, item_id: str) -> dict:
    response = loop["gate"].client.get(f"/maint/items/{item_id}", params={"bundle": "kb-a"},
                                       headers=loop["gate"].headers())
    assert response.status_code == 200, response.text
    return response.json()


def maint_file(loop: dict, *parts: str) -> Path:
    return loop["gate"].root / "kb-a" / ".okf" / "maint" / Path(*parts)


def edit(path: Path, **changes) -> None:
    value = json.loads(path.read_text(encoding="utf-8"))
    for key, change in changes.items():
        value[key] = change(value[key]) if callable(change) else change
    path.write_text(json.dumps(value), encoding="utf-8")


def expire_lease(loop: dict) -> None:
    """The run died holding the lease (the Multica task timed out): its TTL has passed."""
    edit(maint_file(loop, "lease-maintainer.json"), renewed_at="2020-01-01T00:00:00Z",
         expires_at="2020-01-01T03:00:00Z")


def enqueue(loop: dict, topic: str, text: str) -> str:
    gate = loop["gate"]
    response = gate.client.post("/maint/items", params={"bundle": "kb-a"}, headers=gate.headers(), json={
        "items": [{"origin": {"kind": "repo"}, "topic_key": topic, "brief": topic, "files": [
            {"name": "notes.md", "content_b64": base64.b64encode(text.encode()).decode(),
             "origin": {"kind": "git-file"}}]}]})
    assert response.status_code == 200, response.text
    return response.json()["items"][0]["id"]


# --- the fake agent -------------------------------------------------------------------------------


def curate(capsys, loop: dict, brief: dict) -> None:
    ws, st, item_id = brief["commands"][0].split()[3], loop["st"], brief["item"]
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Probe retry cap",
                     "--description", "How many retries a funnel step gets", "--tags", "metric,retries",
                     "--source-id", "control-memory")
    assert code == 0, out
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Retries need a cap.[^control-memory]\n\n[^control-memory]: control memory\n")
    assert wiki_json(capsys, "maint", "next", "--state-dir", st)[0] == 12  # the edit must be proposed first
    code, verdict = wiki_json(capsys, "validate", "--dir", ws, "--item", item_id)
    assert code == 0, verdict
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", item_id, "--state-dir", st)
    assert code == 0 and receipt["status"] == "done", receipt
    loop["changeset"] = receipt["id"]


def broken(capsys, loop: dict, brief: dict) -> None:
    """A concept the local gate refuses twice, so the item is parked as model_output."""
    ws, st, item_id = brief["commands"][0].split()[3], loop["st"], brief["item"]
    (Path(ws) / "metrics" / "probe-broken.md").write_text("---\ntype: Metric\ntitle: Broken: yes: no\n---\nbody\n",
                                                           encoding="utf-8")
    assert wiki_json(capsys, "validate", "--dir", ws, "--item", item_id)[0] == 6
    code, verdict = wiki_json(capsys, "propose", "--dir", ws, "--item", item_id, "--state-dir", st)
    assert code == 6 and "yaml_parse" in {error["code"] for error in verdict["errors"]}, verdict
    code, parked = wiki_json(capsys, "maint", "park", item_id, "--class", "model_output", "--detail",
                             "yaml_parse twice", "--state-dir", st)
    assert code == 0 and parked["reverted"] == ["metrics/probe-broken.md"], parked
    assert not (Path(ws) / "metrics" / "probe-broken.md").exists()


def agent(capsys, loop: dict) -> list[int]:
    """Serial triage until the queue is empty or the budget is spent; returns the last exit."""
    st, seen = loop["st"], {}
    while True:
        code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
        if code in (10, 11):
            return code, seen
        assert code == 0, brief
        assert len(json.dumps(brief).encode()) <= 2048
        topic, item_id = brief["topic_key"], brief["item"]
        seen[topic] = item_id
        if topic.endswith("#memory/learnings.md"):
            curate(capsys, loop, brief)
        elif topic.endswith("#tasks/funnel"):
            ref = f"{loop['remote']}@{loop['head'][:10]}:tasks/funnel/README.md#L1-1"
            code, added = wiki_json(capsys, "maint", "add-evidence", item_id, ref, "--state-dir", st)
            assert code == 0 and Path(added["path"]).read_text(encoding="utf-8") == "# Funnel task\n", added
            code, _ = wiki_json(capsys, "maint", "park", item_id, "--class", "context", "--detail",
                                "ran out of context", "--state-dir", st)
            assert code == 0
        elif topic.startswith("issue:"):
            code, skipped = wiki_json(capsys, "maint", "skip", item_id, "--reason", "no_durable_knowledge",
                                      "--state-dir", st)
            assert code == 0 and skipped["status"] == "skipped"
        elif topic.endswith("#docs"):
            names = [file["name"] for file in brief["files"]]
            groups = [",".join(name for name in names if not name.endswith("-b.md")),
                      next(name for name in names if name.endswith("-b.md"))]
            code, split = wiki_json(capsys, "maint", "split", item_id, "--group", groups[0], "--group", groups[1],
                                    "--state-dir", st)
            assert code == 0 and len(split["children"]) == 2
        elif topic.endswith("#src"):
            broken(capsys, loop, brief)
        else:
            assert "#split-" in topic
            code, _ = wiki_json(capsys, "maint", "skip", item_id, "--reason", f"duplicate_of:{PROBE}",
                                "--state-dir", st)
            assert code == 0


# --- the loop -------------------------------------------------------------------------------------


def test_a_run_collects_triages_proposes_and_reports(loop, capsys) -> None:
    gate, st = loop["gate"], loop["st"]
    code, imported = wiki_json(capsys, "maint", "import-v4", v4(loop, loop["first"]))
    assert code == 0 and [row["outcome"] for row in imported["cursors"]] == ["created", "created"]
    loop["head"] = commit(loop["work"], "work", {
        "memory/learnings.md": "- first lesson\n- retries need a cap\n", "tasks/funnel/status.md": "# Status\n\nDone\n",
        "docs/a.md": "# A\n\nnew\n", "docs/b.md": "# B\n\nnew\n", "src/app.ts": "export const cap = 3\n"})

    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--max-items", 8, "--state-dir", st,
                            "--config", loop["config"])

    assert code == 0, begun
    assert len(json.dumps(begun).encode()) <= 2048  # the queue summary the agent reads
    assert begun["collect"]["repos"]["status"] == "ok" and begun["collect"]["repos"]["candidates"] == 4
    assert begun["collect"]["issues"]["status"] == "ok" and begun["collect"]["issues"]["candidates"] == 1
    assert begun["ready"] == {"issue": 1, "repo": 4}
    # The evidence is frozen, then the cursors move past it (design §4.3).
    repos = gate.client.get("/maint/cursors/repos", params={"bundle": "kb-a"}, headers=gate.headers()).json()
    assert repos["value"][loop["identity"]]["sha"] == loop["head"] and repos["run"] == RUN
    issues = gate.client.get("/maint/cursors/issues", params={"bundle": "kb-a"}, headers=gate.headers()).json()
    assert issues["value"]["updated_at"] > T0
    # A second begin of the same run renews its lease and collects nothing new.
    code, again = wiki_json(capsys, "maint", "begin", "--run", RUN, "--max-items", 8, "--state-dir", st,
                            "--config", loop["config"])
    assert code == 0 and again["collect"]["repos"]["candidates"] == 0 and again["budget"]["taken"] == 0

    code, seen = agent(capsys, loop)

    assert code == 10  # queue empty: the parked items wait for the next run
    status = {topic.rsplit("#", 1)[-1] if topic.startswith("repo:") else topic: item(loop, item_id)
              for topic, item_id in seen.items()}
    assert {topic: row["status"] for topic, row in status.items()} == {
        "memory/learnings.md": "curated", "tasks/funnel": "parked", "issue:WAIO-7": "skipped", "docs": "split",
        "src": "parked", "split-1": "duplicate", "split-2": "duplicate"}
    assert status["memory/learnings.md"]["resolution"]["job"] == loop["changeset"]
    assert status["src"]["attempts"]["counted"] == 1 and status["tasks/funnel"]["attempts"]["counted"] == 1
    assert sorted(status["docs"]["resolution"]["children"]) == sorted(
        [status["split-1"]["id"], status["split-2"]["id"]])
    assert any(file["name"].startswith("add-") for file in status["tasks/funnel"]["files"])
    # The commit names its changeset, principal, work item and run (design G14).
    message = git(gate.remote, "log", "-1", "--format=%B", "main")
    assert f"Changeset: {loop['changeset']}" in message and f"Principal: {CURATOR}" in message
    assert f"Work-Items: {status['memory/learnings.md']['id']}" in message and f"Run: {RUN}" in message
    assert PROBE in git(gate.remote, "show", "--name-only", "--format=", "main").splitlines()

    code, report = wiki_json(capsys, "maint", "end", "--run", RUN, "--state-dir", st)

    assert code == 0 and report["issue_status"] == "done", report
    assert report["queue"] | {"budget": None} == {
        "taken": 7, "curated": 1, "skipped": 1, "duplicate": 2, "parked": 2, "split": 1, "needs_human": 0,
        "in_progress": 0, "returned": 0, "remaining": 2, "stopped": "queue_empty", "budget": None}
    assert report["gate"] == {"submitted": 1, "items": 1, "first_pass": 1, "errors": {"yaml_parse": 1}}
    assert report["changesets"][0]["id"] == loop["changeset"]
    assert report["cursors"]["repos"]["value"] == repos["value"]  # the off-site copy admin cursor import reads
    assert report["lease"]["released"] is True
    # The run just ended wrote within the lease TTL: its workspace stays for a look; older ones go.
    assert report["workspaces_pruned"] == {"removed": 0, "freed_mb": 0}
    assert (maint.run_dir(Path(st), RUN) / "ws").is_dir()
    if os.environ.get("AIWIKI_WRITE_GOLDEN"):
        GOLDEN.write_text(normalized(report["report"], loop["tmp"]), encoding="utf-8")
    assert normalized(report["report"], loop["tmp"]) == GOLDEN.read_text(encoding="utf-8")
    lease = gate.client.get("/maint/status", params={"bundle": "kb-a"}, headers=gate.headers()).json()["leases"]
    assert not (lease["maintainer"] or {}).get("active")
    assert not list((st / "runs").glob("current-*.json"))


def test_a_failed_collector_blocks_the_issue_but_not_the_loop(loop, capsys) -> None:
    st = loop["st"]
    # No issues cursor on the writer and none configured: the issues collector cannot start.
    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--state-dir", st, "--config", loop["config"])

    assert code == 5, begun
    assert begun["collect"]["issues"]["status"] == "failed" and begun["collect"]["repos"]["status"] == "ok"
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and brief["topic_key"].startswith("rebaseline:")  # a new repository: one baseline item
    code, refused = wiki_json(capsys, "maint", "split", brief["item"], "--group", "baseline.md", "--state-dir", st)
    assert code == 2 and refused["status"] == 400  # a split needs two groups: the writer refuses the input
    code, _ = wiki_json(capsys, "maint", "skip", brief["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 0
    code, report = wiki_json(capsys, "maint", "end", "--run", RUN, "--state-dir", st)
    assert code == 0 and report["issue_status"] == "blocked" and report["blocked_by"] == ["issues"]
    # The next run collects the issues once they have a starting point; its report counts that.
    assert wiki_json(capsys, "maint", "begin", "--run", "WAIO-10", "--deadline", "5m", "--state-dir", st,
                     "--config", loop["config"])[0] == 5
    config = json.loads(loop["config"].read_text(encoding="utf-8"))
    config["issues"]["since"] = {"updated_at": T0, "id": "0"}
    loop["config"].write_text(json.dumps(config), encoding="utf-8")
    code, collected = wiki_json(capsys, "maint", "collect", "--only", "issues", "--state-dir", st,
                                "--config", loop["config"])
    assert code == 0 and collected["run"] == "WAIO-10" and collected["collect"]["issues"]["candidates"] == 1
    code, report = wiki_json(capsys, "maint", "end", "--run", "WAIO-10", "--state-dir", st)
    assert code == 0 and report["issue_status"] == "done" and report["collect"]["issues"]["created"] == 1


def test_a_collector_the_network_failed_runs_once_more(loop, capsys, monkeypatch) -> None:
    # 2026-10-29: one GET of the issues cursor timed out at begin and a whole day's issues waited.
    code, _ = wiki_json(capsys, "maint", "import-v4", v4(loop, loop["first"]))
    assert code == 0
    sleeps, cursor, reads = [], maint._cursor, []

    def flaky(bundle: str, name: str) -> dict | None:
        reads.append(name)
        if reads.count("issues") == 2:  # begin reads it once for the report, then the collector times out
            raise MaintError(f"GET /maint/cursors/{name}: the writer is unreachable (The read operation timed out)")
        return cursor(bundle, name)

    monkeypatch.setattr(maint, "_cursor", flaky)
    # maint's own name for time only: maint.time.sleep is the process's time.sleep, which a
    # subprocess wait with a timeout polls with (0.001, 0.002, …) — CI saw [0.001, 60] (2026-11-04).
    monkeypatch.setattr(maint, "time", SimpleNamespace(sleep=sleeps.append))
    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--state-dir", loop["st"],
                            "--config", loop["config"])
    assert code == 0 and begun["collect"]["issues"]["status"] == "ok", begun
    assert begun["collect"]["issues"]["candidates"] == 1 and sleeps == [maint.COLLECT_RETRY_S]

    # An answer the writer gave is no network failure: no second try, the collector fails as before.
    monkeypatch.setattr(maint, "_cursor", lambda bundle, name: (_ for _ in ()).throw(
        MaintError(f"GET /maint/cursors/{name} answered 500", status=500)))
    code, again = wiki_json(capsys, "maint", "collect", "--only", "issues", "--state-dir", loop["st"],
                            "--config", loop["config"])
    assert code == 5 and again["collect"]["issues"]["status"] == "failed" and sleeps == [maint.COLLECT_RETRY_S]


def test_the_budget_stops_the_run_and_a_preflight_failure_fails_closed(loop, capsys, monkeypatch) -> None:
    st = loop["st"]
    code, _ = wiki_json(capsys, "maint", "begin", "--run", RUN, "--max-items", 1, "--only", "repos",
                        "--state-dir", st, "--config", loop["config"])
    assert code == 0
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    code, resumed = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 11 and resumed["stopped"] == "budget"
    code, status = wiki_json(capsys, "maint", "status")
    assert code == 0 and status["leases"]["maintainer"]["run"] == RUN and status["items"]["in_progress"]["count"] == 1
    code, out = wiki(capsys, "maint", "status")
    assert code == 0 and "leases[2]" in out
    # Another run cannot begin while this one holds the lease.
    code, refused = wiki_json(capsys, "maint", "begin", "--run", "WAIO-10", "--only", "repos", "--state-dir",
                              loop["tmp"] / "st2", "--config", loop["config"])
    assert code == 4 and refused["failed"] == "lease" and refused["holder"]["run"] == RUN
    # The run's item goes back to the queue when the lease is released.
    code, report = wiki_json(capsys, "maint", "end", "--run", RUN, "--state-dir", st)
    assert code == 0 and report["queue"]["returned"] == 1 and report["items"][0]["detail"] == "interrupted 0/3"
    monkeypatch.setenv("PATH", "/nonexistent")  # no git, uv or multica: doctor fails closed
    code, failed = wiki_json(capsys, "maint", "begin", "--run", "WAIO-11", "--state-dir", st,
                             "--config", loop["config"])
    assert code == 4 and failed["failed"] == "doctor"
    assert {row["check"] for row in failed["checks"]} >= {"tool:git", "tool:multica"}


def test_a_run_that_collects_no_issues_needs_no_multica(loop, capsys, monkeypatch) -> None:
    """Draining the member inbox (or scanning repositories without the Multica registry) never
    runs `multica`, so a host without it, such as the owner's laptop (design §7), may do it."""
    tools = loop["tmp"] / "bin"
    (tools / "multica").unlink()
    (tools / "git").symlink_to(shutil.which("git"))
    monkeypatch.setenv("PATH", str(tools))  # git and uv only
    st = loop["st"]
    for only in ("inbox", "repos"):
        code, begun = wiki_json(capsys, "maint", "begin", "--run", f"WAIO-{only}", "--only", only,
                                "--deadline", "5m", "--state-dir", st, "--config", loop["config"])
        assert code == 0 and "failed" not in begun, (only, begun)
        assert wiki_json(capsys, "maint", "end", "--run", f"WAIO-{only}", "--state-dir", st)[0] == 0
    code, failed = wiki_json(capsys, "maint", "begin", "--run", "WAIO-12", "--only", "issues", "--state-dir", st,
                             "--config", loop["config"])
    assert code == 4 and [row["check"] for row in failed["checks"]] == ["tool:multica"]


def test_add_evidence_extracts_only_what_the_collectors_may_cite(loop, capsys) -> None:
    st = loop["st"]
    run_issue = {**issue(), "id": "issue-612", "identifier": "WAIO-612", "description": "Retries are uncapped.",
                 "assignee_type": "agent", "assignee_id": "agent-maintainer"}  # text the Maintainer controls
    state = json.loads((loop["tmp"] / "multica.json").read_text(encoding="utf-8"))
    multica({**state, "issues": [issue(), run_issue]}, loop["tmp"])
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                     "--config", loop["config"])[0] == 0
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    item_id = brief["item"]

    code, added = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                            "--config", loop["config"])

    assert code == 0, added
    text = Path(added["path"]).read_text(encoding="utf-8")
    assert "We decided to keep the retry cap at 3." in text and "maintenance report" not in text  # agent excluded
    refused = [
        "issue:WAIO-7#c-2",  # the Maintainer's own comment is never evidence
        "issue:WAIO-612",  # nor an issue assigned to it
        f"https://code.example/unknown.git@{loop['first'][:7]}:README.md",  # not a collected repository
        f"{loop['remote']}@{loop['first'][:7]}:../outside.md",
        f"{loop['remote']}@{loop['first'][:7]}:README.md#L5-9",  # README.md has one line
        f"{loop['remote']}@{loop['first'][:7]}:deploy/app.secret.yaml",  # a credential store, by name
        f"{loop['remote']}@{loop['first'][:7]}:deploy/config.yaml",  # and by its kind: Secret
    ]
    for ref in refused:
        code, error = wiki_json(capsys, "maint", "add-evidence", item_id, ref, "--state-dir", st,
                                "--config", loop["config"])
        assert code == 2, (ref, error)
        assert "deploy/" not in ref or "credential store" in error["error"]
    code, error = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                            "--config", loop["tmp"] / "none.json")
    assert code == 2 and "issues.exclude_agents" in error["error"]  # no exclusions configured: fail closed
    # Past argparse (after --), a remote that git would read as an option is still refused.
    code, out = wiki(capsys, "maint", "add-evidence", "--state-dir", st, item_id, "--",
                     f"--upload-pack=touch@{loop['remote']}@{loop['first'][:7]}:README.md")
    assert code == 2 and "evidence is <remote>@<commit>" in out
    files = [file["name"] for file in item(loop, item_id)["files"]]
    assert files[-1] == added["file"] and len(files) == 2


def test_add_evidence_names_what_a_cut_issue_left_out(loop, capsys) -> None:
    """A whole issue past the file limit prints the comments it does not hold whole and the command
    that freezes one of them alone; that command, as printed but for the comment's id, adds it whole."""
    st = loop["st"]
    state = json.loads((loop["tmp"] / "multica.json").read_text(encoding="utf-8"))
    long = [{"id": f"c-{n}", "author_id": "m-1", "author_type": "member", "type": "comment",
             "created_at": f"2026-01-0{n}T00:00:00Z", "content": f"reading {n} " + "x" * 9000} for n in (3, 4, 5)]
    final = {"id": "c-6", "author_id": "m-1", "author_type": "member", "type": "comment",
             "created_at": "2026-01-06T00:00:00Z", "content": "Final report: the retry cap shipped."}
    huge = {**final, "id": "c-7", "created_at": "2026-01-07T00:00:00Z", "content": "log " + "y" * 30000}
    multica({**state, "comments": {"issue-7": [*state["comments"]["issue-7"], *long, final, huge]}}, loop["tmp"])
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                     "--config", loop["config"])[0] == 0
    item_id = wiki_json(capsys, "maint", "next", "--state-dir", st)[1]["item"]

    code, added = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                            "--config", loop["config"])

    assert code == 0 and added["truncated"], added
    assert [row["comment"] for row in added["left_out"]] == ["c-5", "c-6", "c-7"]
    assert "Final report" not in Path(added["path"]).read_text(encoding="utf-8")
    stored = item(loop, item_id)["files"][-1]  # what the writer holds is the file alone: no list in its origin
    assert set(stored["origin"]) == {"kind", "issue_id", "identifier", "comments", "truncated", "redactions"}
    assert "left_out" not in stored and stored["sha256"] == added["sha256"]
    command = added["next"].replace("<comment>", "c-6").split()  # as printed, but for the comment's id
    assert command[:5] == ["ai-wiki", "maint", "add-evidence", item_id, "issue:WAIO-7#c-6"]
    assert command[-2:] == ["--state-dir", str(st)], "this run's state is not in the default directory"
    code, alone = wiki_json(capsys, *command[1:])
    assert code == 0 and not alone["truncated"] and "left_out" not in alone and "next" not in alone
    assert "Final report: the retry cap shipped." in Path(alone["path"]).read_text(encoding="utf-8")
    code, clipped = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7#c-7", "--state-dir", st,
                              "--config", loop["config"])  # one comment past the limit: clipped, nothing to name
    assert code == 0 and clipped["truncated"] and "left_out" not in clipped and "next" not in clipped
    code, out = wiki(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                     "--config", loop["config"])  # the default text output shows the list too
    assert code == 0 and "c-6" in out and "issue:WAIO-7#<comment>" in out


def test_add_evidence_reads_the_reference_checkout_before_the_network(loop, capsys) -> None:
    st, url = loop["st"], f"file://{loop['remote'].resolve()}"
    git(loop["work"], "remote", "set-url", "origin", url)  # an identity that outlives the remote itself
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                     "--config", loop["config"])[0] == 0
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    loop["remote"].rename(loop["remote"].with_name("offline.git"))  # the host cannot reach the remote

    code, added = wiki_json(capsys, "maint", "add-evidence", brief["item"], f"{url}@{loop['first'][:10]}:README.md",
                            "--state-dir", st, "--config", loop["config"])

    assert code == 0 and Path(added["path"]).read_text(encoding="utf-8") == "control\n", added


# --- recovery -------------------------------------------------------------------------------------


def begin(capsys, loop: dict, run: str, *, max_items: int | None = None, deadline: str | None = None) -> dict:
    extra = [*(("--max-items", str(max_items)) if max_items is not None else ()),
             *(("--deadline", deadline) if deadline is not None else ())]
    code, begun = wiki_json(capsys, "maint", "begin", "--run", run, "--only", "repos", *extra,
                            "--state-dir", loop["st"], "--config", loop["config"])
    assert code == 0, begun
    return begun


def test_end_reports_the_items_a_release_or_a_sweep_caps(loop, capsys) -> None:
    st = loop["st"]
    begin(capsys, loop, "R-1", max_items=1)
    enqueue(loop, "repo:x#tasks/b", "# B\n")
    for path in maint_file(loop, "items").glob("*/item.json"):  # one more claim reaches the cap
        edit(path, attempts=lambda attempts: {**attempts, "started": 7})
    code, first = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0

    code, report = wiki_json(capsys, "maint", "end", "--run", "R-1", "--state-dir", st)

    # The release interrupts the claimed item at its cap: a new needs_human item, exit 3.
    assert code == 3 and report["needs_human"] == [
        {"id": first["item"], "topic_key": first["topic_key"], "reason": "attempt_cap"}], report
    assert f"needs human: {first['item']} " in report["report"]
    # A run that dies holding its item: the next begin's sweep caps it, and that run reports it.
    begin(capsys, loop, "R-2")
    code, second = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and second["item"] != first["item"]
    expire_lease(loop)
    assert begin(capsys, loop, "R-3")["swept"]["interrupted"] == 1
    code, report = wiki_json(capsys, "maint", "end", "--run", "R-3", "--state-dir", st)
    assert code == 3 and second["item"] in {row["id"] for row in report["needs_human"]}, report


def status_fails(monkeypatch, reads: list[str], *, failing: set[int] | None = None) -> None:
    """GET /maint/status answers 524 (Cloudflare's 100 s limit) on the reads numbered in ``failing``
    (all of them when None); every other call goes to the writer."""
    call = maint._call

    def flaky(method: str, route: str, **kwargs):
        if (method, route) == ("GET", "/maint/status"):
            reads.append(route)
            if failing is None or len(reads) in failing:
                raise MaintError("GET /maint/status answered 524: error code: 524", status=524)
        return call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", flaky)


def test_begin_goes_on_when_its_status_read_fails(loop, capsys, monkeypatch) -> None:
    # 2026-11-18 11:00Z: the lease was taken and the repos collected, then the summary's status read
    # got a 524, begin exited 1 and the run stopped holding the lease for three hours.
    st, reads, writer = loop["st"], [], maint._call
    status_fails(monkeypatch, reads)
    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                            "--config", loop["config"])

    assert code == 0 and reads, begun  # by the collection, as before
    assert begun["ready"] is None and "524" in begun["status_error"], begun
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and brief["item"], brief
    monkeypatch.setattr(maint, "_call", writer)  # the writer answers again
    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                            "--config", loop["config"])
    assert code == 0 and isinstance(begun["ready"], dict) and "status_error" not in begun, begun


def test_end_releases_the_lease_when_its_status_reads_fail(loop, capsys, monkeypatch) -> None:
    # 2026-11-19 11:45Z: both `maint end` attempts got a 524 on the status read before the release,
    # so the lease stayed and the 14:00Z run was refused with lease_held.
    st, reads = loop["st"], []
    begin(capsys, loop, "R-1")
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    status_fails(monkeypatch, reads)

    code, report = wiki_json(capsys, "maint", "end", "--run", "R-1", "--state-dir", st)

    # One slow read at most: after a failed one, end skips the read after the release.
    assert code == 0 and len(reads) == 1, report
    assert report["lease"]["released"] is True and report["lease"]["interrupted"] == [brief["item"]]
    assert report["queue"]["remaining"] is None and report["needs_human"] is None
    assert len(report["status_unread"]) == 1 and "524" in report["status_unread"][0]
    lines = report["report"].splitlines()
    assert " | remaining unknown (ended)" in lines[3]
    assert "audit backlog: unknown; resubmitted 0" in report["report"]
    assert "needs human: unknown" in lines and lines.count("status unread: GET /maint/status answered 524: "
                                                           "error code: 524") == 1
    assert (maint.run_dir(Path(st), "R-1") / "report.md").read_text(encoding="utf-8") == report["report"]
    # The next run takes the lease at once.
    assert begin(capsys, loop, "R-2")["lease_expires_at"]


def test_end_reports_what_it_read_when_one_status_read_fails(loop, capsys, monkeypatch) -> None:
    st = loop["st"]
    begin(capsys, loop, "R-1", deadline="5m")
    reads: list[str] = []
    status_fails(monkeypatch, reads, failing={2})  # the read after the release

    code, report = wiki_json(capsys, "maint", "end", "--run", "R-1", "--state-dir", st)

    assert code == 0 and report["lease"]["released"] is True, report
    assert isinstance(report["queue"]["remaining"], int) and report["audit"]["mode"] == "codex"
    assert report["needs_human"] is None and len(report["status_unread"]) == 1
    begin(capsys, loop, "R-2")
    reads.clear()
    status_fails(monkeypatch, reads, failing={1})  # the read before the release

    code, report = wiki_json(capsys, "maint", "end", "--run", "R-2", "--state-dir", st)

    # The release is still sent; the read after it is skipped, so needs_human is unknown too.
    assert code == 0 and report["lease"]["released"] is True and len(reads) == 1, report
    assert report["queue"]["remaining"] is None and "audit backlog: unknown;" in report["report"]
    assert report["needs_human"] is None and "needs human: unknown" in report["report"].splitlines()


def test_a_lost_answer_or_an_expired_lease_never_strands_the_workspace(loop, capsys, monkeypatch) -> None:
    st = loop["st"]
    ws = Path(begin(capsys, loop, "R-1")["workspace"])
    enqueue(loop, "repo:x#tasks/b", "# B\n")
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    draft = ws / "metrics" / "draft.md"
    draft.write_text("---\ntype: Metric\n---\nhalf done\n", encoding="utf-8")
    code, dirty = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 12 and dirty["item"] == brief["item"] and dirty["changes"] == ["metrics/draft.md"], dirty
    real = cli._http

    def lost(method, route, **kwargs):  # the writer parks the item, then the connection drops
        answer = real(method, route, **kwargs)
        if route.endswith("/resolve"):
            raise ConnectionResetError("connection reset by peer")
        return answer

    monkeypatch.setattr(cli, "_http", lost)
    park = ("maint", "park", brief["item"], "--class", "context", "--detail", "out of context", "--state-dir", st)
    assert wiki_json(capsys, *park)[0] == 1 and draft.exists()
    monkeypatch.setattr(cli, "_http", real)

    code, parked = wiki_json(capsys, *park)

    assert code == 0 and parked["status"] == "parked" and parked["reverted"] == ["metrics/draft.md"], parked
    assert item(loop, brief["item"])["attempts"]["counted"] == 1  # parked once, not twice
    code, refused = wiki_json(capsys, "maint", "skip", brief["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 1 and refused["detail"]["code"] == "item_not_in_progress"  # not what this run did
    # The run's next item is abandoned mid-edit; its lease expires and the same run begins again.
    code, other = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and other["item"] != brief["item"]
    draft.write_text("half done again\n", encoding="utf-8")
    expire_lease(loop)
    again = begin(capsys, loop, "R-1")
    assert again["swept"]["interrupted"] == 1 and again["reclaimed"] == 1 and not draft.exists()
    code, resumed = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and resumed["item"] in (brief["item"], other["item"])


# --- Codex audit resubmission (design §4.7) --------------------------------------------------------


def audit_parent(loop: dict, parent: str, *classes: str) -> None:
    """A done ingest older than an hour whose Codex audits failed as ``classes``, oldest first."""
    jobs = loop["gate"].root / "kb-a" / ".okf" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    (jobs / f"{parent}.json").write_text(json.dumps({
        "id": parent, "kind": "ingest", "status": "done", "validation": {"status": "passed"},
        "created": "2026-01-01T00:00:00Z", "finished": "2026-01-01T00:01:00Z", "concept_files": [METRIC],
        "sha256": "0" * 64}), encoding="utf-8")
    for number, cls in enumerate(classes, 1):
        (jobs / f"{parent}-{number}.json").write_text(json.dumps({
            "id": f"{parent}-{number}", "kind": "audit", "parent_job": parent, "status": "failed",
            "created": f"2026-01-0{number + 1}T00:00:00Z", "finished": f"2026-01-0{number + 1}T00:05:00Z",
            "service": {"version": "0.3.0", "build": "build-A"},
            "failure": {"class": cls, "retryable": failure.CLASSES[cls][0], "stage": "agent", "detail": cls}}),
            encoding="utf-8")


def test_begin_resubmits_codex_audits_within_the_p0_caps(loop, capsys, monkeypatch) -> None:
    monkeypatch.setattr(version, "_BUILD", ["build-A"])  # the writer build every failed audit ran on
    audit_parent(loop, "quota0000001", "capacity", "capacity", "capacity")  # quota never counts
    audit_parent(loop, "capped000001", "model_output", "timeout", "capacity", "internal")
    audit_parent(loop, "auth00000001", "auth")  # not retryable: a human first
    audit_parent(loop, "never0000001")  # no audit yet

    begin(capsys, loop, "R-1")

    run = json.loads(next((loop["st"] / "runs").glob("R-1-*/run.json")).read_text(encoding="utf-8"))
    assert sorted(run["audits"]["resubmitted"]) == ["never0000001", "quota0000001"], run["audits"]
    assert sorted(run["audits"]["needs_human"]) == ["auth00000001", "capped000001"]
    assert not run["audits"]["refused"]


def test_a_shadow_bundle_leaves_codex_audits_to_the_admin_cron(loop, capsys) -> None:
    audit_parent(loop, "never0000001")
    config = json.loads(loop["config"].read_text(encoding="utf-8"))
    loop["config"].write_text(json.dumps({**config, "audits": {"resubmit": False}}), encoding="utf-8")

    begun = begin(capsys, loop, "R-1")

    assert begun["audits"] == {"mode": "skipped", "resubmitted": 0, "needs_human": 0}
    assert not [call for call in loop["gate"].calls if call[1].endswith("/audit")]


def test_the_item_verbs_never_guess_between_two_bundles_runs(loop, capsys) -> None:
    # Production and its shadow canary share a runtime host (design §9), so possibly a state dir.
    st = loop["st"]
    begin(capsys, loop, "R-1")
    shadow = st / "runs" / f"current-{maint._slug('kb-b')}.json"
    shadow.write_text(json.dumps({"run": "R-shadow", "bundle": "kb-b"}), encoding="utf-8")

    code, refused = wiki_json(capsys, "maint", "next", "--state-dir", st)
    mine = wiki_json(capsys, "-b", "kb-a", "maint", "next", "--state-dir", st)[0]

    assert code == 2 and "runs of kb-a, kb-b are active here; pass -b <bundle>" in refused["error"]
    assert mine in (0, 10)  # kb-a's own run, whichever item it holds
    assert wiki_json(capsys, "maint", "end", "--run", "R-1", "--state-dir", st)[0] == 0
    assert shadow.is_file() and not (st / "runs" / f"current-{maint._slug('kb-a')}.json").exists()


# --- the external auditor (design §5, §10.4; acceptance §13 W17) -----------------------------------


CAP = "playbooks/funnel-owner.md"


def fake_auditor(capsys, evidence: list[Path], concept: Path) -> str:
    """Deterministic triage: verified only when every claim of the body is in the evidence word
    for word. The concept and the frozen evidence are all it reads; never a hand-off."""
    known = "\n".join(path.read_text(encoding="utf-8") for path in evidence)
    body = concept.read_text(encoding="utf-8").split("\n---\n", 1)[1]
    claims = [re.sub(r"\[\^[^\]]+\]", "", line).strip() for line in body.splitlines()
              if line.strip() and not line.startswith(("#", "[^", "  - {"))]
    return "verified" if claims and all(claim in known for claim in claims) else "unverified"


def test_an_external_auditor_verifies_what_the_maintainer_proposed(loop, capsys) -> None:
    gate, st, ast = loop["gate"], loop["st"], loop["tmp"] / "auditor-state"
    gate.app(AIWIKI_AUDIT="external", AIWIKI_BACKLOG_EPOCH="2026-09-20T00:00:00Z")
    # The maintainer: one item of two frozen Git files, curated and proposed through the gate.
    files = [{"name": name, "content_b64": base64.b64encode(text.encode()).decode(),
              "origin": {"kind": "git-file", "remote": str(loop["remote"]), "commit": loop["first"], "path": path}}
             for name, path, text in (("S1-README.md", "tasks/funnel/README.md", "# Funnel task\n\nOwner: web team\n"),
                                      ("S2-learnings.md", "memory/learnings.md", "- first lesson\n"))]
    queued = gate.client.post("/maint/items", params={"bundle": "kb-a"}, headers=gate.headers(), json={
        "items": [{"origin": {"kind": "repo"}, "topic_key": "repo:control#tasks/funnel", "priority": 999,
                   "brief": "funnel owner", "files": files}]})
    assert queued.status_code == 200, queued.text
    ws = begin(capsys, loop, "R-1", max_items=1)["workspace"]
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and brief["topic_key"] == "repo:control#tasks/funnel", brief
    assert wiki(capsys, "concept", "new", CAP, "--dir", ws, "--type", "Playbook", "--title", "Funnel owner",
                "--description", "Who owns the funnel task", "--tags", "funnel", "--source-id", "funnel-owner")[0] == 0
    with (Path(ws) / CAP).open("a", encoding="utf-8") as concept:
        concept.write("Owner: web team[^funnel-owner]\n\n[^funnel-owner]: the task README\n")
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", brief["item"], "--state-dir", st)
    assert code == 0 and receipt["status"] == "done" and receipt["audit"] == {"mode": "external"}, receipt
    assert wiki_json(capsys, "maint", "end", "--run", "R-1", "--state-dir", st)[0] == 0

    # The auditor: its own token, lease, workspace and verdicts; the service stamps them.
    gate.connect("auditor")
    code, begun = wiki_json(capsys, "review", "begin", "--run", "AUD-1", "--state-dir", ast)
    assert code == 0 and begun["backlog"] == 2, begun  # the fixture's unverified AIO_AB, then the new concept
    decided = {}
    while (answer := wiki_json(capsys, "review", "next", "--state-dir", ast))[0] == 0:
        taken = answer[1]
        code, checked = wiki_json(capsys, "review", "evidence", taken["path"], "--state-dir", ast,
                                  "--config", loop["config"])
        assert code == 0, checked
        if taken["path"] == CAP:  # both Git parts re-read from this host's checkout, byte for byte
            assert [row["status"] for row in checked["evidence"]] == ["frozen", "match", "match"], checked
        decided[taken["path"]] = fake_auditor(capsys, [Path(path) for path in taken["evidence"]],
                                              Path(taken["concept"]))
        code, _ = wiki_json(capsys, "review", "verdict", taken["path"], decided[taken["path"]], "--note",
                            "claims compared with the frozen evidence word for word", "--state-dir", ast)
        assert code == 0
    assert answer[0] == 10 and decided == {CAP: "verified", "experiments/web-landing-page-aio-ab.md": "unverified"}
    code, sent = wiki_json(capsys, "review", "submit", "--state-dir", ast)
    assert code == 0 and sorted((row["path"], row["outcome"]) for row in sent["reviews"]) == [
        ("experiments/web-landing-page-aio-ab.md", "unverified"), (CAP, "verified")], sent
    code, report = wiki_json(capsys, "review", "end", "--run", "AUD-1", "--state-dir", ast)
    assert code == 0 and (report["reviewed"], report["verified"], report["unverified"]) == (2, 1, 1)
    assert report["backlog_remaining"] == 0 and report["lease"]["released"] is True

    published = parse_document(git(gate.remote, "show", f"main:{CAP}") + "\n").frontmatter
    assert published["status"] == "stable" and published["generated"]["by"] == CURATOR
    assert published["verified"][-1]["by"] == "process:ai-wiki-auditor"
    metadata = gate.client.get("/cat", params={"bundle": "kb-a", "path": CAP}, headers=gate.headers()).json()
    assert (metadata["metadata"]["trust"], metadata["metadata"]["verification_current"]) == ("machine-confirmed", True)
    # The maintainer can never have reached that tier: its token has no audit scope.
    assert gate.post({"schema": "ai-wiki.changeset/v1", "kind": "audit", "base_revision": gate.head(),
                      "reviews": [{"path": CAP, "base": "ch1:" + "0" * 64, "verdict": "verified"}]}).status_code == 403


def test_a_batch_of_items_is_curated_by_one_changeset(loop, capsys) -> None:
    st = loop["st"]
    first = enqueue(loop, "repo:batch#a", "Retries need a cap of 3.\n")
    second = enqueue(loop, "repo:batch#b", "The cap applies per funnel step.\n")
    code, _ = wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "inbox", "--state-dir", st,
                        "--config", loop["config"])
    assert code == 0
    code, a = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    ws = a["commands"][0].split()[3]
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Probe retry cap",
                     "--description", "How many retries a funnel step gets", "--tags", "metric,retries",
                     "--source-id", "batch-retries")
    assert code == 0, out
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Retries need a cap of 3, per funnel step.[^batch-retries]\n\n[^batch-retries]: two items\n")
    assert wiki_json(capsys, "maint", "next", "--state-dir", st)[0] == 12  # still one item at a time by default
    code, b = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    assert code == 0 and {a["item"], b["item"]} == {first, second}, b
    assert (Path(ws) / PROBE).is_file()  # the open item's edit stays in the workspace
    code, verdict = wiki_json(capsys, "validate", "--dir", ws, "--item", a["item"], "--item", b["item"])
    assert code == 0, verdict
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", a["item"], "--item", b["item"],
                              "--state-dir", st)
    assert code == 0 and receipt["status"] == "done", receipt
    assert sorted(receipt["closed_items"]) == sorted([first, second])
    assert {item(loop, first)["status"], item(loop, second)["status"]} == {"curated"}
    message = git(loop["gate"].remote, "log", "-1", "--format=%B", "main")
    assert first in message and second in message
    code, report = wiki_json(capsys, "maint", "end", "--run", RUN, "--state-dir", st)
    assert code == 0 and report["queue"]["curated"] == 2 and report["gate"]["first_pass"] == 2, report


def test_a_batch_never_closes_an_item_it_brings_no_evidence_of(loop, capsys) -> None:
    gate = loop["gate"]
    first = enqueue(loop, "repo:batch#c", "Retries need a cap of 3.\n")
    second = enqueue(loop, "repo:batch#d", "The cap applies per funnel step.\n")
    gate.client.post("/maint/lease/maintainer", params={"bundle": "kb-a"}, headers=gate.headers(run=RUN))
    request = gate.request(work_items=[first, second])
    request["evidence"] = {"id": "batch-cd", "item_files": [f"{first}/notes.md"]}
    refused = gate.post(request, run=RUN)
    assert refused.status_code == 400 and second in refused.json()["errors"][0]["message"], refused.text


def test_begin_persists_config_and_subcommands_inherit_it_when_omitted(loop, capsys, monkeypatch) -> None:
    st = loop["st"]
    monkeypatch.setattr(maint, "CONFIG", loop["tmp"] / "default-missing-maint.json")
    custom = loop["tmp"] / "maint-solvely-wiki.json"
    custom.write_text(loop["config"].read_text(encoding="utf-8"), encoding="utf-8")
    # Add long comments so one whole-issue freeze truncates and emits a `next` command.
    state = json.loads((loop["tmp"] / "multica.json").read_text(encoding="utf-8"))
    long_comments = [{"id": f"c-{n}", "author_id": "m-1", "author_type": "member", "type": "comment",
                      "created_at": f"2026-01-0{n}T00:00:00Z", "content": f"chunk {n} " + "x" * 9000}
                     for n in (3, 4, 5)]
    multica({**state, "comments": {"issue-7": [*state["comments"]["issue-7"], *long_comments]}}, loop["tmp"])
    # Pass --config as a relative path; begin must persist its resolved absolute path.
    monkeypatch.chdir(loop["tmp"])
    code, begun = wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                            "--config", custom.name)
    assert code == 0, begun
    run_record = json.loads(Path(begun["record"]).read_text(encoding="utf-8"))
    assert run_record.get("config") == str(custom.resolve()), run_record

    # Switch to a different working directory (as production runs cd into $WS).
    monkeypatch.chdir(st)
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0, brief
    item_id = brief["item"]

    # 1. add-evidence issue:... omitting --config inherits custom config and prints resolved path in `next`.
    code, added = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st)
    assert code == 0, added
    assert "We decided to keep the retry cap at 3." in Path(added["path"]).read_text(encoding="utf-8")
    assert added.get("truncated") and str(custom.resolve()) in added.get("next", ""), added
    assert "--config None" not in added.get("next", ""), added

    # 2. Repeated begin and mid-run `maint collect` omitting --config preserve and inherit custom config.
    url = f"file://{loop['remote'].resolve()}"
    git(loop["work"], "remote", "set-url", "origin", url)
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st)[0] == 0
    run_after = json.loads(Path(begun["record"]).read_text(encoding="utf-8"))
    assert run_after.get("config") == str(custom.resolve()), run_after
    code, collected = wiki_json(capsys, "maint", "collect", "--only", "repos", "--state-dir", st)
    assert code == 0 and collected["collect"]["repos"]["status"] == "ok", collected

    # 3. add-evidence git ref omitting --config inherits repos.root (works even with remote offline).
    loop["remote"].rename(loop["remote"].with_name("offline.git"))
    code, git_added = wiki_json(capsys, "maint", "add-evidence", item_id, f"{url}@{loop['first'][:10]}:README.md",
                                "--state-dir", st)
    assert code == 0 and Path(git_added["path"]).read_text(encoding="utf-8") == "control\n", git_added


def test_add_evidence_explicit_config_override_and_missing_config_error_paths(loop, capsys, monkeypatch) -> None:
    st = loop["st"]
    default_cfg = loop["tmp"] / "default-maint.json"
    monkeypatch.setattr(maint, "CONFIG", default_cfg)
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                     "--config", loop["config"])[0] == 0
    code, brief = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0, brief
    item_id = brief["item"]

    # Explicit non-existent --config overrides run.json and names the missing path.
    missing = loop["tmp"] / "missing-override.json"
    code, err = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                          "--config", missing)
    assert code == 2, err
    assert "issues.exclude_agents" in err["error"]
    assert str(missing.resolve()) in err["error"] and "not found; pass --config <path>" in err["error"], err

    # Explicit existing empty --config overrides run.json and states that the file exists.
    empty = loop["tmp"] / "empty-override.json"
    empty.write_text("{}", encoding="utf-8")
    code, err = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st,
                          "--config", empty)
    assert code == 2, err
    assert "issues.exclude_agents" in err["error"]
    assert str(empty.resolve()) in err["error"] and "exists" in err["error"] and "not found" not in err["error"], err

    # Git add-evidence failing without repos.root names the missing config path.
    url = f"file://{loop['remote'].resolve()}"
    git(loop["work"], "remote", "set-url", "origin", url)
    assert wiki_json(capsys, "maint", "begin", "--run", RUN, "--only", "repos", "--state-dir", st,
                     "--config", loop["config"])[0] == 0
    loop["remote"].rename(loop["remote"].with_name("offline.git"))
    code, err = wiki_json(capsys, "maint", "add-evidence", item_id, f"{url}@{loop['first'][:10]}:README.md",
                          "--state-dir", st, "--config", missing)
    assert code == 2, err
    assert str(missing.resolve()) in err["error"] and "not found; pass --config <path>" in err["error"], err

    # Collect with missing/empty config includes config path & existence hint in collector errors.
    code, col_missing = wiki_json(capsys, "maint", "collect", "--only", "repos,issues", "--state-dir", st,
                                  "--config", missing)
    assert code == maint.PARTIAL, col_missing
    assert str(missing.resolve()) in col_missing["collect"]["repos"]["error"]
    assert "not found; pass --config <path>" in col_missing["collect"]["repos"]["error"]
    assert str(missing.resolve()) in col_missing["collect"]["issues"]["error"]
    assert "not found; pass --config <path>" in col_missing["collect"]["issues"]["error"]
    code, col_empty = wiki_json(capsys, "maint", "collect", "--only", "repos,issues", "--state-dir", st,
                                "--config", empty)
    assert code == maint.PARTIAL, col_empty
    repos_err = col_empty["collect"]["repos"]["error"]
    issues_err = col_empty["collect"]["issues"]["error"]
    assert str(empty.resolve()) in repos_err and "exists" in repos_err and "not found" not in repos_err
    assert str(empty.resolve()) in issues_err and "exists" in issues_err and "not found" not in issues_err

    # Legacy run.json without a persisted `config` key falls back to maint.CONFIG and names it.
    run_file = maint.run_dir(Path(st), RUN) / "run.json"
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved.pop("config", None)
    run_file.write_text(json.dumps(saved), encoding="utf-8")
    code, err = wiki_json(capsys, "maint", "add-evidence", item_id, "issue:WAIO-7", "--state-dir", st)
    assert code == 2, err
    assert str(default_cfg.resolve()) in err["error"] and "not found; pass --config <path>" in err["error"], err


def test_maint_end_infers_active_run_and_fails_closed_when_unmatched_or_ambiguous(loop, capsys) -> None:
    st = loop["st"]
    # 1. Single active run: omitting --run infers the run from current-<bundle>.json.
    begin(capsys, loop, "R-END-1", deadline="5m")
    code, report = wiki_json(capsys, "maint", "end", "--state-dir", st)
    assert code == 0 and report["run"] == "R-END-1" and report["lease"]["released"] is True, report
    assert not maint._pointer(Path(st), "kb-a").exists()

    # 2. No active run remaining: omitting --run fails closed with exit 2.
    code, err = wiki_json(capsys, "maint", "end", "--state-dir", st)
    assert code == 2 and "pass --run" in err["error"], err

    # 3. Explicit -b matching active run: omitting --run succeeds.
    begin(capsys, loop, "R-END-2", deadline="5m")
    code, report = wiki_json(capsys, "-b", "kb-a", "maint", "end", "--state-dir", st)
    assert code == 0 and report["run"] == "R-END-2" and report["lease"]["released"] is True, report

    # 4. Mismatched -b or ambiguous multi-bundle without -b: fail closed without touching R-END-3.
    begin(capsys, loop, "R-END-3", deadline="5m")
    code, err = wiki_json(capsys, "-b", "other-bundle", "maint", "end", "--state-dir", st)
    assert code == 2 and "pass --run" in err["error"], err
    assert maint._pointer(Path(st), "kb-a").is_file()

    other_ptr = maint._pointer(Path(st), "kb-b")
    maint._write(other_ptr, {"run": "R-OTHER", "bundle": "kb-b"})
    code, err = wiki_json(capsys, "maint", "end", "--state-dir", st)
    assert code == 2 and "pass -b <bundle>" in err["error"], err
    # Disambiguating with -b kb-a succeeds even while kb-b pointer exists.
    code, report = wiki_json(capsys, "-b", "kb-a", "maint", "end", "--state-dir", st)
    assert code == 0 and report["run"] == "R-END-3" and report["lease"]["released"] is True, report
    other_ptr.unlink()

    # 5. Corrupted pointer (invalid run id or mismatched bundle) fails closed with exit 2.
    bad_ptr = maint._pointer(Path(st), "kb-a")
    maint._write(bad_ptr, {"run": "bad run id!", "bundle": "kb-a"})
    code, err = wiki_json(capsys, "-b", "kb-a", "maint", "end", "--state-dir", st)
    assert code == 2 and "invalid run id" in err["error"], err
    maint._write(bad_ptr, {"run": "R-WRONG", "bundle": "kb-other"})
    code, err = wiki_json(capsys, "-b", "kb-a", "maint", "end", "--state-dir", st)
    assert code == 2 and "maintains bundle" in err["error"], err
    bad_ptr.unlink()

    # 6. Explicit --run on a run without run.json still produces a blocked report (exit 4).
    code, report = wiki_json(capsys, "-b", "kb-a", "maint", "end", "--run", "R-NEVER-BEGUN", "--state-dir", st)
    assert code == maint.PREFLIGHT and report["run"] == "R-NEVER-BEGUN" and report["issue_status"] == "blocked", report


def test_deprecation_quota_429_returns_exit_6_updates_local_remaining_and_continues_run(loop, capsys) -> None:
    st = loop["st"]
    first = enqueue(loop, "repo:dep#a", "Retire old pages A and B.\n")
    second = enqueue(loop, "repo:dep#b", "Also document new probe metric and try retiring C.\n")
    code, begun = wiki_json(capsys, "maint", "begin", "--run", "R-DEP", "--only", "inbox", "--state-dir", st,
                            "--config", loop["config"])
    assert code == 0, begun
    assert begun["quotas"]["deprecations_per_day"]["limit"] == 2
    assert begun["quotas"]["deprecations_per_day"]["remaining"] == 2

    code, a = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and a["item"] in {first, second} and a["quotas"]["deprecations_remaining"] == 2, a
    assert "deprecation_hint" not in a
    ws = a["commands"][0].split()[3]

    # Retire 1 existing concept -> 1/2 deprecation quota used (remaining=1).
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", a["item"], "--state-dir", st,
                              "--retire", "experiments/ai-study-deferred-login-ab.md:retired by dep#a")
    assert code == 0 and receipt["status"] == "done", receipt

    # Next item sees deprecations_remaining=1 (no deprecation_hint yet).
    code, b = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and {a["item"], b["item"]} == {first, second}, b
    assert b["quotas"]["deprecations_remaining"] == 1 and "deprecation_hint" not in b, b

    # Create a new concept AND try 2 retirements at once (1+2 > 2 limit) -> exit 6 (NOT exit 11!),
    # AND maint.record() clamps local run.json deprecations_per_day.remaining from 1 -> 0.
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Probe metric",
                     "--description", "Tracks probe retries", "--tags", "metric,probe", "--source-id", "dep-probe")
    assert code == 0, out
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Probe retries stay capped at 3.[^dep-probe]\n\n[^dep-probe]: dep#b\n")
    code, refused = wiki_json(capsys, "propose", "--dir", ws, "--item", b["item"], "--state-dir", st,
                              "--retire", "experiments/web-landing-page-aio-ab.md:retired by dep#b",
                              "--retire", "metrics/web-landing-new-visitor-distribution-2026-09.md:retired by dep#b")
    assert code == 6 and refused["quota_scope"] == "deprecations_per_day" and refused["run_should_continue"] is True
    run_after_429 = json.loads((maint.run_dir(Path(st), "R-DEP") / "run.json").read_text(encoding="utf-8"))
    assert run_after_429["quotas"]["deprecations_per_day"]["remaining"] == 0

    # Dropping --retire succeeds in the SAME run!
    code, ok_res = wiki_json(capsys, "propose", "--dir", ws, "--item", b["item"], "--state-dir", st)
    assert code == 0 and ok_res["status"] == "done", ok_res
    assert item(loop, b["item"])["status"] == "curated"

    # Non-JSON TOON output of `maint status` renders the quotas table.
    code, toon_status = wiki(capsys, "maint", "status")
    assert code == 0 and "quotas[" in toon_status and "deprecations_per_day" in toon_status, toon_status


def test_batch_commands_triage_hints_and_duplicate_target_guards(loop, capsys) -> None:
    st, gate = loop["st"], loop["gate"]
    # Enqueue 3 items: multi-file repo (>=3 files), incremental issue (origin.after set), small repo (1 file).
    three_files = [{"name": f"S{i}-f{i}.md", "content_b64": base64.b64encode(f"change {i}\n".encode()).decode(),
                    "origin": {"kind": "git-file", "path": f"f{i}.md"}} for i in (1, 2, 3)]
    r1 = gate.client.post("/maint/items", params={"bundle": "kb-a"}, headers=gate.headers(), json={"items": [
        {"topic_key": "repo:multi#batch", "origin": {"kind": "repo", "remote": "x"}, "priority": 35,
         "brief": "Multi-file repo", "item_key": "a" * 64, "files": three_files},
        {"topic_key": "issue:WAIO-999", "origin": {"kind": "issue", "identifier": "WAIO-999",
         "after": "2026-12-11T00:00:00Z"}, "priority": 40, "brief": "Follow-up comments",
         "item_key": "b" * 64, "files": [{"name": "S1-issue.md", "content_b64": base64.b64encode(b"delta\n").decode(),
                                          "origin": {"kind": "issue-comment"}}]},
        {"topic_key": "repo:small#one", "origin": {"kind": "repo", "remote": "x"}, "priority": 30,
         "brief": "Small repo", "item_key": "c" * 64,
         "files": [{"name": "S1-only.md", "content_b64": base64.b64encode(b"tiny\n").decode(),
                    "origin": {"kind": "git-file", "path": "only.md"}}]},
    ]})
    assert r1.status_code == 200, r1.text
    ids = {topic: row["id"] for topic, row in zip(("repo:multi#batch", "issue:WAIO-999", "repo:small#one"),
                                                  r1.json()["items"], strict=True)}

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-GUARD", "--only", "inbox", "--state-dir", st,
                        "--config", loop["config"])
    assert code == 0

    # 1. Incremental issue item (highest priority 40): gets incremental issue triage hint + batch command.
    code, b1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and b1["item"] == ids["issue:WAIO-999"], b1
    assert b1["batch"]["open"] == [ids["issue:WAIO-999"]] and b1["batch"]["size"] == 1
    assert b1["batch"]["source_id"].startswith("batch-")
    assert any("maint next --batch" in cmd for cmd in b1["commands"])
    assert any("Issue item" in h for h in b1.get("triage_hints") or []), b1
    ws = Path(b1["commands"][0].split()[3])

    # 2. Claim a second item via --batch (multi-file repo): gets multi-file hint + both --item flags in commands.
    code, b2 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    assert code == 0 and b2["item"] == ids["repo:multi#batch"], b2
    assert b2["batch"]["open"] == [ids["issue:WAIO-999"], ids["repo:multi#batch"]] and b2["batch"]["size"] == 2
    assert b2["batch"]["source_id"].startswith("batch-")
    assert f"--item {ids['issue:WAIO-999']} --item {ids['repo:multi#batch']}" in b2["commands"][0]
    assert f"--item {ids['issue:WAIO-999']} --item {ids['repo:multi#batch']}" in b2["commands"][1]
    assert any("Multi-file repo" in h for h in b2.get("triage_hints") or []), b2

    # 3. duplicate_of guards: nonexistent, '.', './', dir, non-concept, symlinks, .ai-wiki, and deprecated -> USAGE (2).
    for bad_target in (
        "metrics/does-not-exist.md",
        "../outside.md",
        ".",
        "./",
        "metrics",
        "SCHEMA.md",
        ".ai-wiki/workspace.json",
    ):
        code, err_bad = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                                  "--reason", f"duplicate_of:{bad_target}", "--state-dir", st)
        assert code == 2, (bad_target, code, err_bad)
    # Symlink inside concepts pointing into .ai-wiki/ must also be rejected after resolve().
    sym = ws / "metrics" / "sneaky-link.md"
    sym.symlink_to(ws / ".ai-wiki" / "workspace.json")
    code, err_sym = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                              "--reason", "duplicate_of:metrics/sneaky-link.md", "--state-dir", st)
    sym.unlink()
    assert code == 2, err_sym
    # Symlink escaping ws_root to a valid OKF concept file outside the workspace is also rejected.
    outside_okf = ws.parent / "outside-concept.md"
    outside_okf.write_text("---\ntitle: Outside\nstatus: stable\n---\n# Summary\nOutside.\n", encoding="utf-8")
    sym_out = ws / "metrics" / "escape-link.md"
    sym_out.symlink_to(outside_okf)
    code, err_out = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                              "--reason", "duplicate_of:metrics/escape-link.md", "--state-dir", st)
    sym_out.unlink()
    outside_okf.unlink()
    assert code == 2, err_out
    # Non-concept file with valid frontmatter (e.g. under sources/) is rejected by changeset._path_error.
    non_concept = ws / "sources" / "fake-frontmatter.md"
    non_concept.parent.mkdir(parents=True, exist_ok=True)
    non_concept.write_text("---\ntitle: Note\nstatus: stable\n---\n# Summary\nNot a concept.\n", encoding="utf-8")
    code, err_nc = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                             "--reason", "duplicate_of:sources/fake-frontmatter.md", "--state-dir", st)
    non_concept.unlink()
    assert code == 2 and "valid concept path" in err_nc["error"], err_nc
    # Retire one concept in the workspace copy to simulate a deprecated target.
    dep_path = ws / "metrics" / "web-landing-new-visitor-distribution-2026-09.md"
    dep_path.write_text(dep_path.read_text(encoding="utf-8").replace("status: stable", "status: deprecated", 1),
                        encoding="utf-8")
    code, err_dep = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                              "--reason", "duplicate_of:metrics/web-landing-new-visitor-distribution-2026-09.md",
                              "--state-dir", st)
    assert code == 2 and "deprecated" in err_dep["error"], err_dep

    # Active existing concept succeeds (exit 0) and reconciles open_items to keep the still-held first item.
    code, ok_skip = wiki_json(capsys, "maint", "skip", ids["repo:multi#batch"],
                              "--reason", "duplicate_of:experiments/ai-study-deferred-login-ab.md", "--state-dir", st)
    assert code == 0 and ok_skip["status"] == "duplicate", ok_skip
    saved_state = json.loads((maint.run_dir(Path(st), "R-GUARD") / "run.json").read_text(encoding="utf-8"))
    assert saved_state["open_items"] == [ids["issue:WAIO-999"]]

    # Skip the first item and claim the small repo item: small repo (<3 files) emits NO triage_hints,
    # and with ready == 0, _commands() omits --batch.
    code, _ = wiki_json(capsys, "maint", "skip", ids["issue:WAIO-999"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 0
    code, b3 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and b3["item"] == ids["repo:small#one"] and not b3.get("triage_hints"), b3
    assert not any("--batch" in cmd for cmd in b3["commands"]), b3

    # Calling --batch when queue is empty with an open item returns propose_first=True (never jump straight to end).
    code, empty_batch = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    assert code == maint.EMPTY and empty_batch["propose_first"] is True, empty_batch
    assert empty_batch["open_items"] == [ids["repo:small#one"]]
    assert f"propose --dir {ws} --item {ids['repo:small#one']}" in empty_batch["next"]
    assert "maint end --run R-GUARD" in empty_batch["then"]


def test_batch_budget_cap_brief_bytes_and_record_bookkeeping_edge_cases(loop, capsys) -> None:
    st = loop["st"]
    # Enqueue 3 items, begin with --max-items 2 so item #2 reaches max_items with ready > 0.
    i1 = enqueue(loop, "repo:cap#1", "one\n")
    i2 = enqueue(loop, "repo:cap#2", "two\n")
    enqueue(loop, "repo:cap#3", "three\n")
    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-CAP", "--max-items", "2", "--only", "inbox",
                        "--state-dir", st, "--config", loop["config"])
    assert code == 0
    code, b1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and any("--batch" in c for c in b1["commands"])
    code, b2 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    # taken == 2 == max_items -> _commands() MUST NOT suggest --batch even though ready == 1!
    assert code == 0 and b2["ready"] == 1 and not any("--batch" in c for c in b2["commands"]), b2
    # If an agent still calls --batch at budget, it gets propose_first=True with both open items.
    code, bud = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    assert code == maint.BUDGET and bud["propose_first"] is True and set(bud["open_items"]) == {b1["item"], b2["item"]}

    # _fit_brief keeps a 4-item batch + 300-char Chinese brief + deprecation_hint + files <= BRIEF_BYTES (2048)
    # while keeping at least 1 file entry.
    huge_brief = {
        "item": i1, "topic_key": "issue:WAIO-9999", "origin": "issue", "priority": 60,
        "brief": "中文测试摘要边界条件核查" * 25, "resumed": False,
        "attempts": {"started": 1, "counted": 0}, "ready": 50,
        "budget": {"taken": 4, "max_items": 200, "deadline": "2026-12-12T23:59:59Z"},
        "batch": {"open": [i1, i2, "it_333333333333", "it_444444444444"], "size": 4},
        "quotas": {"deprecations_remaining": 0},
        "deprecation_hint": ("deprecations_per_day=0: omit --deprecate/--retire "
                             "(park deprecation-only items as capacity; keep running)."),
        "triage_hints": ["Issue item: citing this WAIO ID != duplicate_of; check new boundaries/rulings/QA limits."],
        "evidence_dir": "/home/ubuntu/.ai-wiki/state/runs/00000000-0000-7000-8000-000000000001/ws/.ai-wiki/items/" + i1,
        "files_total": 3,
        "files": [{"name": f"S{n}-very-long-filename-{n}.md", "bytes": 4096} for n in (1, 2, 3)],
        "commands": [
            f"ai-wiki validate --dir /home/ubuntu/.ai-wiki/state/runs/00000000/ws"
            f" --item {i1} --item {i2} --item it_333333333333 --item it_444444444444",
            f"ai-wiki propose --dir /home/ubuntu/.ai-wiki/state/runs/00000000/ws"
            f" --item {i1} --item {i2} --item it_333333333333 --item it_444444444444",
            f"ai-wiki maint skip {i1} --reason <reason>",
        ],
    }
    fitted = maint._fit_brief(huge_brief)
    assert len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")) <= maint.BRIEF_BYTES
    assert len(fitted["files"]) >= 1

    # maint.record() edge cases: --no-close keeps open_items, CONFLICT+done decrements once (not on deduplicated),
    # and TRANSIENT removes auto-parked items from open_items.
    run_file = maint.run_dir(Path(st), "R-CAP") / "run.json"
    st_path = Path(st)
    req_base = {"run": "R-CAP", "work_items": [b1["item"]], "files": [{"path": "x.md", "op": "deprecate"}]}
    # --no-close keeps item open even when result omits closed_items.
    maint.record(st_path, {**req_base, "close_items": False}, 0, {"status": "done", "id": "j1"})
    s = json.loads(run_file.read_text(encoding="utf-8"))
    assert b1["item"] in s["open_items"] and s["quotas"]["deprecations_per_day"]["remaining"] == 1
    # Deduplicated resend does NOT double-decrement.
    dup_res = {"status": "done", "deduplicated": True, "closed_items": [b1["item"]], "id": "j1"}
    maint.record(st_path, req_base, 7, dup_res)
    s = json.loads(run_file.read_text(encoding="utf-8"))
    assert b1["item"] not in s["open_items"] and s["quotas"]["deprecations_per_day"]["remaining"] == 1
    # TRANSIENT (8) clears auto-parked item from open_items.
    maint.record(st_path, {"run": "R-CAP", "work_items": [b2["item"]], "files": []}, 8, {"error": "timeout"})
    s = json.loads(run_file.read_text(encoding="utf-8"))
    assert b2["item"] not in s["open_items"]


def _enqueue_stale_attention(loop: dict, concept_path: str, stale_on: str = "2026-12-14",
                             basis: str = "declared", *, priority: int = 40) -> str:
    notice = (
        f"# Attention: {concept_path}\n\n"
        f"- concept: `{concept_path}`\n"
        f"- content hash: `ch1:{'a' * 64}`\n"
        "- reason: stale\n"
        f"- stale on: {stale_on}\n"
        f"- basis: {basis}\n"
        "- cited sources:\n"
        "  - `sources/example.md.source`\n"
    ).encode()
    res = loop["gate"].client.post("/maint/items", params={"bundle": "kb-a"}, headers=loop["gate"].headers(), json={
        "items": [{
            "origin": {"kind": "attention", "path": concept_path, "reason": "stale",
                       "base": "ch1:" + "a" * 64, "stale_on": stale_on, "basis": basis},
            "topic_key": f"attention:{concept_path}",
            "priority": priority,
            "brief": (f"Stale since {stale_on} (its declared stale_after). Check the claims against evidence "
                      "newer than the generation (maint add-evidence: a Git file or an issue); "
                      "fix what it contradicts, cite it, propose. Else skip insufficient_evidence."),
            "files": [{"name": "notice.md", "content_b64": base64.b64encode(notice).decode(),
                       "origin": {"kind": "attention", "path": concept_path, "reason": "stale"}}],
        }],
    })
    assert res.status_code == 200, res.text
    return res.json()["items"][0]["id"]


def test_stale_attention_skip_guards_reject_boilerplate_short_and_duplicate_notes(loop, capsys, monkeypatch) -> None:
    """2026-12-16: run 01a27b4a blind-skipped 20 stale attention items in 46s with a bash loop;
    earlier run 01a249b9 blind-skipped 40 items in 80s by interpolating the concept path into boilerplate."""
    st = loop["st"]
    s1 = _enqueue_stale_attention(loop, "experiments/sa-v3-readout-plan-waio-5289-2026-11-29.md", priority=90)
    s2 = _enqueue_stale_attention(loop, "experiments/checkout-prewarm-v4-stop-2026-11-14.md", priority=89)
    s3 = _enqueue_stale_attention(loop, "risks/google-ads-gbraid-upload-2026-11.md", priority=88)
    # Also enqueue a non-stale attention item (audit_unverified) and a normal repo item as negative controls.
    unv_notice = (
        "# Attention: metrics/web-landing-new-visitor-distribution-2026-09.md\n\n"
        "- concept: `metrics/web-landing-new-visitor-distribution-2026-09.md`\n"
        "- content hash: `ch1:" + "b" * 64 + "`\n"
        "- reason: audit_unverified\n"
    ).encode("utf-8")
    r_unv = loop["gate"].client.post("/maint/items", params={"bundle": "kb-a"}, headers=loop["gate"].headers(), json={
        "items": [{
            "origin": {"kind": "attention", "path": "metrics/web-landing-new-visitor-distribution-2026-09.md",
                       "reason": "audit_unverified", "base": "ch1:" + "b" * 64},
            "topic_key": "attention:metrics/web-landing-new-visitor-distribution-2026-09.md",
            "priority": 85,
            "brief": "Unverified by the auditor. notice.md quotes why.",
            "files": [{"name": "notice.md", "content_b64": base64.b64encode(unv_notice).decode(),
                       "origin": {"kind": "attention",
                                  "path": "metrics/web-landing-new-visitor-distribution-2026-09.md",
                                  "reason": "audit_unverified"}}],
        }],
    })
    assert r_unv.status_code == 200, r_unv.text
    unv_id = r_unv.json()["items"][0]["id"]
    repo_id = enqueue(loop, "repo:normal#1", "Minor formatting tweak only.\n")

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-STALE", "--max-items", "12", "--only", "inbox",
                        "--state-dir", st, "--config", loop["config"])
    assert code == 0

    # 1. Claim stale item #1; empty, short, boilerplate, path-templated, punctuation-bypass,
    # repeated-word, and reason-swap skips fail with exit 2.
    code, c1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and c1["item"] == s1, c1
    for bad_args in (
        ["--reason", "insufficient_evidence"],
        ["--reason", "insufficient_evidence", "--note", "short stale note under 40 chars"],
        ["--reason", "insufficient_evidence", "--note", "stale_after reached; no newer evidence in hand"],
        ["--reason", "insufficient_evidence", "--note",
         "stale_after:reached; no.newer evidence in hand for this attention item"],
        ["--reason", "insufficient_evidence", "--note",
         "stale_after reached; filler filler filler no newer evidence in hand"],
        ["--reason", "insufficient_evidence", "--note",
         "stale_after reached on 2026-12-14; no newer evidence in hand for this item"],
        ["--reason", "insufficient_evidence", "--note",
         "概念已过期超过有效期无新证据没有新证据暂无更新不批量续期未发现更新外部记录保留原状"],
        ["--reason", "insufficient_evidence", "--note",
         "Stale by declared/default date; no Git file or issue newer than the page's generation on this topic "
         "was collected in this run to re-check experiments/sa-v3-readout-plan-waio-5289-2026-11-29.md; "
         "left for a run with new evidence (never bulk-renewed)."],
        ["--reason", "no_durable_knowledge", "--note", "stale_after reached; no newer evidence in hand"],
    ):
        code, err = wiki_json(capsys, "maint", "skip", s1, *bad_args, "--state-dir", st)
        assert code == 2, (bad_args, code, err)
        assert "shell loop" in err["error"].lower() or "for/while" in err["error"].lower(), err
        assert item(loop, s1)["status"] == "in_progress"

    # Failed POST /resolve on a stale item must NOT persist stale_skip_templates or pop stale_items.
    real_call = maint._call
    note1 = ("Checked WAIO-5289 (in_review, last comment 2026-11-29 already cited); "
             "no newer Saudi SA v3 localized pricing readout exists in bundle or issues.")

    def _boom_once(method, route, **kwargs):
        if method == "POST" and route.endswith("/resolve"):
            raise maint.MaintError("simulated 500", maint.FAILED, status=500)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", _boom_once)
    code, fail_res = wiki_json(capsys, "maint", "skip", s1, "--reason", "insufficient_evidence", "--note", note1,
                               "--state-dir", st)
    monkeypatch.setattr(maint, "_call", real_call)
    assert code == maint.FAILED, fail_res
    run_file = maint.run_dir(Path(st), "R-STALE") / "run.json"
    after_fail = json.loads(run_file.read_text(encoding="utf-8"))
    assert s1 in (after_fail.get("stale_items") or {})
    assert not (after_fail.get("stale_skip_templates") or {})

    # Concept-specific >=40-char note succeeds on stale item #1 once the writer answers 200.
    code, ok1 = wiki_json(capsys, "maint", "skip", s1, "--reason", "insufficient_evidence", "--note", note1,
                          "--state-dir", st)
    assert code == 0 and ok1["status"] == "skipped", ok1

    # 2. Claim stale item #2: verbatim duplicate OR path-swapped duplicate of item #1's note fails with exit 2.
    code, c2 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and c2["item"] == s2, c2
    code, dup_err = wiki_json(capsys, "maint", "skip", s2, "--reason", "insufficient_evidence", "--note", note1,
                              "--state-dir", st)
    assert code == 2 and "duplicate" in dup_err["error"].lower(), dup_err
    assert item(loop, s2)["status"] == "in_progress"

    # Also test path-templated duplicate across items #2 -> #3: write note referencing item #2's path + specific fact,
    # succeed on #2, then try the same template with #3's path swapped in on #3 -> rejected!
    note2 = ("Verified experiments/checkout-prewarm-v4-stop-2026-11-14.md against WAIO-3108 "
             "(closed 2026-11-14, no newer checkout-prewarm comments in reach).")
    code, ok2 = wiki_json(capsys, "maint", "skip", s2, "--reason", "insufficient_evidence", "--note", note2,
                          "--state-dir", st)
    assert code == 0 and ok2["status"] == "skipped", ok2

    # 3. Claim stale item #3; wipe stale_items to verify notice.md fallback catches boilerplate & path-dup.
    code, c3 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and c3["item"] == s3, c3
    run_file = maint.run_dir(Path(st), "R-STALE") / "run.json"
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved.pop("stale_items", None)
    run_file.write_text(json.dumps(saved), encoding="utf-8")

    # Path-swapped duplicate of note2 must still be rejected via notice.md fallback.
    swapped = note2.replace("experiments/checkout-prewarm-v4-stop-2026-11-14.md",
                            "risks/google-ads-gbraid-upload-2026-11.md")
    code, swap_err = wiki_json(capsys, "maint", "skip", s3, "--reason", "insufficient_evidence", "--note", swapped,
                               "--state-dir", st)
    assert code == 2 and "duplicate" in swap_err["error"].lower(), swap_err

    # Pure boilerplate also rejected via notice.md fallback.
    code, fb_err = wiki_json(capsys, "maint", "skip", s3, "--reason", "insufficient_evidence", "--note",
                             "stale_after reached; no newer evidence in hand", "--state-dir", st)
    assert code == 2, fb_err

    # Unique concept-specific note succeeds on item #3.
    note3 = ("Checked WAIO-3125 and references/google-ads-gbraid-upload-post-fix-readout-2026-11-16.md: "
             "no newer gbraid upload regression logged after 2026-11-20.")
    code, ok3 = wiki_json(capsys, "maint", "skip", s3, "--reason", "insufficient_evidence", "--note", note3,
                          "--state-dir", st)
    assert code == 0 and ok3["status"] == "skipped", ok3

    # Idempotent retry of the SAME resolved item #3 with its own note is NOT self-blocked by stale_skip_templates.
    code, retry3 = wiki_json(capsys, "maint", "skip", s3, "--reason", "insufficient_evidence", "--note", note3,
                             "--state-dir", st)
    assert code == 0 and retry3["status"] == "skipped", retry3

    # 4. Non-stale audit_unverified attention item and normal repo item remain unaffected by stale guard.
    code, c4 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and c4["item"] == unv_id, c4
    code, ok4 = wiki_json(capsys, "maint", "skip", unv_id, "--reason", "insufficient_evidence", "--state-dir", st)
    assert code == 0 and ok4["status"] == "skipped", ok4

    code, c5 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and c5["item"] == repo_id, c5
    code, ok5 = wiki_json(capsys, "maint", "skip", repo_id, "--reason", "no_durable_knowledge", "--state-dir", st)
    assert code == 0 and ok5["status"] == "skipped", ok5

    # 5. Valid unpunctuated CJK note, valid cited-source path note, duplicate_of:<active> exemption, and
    # oversized+also:stale negative control all succeed cleanly.
    s_cjk = _enqueue_stale_attention(loop, "risks/member-renewal-grace-period-2026-11.md", priority=95)
    s_src = _enqueue_stale_attention(loop, "experiments/sa-v3-readout-plan-waio-5289-2026-11-29.md",
                                     stale_on="2026-12-15", priority=94)
    s_dup = _enqueue_stale_attention(loop, "risks/dup-stale-candidate-2026-11.md", priority=93)
    ov_notice = (
        "# Attention: metrics/web-landing-new-visitor-distribution-2026-09.md\n\n"
        "- concept: `metrics/web-landing-new-visitor-distribution-2026-09.md`\n"
        "- content hash: `ch1:" + "c" * 64 + "`\n"
        "- reason: oversized\n"
        "- body: 25000 characters\n"
        "- cap: 20000 characters\n"
        "- also due: stale\n"
        "- stale on: 2026-12-14\n"
        "- basis: declared\n"
    ).encode()
    r_ov = loop["gate"].client.post("/maint/items", params={"bundle": "kb-a"}, headers=loop["gate"].headers(), json={
        "items": [{
            "origin": {"kind": "attention", "path": "metrics/web-landing-new-visitor-distribution-2026-09.md",
                       "reason": "oversized", "base": "ch1:" + "c" * 64,
                       "also": {"reason": "stale", "stale_on": "2026-12-14", "basis": "declared"}},
            "topic_key": "attention:metrics/web-landing-new-visitor-distribution-2026-09.md#ov",
            "priority": 92,
            "brief": "Split: body 25000 chars, cap 20000; notice.md also quotes a stale notice.",
            "files": [{"name": "notice.md", "content_b64": base64.b64encode(ov_notice).decode(),
                       "origin": {"kind": "attention",
                                  "path": "metrics/web-landing-new-visitor-distribution-2026-09.md",
                                  "reason": "oversized"}}],
        }],
    })
    assert r_ov.status_code == 200, r_ov.text
    ov_id = r_ov.json()["items"][0]["id"]

    code, ccjk = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and ccjk["item"] == s_cjk, ccjk
    cjk_note = "已核对原文引用来源确认关于会员自动续费宽限期及退款拦截逻辑边界描述完整准确且未发现更新外部记录。"
    code, ok_cjk = wiki_json(capsys, "maint", "skip", s_cjk, "--reason", "insufficient_evidence", "--note", cjk_note,
                             "--state-dir", st)
    assert code == 0 and ok_cjk["status"] == "skipped", ok_cjk

    code, csrc = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and csrc["item"] == s_src, csrc
    src_note = ("Checked sources/waio-5289-sa-v3-pricing-readout-2026-11-29.md.source; "
                "no newer evidence in git or issues.")
    code, ok_src = wiki_json(capsys, "maint", "skip", s_src, "--reason", "insufficient_evidence", "--note", src_note,
                             "--state-dir", st)
    assert code == 0 and ok_src["status"] == "skipped", ok_src

    code, cdup = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and cdup["item"] == s_dup, cdup
    code, ok_dup = wiki_json(capsys, "maint", "skip", s_dup,
                             "--reason", "duplicate_of:experiments/ai-study-deferred-login-ab.md", "--state-dir", st)
    assert code == 0 and ok_dup["status"] == "duplicate", ok_dup

    code, cov = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and cov["item"] == ov_id, cov
    assert ov_id not in (json.loads(run_file.read_text(encoding="utf-8")).get("stale_items") or {})
    code, ok_ov = wiki_json(capsys, "maint", "skip", ov_id, "--reason", "out_of_scope", "--state-dir", st)
    assert code == 0 and ok_ov["status"] == "skipped", ok_ov


def test_batch_hints_on_maint_next_validate_and_propose_with_budget_and_limits(loop, capsys) -> None:
    """2026-12-16: batching collapsed to 1.00-1.28 across 11 runs (especially after context compaction)
    because validate/propose emitted zero batch cues and maint next had no top-level batch_hint."""
    st = loop["st"]
    r1 = enqueue(loop, "repo:bh#1", "Limit A is 10 requests per minute.\n")
    r2 = enqueue(loop, "repo:bh#2", "Limit B is 20 requests per minute.\n")
    r3 = enqueue(loop, "repo:bh#3", "Limit C is 30 requests per minute.\n")
    r4 = enqueue(loop, "repo:bh#4", "Limit D is 40 requests per minute.\n")

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-BHINT", "--max-items", "10", "--only", "inbox",
                        "--state-dir", st, "--config", loop["config"])
    assert code == 0

    # 1. maint next with ready=3 emits top-level batch_hint and persists last_ready in run.json.
    code, n1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n1["ready"] == 3, n1
    assert "batch_hint" in n1 and "maint next --batch" in n1["batch_hint"], n1
    assert "evidence id" in n1["batch_hint"].lower() or "source-id" in n1["batch_hint"].lower(), n1
    run_file = maint.run_dir(Path(st), "R-BHINT") / "run.json"
    assert json.loads(run_file.read_text(encoding="utf-8")).get("last_ready") == 3
    ws = n1["commands"][0].split()[3]

    # Edit concept for r1, then validate: BOTH --json and TOON must surface batch_hint (without needing --state-dir).
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Batch hint probe",
                     "--description", "Tracks batch hint test limits", "--tags", "metric,limits",
                     "--source-id", "batch-hint-1")
    assert code == 0, out
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Limit A is 10 requests per minute.[^batch-hint-1]\n\n[^batch-hint-1]: bh#1\n")

    code, v1_json = wiki_json(capsys, "validate", "--dir", ws, "--item", n1["item"])
    assert code == 0 and v1_json["status"] == "would_apply", v1_json
    assert "batch_hint" in v1_json and "maint next --batch" in v1_json["batch_hint"], v1_json

    code, v1_toon = wiki(capsys, "validate", "--dir", ws, "--item", n1["item"])
    assert code == 0 and "batch_hint:" in v1_toon and "maint next --batch" in v1_toon, v1_toon

    # validate rejection (e.g. broken YAML) and propose --dry-run must NOT emit batch_hint.
    saved_probe = (Path(ws) / PROBE).read_text(encoding="utf-8")
    (Path(ws) / PROBE).write_text("---\ntitle: [unclosed\n---\nbody\n", encoding="utf-8")
    code, v_bad = wiki_json(capsys, "validate", "--dir", ws, "--item", n1["item"])
    (Path(ws) / PROBE).write_text(saved_probe, encoding="utf-8")
    assert code == 6 and "batch_hint" not in v_bad, v_bad

    code, p_dry = wiki_json(capsys, "propose", "--dry-run", "--dir", ws, "--item", n1["item"], "--state-dir", st)
    assert code == 0 and "batch_hint" not in p_dry, p_dry

    # Proposing 1 item while ready=3 succeeds AND emits a single-item batch_hint reminder
    # (even when --state-dir is omitted on propose, it infers the custom state_dir from ws).
    code, p1 = wiki_json(capsys, "propose", "--dir", ws, "--item", n1["item"])
    assert code == 0 and p1["status"] == "done", p1
    assert "batch_hint" in p1 and "maint next --batch" in p1["batch_hint"] and str(st) in p1["batch_hint"], p1

    # 2. Claim r2 then r3 with --batch: proposing a 2-item batch must NOT emit a single-item nag.
    code, n2 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n2["ready"] == 2 and "batch_hint" in n2, n2
    code, n3 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    assert code == 0 and n3["ready"] == 1 and n3["batch"]["size"] == 2 and "batch_hint" in n3, n3

    # Update concept citing both items under one shared id.
    concept_path = Path(ws) / PROBE
    body = concept_path.read_text(encoding="utf-8")
    body = body.replace(
        "sources:\n",
        "sources:\n- id: batch-hint-23\n  resource: evidence:packet\n",
        1,
    ) + "\nLimit B is 20 and Limit C is 30.[^batch-hint-23]\n\n[^batch-hint-23]: bh#2 and bh#3\n"
    concept_path.write_text(body, encoding="utf-8")

    # Validate 2-item batch with ready=1 still nudges toward 3..6 items.
    code, v23 = wiki_json(capsys, "validate", "--dir", ws, "--item", n2["item"], "--item", n3["item"])
    assert code == 0 and "batch_hint" in v23, v23

    # Propose 2-item batch: no batch_hint nag!
    code, p23 = wiki_json(capsys, "propose", "--dir", ws, "--item", n2["item"], "--item", n3["item"],
                          "--state-dir", st)
    assert code == 0 and p23["status"] == "done", p23
    assert "batch_hint" not in p23, p23

    # 3. Claim final item r4 (ready=0): NO batch_hint on maint next, validate, or propose.
    code, n4 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n4["ready"] == 0 and "batch_hint" not in n4, n4
    body4 = concept_path.read_text(encoding="utf-8").replace(
        "sources:\n",
        "sources:\n- id: batch-hint-4\n  resource: evidence:packet\n",
        1,
    ) + "\nLimit D is 40.[^batch-hint-4]\n\n[^batch-hint-4]: bh#4\n"
    concept_path.write_text(body4, encoding="utf-8")
    code, v4 = wiki_json(capsys, "validate", "--dir", ws, "--item", n4["item"])
    assert code == 0 and "batch_hint" not in v4, v4
    code, p4 = wiki_json(capsys, "propose", "--dir", ws, "--item", n4["item"], "--state-dir", st)
    assert code == 0 and "batch_hint" not in p4, p4

    # 4. _fit_brief trims batch_hint before triage_hints and files when payload exceeds BRIEF_BYTES.
    tight_brief = {
        "item": r1, "topic_key": "repo:bh#1", "origin": "repo", "priority": 60,
        "brief": "x" * 120, "resumed": False, "attempts": {"started": 1, "counted": 0},
        "ready": 500, "budget": {"taken": 1, "max_items": 150, "deadline": "2026-12-16T23:59:59Z"},
        "batch": {"open": [r1, r2, r3, r4], "size": 4},
        "batch_hint": "Batch 4/3..6 (ready=500): " + "z" * 1100,
        "triage_hints": ["Multi-file repo (4 files): check every frozen file before duplicate_of."],
        "evidence_dir": "/home/ubuntu/.ai-wiki/state/runs/00000000-0000-7000-8000-000000000001/ws/.ai-wiki/items/" + r1,
        "files_total": 3,
        "files": [{"name": f"file-long-name-{i}.md", "bytes": 1024} for i in (1, 2, 3)],
        "commands": [
            f"ai-wiki validate --dir /ws --item {r1} --item {r2} --item {r3} --item {r4}",
            f"ai-wiki propose --dir /ws --item {r1} --item {r2} --item {r3} --item {r4}",
            f"ai-wiki maint skip {r1} --reason <reason>",
            "ai-wiki maint next --batch --json",
        ],
    }
    fitted = maint._fit_brief(tight_brief)
    assert len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")) <= maint.BRIEF_BYTES
    assert len(fitted["files"]) == 3 and "batch_hint" not in fitted and "triage_hints" in fitted, fitted


def test_batch_hint_respects_size_deprecation_budget_and_stale_cleanup_edges(loop, capsys) -> None:
    st = Path(loop["st"])
    ws_dir = st / "runs" / "custom-ws-run" / "ws"
    ws_dir.mkdir(parents=True, exist_ok=True)
    run_file = ws_dir.parent / "run.json"
    future = "2099-01-01T00:00:00Z"
    base_state = {
        "run": "R-EDGE", "bundle": "kb-a", "workspace": str(ws_dir.resolve()),
        "taken": ["it_111111111111"], "max_items": 10, "deadline": future, "last_ready": 12,
    }
    run_file.write_text(json.dumps(base_state), encoding="utf-8")
    # Ended/inactive run (no current-<bundle>.json pointer) must NOT emit batch_hint!
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_111111111111"], phase="validate") is None
    # Superseded run (pointer names a different active run) must NOT emit batch_hint!
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-NEWER", "bundle": "kb-a"})
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_111111111111"], phase="validate") is None

    # Active run pointer matches R-EDGE -> eligible 1-item validate emits hint with custom --state-dir.
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-EDGE", "bundle": "kb-a"})
    h_ok = maint.batch_hint(ws_dir, "kb-a", items=["it_111111111111"], phase="validate",
                            changed_files=2, deprecations=1)
    assert h_ok and "maint next --batch" in h_ok and "ready=12" in h_ok and str(st) in h_ok
    # Even when propose passes the default state_dir (non-None), ws under custom st still infers st.
    h_prop = maint.batch_hint(ws_dir, "kb-a", items=["it_111111111111"], phase="propose",
                              state_dir=maint.cli._STATE_DIR.expanduser().resolve())
    assert h_prop and str(st) in h_prop, h_prop

    # Open batch sizes 3..5 in next phase suggest propose-or-claim; size 6 emits full-batch cue & drops --batch cmd.
    h_mid = maint._batch_hint_text(base_state, st, open_count=4, ready=12, phase="next")
    assert h_mid and "propose now or run" in h_mid and str(st) in h_mid, h_mid
    h_full = maint._batch_hint_text(base_state, st, open_count=6, ready=12, phase="next")
    assert h_full and "Batch full (6/6" in h_full and "validate and propose now" in h_full, h_full
    cmds_5 = maint._commands(base_state, st, "it_1", open_items=[f"it_{i}" for i in range(5)], ready=12)
    cmds_6 = maint._commands(base_state, st, "it_1", open_items=[f"it_{i}" for i in range(6)], ready=12)
    assert any("maint next --batch" in c for c in cmds_5)
    assert not any("maint next --batch" in c for c in cmds_6)

    # Custom external --workspace (outside <state_dir>/runs/<slug>/ws) resolves via _current() fallback.
    ext_ws = loop["tmp"] / "external-ws"
    ext_ws.mkdir(parents=True, exist_ok=True)
    ext_state = {**base_state, "run": "R-EXT", "workspace": str(ext_ws.resolve())}
    maint._write(maint.run_dir(st, "R-EXT") / "run.json", ext_state)
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-EXT", "bundle": "kb-a"})
    h_ext = maint.batch_hint(ext_ws, "kb-a", items=["it_111111111111"], phase="validate", state_dir=st)
    assert h_ext and "ready=12" in h_ext and str(st) in h_ext, h_ext

    # Restore R-EDGE active pointer for remaining cap/budget checks.
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-EDGE", "bundle": "kb-a"})
    # At >=3 items, >=16 changed files, or >=3 deprecations -> suppressed.
    assert maint.batch_hint(ws_dir, "kb-a", items=["a", "b", "c"], phase="validate", changed_files=3) is None
    assert maint.batch_hint(ws_dir, "kb-a", items=["a"], phase="validate", changed_files=16) is None
    assert maint.batch_hint(ws_dir, "kb-a", items=["a"], phase="validate", changed_files=4, deprecations=3) is None
    # Propose phase only nudges on 1-item commits, never 2+.
    assert maint.batch_hint(ws_dir, "kb-a", items=["a"], phase="propose") is not None
    assert maint.batch_hint(ws_dir, "kb-a", items=["a", "b"], phase="propose") is None
    # Mismatched bundle -> suppressed.
    assert maint.batch_hint(ws_dir, "other-bundle", items=["a"], phase="validate") is None
    # Budget exhausted (taken == max_items) -> suppressed.
    run_file.write_text(json.dumps({**base_state, "taken": [f"it_{i}" for i in range(10)]}), encoding="utf-8")
    assert maint.batch_hint(ws_dir, "kb-a", items=["a"], phase="validate") is None
    # Deadline passed -> suppressed.
    run_file.write_text(json.dumps({**base_state, "deadline": "2020-01-01T00:00:00Z"}), encoding="utf-8")
    assert maint.batch_hint(ws_dir, "kb-a", items=["a"], phase="validate") is None

    # Path traversal, absolute '/', '//', NUL byte, and symlinked item_dir are all safely blocked.
    items_root = ws_dir / ".ai-wiki" / "items"
    items_root.mkdir(parents=True, exist_ok=True)
    escaped_dir = ws_dir / ".ai-wiki" / "outside"
    escaped_dir.mkdir(parents=True, exist_ok=True)
    (escaped_dir / "notice.md").write_text("- reason: stale\n- concept: `risks/escape.md`\n", encoding="utf-8")
    sym_dir = items_root / "it_symlink_escape"
    sym_dir.symlink_to(escaped_dir)
    for bad_id in ("../outside", "/", "//", "it_bad\x00id", "it_symlink_escape"):
        assert maint._stale_item_path({"workspace": str(ws_dir)}, bad_id) is None, bad_id
    sym_dir.unlink()

    # maint.record() prunes closed items from stale_items on commit.
    maint._pointer(st, "kb-a").unlink(missing_ok=True)
    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-PRUNE", "--only", "inbox",
                        "--state-dir", st, "--config", loop["config"])
    assert code == 0
    rf = maint.run_dir(st, "R-PRUNE") / "run.json"
    s = json.loads(rf.read_text(encoding="utf-8"))
    s["stale_items"] = {"it_aaaaaaaaaaaa": "risks/foo.md", "it_bbbbbbbbbbbb": "risks/bar.md"}
    rf.write_text(json.dumps(s), encoding="utf-8")
    maint.record(st, {"run": "R-PRUNE", "work_items": ["it_aaaaaaaaaaaa"], "files": []},
                 0, {"status": "done", "id": "j-prune", "closed_items": ["it_aaaaaaaaaaaa"]})
    after = json.loads(rf.read_text(encoding="utf-8"))
    assert after["stale_items"] == {"it_bbbbbbbbbbbb": "risks/bar.md"}


# --- premature maint end guard and remaining_min echoes (2026-12-17, 0.3.74) ---------------------


def test_maint_end_refuses_premature_exit_keeps_lease_and_echoes_remaining_min(
    loop, capsys, monkeypatch,
) -> None:
    """2026-12-17: 20/27 scheduled 150m maintainer runs voluntarily called `maint end` with +10.6..51.6m
    left while ready > 0 and budget remained. `maint end` must refuse with exit 2 (keeping lease,
    pointer, workspace and writing no report), and loop verbs must echo `remaining_min`."""
    from datetime import UTC, datetime, timedelta

    st = Path(loop["st"])
    start = datetime(2026, 12, 17, 2, 0, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    enqueue(loop, "repo:prem#1", "Rate limit A is 100/min.\n")
    enqueue(loop, "repo:prem#2", "Rate limit B is 200/min.\n")
    enqueue(loop, "repo:prem#3", "Rate limit C is 300/min.\n")

    code, begun = wiki_json(capsys, "maint", "begin", "--run", "R-PREM", "--max-items", "10", "--deadline", "150m",
                            "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0 and begun["budget"]["remaining_min"] == 150, begun

    clock["now"] = start + timedelta(minutes=5)
    code, n1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n1["ready"] == 2 and n1["budget"]["remaining_min"] == 145, n1
    assert len(json.dumps(n1, ensure_ascii=False).encode("utf-8")) <= maint.BRIEF_BYTES
    ws = Path(n1["commands"][0].split()[3])

    # Create an uncommitted workspace edit for open item #1.
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Premature end probe",
                     "--description", "Checks premature end guard behavior", "--tags", "metric,guard",
                     "--source-id", "prem-end-1")
    assert code == 0, out
    with (ws / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Rate limit A is 100/min.[^prem-end-1]\n\n[^prem-end-1]: prem#1\n")

    run_folder = maint.run_dir(st, "R-PREM")
    ptr = maint._pointer(st, "kb-a")
    assert ptr.is_file()

    # 1. Premature end while workspace is dirty: refused (exit 2), next points to propose, lease & pointer kept.
    code, ref_dirty = wiki_json(capsys, "maint", "end", "--run", "R-PREM", "--state-dir", st)
    assert code == 2, ref_dirty
    detail = ref_dirty["detail"]
    assert detail["code"] == "premature_end"
    assert detail["dirty_workspace"] is True and detail["open_items"] == [n1["item"]]
    assert "propose" in detail["next"] and n1["item"] in detail["next"]
    assert detail["remaining_min"] == 145 and detail["remaining_s"] == 145 * 60
    assert detail["margin_s"] == maint.MAINT_END_MARGIN_S
    assert "--early-reason" not in ref_dirty["error"]
    assert ptr.is_file() and not (run_folder / "report.json").exists() and not (run_folder / "report.md").exists()
    lease = loop["gate"].client.get("/maint/status", params={"bundle": "kb-a"}, headers=loop["gate"].headers()).json()
    assert lease["leases"]["maintainer"]["active"] is True and lease["leases"]["maintainer"]["run"] == "R-PREM"

    # Non-JSON (--format md) refusal prints TOON usage error to stdout AND mirrors refusal + next to stderr
    # so redirected `maint end --format md > comment.md` calls surface the error immediately (R1-3).
    capsys.readouterr()
    try:
        code = cli.main(["maint", "end", "--run", "R-PREM", "--format", "md", "--state-dir", str(st)])
    except SystemExit as exit_:
        code = exit_.code
    captured = capsys.readouterr()
    ref_md, ref_err = captured.out, captured.err
    assert code == 2 and 'kind: "usage"' in ref_md and "propose" in ref_md, ref_md
    assert "help[1]" in ref_md and "maint end --help" not in ref_md, ref_md
    assert "ai-wiki: refusing to end run R-PREM early" in ref_err and "propose" in ref_err, ref_err
    assert ptr.is_file() and not (run_folder / "report.md").exists()

    # 2. Propose item #1: both JSON and TOON echo remaining_min; --dry-run stays clean.
    code, p_dry = wiki_json(capsys, "propose", "--dry-run", "--dir", ws, "--item", n1["item"], "--state-dir", st)
    assert code == 0 and "remaining_min" not in p_dry, p_dry
    code, p1 = wiki_json(capsys, "propose", "--dir", ws, "--item", n1["item"], "--state-dir", st)
    assert code == 0 and p1["status"] == "done" and p1["remaining_min"] == 145, p1

    # 3. Premature end with clean workspace, ready=2, 1/10 taken, 145m left: refused, next points to maint next.
    code, ref_clean = wiki_json(capsys, "maint", "end", "--run", "R-PREM", "--state-dir", st)
    assert code == 2, ref_clean
    d_clean = ref_clean["detail"]
    assert d_clean["code"] == "premature_end" and d_clean["dirty_workspace"] is False
    assert d_clean["ready"] == 2 and d_clean["taken"] == 1 and d_clean["max_items"] == 10
    assert d_clean["remaining_budget"] == 9 and d_clean["remaining_min"] == 145
    assert "maint next" in d_clean["next"] and str(st) in d_clean["next"]
    assert ptr.is_file() and not (run_folder / "report.json").exists()

    # 4. Boundary: 601s (> MAINT_END_MARGIN_S=600) is still refused; 600s (<= 600) is allowed.
    clock["now"] = start + timedelta(minutes=150) - timedelta(seconds=maint.MAINT_END_MARGIN_S + 1)
    code, ref_601 = wiki_json(capsys, "maint", "end", "--run", "R-PREM", "--state-dir", st)
    assert code == 2 and ref_601["detail"]["code"] == "premature_end" and ref_601["detail"]["remaining_s"] == 601
    assert ptr.is_file()

    clock["now"] = start + timedelta(minutes=150) - timedelta(seconds=maint.MAINT_END_MARGIN_S)
    code, ok_600 = wiki_json(capsys, "maint", "end", "--run", "R-PREM", "--state-dir", st)
    assert code == 0 and ok_600["lease"]["released"] is True and not ptr.exists(), ok_600
    assert (run_folder / "report.json").is_file() and (run_folder / "report.md").is_file()


def test_maint_end_allows_legitimate_boundaries_and_fault_recovery_lifecycle(
    loop, capsys, monkeypatch,
) -> None:
    """Verify 0 false positives across all legitimate end boundaries (budget full, live ready==0,
    unrecovered 429/401/5xx faults, live changeset quota 0, lease expired/moved, failed DELETE retry)
    while blocking stale recovered faults, deprecation-only 429, and dirty ready==0 workspaces."""
    from datetime import UTC, datetime, timedelta

    st = Path(loop["st"])
    start = datetime(2026, 12, 17, 5, 0, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    # A. Budget full (taken == max_items) without a redundant final `maint next`: allowed + skip echoes remaining_min.
    enqueue(loop, "repo:b1#1", "Fact 1.\n")
    enqueue(loop, "repo:b1#2", "Fact 2.\n")
    assert wiki_json(capsys, "maint", "begin", "--run", "R-BUDGET", "--max-items", "1", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    clock["now"] = start + timedelta(minutes=10)
    code, b1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and b1["ready"] == 1
    code, skipped = wiki_json(capsys, "maint", "skip", b1["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 0 and skipped["remaining_min"] == 140, skipped
    code, rep_budget = wiki_json(capsys, "maint", "end", "--run", "R-BUDGET", "--state-dir", st)
    assert code == 0 and rep_budget["lease"]["released"] is True, rep_budget

    # B. Live ready == 0 with dirty workspace is refused; once parked (clean) it is allowed + park echoes remaining_min.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-DIRTY0", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    code, b2 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and b2["ready"] == 0, b2
    ws2 = Path(b2["commands"][0].split()[3])
    assert wiki(capsys, "concept", "new", PROBE, "--dir", ws2, "--type", "Metric", "--title", "Dirty ready zero",
                "--description", "Ensures dirty edits are not dropped on ready=0", "--tags", "metric",
                "--source-id", "dirty-zero-1")[0] == 0
    code, ref_d0 = wiki_json(capsys, "maint", "end", "--run", "R-DIRTY0", "--state-dir", st)
    assert code == 2 and ref_d0["detail"]["code"] == "premature_end" and ref_d0["detail"]["dirty_workspace"] is True
    # Live 524 on GET /maint/status must still release the lease even with uncommitted workspace edits (0.3.38).
    reads_d0: list[str] = []
    real_call_d0 = maint._call
    status_fails(monkeypatch, reads_d0)
    code, rep_d0_524 = wiki_json(capsys, "maint", "end", "--run", "R-DIRTY0", "--state-dir", st)
    monkeypatch.setattr(maint, "_call", real_call_d0)
    assert code == 0 and rep_d0_524["lease"]["released"] is True and len(reads_d0) == 1, rep_d0_524

    # Re-begin R-DIRTY0B with clean ready=0 after park: park echoes remaining_min and clean ready=0 ends cleanly.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-DIRTY0B", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    code, b2b = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and b2b["ready"] == 0, b2b
    code, parked = wiki_json(capsys, "maint", "park", b2b["item"], "--class", "context", "--detail", "recheck",
                             "--state-dir", st)
    assert code == 0 and parked["remaining_min"] == 150, parked
    code, rep_clean0 = wiki_json(capsys, "maint", "end", "--run", "R-DIRTY0B", "--state-dir", st)
    assert code == 0 and rep_clean0["lease"]["released"] is True, rep_clean0

    # B2. Terminal `stopped == "queue_empty"` still allows end even if a new item arrives afterwards.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-STOPPED", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    # Unparked b2 is ready again; skip it, observe exit 10 (stopped=queue_empty), then enqueue a new item.
    code, b2_again = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    assert wiki_json(capsys, "maint", "skip", b2_again["item"], "--reason", "out_of_scope", "--state-dir", st)[0] == 0
    code, empty_res = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 10 and empty_res["stopped"] == "queue_empty"
    enqueue(loop, "repo:late#1", "Arrived after queue_empty.\n")
    code, rep_stopped = wiki_json(capsys, "maint", "end", "--run", "R-STOPPED", "--state-dir", st)
    assert code == 0 and rep_stopped["lease"]["released"] is True, rep_stopped

    # C. Deprecation-only 429 (exit 6) does NOT unlock maint end; changesets_per_day 429 (exit 11) DOES,
    #    survives `maint park --class capacity`, and is cleared by a subsequent committed propose.
    enqueue(loop, "repo:q#1", "Quota item 1.\n")
    enqueue(loop, "repo:q#2", "Quota item 2.\n")
    assert wiki_json(capsys, "maint", "begin", "--run", "R-QUOTA", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    code, q1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and q1["ready"] >= 1
    rf_q = maint.run_dir(st, "R-QUOTA") / "run.json"
    maint.record(st, {"run": "R-QUOTA", "work_items": [q1["item"]], "files": []},
                 6, {"status": "rejected", "http_status": 429, "quota_scope": "deprecations_per_day",
                     "errors": [{"code": "rate_limited", "limit": "deprecations_per_day"}]})
    assert "active_fault" not in json.loads(rf_q.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-QUOTA", "--state-dir", st)[0] == 2

    # Real changesets_per_day 429 (exit 11): records quota_exhausted, cleared on committed propose,
    # then re-recorded and preserved across maint park --class capacity.
    maint.record(st, {"run": "R-QUOTA", "work_items": [q1["item"]], "files": []},
                 11, {"status": "rejected", "http_status": 429,
                      "errors": [{"code": "rate_limited", "limit": "changesets_per_day",
                                  "message": "changesets_per_day quota of 150 is used up"}]})
    assert json.loads(rf_q.read_text(encoding="utf-8"))["active_fault"]["kind"] == "quota_exhausted"
    maint.record(st, {"run": "R-QUOTA", "work_items": [], "files": []}, 0, {"status": "done", "id": "j-rec"})
    assert "active_fault" not in json.loads(rf_q.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-QUOTA", "--state-dir", st)[0] == 2

    maint.record(st, {"run": "R-QUOTA", "work_items": [q1["item"]], "files": []},
                 11, {"status": "rejected", "http_status": 429,
                      "errors": [{"code": "rate_limited", "limit": "changesets_per_day",
                                  "message": "changesets_per_day quota of 150 is used up"}]})
    code, pk_cap = wiki_json(capsys, "maint", "park", q1["item"], "--class", "capacity",
                             "--detail", "429 changesets_per_day", "--state-dir", st)
    assert code == 0
    assert json.loads(rf_q.read_text(encoding="utf-8"))["active_fault"]["kind"] == "quota_exhausted"
    code, rep_q = wiki_json(capsys, "maint", "end", "--run", "R-QUOTA", "--state-dir", st)
    assert code == 0 and rep_q["lease"]["released"] is True, rep_q
    assert "active_fault" not in json.loads(rf_q.read_text(encoding="utf-8"))

    # D. Live changeset quota remaining == 0 in /maint/status allows end even without local active_fault;
    #    live deprecations_per_day remaining == 0 does NOT.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-LIVEQ", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    real_status = maint._status

    def status_dep_zero(bundle, unread):
        snap = real_status(bundle, unread)
        snap["quotas"] = {
            "changesets_per_hour": {"limit": 30, "used": 1, "remaining": 29},
            "changesets_per_day": {"limit": 150, "used": 1, "remaining": 149},
            "deprecations_per_day": {"limit": 10, "used": 10, "remaining": 0},
        }
        return snap

    monkeypatch.setattr(maint, "_status", status_dep_zero)
    assert wiki_json(capsys, "maint", "end", "--run", "R-LIVEQ", "--state-dir", st)[0] == 2

    def status_cs_zero(bundle, unread):
        snap = real_status(bundle, unread)
        snap["quotas"] = {
            "changesets_per_hour": {"limit": 30, "used": 30, "remaining": 0},
            "changesets_per_day": {"limit": 150, "used": 30, "remaining": 120},
        }
        return snap

    monkeypatch.setattr(maint, "_status", status_cs_zero)
    code, rep_lq = wiki_json(capsys, "maint", "end", "--run", "R-LIVEQ", "--state-dir", st)
    assert code == 0 and rep_lq["lease"]["released"] is True, rep_lq
    monkeypatch.setattr(maint, "_status", real_status)

    # E. Loop verb 502 records service_error, subsequent recovery clears it, and failed lease DELETE keeps
    #    active_fault + pointer so retrying `maint end` succeeds cleanly.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-FAULT", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    rf_f = maint.run_dir(st, "R-FAULT") / "run.json"
    real_call = maint._call
    fail_mode = {"next": True, "delete": False}

    def flaky_call(method, route, **kwargs):
        if fail_mode["next"] and (method, route) == ("POST", "/maint/items/next"):
            raise MaintError("POST /maint/items/next answered 502", status=502)
        if fail_mode["delete"] and (method, route) == ("DELETE", "/maint/lease/maintainer"):
            raise MaintError("DELETE /maint/lease/maintainer answered 524", status=524)
        return real_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", flaky_call)
    code, err_502 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 1 and "502" in err_502["error"]
    assert json.loads(rf_f.read_text(encoding="utf-8"))["active_fault"]["kind"] == "service_error"

    # Recovery via successful `maint next` clears the stale service_error -> premature end refused again!
    fail_mode["next"] = False
    code, f1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and "active_fault" not in json.loads(rf_f.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-FAULT", "--state-dir", st)[0] == 2

    # Another unrecovered 502 on skip unlocks `maint end`, and if DELETE lease fails with 524, pointer &
    # active_fault stay intact so retrying `maint end` without --run succeeds once the writer recovers.
    def flaky_skip(method, route, **kwargs):
        if route.endswith("/resolve") and fail_mode["next"]:
            raise MaintError(f"POST {route} answered 502", status=502)
        return flaky_call(method, route, **kwargs)

    monkeypatch.setattr(maint, "_call", flaky_skip)
    fail_mode["next"] = True
    code, err_skip = wiki_json(capsys, "maint", "skip", f1["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 1 and json.loads(rf_f.read_text(encoding="utf-8"))["active_fault"]["kind"] == "service_error"

    # Successful skip clears the transient service_error -> premature end refused again!
    fail_mode["next"] = False
    code, ok_skip = wiki_json(capsys, "maint", "skip", f1["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert code == 0 and "active_fault" not in json.loads(rf_f.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-FAULT", "--state-dir", st)[0] == 2

    # Trigger another unrecovered 502 on next, then fail DELETE lease with 524: pointer & active_fault stay intact
    # so retrying `maint end` without --run succeeds once the writer recovers.
    fail_mode["next"] = True
    code, err_502b = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 1 and json.loads(rf_f.read_text(encoding="utf-8"))["active_fault"]["kind"] == "service_error"

    fail_mode["next"] = False
    fail_mode["delete"] = True
    code, rep_del_fail = wiki_json(capsys, "maint", "end", "--state-dir", st)
    assert code == 0 and rep_del_fail["lease"]["released"] is False
    assert maint._pointer(st, "kb-a").is_file()
    assert json.loads(rf_f.read_text(encoding="utf-8")).get("active_fault", {}).get("verb") == "end"

    fail_mode["delete"] = False
    code, rep_del_ok = wiki_json(capsys, "maint", "end", "--state-dir", st)
    assert code == 0 and rep_del_ok["lease"]["released"] is True and not maint._pointer(st, "kb-a").exists()
    assert "active_fault" not in json.loads(rf_f.read_text(encoding="utf-8"))
    monkeypatch.setattr(maint, "_call", real_call)

    # F. Expired lease lets `maint end` clean up without being trapped by the guard.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-EXPIRED", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    expire_lease(loop)
    code, rep_exp = wiki_json(capsys, "maint", "end", "--run", "R-EXPIRED", "--state-dir", st)
    assert code == 0 and not maint._pointer(st, "kb-a").exists(), rep_exp

    # G. Propose TOON output surfaces remaining_min cleanly.
    assert wiki_json(capsys, "maint", "begin", "--run", "R-TOON", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    clock["now"] = clock["now"] + timedelta(minutes=10)
    code, t1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0
    ws_t = Path(t1["commands"][0].split()[3])
    assert wiki(capsys, "concept", "new", PROBE, "--dir", ws_t, "--type", "Metric", "--title", "Toon rem min",
                "--description", "Verifies TOON propose output echoes remaining_min", "--tags", "metric",
                "--source-id", "toon-rem-1")[0] == 0
    with (ws_t / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Quota item 1.[^toon-rem-1]\n\n[^toon-rem-1]: q#1\n")
    code, p_toon = wiki(capsys, "propose", "--dir", ws_t, "--item", t1["item"], "--state-dir", st)
    assert code == 0 and "remaining_min: 140" in p_toon, p_toon
    clock["now"] = clock["now"] + timedelta(minutes=145)
    assert wiki_json(capsys, "maint", "end", "--run", "R-TOON", "--state-dir", st)[0] == 0


def test_maint_end_guard_excludes_4xx_client_errors_and_captures_propose_build_faults(
    loop, capsys, monkeypatch,
) -> None:
    """R1-1 & R1-2 regressions: routine 4xx errors (404/409/413/422) on loop verbs or propose build
    must NOT plant active_fault or bypass maint end; genuine 5xx, OSError, 401/403, and corrupt-SHA
    failures during propose build()/_item_evidence() MUST record active_fault so maint end is not trapped."""
    from datetime import UTC, datetime, timedelta

    st = Path(loop["st"])
    start = datetime(2026, 12, 17, 8, 0, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    i1 = enqueue(loop, "repo:r1#1", "Boundary A is 10.\n")
    i2 = enqueue(loop, "repo:r1#2", "Boundary B is 20.\n")

    assert wiki_json(capsys, "maint", "begin", "--run", "R-R1", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    rf = maint.run_dir(st, "R-R1") / "run.json"
    code, n1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n1["ready"] == 1
    ws = Path(n1["commands"][0].split()[3])
    other_item = i2 if n1["item"] == i1 else i1

    # Create a dirty workspace edit so propose enters build() -> _item_evidence().
    assert wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "R1 guard probe",
                "--description", "Checks 4xx exclusion and build fault capture", "--tags", "metric",
                "--source-id", "r1-probe-1")[0] == 0
    with (ws / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Boundary A is 10.[^r1-probe-1]\n\n[^r1-probe-1]: r1#1\n")

    # R1-1a: 404 on maint skip (non-existent item) must NOT set active_fault or unlock maint end.
    code, err404 = wiki_json(capsys, "maint", "skip", "it_000000000000", "--reason", "out_of_scope", "--state-dir", st)
    assert code == 1 and err404["status"] == 404, err404
    assert "active_fault" not in json.loads(rf.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-R1", "--state-dir", st)[0] == 2

    # R1-1b: 409 item_not_in_progress on maint park must NOT set active_fault or unlock maint end.
    code, err409 = wiki_json(capsys, "maint", "park", other_item, "--class", "timeout", "--detail", "check",
                             "--state-dir", st)
    assert code == 1 and err409["status"] == 409, err409
    assert "active_fault" not in json.loads(rf.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-R1", "--state-dir", st)[0] == 2

    # R1-1c: 413/422 on maint add-evidence must NOT set active_fault or unlock maint end.
    real_call = maint._call
    for bad_status in (413, 422):
        def fail_4xx(method, route, _st=bad_status, **kwargs):
            if route.endswith("/files"):
                raise MaintError(f"POST {route} answered {_st}", maint.FAILED, status=_st)
            return real_call(method, route, **kwargs)

        monkeypatch.setattr(maint, "_call", fail_4xx)
        # Call add-evidence via monkeypatched _git_evidence so it hits POST .../files cleanly.
        real_git_ev = maint._git_evidence
        monkeypatch.setattr(maint, "_git_evidence", lambda *a, **k: {
            "name": "x.md", "data": b"hi", "bytes": 2, "sha256": "0" * 64,
            "origin": {"kind": "git-file", "truncated": False, "redactions": 0},
        })
        code, err_ev = wiki_json(capsys, "maint", "add-evidence", n1["item"],
                                 "https://example.test/repo.git@" + "a" * 40 + ":x.md", "--state-dir", st)
        monkeypatch.setattr(maint, "_git_evidence", real_git_ev)
        monkeypatch.setattr(maint, "_call", real_call)
        assert code == 1 and err_ev["status"] == bad_status, err_ev
        assert "active_fault" not in json.loads(rf.read_text(encoding="utf-8"))
        assert wiki_json(capsys, "maint", "end", "--run", "R-R1", "--state-dir", st)[0] == 2

    # R1-1d: 404 in propose build()/_item_evidence() (bad item id) must NOT set active_fault or unlock maint end.
    code, p404 = wiki(capsys, "propose", "--dir", ws, "--item", "it_000000000000")
    assert code == 1 and "404" in p404, p404
    assert "active_fault" not in json.loads(rf.read_text(encoding="utf-8"))
    assert wiki_json(capsys, "maint", "end", "--run", "R-R1", "--state-dir", st)[0] == 2

    # R1-2a: propose --dry-run failing 502 in build() must NOT record active_fault.
    real_http = cli._http
    monkeypatch.setattr(cli, "_http", lambda method, route, **kw: (502, {}, b'{"detail":"bad gateway"}')
                        if route == f"/maint/items/{n1['item']}" else real_http(method, route, **kw))
    code, p_dry502 = wiki(capsys, "propose", "--dry-run", "--dir", ws, "--item", n1["item"])
    assert code == 1 and "502" in p_dry502, p_dry502
    assert "active_fault" not in json.loads(rf.read_text(encoding="utf-8"))

    # R1-2b: real propose (omitting --state-dir & --run) hitting 502 in build()/_item_evidence() records service_error.
    code, p502 = wiki(capsys, "propose", "--dir", ws, "--item", n1["item"])
    monkeypatch.setattr(cli, "_http", real_http)
    assert code == 1 and "502" in p502, p502
    saved = json.loads(rf.read_text(encoding="utf-8"))
    assert saved["active_fault"]["kind"] == "service_error" and saved["active_fault"]["status"] == 502
    code, rep_r1 = wiki_json(capsys, "maint", "end", "--run", "R-R1", "--state-dir", st)
    assert code == 0 and rep_r1["lease"]["released"] is True, rep_r1

    # R1-2c..e: file-fetch 503, 401, OSError, and HTTP-200 corrupt SHA in _item_evidence() all unlock maint end.
    scenarios = [
        ("R-R2-503", "service_error", 1, lambda _m, _r, **_k: (503, {}, b"unavailable")),
        ("R-R2-401", "auth_failed", 4, lambda _m, _r, **_k: (401, {}, b"revoked")),
        ("R-R2-OS", "service_error", 1, lambda _m, _r, **_k: (_ for _ in ()).throw(OSError("network down"))),
        ("R-R2-SHA", "service_error", 1, lambda _m, _r, **_k: (200, {}, b"corrupted bytes")),
    ]
    for run_id, exp_kind, exp_code, handler in scenarios:
        assert wiki_json(capsys, "maint", "begin", "--run", run_id, "--max-items", "10", "--deadline", "150m",
                         "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
        code, taken = wiki_json(capsys, "maint", "next", "--state-dir", st)
        assert code == 0
        ws_s = Path(taken["commands"][0].split()[3])
        assert wiki(capsys, "concept", "new", PROBE, "--dir", ws_s, "--type", "Metric", "--title", f"Probe {run_id}",
                    "--description", "Checks _item_evidence fault capture", "--tags", "metric",
                    "--source-id", f"src-{run_id.lower()}")[0] == 0
        with (ws_s / PROBE).open("a", encoding="utf-8") as concept:
            concept.write(f"Fact.[^src-{run_id.lower()}]\n\n[^src-{run_id.lower()}]: ev\n")
        # Remove cached evidence file so build() -> _item_evidence() must re-fetch from writer.
        ev_dir = ws_s / ".ai-wiki" / "items" / taken["item"]
        for cached_file in ev_dir.iterdir():
            cached_file.unlink()
        target_prefix = f"/maint/items/{taken['item']}/files/"
        monkeypatch.setattr(cli, "_http", lambda m, r, _h=handler, _p=target_prefix, **kw:
                            _h(m, r, **kw) if r.startswith(_p) else real_http(m, r, **kw))
        code, out = wiki(capsys, "propose", "--dir", ws_s, "--item", taken["item"])
        monkeypatch.setattr(cli, "_http", real_http)
        assert code == exp_code, (run_id, code, out)
        rf_s = maint.run_dir(st, run_id) / "run.json"
        assert json.loads(rf_s.read_text(encoding="utf-8"))["active_fault"]["kind"] == exp_kind, run_id
        code, rep_s = wiki_json(capsys, "maint", "end", "--run", run_id, "--state-dir", st)
        assert code == 0 and rep_s["lease"]["released"] is True, (run_id, rep_s)
        clock["now"] = clock["now"] + timedelta(minutes=1)


# --- post-compaction anti-text-drop loop_hint, safe stderr mirror, orphan-run telemetry (0.3.75) --


def test_post_compaction_loop_hint_across_verbs_stderr_mirror_and_boundaries(
    loop, capsys, monkeypatch,
) -> None:
    """2026-12-18 (0.3.75): 5/38 (and 3/4 post-0.3.74) scheduled Maintainer runs dropped on plain-text
    progress updates 0.8-11.1m after Claude Code context compaction without calling `maint end`, right
    after `maint next`, `validate`, or `propose`. All 6 loop verbs must surface `[KEEP LOOPING]`
    `loop_hint` on stdout and mirror it to stderr while budget, work, and >10m remain, staying silent
    on terminal/fault/dry-run/standalone/near-deadline edges and never starving `_fit_brief` files."""
    from datetime import UTC, datetime, timedelta

    st = Path(loop["st"])
    start = datetime(2026, 12, 18, 2, 0, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    for n in range(1, 7):
        enqueue(loop, f"repo:lh#{n}", f"Boundary {n} is {n * 10}.\n")

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-LH", "--max-items", "5", "--deadline", "150m",
                        "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0

    def run_both(*args) -> tuple[int, str, str]:
        capsys.readouterr()
        rc = cli.main(["-b", "kb-a", *(str(a) for a in args)])
        cap = capsys.readouterr()
        return rc, cap.out, cap.err

    def parse_json_tail(raw: str) -> dict:
        return json.loads(raw[raw.index("{"):])

    # 1. maint next (JSON & TOON): emits loop_hint in stdout AND mirrors [KEEP LOOPING] status=running to stderr.
    clock["now"] = start + timedelta(minutes=40)  # 110m left
    rc, out, err = run_both("maint", "next", "--state-dir", st, "--json")
    assert rc == 0
    n1 = parse_json_tail(out)
    assert "loop_hint" in n1 and "[KEEP LOOPING] status=running" in n1["loop_hint"], n1
    assert "110m left" in n1["loop_hint"] and "1/5 taken" in n1["loop_hint"] and "ready=5" in n1["loop_hint"]
    assert "NEVER emit text without a tool call" in n1["loop_hint"] and "`" not in n1["loop_hint"]
    assert n1["loop_hint"] in err, err
    ws = Path(n1["commands"][0].split()[3])
    # Resuming same item in TOON mode also surfaces loop_hint in stdout & stderr.
    rc, nt_out, nt_err = run_both("maint", "next", "--state-dir", st)
    assert rc == 0 and "loop_hint:" in nt_out and "[KEEP LOOPING] status=running" in nt_out
    assert "[KEEP LOOPING]" in nt_err

    # 2. validate (would_apply JSON & TOON, noop, rejected, standalone --upload): covers WAIO-9149 drop point!
    assert wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Loop hint probe",
                "--description", "Checks post-compaction loop_hint across verbs", "--tags", "metric",
                "--source-id", "lh-1")[0] == 0
    with (ws / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("Boundary 1 is 10.[^lh-1]\n\n[^lh-1]: lh#1\n")

    rc, v_out, v_err = run_both("validate", "--dir", ws, "--item", n1["item"], "--json")
    assert rc == 0
    vj = parse_json_tail(v_out)
    assert "loop_hint" in vj and "[KEEP LOOPING] status=running" in vj["loop_hint"], vj
    assert vj["loop_hint"] in v_err, v_err

    rc, vt_out, vt_err = run_both("validate", "--dir", ws, "--item", n1["item"])
    assert rc == 0 and "loop_hint:" in vt_out and "[KEEP LOOPING] status=running" in vt_out, vt_out
    assert "[KEEP LOOPING] status=running" in vt_err, vt_err

    # validate status=='noop' with --item still emits loop_hint; standalone --upload emits NONE.
    from aiwiki.cli import workspace as ws_cli

    real_judge = ws_cli.judge
    monkeypatch.setattr(ws_cli, "judge", lambda *a, **k: {"status": "noop", "http_status": 200})
    rc, vn_out, vn_err = run_both("validate", "--dir", ws, "--item", n1["item"], "--json")
    monkeypatch.setattr(ws_cli, "judge", real_judge)
    assert rc == 0
    vnj = parse_json_tail(vn_out)
    assert "loop_hint" in vnj and vnj["loop_hint"] in vn_err

    up_file = loop["tmp"] / "standalone-upload.md"
    up_file.write_text("Standalone upload evidence.\n", encoding="utf-8")
    rc, vu_out, vu_err = run_both("validate", "--dir", ws, "--upload", up_file, "--source-id", "lh-1", "--json")
    assert rc == 0 and "loop_hint" not in parse_json_tail(vu_out) and "KEEP LOOPING" not in vu_err

    # validate rejected & propose --dry-run must NOT emit loop_hint (stdout or stderr).
    saved_probe = (ws / PROBE).read_text(encoding="utf-8")
    (ws / PROBE).write_text("---\ntitle: [broken\n---\nbody\n", encoding="utf-8")
    rc, vb_out, vb_err = run_both("validate", "--dir", ws, "--item", n1["item"], "--json")
    (ws / PROBE).write_text(saved_probe, encoding="utf-8")
    assert rc == 6 and "loop_hint" not in parse_json_tail(vb_out) and "KEEP LOOPING" not in vb_err

    rc, pd_out, pd_err = run_both("propose", "--dry-run", "--dir", ws, "--item", n1["item"], "--state-dir", st,
                                  "--json")
    assert rc == 0 and "loop_hint" not in parse_json_tail(pd_out) and "KEEP LOOPING" not in pd_err

    # 3. propose (deprecation-only 429, CONFLICT+done vs CONFLICT+rejected, TOON OK, JSON OK, standalone --upload):
    real_propose = ws_cli.propose
    monkeypatch.setattr(
        ws_cli, "propose",
        lambda *a, **k: (ws_cli.REJECTED, {
            "status": "rejected", "http_status": 429, "quota_scope": "deprecations_per_day",
            "run_should_continue": True, "errors": [{"code": "rate_limited", "limit": "deprecations_per_day"}],
        }),
    )
    rc, dep_out, dep_err = run_both("propose", "--dir", ws, "--item", n1["item"], "--state-dir", st, "--json")
    assert rc == ws_cli.REJECTED
    dep_j = parse_json_tail(dep_out)
    assert "loop_hint" in dep_j and "[KEEP LOOPING] status=running" in dep_j["loop_hint"]
    assert dep_j["loop_hint"] in dep_err

    # CONFLICT + status=='done' (committed with pull conflict) -> emits loop_hint; CONFLICT + rejected -> silent.
    monkeypatch.setattr(
        ws_cli, "propose",
        lambda *a, **k: (ws_cli.CONFLICT, {"id": "j-conf-done", "status": "done", "http_status": 200}),
    )
    rc, cd_out, cd_err = run_both("propose", "--dir", ws, "--item", n1["item"], "--state-dir", st, "--json")
    assert rc == ws_cli.CONFLICT
    cd_j = parse_json_tail(cd_out)
    assert "loop_hint" in cd_j and cd_j["loop_hint"] in cd_err

    monkeypatch.setattr(
        ws_cli, "propose",
        lambda *a, **k: (ws_cli.CONFLICT, {"status": "rejected", "http_status": 409, "errors": [{"code": "conflict"}]}),
    )
    rc, cr_out, cr_err = run_both("propose", "--dir", ws, "--item", n1["item"], "--state-dir", st, "--json")
    assert rc == ws_cli.CONFLICT
    assert "loop_hint" not in parse_json_tail(cr_out) and "KEEP LOOPING" not in cr_err

    # Standalone propose (--upload, no --item) must NOT emit loop_hint even on OK.
    monkeypatch.setattr(ws_cli, "propose", lambda *a, **k: (ws_cli.OK, {"id": "j-up", "status": "done"}))
    rc, pu_out, pu_err = run_both("propose", "--dir", ws, "--upload", up_file, "--source-id", "lh-1",
                                  "--state-dir", st, "--json")
    assert rc == 0 and "loop_hint" not in parse_json_tail(pu_out) and "KEEP LOOPING" not in pu_err
    monkeypatch.setattr(ws_cli, "propose", real_propose)

    # Real propose OK in TOON mode surfaces loop_hint in stdout fields AND stderr!
    rc, pt_out, pt_err = run_both("propose", "--dir", ws, "--item", n1["item"], "--state-dir", st)
    assert rc == 0 and "loop_hint:" in pt_out and "[KEEP LOOPING] status=running" in pt_out, pt_out
    assert "[KEEP LOOPING] status=running" in pt_err, pt_err

    # 4. maint skip (JSON & TOON): emits loop_hint + stderr.
    rc, n2_out, _ = run_both("maint", "next", "--state-dir", st, "--json")
    n2 = parse_json_tail(n2_out)
    rc, s_out, s_err = run_both("maint", "skip", n2["item"], "--reason", "out_of_scope", "--state-dir", st, "--json")
    assert rc == 0
    sj = parse_json_tail(s_out)
    assert "loop_hint" in sj and "[KEEP LOOPING] status=running" in sj["loop_hint"] and sj["loop_hint"] in s_err

    rc, n2b_out, _ = run_both("maint", "next", "--state-dir", st, "--json")
    n2b = parse_json_tail(n2b_out)
    rc, st_out, st_err = run_both("maint", "skip", n2b["item"], "--reason", "out_of_scope", "--state-dir", st)
    assert rc == 0 and "loop_hint:" in st_out and "[KEEP LOOPING] status=running" in st_err

    # 5. maint park (TOON routine model_output -> emits; after active_fault -> suppressed).
    rc, n3_out, _ = run_both("maint", "next", "--state-dir", st, "--json")
    n3 = parse_json_tail(n3_out)
    rc, pk_out, pk_err = run_both("maint", "park", n3["item"], "--class", "model_output", "--detail", "retry",
                                  "--state-dir", st)
    assert rc == 0 and "loop_hint:" in pk_out and "[KEEP LOOPING] status=running" in pk_err

    # 6. maint next tight-brief stderr fallback: when _fit_brief trims loop_hint from stdout, stderr STILL gets it!
    real_fit = maint._fit_brief
    monkeypatch.setattr(maint, "_fit_brief", lambda b: {k: v for k, v in real_fit(b).items() if k != "loop_hint"})
    rc, n4_out, n4_err = run_both("maint", "next", "--state-dir", st, "--json")
    monkeypatch.setattr(maint, "_fit_brief", real_fit)
    assert rc == 0
    n4 = parse_json_tail(n4_out)
    assert "loop_hint" not in n4 and "[KEEP LOOPING] status=running" in n4_err, (n4, n4_err)

    # Plant an active_fault and park n4 -> loop_hint MUST be suppressed (both stdout & stderr)!
    rf_lh = maint.run_dir(st, "R-LH") / "run.json"
    st_data = json.loads(rf_lh.read_text(encoding="utf-8"))
    st_data["active_fault"] = {"kind": "quota_exhausted", "verb": "propose", "code": 11, "status": 429}
    rf_lh.write_text(json.dumps(st_data), encoding="utf-8")
    rc, pkf_out, pkf_err = run_both("maint", "park", n4["item"], "--class", "capacity", "--detail", "429",
                                    "--state-dir", st, "--json")
    assert rc == 0
    assert "loop_hint" not in parse_json_tail(pkf_out) and "KEEP LOOPING" not in pkf_err
    assert wiki_json(capsys, "maint", "end", "--run", "R-LH", "--state-dir", st)[0] == 0
    # After maint end, ended-run workspace must NOT emit loop_hint (validate/propose).
    assert maint.loop_hint(ws, "kb-a", state_dir=st) is None

    # 7. Real E2E `maint split` in a 2-item batch when last_ready == 0 (R1-2):
    #    splitting item A creates 2 ready children AND persists state['last_ready']=2 so closing item B
    #    (open_items -> []) STILL emits loop_hint (both TOON split and JSON skip)!
    items_root = loop["gate"].writer / ".okf" / "maint" / "items"
    for p in items_root.glob("it_*/item.json"):
        d = json.loads(p.read_text(encoding="utf-8"))
        if d.get("status") in ("ready", "parked"):
            d["status"] = "skipped"
            p.write_text(json.dumps(d, indent=2), encoding="utf-8")
    resp = loop["gate"].client.post(
        "/maint/items", params={"bundle": "kb-a"}, headers=loop["gate"].headers(), json={
            "items": [
                {"origin": {"kind": "repo"}, "topic_key": "repo:split#1", "brief": "repo:split#1", "files": [
                    {"name": "a.md", "content_b64": base64.b64encode(b"File A.\n").decode(),
                     "origin": {"kind": "git-file"}},
                    {"name": "b.md", "content_b64": base64.b64encode(b"File B.\n").decode(),
                     "origin": {"kind": "git-file"}},
                ]},
                {"origin": {"kind": "repo"}, "topic_key": "repo:split#2", "brief": "repo:split#2", "files": [
                    {"name": "c.md", "content_b64": base64.b64encode(b"File C.\n").decode(),
                     "origin": {"kind": "git-file"}},
                ]},
            ]},
    )
    assert resp.status_code == 200, resp.text
    two_file, batch_peer = resp.json()["items"][0]["id"], resp.json()["items"][1]["id"]

    assert wiki_json(capsys, "maint", "begin", "--run", "R-SPLIT", "--max-items", "10", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", st, "--config", loop["config"])[0] == 0
    rc, sp_n1_out, _ = run_both("maint", "next", "--state-dir", st, "--json")
    assert rc == 0, sp_n1_out
    rc, sp_n2_out, _ = run_both("maint", "next", "--batch", "--state-dir", st, "--json")
    assert rc == 0, sp_n2_out
    sp_n2 = parse_json_tail(sp_n2_out)
    assert sp_n2["ready"] == 0  # last_ready is 0 while holding both two_file and batch_peer!
    rc, sp_out, sp_err = run_both("maint", "split", two_file, "--group", "a.md", "--group", "b.md",
                                  "--state-dir", st)
    assert rc == 0 and "loop_hint:" in sp_out and "ready=2" in sp_out and "[KEEP LOOPING]" in sp_err, (sp_out, sp_err)
    # R1-2: state['last_ready'] was persisted as 2 -> closing batch_peer (open_items -> []) STILL emits loop_hint!
    rf_sp = maint.run_dir(st, "R-SPLIT") / "run.json"
    assert json.loads(rf_sp.read_text(encoding="utf-8")).get("last_ready") == 2
    rc, peer_out, peer_err = run_both("maint", "skip", batch_peer, "--reason", "out_of_scope",
                                      "--state-dir", st, "--json")
    assert rc == 0
    peer_j = parse_json_tail(peer_out)
    assert "loop_hint" in peer_j and "ready=2" in peer_j["loop_hint"] and peer_j["loop_hint"] in peer_err
    clock["now"] = clock["now"] + timedelta(minutes=145)
    assert wiki_json(capsys, "maint", "end", "--run", "R-SPLIT", "--state-dir", st)[0] == 0

    # 8. Boundary tests via unit helpers on run.json state.
    base_state = {
        "run": "R-EDGE-LH", "bundle": "kb-a", "collect": {"inbox": {"status": "ok"}},
        "taken": ["it_1", "it_2"], "max_items": 5,
        "deadline": maint._iso(clock["now"] + timedelta(seconds=601)),
        "stopped": None, "last_ready": 10, "open_items": [],
    }
    # 601s > 600s -> [KEEP LOOPING] pointing to [WRAP UP] (<=10m left); 600s <= 600s -> [WRAP UP]!
    h601 = maint._loop_hint_text(base_state)
    assert h601 and "[KEEP LOOPING] status=running" in h601 and "10m left" in h601
    assert "[WRAP UP]" in h601 and "<=10m left" in h601
    h600 = maint._loop_hint_text({**base_state, "deadline": maint._iso(clock["now"] + timedelta(seconds=600))})
    assert h600 and h600.startswith("[WRAP UP]") and "[KEEP LOOPING]" not in h600 and "maint end" in h600
    # Missing collect / stopped / active_fault -> suppressed.
    no_collect = {k: v for k, v in base_state.items() if k != "collect"}
    assert maint._loop_hint_text(no_collect) is None
    for stp in ("queue_empty", "budget", "deadline"):
        assert maint._loop_hint_text({**base_state, "stopped": stp}) is None
    for fk in ("quota_exhausted", "auth_failed", "service_error"):
        assert maint._loop_hint_text({**base_state, "active_fault": {"kind": fk}}) is None
    # Budget exhausted (taken == max_items): open_count=0 suppressed, open_count=1 STILL emitted!
    at_cap = {**base_state, "taken": [f"it_{i}" for i in range(5)]}
    assert maint._loop_hint_text(at_cap, open_count=0) is None
    assert maint._loop_hint_text(at_cap, open_count=1) is not None
    # Queue empty (ready == 0): open_count=0 suppressed, open_count=1 STILL emitted!
    no_ready = {**base_state, "last_ready": 0}
    assert maint._loop_hint_text(no_ready, ready=0, open_count=0) is None
    assert maint._loop_hint_text(no_ready, ready=0, open_count=1) is not None
    # Split children count as ready even when last_ready == 0.
    assert maint._loop_hint_text(no_ready, ready=2, open_count=0) is not None

    # 9. _fit_brief trims loop_hint BEFORE batch_hint, triage_hints, and files while keeping <= BRIEF_BYTES.
    long_ws = "/home/ubuntu/.ai-wiki/state/runs/00000000-0000-7000-8000-000000000001/ws"
    tight = {
        "item": "it_111111111111", "topic_key": "repo:t#1", "origin": "repo", "priority": 60,
        "brief": "x" * 120, "resumed": False, "attempts": {"started": 1, "counted": 0},
        "ready": 500,
        "budget": {"taken": 1, "max_items": 150, "deadline": "2099-01-01T00:00:00Z", "remaining_min": 120},
        "batch": {"open": ["it_111111111111"], "size": 1},
        "loop_hint": "[KEEP LOOPING] status=running " + "L" * 450,
        "batch_hint": "Batch 1/3..6 (ready=500): " + "B" * 300,
        "triage_hints": ["Multi-file repo (3 files): check every frozen file."],
        "evidence_dir": f"{long_ws}/.ai-wiki/items/it_111111111111",
        "files_total": 3,
        "files": [{"name": f"very-long-frozen-evidence-filename-number-{i}.md", "bytes": 2048} for i in (1, 2, 3)],
        "commands": [
            f"ai-wiki validate --dir {long_ws} --item it_111111111111",
            f"ai-wiki propose --dir {long_ws} --item it_111111111111",
            "ai-wiki maint skip it_111111111111 --reason <reason>",
            "ai-wiki maint next --batch --json",
        ],
    }
    assert len(json.dumps(tight, ensure_ascii=False).encode("utf-8")) > maint.BRIEF_BYTES
    fitted = maint._fit_brief(tight)
    assert len(json.dumps(fitted, ensure_ascii=False).encode("utf-8")) <= maint.BRIEF_BYTES
    assert "loop_hint" not in fitted and "batch_hint" in fitted and "triage_hints" in fitted
    assert len(fitted["files"]) == 3


def test_emit_loop_hint_posix_pipe_safety_preserves_json_on_2to1_and_mirrors_on_pipes() -> None:
    """Real OS pipe/subprocess test: `--json 2>&1 | python3 -c json.load` (118 historical calls) must
    NEVER be corrupted by stderr output, while `--json | python3` (separate stderr) MUST mirror
    `[KEEP LOOPING]` to stderr, and merged TOON avoids duplicate output unless trimmed from stdout."""
    import os
    import subprocess
    import sys

    hint = "[KEEP LOOPING] status=running (100m left, 10/150 taken, ready=500): NEVER emit text without a tool call."
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}

    def run_probe(as_json: bool, in_stdout: bool, merge_2to1: bool) -> subprocess.CompletedProcess:
        code = (
            "import json\n"
            "from aiwiki.cli import maint\n"
            f"hint = {hint!r}\n"
            f"if {as_json!r}:\n"
            f"    print(json.dumps({{'status': 'done', **({{'loop_hint': hint}} if {in_stdout!r} else {{}})}}))\n"
            "else:\n"
            f"    print('status: \"done\"' + ('\\nloop_hint: \"' + hint + '\"' if {in_stdout!r} else ''))\n"
            f"maint.emit_loop_hint(hint, as_json={as_json!r}, in_stdout={in_stdout!r})\n"
        )
        return subprocess.run(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merge_2to1 else subprocess.PIPE,
            text=True, env=env, check=True, timeout=15,
        )

    # A. Separate pipes (`--json | python3`): stdout is pure JSON AND stderr carries [KEEP LOOPING].
    sep = run_probe(as_json=True, in_stdout=True, merge_2to1=False)
    assert json.loads(sep.stdout)["loop_hint"] == hint
    assert hint in sep.stderr

    # B. Merged `2>&1` (`--json 2>&1 | python3 -c json.load`): MUST stay 100% valid JSON (no extra stderr line!).
    merged_json = run_probe(as_json=True, in_stdout=True, merge_2to1=True)
    parsed = json.loads(merged_json.stdout)
    assert parsed["status"] == "done" and parsed["loop_hint"] == hint

    # B2. Merged `2>&1` even when trimmed from stdout JSON: still MUST NOT corrupt JSON!
    merged_json_trim = run_probe(as_json=True, in_stdout=False, merge_2to1=True)
    assert json.loads(merged_json_trim.stdout) == {"status": "done"}

    # C. Merged TOON with loop_hint already in stdout: appears ONCE (no duplication).
    merged_toon = run_probe(as_json=False, in_stdout=True, merge_2to1=True)
    assert merged_toon.stdout.count("[KEEP LOOPING]") == 1

    # D. Merged TOON when _fit_brief trimmed loop_hint from stdout: STILL emits once AND flushes stdout
    #    first so [KEEP LOOPING] lands at the end of the tool output (R1-4).
    merged_toon_trim = run_probe(as_json=False, in_stdout=False, merge_2to1=True)
    assert merged_toon_trim.stdout.count("[KEEP LOOPING]") == 1
    assert merged_toon_trim.stdout.rstrip().endswith(hint), merged_toon_trim.stdout


def test_maint_begin_records_previous_unended_run_telemetry(loop, capsys, monkeypatch) -> None:
    """When a previous run on the same bundle never called `maint end` (plain-text drop or crash),
    the next `maint begin` records `previous_unended_run` in `run.json` and its output; clean prior
    runs leave `previous_unended_run` absent."""
    st = Path(loop["st"])
    enqueue(loop, "repo:orph#1", "Orphan fact 1.\n")
    enqueue(loop, "repo:orph#2", "Orphan fact 2.\n")

    # 1. Clean run R-CLEAN (including repeat begin of same run) has NO previous_unended_run.
    code, b0 = wiki_json(capsys, "maint", "begin", "--run", "R-CLEAN", "--max-items", "5", "--deadline", "5m",
                         "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0 and "previous_unended_run" not in b0
    code, b0_rep = wiki_json(capsys, "maint", "begin", "--run", "R-CLEAN", "--max-items", "5", "--deadline", "5m",
                             "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0 and "previous_unended_run" not in b0_rep
    assert wiki_json(capsys, "maint", "end", "--run", "R-CLEAN", "--state-dir", st)[0] == 0

    code, b1 = wiki_json(capsys, "maint", "begin", "--run", "R-DROP", "--max-items", "10", "--deadline", "150m",
                         "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0 and "previous_unended_run" not in b1
    assert wiki_json(capsys, "maint", "next", "--state-dir", st)[0] == 0

    # Simulate R-DROP dropping without calling maint end (pointer still on R-DROP, lease expires).
    expire_lease(loop)

    # 2. Next run R-AFTER-DROP detects orphaned R-DROP with has_report=False, taken=1, had_fault=False.
    code, b2 = wiki_json(capsys, "maint", "begin", "--run", "R-AFTER-DROP", "--max-items", "10", "--deadline", "150m",
                         "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0
    prev = b2.get("previous_unended_run")
    assert prev is not None and prev["run"] == "R-DROP" and prev["has_report"] is False, b2
    assert prev["taken"] == 1 and prev["max_items"] == 10 and prev["had_fault"] is False, prev
    saved = json.loads((maint.run_dir(st, "R-AFTER-DROP") / "run.json").read_text(encoding="utf-8"))
    assert saved["previous_unended_run"] == prev

    # 3. Repeating begin with the same run id preserves previous_unended_run even if the pointer drifted.
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-DRIFT", "bundle": "kb-a"})
    code, b2_again = wiki_json(capsys, "maint", "begin", "--run", "R-AFTER-DROP", "--max-items", "10",
                               "--deadline", "150m", "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0 and b2_again.get("previous_unended_run") == prev

    # 4. Run whose `maint end` wrote report.json but DELETE lease failed -> next begin records has_report=True,
    #    had_fault=True so daily health distinguishes a failed lease release from a plain-text drop.
    real_call = maint._call

    def fail_del(method, route, **kwargs):
        if (method, route) == ("DELETE", "/maint/lease/maintainer"):
            raise MaintError("DELETE /maint/lease/maintainer answered 524", status=524)
        return real_call(method, route, **kwargs)

    # Set short deadline so maint end passes guard cleanly.
    rf2 = maint.run_dir(st, "R-AFTER-DROP") / "run.json"
    d2 = json.loads(rf2.read_text(encoding="utf-8"))
    d2["deadline"] = "2020-01-01T00:00:00Z"
    rf2.write_text(json.dumps(d2), encoding="utf-8")
    monkeypatch.setattr(maint, "_call", fail_del)
    code, rep_df = wiki_json(capsys, "maint", "end", "--run", "R-AFTER-DROP", "--state-dir", st)
    monkeypatch.setattr(maint, "_call", real_call)
    assert code == 0 and rep_df["lease"]["released"] is False
    expire_lease(loop)

    code, b3 = wiki_json(capsys, "maint", "begin", "--run", "R-AFTER-DELFAIL", "--max-items", "10", "--deadline",
                         "150m", "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0
    prev3 = b3.get("previous_unended_run")
    assert prev3 is not None and prev3["run"] == "R-AFTER-DROP", b3
    assert prev3["has_report"] is True and prev3["had_fault"] is True, prev3

    # 5. R1-1: failure before pointer write (_cursor 502) MUST preserve the prior unended run's pointer
    #    and still surface previous_unended_run on exit 4; failure after pointer write (workspace.pull)
    #    unlinks only this run's pointer while surfacing previous_unended_run on exit 4.
    expire_lease(loop)
    real_cursor = maint._cursor
    monkeypatch.setattr(maint, "_cursor", lambda *a, **k: (_ for _ in ()).throw(MaintError("cursor 502", status=502)))
    code, b_curfail = wiki_json(capsys, "maint", "begin", "--run", "R-CURFAIL", "--max-items", "10", "--deadline",
                                "150m", "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    monkeypatch.setattr(maint, "_cursor", real_cursor)
    assert code == maint.PREFLIGHT and b_curfail["failed"] == "workspace", b_curfail
    assert (b_curfail.get("previous_unended_run") or {}).get("run") == "R-AFTER-DELFAIL", b_curfail
    assert (maint._read(maint._pointer(st, "kb-a")) or {}).get("run") == "R-AFTER-DELFAIL"

    from aiwiki.cli import workspace as ws_cli

    real_pull = ws_cli.pull
    monkeypatch.setattr(ws_cli, "pull", lambda *a, **k: (_ for _ in ()).throw(ws_cli.WorkspaceError("pull boom", 1)))
    code, b_pullfail = wiki_json(capsys, "maint", "begin", "--run", "R-PULLFAIL", "--max-items", "10", "--deadline",
                                 "150m", "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    monkeypatch.setattr(ws_cli, "pull", real_pull)
    assert code == maint.PREFLIGHT and b_pullfail["failed"] == "workspace", b_pullfail
    assert (b_pullfail.get("previous_unended_run") or {}).get("run") == "R-AFTER-DELFAIL", b_pullfail
    assert not maint._pointer(st, "kb-a").exists()

    # 6. R1-5: malformed non-list `taken` in a corrupted prior run.json never raises TypeError inside begin().
    corrupt_dir = maint.run_dir(st, "R-CORRUPT")
    maint._write(corrupt_dir / "run.json", {"run": "R-CORRUPT", "bundle": "kb-a", "taken": 42, "max_items": 10})
    maint._write(maint._pointer(st, "kb-a"), {"run": "R-CORRUPT", "bundle": "kb-a"})
    prev_corrupt = maint._detect_previous_unended(st, "kb-a", "R-NEXT-OK")
    assert prev_corrupt is not None and prev_corrupt["run"] == "R-CORRUPT" and prev_corrupt["taken"] is None


def test_propose_high_backlog_batch_guard_refuses_and_recovers_cleanly(loop, capsys, monkeypatch) -> None:
    """2026-12-19 (0.3.77): soft batch_hint failed in Mode A (0% batching, filters popping batch_hint)
    and Mode B (post-compaction collapse to singles). Under high backlog (ready >= 100), propose must
    deterministically refuse <3-item changesets with exit 2 (batch_required), echo the active source_id
    and exact `maint next --batch --json` command, avoid HTTP submit / proposals.jsonl / active_fault /
    workspace revert, and cleanly accept once batched to >=3 items."""
    from aiwiki.cli import workspace as ws_cli

    st = loop["st"]
    r1 = enqueue(loop, "repo:hb#1", "High-backlog rule 1 is alpha=10.\n")
    r2 = enqueue(loop, "repo:hb#2", "High-backlog rule 2 is beta=20.\n")
    r3 = enqueue(loop, "repo:hb#3", "Transient noise to skip.\n")
    r4 = enqueue(loop, "repo:hb#4", "High-backlog rule 4 is gamma=30.\n")

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-HB-GUARD", "--max-items", "20", "--deadline", "150m",
                        "--only", "inbox", "--state-dir", st, "--config", loop["config"])
    assert code == 0

    # 1. Claim first item; verify clean-workspace suggested batch.source_id is run-unique.
    code, n1 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == 0 and n1["item"] in {r1, r2, r3, r4}, n1
    it1 = n1["item"]
    assert n1["batch"].get("source_id", "").startswith("batch-"), n1["batch"]
    ws = n1["commands"][0].split()[3]

    # Simulate high backlog (ready=150) in run.json and verify _commands puts `maint next --batch` ahead of `propose`.
    run_file = maint.run_dir(Path(st), "R-HB-GUARD") / "run.json"
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved["last_ready"] = 150
    run_file.write_text(json.dumps(saved), encoding="utf-8")
    hb_cmds = maint._commands(saved, Path(st), it1, open_items=[it1], ready=150)
    assert hb_cmds[0].startswith("ai-wiki validate "), hb_cmds
    assert "maint next --batch" in hb_cmds[1], hb_cmds
    assert any("propose" in c for c in hb_cmds[2:]), hb_cmds

    # Edit concept for it1 with an arbitrary topic source-id (not batch-*), as agents do after compaction.
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "High backlog probe",
                     "--description", "Tracks high-backlog batch guard", "--tags", "metric,batch",
                     "--source-id", "topic-hb-1")
    assert code == 0, out
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("High-backlog rule 1 is alpha=10.[^topic-hb-1]\n\n[^topic-hb-1]: hb#1\n")

    # 2. validate exits 0 (incremental validation still works) and names active source-id + enforcement cue.
    code, v1 = wiki_json(capsys, "validate", "--dir", ws, "--item", it1)
    assert code == 0 and v1["status"] == "would_apply", v1
    assert "batch_hint" in v1 and "topic-hb-1" in v1["batch_hint"] and "maint next --batch" in v1["batch_hint"], v1

    # 3. maint next WITHOUT --batch while dirty under high backlog exits 12 and points to --batch!
    code, d12 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    assert code == maint.DIRTY and "maint next --batch" in d12.get("error", ""), d12

    # 4. propose with 1 item under ready=150 MUST refuse locally with exit 2 (batch_required) & ZERO submit() calls.
    submit_calls = 0
    real_submit = ws_cli.submit

    def spy_submit(*args, **kwargs):
        nonlocal submit_calls
        submit_calls += 1
        return real_submit(*args, **kwargs)

    monkeypatch.setattr(ws_cli, "submit", spy_submit)
    code, ref1 = wiki_json(capsys, "propose", "--dir", ws, "--item", it1, "--state-dir", st)
    assert code == maint.USAGE and submit_calls == 0, (code, submit_calls, ref1)
    assert ref1["status"] == "batch_required", ref1
    assert ref1["detail"]["code"] == "batch_required", ref1
    assert ref1["detail"]["batch_size"] == 1 and ref1["detail"]["min_batch"] == 3, ref1
    assert ref1["detail"]["active_source_id"] == "topic-hb-1", ref1
    assert "maint next --batch" in ref1["detail"]["next"], ref1
    assert "remaining_min" in ref1 and "loop_hint" in ref1, ref1
    # Workspace edits preserved, proposals.jsonl untouched, active_fault NOT set.
    assert (Path(ws) / PROBE).is_file()
    props_path = maint.run_dir(Path(st), "R-HB-GUARD") / "proposals.jsonl"
    assert not props_path.exists() or props_path.read_text(encoding="utf-8").strip() == ""
    assert "active_fault" not in json.loads(run_file.read_text(encoding="utf-8"))

    # Retrying propose a second time without claiming another item MUST STILL refuse (no retry bypass).
    code, ref1_again = wiki_json(capsys, "propose", "--dir", ws, "--item", it1, "--state-dir", st)
    assert code == maint.USAGE and ref1_again["status"] == "batch_required" and submit_calls == 0

    # TOON mode refusal also exits 2 and emits stderr mirror when stdout/stderr are distinct.
    code, ref1_toon = wiki(capsys, "propose", "--dir", ws, "--item", it1, "--state-dir", st)
    assert code == maint.USAGE and "batch_required" in ref1_toon and submit_calls == 0, ref1_toon

    # 5. Claim second item with --batch: maint next surfaces existing workspace source_id (`topic-hb-1`).
    code, n2 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    it2 = n2["item"]
    assert code == 0 and it2 != it1 and n2["batch"]["size"] == 2, n2
    assert n2["batch"].get("source_id") == "topic-hb-1", n2["batch"]
    assert "topic-hb-1" in n2.get("batch_hint", ""), n2

    # Keep high-backlog ready=150 in run.json after test queue's small ready response.
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved["last_ready"] = 150
    run_file.write_text(json.dumps(saved), encoding="utf-8")

    # Edit it2 reusing `topic-hb-1`; 2-item propose still refuses (< 3).
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("High-backlog rule 2 is beta=20.[^topic-hb-1]\n")
    code, ref2 = wiki_json(capsys, "propose", "--dir", ws, "--item", it1, "--item", it2, "--state-dir", st)
    assert code == maint.USAGE and ref2["detail"]["code"] == "batch_required" and ref2["detail"]["batch_size"] == 2
    assert submit_calls == 0

    # 6. Claim third item with --batch, then skip it: resolve() MUST keep `maint next --batch` & open_items!
    code, n3 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    it3 = n3["item"]
    assert code == 0 and it3 not in {it1, it2}
    code, sk3 = wiki_json(capsys, "maint", "skip", it3, "--reason", "no_durable_knowledge",
                          "--note", "Transient noise skipped during batch test", "--state-dir", st)
    assert code == 0 and "maint next --batch" in sk3.get("next", ""), sk3
    assert sk3.get("open_items") == [it1, it2], sk3
    assert sk3.get("batch_source_id") == "topic-hb-1", sk3

    # 7. Claim fourth item with --batch, edit reusing `topic-hb-1`, propose 3-item batch -> PASSES guard & commits!
    code, n4 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    it4 = n4["item"]
    assert code == 0 and it4 not in {it1, it2, it3} and n4["batch"]["size"] == 3
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved["last_ready"] = 150
    run_file.write_text(json.dumps(saved), encoding="utf-8")
    with (Path(ws) / PROBE).open("a", encoding="utf-8") as concept:
        concept.write("High-backlog rule 4 is gamma=30.[^topic-hb-1]\n")
    code, ok3 = wiki_json(capsys, "propose", "--dir", ws, "--item", it1, "--item", it2, "--item", it4,
                          "--state-dir", st)
    assert code == 0 and ok3["status"] == "done" and submit_calls == 1, (code, ok3)
    after = json.loads(run_file.read_text(encoding="utf-8"))
    assert after.get("batch_seq", 1) >= 2 and not after.get("batch_opened_at") and not after.get("batch_parked")

    # 8. End-to-end `maint park` in a batch sets batch_parked=True, suggests proposing the rest, and allows flushing!
    r5 = enqueue(loop, "repo:hb#5", "High-backlog rule 5 is delta=40.\n")
    r6 = enqueue(loop, "repo:hb#6", "Bad item to park.\n")
    code, n5 = wiki_json(capsys, "maint", "next", "--state-dir", st)
    it5 = n5["item"]
    assert code == 0 and it5 in {r5, r6}
    assert n5["batch"]["source_id"].endswith("-02"), n5["batch"]
    code, n6 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", st)
    it6 = n6["item"]
    assert code == 0 and it6 != it5
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    saved["last_ready"] = 150
    run_file.write_text(json.dumps(saved), encoding="utf-8")
    p5_body = (Path(ws) / PROBE).read_text(encoding="utf-8").replace(
        "sources:\n", f"sources:\n- id: {n5['batch']['source_id']}\n  resource: evidence:packet\n", 1
    ) + f"\nRule 5 is delta=40.[^{n5['batch']['source_id']}]\n\n[^{n5['batch']['source_id']}]: hb#5\n"
    (Path(ws) / PROBE).write_text(p5_body, encoding="utf-8")
    code, pk6 = wiki_json(capsys, "maint", "park", it6, "--class", "model_output",
                          "--detail", "unfixable refusal in batch", "--state-dir", st)
    assert code == 0 and "propose" in pk6.get("next", "") and it5 in pk6.get("next", ""), pk6
    assert json.loads(run_file.read_text(encoding="utf-8")).get("batch_parked") is True
    code, ok_rest = wiki_json(capsys, "propose", "--dir", ws, "--item", it5, "--state-dir", st)
    assert code == 0 and ok_rest["status"] == "done" and submit_calls == 2, (code, ok_rest)
    assert not json.loads(run_file.read_text(encoding="utf-8")).get("batch_parked")


def test_propose_high_backlog_batch_guard_escape_hatches(loop, capsys, monkeypatch) -> None:
    """Every deterministic escape hatch must allow flushing cleanly with exact boundary checks,
    and stderr mirroring on `batch_required` must never corrupt `--json 2>&1` stdout."""
    from datetime import timedelta

    from aiwiki.cli import workspace as ws_cli
    from aiwiki.runtime import changeset

    st = Path(loop["st"])
    ws_dir = st / "runs" / "hb-escapes" / "ws"
    (ws_dir / ".ai-wiki").mkdir(parents=True, exist_ok=True)
    run_dir_p = ws_dir.parent
    now = maint._now()
    future_iso = maint._iso(now + timedelta(seconds=3600))
    opened_iso = maint._iso(now - timedelta(seconds=60))

    def write_state(**overrides) -> dict:
        s = {
            "run": "R-HB-ESC",
            "bundle": "kb-a",
            "workspace": str(ws_dir.resolve()),
            "collect": {"inbox": {"status": "ok"}},
            "taken": ["it_aaaaaaaaaaaa"],
            "open_items": ["it_aaaaaaaaaaaa"],
            "max_items": 150,
            "deadline": future_iso,
            "last_ready": 100,
            "batch_opened_at": opened_iso,
            "batch_seq": 1,
            "quotas": {"deprecations_per_day": {"limit": 10, "used": 0, "remaining": 10}},
        }
        s.update(overrides)
        maint._write(run_dir_p / "run.json", s)
        maint._write(maint._pointer(st, "kb-a"), {"run": "R-HB-ESC", "bundle": "kb-a"})
        return s

    def make_req(items=("it_aaaaaaaaaaaa",), n_files=1, n_deps=0, close_items=True, source_id="batch-esc-01"):
        files = [{"path": f"metrics/m{i}.md", "op": "put", "content": "x"} for i in range(n_files)]
        files += [{"path": f"metrics/d{i}.md", "op": "deprecate", "reason": "done"} for i in range(n_deps)]
        return {
            "work_items": list(items),
            "close_items": close_items,
            "files": files,
            "evidence": {"id": source_id, "item_files": ["it_aaaaaaaaaaaa/a.md"]},
        }

    def make_ev(n_bytes=1024):
        return ws_cli.Evidence([changeset.EvidenceFile("it_aaaaaaaaaaaa/a.md", b"x" * n_bytes, {"kind": "issue"})])

    # Baseline: ready=100 (exact boundary) refuses 1-item proposal; ready=99 allows.
    write_state(last_ready=100)
    res_100 = maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                              local_status="would_apply")
    assert res_100 is not None and res_100["detail"]["code"] == "batch_required", res_100
    assert res_100["detail"]["active_source_id"] == "batch-esc-01"

    write_state(last_ready=99)
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Non-would_apply (noop / rejected), close_items=False, empty work_items -> allowed.
    write_state(last_ready=200)
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="noop") is None
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(close_items=False), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(items=()), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Terminal stopped states -> allowed.
    for stopped in ("queue_empty", "budget", "deadline"):
        write_state(stopped=stopped)
        assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                               local_status="would_apply") is None

    # Budget boundary: taken == max_items -> allowed; remaining_budget == 1 lowers min_batch to 2.
    write_state(taken=[f"it_{i:012x}" for i in range(150)], max_items=150)
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    write_state(taken=[f"it_{i:012x}" for i in range(149)], max_items=150)
    res_b1 = maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                             local_status="would_apply")
    assert res_b1 is not None and res_b1["detail"]["min_batch"] == 2, res_b1

    # Deadline margin boundary: <= 600s allowed, >= 601s refused.
    write_state(deadline=maint._iso(maint._now() + timedelta(seconds=600)))
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    write_state(deadline=maint._iso(maint._now() + timedelta(seconds=605)))
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None

    # Active fault -> allowed.
    write_state(active_fault={"kind": "service_error", "verb": "propose", "code": 1, "status": 502, "error": "502"})
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Files boundary: 15 refused, 16 allowed.
    write_state()
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(n_files=15), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(n_files=16), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Deprecation boundaries: 3 allowed; dep_ops == dep_remaining allowed; 2 with rem=10 refused.
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(n_files=1, n_deps=2), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(n_files=1, n_deps=3), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    write_state(quotas={"deprecations_per_day": {"limit": 10, "used": 9, "remaining": 1}})
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(n_files=1, n_deps=1), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Evidence size boundary: 512 KiB - 1 refused, 512 KiB allowed.
    write_state()
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(512 * 1024 - 1), state_dir=st,
                                           local_status="would_apply") is not None
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(512 * 1024), state_dir=st,
                                           local_status="would_apply") is None

    # Batch parked flag -> allowed.
    write_state(batch_parked=True)
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Batch age boundary: 895s refused, 900s allowed.
    write_state(batch_opened_at=maint._iso(maint._now() - timedelta(seconds=895)))
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None
    write_state(batch_opened_at=maint._iso(maint._now() - timedelta(seconds=905)))
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None

    # Prior failed propose for an item in `work_items` -> allowed ONLY for sent failures (R1-3);
    # local pre-send rejections (`sent: False`) and unrelated items MUST still refuse!
    write_state()
    props_p = run_dir_p / "proposals.jsonl"
    props_p.write_text(json.dumps({"items": ["it_other0000000"], "exit": 6, "status": "rejected", "sent": True}) + "\n",
                       encoding="utf-8")
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None
    props_p.write_text(
        json.dumps({"items": ["it_aaaaaaaaaaaa"], "exit": 6, "status": "rejected", "sent": False}) + "\n",
        encoding="utf-8",
    )
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is not None
    props_p.write_text(json.dumps({"items": ["it_aaaaaaaaaaaa"], "exit": 7, "status": "rejected", "sent": True}) + "\n",
                       encoding="utf-8")
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    props_p.unlink()

    # R1-4: unlisted open items appear in BOTH `error` (stderr mirror) and `hint`.
    write_state(open_items=["it_aaaaaaaaaaaa", "it_bbbbbbbbbbbb", "it_cccccccccccc"])
    res_unlisted = maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                                   local_status="would_apply")
    assert res_unlisted is not None
    assert "it_bbbbbbbbbbbb" in res_unlisted["error"] and "it_cccccccccccc" in res_unlisted["error"], res_unlisted
    assert "--item it_aaaaaaaaaaaa --item it_bbbbbbbbbbbb --item it_cccccccccccc" in res_unlisted["error"]
    assert "it_bbbbbbbbbbbb" in res_unlisted["hint"]

    # R1-2: batch_hint(validate), _commands(), and _batch_guard_enforced() align with active escapes
    # (batch_parked, <=10m deadline margin, >=15m batch age, and deprecation quota boundary).
    st_parked = write_state(last_ready=150, batch_parked=True)
    assert not maint._batch_guard_enforced(st_parked, ready=150)
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_aaaaaaaaaaaa"], phase="validate", state_dir=st) is None
    assert maint._commands(st_parked, st, "it_aaaaaaaaaaaa", open_items=["it_aaaaaaaaaaaa"],
                           ready=150)[1].startswith("ai-wiki propose ")
    st_near = write_state(last_ready=150, deadline=maint._iso(maint._now() + timedelta(seconds=300)))
    assert not maint._batch_guard_enforced(st_near, ready=150)
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_aaaaaaaaaaaa"], phase="validate", state_dir=st) is None
    assert maint._commands(st_near, st, "it_aaaaaaaaaaaa", open_items=["it_aaaaaaaaaaaa"],
                           ready=150)[1].startswith("ai-wiki propose ")
    st_old = write_state(last_ready=150, batch_opened_at=maint._iso(maint._now() - timedelta(seconds=905)))
    assert not maint._batch_guard_enforced(st_old, ready=150)
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_aaaaaaaaaaaa"], phase="validate", state_dir=st) is None
    write_state(last_ready=150, quotas={"deprecations_per_day": {"limit": 10, "used": 9, "remaining": 1}})
    assert maint.batch_hint(ws_dir, "kb-a", items=["it_aaaaaaaaaaaa"], phase="validate",
                            state_dir=st, deprecations=1) is None

    # Unresolved `.mine` conflict in workspace -> allowed.
    write_state()
    mine_f = ws_dir / "metrics" / "m0.md.mine"
    mine_f.parent.mkdir(parents=True, exist_ok=True)
    mine_f.write_text("mine\n", encoding="utf-8")
    assert maint.check_propose_batch_guard(ws_dir, "kb-a", make_req(), make_ev(), state_dir=st,
                                           local_status="would_apply") is None
    mine_f.unlink()

    # Stderr stream safety: separate streams mirror `[BATCH REQUIRED]`, merged `--json 2>&1` does NOT corrupt JSON.
    monkeypatch.setattr(maint, "_same_stream", lambda a, b: False)
    capsys.readouterr()
    maint.emit_batch_refusal("[BATCH REQUIRED] claim next", as_json=True)
    assert "[BATCH REQUIRED]" in capsys.readouterr().err
    monkeypatch.setattr(maint, "_same_stream", lambda a, b: True)
    capsys.readouterr()
    maint.emit_batch_refusal("[BATCH REQUIRED] claim next", as_json=True)
    assert capsys.readouterr().err == ""

    # Cached `noop` validation status must NOT be misclassified as `would_apply` by propose batch guard (kills M27),
    # and explicit `validate --source-id` must surface in `batch_hint` even without disk auto-detection (kills M28).
    r_np = enqueue(loop, "repo:hb-noop#1", "Noop cache probe.\n")
    assert wiki_json(capsys, "maint", "begin", "--run", "R-HB-NOOP", "--max-items", "20", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", str(st), "--config", loop["config"])[0] == 0
    code, nn = wiki_json(capsys, "maint", "next", "--state-dir", str(st))
    assert code == 0 and nn["item"] == r_np
    ws_n = Path(nn["commands"][0].split()[3])
    rf_n = maint.run_dir(st, "R-HB-NOOP") / "run.json"
    sn = json.loads(rf_n.read_text(encoding="utf-8"))
    sn["last_ready"] = 150
    rf_n.write_text(json.dumps(sn), encoding="utf-8")
    # Write a concept edit to test explicit --source-id (M28), then cache a `noop` status to verify M27.
    assert wiki(capsys, "concept", "new", PROBE, "--dir", str(ws_n), "--type", "Metric", "--title", "Noop probe",
                "--description", "Tests cached noop and explicit source-id", "--tags", "metric",
                "--source-id", "sid-disk-a")[0] == 0
    with (ws_n / PROBE).open("a", encoding="utf-8") as cf:
        cf.write("Claim A.[^sid-disk-a]\n\n[^sid-disk-a]: src\n")
    # Explicit --source-id override (different from disk-detected sid-disk-a) is passed through validate -> batch_hint.
    monkeypatch.setattr(maint, "_active_workspace_source_id", lambda _r: None)
    code, v_sid = wiki_json(capsys, "validate", "--dir", str(ws_n), "--item", r_np, "--source-id", "sid-disk-a")
    assert code == 0 and "sid-disk-a" in v_sid.get("batch_hint", ""), v_sid
    # Cache a `noop` status for the exact current request fingerprint -> propose must NOT return batch_required!
    ws_state = ws_cli.load(ws_n)
    req_n, ev_n = ws_cli.build(ws_n, ws_state, item=[r_np])
    ws_cli._record_validation(ws_n, ws_state, req_n, ev_n, {"status": "noop"}, cacheable=True)
    submit_seen = []

    def fake_noop_submit(*_a, **_k):
        submit_seen.append(1)
        return 200, {"status": "done", "noop": True}

    monkeypatch.setattr(ws_cli, "submit", fake_noop_submit)
    code, p_noop = wiki_json(capsys, "propose", "--dir", str(ws_n), "--item", r_np, "--state-dir", str(st))
    assert code == 0 and len(submit_seen) == 1 and p_noop.get("status") != "batch_required", (code, p_noop)


def test_maint_tail_wrapup_hint_and_park_burn_loop_guard(loop, capsys, monkeypatch) -> None:
    """2026-12-20 (0.3.80): in <=MAINT_END_MARGIN_S (10m) tail window, emit [WRAP UP] instead of
    returning None, point maint park (timeout/context) next directly to maint end, and exit 11
    (stopped='deadline', reason='tail_park_limit') from maint next once TAIL_PARK_STOP_LIMIT (2)
    unique items are parked as timeout/context without an intervening committed propose."""
    from datetime import UTC, datetime, timedelta

    from aiwiki.cli import main as cli
    from aiwiki.cli import maint
    from aiwiki.cli import workspace as ws_cli

    clock = {"now": datetime(2026, 12, 21, 5, 0, 0, tzinfo=UTC)}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])
    monkeypatch.setattr(maint, "_same_stream", lambda a, b: False)

    def run_both(*argv: str) -> tuple[int, str, str]:
        capsys.readouterr()
        rc = cli.main(["-b", "kb-a", *argv])
        io_ = capsys.readouterr()
        return rc, io_.out, io_.err

    def parse_json_tail(text: str) -> dict:
        idx = text.rfind("\n{")
        raw = text[idx + 1:] if idx != -1 else text[text.find("{"):]
        return json.loads(raw)

    # --- 1. Unit boundary checks on _loop_hint_text ---
    base_state = {
        "run": "R-TAIL-UNIT", "bundle": "kb-a", "collect": {"inbox": {"status": "ok"}},
        "taken": ["it_1", "it_2"], "max_items": 150,
        "deadline": maint._iso(clock["now"] + timedelta(seconds=601)),
        "stopped": None, "last_ready": 500, "open_items": [],
    }
    h601 = maint._loop_hint_text(base_state)
    assert h601 and "[KEEP LOOPING] status=running" in h601 and "[WRAP UP] (<=10m left)" in h601

    # Tail window (600s, 300s, 0s, -15s): [WRAP UP] tailored by open_count, never [KEEP LOOPING].
    for secs in (600, 300, 0, -15):
        s_tail = {**base_state, "deadline": maint._iso(clock["now"] + timedelta(seconds=secs))}
        h_open = maint._loop_hint_text(s_tail, open_count=1)
        assert h_open and h_open.startswith("[WRAP UP]") and "[KEEP LOOPING]" not in h_open
        assert "finish/propose or park" in h_open and "maint end" in h_open and "maint park+next" in h_open
        assert "NEVER emit text without a tool call" in h_open
        h_empty = maint._loop_hint_text(s_tail, open_count=0)
        assert h_empty and h_empty.startswith("[WRAP UP]") and "[KEEP LOOPING]" not in h_empty
        assert "call maint end directly now" in h_empty and "maint park+next" in h_empty
        assert "NEVER emit text without a tool call" in h_empty

    # Even in tail window, missing collect / terminal stopped / active_fault still suppress loop_hint.
    s_300 = {**base_state, "deadline": maint._iso(clock["now"] + timedelta(seconds=300))}
    assert maint._loop_hint_text({k: v for k, v in s_300.items() if k != "collect"}) is None
    for stp in ("queue_empty", "budget", "deadline"):
        assert maint._loop_hint_text({**s_300, "stopped": stp}) is None
    for fk in ("quota_exhausted", "auth_failed", "service_error"):
        assert maint._loop_hint_text({**s_300, "active_fault": {"kind": fk}}) is None

    # --- 2. End-to-end tail burn-loop block (01a28cac / 01a288d0 / 01a26a8e replay) ---
    ids = [enqueue(loop, f"repo:tb#{i}", f"Tail burn {i}.\n") for i in range(1, 9)]
    st = Path(loop["st"])
    assert wiki_json(capsys, "maint", "begin", "--run", "R-TB", "--max-items", "150", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", str(st), "--config", loop["config"])[0] == 0

    # Mid-run (rem_s > 600): timeout park MUST NOT increment tail_parked_items or block next!
    clock["now"] = clock["now"] + timedelta(minutes=60)  # 90m left (>600s)
    rc, n0_out, n0_err = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    n0 = parse_json_tail(n0_out)
    assert "[KEEP LOOPING]" in n0["loop_hint"] and "[WRAP UP] (<=10m left)" in n0["loop_hint"]
    assert n0["loop_hint"] in n0_err
    rc, pk0_out, _ = run_both("maint", "park", n0["item"], "--class", "timeout", "--detail", "propose cut off",
                              "--state-dir", str(st), "--json")
    assert rc == 0
    pk0 = parse_json_tail(pk0_out)
    assert pk0["next"] == "ai-wiki maint next --json"
    st_json = json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))
    assert not st_json.get("tail_parked_items")

    # Enter tail window: 145m elapsed -> 5m (300s <= 600s) left.
    clock["now"] = clock["now"] + timedelta(minutes=85)  # total 145m -> 300s left

    # Capacity parks in tail window MUST NEVER increment tail_parked_items (01a2931c non-regression).
    # R1-P2-1: in <=10m tail window, maint next suppresses batch_hint and `maint next --batch` in commands!
    for _ in range(3):
        rc, nc_out, nc_err = run_both("maint", "next", "--state-dir", str(st), "--json")
        assert rc == 0
        nc = parse_json_tail(nc_out)
        assert nc["loop_hint"].startswith("[WRAP UP]") and nc["loop_hint"] in nc_err
        assert "batch_hint" not in nc, nc
        assert not any("maint next --batch" in c for c in nc["commands"]), nc["commands"]
        rc, pkc_out, pkc_err = run_both("maint", "park", nc["item"], "--class", "capacity",
                                        "--detail", "huge archive", "--state-dir", str(st), "--json")
        assert rc == 0
        pkc = parse_json_tail(pkc_out)
        assert pkc["loop_hint"].startswith("[WRAP UP]") and pkc["loop_hint"] in pkc_err
    st_json = json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))
    assert not st_json.get("tail_parked_items")

    # Tail timeout park #1: points next directly to maint end and records item id (idempotent on retry).
    rc, n1_out, n1_err = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    n1 = parse_json_tail(n1_out)
    rc, pk1_out, pk1_err = run_both("maint", "park", n1["item"], "--class", "timeout",
                                    "--detail", "run budget nearly exhausted", "--state-dir", str(st), "--json")
    assert rc == 0
    pk1 = parse_json_tail(pk1_out)
    assert "maint end --run R-TB" in pk1["next"], pk1
    assert pk1["loop_hint"].startswith("[WRAP UP]") and "call maint end directly now" in pk1["loop_hint"]
    assert pk1["loop_hint"] in pk1_err
    # Retry same park idempotently: must NOT double-count into tail_parked_items!
    rc, pk1_dup_out, _ = run_both("maint", "park", n1["item"], "--class", "timeout",
                                  "--detail", "run budget nearly exhausted", "--state-dir", str(st), "--json")
    assert rc == 0
    st_json = json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))
    assert st_json.get("tail_parked_items") == [n1["item"]]

    # Intervening maint skip MUST NOT reset tail_parked_items (defeats 01a288d0 alternating skip+park loop).
    rc, n_skip_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    n_skip = parse_json_tail(n_skip_out)
    rc, sk_out, sk_err = run_both("maint", "skip", n_skip["item"], "--reason", "no_durable_knowledge",
                                  "--state-dir", str(st), "--json")
    assert rc == 0
    sk = parse_json_tail(sk_out)
    assert sk["loop_hint"].startswith("[WRAP UP]") and sk["loop_hint"] in sk_err
    st_json = json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))
    assert st_json.get("tail_parked_items") == [n1["item"]]

    # Tail context park #2 reaches TAIL_PARK_STOP_LIMIT (2): next `maint next` MUST exit 11 without claiming!
    rc, n2_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    n2 = parse_json_tail(n2_out)
    rc, pk2_out, _ = run_both("maint", "park", n2["item"], "--class", "context",
                              "--detail", "claimed near deadline", "--state-dir", str(st), "--json")
    assert rc == 0
    pk2 = parse_json_tail(pk2_out)
    assert "maint end --run R-TB" in pk2["next"], pk2
    taken_before_block = len(json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))["taken"])

    # Next claim hits deterministic exit 11 (BUDGET / stopped='deadline' / reason='tail_park_limit')!
    rc, stop_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == maint.BUDGET
    stop_j = parse_json_tail(stop_out)
    assert stop_j["stopped"] == "deadline" and stop_j["reason"] == "tail_park_limit", stop_j
    assert stop_j["tail_parked"] == [n1["item"], n2["item"]]
    assert "maint end --run R-TB" in stop_j["next"]
    taken_after_block = len(json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))["taken"])
    assert taken_after_block == taken_before_block

    # Calling maint next again in a broken bash loop STILL returns exit 11 and claims 0 items!
    rc2, stop_out2, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc2 == maint.BUDGET and parse_json_tail(stop_out2)["stopped"] == "deadline"
    tb_state = json.loads((maint.run_dir(st, "R-TB") / "run.json").read_text(encoding="utf-8"))
    assert len(tb_state["taken"]) == taken_before_block

    # Once real deadline actually elapses (past_deadline=True), maint next reports plain deadline (not tail_park_limit).
    clock["now"] = clock["now"] + timedelta(minutes=10)
    rc3, stop_out3, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    stop_j3 = parse_json_tail(stop_out3)
    assert rc3 == maint.BUDGET and stop_j3["stopped"] == "deadline" and "reason" not in stop_j3, stop_j3

    # maint end finishes cleanly with exit 0 and `(deadline)` in the deterministic report.
    rc_end, rep_out, _ = run_both("maint", "end", "--run", "R-TB", "--state-dir", str(st), "--format", "md")
    assert rc_end == 0 and "(deadline)" in rep_out, rep_out

    # --- 3. Committed propose resets tail_parked_items AND open batch preserves propose_first ---
    ids2 = [enqueue(loop, f"repo:tr#{i}", f"Tail reset {i}.\n") for i in range(1, 8)]
    clock["now"] = datetime(2026, 12, 21, 9, 0, 0, tzinfo=UTC)
    assert wiki_json(capsys, "maint", "begin", "--run", "R-TR", "--max-items", "150", "--deadline", "150m",
                     "--only", "inbox", "--state-dir", str(st), "--config", loop["config"])[0] == 0
    clock["now"] = clock["now"] + timedelta(minutes=144)  # 6m (360s <= 600s) left

    # Park 1 (timeout) -> streak = 1 -> next -> commit via propose -> streak resets to 0!
    rc, r1_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    r1 = parse_json_tail(r1_out)
    assert run_both("maint", "park", r1["item"], "--class", "timeout", "--detail", "skip giant",
                    "--state-dir", str(st), "--json")[0] == 0
    rc, r2_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    r2 = parse_json_tail(r2_out)
    ws_r = Path(r2["commands"][0].split()[3])
    probe_rel = "metrics/tail-reset-probe.md"
    assert wiki(capsys, "concept", "new", probe_rel, "--dir", str(ws_r), "--type", "Metric",
                "--title", "Tail reset probe", "--description", "Verifies propose resets tail park streak",
                "--tags", "metric", "--source-id", "tail-reset-1")[0] == 0
    with (ws_r / probe_rel).open("a", encoding="utf-8") as cf:
        cf.write("Claim.[^tail-reset-1]\n\n[^tail-reset-1]: src\n")
    # R1-P2-1: DIRTY (exit 12) in tail window MUST NOT suggest `maint next --batch`!
    rc_d, d_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc_d == maint.DIRTY and "maint next --batch" not in parse_json_tail(d_out)["error"]
    # validate in tail window emits [WRAP UP] (open_items=1) and omits batch_hint.
    rc_v, v_out, v_err = run_both("validate", "--dir", str(ws_r), "--item", r2["item"], "--json")
    assert rc_v == 0
    vj = parse_json_tail(v_out)
    assert vj["loop_hint"].startswith("[WRAP UP]") and "finish/propose or park" in vj["loop_hint"]
    assert vj["loop_hint"] in v_err and "batch_hint" not in vj
    # propose commit emits [WRAP UP] (open_items=0), omits 1-item batch_hint (R1-P2-1), AND resets tail_parked_items!
    rc_p, p_out, p_err = run_both("propose", "--dir", str(ws_r), "--item", r2["item"], "--state-dir", str(st), "--json")
    assert rc_p == 0
    pj = parse_json_tail(p_out)
    assert pj["loop_hint"].startswith("[WRAP UP]") and "call maint end directly now" in pj["loop_hint"]
    assert pj["loop_hint"] in p_err and "batch_hint" not in pj
    st_r = json.loads((maint.run_dir(st, "R-TR") / "run.json").read_text(encoding="utf-8"))
    assert not st_r.get("tail_parked_items")

    # Open batch [A, B, C, D]: skip D in tail -> R1-P2-2 next points to `propose --dir` (not `--batch`).
    rc, ba_out, _ = run_both("maint", "next", "--state-dir", str(st), "--json")
    assert rc == 0
    ba = parse_json_tail(ba_out)["item"]
    rc, bb_out, _ = run_both("maint", "next", "--batch", "--state-dir", str(st), "--json")
    assert rc == 0
    bb = parse_json_tail(bb_out)["item"]
    rc, bc_out, _ = run_both("maint", "next", "--batch", "--state-dir", str(st), "--json")
    assert rc == 0
    bc = parse_json_tail(bc_out)["item"]
    rc, bd_out, _ = run_both("maint", "next", "--batch", "--state-dir", str(st), "--json")
    assert rc == 0
    bd = parse_json_tail(bd_out)["item"]
    rc_skd, skd_out, _ = run_both("maint", "skip", bd, "--reason", "out_of_scope", "--state-dir", str(st), "--json")
    skd = parse_json_tail(skd_out)
    assert rc_skd == 0 and "propose --dir" in skd["next"] and "maint next --batch" not in skd["next"], skd
    assert f"--item {ba}" in skd["next"] and f"--item {bb}" in skd["next"] and f"--item {bc}" in skd["next"]
    # Park A (timeout) and B (timeout) -> C stays open -> next --batch returns propose_first!
    rc, pka_out, _ = run_both("maint", "park", ba, "--class", "timeout", "--detail", "drop A",
                              "--state-dir", str(st), "--json")
    assert rc == 0 and "propose --dir" in parse_json_tail(pka_out)["next"]
    rc, pkb_out, _ = run_both("maint", "park", bb, "--class", "timeout", "--detail", "drop B",
                              "--state-dir", str(st), "--json")
    assert rc == 0 and "propose --dir" in parse_json_tail(pkb_out)["next"]
    # Now tail_parked_items has [ba, bb] (len 2) and bc is still open!
    rc, bstop_out, _ = run_both("maint", "next", "--batch", "--state-dir", str(st), "--json")
    assert rc == maint.BUDGET
    bstop = parse_json_tail(bstop_out)
    assert bstop["stopped"] == "deadline" and bstop["reason"] == "tail_park_limit"
    assert bstop["propose_first"] is True and bstop["open_items"] == [bc]
    assert f"--item {bc}" in bstop["next"] and "maint end --run R-TR" in bstop["then"]

    # Skipping the last open item (bc) while tail_parked_items >= 2 and rem_s > 0 points next directly to maint end!
    rc_skc, skc_out, _ = run_both("maint", "skip", bc, "--reason", "out_of_scope", "--state-dir", str(st), "--json")
    assert rc_skc == 0 and "maint end --run R-TR" in parse_json_tail(skc_out)["next"]

    # Tight brief stderr fallback still mirrors [WRAP UP] when _fit_brief trims loop_hint.
    real_fit = maint._fit_brief
    monkeypatch.setattr(maint, "_fit_brief", lambda b: {k: v for k, v in real_fit(b).items() if k != "loop_hint"})
    # Clear tail_parked_items & stopped momentarily to verify next_item tight-brief stderr fallback in tail window.
    rf_r = maint.run_dir(st, "R-TR") / "run.json"
    sr = json.loads(rf_r.read_text(encoding="utf-8"))
    sr["stopped"] = None
    sr.pop("tail_parked_items", None)
    rf_r.write_text(json.dumps(sr), encoding="utf-8")
    rc, nt_out, nt_err = run_both("maint", "next", "--state-dir", str(st), "--json")
    monkeypatch.setattr(maint, "_fit_brief", real_fit)
    assert rc == 0
    nt = parse_json_tail(nt_out)
    assert "loop_hint" not in nt and "[WRAP UP]" in nt_err, (nt, nt_err)

    # Past deadline (rem_s <= 0): skip with empty open_items points next directly to maint end.
    clock["now"] = clock["now"] + timedelta(minutes=10)  # past deadline
    rc, sk_late_out, sk_late_err = run_both("maint", "skip", nt["item"], "--reason", "out_of_scope",
                                            "--state-dir", str(st), "--json")
    assert rc == 0
    sk_late = parse_json_tail(sk_late_out)
    assert "maint end --run R-TR" in sk_late["next"], sk_late
    assert sk_late["loop_hint"].startswith("[WRAP UP]") and sk_late["loop_hint"] in sk_late_err

    assert run_both("maint", "end", "--run", "R-TR", "--state-dir", str(st), "--format", "md")[0] == 0
    del ids, ids2, ws_cli


def test_maint_skip_refuses_time_deadline_and_deferral_excuses_with_park_guidance(loop, capsys, monkeypatch) -> None:
    """2026-12-22: WAIO-10040 (01a2979e) hit premature_end at ~20m left, then skipped 10 attention
    items with time/deadline excuses thinking 'They are back in the queue' (permanently parking 6).
    `maint skip` must refuse time/deadline/budget/deferral excuses with exit 2 (keeping the item
    in_progress, recording no fault, and pointing detail.next to `maint park --class timeout`),
    while allowing all legitimate evidence-based skips with 0 false positives."""
    from datetime import UTC, datetime, timedelta

    st = Path(loop["st"])
    start = datetime(2026, 12, 22, 8, 0, 0, tzinfo=UTC)
    clock = {"now": start}
    monkeypatch.setattr(maint, "_now", lambda: clock["now"])

    # Enqueue: 1 audit_unverified, 1 audit_held, 1 stale, and multiple normal repo/issue items for negative controls.
    def _enqueue_attn(path: str, reason: str, priority: int) -> str:
        notice = (
            f"# Attention: {path}\n\n"
            f"- concept: `{path}`\n"
            f"- content hash: `ch1:{'a' * 64}`\n"
            f"- reason: {reason}\n"
        ).encode()
        r = loop["gate"].client.post("/maint/items", params={"bundle": "kb-a"}, headers=loop["gate"].headers(), json={
            "items": [{
                "origin": {"kind": "attention", "path": path, "reason": reason, "base": "ch1:" + "a" * 64},
                "topic_key": f"attention:{path}",
                "priority": priority,
                "brief": f"{reason} notice for {path}",
                "files": [{"name": "notice.md", "content_b64": base64.b64encode(notice).decode(),
                           "origin": {"kind": "attention", "path": path, "reason": reason}}],
            }],
        })
        assert r.status_code == 200, r.text
        return r.json()["items"][0]["id"]

    unv_id = _enqueue_attn("risks/waio-8086-pix-reactivation.md", "audit_unverified", 99)
    held_id = _enqueue_attn("features/waio-8233-rsi-workbench.md", "audit_held", 98)
    stale_id = _enqueue_stale_attention(loop, "risks/waio-3265-paid-locked.md", priority=97)
    neg_ids = [enqueue(loop, f"issue:NEG-{i}", f"Negative control item {i}.\n") for i in range(1, 13)]

    code, _ = wiki_json(capsys, "maint", "begin", "--run", "R-SKIPGUARD", "--max-items", "50", "--deadline", "150m",
                        "--only", "inbox", "--state-dir", str(st), "--config", loop["config"])
    assert code == 0

    # Advance to 139m21s elapsed -> rem_s = 639s (10m39s, strictly > 600s guard margin).
    clock["now"] = start + timedelta(minutes=139, seconds=21)

    # 1. premature_end in 600 < rem_s < 660 shows exact 10m39s (not misleading ~10m) and warns against maint skip.
    code, prem = wiki_json(capsys, "maint", "end", "--run", "R-SKIPGUARD", "--state-dir", str(st))
    assert code == 2 and prem["detail"]["code"] == "premature_end", prem
    assert prem["detail"]["remaining_s"] == 639 and prem["detail"]["remaining_min"] == 10
    assert "10m39s" in prem["error"] and "~10m remaining" not in prem["error"], prem["error"]
    assert "maint skip" in prem["error"] and "maint park --class timeout" in prem["error"], prem["error"]

    # Claim audit_unverified item #1 and create a local edit to prove refusal leaves edits + item intact.
    code, c_unv = wiki_json(capsys, "maint", "next", "--state-dir", str(st))
    assert code == 0 and c_unv["item"] == unv_id, c_unv
    ws = Path(c_unv["commands"][0].split()[3])
    probe = ws / "metrics/skip-guard-intact.md"
    probe.write_text("# intact\n", encoding="utf-8")

    # 2. All 5 excuse families refused with exit 2, detail.code='skip_time_excuse', writer untouched, no active_fault.
    excuses = [
        ("en_no_time",
         "Not enough time left in this run to freeze the WAIO-8153 source and retitle safely; left for a later run."),
        ("en_no_time",
         "There wasn't enough time before the deadline to freeze and check them safely, "
         "so this is left for a later run."),
        ("en_no_time", "There was no time before the deadline to freeze and check new evidence."),
        ("en_no_time", "Running out of time to verify all 6 sources."),
        ("en_no_time", "Short on time in this run."),
        ("en_no_time", "Cannot verify all six sources in time."),
        ("en_no_time", "Out of time before the deadline."),
        ("en_no_time", 'Out of time to "freeze" the evidence.'),
        ("en_no_time", "Out of time to (re-)check all six files."),
        ("en_no_time", "Do not have enough time to freeze and verify sources."),
        ("en_no_time", "Didn't have enough time to check all files."),
        ("en_no_time", "We don't have enough time left."),
        ("en_no_time", "I ran out of time before checking the comments."),
        ("en_no_time", "Ran out of time to freeze and check sources."),
        ("en_no_time", "Ran out of time before the deadline."),
        ("en_no_time", "Checked WAIO-10040; ran out of time to verify all 11 comments."),
        ("en_no_time", "This maintenance run ran out of time."),
        ("en_no_time", 'Skipping: "not enough time"'),
        ("en_no_time", 'WAIO-10040: "not enough time"'),
        ("en_no_time",
         'Audit note says "WAIO-8086 Pix reactivation metrics lack primary source verification"; '
         'not enough time to verify "notice.md".'),
        ("en_no_time",
         "Audit note says 'WAIO-8086 doesn't have primary source verification across all six comments'; "
         "not enough time to verify 'notice.md'."),
        ("en_deadline_excuse", "Hit the deadline guard; no new evidence frozen."),
        ("en_deadline_excuse", "Hit the deadline; skipping remaining checks."),
        ("en_deadline_excuse", "Reached the deadline; no new evidence frozen."),
        ("en_deadline_excuse", "Blocked by the deadline; unable to verify."),
        ("en_deadline_excuse", "Hit `deadline guard`; no new evidence frozen."),
        ("en_deadline_excuse", "Blocked by `premature_end` while waiting for wrap-up."),
        ("en_deadline_excuse", "Blocked by ``premature_end`` while waiting for wrap-up."),
        ("en_deadline_excuse",
         "Checked `risks/ai-wiki-maintainer-premature-end-guard-v0-3-74-2026-12-17.md`; `deadline` near."),
        ("en_deadline_excuse",
         'Checked "WAIO-8233 RSI workbench rollout boundary lacks primary source citations"; '
         'hit the deadline guard on "WAIO-8233".'),
        ("en_deadline_excuse", "Not feasible before this run's deadline; a new version will re-queue it."),
        ("en_deadline_excuse", "Not feasible before the deadline."),
        ("en_deadline_excuse", "Blocked by premature_end while waiting for wrap-up."),
        ("en_run_budget_excuse", "Not resolvable within this item's budget near the run deadline."),
        ("en_run_budget_excuse", "Beyond this item's budget to freeze all 11 historical comments."),
        ("en_run_budget_excuse", "This run's budget is exhausted."),
        ("en_run_budget_excuse", "Item budget was tight."),
        ("en_defer_later_run", "Left for a later run."),
        ("en_defer_later_run", "This is deferred to the next run."),
        ("en_defer_later_run", "Postponing to the next run."),
        ("en_defer_later_run", "Deferring this item to the next run."),
        ("en_defer_later_run", "Deferred this page to the next run."),
        ("en_defer_later_run", "Left this unchanged for a later run."),
        ("en_defer_later_run", "Skipped: deferred to the next run."),
        ("en_defer_later_run", "Too complex — left for a later run."),
        ("en_no_time", '"Not enough time before the deadline"'),
        ("zh_time_deadline_defer", "时间不够，留给下一轮处理"),
        ("zh_time_deadline_defer", "临近截止时间，本轮来不及冻结和核对证据"),
        ("zh_time_deadline_defer", "撞截止门禁，下轮再处理"),
        ("zh_time_deadline_defer", "本轮时间预算不足"),
        ("zh_time_deadline_defer", "临近 Deadline，本条跳过"),
        ("zh_time_deadline_defer", "因 DEADLINE 压力跳过"),
        ("zh_time_deadline_defer", "因 `deadline` 压力跳过 WAIO-10040 核验。"),
        ("zh_time_deadline_defer", "因deadline压力跳过"),
        ("zh_time_deadline_defer",
         '查看"WAIO-8086 关于 Pix 复购召回指标缺少一手来源核验与口径说明的审计备注，'
         '需要完整冻结历史评论后再改写或收窄标题"，时间不够跳过"WAIO-8086"。'),
        ("zh_time_deadline_defer", '跳过："没时间"'),
        ("zh_time_deadline_defer", "没来得及冻结和核对证据"),
        ("zh_time_deadline_defer", "未能来得及核验引用来源"),
    ]
    for expected_rule, bad_note in excuses:
        code, err = wiki_json(capsys, "maint", "skip", unv_id, "--reason", "insufficient_evidence",
                              "--note", bad_note, "--state-dir", str(st))
        assert code == 2, (expected_rule, bad_note, code, err)
        det = err["detail"]
        assert det["code"] == "skip_time_excuse" and det["item"] == unv_id, det
        assert expected_rule in det["matched_rules"], (expected_rule, det)
        assert det["in_tail_window"] is False
        assert f"maint park {unv_id} --class timeout --detail 'deferred for next run'" in det["next"], det
        assert "then" not in det
        assert "permanently closes" in err["error"].lower()
        assert item(loop, unv_id)["status"] == "in_progress"
        assert probe.is_file()

    # duplicate_of:<active> with a time excuse is ALSO refused before hitting the writer.
    code, dup_err = wiki_json(capsys, "maint", "skip", unv_id,
                              "--reason", "duplicate_of:experiments/ai-study-deferred-login-ab.md",
                              "--note", "Hit the deadline guard; deferring check.", "--state-dir", str(st))
    assert code == 2 and dup_err["detail"]["code"] == "skip_time_excuse", dup_err
    assert item(loop, unv_id)["status"] == "in_progress"

    # Non-JSON TOON output surfaces `maint park` in help[1] (so even `2>&1 | tail -2` shows park, not `skip --help`).
    capsys.readouterr()
    try:
        rc_toon = cli.main(["maint", "skip", unv_id, "--reason", "insufficient_evidence",
                            "--note", "Hit the deadline guard; no new evidence frozen.", "--state-dir", str(st)])
    except SystemExit as exc:
        rc_toon = exc.code
    toon_out = capsys.readouterr().out
    assert rc_toon == 2
    assert f"maint park {unv_id} --class timeout" in "\n".join(toon_out.splitlines()[-3:]), toon_out
    assert "maint skip --help" not in toon_out

    # Exit-2 skip_time_excuse MUST NOT record active_fault or unlock premature_end.
    saved = json.loads((maint.run_dir(st, "R-SKIPGUARD") / "run.json").read_text(encoding="utf-8"))
    assert "active_fault" not in saved, saved
    code, prem2 = wiki_json(capsys, "maint", "end", "--run", "R-SKIPGUARD", "--state-dir", str(st))
    assert code == 2 and prem2["detail"]["code"] == "premature_end"

    # Parking unv_id with --class timeout succeeds cleanly and reverts the probe file itself.
    code, pk = wiki_json(capsys, "maint", "park", unv_id, "--class", "timeout",
                         "--detail", "deferred near deadline", "--state-dir", str(st))
    assert code == 0 and pk["status"] == "parked", pk
    assert not probe.exists() and "metrics/skip-guard-intact.md" in pk["reverted"], pk

    # 3. Stale attention item with time/budget excuse gets skip_time_excuse BEFORE stale-skip check.
    code, c_held = wiki_json(capsys, "maint", "next", "--state-dir", str(st))
    assert code == 0 and c_held["item"] == held_id
    # Enter <=10m tail window (rem_s = 300s): refusal includes in_tail_window=True and detail.then='maint end ...'
    clock["now"] = start + timedelta(minutes=145)
    assert "never maint skip for lack of time" in (maint._loop_hint_text(
        json.loads((maint.run_dir(st, "R-SKIPGUARD") / "run.json").read_text(encoding="utf-8")),
        open_count=1,
    ) or "").lower()
    code, tail_err = wiki_json(
        capsys, "maint", "skip", held_id, "--reason", "insufficient_evidence",
        "--note", "Retitling a held audit page needs full evidence; no time before the deadline.",
        "--state-dir", str(st),
    )
    assert code == 2 and tail_err["detail"]["code"] == "skip_time_excuse"
    assert tail_err["detail"]["in_tail_window"] is True
    assert f"maint park {held_id} --class timeout --detail 'deferred near deadline'" in tail_err["detail"]["next"]
    assert "maint end --run R-SKIPGUARD" in tail_err["detail"]["then"]
    assert item(loop, held_id)["status"] == "in_progress"

    # R1-5: In <=10m tail window with a multi-item batch [held_id, stale_id], skipping stale_id with a time
    # excuse routes detail.then to `propose --dir ... --item held_id` (not straight to `maint end`).
    code, c_stale = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", str(st))
    assert code == 0 and c_stale["item"] == stale_id
    code, batch_err = wiki_json(
        capsys, "maint", "skip", stale_id, "--reason", "insufficient_evidence",
        "--note", "Hit the deadline guard; no new evidence frozen.", "--state-dir", str(st),
    )
    assert code == 2 and batch_err["detail"]["code"] == "skip_time_excuse"
    assert batch_err["detail"]["in_tail_window"] is True
    assert f"propose --dir {ws} --item {held_id}" in batch_err["detail"]["then"], batch_err["detail"]
    assert f"maint park {stale_id} --class timeout" in batch_err["detail"]["next"]
    # Test stale time/budget excuses on stale_id, then skip stale_id cleanly and park held_id.
    for stale_excuse in (
        "stale_after passed; no newer evidence on hand within run budget",
        "Checked WAIO-3265 digest: not re-cited this run due to deadline",
        "Declared stale_after reached; no newer frozen evidence gathered this run (deadline near).",
    ):
        code, serr = wiki_json(capsys, "maint", "skip", stale_id, "--reason", "insufficient_evidence",
                               "--note", stale_excuse, "--state-dir", str(st))
        assert code == 2 and serr["detail"]["code"] == "skip_time_excuse", (stale_excuse, serr)
    assert wiki_json(capsys, "maint", "skip", stale_id, "--reason", "insufficient_evidence",
                     "--note", "Checked WAIO-3265 paid-but-locked digest (10-20..11-16) and WAIO-9003/1255: "
                               "later past_due remediation pages do not contradict this dated digest.",
                     "--state-dir", str(st))[0] == 0
    assert wiki_json(capsys, "maint", "park", held_id, "--class", "timeout",
                     "--detail", "tail wrap-up", "--state-dir", str(st))[0] == 0

    # 4. Negative controls (0 false positives across real production patterns, back in mid-run window).
    clock["now"] = start + timedelta(minutes=60)
    legit_cases = [
        ("no_durable_knowledge", "WAIO-2818 ops-scan: records.js 3s deadline timeout; transient infra event."),
        ("no_durable_knowledge", "WAIO-3049 daily model watch: tts-1 2026-12-15 deadline already in inventory."),
        ("out_of_scope", "ai-wiki CLI 0.3.34 audit deadline 120->150 min; wiki tooling outside product scope."),
        ("duplicate_of:experiments/ai-study-deferred-login-ab.md",
         "per-op deadline and 18.5 KB chunk budget already stated on target page."),
        ("insufficient_evidence",
         "Auditor names no wrong claim: it confirmed S8 and only ran out of time checking 29 sources; no defect."),
        ("insufficient_evidence",
         "auditor found no specific error, only that 19 sources could not all be checked in time; "
         "originals unavailable."),
        ("no_durable_knowledge",
         "Inbox triage of a one-line release-progress reply ('还没来得及'); no new request, ruling or durable fact."),
        ("no_durable_knowledge",
         "No final decision or completed state yet; next run picks up the outcome."),
        ("insufficient_evidence",
         "No frozen query output reachable in this run. Left unchanged for a later run with primary sources."),
        ("insufficient_evidence",
         "Needs a fresh read of current waio-next master; Left for a run that can freeze the current docs."),
        ("insufficient_evidence",
         "original readout issue not identified in sources; claim left for a later run."),
        ("insufficient_evidence", None),
    ]
    assert len(legit_cases) == len(neg_ids)
    remaining_neg = set(neg_ids)
    for reason, note in legit_cases:
        code, claimed = wiki_json(capsys, "maint", "next", "--state-dir", str(st))
        assert code == 0 and claimed["item"] in remaining_neg, claimed
        cid = claimed["item"]
        remaining_neg.remove(cid)
        args = ["maint", "skip", cid, "--reason", reason, "--state-dir", str(st)]
        if note is not None:
            args += ["--note", note]
        code, res = wiki_json(capsys, *args)
        assert code == 0, (reason, note, res)
    assert not remaining_neg

    clock["now"] = start + timedelta(minutes=145)
    assert wiki_json(capsys, "maint", "end", "--run", "R-SKIPGUARD", "--state-dir", str(st))[0] == 0


def test_skip_time_excuse_regex_boundaries_performance_and_rem_label(monkeypatch) -> None:
    """Unit coverage for R1-1..R1-6: Chinese positive polarity, O(N) newline non-backtracking,
    product/infra deadline & quoted-reply negative controls, empty/non-string notes, and
    _check_end_guard rem_label boundaries (601s, 659s vs 660s)."""
    import time
    from datetime import UTC, datetime, timedelta

    # Non-string / empty / whitespace notes never match.
    for empty_val in (None, "", "   ", "\n\t\n", 123, ["deadline"]):
        assert maint._skip_time_excuse_matches(empty_val) == []

    # R1-2 & R4-1: O(N) performance on long repeated-newline/backtick/quote inputs (no quadratic backtracking).
    for stress_input in (
        "\n" * 8000 + "x",
        "`" * 8000 + "x",
        "`" * 8000,
        "“" * 8000 + "x",
        "‘" * 8000 + "x",
        "「" * 8000 + "x",
        "『" * 8000 + "x",
        "“abc" * 5000,
    ):
        t0 = time.monotonic()
        assert maint._skip_time_excuse_matches(stress_input) == []
        assert (time.monotonic() - t0) < 0.1, (stress_input[:16], time.monotonic() - t0)

    # R1-1 & R1-4 negative controls (0 false positives).
    zero_fp_notes = [
        "已来得及更新到主页面，本条重复。",
        "发布前来得及完成了检查，无新持久知识。",
        "Context timeout triggered deadline exceeded in BigQuery worker; transient error.",
        "WAIO-3049 daily model watch: tts-1 deprecation before deadline 2026-12-15 already in inventory.",
        "Canvas assignment submitted past the deadline; support ticket.",
        "Exam prep promo banner shows countdown before the deadline; cosmetic copy only.",
        "由于活动截止日期已过，临时公告无持久知识。",
        "临近模型下线截止日期，已在清单记录。",
        "因服务触发超时时间限制导致临时报错，无持久知识。",
        '回复仅说"没时间"，无决策。',
        '回复"没时间"，无决策。',
        '回复仅说"没时间", 无决策.',
        "回复仅说'没时间'，无决策。",
        "回复仅说「没时间」，无决策。",
        "gRPC hit `deadline exceeded` on payment service; transient alert.",
        "Blocked by `deadline timeout` in staging; no durable knowledge.",
        "因 `DEADLINE_EXCEEDED` 导致 BigQuery 查询失败，瞬时故障。",
        "触发 `deadline exceeded` 报错，瞬时故障无持久知识。",
        "因 `deadline timeout` 导致构建失败，无持久知识。",
        "因 `deadline-exceeded` 导致 RPC 失败，瞬时故障。",
        "临近 deadline 2026-12-15 下线，已在清单记录。",
        "因 WithDeadline 变更仅涉及测试，无持久知识。",
        "因 `not_premature_end_flag` 变量重命名，无持久知识。",
        "Deferred to a later run that can freeze current sources.",
        "Left for a future run that can read the current docs.",
        "Auditor ran out of time to check all 29 sources; no defect named.",
        "We do have enough time; no durable knowledge in this commit.",
    ]
    for note in zero_fp_notes:
        assert maint._skip_time_excuse_matches(note) == [], note

    # R1-6: _check_end_guard rem_label precision across 601s / 659s / 660s boundaries.
    base_now = datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(maint, "_now", lambda: base_now)
    snapshot = {
        "leases": {"maintainer": {"active": True, "run": "R-REM"}},
        "items": {"ready": {"count": 5}},
        "quotas": {},
    }
    for rem_s, expected_label in ((601, "10m01s"), (659, "10m59s"), (660, "~11m")):
        st = {
            "collect": {},
            "max_items": 10,
            "taken": [],
            "deadline": maint._iso(base_now + timedelta(seconds=rem_s)),
            "open_items": [],
        }
        with pytest.raises(maint.MaintError) as exc_info:
            maint._check_end_guard(st, Path("/tmp/st"), "R-REM", "kb-a", snapshot, [])
        assert expected_label in str(exc_info.value), (rem_s, str(exc_info.value))
        assert exc_info.value.detail["remaining_s"] == rem_s
        assert exc_info.value.detail["remaining_min"] == rem_s // 60


def test_maint_next_batch_enforces_upper_cap_and_updates_batch_hints(loop, capsys) -> None:
    """2026-12-23: keep 3..6 batching throughput intact while enforcing BATCH_TARGET_MAX (6) and
    BATCH_MAX_FILES (16) in maint next --batch (exit 2 batch_full), and prompting title/description
    verification at 3..5 items and explicit full-batch stop at 6 items."""
    st = Path(loop["st"])
    ids = [enqueue(loop, f"repo:bcap#{i}", f"Batch cap item {i}.\n") for i in range(1, 9)]
    code, bg = wiki_json(capsys, "maint", "begin", "--run", "R-BCAP", "--max-items", "20", "--deadline", "150m",
                         "--only", "inbox", "--state-dir", str(st), "--config", loop["config"])
    assert code == 0, bg
    ws = Path(bg["workspace"])

    # Claim 1..6 items; verify batch_hint wording (direct + via _batch_hint_text when temp paths exceed BRIEF_BYTES).
    claimed: list[str] = []
    for idx in range(1, maint.BATCH_TARGET_MAX + 1):
        args = (["maint", "next", "--state-dir", str(st)]
                if idx == 1 else ["maint", "next", "--batch", "--state-dir", str(st)])
        code, res = wiki_json(capsys, *args)
        assert code == 0, (idx, res)
        claimed.append(res["item"])
        if idx == 1:
            # Dirty workspace once to verify edits stay intact through batch_full refusal.
            (ws / PROBE).parent.mkdir(parents=True, exist_ok=True)
            (ws / PROBE).write_text("<!-- batch-edit -->\n", encoding="utf-8")
        st_now = json.loads((maint.run_dir(st, "R-BCAP") / "run.json").read_text(encoding="utf-8"))
        hint_now = maint._batch_hint_text(st_now, st, open_count=idx, ready=res["ready"], phase="next")
        if maint.BATCH_TARGET_MIN <= idx < maint.BATCH_TARGET_MAX:
            assert hint_now and "propose now or run" in hint_now.lower()
            assert "title" in hint_now.lower() and "description" in hint_now.lower(), hint_now
        if idx == maint.BATCH_TARGET_MAX:
            assert hint_now and "batch full" in hint_now.lower() and "6/6" in hint_now, hint_now
            assert not any("--batch" in c for c in res["commands"]), res["commands"]

    # 7th --batch claim MUST be refused with exit 2 (batch_full), keeping edits & 7th item unclaimed, no active_fault.
    code7, err7 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", str(st))
    assert code7 == maint.USAGE, (code7, err7)
    detail7 = err7.get("detail") or {}
    assert detail7.get("code") == "batch_full", err7
    assert detail7.get("open_items") == claimed
    assert detail7.get("max_items") == maint.BATCH_TARGET_MAX
    assert "ai-wiki validate" in detail7.get("next", "") and "ai-wiki propose" in detail7.get("then", ""), detail7
    assert "<!-- batch-edit -->" in (ws / PROBE).read_text(encoding="utf-8")
    run_state = json.loads((maint.run_dir(st, "R-BCAP") / "run.json").read_text(encoding="utf-8"))
    assert "active_fault" not in run_state and len(run_state["taken"]) == maint.BATCH_TARGET_MAX

    # Dirty `maint next` (without --batch) at 6 open items returns DIRTY without suggesting --batch.
    code_dirty, dirty_res = wiki_json(capsys, "maint", "next", "--state-dir", str(st))
    assert code_dirty == maint.DIRTY and "maint next --batch" not in dirty_res.get("error", ""), dirty_res

    # Skipping 1 of the 6 open items drops open count to 5 -> --batch works again for item #7.
    code_sk, _ = wiki_json(
        capsys, "maint", "skip", claimed[-1], "--reason", "no_durable_knowledge", "--state-dir", str(st),
    )
    assert code_sk == 0
    code_ok, res7 = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", str(st))
    assert code_ok == 0 and res7["batch"]["size"] == maint.BATCH_TARGET_MAX, res7

    # Budget exhaustion at 6 open items still returns BUDGET (11) with propose_first=True (not batch_full).
    run_file = maint.run_dir(st, "R-BCAP") / "run.json"
    st_mod = json.loads(run_file.read_text(encoding="utf-8"))
    st_mod["max_items"] = len(st_mod["taken"])
    run_file.write_text(json.dumps(st_mod, indent=1), encoding="utf-8")
    code_bud, bud_res = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", str(st))
    assert code_bud == maint.BUDGET and bud_res.get("propose_first") is True, (code_bud, bud_res)

    # Restore budget and test BATCH_MAX_FILES (16 changed files with <6 open items) triggers batch_full too.
    st_mod["max_items"] = 20
    run_file.write_text(json.dumps(st_mod, indent=1), encoding="utf-8")
    for extra_id in list(res7["batch"]["open"])[2:]:
        rc_sk = wiki_json(
            capsys, "maint", "skip", extra_id, "--reason", "no_durable_knowledge", "--state-dir", str(st),
        )[0]
        assert rc_sk == 0
    (ws / "features").mkdir(exist_ok=True)
    for n in range(maint.BATCH_MAX_FILES):
        (ws / "features" / f"bulk-{n:02d}.md").write_text(f"# file {n}\n", encoding="utf-8")
    code_f, err_f = wiki_json(capsys, "maint", "next", "--batch", "--state-dir", str(st))
    assert code_f == maint.USAGE and (err_f.get("detail") or {}).get("code") == "batch_full", (code_f, err_f)
    assert (err_f.get("detail") or {}).get("changed_files", 0) >= maint.BATCH_MAX_FILES
    assert len(json.loads(run_file.read_text(encoding="utf-8"))["taken"]) == maint.BATCH_TARGET_MAX + 1
    assert set(ids) - set(json.loads(run_file.read_text(encoding="utf-8"))["taken"])
