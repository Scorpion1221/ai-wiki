"""Behavioral tests for 0.3.55 renewable 45m run lease TTL, full heartbeat renewal, and anti-early-exit skills."""
from __future__ import annotations

import importlib.util
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aiwiki.cli import maint, review, update
from aiwiki.service import maint_state as M

ROOT = Path(__file__).resolve().parents[1]
P_MAINT = "process:ai-wiki-maintainer"
P_AUDIT = "process:ai-wiki-auditor"


def _load_watchdog():
    path = ROOT / "scripts" / "maintenance_watchdog.py"
    spec = importlib.util.spec_from_file_location("maintenance_watchdog_hb", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_default_lease_ttl_is_45m_and_recovers_zombie_before_next_slot(tmp_path: Path, monkeypatch) -> None:
    """2026-12-04/12-05 incident replay: a run that renews across >2h stays live, then dies without
    `maint end`; at +44m the next run is still refused, at +45m the zombie expires and is swept."""
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    assert M.LEASE_TTL == timedelta(minutes=45)
    assert M.lease_ttl() == timedelta(minutes=45)

    t0 = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(M, "_now", lambda: clock[0])
    monkeypatch.setattr(M, "build", lambda: "test-build")
    bundle = tmp_path / "kb"
    bundle.mkdir()

    item_id = M.enqueue(bundle, [{
        "origin": {"kind": "issue"}, "topic_key": "issue:DEMO-1", "priority": 40,
        "brief": "sample", "files": [{"name": "S1.md", "content_b64": "aGVsbG8="}],
    }], principal=P_MAINT)["items"][0]["id"]

    M.acquire_lease(bundle, "maintainer", principal=P_MAINT, run="RUN-1100")
    assert M.next_item(bundle, principal=P_MAINT, run="RUN-1100")["item"]["id"] == item_id

    # Active long run keeps renewing every 30m up to 13:05Z (125m total) without expiring.
    for mins in (30, 60, 90, 125):
        clock[0] = t0 + timedelta(minutes=mins)
        M.renew(bundle, principal=P_MAINT, run="RUN-1100")
    assert M.active_lease(bundle, "maintainer")["run"] == "RUN-1100"

    # Run exits early at 13:05Z without releasing the lease.
    # At +44m (13:49Z), lease is still live and blocks another run.
    clock[0] = t0 + timedelta(minutes=125 + 44)
    with pytest.raises(M.MaintError) as held:
        M.acquire_lease(bundle, "maintainer", principal=P_MAINT, run="RUN-1400")
    assert held.value.status == 409 and held.value.code == "lease_held"

    # At +45m (13:50Z, well before 14:00Z slot at +55m), zombie lease has expired and item is swept.
    clock[0] = t0 + timedelta(minutes=125 + 45)
    taken = M.acquire_lease(bundle, "maintainer", principal=P_MAINT, run="RUN-1400")
    assert taken["lease"]["run"] == "RUN-1400"
    assert taken["interrupted"] == [item_id]
    assert M.get_item(bundle, item_id)["status"] == "ready"


@pytest.mark.parametrize(("raw", "expected_s"), [
    (None, 2700),
    ("", 2700),
    ("600", 600),
    ("1800", 1800),
    ("3600", 3600),
    ("86400", 86400),
    ("599", 2700),      # below MIN_LEASE_TTL_S (must stay above 5m CLOCK_SKEW)
    ("0", 2700),
    ("-600", 2700),
    ("86401", 2700),    # above MAX_LEASE_TTL_S
    ("not-a-number", 2700),
    ("1200.5", 2700),
])
def test_lease_ttl_env_override_and_bounds(monkeypatch, raw: str | None, expected_s: int) -> None:
    if raw is None:
        monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    else:
        monkeypatch.setenv("AIWIKI_LEASE_TTL_S", raw)
    assert M.lease_ttl() == timedelta(seconds=expected_s)


def test_maint_state_active_and_renew_honor_env_ttl(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "1200")  # 20m
    t0 = datetime(2026, 12, 6, 0, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(M, "_now", lambda: clock[0])
    bundle = tmp_path / "kb"
    bundle.mkdir()

    lease = M.acquire_lease(bundle, "auditor", principal=P_AUDIT, run="AUD-1")["lease"]
    assert lease["expires_at"] == M._iso(t0 + timedelta(seconds=1200))
    clock[0] = t0 + timedelta(seconds=1199)
    assert M.active_lease(bundle, "auditor") is not None
    clock[0] = t0 + timedelta(seconds=1200)
    assert M.active_lease(bundle, "auditor") is None

    # A pre-existing lease file written with a longer expires_at (45m) is still capped by
    # a lowered AIWIKI_LEASE_TTL_S inside _active().
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    clock[0] = t0
    M.acquire_lease(bundle, "maintainer", principal=P_MAINT, run="M-1")
    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "1200")
    clock[0] = t0 + timedelta(seconds=1200)
    assert M.active_lease(bundle, "maintainer") is None


def test_audit_backlog_and_triage_renew_only_holding_auditor_lease(tmp_path: Path, monkeypatch) -> None:
    """GET /audit/backlog and GET /audit/backlog/triage renew only an already-live auditor lease
    held by (principal, X-AIWiki-Run); they never grant a lease or touch another run/role."""
    import subprocess

    from fastapi.testclient import TestClient

    aud_tok = "tok-aud-hb-1"
    read_tok = "tok-read-hb-1"
    maint_tok = "tok-maint-hb-1"
    owner_tok = "tok-owner-hb-1"
    legacy_tok = "tok-legacy-hb-1"

    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    bundle = tmp_path / "kb"
    bundle.mkdir()
    (bundle / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    (bundle / "sources").mkdir()
    (bundle / "sources" / ".hashes.yaml").write_text("{}\n", encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=bundle, check=True, env=env)
    subprocess.run(["git", "add", "."], cwd=bundle, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=bundle, check=True, env=env)

    # Set AIWIKI_BUNDLE + AIWIKI_TOKEN (and clear AIWIKI_BUNDLES) before first import of app.py
    # so this test passes standalone without relying on earlier test modules importing app.
    monkeypatch.delenv("AIWIKI_BUNDLES", raising=False)
    monkeypatch.setenv("AIWIKI_BUNDLE", str(bundle))
    monkeypatch.setenv("AIWIKI_TOKEN", read_tok)
    from aiwiki.service import app as svc_app
    from aiwiki.service import auth

    principals = [
        auth.Principal(id=P_AUDIT, token_sha256=auth.token_sha256(aud_tok), scopes=frozenset({"read", "audit"})),
        auth.Principal(id="member:reader-1", token_sha256=auth.token_sha256(read_tok), scopes=frozenset({"read"})),
        auth.Principal(id=P_MAINT, token_sha256=auth.token_sha256(maint_tok), scopes=frozenset({"read", "curate"})),
        auth.Principal(
            id="human:owner", token_sha256=auth.token_sha256(owner_tok),
            scopes=frozenset({"read", "curate", "audit"}),
        ),
        auth.Principal(
            id=auth.LEGACY_ID, token_sha256=auth.token_sha256(legacy_tok),
            scopes=auth.SCOPES,
        ),
    ]
    monkeypatch.setattr(svc_app, "AUTH", auth.Registry(principals))
    monkeypatch.setattr(svc_app, "_registry", lambda: {"kb": bundle})
    monkeypatch.setattr(svc_app, "CURATE_ON", True)
    monkeypatch.setattr(svc_app, "DISABLED", frozenset())
    monkeypatch.setattr(svc_app, "MODES", {**svc_app.MODES, "audit": "external"})
    monkeypatch.setattr(svc_app, "TRIAGE_EPOCH", datetime(2026, 10, 1, tzinfo=UTC))

    t0 = datetime(2026, 12, 6, 1, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(M, "_now", lambda: clock[0])

    client = TestClient(svc_app.app)

    # Without an active lease, X-AIWiki-Run on GET /audit/backlog never grants a lease.
    r0 = client.get("/audit/backlog", params={"bundle": "kb"},
                    headers={"Authorization": f"Bearer {aud_tok}", "X-AIWiki-Run": "AUD-1"})
    assert r0.status_code == 200
    assert M.active_lease(bundle, "auditor") is None

    # Acquire both auditor and maintainer leases at t0.
    M.acquire_lease(bundle, "auditor", principal=P_AUDIT, run="AUD-1")
    M.acquire_lease(bundle, "maintainer", principal=P_MAINT, run="AUD-1")

    # Advance 30m: missing header, wrong run, read-only, curate-only, or actorless legacy token
    # must NOT renew auditor or maintainer leases.
    clock[0] = t0 + timedelta(minutes=30)
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {aud_tok}"}).status_code == 200
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {aud_tok}", "X-AIWiki-Run": "AUD-OTHER"}).status_code == 200
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {read_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {maint_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert client.get("/audit/backlog/triage", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {maint_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {legacy_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert M.active_lease(bundle, "auditor")["renewed_at"] == M._iso(t0)
    assert M.active_lease(bundle, "maintainer")["renewed_at"] == M._iso(t0)

    # Even if an actorless legacy token somehow had an auditor lease file on disk,
    # _resolve_and_renew_auditor refuses to renew it because principal.actor is None.
    M.release_lease(bundle, "auditor", principal=P_AUDIT, run="AUD-1")
    M.acquire_lease(bundle, "auditor", principal=auth.LEGACY_ID, run="LEG-1")
    clock[0] = t0 + timedelta(minutes=40)
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {legacy_tok}", "X-AIWiki-Run": "LEG-1"}).status_code == 200
    assert M.active_lease(bundle, "auditor")["renewed_at"] == M._iso(t0 + timedelta(minutes=30))
    M.release_lease(bundle, "auditor", principal=auth.LEGACY_ID, run="LEG-1")
    clock[0] = t0
    M.acquire_lease(bundle, "auditor", principal=P_AUDIT, run="AUD-1")
    clock[0] = t0 + timedelta(minutes=30)

    # Matching auditor principal + X-AIWiki-Run renews ONLY the auditor lease (not maintainer).
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {aud_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert M.active_lease(bundle, "auditor")["renewed_at"] == M._iso(t0 + timedelta(minutes=30))
    assert M.active_lease(bundle, "auditor")["expires_at"] == M._iso(t0 + timedelta(minutes=75))
    assert M.active_lease(bundle, "maintainer")["renewed_at"] == M._iso(t0)

    # Advance to t0 + 60m (past original 45m TTL): GET /audit/backlog/triage renews again.
    clock[0] = t0 + timedelta(minutes=60)
    assert client.get("/audit/backlog/triage", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {aud_tok}", "X-AIWiki-Run": "AUD-1"}).status_code == 200
    assert M.active_lease(bundle, "auditor")["renewed_at"] == M._iso(t0 + timedelta(minutes=60))
    assert M.active_lease(bundle, "auditor")["expires_at"] == M._iso(t0 + timedelta(minutes=105))

    # Even when the same principal + run holds BOTH auditor and maintainer leases,
    # GET /audit/backlog renews ONLY the auditor lease (role="auditor").
    M.release_lease(bundle, "auditor", principal=P_AUDIT, run="AUD-1")
    t1 = t0 + timedelta(minutes=120)
    clock[0] = t1
    M.acquire_lease(bundle, "auditor", principal="human:owner", run="DUAL-1")
    M.acquire_lease(bundle, "maintainer", principal="human:owner", run="DUAL-1")
    clock[0] = t1 + timedelta(minutes=20)
    assert client.get("/audit/backlog", params={"bundle": "kb"},
                      headers={"Authorization": f"Bearer {owner_tok}", "X-AIWiki-Run": "DUAL-1"}).status_code == 200
    assert M.active_lease(bundle, "auditor")["renewed_at"] == M._iso(t1 + timedelta(minutes=20))
    assert M.active_lease(bundle, "maintainer")["renewed_at"] == M._iso(t1)


def test_review_cli_sends_run_header_on_backlog_reads_and_touches_review_json(tmp_path: Path, monkeypatch) -> None:
    """`review next` and `review triage next` send X-AIWiki-Run, and `review evidence` updates review.json mtime."""
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    (ws / ".ai-wiki").mkdir(parents=True)
    (ws / ".ai-wiki" / "workspace.json").write_text(json.dumps({"base_revision": "abc123"}), encoding="utf-8")
    (ws / "sources").mkdir()
    (ws / "sources" / ".hashes.yaml").write_text("{}\n", encoding="utf-8")
    (ws / "metrics").mkdir()
    (ws / "metrics" / "m.md").write_text("---\ntype: Metric\ntitle: M\nsources: []\n---\nBody\n", encoding="utf-8")

    run_id = "AUD-CLI-1"
    folder = review._folder(state_dir, run_id)
    maint._write(review._pointer(state_dir, "kb"), {"run": run_id, "bundle": "kb"})
    maint._write(folder / "review.json", {
        "run": run_id, "bundle": "kb", "workspace": str(ws), "max": 10,
        "taken": ["metrics/m.md"], "pending": {}, "submitted": [], "dropped": [],
        "concept_deadline": "2099-01-01T00:00:00Z", "deadline": "2099-01-01T00:00:00Z",
        "triage": {"max": 10, "taken": [], "pending": {}, "submitted": [], "dropped": [],
                   "unfetched": [], "entries": {}},
    })

    calls: list[tuple[str, str, str | None]] = []

    def fake_call(method, route, *, bundle=None, run=None, **kwargs):
        calls.append((method, route, run))
        if route == "/audit/backlog":
            return 200, {"revision": "abc123", "concepts": []}
        if route == "/audit/backlog/triage":
            return 200, {"epoch": "2026-10-01T00:00:00Z", "items": []}
        raise AssertionError(f"unexpected call: {method} {route}")

    monkeypatch.setattr(maint, "_call", fake_call)
    rec = folder / "review.json"
    old = time.time() - 2400
    os.utime(rec, (old, old))
    code1, _ = review.next_concept(state_dir, "kb")
    assert code1 == review.EMPTY
    assert time.time() - rec.stat().st_mtime < 10  # refreshed even on EMPTY after renewing server lease
    code2, _ = review.triage_next(state_dir, "kb")
    assert code2 == review.EMPTY
    assert ("GET", "/audit/backlog", run_id) in calls
    assert ("GET", "/audit/backlog/triage", run_id) in calls

    # Backdate review.json again and verify `review evidence` refreshes its mtime.
    os.utime(rec, (old, old))
    assert rec.stat().st_mtime == pytest.approx(old, abs=2)
    cfg = tmp_path / "maint.json"
    cfg.write_text("{}", encoding="utf-8")
    code3, _ = review.evidence(state_dir, "kb", "metrics/m.md", cfg)
    assert code3 == review.OK
    assert time.time() - rec.stat().st_mtime < 10


def test_maint_verbs_touch_run_json_and_update_prune_honor_lease_ttl(tmp_path: Path, monkeypatch) -> None:
    """`maint next` (resumed), `maint resolve`, and `maint add-evidence` refresh run.json mtime;
    `update._live` and `maint.prune_workspaces` honor 45m default and $AIWIKI_LEASE_TTL_S."""
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    state_dir = tmp_path / "state"
    ws = tmp_path / "ws"
    import hashlib

    s1_bytes = b"evidence body\n"
    s1_sha = hashlib.sha256(s1_bytes).hexdigest()
    (ws / ".ai-wiki" / "base" / "sources").mkdir(parents=True)
    (ws / ".ai-wiki" / "base" / "sources" / "s1.md").write_bytes(s1_bytes)
    (ws / "sources").mkdir()
    (ws / "sources" / "s1.md").write_bytes(s1_bytes)
    hashes_bytes = f"sources/s1.md: {s1_sha}\n".encode()
    (ws / "sources" / ".hashes.yaml").write_bytes(hashes_bytes)
    (ws / ".ai-wiki" / "workspace.json").write_text(
        json.dumps({
            "bundle": "kb", "base_revision": "abc123", "actor": None, "discard": None,
            "hashes": {"sources/s1.md": s1_sha, "sources/.hashes.yaml": hashlib.sha256(hashes_bytes).hexdigest()},
        }),
        encoding="utf-8",
    )

    run_id = "MAINT-CLI-1"
    rdir = maint.run_dir(state_dir, run_id)
    ptr = maint._pointer(state_dir, "kb")
    maint._write(ptr, {"run": run_id, "bundle": "kb"})
    maint._write(rdir / "run.json", {
        "run": run_id, "bundle": "kb", "workspace": str(ws), "max_items": 50,
        "deadline": "2099-01-01T00:00:00Z", "taken": ["it_aaaaaaaaaaaa"],
    })
    rec = rdir / "run.json"

    # 35m old is live under 45m default, but expired under AIWIKI_LEASE_TTL_S=1800; 55m old is expired under 45m.
    t35 = time.time() - 35 * 60
    os.utime(ptr, (t35, t35))
    os.utime(rec, (t35, t35))
    assert len(update._live([state_dir])) == 1
    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "1800")
    assert update._live([state_dir]) == []
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)

    t55 = time.time() - 55 * 60
    os.utime(ptr, (t55, t55))
    os.utime(rec, (t55, t55))
    assert update._live([state_dir]) == []

    # prune_workspaces honors AIWIKI_LEASE_TTL_S too (use an unpointed finished run).
    other = state_dir / "runs" / "finished-1"
    (other / "ws").mkdir(parents=True)
    (other / "run.json").write_text("{}", encoding="utf-8")
    for p in (other, other / "run.json", other / "ws"):
        os.utime(p, (t35, t35))
    assert maint.prune_workspaces(state_dir, "runs", keep=0)["removed"] == 0
    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "1800")
    assert maint.prune_workspaces(state_dir, "runs", keep=0)["removed"] == 1
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)

    # Stub server calls to verify resumed next_item, add_evidence, and resolve each refresh run.json mtime.
    from aiwiki.cli import workspace as ws_cli

    def fake_call(method, route, *, bundle=None, run=None, **kwargs):
        if route == "/maint/items/next":
            return 200, {
                "resumed": True, "ready": 1,
                "item": {"id": "it_aaaaaaaaaaaa", "topic_key": "t", "origin": {"kind": "repo"},
                         "priority": 40, "brief": "b", "attempts": {"started": 1, "counted": 0, "history": []}},
            }
        if route == "/maint/items/it_aaaaaaaaaaaa/files":
            return 200, {"ok": True}
        if route == "/maint/items/it_aaaaaaaaaaaa/resolve":
            return 200, {"id": "it_aaaaaaaaaaaa", "status": "skipped", "resolution": {"reason": "no_durable_knowledge"}}
        if route == "/maint/items":
            return 200, {"items": []}
        raise AssertionError(f"unexpected call: {method} {route}")

    monkeypatch.setattr(maint, "_call", fake_call)
    monkeypatch.setattr(ws_cli, "_item_evidence", lambda *_a, **_kw: ([], None))

    # 1. Resumed next_item
    os.utime(rec, (t55, t55))
    assert maint.next_item(state_dir, "kb")[0] == maint.OK
    assert time.time() - rec.stat().st_mtime < 10

    # 2. add_evidence (source:sources/s1.md)
    os.utime(rec, (t55, t55))
    cfg = tmp_path / "maint.json"
    cfg.write_text("{}", encoding="utf-8")
    assert maint.add_evidence(state_dir, "kb", "it_aaaaaaaaaaaa", "source:sources/s1.md", cfg)[0] == maint.OK
    assert time.time() - rec.stat().st_mtime < 10

    # 3. resolve (skip)
    os.utime(rec, (t55, t55))
    body = {"outcome": "skipped", "reason": "no_durable_knowledge"}
    assert maint.resolve(state_dir, "kb", "it_aaaaaaaaaaaa", body)[0] == maint.OK
    assert time.time() - rec.stat().st_mtime < 10


def test_watchdog_lease_ttl_matches_45m_and_env_override(monkeypatch) -> None:
    wd = _load_watchdog()
    monkeypatch.delenv("AIWIKI_LEASE_TTL_S", raising=False)
    assert wd.LEASE_TTL == timedelta(minutes=45)
    assert wd.lease_ttl() == timedelta(minutes=45)

    now = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    forged = {
        "renewed_at": wd.iso(now),
        "expires_at": wd.iso(now + timedelta(hours=3)),
    }
    assert wd.lease_until(forged, now) == now + timedelta(minutes=45)

    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "1800")
    assert wd.lease_until(forged, now) == now + timedelta(minutes=30)
    monkeypatch.setenv("AIWIKI_LEASE_TTL_S", "100")  # invalid (<600) -> fallback 45m
    assert wd.lease_until(forged, now) == now + timedelta(minutes=45)


def test_skills_document_45m_ttl_and_forbid_mid_loop_plain_text_early_exit() -> None:
    maint_md = (ROOT / "skills" / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    audit_md = (ROOT / "skills" / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    assert "45 min" in maint_md and "3 h" not in maint_md
    assert "45 min" in audit_md and "3 h" not in audit_md
    assert "plain-text" in maint_md.lower() and "tool call" in maint_md.lower()
    assert "plain-text" in audit_md.lower() and "tool call" in audit_md.lower()
