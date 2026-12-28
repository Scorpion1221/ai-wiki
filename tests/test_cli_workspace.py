"""CLI curation verbs against the writer gate (design §3, acceptance §13 W7).

``doctor --role``, ``workspace pull/status/diff``, ``concept new``, ``validate`` and
``propose``: the CLI runs in-process and reaches the real service app through
``Gate.connect``, so each verb meets the gate's actual answers.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from gate_fixture import CURATOR, EVIDENCE, EVIDENCE_ID, METRIC, TOKENS, Gate, cite, cited, wait_for

from aiwiki.cli import doctor, workspace
from aiwiki.cli import main as cli
from aiwiki.service import maint_state as M
from aiwiki.service import worker

VIEWS = "metrics/view-references-exposure-proxy-2026-09.md"
PROBE = "metrics/probe-funnel.md"
SKILLS = Path(__file__).resolve().parents[1] / "skills"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    gate = Gate(tmp_path, monkeypatch)
    gate.calls = gate.connect()
    monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
    monkeypatch.setattr(workspace, "POLL_S", 0.02)
    yield gate
    gate.close()


@pytest.fixture
def operator(gate) -> None:
    """Connect as the owner's curate-only token: only a human proposes an uploaded packet."""
    gate.calls = gate.connect("operator")


@pytest.fixture
def ws(gate, tmp_path, capsys) -> Path:
    """A freshly pulled workspace of kb-a, with the changeset's evidence file beside it."""
    (tmp_path / "status.md").write_bytes(EVIDENCE)
    assert wiki(capsys, "workspace", "pull", "--dir", tmp_path / "ws")[0] == 0
    return tmp_path / "ws"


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


def upload(ws: Path) -> list:
    return ["--dir", ws, "--upload", ws.parent / "status.md", "--source-id", EVIDENCE_ID]


def state(ws: Path) -> dict:
    return json.loads((ws / ".ai-wiki" / "workspace.json").read_text(encoding="utf-8"))


def new_concept(capsys, ws: Path) -> None:
    """``concept new`` for PROBE, and a cited body."""
    code, out = wiki(capsys, "concept", "new", PROBE, "--dir", ws, "--type", "Metric", "--title", "Probe funnel",
                     "--description", "A probe: of the funnel", "--tags", "metric,funnel", "--source-id", EVIDENCE_ID)
    assert code == 0, out
    with (ws / PROBE).open("a", encoding="utf-8") as concept:
        concept.write(f"The funnel moved.[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: status file\n")


# --- doctor ------------------------------------------------------------------------------------


def test_doctor_passes_a_curator_with_exactly_its_scopes(gate, capsys, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: f"/usr/bin/{tool}")

    code, report = wiki_json(capsys, "doctor", "--role", "curator", "--state-dir", tmp_path / "st",
                             "--skills-dir", SKILLS)

    assert code == 0, report
    checks = {row["check"]: row for row in report["checks"]}
    assert {"api", "scopes", "okf_version", "state_dir", "disk", "tool:multica",
            "skill:okf-knowledge-curator"} <= set(checks)
    assert "skill:ai-wiki" not in checks  # the reader's skill describes the legacy ingest and audit flow
    assert checks["skill:ai-wiki-curating-maintainer"]["detail"] == \
        f"sha256 {doctor.skill_digest(SKILLS / 'ai-wiki-curating-maintainer')}"


def test_doctor_fails_closed(gate, capsys, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: None if tool == "multica" else f"/usr/bin/{tool}")
    st = tmp_path / "st"

    def failed(*args) -> set[str]:
        code, report = wiki_json(capsys, "doctor", *args, "--state-dir", st)
        assert code == 4 and report["ok"] is False
        return {row["check"] for row in report["checks"] if not row["ok"]}

    assert failed("--role", "auditor") == {"scopes"}  # the curator's token is not an auditor's
    assert failed("--role", "curator") == {"tool:multica"}
    monkeypatch.setenv("AIWIKI_TOKEN", TOKENS["actorless"])  # curate scopes, but nothing to stamp
    assert failed("--role", "curator") == {"actor", "tool:multica"}
    monkeypatch.setenv("AIWIKI_TOKEN", TOKENS["owner"])
    assert failed("--role", "curator") >= {"scopes"}  # extra scopes fail too: no agent loop runs as admin
    monkeypatch.setenv("AIWIKI_TOKEN", TOKENS["operator"])  # the owner's curate-only token (design §7)
    assert failed("--role", "curator") == {"tool:multica"}  # passes but for this test's missing multica
    monkeypatch.setenv("AIWIKI_TOKEN", "aiw_x_unknown")
    assert failed("--role", "member") == {"whoami", "okf_version"}
    monkeypatch.delenv("AIWIKI_TOKEN")
    monkeypatch.setattr(gate.appmod, "CLIENT_MIN", "9.0.0")
    monkeypatch.setattr(doctor, "MIN_FREE_BYTES", 1 << 62)
    assert failed("--role", "auditor") == {"api", "scopes", "disk"}
    assert failed("--role", "member", "--skills-dir", tmp_path) == {"api", "disk", "scopes", "skill:ai-wiki"}
    toon_code, toon = wiki(capsys, "doctor", "--role", "member", "--state-dir", st)
    assert toon_code == 4 and "ok: false" in toon
    monkeypatch.setattr(cli, "CONFIG", tmp_path / "unconfigured.json")  # a fresh host: no endpoint, no token
    assert failed("--role", "member") == {"config", "disk"}


def test_doctor_fails_a_run_on_a_whoami_the_read_mirror_answered(gate, capsys, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    monkeypatch.setattr(gate.appmod, "CURATE_ON", False)  # the mirror: AIWIKI_CURATE=off

    code, report = wiki_json(capsys, "doctor", "--role", "curator", "--state-dir", tmp_path / "st")

    assert code == 4 and [row["check"] for row in report["checks"] if not row["ok"]] == ["writer"]
    monkeypatch.setenv("AIWIKI_TOKEN", TOKENS["member"])  # a member only ingests: /ingest is routed apart
    assert wiki_json(capsys, "doctor", "--role", "member", "--state-dir", tmp_path / "st")[0] == 0


def test_doctor_fails_a_bundle_the_health_answerer_does_not_serve(gate, capsys, tmp_path, monkeypatch) -> None:
    """The writer answers /whoami, but the tunnel leaves /health on a mirror without the bundle."""
    monkeypatch.setattr(doctor.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    shutil.rmtree(gate.root / "kb-b")  # the curator may use kb-b; nothing serves it now

    code, report = wiki_json(capsys, "-b", "kb-b", "doctor", "--role", "curator", "--state-dir", tmp_path / "st")

    failed = [row for row in report["checks"] if not row["ok"]]
    assert code == 4 and [row["check"] for row in failed] == ["okf_version"]
    assert "404: no such bundle 'kb-b'" in failed[0]["detail"]
    assert failed[0]["detail"].endswith("the read mirror must serve this bundle")


# --- the HTTP client ---------------------------------------------------------------------------


def test_http_returns_every_status_and_raises_only_on_the_network(tmp_path, monkeypatch) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/truncated":  # the connection drops mid-body, as a restarting proxy's
                self.send_response(200)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"{\"id\": ")
                self.close_connection = True
                return
            status = 304 if self.headers.get("If-None-Match") else 503
            self.send_response(status)
            self.send_header("X-AIWiki-Revision", "abc")
            self.send_header("Content-Length", "0")
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        config = tmp_path / "config.json"
        config.write_text(json.dumps({"endpoint": f"http://127.0.0.1:{server.server_port}", "token": "t"}))
        monkeypatch.setattr(cli, "CONFIG", config)
        monkeypatch.setenv("AIWIKI_RETRY_S", "0")  # a GET's retries are test_cli_resilience's
        try:
            unmodified = cli._http("GET", "/workspace", headers={"If-None-Match": '"abc"'})
            busy = cli._http("GET", "/workspace", bundle="kb")
            with pytest.raises(OSError, match="IncompleteRead"):
                cli._http("GET", "/truncated")
        finally:
            server.shutdown()
    assert (unmodified[0], unmodified[1]["x-aiwiki-revision"]) == (304, "abc")
    assert busy[0] == 503
    config.write_text(json.dumps({"endpoint": "http://127.0.0.1:9", "token": "t"}))
    with pytest.raises(OSError):
        cli._http("GET", "/whoami", timeout=2)


# --- workspace pull / status / diff ---------------------------------------------------------


def test_pull_writes_the_published_tree_and_a_second_pull_is_a_304(gate, ws, capsys) -> None:
    saved = state(ws)
    assert (saved["bundle"], saved["base_revision"], saved["actor"]) == ("kb-a", gate.head(), CURATOR)
    assert (ws / METRIC).read_bytes() == (gate.writer / METRIC).read_bytes()
    assert saved["hashes"][METRIC] == hashlib.sha256((ws / METRIC).read_bytes()).hexdigest()
    assert any((ws / "sources").iterdir()) and not (ws / "viz.html").exists()
    assert (ws / ".ai-wiki" / "base" / METRIC).read_bytes() == (ws / METRIC).read_bytes()

    code, again = wiki_json(capsys, "workspace", "pull", "--dir", ws)

    assert code == 0 and again["up_to_date"] is True and again["updated"] == []
    assert gate.calls[-1][1:3] == ("/workspace", 304)
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1]["changes"] == []
    # Never over a directory that is not a workspace, nor a workspace of another bundle.
    assert wiki(capsys, "workspace", "pull", "--dir", ws / "metrics")[0] == 2
    assert wiki(capsys, "-b", "kb-b", "workspace", "pull", "--dir", ws)[0] == 2


def test_pull_keeps_local_edits_and_sets_aside_the_ones_the_server_changed(gate, ws, capsys) -> None:
    mine = cited(gate.read(METRIC), "My own claim.")
    (ws / METRIC).write_text(mine, encoding="utf-8")
    (ws / VIEWS).write_text(gate.read(VIEWS) + "\nLocal note.\n", encoding="utf-8")
    committed = gate.post(gate.request()).json()  # another writer changes METRIC first
    assert committed["status"] == "done"

    code, pulled = wiki_json(capsys, "workspace", "pull", "--dir", ws)

    assert code == 7 and pulled["conflicts"] == [METRIC] and pulled["kept"] == [VIEWS]
    assert pulled["base_revision"] == committed["commit"] == state(ws)["base_revision"]
    assert (ws / METRIC).read_bytes() == (gate.writer / METRIC).read_bytes()
    assert (ws / f"{METRIC}.mine").read_text(encoding="utf-8") == mine
    assert (ws / VIEWS).read_text(encoding="utf-8").endswith("\nLocal note.\n")
    assert (ws / committed["source_snapshot"]).is_file()  # the committed packet arrived too
    status = wiki_json(capsys, "workspace", "status", "--dir", ws)[1]
    assert status["changes"] == [{"path": VIEWS, "change": "modified"}] and status["conflicts"] == [METRIC]


