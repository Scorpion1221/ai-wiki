"""Fail-first tests for bounded transient retry and actionable exit-8 hints in review submit / triage submit."""
from __future__ import annotations

import base64
import json
import os
import re
from pathlib import Path

import pytest
from gate_fixture import Gate

from aiwiki.cli import main as cli
from aiwiki.cli import maint, workspace
from aiwiki.cli import review as review_cli
from aiwiki.service import maint_state as M

EPOCH = "2026-10-20T00:00:00Z"
AUD = "WAIO-AUD-RETRY"
METRIC = "metrics/probe-funnel.md"
ROOT = Path(__file__).resolve().parents[1]
AUDITOR_SKILL = ROOT / "skills" / "ai-wiki-auditor" / "SKILL.md"


def wiki(capsys, *args, as_json: bool = True) -> tuple[int, str, str]:
    capsys.readouterr()
    argv = [str(arg) for arg in ((*args, "--json") if as_json else args)]
    try:
        code = cli.main(argv)
    except SystemExit as exit_:
        code = int(exit_.code) if exit_.code is not None else 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def wiki_json(capsys, *args) -> tuple[int, dict, str]:
    code, out, err = wiki(capsys, *args, as_json=True)
    payload = json.loads(out[out.rfind("\n{\n") + 1:] if not out.startswith("{") else out)
    return code, payload, err


def _setup_triage_state(
    tmp_path: Path, count: int = 3, *, bundle: str = "kb-a", run: str = AUD
) -> tuple[Path, list[str]]:
    state_dir = tmp_path / "state"
    ws = state_dir / "reviews" / run / "ws"
    ws.mkdir(parents=True)
    items = [f"it_{i:012x}" for i in range(1, count + 1)]
    state = {
        "bundle": bundle,
        "run": run,
        "workspace": str(ws),
        "mode": "external",
        "max": 20,
        "taken": [],
        "entries": {},
        "pending": {},
        "submitted": [],
        "dropped": [],
        "triage": {
            "max": 20,
            "taken": list(items),
            "entries": {iid: {"files": {"S1.md": str(tmp_path / f"{iid}.md")}} for iid in items},
            "pending": {iid: {"verdict": "upheld", "missed": [], "note": f"low value {iid}"} for iid in items},
            "submitted": [],
            "dropped": [],
            "pulled": False,
            "unfetched": [],
        },
    }
    review_cli._save(state_dir, state)
    maint._write(review_cli._pointer(state_dir, bundle), {"bundle": bundle, "run": run})
    return state_dir, items


def _setup_concept_state(
    tmp_path: Path, count: int = 3, *, bundle: str = "kb-a", run: str = AUD, mode: str = "external"
) -> tuple[Path, list[str]]:
    state_dir = tmp_path / "state"
    ws = state_dir / "reviews" / run / "ws"
    meta = ws / workspace.META
    meta.mkdir(parents=True)
    (meta / "workspace.json").write_text(
        json.dumps({"bundle": bundle, "base_revision": "rev1", "actor": "process:ai-wiki-auditor", "hashes": {}}),
        encoding="utf-8",
    )
    paths = [f"metrics/concept-{i}.md" for i in range(1, count + 1)]
    state = {
        "bundle": bundle,
        "run": run,
        "workspace": str(ws),
        "mode": mode,
        "max": 20,
        "taken": list(paths),
        "entries": {p: {"base": f"ch1:{i:064x}"} for i, p in enumerate(paths, 1)},
        "pending": {
            p: {"base": f"ch1:{i:064x}", "verdict": "verified", "note": "S1 supports"}
            for i, p in enumerate(paths, 1)
        },
        "submitted": [],
        "dropped": [],
    }
    review_cli._save(state_dir, state)
    maint._write(review_cli._pointer(state_dir, bundle), {"bundle": bundle, "run": run})
    return state_dir, paths


def _receipt_for(item_id: str) -> dict:
    return {"id": f"tr_{item_id[3:]}", "item": item_id, "verdict": "upheld", "status": "done", "missed": 0}


def test_triage_retry_delays_default_constant() -> None:
    assert review_cli.TRIAGE_RETRY_DELAYS_S == (2, 4)