def test_a_first_pull_that_fails_can_be_pulled_again(gate, tmp_path, capsys, monkeypatch) -> None:
    connected, ws = cli._http, tmp_path / "ws"

    def whoami_down(method, route, **kwargs):
        if route == "/whoami":
            raise urllib.error.URLError("connection reset")
        return connected(method, route, **kwargs)

    monkeypatch.setattr(cli, "_http", whoami_down)
    assert wiki(capsys, "workspace", "pull", "--dir", ws)[0] == 1
    assert not ws.exists()  # the actor is asked before anything is written
    monkeypatch.setattr(cli, "_http", connected)
    # A first pull cut short once it had started writing (a full disk, a kill) is pulled into afresh.
    (ws / ".ai-wiki" / "incoming").mkdir(parents=True)
    (ws / METRIC).parent.mkdir(parents=True)
    (ws / METRIC).write_text("half a file", encoding="utf-8")

    assert wiki(capsys, "workspace", "pull", "--dir", ws)[0] == 0
    assert (ws / METRIC).read_bytes() == (gate.writer / METRIC).read_bytes()
    assert state(ws)["actor"] == CURATOR and not (ws / ".ai-wiki" / "incoming").exists()


def _published(gate) -> dict[str, bytes]:
    """The writer's tree as a pull writes it: the files ``GET /workspace`` serves."""
    status, _headers, body = workspace.cli._http("GET", "/workspace", bundle="kb-a")
    assert status == 200
    import io
    import tarfile

    with tarfile.open(fileobj=io.BytesIO(body)) as tree:
        return {member.name: tree.extractfile(member).read() for member in tree if member.isfile()}


def test_two_pulls_of_one_workspace_never_drop_its_files(gate, ws, capsys, monkeypatch) -> None:
    # 2026-11-20: a `review submit` the agent re-issued while the first still ran; both pulled, one
    # emptied `incoming/` under the other, which deleted the workspace files its half tree lacked.
    assert gate.post(gate.request()).json()["status"] == "done"  # both pulls download the new revision
    extract, extracted, second_in, first_done = workspace._extract, *(threading.Event() for _ in range(3))

    def interleaved(archive, target):
        if threading.current_thread().name == "first":
            extract(archive, target)
            extracted.set()
            second_in.wait(1)  # the second pull empties incoming/ meanwhile, unless it waits its turn
        else:
            second_in.set()
            first_done.wait(1)
            extract(archive, target)

    monkeypatch.setattr(workspace, "_extract", interleaved)
    failures: list[BaseException] = []

    def pull() -> None:
        try:
            workspace.pull(ws, "kb-a")
        except BaseException as exc:  # noqa: BLE001 - reported below
            failures.append(exc)

    first = threading.Thread(target=pull, name="first")
    first.start()
    assert extracted.wait(10)
    second = threading.Thread(target=pull, name="second")
    second.start()
    first.join(10)
    first_done.set()
    second.join(10)

    assert failures == [] and not second_in.is_set()  # the second pull waited for the first: then a 304
    published = _published(gate)
    assert {rel: (ws / rel).read_bytes() for rel in published if (ws / rel).is_file()} == published
    assert state(ws)["hashes"] == workspace._hashes(ws / ".ai-wiki" / "base")
    assert state(ws)["base_revision"] == gate.head()


def test_validate_waits_for_a_pull_replacing_the_base(gate, ws, capsys, monkeypatch) -> None:
    # 2026-11-20: a propose the agent's tool moved to the background committed and pulled; the next
    # validate copied .ai-wiki/base while that pull had removed it, and failed on a missing file.
    # Force a full-archive pull so .ai-wiki/base is swapped via rmtree+replace (delta pulls update in place).
    monkeypatch.setattr(gate.appmod, "_DELTA_MAX_PATHS", 0)
    assert gate.post(gate.request(gate.put(VIEWS, cite(gate.read(VIEWS))))).json()["status"] == "done"
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    rmtree, removed, validated = workspace.shutil.rmtree, threading.Event(), threading.Event()

    def slow_swap(path, *args, **kwargs):
        rmtree(path, *args, **kwargs)
        if threading.current_thread().name == "pull" and Path(path).name == "base":
            removed.set()
            validated.wait(1)  # validate runs now, unless it waits for the pull

    monkeypatch.setattr(workspace.shutil, "rmtree", slow_swap)
    puller = threading.Thread(target=workspace.pull, args=(ws, "kb-a"), name="pull")
    puller.start()
    assert removed.wait(10)
    try:
        code, verdict = wiki_json(capsys, "validate", *upload(ws))
    finally:
        validated.set()
        puller.join(10)

    assert code == 0 and verdict["status"] == "would_apply", verdict
    assert state(ws)["base_revision"] == gate.head()


def test_a_pull_while_propose_waits_for_the_writer_keeps_the_commit_out_of_conflicts(
        gate, operator, ws, capsys, tmp_path, monkeypatch) -> None:
    # A propose the agent's tool moved to the background, and the agent's next pull: that pull's
    # workspace.json must not drop the discard the commit records, or the commit comes back as .mine.
    assert gate.post(gate.request(gate.put(VIEWS, cite(gate.read(VIEWS))))).json()["status"] == "done"
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    extract, write, submit = workspace._extract, workspace._write, workspace.submit
    pulling, discarded = threading.Event(), threading.Event()

    def held(archive, target):
        if threading.current_thread().name == "pull":
            pulling.set()
            discarded.wait(1)  # the propose records discard now, unless it waits for this pull
        extract(archive, target)

    def noted(path, data):
        write(path, data)
        if path.name == "workspace.json" and b'"discard"' in data:
            discarded.set()

    puller = threading.Thread(target=workspace.pull, args=(ws, "kb-a"), name="pull")

    def submit_beside_a_pull(*args, **kwargs):
        puller.start()
        assert pulling.wait(10)
        return submit(*args, **kwargs)

    monkeypatch.setattr(workspace, "_extract", held)
    monkeypatch.setattr(workspace, "_write", noted)
    monkeypatch.setattr(workspace, "submit", submit_beside_a_pull)
    try:
        code, receipt = wiki_json(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")
    finally:
        puller.join(10)

    assert code == 0 and receipt["workspace"]["conflicts"] == [], receipt
    assert not (ws / f"{METRIC}.mine").exists()
    assert (ws / METRIC).read_bytes() == (gate.writer / METRIC).read_bytes()
    assert state(ws)["base_revision"] == gate.head() and "discard" not in state(ws)


def test_a_pull_that_cannot_take_the_lock_changes_nothing_and_says_so(gate, ws, capsys, monkeypatch) -> None:
    import fcntl
    import os

    assert gate.post(gate.request()).json()["status"] == "done"
    before, sent = state(ws), len(gate.calls)
    monkeypatch.setattr(workspace, "LOCK_WAIT_S", 0.2)
    held = os.open(ws / ".ai-wiki" / "lock", os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)  # another ai-wiki command on this workspace
    try:
        code, out = wiki(capsys, "workspace", "pull", "--dir", ws)
        assert code == 8 and ".ai-wiki/lock" in out and "stayed held" in out
        assert state(ws) == before and gate.calls[sent:] == []  # nothing asked of the writer either
        code, out = wiki(capsys, "validate", *upload(ws))
        assert code == 8 and "stayed held" in out
    finally:
        os.close(held)  # as when that command's process dies: the kernel drops its lock

    code, pulled = wiki_json(capsys, "workspace", "pull", "--dir", ws)
    assert code == 0 and pulled["base_revision"] == gate.head() != before["base_revision"]


def test_pull_downloads_the_tree_again_when_its_base_is_damaged(gate, ws, capsys) -> None:
    mine = cited(gate.read(METRIC), "My own claim.")
    (ws / METRIC).write_text(mine, encoding="utf-8")
    shutil.rmtree(ws / ".ai-wiki" / "base")  # say, to keep rg from matching everything twice

    code, pulled = wiki_json(capsys, "workspace", "pull", "--dir", ws)

    assert code == 0 and pulled["kept"] == [METRIC] and pulled["conflicts"] == []
    assert [call[2] for call in gate.calls if call[1] == "/workspace"][-1] == 200  # not a 304
    assert (ws / ".ai-wiki" / "base" / VIEWS).read_bytes() == (ws / VIEWS).read_bytes() == (
        gate.writer / VIEWS).read_bytes()
    assert (ws / METRIC).read_text(encoding="utf-8") == mine
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1]["changes"] == [
        {"path": METRIC, "change": "modified"}]


def test_diff_shows_local_edits_and_the_stamped_bytes(gate, ws, capsys) -> None:
    assert wiki(capsys, "workspace", "diff", "--dir", ws) == (0, "")
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")

    code, plain = wiki(capsys, "workspace", "diff", "--dir", ws)
    stamped_code, stamped = wiki(capsys, "workspace", "diff", "--stamped", *upload(ws))

    assert code == 0 and plain.startswith(f"--- a/{METRIC}\n+++ b/{METRIC}\n")
    assert f"+- {{id: {EVIDENCE_ID}, resource: evidence:packet}}" in plain
    assert stamped_code == 0 and f"by: {CURATOR}" in stamped and "resource: /sources/" in stamped
    assert "evidence:packet" not in stamped


# --- concept new -------------------------------------------------------------------------------


def test_concept_new_writes_a_skeleton_without_service_keys(gate, ws, capsys) -> None:
    new_concept(capsys, ws)

    text = (ws / PROBE).read_text(encoding="utf-8")
    assert text.startswith("---\ntype: Metric\ntitle: Probe funnel\ndescription: 'A probe: of the funnel'\n")
    assert f"- id: {EVIDENCE_ID}\n  resource: evidence:packet\n---\n# Summary\n" in text
    assert not {"status:", "generated:", "verified:"} & {line.split(" ")[0] for line in text.splitlines()}
    code, verdict = wiki_json(capsys, "validate", *upload(ws))
    assert code == 0 and verdict["status"] == "would_apply", verdict
    for refused in (PROBE, "SCHEMA.md", "sources/x.md", "metrics/notes.txt"):
        code, out = wiki(capsys, "concept", "new", refused, "--dir", ws, "--type", "Metric", "--title", "X",
                         "--description", "D", "--tags", "a", "--source-id", EVIDENCE_ID)
        assert code == 2, (refused, out)


# --- validate ----------------------------------------------------------------------------------