@pytest.mark.parametrize(
    "failure",
    [
        maint.MaintError("POST /audit/backlog/triage answered 502: <html>Bad Gateway</html>", maint.FAILED, status=502),
        maint.MaintError("POST /audit/backlog/triage answered 503: busy", maint.FAILED, status=503),
        maint.MaintError("POST /audit/backlog/triage answered 504: timeout", maint.FAILED, status=504),
        maint.MaintError("POST /audit/backlog/triage answered 524: origin timeout", maint.FAILED, status=524),
        maint.MaintError(
            "POST /audit/backlog/triage: the writer is unreachable (ConnectionResetError: reset)",
            maint.FAILED,
        ),
    ],
)
def test_triage_submit_auto_retries_transient_error_and_recovers(tmp_path: Path, monkeypatch, capsys, failure) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=3)
    sleeps: list[float] = []
    calls = 0

    def fake_call(method, route, **kwargs):
        nonlocal calls
        calls += 1
        assert method == "POST" and route == "/audit/backlog/triage"
        if calls == 1:
            raise failure
        return 200, {"reviews": [_receipt_for(r["item"]) for r in kwargs["body"]["reviews"]]}

    monkeypatch.setattr(maint, "_call", fake_call)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 0, payload
    assert calls == 2
    assert sleeps == [2]
    assert "retrying in 2s" in err
    assert payload["pending"] == 0
    assert [r["item"] for r in payload["reviews"]] == items
    assert payload["dropped"] == []
    assert "transient_error" not in payload
    assert "retryable" not in payload
    assert "next" not in payload


def test_triage_submit_recovers_on_second_retry_with_2s_4s_backoff(tmp_path: Path, monkeypatch, capsys) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=2)
    sleeps: list[float] = []
    outcomes = [
        maint.MaintError("POST /audit/backlog/triage answered 502: closed", maint.FAILED, status=502),
        maint.MaintError("POST /audit/backlog/triage: the writer is unreachable (EOF)", maint.FAILED),
    ]
    calls = 0

    def fake_call(method, route, **kwargs):
        nonlocal calls
        calls += 1
        if calls <= len(outcomes):
            raise outcomes[calls - 1]
        return 200, {"reviews": [_receipt_for(r["item"]) for r in kwargs["body"]["reviews"]]}

    monkeypatch.setattr(maint, "_call", fake_call)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 0
    assert calls == 3
    assert sleeps == [2, 4]
    assert "retrying in 2s" in err and "retrying in 4s" in err
    assert payload["pending"] == 0 and [r["item"] for r in payload["reviews"]] == items


def test_triage_submit_exhausted_returns_exit_8_with_actionable_hint_json_and_toon(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=3)
    sleeps: list[float] = []
    calls = 0

    def always_502(method, route, **kwargs):
        nonlocal calls
        calls += 1
        raise maint.MaintError(
            "POST /audit/backlog/triage answered 502: <html>\n  502 Bad Gateway\n</html>",
            maint.FAILED,
            status=502,
        )

    monkeypatch.setattr(maint, "_call", always_502)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 8
    assert calls == 3
    assert sleeps == [2, 4]
    assert "retrying in 2s" in err and "retrying in 4s" in err
    assert payload["reviews"] == [] and payload["dropped"] == [] and payload["pending"] == 3
    assert payload["retryable"] is True
    assert payload["next"] == "ai-wiki -b kb-a review triage submit --json"
    assert "502" in payload["transient_error"] and "\n" not in payload["transient_error"]

    # State still holds all 3 pending items intact for retry
    saved = review_cli._load(state_dir, "kb-a")
    assert list(saved["triage"]["pending"]) == items

    # TOON output also displays transient_error, retryable, and next
    calls = 0
    sleeps.clear()
    code_toon, out_toon, _err_toon = wiki(
        capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir, as_json=False
    )
    assert code_toon == 8 and calls == 3
    assert "transient_error:" in out_toon and "retryable: true" in out_toon
    assert "ai-wiki -b kb-a review triage submit --json" in out_toon


def test_triage_submit_partial_batch_persists_landed_items_before_exit_8(tmp_path: Path, monkeypatch, capsys) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=12)
    sleeps: list[float] = []
    sent_batches: list[list[str]] = []
    fail_second = True

    def fake_call(method, route, **kwargs):
        batch_ids = [r["item"] for r in kwargs["body"]["reviews"]]
        sent_batches.append(batch_ids)
        if len(batch_ids) == 10:
            return 200, {"reviews": [_receipt_for(iid) for iid in batch_ids]}
        if fail_second:
            raise maint.MaintError("POST /audit/backlog/triage answered 503: overloaded", maint.FAILED, status=503)
        return 200, {"reviews": [_receipt_for(iid) for iid in batch_ids]}

    monkeypatch.setattr(maint, "_call", fake_call)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, _err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 8
    assert len(payload["reviews"]) == 10 and payload["pending"] == 2
    assert payload["retryable"] is True
    assert "503" in payload["transient_error"]
    assert payload["next"] == "ai-wiki -b kb-a review triage submit --json"
    assert sleeps == [2, 4]
    assert len(sent_batches) == 4  # 1 successful batch of 10 + 3 attempts for batch of 2

    # Re-running sends ONLY the 2 remaining items
    fail_second = False
    sent_batches.clear()
    code2, payload2, _err2 = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)
    assert code2 == 0 and payload2["pending"] == 0 and [r["item"] for r in payload2["reviews"]] == items[10:]
    assert sent_batches == [items[10:]]


@pytest.mark.parametrize("status,expected_code", [(401, 4), (403, 4), (404, 1)])
def test_triage_submit_never_retries_non_transient_4xx(
    tmp_path: Path, monkeypatch, capsys, status: int, expected_code: int
) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=2)
    sleeps: list[float] = []
    calls = 0

    def fail_4xx(method, route, **kwargs):
        nonlocal calls
        calls += 1
        code = maint.PREFLIGHT if status in (401, 403) else maint.FAILED
        raise maint.MaintError(f"POST /audit/backlog/triage answered {status}: denied", code, status=status)

    monkeypatch.setattr(maint, "_call", fail_4xx)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == expected_code
    assert calls == 1 and sleeps == [] and "retrying" not in err
    assert str(status) in payload["error"]
    assert list(review_cli._load(state_dir, "kb-a")["triage"]["pending"]) == items


def test_triage_submit_does_not_auto_retry_500_but_exits_8_with_hint(tmp_path: Path, monkeypatch, capsys) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=2)
    sleeps: list[float] = []
    calls = 0

    def fail_500(method, route, **kwargs):
        nonlocal calls
        calls += 1
        raise maint.MaintError("POST /audit/backlog/triage answered 500: internal error", maint.FAILED, status=500)

    monkeypatch.setattr(maint, "_call", fail_500)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 8
    assert calls == 1 and sleeps == [] and "retrying" not in err
    assert payload["pending"] == 2 and payload["retryable"] is True
    assert "500" in payload["transient_error"]
    assert payload["next"] == "ai-wiki -b kb-a review triage submit --json"
    assert list(review_cli._load(state_dir, "kb-a")["triage"]["pending"]) == items


def test_triage_submit_handles_502_then_409_item_refusal_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=2)
    sleeps: list[float] = []
    calls = 0

    def flaky_then_refuse(method, route, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise maint.MaintError("POST /audit/backlog/triage answered 502: reset", maint.FAILED, status=502)
        batch_ids = [r["item"] for r in kwargs["body"]["reviews"]]
        if items[1] in batch_ids:
            return 409, {"errors": [{"item": items[1], "code": "not_due", "message": "already judged"}]}
        return 200, {"reviews": [_receipt_for(iid) for iid in batch_ids]}

    monkeypatch.setattr(maint, "_call", flaky_then_refuse)
    monkeypatch.setattr(review_cli.time, "sleep", sleeps.append)

    code, payload, _err = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)

    assert code == 6 and calls == 3 and sleeps == [2]
    assert payload["dropped"] == [{"item": items[1], "code": "not_due"}]
    assert [r["item"] for r in payload["reviews"]] == [items[0]]
    assert payload["pending"] == 0
    assert "transient_error" not in payload and "retryable" not in payload and "next" not in payload