def test_validate_answers_in_the_gates_422_format(gate, ws, capsys) -> None:
    (ws / VIEWS).write_text(gate.read(VIEWS) + "\nAn uncited claim.\n", encoding="utf-8")
    broken = gate.read(METRIC).replace("title: Redacted title", "title: Redacted: title")
    (ws / METRIC).write_text(broken, encoding="utf-8")

    code, verdict = wiki_json(capsys, "validate", *upload(ws))

    assert code == 6 and (verdict["status"], verdict["http_status"]) == ("rejected", 422)
    assert verdict["failure"]["class"] == "model_output" and "files" not in verdict
    by_path = {error["path"]: error for error in verdict["errors"]}
    assert by_path[VIEWS]["code"] == "uncited_change" and by_path[VIEWS]["hint"]
    assert (by_path[METRIC]["code"], by_path[METRIC]["line"]) == ("yaml_parse", 3)
    # Without evidence options a placeholder packet stands in, named by the id the edits cite.
    (ws / VIEWS).write_bytes((ws / ".ai-wiki" / "base" / VIEWS).read_bytes())
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    assert wiki_json(capsys, "validate", "--dir", ws)[1]["status"] == "would_apply"
    toon_code, toon = wiki(capsys, "validate", "--dir", ws)
    assert toon_code == 0 and 'status: "would_apply"' in toon


def test_an_evidence_file_the_item_does_not_hold_intact_is_refused(gate, ws, capsys, monkeypatch) -> None:
    item_id = gate.item(run="WAIO-1")
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    cache = ws / ".ai-wiki" / "items" / item_id / "S1-status.md"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"tampered")  # a damaged cache is fetched again
    assert wiki(capsys, "validate", "--dir", ws, "--item", item_id)[0] == 0
    assert cache.read_bytes() == EVIDENCE
    connected = cli._http
    monkeypatch.setattr(cli, "_http", lambda method, route, **kw: (200, {}, b"other bytes")
                        if "/files/" in route else connected(method, route, **kw))
    cache.write_bytes(b"tampered")
    code, out = wiki(capsys, "validate", "--dir", ws, "--item", item_id)
    assert code == 1 and "could not be fetched intact" in out


def test_an_actorless_token_is_refused_locally_as_the_writer_refuses_it(gate, tmp_path, capsys) -> None:
    calls = gate.connect(token="actorless")  # member:legacy-eb17 holds curate but stamps nothing
    (tmp_path / "status.md").write_bytes(EVIDENCE)
    ws = tmp_path / "ws"
    assert wiki(capsys, "workspace", "pull", "--dir", ws)[0] == 0
    assert state(ws)["actor"] is None
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")

    for verb in (("validate",), ("workspace", "diff", "--stamped"), ("propose", "--state-dir", tmp_path / "st"),
                 ("propose", "--dry-run", "--state-dir", tmp_path / "st")):
        code, out = wiki(capsys, *verb, *upload(ws))
        assert code == 4 and "no actor" in out, (verb, out)
    assert [call[2] for call in calls if call[1] == "/changesets"] == [403]  # only the dry-run asked


def test_a_concept_that_is_not_utf8_is_refused_not_rewritten(gate, ws, capsys, tmp_path) -> None:
    (ws / METRIC).write_bytes(cited(gate.read(METRIC), "Cafe moved.").encode().replace(b"Cafe", b"Caf\xe9"))

    code, out = wiki(capsys, "validate", *upload(ws))
    proposed, _out = wiki(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")

    assert code == 6 and f"{METRIC} is not UTF-8" in out
    assert proposed == 6 and not [call for call in gate.calls if call[1] == "/changesets"]


# --- propose -----------------------------------------------------------------------------------


def test_propose_commits_and_refreshes_the_workspace(gate, operator, ws, capsys, tmp_path) -> None:
    new_concept(capsys, ws)
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")

    code, receipt = wiki_json(capsys, "propose", *upload(ws), "--run", "WAIO-612", "--state-dir", tmp_path / "st")

    assert code == 0, receipt
    assert (receipt["status"], receipt["run"], receipt["commit"]) == ("done", "WAIO-612", gate.remote_head())
    assert receipt["concept_files"] == [METRIC, PROBE]
    assert receipt["workspace"]["base_revision"] == receipt["commit"] == state(ws)["base_revision"]
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1] | {"base_revision": None} == {
        "bundle": "kb-a", "base_revision": None, "changes": [], "conflicts": []}
    assert (ws / PROBE).read_bytes() == (gate.writer / PROBE).read_bytes()  # the stamped, committed bytes
    assert "status: draft" in (ws / PROBE).read_text(encoding="utf-8")


def test_propose_sends_nothing_the_local_gate_rejects(gate, ws, capsys, tmp_path) -> None:
    (ws / VIEWS).write_text(gate.read(VIEWS) + "\nAn uncited claim.\n", encoding="utf-8")
    head = gate.head()

    code, verdict = wiki_json(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")

    assert code == 6 and verdict["errors"][0]["code"] == "uncited_change"
    assert not [call for call in gate.calls if call[1] == "/changesets"]
    gate.assert_untouched(head)
    assert gate.jobs() == []


def test_propose_dry_run_asks_the_writer_and_writes_nothing(gate, operator, ws, capsys, tmp_path) -> None:
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    head = gate.head()

    code, verdict = wiki_json(capsys, "propose", *upload(ws), "--dry-run", "--state-dir", tmp_path / "st")
    (ws / VIEWS).write_text(gate.read(VIEWS) + "\nAn uncited claim.\n", encoding="utf-8")
    refused, rejection = wiki_json(capsys, "propose", *upload(ws), "--dry-run", "--state-dir", tmp_path / "st")

    assert code == 0 and (verdict["dry_run"], verdict["status"], verdict["published_revision"]) == (
        True, "would_apply", head)
    assert refused == 6 and rejection["dry_run"] is True  # the writer's verdict, not the local one
    assert {error["code"] for error in rejection["errors"]} == {"uncited_change"}
    gate.assert_untouched(head)
    assert gate.jobs() == [] and not (tmp_path / "st").exists()


def test_propose_an_item_closes_it_with_its_frozen_evidence(gate, ws, capsys, tmp_path) -> None:
    item_id = gate.item(run="WAIO-612")
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")

    assert wiki(capsys, "validate", "--dir", ws, "--item", item_id)[0] == 0
    # As the design's prompt calls it (§4.10): no --run, so the run that claimed the item proposes.
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", item_id, "--state-dir", tmp_path / "st")

    assert code == 0, receipt
    assert receipt["run"] == "WAIO-612"
    assert receipt["closed_items"] == [item_id] and receipt["work_items"] == [item_id]
    assert receipt["evidence"]["id"] == EVIDENCE_ID  # the id the concept cites
    assert M.get_item(gate.writer, item_id)["status"] == "curated"
    assert (ws / ".ai-wiki" / "items" / item_id / "S1-status.md").read_bytes() == EVIDENCE
    assert (gate.writer / receipt["source_snapshot"]).read_bytes() == EVIDENCE


def test_propose_follows_a_202_to_its_receipt(gate, operator, ws, capsys, tmp_path) -> None:
    gate.app(AIWIKI_CHANGESET_WAIT_S="0.1")
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    release = threading.Event()

    def codex_pass() -> None:
        with worker.serialized_mutation():
            release.wait(10)

    holder = threading.Thread(target=codex_pass)
    holder.start()
    wait_for(worker.is_mutating)
    threading.Timer(0.5, release.set).start()
    try:
        code, receipt = wiki_json(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")
    finally:
        release.set()
        holder.join()

    assert code == 0, receipt
    assert receipt["status"] == "done" and receipt["commit"] == gate.remote_head()
    assert ("POST", "/changesets", 202) in [call[:3] for call in gate.calls]
    assert [call[:3] for call in gate.calls if call[1].startswith("/jobs/")][-1][2] == 200


def test_propose_resends_the_same_bytes_parks_and_reverts_the_item_when_no_answer_comes(
        gate, ws, capsys, tmp_path) -> None:
    item_id = gate.item(run="WAIO-1")
    edit = cited(gate.read(METRIC))
    (ws / METRIC).write_text(edit, encoding="utf-8")
    (ws / f"{METRIC}.mine").write_text("the item's earlier version\n", encoding="utf-8")
    connected = cli._http
    # A reset, the writer's transient receipt, then what Cloudflare answers while the writer restarts.
    outage = [None, (503, b'{"id": "j1", "status": "failed", "failure": {"class": "transient"}}'),
              (502, b"<html>502 Bad Gateway</html>"), (524, b"<html>A timeout occurred</html>")]

    def flaky(method, route, **kwargs):
        if route == "/changesets" and outage:
            answer = outage.pop(0)
            if answer is None:
                raise urllib.error.URLError("connection reset")
            gate.calls.append((method, route, answer[0], kwargs.get("data")))
            return answer[0], {}, answer[1]
        return connected(method, route, **kwargs)

    gate.monkeypatch.setattr(cli, "_http", flaky)
    args = ("propose", "--dir", ws, "--item", item_id, "--run", "WAIO-1", "--state-dir", tmp_path / "st")

    code, result = wiki_json(capsys, *args)

    assert code == 8 and result["park"] == {"parked": True} and result["reverted"] == [METRIC]
    assert M.get_item(gate.writer, item_id)["status"] == "parked"
    sent = [call[3] for call in gate.calls if call[1] == "/changesets"]
    assert len(sent) == 3 and len(set(sent)) == 1  # the same bytes each time; the reset never reached it
    assert not (tmp_path / "st").exists()  # nothing is kept on disk for a resend
    # The parked item's edits are gone from the workspace, so the next item starts clean.
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1]["changes"] == []
    assert workspace.conflicts(ws) == [] and (ws / METRIC).read_text(encoding="utf-8") == gate.read(METRIC)

    (ws / METRIC).write_text(edit, encoding="utf-8")  # the item comes back; the same edit again
    outage.append((500, b"Internal Server Error"))  # no receipt: the job may exist, so resend
    code, receipt = wiki_json(capsys, *args)

    assert code == 0, receipt
    assert receipt["closed_items"] == [item_id] and receipt["commit"] == gate.remote_head()
    assert {call[3] for call in gate.calls if call[1] == "/changesets"} == {sent[0]}


def test_only_an_answer_that_settles_the_changeset_is_final() -> None:
    assert workspace._final(422, {"status": "rejected"}) and workspace._final(409, {})
    assert workspace._final(500, {"id": "j1", "status": "failed", "failure": {"class": "internal"}})
    assert not any(workspace._final(status, {"detail": "<html>Bad Gateway</html>"})
                   for status in (500, 502, 503, 504, 520, 521, 522, 523, 524))


def test_propose_reports_a_conflict_and_leaves_the_workspace_alone(gate, operator, ws, capsys, tmp_path) -> None:
    mine = cited(gate.read(METRIC), "My own claim.")
    (ws / METRIC).write_text(mine, encoding="utf-8")
    assert gate.post(gate.request()).status_code == 201  # the server's METRIC moves on

    code, rejection = wiki_json(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")

    assert code == 7 and rejection["errors"][0]["code"] == "conflict"
    assert (ws / METRIC).read_text(encoding="utf-8") == mine



def test_a_retitle_is_proposed_with_allow_retype(gate, ws, capsys, tmp_path) -> None:
    # The gate's identity_locked hint names allow.retype; the maintainer's verbs can send it.
    item_id = gate.item(run="WAIO-1")
    (ws / METRIC).write_text(cited(gate.read(METRIC)).replace("title: Redacted title", "title: Renamed funnel", 1),
                             encoding="utf-8")
    allow = ["--allow-retype", f"{METRIC}:the funnel was renamed upstream"]

    locked, verdict = wiki_json(capsys, "validate", "--dir", ws, "--item", item_id)
    allowed = wiki_json(capsys, "validate", "--dir", ws, "--item", item_id, *allow)[0]
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", item_id, *allow, "--state-dir", tmp_path / "st")

    assert locked == 6 and [error["code"] for error in verdict["errors"]] == ["identity_locked"]
    assert "allow.retype" in verdict["errors"][0]["hint"]
    assert allowed == 0 and code == 0, receipt
    sent = json.loads([call[3] for call in gate.calls if call[1] == "/changesets"][-1])
    assert sent["allow"] == {"retype": [{"path": METRIC, "reason": "the funnel was renamed upstream"}]}
    assert "title: Renamed funnel" in gate.read(METRIC)

def test_propose_needs_evidence_and_something_to_propose(gate, ws, capsys, tmp_path) -> None:
    assert wiki(capsys, "propose", "--dir", ws)[0] == 2  # --item or --upload
    assert wiki(capsys, "propose", "--dir", ws, "--upload", ws.parent / "status.md")[0] == 2  # --source-id
    assert wiki(capsys, "propose", *upload(ws), "--state-dir", tmp_path / "st")[0] == 2  # nothing changed


def test_a_later_run_proposes_the_same_edit_with_its_own_request(gate, ws, capsys, tmp_path) -> None:
    item_id = gate.item(run="WAIO-1")
    edit = cited(gate.read(METRIC))
    (ws / METRIC).write_text(edit, encoding="utf-8")
    connected, down = cli._http, {"on": True}

    def unreachable(method, route, **kwargs):
        if route == "/changesets" and down["on"]:
            raise urllib.error.URLError("connection refused")
        return connected(method, route, **kwargs)

    gate.monkeypatch.setattr(cli, "_http", unreachable)
    args = ("propose", "--dir", ws, "--item", item_id, "--state-dir", tmp_path / "st")
    assert wiki_json(capsys, *args)[0] == 8 and gate.jobs() == []
    # The run ends; the next run takes the lease and is handed the same item again.
    assert gate.client.delete("/maint/lease/maintainer", params={"bundle": "kb-a"},
                              headers=gate.headers(run="WAIO-1")).status_code == 200
    headers = gate.headers(run="WAIO-2")
    assert gate.client.post("/maint/lease/maintainer", params={"bundle": "kb-a"}, headers=headers).status_code == 200
    assert gate.client.post("/maint/items/next", params={"bundle": "kb-a"}, headers=headers).json()["item"]["id"] \
        == item_id
    down["on"] = False
    (ws / METRIC).write_text(edit, encoding="utf-8")

    code, receipt = wiki_json(capsys, *args)

    assert code == 0, receipt  # its own request, not the WAIO-1 bytes the first attempt sent
    assert receipt["run"] == "WAIO-2" and receipt["closed_items"] == [item_id]


def test_propose_answers_0_once_committed_and_the_next_pull_takes_the_commit(gate, ws, capsys, tmp_path) -> None:
    item_id = gate.item(run="WAIO-1")
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    (ws / VIEWS).write_text(cite(gate.read(VIEWS)), encoding="utf-8")
    connected = cli._http

    def reset_after_commit(method, route, **kwargs):
        if route == "/workspace" and any(call[1] == "/changesets" for call in gate.calls):
            raise urllib.error.URLError("connection reset")
        return connected(method, route, **kwargs)

    gate.monkeypatch.setattr(cli, "_http", reset_after_commit)
    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--item", item_id, "--state-dir", tmp_path / "st")

    assert code == 0 and receipt["closed_items"] == [item_id], receipt
    assert "connection reset" in receipt["workspace"]["error"] and sorted(state(ws)["discard"]) == [METRIC, VIEWS]
    later = cite(gate.read(VIEWS), claim="A later claim.")  # edited after the commit: kept, not discarded
    (ws / VIEWS).write_text(later, encoding="utf-8")
    gate.monkeypatch.setattr(cli, "_http", connected)
    code, pulled = wiki_json(capsys, "workspace", "pull", "--dir", ws)
    assert code == 7 and pulled["conflicts"] == [VIEWS] and METRIC in pulled["updated"]
    assert (ws / METRIC).read_bytes() == (gate.writer / METRIC).read_bytes() and "discard" not in state(ws)
    assert (ws / f"{VIEWS}.mine").read_text(encoding="utf-8") == later
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1]["changes"] == []


def test_a_committed_resolution_clears_its_mine(gate, operator, ws, capsys, tmp_path) -> None:
    (ws / METRIC).write_text(cited(gate.read(METRIC), "My own claim."), encoding="utf-8")
    assert gate.post(gate.request()).status_code == 201  # the server's METRIC moves on
    assert wiki(capsys, "workspace", "pull", "--dir", ws)[0] == 7 and workspace.conflicts(ws) == [METRIC]
    # The agent re-applies its intent on the server's version (design §4.6).
    (ws / METRIC).write_text(cite((ws / METRIC).read_text(encoding="utf-8"), "funnel-status-2", "My own claim."),
                             encoding="utf-8")

    code, receipt = wiki_json(capsys, "propose", "--dir", ws, "--upload", ws.parent / "status.md",
                              "--source-id", "funnel-status-2", "--state-dir", tmp_path / "st")

    assert code == 0 and receipt["status"] == "done", receipt
    assert not (ws / f"{METRIC}.mine").exists()
    assert wiki_json(capsys, "workspace", "status", "--dir", ws)[1]["conflicts"] == []


def test_propose_stops_following_a_job_it_may_no_longer_see(gate, ws, capsys, tmp_path) -> None:
    (ws / METRIC).write_text(cited(gate.read(METRIC)), encoding="utf-8")
    connected, polls, answer = cli._http, [], {}

    def queued(method, route, **kwargs):
        if route == "/changesets":
            return 202, {}, b'{"id": "abc123", "status": "queued"}'
        if route.startswith("/jobs/"):
            polls.append(route)
            return answer["status"], {}, b'{"detail": "refused"}'
        return connected(method, route, **kwargs)

    gate.monkeypatch.setattr(cli, "_http", queued)
    for status, exit_code in ((401, 4), (403, 4), (404, 1)):  # a revoked token (§8.5), a lost job
        answer["status"], polls[:] = status, []
        code, result = wiki_json(capsys, "propose", *upload(ws), "--wait", "5", "--state-dir", tmp_path / "st")
        assert (code, result["detail"], polls) == (exit_code, "refused", ["/jobs/abc123"])


@pytest.mark.parametrize("reason", ["the experiment stopped on 2026-11-10", "S1-status.md: it stopped on 2026-11-10",
                                    "sources/s1-status.md:12 says it stopped", "WAIO-1933: stopped"])
def test_retire_keeps_a_reason_that_opens_with_a_file_or_an_issue(reason) -> None:
    assert cli._retirement(f"experiments/a.md:{reason}") == ("experiments/a.md", reason)


def test_retire_refuses_the_deprecate_syntax(capsys) -> None:
    """--retire a.md:b/c.md:merged would retire a.md with the reason "b/c.md:merged" and drop its successor."""
    code, out = wiki(capsys, "validate", "--retire", "experiments/a.md:metrics/b.md:merged into it")
    assert code == 2 and 'kind: "usage"' in out and "opens with the concept path metrics/b.md" in out


def test_concept_new_echoes_evergreen_stale_after_hint_only_for_evergreen_types(gate, ws, capsys) -> None:
    hint = "evergreen 180d default: omit stale_after unless genuinely short-lived"
    for idx, concept_type in enumerate(("Decision", "Contract", "Data Source", "Hub")):
        rel = f"decisions/eg-{idx}.md"
        code, out = wiki(
            capsys, "concept", "new", rel, "--dir", ws, "--type", concept_type,
            "--title", f"Evergreen {idx}", "--description", "Durable policy", "--tags", "policy",
            "--source-id", EVIDENCE_ID,
        )
        assert code == 0, out
        assert f'stale_after_hint: "{hint}"' in out, (concept_type, out)

    code, out = wiki(
        capsys, "concept", "new", "features/non-eg.md", "--dir", ws, "--type", "Feature",
        "--title", "Regular feature", "--description", "Standard feature", "--tags", "feature",
        "--source-id", EVIDENCE_ID,
    )
    assert code == 0, out
    assert "stale_after_hint" not in out


def test_validate_and_propose_surface_evergreen_short_stale_warning_without_blocking(
    gate, operator, ws, capsys, tmp_path, monkeypatch,
) -> None:
    from datetime import UTC, datetime, timedelta

    from aiwiki.cli import maint

    short_date = (datetime.now(UTC).date() + timedelta(days=90)).isoformat()
    rel = "decisions/short-stale-cli.md"
    (ws / "decisions").mkdir(exist_ok=True)
    (ws / rel).write_text(
        f"---\ntype: Decision\ntitle: Short stale CLI decision\ndescription: CLI warning test\n"
        f"tags: [decision]\nstale_after: {short_date}\n"
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n---\n# Summary\n\n"
        f"Durable policy.[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: status file\n",
        encoding="utf-8",
    )

    # Distinct stdout/stderr streams (piped/redirected): mirrors warning to stderr without corrupting JSON stdout.
    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)
    capsys.readouterr()
    code = cli.main(["validate", *map(str, upload(ws)), "--json"])
    cap = capsys.readouterr()
    assert code == 0
    verdict = json.loads(cap.out)
    assert verdict["status"] == "would_apply"
    assert [(w["code"], w["path"]) for w in verdict["warnings"]] == [("evergreen_short_stale_after", rel)]
    assert f"[WARNING evergreen_short_stale_after] {rel}:" in cap.err

    # Same stream (--json 2>&1 or unpiped TOON): never mirrors to stderr so JSON stays valid and TOON isn't duplicated.
    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: True)
    capsys.readouterr()
    code_json = cli.main(["validate", *map(str, upload(ws)), "--json"])
    cap_json = capsys.readouterr()
    assert code_json == 0 and json.loads(cap_json.out)["status"] == "would_apply"
    assert cap_json.err == ""

    capsys.readouterr()
    code_toon = cli.main(["validate", *map(str, upload(ws))])
    cap_toon = capsys.readouterr()
    assert code_toon == 0
    assert 'status: "would_apply"' in cap_toon.out
    assert "warnings[1]{code,path,message}:" in cap_toon.out
    assert f'"evergreen_short_stale_after","{rel}"' in cap_toon.out
    assert cap_toon.err == ""

    # Propose also commits cleanly (exit 0) and preserves/surfaces the warning on the writer receipt + distinct stderr.
    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)
    capsys.readouterr()
    prop_code = cli.main(["propose", *map(str, upload(ws)), "--state-dir", str(tmp_path / "st"), "--json"])
    prop_cap = capsys.readouterr()
    assert prop_code == 0
    raw_out = prop_cap.out
    receipt = json.loads(raw_out[raw_out.rfind("\n{\n") + 1:] if not raw_out.startswith("{") else raw_out)
    assert receipt["status"] == "done"
    assert [(w["code"], w["path"]) for w in receipt["warnings"]] == [("evergreen_short_stale_after", rel)]
    assert f"[WARNING evergreen_short_stale_after] {rel}:" in prop_cap.err