def test_triage_submit_live_gate_dedupes_when_response_lost_after_commit(tmp_path: Path, monkeypatch, capsys) -> None:
    """Real writer Gate integration: attempt 1 commits receipts + reopens missed item, transport drops
    response as 502, automatic retry resends identical payload and receives deduplicated receipts (rc=0)."""
    gate = Gate(tmp_path, monkeypatch)
    try:
        tools = tmp_path / "bin"
        tools.mkdir()
        (tools / "uv").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (tools / "uv").chmod(0o755)
        monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        monkeypatch.setattr(workspace, "RETRY_DELAYS_S", (0, 0, 0))
        monkeypatch.setattr(review_cli, "TRIAGE_RETRY_DELAYS_S", (0, 0))
        gate.app(
            AIWIKI_TRIAGE_EPOCH=EPOCH,
            AIWIKI_AUDIT="external",
            AIWIKI_BACKLOG_EPOCH="2026-09-25T00:00:00Z",
            AIWIKI_AUDIT_SEED_PER_DAY="0",
        )
        # Create two skipped items via the real writer API
        def enqueue_and_skip(topic: str, body: bytes, run_id: str) -> str:
            resp = gate.client.post(
                "/maint/items",
                params={"bundle": "kb-a"},
                headers=gate.headers(),
                json={
                    "items": [{
                        "origin": {"kind": "repo"},
                        "topic_key": topic,
                        "priority": 40,
                        "brief": f"changes in {topic}",
                        "files": [{
                            "name": "S1.md",
                            "content_b64": base64.b64encode(body).decode(),
                            "origin": {"kind": "git-file", "path": "tasks/S1.md"},
                        }],
                    }]
                },
            )
            assert resp.status_code == 200, resp.text
            iid = resp.json()["items"][0]["id"]
            assert gate.client.post(
                "/maint/lease/maintainer", params={"bundle": "kb-a"}, headers=gate.headers("curator", run_id)
            ).status_code == 200
            assert M.next_item(gate.writer, principal="process:ai-wiki-maintainer", run=run_id)["item"]["id"] == iid
            M.resolve(
                gate.writer,
                iid,
                {"outcome": "skipped", "reason": "no_durable_knowledge", "note": "maintainer skip note"},
                principal="process:ai-wiki-maintainer",
                run=run_id,
            )
            gate.client.delete(
                "/maint/lease/maintainer", params={"bundle": "kb-a"}, headers=gate.headers("curator", run_id)
            )
            return iid

        i1 = enqueue_and_skip("repo:x#m1", b"Line 1 decision: keep retry cap at 3.\n", "WAIO-M1")
        i2 = enqueue_and_skip("repo:x#m2", b"nothing durable here\n", "WAIO-M2")

        gate.connect("auditor")
        state = tmp_path / "auditor-state"
        assert wiki_json(capsys, "review", "begin", "--run", AUD, "--state-dir", state)[0] == 0
        assert wiki_json(capsys, "review", "triage", "next", "--state-dir", state)[1]["item"] == i1
        claims = tmp_path / "claims.json"
        claims.write_text(json.dumps([{
            "claim": "Keep retry cap at 3.",
            "evidence": {"file": "S1.md", "lines": [1, 1]},
            "target": METRIC,
        }]), encoding="utf-8")
        assert wiki_json(capsys, "review", "triage", "verdict", i1, "missed", "--note", "missed decision",
                         "--missed-file", claims, "--state-dir", state)[0] == 0
        assert wiki_json(capsys, "review", "triage", "next", "--state-dir", state)[1]["item"] == i2
        assert wiki_json(capsys, "review", "triage", "verdict", i2, "upheld", "--note", "nothing durable",
                         "--state-dir", state)[0] == 0

        real_http = cli._http
        triage_posts = 0

        def drop_first_triage_response(method, route, *args, **kwargs):
            nonlocal triage_posts
            res = real_http(method, route, *args, **kwargs)
            if method == "POST" and route == "/audit/backlog/triage":
                triage_posts += 1
                if triage_posts == 1:
                    assert res[0] == 200  # writer actually committed!
                    return 502, {}, b"<html>502 Bad Gateway (response lost after commit)</html>"
            return res

        monkeypatch.setattr(cli, "_http", drop_first_triage_response)

        code, sent, err = wiki_json(capsys, "review", "triage", "submit", "--state-dir", state)

        assert code == 0, sent
        assert triage_posts == 2
        assert "answered 502; retrying" in err
        assert sent["pending"] == 0
        assert sorted((r["item"], r["verdict"], r["status"]) for r in sent["reviews"]) == sorted(
            [(i1, "missed", "done"), (i2, "upheld", "done")]
        )
        assert M.get_item(gate.writer, i1)["status"] == "ready"
        assert M.get_item(gate.writer, i2)["status"] == "skipped"
    finally:
        gate.close()