def _seed_item_with_files(gate, topic: str, *, origin: dict, files: list[dict], run: str = "WAIO-99") -> str:
    queued = gate.client.post("/maint/items", params={"bundle": "kb-a"}, headers=gate.headers(), json={"items": [{
        "origin": origin, "topic_key": topic, "priority": 70, "brief": topic, "files": files,
    }]})
    assert queued.status_code == 200, queued.text
    lease = gate.client.post("/maint/lease/maintainer", params={"bundle": "kb-a"}, headers=gate.headers(run=run))
    assert lease.status_code == 200, lease.text
    claimed = gate.client.post(
        "/maint/items/next", params={"bundle": "kb-a", "more": "true"}, headers=gate.headers(run=run),
    )
    assert claimed.status_code == 200 and claimed.json().get("item"), claimed.text
    return claimed.json()["item"]["id"]


def test_validate_and_concept_new_surface_title_evidence_boundary_warning(
    gate, operator, ws, capsys, monkeypatch,
) -> None:
    """2026-12-23: writer-protected title assertions accounted for 47.3% of unverified refusals
    (15/16 in the latest auditor run). CLI validate & concept new emit non-blocking warnings."""
    import base64

    from aiwiki.cli import maint
    from aiwiki.cli import workspace as ws_cli

    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)

    # 1. concept new: warns on bare deploy assertion or unattributed WAIO ticket title,
    #    stays silent when attributed, framed, or non-assertion.
    for idx, title in enumerate((
        "指标看板口径变更（WAIO-2001，2026-12-22 上线）",
        "连接池超时修复（2026-12-22 已上生产）",
        "移动端新用户次日转化：日均 42 笔（WAIO-2002，2026-12-22）",
        "未登录弹窗：已上线",
        "未付费用户已推全",
        "未合并但已上生产",
        "待办列表已上线",
        "数据看板已上线：用户评论功能",
        "数据任务已上线",
        "数据工单已部署",
    )):
        code, out = wiki(
            capsys, "concept", "new", f"features/warn-title-{idx}.md", "--dir", ws, "--type", "Feature",
            "--title", title, "--description", "据 WAIO 报告：说明边界", "--tags", "ops",
            "--source-id", EVIDENCE_ID,
        )
        assert code == 0, out
        assert "title_warning:" in out, (title, out)

    for idx, title in enumerate((
        "据 WAIO-2001 agent 自报：指标看板口径变更（2026-12-22 上线）",
        "据 WAIO-2001 评论：支付开关已上线",
        "根据 WAIO-2001 评论：支付开关已上线",
        "据 WAIO-2001 实测：线上可见",
        "据 WAIO-2001 工单：已部署",
        "页面文案与多语言译文上线前审核关卡（review-gate）",
        "支付模块上线计划",
        "新结算页上线方案",
        "Production rollout plan",
        "旧落地页清理：等合并上线（WAIO-2003，2026-12-22）",
        "生产部署清单镜像与开关变更（2026-12-21）",
        "结账页优化读数方案（WAIO-2004，2026-12-17）",
        "Feature rollout plan not yet deployed",
        "Feature rollout plan not-yet-deployed",
        "Feature not deployed to prod",
        "Feature not rolled out",
        "Feature not live in prod",
        "Pre-rollout telemetry guard",
    )):
        code, out = wiki(
            capsys, "concept", "new", f"features/clean-title-{idx}.md", "--dir", ws, "--type", "Feature",
            "--title", title, "--description", "据来源说明边界", "--tags", "ops",
            "--source-id", EVIDENCE_ID,
        )
        assert code == 0, out
        assert "title_warning" not in out, (title, out)

    # Reset workspace cleanly before validate checks.
    for p in list((ws / "features").glob("*-title-*.md")):
        p.unlink()

    # 2. validate on NEW concept from issue-origin item: unattributed title without framing warns (non-blocking exit 0).
    item_id = _seed_item_with_files(
        gate, "issue:WAIO-2002",
        origin={"kind": "issue", "identifier": "WAIO-2002"},
        files=[{"name": "S1-waio-2002.md", "content_b64": base64.b64encode(b"Daily orders 42\n").decode(),
                "origin": {"kind": "issue", "identifier": "WAIO-2002"}}],
    )
    rel_new = "metrics/mobile-orders-test.md"
    (ws / "metrics").mkdir(exist_ok=True)
    (ws / rel_new).write_text(
        f"---\ntype: Metric\ntitle: 移动端新用户次日转化：日均 42 笔\n"
        f"description: 据 WAIO-2002 数分自报：日均 42 笔\ntags: [metrics]\nstale_after: 2027-01-20\n"
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n---\n# Summary\n\n"
        f"据 WAIO-2002 数分自报：日均 42 笔。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-2002\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap = capsys.readouterr()
    assert code == 0, cap.out
    verdict = json.loads(cap.out)
    assert verdict["status"] == "would_apply"
    warn_codes = [(w["code"], w["path"]) for w in verdict["warnings"]]
    assert ("title_evidence_boundary", rel_new) in warn_codes, verdict["warnings"]
    assert f"[WARNING title_evidence_boundary] {rel_new}:" in cap.err

    # Same-stream suppresses stderr mirror so JSON stays valid.
    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: True)
    capsys.readouterr()
    code_same = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_same = capsys.readouterr()
    assert code_same == 0 and cap_same.err == "" and json.loads(cap_same.out)["status"] == "would_apply"
    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)

    # 3. Existing UPD with UNCHANGED bare-deploy title: warns and mentions --allow-retype.
    (ws / rel_new).unlink()
    base_rel = "features/existing-deploy-title.md"
    (ws / "features").mkdir(exist_ok=True)
    base_text = (
        "---\ntype: Feature\ntitle: 支付恢复开关生产开关开启（WAIO-2005，2026-12-19 上线）\n"
        "description: 据 WAIO-2005 自报：2026-12-19 开启开关。\ntags: [payments]\nstatus: stable\n"
        "generated:\n  by: process:ai-wiki-maintainer\n  at: 2026-12-19T10:00:00Z\n"
        "sources:\n  - id: old-src\n    resource: /sources/old.md.source\n---\n# Summary\n\n"
        "初始记录。[^old-src]\n\n[^old-src]: old\n"
    )
    # Seed into bundle via base + hashes so validate sees it as an existing concept update.
    (ws / base_rel).write_text(base_text, encoding="utf-8")
    (ws / ws_cli.META / "base" / base_rel).parent.mkdir(parents=True, exist_ok=True)
    (ws / ws_cli.META / "base" / base_rel).write_text(base_text, encoding="utf-8")
    ws_state = ws_cli.load(ws)
    ws_state["hashes"][base_rel] = ws_cli._sha(base_text.encode("utf-8"))
    (ws / ws_cli.META / "workspace.json").write_text(json.dumps(ws_state, indent=1), encoding="utf-8")
    (ws / ws_cli.META / "base" / "sources" / "old.md.source").parent.mkdir(parents=True, exist_ok=True)
    (ws / ws_cli.META / "base" / "sources" / "old.md.source").write_text("old evidence\n", encoding="utf-8")

    # Edit body + sync description without fixing the overstated existing title.
    updated_text = base_text.replace(
        "description: 据 WAIO-2005 自报：2026-12-19 开启开关。",
        "description: 据 WAIO-2005 自报：2026-12-19 开启开关，12-22 补查无双扣。",
    ).replace(
        "sources:\n",
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n",
        1,
    ) + f"\n12-22 补查记录。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-2005\n"
    (ws / base_rel).write_text(updated_text, encoding="utf-8")

    capsys.readouterr()
    code_upd = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_upd = capsys.readouterr()
    assert code_upd == 0, cap_upd.out
    verdict_upd = json.loads(cap_upd.out)
    t_warns = [w for w in verdict_upd["warnings"] if w["code"] == "title_evidence_boundary"]
    assert len(t_warns) == 1 and t_warns[0]["path"] == base_rel, verdict_upd["warnings"]
    assert "--allow-retype" in t_warns[0]["message"], t_warns[0]["message"]
    assert f"[WARNING title_evidence_boundary] {base_rel}:" in cap_upd.err

    # Retitling with attribution silences the warning cleanly.
    fixed_text = updated_text.replace(
        "title: 支付恢复开关生产开关开启（WAIO-2005，2026-12-19 上线）",
        "title: 据 WAIO-2005 回报：支付恢复开关生产开关开启（2026-12-19）",
    )
    (ws / base_rel).write_text(fixed_text, encoding="utf-8")
    capsys.readouterr()
    code_fix = cli.main([
        "validate", "--dir", str(ws), "--item", item_id,
        "--allow-retype", f"{base_rel}:add report attribution to title", "--json",
    ])
    cap_fix = capsys.readouterr()
    assert code_fix == 0, cap_fix.out
    assert not [w for w in json.loads(cap_fix.out)["warnings"] if w["code"] == "title_evidence_boundary"]
    assert "[WARNING title_evidence_boundary]" not in cap_fix.err

    # Unchanged existing UPD title citing WAIO- without a bare deploy assertion stays silent (no issue_unattr spam).
    neutral_rel = "features/existing-neutral-waio.md"
    neutral_base = base_text.replace(
        "title: 支付恢复开关生产开关开启（WAIO-2005，2026-12-19 上线）",
        "title: 支付恢复重试机制与 WAIO-2005 观察窗口",
    )
    (ws / neutral_rel).write_text(neutral_base, encoding="utf-8")
    (ws / ws_cli.META / "base" / neutral_rel).write_text(neutral_base, encoding="utf-8")
    ws_state2 = ws_cli.load(ws)
    ws_state2["hashes"][neutral_rel] = ws_cli._sha(neutral_base.encode("utf-8"))
    (ws / ws_cli.META / "workspace.json").write_text(json.dumps(ws_state2, indent=1), encoding="utf-8")
    (ws / base_rel).write_text(base_text, encoding="utf-8")  # revert previous file
    neutral_upd = neutral_base.replace(
        "sources:\n",
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n",
        1,
    ) + f"\n补充日志说明。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-2005\n"
    (ws / neutral_rel).write_text(neutral_upd, encoding="utf-8")
    capsys.readouterr()
    code_neu = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_neu = capsys.readouterr()
    assert code_neu == 0, cap_neu.out
    assert not [w for w in json.loads(cap_neu.out)["warnings"] if w["code"] == "title_evidence_boundary"]

    # 4. Retitling an existing concept into an unattributed issue title triggers the new/retitled branch.
    retitle_bad = neutral_upd.replace(
        "title: 支付恢复重试机制与 WAIO-2005 观察窗口",
        "title: 支付恢复重试指标：日均 42 笔（WAIO-2005）",
    )
    (ws / neutral_rel).write_text(retitle_bad, encoding="utf-8")
    capsys.readouterr()
    code_ret = cli.main([
        "validate", "--dir", str(ws), "--item", item_id,
        "--allow-retype", f"{neutral_rel}:retitle test", "--json",
    ])
    cap_ret = capsys.readouterr()
    assert code_ret == 0, cap_ret.out
    ret_warns = [w for w in json.loads(cap_ret.out)["warnings"] if w["code"] == "title_evidence_boundary"]
    assert len(ret_warns) == 1 and "new/retitled issue-backed title" in ret_warns[0]["message"], ret_warns

    # 5. Rejected validation (missing --allow-retype on retitle) suppresses CLI self-check warnings.
    capsys.readouterr()
    code_rej = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_rej = capsys.readouterr()
    assert code_rej == 6, cap_rej.out
    rej_verdict = json.loads(cap_rej.out)
    assert rej_verdict["status"] == "rejected"
    assert not [w for w in (rej_verdict.get("warnings") or ()) if w["code"] == "title_evidence_boundary"]
    assert "[WARNING title_evidence_boundary]" not in cap_rej.err

    # 6. Deprecating a concept with an overstated title suppresses CLI self-check warnings.
    (ws / neutral_rel).write_text(neutral_base, encoding="utf-8")
    capsys.readouterr()
    code_dep = cli.main([
        "validate", "--dir", str(ws), "--item", item_id,
        "--deprecate", f"{base_rel}:{neutral_rel}:superseded by neutral page", "--json",
    ])
    cap_dep = capsys.readouterr()
    assert code_dep == 0, cap_dep.out
    assert not [w for w in json.loads(cap_dep.out)["warnings"] if w["code"] == "title_evidence_boundary"]

    # 7. Coexistence with evergreen_short_stale_after: both warnings appear in JSON and distinct stderr.
    from datetime import UTC, datetime, timedelta

    short_stale = (datetime.now(UTC).date() + timedelta(days=90)).isoformat()
    coexist_rel = "decisions/coexist-warnings.md"
    (ws / "decisions").mkdir(exist_ok=True)
    (ws / coexist_rel).write_text(
        f"---\ntype: Decision\ntitle: 结账开关（2026-12-22 已上线）\n"
        f"description: 据 WAIO-2002 记录\ntags: [decision]\nstale_after: {short_stale}\n"
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n---\n# Summary\n\n"
        f"记录边界。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-2002\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code_co = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_co = capsys.readouterr()
    assert code_co == 0, cap_co.out
    co_codes = {(w["code"], w["path"]) for w in json.loads(cap_co.out)["warnings"]}
    assert ("evergreen_short_stale_after", coexist_rel) in co_codes
    assert ("title_evidence_boundary", coexist_rel) in co_codes
    assert f"[WARNING evergreen_short_stale_after] {coexist_rel}:" in cap_co.err
    assert f"[WARNING title_evidence_boundary] {coexist_rel}:" in cap_co.err


def test_validate_surfaces_stale_description_check_with_year_rollover_and_origin_filters(
    gate, ws, capsys, monkeypatch,
) -> None:
    """2026-12-23: unsynced description on external UPDs accounted for 27.4% of unverified refusals.
    Verify date-rollover safety, footnote date stripping, pending->advancing trigger, and bundle-only suppression."""
    import base64
    from datetime import date

    from aiwiki.cli import maint
    from aiwiki.cli import workspace as ws_cli

    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)

    def seed_existing(rel: str, text: str) -> None:
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(text, encoding="utf-8")
        (ws / ws_cli.META / "base" / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / ws_cli.META / "base" / rel).write_text(text, encoding="utf-8")
        st = ws_cli.load(ws)
        st["hashes"][rel] = ws_cli._sha(text.encode("utf-8"))
        (ws / ws_cli.META / "workspace.json").write_text(json.dumps(st, indent=1), encoding="utf-8")

    # Reuse a real frozen bundle source from the workspace so the writer's bundle-source hash check accepts it.
    frozen_src = sorted((ws / ws_cli.META / "base" / "sources").glob("*.md.source"))[0]
    frozen_rel = f"sources/{frozen_src.name}"
    frozen_bytes = frozen_src.read_bytes()

    rel = "features/desc-sync-check.md"
    base_text = (
        "---\ntype: Feature\ntitle: 据 WAIO-2006 记录：工单模板方案（2026-12-19）\n"
        "description: 据 WAIO-2006 记录（截至 2026-12-19）：模板方案在开发中，待终审。\n"
        "tags: [cs]\nstatus: stable\n"
        "generated:\n  by: process:ai-wiki-maintainer\n  at: 2026-12-19T08:00:00Z\n"
        f"sources:\n  - id: orig-src\n    resource: /{frozen_rel}\n---\n# Summary\n\n"
        "12-19 初版方案。[^orig-src]\n\n[^orig-src]: orig\n"
    )
    seed_existing(rel, base_text)

    ext_item = _seed_item_with_files(
        gate, "issue:WAIO-2006",
        origin={"kind": "issue", "identifier": "WAIO-2006"},
        files=[{"name": "S1-waio-2006.md", "content_b64": base64.b64encode(b"update\n").decode(),
                "origin": {"kind": "issue", "identifier": "WAIO-2006"}}],
    )
    att_item = _seed_item_with_files(
        gate, "attention:features/desc-sync-check.md",
        origin={"kind": "attention", "reason": "audit_unverified", "path": rel},
        files=[{"name": "S1-orig.md.source", "content_b64": base64.b64encode(frozen_bytes).decode(),
                "origin": {"kind": "bundle-source", "path": frozen_rel}}],
    )

    # 1. Newer footnote dates (including multi-line indented continuation), version tokens,
    #    numeric unit ranges (12-24 小时, 10-20%), lowercase 'pass', and negated status phrases stay silent!
    batch_eid = "batch-2026-12-23-ab12-01"
    monkeypatch.setattr(ws_cli, "_today_utc", lambda: date(2026, 12, 23))
    assert ws_cli._extract_dates("2026-12-05T08:00:12-08:00", today=date(2026, 12, 23)) == [date(2026, 12, 5)]
    assert ws_cli._extract_dates("09:12-10:30", today=date(2026, 12, 23)) == []
    footnote_only = base_text.replace(
        "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
    ) + (
        f"\n据batch-2026-12-23-ab12-01，补充 2026-12-19T08:00:12-08:00 "
        f"（09:12-22:30，版本 v1.12-23，延迟 12-24 小时生效，转化率 10-20%）。[^{batch_eid}]\n"
        "截至 2026-12-19 仍暂未推全，尚未生产上线，并非已合并；"
        "pass --item rate check did not pass, NOT PASS, not yet deployed and not merged.\n\n"
        f"[^{batch_eid}]: WAIO-2006 2026-12-23 评论快照\n"
        "    续行 2026-12-24 快照补充说明。\n"
    )
    (ws / rel).write_text(footnote_only, encoding="utf-8")
    capsys.readouterr()
    code = cli.main(["validate", "--dir", str(ws), "--item", ext_item, "--json"])
    cap = capsys.readouterr()
    assert code == 0, cap.out
    assert not [w for w in json.loads(cap.out)["warnings"] if w["code"] == "stale_description_check"]

    # 2. Inline source path / batch id followed directly by Chinese prose preserves newer date/status!
    inline_src_body = base_text.replace(
        "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
    ) + (
        "\n参见 `/sources/waio-2006-2026-12-23.md.source`，"
        f"2026-12-22 补充接口字段说明。[^{batch_eid}]\n\n[^{batch_eid}]: WAIO-2006\n"
    )
    (ws / rel).write_text(inline_src_body, encoding="utf-8")
    capsys.readouterr()
    code2 = cli.main(["validate", "--dir", str(ws), "--item", ext_item, "--json"])
    cap2 = capsys.readouterr()
    assert code2 == 0, cap2.out
    sd_warns = [w for w in json.loads(cap2.out)["warnings"] if w["code"] == "stale_description_check"]
    assert len(sd_warns) == 1 and sd_warns[0]["path"] == rel and "2026-12-22" in sd_warns[0]["message"]
    assert f"[WARNING stale_description_check] {rel}:" in cap2.err

    # 2b. Inline batch id without ASCII space before Chinese advancing status still triggers pending->advancing.
    inline_batch_adv = base_text.replace(
        "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
    ) + f"\n据 batch-2026-12-23-ab12-01，该方案已上线生产。[^{batch_eid}]\n\n[^{batch_eid}]: WAIO-2006\n"
    (ws / rel).write_text(inline_batch_adv, encoding="utf-8")
    capsys.readouterr()
    code2b = cli.main(["validate", "--dir", str(ws), "--item", att_item, "--json"])
    cap2b = capsys.readouterr()
    assert code2b == 0, cap2b.out
    sd2b = [w for w in json.loads(cap2b.out)["warnings"] if w["code"] == "stale_description_check"]
    assert len(sd2b) == 1 and "advancing status" in sd2b[0]["message"], sd2b

    # 2c. Uppercase PASS and CJK nouns/mixed clauses (无法/未登录/暂未推全但已合并/待确认：已合并) fire!
    for adv_line in (
        "QA staging smoke result: PASS.",
        "支付无法加载问题已修复。",
        "未登录弹窗已上线。",
        "无报错已完成，无双扣已通过验证。",
        "暂未推全但已合并。",
        "待确认：已合并。",
    ):
        adv_case = base_text.replace(
            "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
        ) + f"\n{adv_line}[^{batch_eid}]\n\n[^{batch_eid}]: orig\n"
        (ws / rel).write_text(adv_case, encoding="utf-8")
        capsys.readouterr()
        code2c = cli.main(["validate", "--dir", str(ws), "--item", att_item, "--json"])
        cap2c = capsys.readouterr()
        assert code2c == 0, (adv_line, cap2c.out)
        sd2c = [w for w in json.loads(cap2c.out)["warnings"] if w["code"] == "stale_description_check"]
        assert len(sd2c) == 1 and "advancing status" in sd2c[0]["message"], (adv_line, sd2c)

    # 3. Same newer-date edit under bundle-source (attention) ONLY without pending->advancing transition -> silent!
    (ws / rel).write_text(inline_src_body, encoding="utf-8")
    capsys.readouterr()
    code3 = cli.main(["validate", "--dir", str(ws), "--item", att_item, "--json"])
    cap3 = capsys.readouterr()
    assert code3 == 0, cap3.out
    assert not [w for w in json.loads(cap3.out)["warnings"] if w["code"] == "stale_description_check"]

    # 4. Pending desc ("开发中，待终审") + advancing body ("已合并") warns even on bundle-source.
    adv_body = base_text.replace(
        "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
    ) + f"\n该方案已合并并完成测试站验证。[^{batch_eid}]\n\n[^{batch_eid}]: orig\n"
    (ws / rel).write_text(adv_body, encoding="utf-8")
    capsys.readouterr()
    code4 = cli.main(["validate", "--dir", str(ws), "--item", att_item, "--json"])
    cap4 = capsys.readouterr()
    assert code4 == 0, cap4.out
    sd4 = [w for w in json.loads(cap4.out)["warnings"] if w["code"] == "stale_description_check"]
    assert len(sd4) == 1 and sd4[0]["path"] == rel, sd4

    # 5. Syncing description silences stale_description_check cleanly.
    synced = adv_body.replace(
        "description: 据 WAIO-2006 记录（截至 2026-12-19）：模板方案在开发中，待终审。",
        "description: 据 WAIO-2006 记录（截至 2026-12-22）：模板方案已合并并完成测试站验证。",
    )
    (ws / rel).write_text(synced, encoding="utf-8")
    capsys.readouterr()
    code5 = cli.main(["validate", "--dir", str(ws), "--item", ext_item, "--json"])
    cap5 = capsys.readouterr()
    assert code5 == 0, cap5.out
    assert not [w for w in json.loads(cap5.out)["warnings"] if w["code"] == "stale_description_check"]

    # 6. Year-rollover: today=2027-01-03, desc has 12-28 (2026-12-28), body adds 01-02 (2027-01-02).
    base_dec = base_text.replace("截至 2026-12-19", "截至 12-28").replace("开发中，待终审", "记录稳定边界")
    seed_existing(rel, base_dec)
    jan_body = base_dec.replace(
        "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
    ) + f"\n01-02 补充新读数窗口。[^{batch_eid}]\n\n[^{batch_eid}]: WAIO-2006\n"
    (ws / rel).write_text(jan_body, encoding="utf-8")
    monkeypatch.setattr(ws_cli, "_today_utc", lambda: date(2027, 1, 3))
    capsys.readouterr()
    code6 = cli.main(["validate", "--dir", str(ws), "--item", ext_item, "--json"])
    cap6 = capsys.readouterr()
    assert code6 == 0, cap6.out
    sd6 = [w for w in json.loads(cap6.out)["warnings"] if w["code"] == "stale_description_check"]
    assert len(sd6) == 1 and "2027-01-02" in sd6[0]["message"] and "2026-12-28" in sd6[0]["message"], sd6

    # 7. ISO-8601 timestamps, sentence-final MM-DD., and MM-DD..MM-DD ranges all extract cleanly.
    base_iso = (
        base_text.replace("截至 2026-12-19", "截至 2026-12-19T08:00:00Z")
        .replace("开发中，待终审", "记录稳定边界")
    )
    seed_existing(rel, base_iso)
    monkeypatch.setattr(ws_cli, "_today_utc", lambda: date(2026, 12, 23))
    for sample_line, expected_date in (
        ("Follow-up snapshot recorded at 2026-12-22T14:30:00Z.", "2026-12-22"),
        ("Follow-up readout added on 12-22.", "2026-12-22"),
        ("12-22: 补充说明，日期:12-20。", "2026-12-22"),
        ("Window covers 12-20..12-21 with stable baseline.", "2026-12-21"),
    ):
        body = base_iso.replace(
            "sources:\n", f"sources:\n  - id: {batch_eid}\n    resource: evidence:packet\n", 1,
        ) + f"\n{sample_line}[^{batch_eid}]\n\n[^{batch_eid}]: WAIO-2006\n"
        (ws / rel).write_text(body, encoding="utf-8")
        capsys.readouterr()
        code7 = cli.main(["validate", "--dir", str(ws), "--item", ext_item, "--json"])
        cap7 = capsys.readouterr()
        assert code7 == 0, (sample_line, cap7.out)
        sd7 = [w for w in json.loads(cap7.out)["warnings"] if w["code"] == "stale_description_check"]
        assert len(sd7) == 1 and expected_date in sd7[0]["message"], (sample_line, sd7)