@pytest.mark.parametrize(
    "ws_return,expected_substrings",
    [
        ((None, {"error": "network: ConnectionResetError"}), ("network: ConnectionResetError",)),
        ((None, {"detail": "<html>\n502 Bad Gateway\n</html>"}), ("502 Bad Gateway",)),
        ((None, {"detail": ""}), ("no final answer",)),
        ((None, {"id": "job99", "status": "queued"}), ("job99", "queued")),
        (
            (500, {"id": "job500", "status": "failed",
                   "failure": {"class": "internal", "retryable": True, "retry_after_s": 300,
                               "stage": "git", "detail": "disk full"}}),
            ("500", "internal", "disk full"),
        ),
        (
            (500, {"id": "job500b", "status": "failed", "failure": {"class": "   ", "detail": "  "}}),
            ("500", "no final answer"),
        ),
        ((503, {"detail": "writer busy"}), ("503", "writer busy")),
    ],
)
def test_review_submit_exit_8_includes_actionable_hint(
    tmp_path: Path, monkeypatch, capsys, ws_return, expected_substrings: tuple[str, ...]
) -> None:
    state_dir, paths = _setup_concept_state(tmp_path, count=3)
    monkeypatch.setattr(workspace, "submit", lambda *a, **kw: ws_return)

    code, payload, _err = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", state_dir)

    assert code == 8
    assert payload["reviews"] == [] and payload["dropped"] == [] and payload["pending"] == 3
    assert payload["retryable"] is True
    assert payload["next"] == "ai-wiki -b kb-a review submit --json"
    assert "\n" not in payload["transient_error"]
    for substr in expected_substrings:
        assert substr in payload["transient_error"], payload["transient_error"]
    assert not payload["transient_error"].endswith(":")
    assert list(review_cli._load(state_dir, "kb-a")["pending"]) == paths

    # TOON mode also renders hint fields
    code_toon, out_toon, _ = wiki(capsys, "-b", "kb-a", "review", "submit", "--state-dir", state_dir, as_json=False)
    assert code_toon == 8
    assert "transient_error:" in out_toon and "retryable: true" in out_toon
    assert "ai-wiki -b kb-a review submit --json" in out_toon


def test_review_submit_exit_8_dry_run_vs_shadow_next_command(tmp_path: Path, monkeypatch, capsys) -> None:
    # Explicit --dry-run keeps --dry-run in next command
    state_dir, _ = _setup_concept_state(tmp_path / "dry", count=2, mode="external")
    monkeypatch.setattr(workspace, "submit", lambda *a, **kw: (None, {"error": "network: timeout"}))
    code, payload, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--dry-run", "--state-dir", state_dir)
    assert code == 8 and payload["retryable"] is True
    assert payload["next"] == "ai-wiki -b kb-a review submit --dry-run --json"

    # Shadow mode (mode == "codex") does not require --dry-run flag
    state_dir_s, _ = _setup_concept_state(tmp_path / "shadow", count=2, mode="codex")
    code_s, payload_s, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", state_dir_s)
    assert code_s == 8 and payload_s["retryable"] is True and payload_s["shadow"] is True
    assert payload_s["next"] == "ai-wiki -b kb-a review submit --json"