def test_validate_surfaces_stable_superseded_check_and_avoids_false_positives(
    gate, ws, capsys, monkeypatch,
) -> None:
    """2026-12-28: Maintainer edited obsolete features/experiments in place as historical/rejected
    instead of passing --deprecate/--retire (only 2 deprecations in 14d across 3,008 touches).
    CLI validate emits non-blocking stable_superseded_check for features/ and experiments/ only,
    suppresses on --deprecate/--retire/deprecated/rejected/other dirs, and avoids known FPs."""
    import base64

    from aiwiki.cli import maint
    from aiwiki.cli import workspace as ws_cli

    monkeypatch.setattr(maint, "_same_stream", lambda _a, _b: False)

    # 1. Direct helper checks: true positives in features/ and experiments/
    for rel, title, desc in (
        (
            "features/user-past-due-v1.md",
            "past_due 订阅并入标准管理与挽留流程 v1（WAIO-9003，编排方自报）",
            "历史版本，不是现行规则。据控制仓任务记录：12-22 停止，接替的方案 A 12-23 上生产。",
        ),
        (
            "features/leave-guard-waio-8528.md",
            "Humanizer 长文改写离开提醒：方案审批打回、未上线（WAIO-8528）",
            "WAIO-8528 的离开确认方案已停止：成员记录审批打回，MR 关闭。",
        ),
        (
            "features/prefix-truncate-waio-8294.md",
            "Writing 长文档截取前段方案（WAIO-8294，2026-12-18 审批打回）",
            "成员在工单写明审批打回、停止原方案。",
        ),
        (
            "features/title-only-rejected-waio-8294.md",
            "Writing 长文档截取前段方案（WAIO-8294，2026-12-18 审批打回）",
            "据 WAIO-8294 记录：开发自测通过，相关工单已关闭。",
        ),
        (
            "experiments/detector-v4-routing.md",
            "Detector V4 多语言算法实验接入（2026-11-26）",
            "历史记录：实验于 11-26 开流，后续版本已于 12-04 停用，默认路由改到 V5-Dual。",
        ),
        (
            "experiments/korea-copy-ab.md",
            "韩国 Writing 韩文文案实验（WAIO-9281）",
            "**实验已停**：据发布 agent 自报，12-24 新韩文文案全量上线，实验停止。",
        ),
        (
            "experiments/concise-thinking.md",
            "白板 Tutor concise 组对照（WAIO-4233，所测 prompt 据报已停用）",
            "历史记录。这份 prompt 随换模型实验停用。",
        ),
        (
            "experiments/topup-v2.md",
            "Writing 词包实验 v2 发布记录（WAIO-4737）",
            "v2 已被后续版本接替，12-16 起在跑的是 v5。",
        ),
        (
            "features/legacy-entry-en.md",
            "Legacy checkout flow (historical version)",
            "Superseded by decisions/new-checkout.md after 2026-12-20.",
        ),
        # R1-1: affirmative clauses after 未/无/非 domain modifiers must NOT be stripped
        (
            "features/unlogged-modal-waio-9901.md",
            "未登录弹窗入口已下线（WAIO-9901）",
            "据 WAIO-9901 记录：未登录弹窗入口已下线。",
        ),
        (
            "features/rejected-unapproved-waio-9902.md",
            "长文改写交互方案（WAIO-9902）",
            "该方案未通过审批打回，MR 关闭。",
        ),
        (
            "experiments/non-us-weekly-stopped-waio-9903.md",
            "非美周价实验已停用（WAIO-9903）",
            "非美周价实验已停用，全量切到统一价。",
        ),
        (
            "experiments/zero-lift-stopped-waio-9904.md",
            "解题引导实验（WAIO-9904）",
            "因无收益本实验已停止。",
        ),
        (
            "features/unlaunched-abandoned-waio-9905.md",
            "离线导出提案（WAIO-9905）",
            "因未上线方案已废弃。",
        ),
        # R1-2: balanced 【...】 prefixes and 已下线（...）
        (
            "features/bracketed-hist-record.md",
            "旧入口说明",
            "【历史记录】12-20 结束。",
        ),
        (
            "features/bracketed-hist-version.md",
            "【历史版本】v1 支付页",
            "【历史版本】v1 逻辑。",
        ),
        (
            "experiments/bracketed-offline.md",
            "旧按钮实验",
            "【已下线】12-20 下线。",
        ),
        (
            "experiments/bracketed-stopped.md",
            "旧挽留实验",
            "【实验已停】已切全量。",
        ),
        (
            "features/paren-offline.md",
            "旧弹窗入口",
            "已下线（见 v2 方案）。",
        ),
    ):
        msg = ws_cli._stable_superseded_warning(rel, title, desc)
        assert msg is not None, (rel, title, desc)
        assert "--deprecate" in msg and "--retire" in msg, msg
        assert "deprecations_remaining" in msg, msg

    # R1-3: linear-time check on 20,000 leading spaces (must finish well under 0.2s, not O(N^2))
    import time

    t0 = time.monotonic()
    assert ws_cli._stable_superseded_warning("features/spaces.md", "", " " * 20000 + "x") is None
    assert time.monotonic() - t0 < 0.2

    # R1-5: brand-new concept guidance points to decisions/ rather than impossible --deprecate on new file
    new_msg = ws_cli._stable_superseded_warning(
        "features/brand-new-rejected.md", "新提案：审批打回", "成员审批打回。", is_new=True,
    )
    assert new_msg is not None and "decisions/" in new_msg and "instead of editing in place" not in new_msg, new_msg

    # 2. Direct helper checks: false-positive guards (other dirs, feature name, negations, side items, readouts)
    for rel, title, desc in (
        # Non-features/experiments dirs must never warn even with identical superseded wording
        ("decisions/past-due-stop-loss.md", "历史版本：审批打回与方案已停止", "历史版本，不是现行规则。"),
        ("risks/retired-home-hook.md", "曝光挂在已下线旧首页", "历史记录：旧首页已停用。"),
        ("metrics/past-due-readout.md", "past_due 实验（v1 已停）读数方案", "历史版本，已停用。"),
        ("references/gptzero-4-3m.md", "4.3m 取代已停用的 4.2m", "历史记录：4.2m 已下线。"),
        ("playbooks/customer-match.md", "定时查询已停用方案", "历史版本：已停用。"),
        ("hubs/billing-hub.md", "历史版本导航", "历史记录：导航页。"),
        # Product feature literally named "写作历史记录"
        (
            "experiments/writing-history-gray-readout.md",
            "写作历史记录灰度实验读数方案（WAIO-7145）",
            "据 WAIO-7145 自报：写作历史记录灰度实验进量约 10 小时，尚不能下结论。",
        ),
        # Mid-sentence subsection remark inside active page
        (
            "features/paywall-placements.md",
            "商店页面（Paywall）展示位、主定价弹窗与 H5 预览",
            "主站付费商店展示位演变。展示位清单（2026-03 至 09）和 2026-09 TEST QA 都是历史记录，不代表现在的生产。",
        ),
        # Negated clauses (including long clause between 不代表 and 实验已停止)
        (
            "experiments/plagiarism-archived.md",
            "Plagiarism 付费墙归档 tg（Pages 文档，2026-11-23）",
            "读取器与实验字段已删；代码合入不代表已部署或 GrowthBook 实验已停止。",
        ),
        (
            "experiments/en-negation.md",
            "Active experiment guard",
            "Merged code does not mean stopped or superseded yet.",
        ),
        # Side-item remarks (retracted suggestion, removed old experiment, voided side MR)
        (
            "experiments/korea-drag-readout.md",
            "Writing 关付费墙打折挽留 35 国满 14 天读数（WAIO-6754）",
            "35 国改为 10/90。此前「先停韩国」的建议已撤回；是否换主指标等负责人定。",
        ),
        (
            "experiments/ios-weekly-price-shop-h5.md",
            "iOS 周包价格实验 shop-h5 第一次发版（WAIO-6969）",
            "新卖点文案上线、旧非美周价实验已移除，新价格实验尚未开始。",
        ),
        (
            "features/detector-score-fix.md",
            "Writing 工作区 Detector 估算分修复方案（WAIO-9324）",
            "待合并修复方案只按标红句扣减；dev-1 移植 MR !9438 已作废。",
        ),
        # Normal final readout reporting experiment conclusion
        (
            "experiments/web-illustrative-image-final-readout.md",
            "TEST_Web_Illustrative_Image 最终读数（WAIO-2086，数分 agent 报告）",
            "解题步骤配图实验跑 11 周未检出收益；该 agent 称 12-11 已下线、保留 C。",
        ),
        # R1-4: active successor pages mentioning old versions superseded by current one, and negated English/Chinese
        (
            "features/detector-v5.md",
            "Detector V5-Dual 默认路由",
            "当前默认路由为 V5-Dual；旧 V4 路由已被 V5-Dual 替代。",
        ),
        (
            "experiments/topup-v5.md",
            "Writing 词包实验 v5",
            "12-16 起在跑 v5，旧版 v2 已被 v5 接替。",
        ),
        (
            "features/not-yet-superseded-en.md",
            "Active v1 billing flow",
            "Not yet superseded by v2.",
        ),
        (
            "features/has-not-been-superseded-en.md",
            "Active v1 billing flow",
            "Has not been superseded by v2.",
        ),
        (
            "features/not-historical-en.md",
            "Current checkout behavior",
            "This is not a historical version.",
        ),
        (
            "features/not-historical-zh.md",
            "现行结账规则",
            "并非历史版本，当前仍在生效。",
        ),
    ):
        assert ws_cli._stable_superseded_warning(rel, title, desc) is None, (rel, title, desc)

    # 3. End-to-end validate: emits stable_superseded_check in JSON, TOON, and distinct stderr (exit 0)
    item_id = _seed_item_with_files(
        gate, "issue:WAIO-9003",
        origin={"kind": "issue", "identifier": "WAIO-9003"},
        files=[{"name": "S1-waio-9003.md", "content_b64": base64.b64encode(b"WAIO-9003 stopped; use Plan A\n").decode(),
                "origin": {"kind": "issue", "identifier": "WAIO-9003"}}],
    )
    frozen_src = sorted((ws / ws_cli.META / "base" / "sources").glob("*.md.source"))[0]
    rel = "features/past-due-zombie-test.md"
    base_text = (
        "---\ntype: Feature\ntitle: past_due 标准管理入口 v1（WAIO-9003，编排方自报）\n"
        "description: 据 WAIO-9003 编排方自报：v1 在生产按 50/50 放量。\ntags: [payments]\n"
        "status: stable\nstale_after: 2027-03-18\n"
        "generated: {by: process:ai-wiki-maintainer, at: 2026-12-18T00:00:00Z}\n"
        f"sources:\n  - id: old-src\n    resource: /sources/{frozen_src.name}\n---\n# Summary\n\n"
        "旧规则。[^old-src]\n\n[^old-src]: seed\n"
    )
    (ws / rel).parent.mkdir(parents=True, exist_ok=True)
    (ws / rel).write_text(base_text, encoding="utf-8")
    (ws / ws_cli.META / "base" / rel).parent.mkdir(parents=True, exist_ok=True)
    (ws / ws_cli.META / "base" / rel).write_text(base_text, encoding="utf-8")
    st = ws_cli.load(ws)
    st["hashes"][rel] = ws_cli._sha(base_text.encode("utf-8"))
    (ws / ws_cli.META / "workspace.json").write_text(json.dumps(st, indent=1), encoding="utf-8")

    zombie_edit = (
        base_text
        .replace(
            "description: 据 WAIO-9003 编排方自报：v1 在生产按 50/50 放量。",
            "description: 历史版本，不是现行规则。据 WAIO-9003 编排方自报：v1 已停，接替方案见方案 A。",
        )
        .replace("sources:\n", f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n", 1)
        + f"\n已停用。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-9003\n"
    )
    (ws / rel).write_text(zombie_edit, encoding="utf-8")

    capsys.readouterr()
    code_json = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_json = capsys.readouterr()
    assert code_json == 0, cap_json.out
    verdict = json.loads(cap_json.out)
    z_warns = [w for w in verdict["warnings"] if w["code"] == "stable_superseded_check"]
    assert len(z_warns) == 1 and z_warns[0]["path"] == rel, verdict["warnings"]
    assert f"[WARNING stable_superseded_check] {rel}:" in cap_json.err

    capsys.readouterr()
    code_toon = cli.main(["validate", "--dir", str(ws), "--item", item_id])
    cap_toon = capsys.readouterr()
    assert code_toon == 0, cap_toon.out
    assert f'"stable_superseded_check","{rel}"' in cap_toon.out
    assert f"[WARNING stable_superseded_check] {rel}:" in cap_toon.err

    # 4. Passing --retire suppresses stable_superseded_check for that path.
    (ws / rel).write_text(base_text, encoding="utf-8")
    capsys.readouterr()
    code_ret = cli.main([
        "validate", "--dir", str(ws), "--item", item_id,
        "--retire", f"{rel}:v1 stopped in WAIO-9003", "--json",
    ])
    cap_ret = capsys.readouterr()
    assert code_ret == 0, cap_ret.out
    assert not [w for w in json.loads(cap_ret.out)["warnings"] if w["code"] == "stable_superseded_check"]

    # 5. Passing --deprecate (even with edits to successor) suppresses stable_superseded_check.
    succ_rel = "decisions/past-due-plan-a.md"
    (ws / "decisions").mkdir(exist_ok=True)
    (ws / succ_rel).write_text(
        f"---\ntype: Decision\ntitle: past_due 方案 A 决策（WAIO-9003）\n"
        f"description: 据 WAIO-9003 报告：方案 A 替代历史版本 v1。\ntags: [payments]\n"
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n---\n# Summary\n\n"
        f"方案 A。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-9003\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code_dep = cli.main([
        "validate", "--dir", str(ws), "--item", item_id,
        "--deprecate", f"{rel}:{succ_rel}:superseded by Plan A", "--json",
    ])
    cap_dep = capsys.readouterr()
    assert code_dep == 0, cap_dep.out
    assert not [w for w in json.loads(cap_dep.out)["warnings"] if w["code"] == "stable_superseded_check"]

    # 6. Rejected validation (unapproved retitle -> exit 6) suppresses stable_superseded_check.
    (ws / succ_rel).unlink()
    unapproved_retitle = zombie_edit.replace(
        "title: past_due 标准管理入口 v1（WAIO-9003，编排方自报）",
        "title: past_due 标准管理入口 v1：审批打回（WAIO-9003）",
    )
    (ws / rel).write_text(unapproved_retitle, encoding="utf-8")
    capsys.readouterr()
    code_rej = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_rej = capsys.readouterr()
    assert code_rej == 6, cap_rej.out
    assert not [w for w in (json.loads(cap_rej.out).get("warnings") or ()) if w["code"] == "stable_superseded_check"]
    assert "[WARNING stable_superseded_check]" not in cap_rej.err

    # 7. R1-5 end-to-end: brand-new rejected concept gets new-concept guidance (decisions/), and editing an
    #    already-deprecated concept (omitting status in frontmatter) suppresses stable_superseded_check.
    (ws / rel).write_text(base_text, encoding="utf-8")
    new_rel = "features/new-rejected-proposal-waio-9003.md"
    (ws / new_rel).write_text(
        f"---\ntype: Feature\ntitle: 新交互方案（WAIO-9003，审批打回）\n"
        f"description: WAIO-9003 成员审批打回、未上线。\ntags: [payments]\n"
        f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n---\n# Summary\n\n"
        f"审批打回记录。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-9003\n",
        encoding="utf-8",
    )
    capsys.readouterr()
    code_new = cli.main(["validate", "--dir", str(ws), "--item", item_id, "--json"])
    cap_new = capsys.readouterr()
    assert code_new == 0, cap_new.out
    new_warns = [w for w in json.loads(cap_new.out)["warnings"] if w["code"] == "stable_superseded_check"]
    assert len(new_warns) == 1 and new_warns[0]["path"] == new_rel, new_warns
    assert "decisions/" in new_warns[0]["message"], new_warns
    assert "instead of editing in place" not in new_warns[0]["message"], new_warns
    (ws / new_rel).unlink()

    dep_rel = "features/already-deprecated-waio-9003.md"
    dep_base = (
        "---\ntype: Feature\ntitle: 已退役旧入口（WAIO-9003）\n"
        "description: 历史版本，已停用。\ntags: [payments]\n"
        "status: deprecated\nstale_after: 2027-03-18\n"
        "generated: {by: process:ai-wiki-maintainer, at: 2026-12-18T00:00:00Z}\n"
        f"sources:\n  - id: old-src\n    resource: /sources/{frozen_src.name}\n---\n# Summary\n\n"
        "旧入口。[^old-src]\n\n[^old-src]: seed\n"
    )
    (ws / dep_rel).write_text(dep_base, encoding="utf-8")
    (ws / ws_cli.META / "base" / dep_rel).write_text(dep_base, encoding="utf-8")
    st_dep = ws_cli.load(ws)
    st_dep["hashes"][dep_rel] = ws_cli._sha(dep_base.encode("utf-8"))
    (ws / ws_cli.META / "workspace.json").write_text(json.dumps(st_dep, indent=1), encoding="utf-8")
    dep_edit_no_status = (
        dep_base
        .replace("status: deprecated\n", "")
        .replace("sources:\n", f"sources:\n  - id: {EVIDENCE_ID}\n    resource: evidence:packet\n", 1)
        + f"\n补充说明。[^{EVIDENCE_ID}]\n\n[^{EVIDENCE_ID}]: WAIO-9003\n"
    )
    direct_dep_warns = ws_cli._cli_self_check_warnings(
        ws,
        {"files": [{"op": "put", "path": dep_rel, "base": st_dep["hashes"][dep_rel], "content": dep_edit_no_status}]},
        ws_cli.Evidence(),
    )
    assert not [w for w in direct_dep_warns if w["code"] == "stable_superseded_check"], direct_dep_warns