def test_review_submit_partial_batch_persists_before_exit_8_and_ok_has_no_hint(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    state_dir, paths = _setup_concept_state(tmp_path, count=7)
    calls = 0

    def fake_ws_submit(bundle, data, *, dry_run=False, wait=1800):
        nonlocal calls
        calls += 1
        req = json.loads(data)
        if calls == 1:
            return 201, {
                "id": "job1",
                "reviews": [
                    {
                        "path": r["path"], "base": r["base"], "verdict": r["verdict"],
                        "outcome": "verified", "downgrade": None,
                    }
                    for r in req["reviews"]
                ],
            }
        return None, {"detail": "502 Bad Gateway"}

    monkeypatch.setattr(workspace, "submit", fake_ws_submit)
    monkeypatch.setattr(workspace, "pull", lambda *a, **kw: None)

    code, payload, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", state_dir)
    assert code == 8 and len(payload["reviews"]) == 5 and payload["pending"] == 2
    assert payload["retryable"] is True and "502" in payload["transient_error"]
    assert payload["next"] == "ai-wiki -b kb-a review submit --json"

    # Next call succeeds for remaining 2 and omits transient hint keys
    monkeypatch.setattr(
        workspace,
        "submit",
        lambda b, d, **kw: (
            201,
            {
                "id": "job2",
                "reviews": [
                    {
                        "path": r["path"], "base": r["base"], "verdict": r["verdict"],
                        "outcome": "verified", "downgrade": None,
                    }
                    for r in json.loads(d)["reviews"]
                ],
            },
        ),
    )
    code2, payload2, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", state_dir)
    assert code2 == 0 and payload2["pending"] == 0 and [r["path"] for r in payload2["reviews"]] == paths[5:]
    assert "transient_error" not in payload2 and "retryable" not in payload2 and "next" not in payload2


def test_transient_error_and_retry_stderr_redact_secrets_and_url_credentials(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    secret_tok = "aiw_a_0123456789abcdefghij1234"
    bearer_val = "secret-bearer-xyz987654"
    proxy_secret = "proxyuser:s3cr3tp4ss99@"

    # 1. triage_submit redacts both stderr retry notice and stdout transient_error
    st_triage, _ = _setup_triage_state(tmp_path / "triage", count=2)
    monkeypatch.setattr(review_cli.time, "sleep", lambda _s: None)

    def leak_err(*a, **kw):
        raise maint.MaintError(
            f"POST /audit/backlog/triage: unreachable via https://{proxy_secret}proxy.example:8080 "
            f"Authorization: Bearer {bearer_val} token={secret_tok}",
            maint.FAILED,
        )

    monkeypatch.setattr(maint, "_call", leak_err)
    code_t, payload_t, err_t = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", st_triage)
    assert code_t == 8
    for text in (payload_t["transient_error"], err_t):
        assert secret_tok not in text and bearer_val not in text and "s3cr3tp4ss99" not in text
        assert "<redacted" in text

    # 2. submit redacts secrets in both answer["error"] and answer["detail"]
    st_sub, _ = _setup_concept_state(tmp_path / "concept", count=2)
    for ws_ret in (
        (None, {"error": f"network: https://{proxy_secret}proxy.example Authorization: Bearer {bearer_val}"}),
        (502, {"detail": f"echoed {secret_tok} and Bearer {bearer_val}"}),
    ):
        monkeypatch.setattr(workspace, "submit", lambda *a, _ret=ws_ret, **kw: _ret)
        code_s, payload_s, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", st_sub)
        assert code_s == 8
        te = payload_s["transient_error"]
        assert secret_tok not in te and bearer_val not in te and "s3cr3tp4ss99" not in te
        assert "<redacted" in te


def test_triage_submit_dropped_then_transient_exits_8_with_both_persisted(tmp_path: Path, monkeypatch, capsys) -> None:
    state_dir, items = _setup_triage_state(tmp_path, count=12)
    monkeypatch.setattr(review_cli.time, "sleep", lambda _s: None)

    def drop_in_batch1_then_502(method, route, **kwargs):
        batch_ids = [r["item"] for r in kwargs["body"]["reviews"]]
        if items[0] in batch_ids:
            return 409, {"errors": [{"item": items[0], "code": "not_due", "message": "already judged"}]}
        if len(batch_ids) == 10:
            return 200, {"reviews": [_receipt_for(iid) for iid in batch_ids]}
        raise maint.MaintError("POST /audit/backlog/triage answered 502: closed", maint.FAILED, status=502)

    monkeypatch.setattr(maint, "_call", drop_in_batch1_then_502)
    code, payload, _ = wiki_json(capsys, "-b", "kb-a", "review", "triage", "submit", "--state-dir", state_dir)
    assert code == 8
    assert payload["dropped"] == [{"item": items[0], "code": "not_due"}]
    assert len(payload["reviews"]) == 10 and payload["pending"] == 1
    assert payload["retryable"] is True and "502" in payload["transient_error"]
    assert payload["next"] == "ai-wiki -b kb-a review triage submit --json"
    saved = review_cli._load(state_dir, "kb-a")["triage"]
    assert saved["dropped"] == [{"item": items[0], "code": "not_due"}]
    assert list(saved["pending"]) == [items[-1]]


def test_review_submit_exit_6_omits_transient_hints_and_dropped_then_transient_exits_8(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    # 1. Pure exit 6 (dropped) must not include transient_error, retryable, or next
    st6, paths6 = _setup_concept_state(tmp_path / "exit6", count=2)
    monkeypatch.setattr(workspace, "pull", lambda *a, **kw: None)

    def drop_first_then_ok(bundle, data, **kw):
        revs = json.loads(data)["reviews"]
        if any(r["path"] == paths6[0] for r in revs):
            return 409, {"errors": [{"path": paths6[0], "code": "conflict", "message": "changed"}]}
        return 201, {
            "id": "job-ok",
            "reviews": [
                {
                    "path": r["path"], "base": r["base"], "verdict": r["verdict"],
                    "outcome": "verified", "downgrade": None,
                }
                for r in revs
            ],
        }

    monkeypatch.setattr(workspace, "submit", drop_first_then_ok)
    code6, payload6, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", st6)
    assert code6 == 6 and payload6["dropped"] == [{"path": paths6[0], "code": "conflict"}] and payload6["pending"] == 0
    assert "transient_error" not in payload6 and "retryable" not in payload6 and "next" not in payload6

    # 2. DROPPED -> TRANSIENT transition (batch 1 drops 1, lands 5, batch 2 fails transiently -> exit 8)
    st8, paths8 = _setup_concept_state(tmp_path / "drop_then_8", count=7)

    def drop_then_502(bundle, data, **kw):
        revs = json.loads(data)["reviews"]
        if any(r["path"] == paths8[0] for r in revs):
            return 409, {"errors": [{"path": paths8[0], "code": "conflict", "message": "changed"}]}
        if len(revs) == 5:
            return 201, {
                "id": "job-b1",
                "reviews": [
                    {
                        "path": r["path"], "base": r["base"], "verdict": r["verdict"],
                        "outcome": "verified", "downgrade": None,
                    }
                    for r in revs
                ],
            }
        return None, {"detail": "502 Bad Gateway"}

    monkeypatch.setattr(workspace, "submit", drop_then_502)
    code8, payload8, _ = wiki_json(capsys, "-b", "kb-a", "review", "submit", "--state-dir", st8)
    assert code8 == 8 and payload8["dropped"] == [{"path": paths8[0], "code": "conflict"}]
    assert len(payload8["reviews"]) == 5 and payload8["pending"] == 1
    assert payload8["retryable"] is True and "502" in payload8["transient_error"]
    assert payload8["next"] == "ai-wiki -b kb-a review submit --json"


def test_submit_help_descriptions_document_exit_8_retry(capsys) -> None:
    code1, out1, _ = wiki(capsys, "review", "submit", "--help", as_json=False)
    code2, out2, _ = wiki(capsys, "review", "triage", "submit", "--help", as_json=False)
    assert code1 == 0 and code2 == 0
    for out in (out1, out2):
        low = out.lower()
        assert "exit 8" in low and "dedupe" in low and ("re-run" in low or "retry" in low), out


def test_auditor_skill_documents_exit_8_for_both_submit_and_triage_submit() -> None:
    text = AUDITOR_SKILL.read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 265
    sec35 = text.split("### 3.5 Submit", 1)[1].split("### 3.6 Triage review", 1)[0]
    sec36 = text.split("### 3.6 Triage review", 1)[1].split("## 4. End and report", 1)[0]
    for name, sec in (("§3.5", sec35), ("§3.6", sec36)):
        low = sec.lower()
        assert "exit 8" in low, f"{name} must contain searchable 'exit 8'"
        assert "early-reason" in low, f"{name} must forbid --early-reason on transient exit 8"
        assert "dedupe" in low, f"{name} must state writer dedupes"
        assert re.search(r"retryable|re-run", low), f"{name} must direct re-running submit"
    assert "review submit" in sec35 and "review triage submit" in sec36
