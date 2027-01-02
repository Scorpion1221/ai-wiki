"""Tests for worker 2 GiB memory relief: streaming viz.html and slim terminal item/job caches."""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from aiwiki.engine import render_viz as RV
from aiwiki.runtime import audit, curate
from aiwiki.service import attention, inbox, worker
from aiwiki.service import ingest as I
from aiwiki.service import maint_state as M
from aiwiki.service import triage as T


def _make_concept(
    bundle: Path,
    rel: str,
    *,
    title: str,
    body: str,
    status: str = "stable",
    sources: list[dict] | None = None,
) -> Path:
    path = bundle / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    src = sources or [{"id": "s1", "resource": "/sources/s1.md.source", "date": date(2027, 1, 2)}]
    fm = {
        "type": "Feature",
        "title": title,
        "description": "Test concept description.",
        "tags": ["memory", "viz"],
        "status": status,
        "generated": {"by": "process:test", "at": "2027-01-01T00:00:00Z"},
        "sources": src,
    }
    text = "---\n" + yaml.safe_dump(fm, sort_keys=False, allow_unicode=True) + f"---\n\n{body}\n"
    path.write_text(text, encoding="utf-8")
    return path


def _reference_viz_html(bundle: Path, bundle_name: str | None = None) -> tuple[str, int, int]:
    """Reference non-streaming HTML assembly matching 0.3.98 byte-for-byte."""
    concepts = RV._walk_concepts(bundle)
    graph = RV._build_graph(concepts, RV.bundle_okf_version(bundle))
    template = (RV._VIEWER_DIR / "viz.html").read_text(encoding="utf-8")
    css = (RV._VIEWER_DIR / "viz.css").read_text(encoding="utf-8")
    js = (RV._VIEWER_DIR / "viz.js").read_text(encoding="utf-8")
    name = bundle_name or bundle.resolve().name
    replacements = {
        "/*__VIZ_CSS__*/": css,
        "/*__VIZ_JS__*/": js,
        "__BUNDLE_NAME__": RV._script_json(name),
        "__BUNDLE_DATA__": RV._script_json(graph),
    }
    marker_re = re.compile("|".join(re.escape(m) for m in replacements))
    html = marker_re.sub(lambda match: replacements[match.group(0)], template)
    return html, len(concepts), len(graph["edges"])


def test_generate_visualization_streams_byte_identical_and_atomic(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "kb"
    bundle.mkdir()
    (bundle / "index.md").write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
    # Include CJK, 4-byte emoji, XSS breakouts, JS line separators, YAML dates, and marker-like strings.
    tricky = "中文 🚀 </script><script>&<>\u2028\u2029 /*__VIZ_JS__*/ __BUNDLE_DATA__ __BUNDLE_NAME__"
    _make_concept(
        bundle,
        "features/alpha.md",
        title=f"Alpha {tricky}",
        body=f"# Alpha\n\n{tricky}\nSee [Beta](/features/beta.md).\n",
    )
    _make_concept(
        bundle,
        "features/beta.md",
        title="Beta 中文 ✅",
        body="# Beta\n\n" + ("段落内容 & <tag> > end 🚀\n" * 4000),
    )

    # Verify YAML date scalar actually parsed as datetime.date so streaming encoder exercises _json_default.
    parsed_concepts = RV._walk_concepts(bundle)
    assert any(isinstance(s.get("date"), date) for c in parsed_concepts for s in c.sources)

    expected_html, expected_concepts, expected_edges = _reference_viz_html(bundle, bundle_name=tricky)
    expected_bytes = expected_html.encode("utf-8")

    # Spy on _script_json: streaming path must NOT call _script_json on the full graph dict.
    real_script_json = RV._script_json
    script_json_calls: list[object] = []

    def spy_script_json(value):
        script_json_calls.append(value)
        return real_script_json(value)

    monkeypatch.setattr(RV, "_script_json", spy_script_json)

    output = tmp_path / "out" / "viz.html"
    stats = RV.generate_visualization(bundle, output, bundle_name=tricky)

    assert stats == {
        "concepts": expected_concepts,
        "edges": expected_edges,
        "bytes": len(expected_bytes),
    }
    assert output.read_bytes() == expected_bytes
    assert not any(isinstance(arg, dict) and "nodes" in arg for arg in script_json_calls), (
        "generate_visualization should stream graph JSON instead of materializing _script_json(graph)"
    )
    # No leftover temporary files; permissions follow the actual process umask (not forced 0o600).
    assert [p.name for p in output.parent.iterdir()] == ["viz.html"]
    mode = stat.S_IMODE(output.stat().st_mode)
    assert mode & 0o400
    umask = os.umask(0o022)
    os.umask(umask)
    expected_mode = 0o666 & ~umask
    assert mode == expected_mode

    # Atomic failure safety: if serialization fails mid-write, existing viz.html is preserved and no .tmp remains.
    monkeypatch.setattr(RV, "_build_graph", lambda *_a, **_k: {"nodes": [], "edges": [], "bad": object()})
    with pytest.raises(TypeError):
        RV.generate_visualization(bundle, output, bundle_name="Broken")
    assert output.read_bytes() == expected_bytes
    assert [p.name for p in output.parent.iterdir()] == ["viz.html"]


def test_refresh_visualization_streams_bundle_name_without_read_text(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "repo"
    bundle = root / "knowledge"
    bundle.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "test@example.com"], check=True)
    (bundle / "index.md").write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
    _make_concept(bundle, "features/one.md", title="One", body="# One\n")

    viz = root / "viz.html"
    RV.generate_visualization(bundle, viz, bundle_name='Custom "Wiki" 中文')
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    monkeypatch.setenv("AIWIKI_VIZ_MIN_INTERVAL_S", "0")

    # Path.read_text must NEVER be called on viz.html during _refresh_visualization.
    real_read_text = Path.read_text

    def guarded_read_text(self: Path, *args, **kwargs):
        if self.resolve() == viz.resolve():
            raise AssertionError("viz.html must be streamed line-by-line, not loaded via Path.read_text()")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", guarded_read_text)

    res = curate._refresh_visualization(root, bundle)
    assert res is not None and res["path"] == "viz.html"
    assert 'window.BUNDLE_NAME = "Custom \\"Wiki\\" 中文";' in real_read_text(viz, encoding="utf-8")

    # Edge case 1: overlong line (>128 KiB) before window.BUNDLE_NAME on final line without trailing newline.
    viz.write_text(
        "<!-- " + ("x" * 150_000) + " -->\nwindow.BUNDLE_NAME = \"After Long Line\";",
        encoding="utf-8",
    )
    res2 = curate._refresh_visualization(root, bundle)
    assert res2 is not None
    assert 'window.BUNDLE_NAME = "After Long Line";' in real_read_text(viz, encoding="utf-8")

    # Edge case 2: huge single-line file without BUNDLE_NAME falls back to directory name cleanly.
    viz.write_text("window.BUNDLE = {" + ("a" * 150_000) + "};\n", encoding="utf-8")
    res3 = curate._refresh_visualization(root, bundle)
    assert res3 is not None
    assert f'window.BUNDLE_NAME = "{bundle.resolve().name}";' in real_read_text(viz, encoding="utf-8")

    # Edge case 3: invalid JSON or non-string JSON on BUNDLE_NAME line falls back gracefully without crashing.
    viz.write_text("window.BUNDLE_NAME = {not-json;\n", encoding="utf-8")
    res4 = curate._refresh_visualization(root, bundle)
    assert res4 is not None
    assert f'window.BUNDLE_NAME = "{bundle.resolve().name}";' in real_read_text(viz, encoding="utf-8")

    viz.write_text("window.BUNDLE_NAME = 12345;\n", encoding="utf-8")
    res5 = curate._refresh_visualization(root, bundle)
    assert res5 is not None
    assert f'window.BUNDLE_NAME = "{bundle.resolve().name}";' in real_read_text(viz, encoding="utf-8")


def _item_spec(topic: str, body: str, *, origin_kind: str = "issue", file_origin_kind: str = "issue") -> dict:
    return {
        "origin": {"kind": origin_kind, "identifier": topic, "extra_meta": "payload" * 50},
        "topic_key": topic,
        "priority": 60,
        "brief": f"Brief for {topic} " + ("detail " * 80),
        "files": [{
            "name": "evidence.md" if file_origin_kind != "attention" else "notice.md",
            "content_b64": base64.b64encode(body.encode()).decode(),
            "origin": {"kind": file_origin_kind, "identifier": topic},
        }],
    }


def test_maint_state_slims_terminal_items_and_hydrates_full_callers(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "kb"
    (bundle / ".okf" / "jobs").mkdir(parents=True)
    (bundle / "index.md").write_text('---\nokf_version: "0.2"\n---\n', encoding="utf-8")
    monkeypatch.setattr(M, "_RACY_NS", -1)
    with M._ITEM_CACHE_LOCK:
        M._ITEM_CACHE.clear()

    M.acquire_lease(bundle, "maintainer", principal="process:ai-wiki-maintainer", run="run-1")
    enq = M.enqueue(
        bundle,
        [
            _item_spec("topic:curated", "curated-v1"),
            _item_spec("topic:curated", "curated-v2"),  # merges into topic:curated -> creates versions[]
            _item_spec("topic:skipped-ev", "skipped-ev-body"),
            _item_spec("topic:skipped-noev", "notice-only", origin_kind="attention", file_origin_kind="attention"),
            _item_spec("topic:dup-ev", "dup-ev-body"),
            _item_spec("topic:admin-skip", "admin-skip-body"),
            _item_spec("topic:triage-reopened-closed", "triage-reopened-body"),
            _item_spec("topic:needs-human", "nh-body"),
            _item_spec("topic:ready-item", "ready-body"),
            _item_spec("topic:inprog-item", "inprog-body"),
        ],
        principal="process:ai-wiki-maintainer",
        run="run-1",
    )
    assert enq["created"] == 9 and enq["merged"] == 1
    by_topic = {}
    for row in M.list_items(bundle, limit=100)["items"]:
        by_topic[row["topic_key"]] = row

    curated_id = by_topic["topic:curated"]["id"]
    curated_v1_key = by_topic["topic:curated"]["item_key"]
    curated_v2_key = by_topic["topic:curated"]["versions"][0]["item_key"]
    skipped_ev_id = by_topic["topic:skipped-ev"]["id"]
    skipped_noev_id = by_topic["topic:skipped-noev"]["id"]
    dup_ev_id = by_topic["topic:dup-ev"]["id"]
    admin_skip_id = by_topic["topic:admin-skip"]["id"]
    triage_reopened_id = by_topic["topic:triage-reopened-closed"]["id"]
    nh_id = by_topic["topic:needs-human"]["id"]
    inprog_id = by_topic["topic:inprog-item"]["id"]

    # Transition items to each status.
    M.close_curated(
        bundle, [curated_id], job_id="job_curated", commit="abc123",
        principal="process:ai-wiki-maintainer", run="run-1",
    )

    def claim_and_close(target_id: str, body: dict) -> None:
        it = M._load(bundle, target_id)
        it.update(status="in_progress", current_run="run-1")
        M._save(bundle, it, M._now())
        M.resolve(bundle, target_id, body, principal="process:ai-wiki-maintainer", run="run-1")

    claim_and_close(skipped_ev_id, {"outcome": "skipped", "reason": "no_durable_knowledge", "note": "skip note"})
    claim_and_close(skipped_noev_id, {"outcome": "skipped", "reason": "insufficient_evidence"})
    claim_and_close(dup_ev_id, {"outcome": "duplicate", "reason": "duplicate_of:features/x.md", "note": "dup note"})
    M.admin_resolve(bundle, admin_skip_id, {"outcome": "skipped", "reason": "out_of_scope"}, principal="human:owner")

    # A triage-reopened item closed as skipped stays excluded from backlog and counted in summary.reopened.
    tr_it = M._load(bundle, triage_reopened_id)
    tr_it["triage"] = {"review": "tr_111111111111", "lead": "missed something", "brief": tr_it["brief"]}
    tr_it.update(status="in_progress", current_run="run-1")
    M._save(bundle, tr_it, M._now())
    M.resolve(
        bundle,
        triage_reopened_id,
        {
            "outcome": "skipped",
            "reason": "no_durable_knowledge",
            "note": "Explained in detail why claim 1 is already covered elsewhere.",
        },
        principal="process:ai-wiki-maintainer",
        run="run-1",
    )

    # Make needs_human with attempt_cap from an older build to verify _begin_run build_retry path.
    nh = M._load(bundle, nh_id)
    now_iso = M._iso(M._now())
    nh.update(
        status="needs_human",
        resolution={"outcome": "needs_human", "reason": "attempt_cap", "class": "internal", "at": now_iso},
        attempts={
            "started": 3,
            "counted": 3,
            "history": [{"run": "old", "class": "internal", "detail": "err", "at": now_iso, "build": "old-build"}],
        },
    )
    M._save(bundle, nh, M._now())

    # Put inprog_id in progress for run-1.
    inp = M._load(bundle, inprog_id)
    inp.update(status="in_progress", current_run="run-1")
    M._save(bundle, inp, M._now())

    # Populate _ITEM_CACHE via _items().
    scanned = {it["id"]: it for it in M._items(bundle)}
    assert len(scanned) == 9

    # Terminal non-needs_human items MUST be slimmed in _ITEM_CACHE (no files/brief/attempts).
    for tid in (curated_id, skipped_ev_id, skipped_noev_id, dup_ev_id, admin_skip_id, triage_reopened_id):
        cached = scanned[tid]
        assert cached.get("_slim") is True
        assert "files" not in cached
        assert "brief" not in cached
        assert "attempts" not in cached
    assert "resolution" not in scanned[curated_id]
    assert scanned[skipped_ev_id]["_has_evidence"] is True
    assert scanned[skipped_noev_id]["_has_evidence"] is False
    assert scanned[dup_ev_id]["_has_evidence"] is True
    assert isinstance(scanned[triage_reopened_id].get("triage"), dict)

    # Non-terminal and needs_human items MUST remain full.
    for fid in (nh_id, by_topic["topic:ready-item"]["id"], inprog_id):
        cached = scanned[fid]
        assert not cached.get("_slim")
        assert "files" in cached and "brief" in cached and "attempts" in cached

    # Dedupe works against both primary item_key and merged versions[].item_key of slimmed curated item.
    dedup = M.enqueue(
        bundle,
        [_item_spec("topic:curated", "curated-v1"), _item_spec("topic:curated", "curated-v2")],
        principal="process:ai-wiki-maintainer",
        run="run-1",
    )
    assert dedup["duplicate"] == 2 and dedup["created"] == 0
    assert {r["item_key"] for r in dedup["items"]} == {curated_v1_key, curated_v2_key}

    # list_items hydrates full items from disk with no _slim leakage and mutating them doesn't corrupt cache.
    listed = M.list_items(bundle, status="curated", limit=10)
    assert listed["shown"] == 1 and listed["total"] == 1
    curated_full = listed["items"][0]
    assert "_slim" not in curated_full
    assert len(curated_full["files"]) == 1
    assert curated_full["origin"]["extra_meta"] == "payload" * 50
    assert curated_full["resolution"]["job"] == "job_curated"
    curated_full["status"] = "mutated"
    assert M._items(bundle) and {i["id"]: i["status"] for i in M._items(bundle)}[curated_id] == "curated"

    # triage.backlog and triage.summary work identically on slimmed items and hydrate full entries.
    epoch = datetime(2026, 1, 1, tzinfo=UTC)
    tb = T.backlog(bundle, epoch=epoch, limit=20)
    assert tb["total"] == 2 and tb["shown"] == 2
    entries = {e["item"]: e for e in tb["items"]}
    assert set(entries) == {skipped_ev_id, dup_ev_id}
    assert entries[skipped_ev_id]["topic_key"] == "topic:skipped-ev"
    assert entries[skipped_ev_id]["reason"] == "no_durable_knowledge"
    assert entries[skipped_ev_id]["note"] == "skip note"
    assert len(entries[skipped_ev_id]["files"]) == 1 and entries[skipped_ev_id]["files"][0]["name"] == "evidence.md"
    assert entries[dup_ev_id]["duplicate_of"] == "features/x.md"

    st = M.status(bundle, triage=lambda items: T.summary(bundle, items, epoch=epoch))
    assert st["triage"]["backlog"] == 2
    assert st["triage"]["reopened"]["total"] == 1
    assert st["triage"]["reopened"]["open"] == 0
    assert st["items"]["curated"]["count"] == 1
    assert len(st["needs_human"]) == 1 and st["needs_human"][0]["topic_key"] == "topic:needs-human"

    # _begin_run handles slimmed curated items cleanly without KeyError on attempts, and retries needs_human.
    M.release_lease(bundle, "maintainer", principal="process:ai-wiki-maintainer", run="run-1")
    monkeypatch.setattr(M, "build", lambda: "new-build")
    acq = M.acquire_lease(bundle, "maintainer", principal="process:ai-wiki-maintainer", run="run-2")
    assert nh_id in acq["build_retry"]

    # Concurrency safety: if a slimmed item vanishes or is concurrently reopened to another status before hydration,
    # list_items re-checks the status/origin filter and triage.backlog skips cleanly.
    curated_path = M._item_dir(bundle, curated_id) / "item.json"
    real_read_item = M._read_item
    monkeypatch.setattr(M, "_read_item", lambda b, iid: None if iid == curated_id else real_read_item(b, iid))
    assert M.list_items(bundle, status="curated", limit=10)["items"] == []
    monkeypatch.setattr(
        M,
        "_read_item",
        lambda b, iid: {**real_read_item(b, iid), "status": "ready"} if iid == curated_id else real_read_item(b, iid),
    )
    assert M.list_items(bundle, status="curated", limit=10)["items"] == []
    monkeypatch.setattr(M, "_read_item", lambda b, iid: None if iid == skipped_ev_id else real_read_item(b, iid))
    tb_race = T.backlog(bundle, epoch=epoch, limit=20)
    assert [e["item"] for e in tb_race["items"]] == [dup_ev_id]
    assert curated_path.is_file()


def test_ingest_slims_terminal_jobs_and_hydrates_full_lookups(tmp_path: Path, monkeypatch) -> None:
    bundle = tmp_path / "kb"
    jobs_dir = bundle / ".okf" / "jobs"
    jobs_dir.mkdir(parents=True)
    monkeypatch.setattr(I, "_RACY_NS", -1)
    with I._JOB_CACHE_LOCK:
        I._JOB_CACHE.clear()

    old_ts = (datetime.now(UTC) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def write_job(stem: str, payload: dict) -> Path:
        p = jobs_dir / f"{stem}.json"
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    # 1. Done curate changeset with heavy bloat keys.
    cs_sha = "a" * 64
    write_job("cs_done_0001", {
        "id": "cs_done_0001",
        "kind": "ingest",
        "mode": "changeset",
        "status": "done",
        "principal": "process:ai-wiki-maintainer",
        "actor": "process:ai-wiki-maintainer",
        "run": "m-1",
        "created": recent_ts,
        "started": recent_ts,
        "finished": recent_ts,
        "commit": "1111111",
        "noop": False,
        "work_items": ["it_aaaaaaaaaaaa"],
        "concept_files": ["features/a.md"],
        "deprecated_files": [],
        "content_hashes": {"features/a.md": "h1"},
        "changeset_sha256": cs_sha,
        "deprecations": 1,
        "git": {"push": "ok", "stdout": "x" * 2000},
        "closeout": {"indexes": ["index.md"], "log": "log.md"},
        "normalizations": [{"path": "features/a.md", "detail": "y" * 2000}],
        "changed_files": ["features/a.md", "index.md"],
        "bookkeeping_preview": {"features/a.md": "z" * 2000},
        "source_snapshot": {"blob": "w" * 2000},
        "evidence": {"files": ["a"]},
        "service": {"version": "0.3.99"},
    })

    # 2. Done audit changeset with verified (note stripped) and unverified (note kept) reviews.
    write_job("aud_done_001", {
        "id": "aud_done_001",
        "kind": "audit",
        "mode": "changeset",
        "status": "done",
        "principal": "process:ai-wiki-auditor",
        "actor": "process:ai-wiki-auditor",
        "run": "a-1",
        "created": recent_ts,
        "started": recent_ts,
        "finished": recent_ts,
        "finished_ns": 100,
        "commit": "2222222",
        "reviews_requested": 2,
        "reviews": [
            {
                "path": "features/ok.md",
                "base": "b_ok",
                "content_hash": "c_ok",
                "verdict": "verified",
                "outcome": "verified",
                "run": "a-1",
                "note": "verbose verified note that should be dropped from cache",
            },
            {
                "path": "features/bad.md",
                "base": "b_bad",
                "content_hash": "c_bad",
                "verdict": "corrected",
                "outcome": "unverified",
                "downgrade": "D_NOVEL_TOKEN",
                "run": "a-1",
                "note": "must keep unverified refusal note",
            },
        ],
        "audit": {"status": "passed", "verified_concepts": ["features/ok.md"]},
        "git": {"push": "ok"},
        "closeout": {"log": "log.md"},
    })

    # 3. Legacy done ingest (for find_job_by_sha & pending_audits) + failed audit attempt.
    upload_sha = "b" * 64
    write_job("ing_legacy_1", {
        "id": "ing_legacy_1",
        "kind": "ingest",
        "status": "done",
        "sha256": upload_sha,
        "created": old_ts,
        "finished": old_ts,
        "via": "ingest",
        "submitter": "human:alice",
        "validation": {"status": "passed", "error_count": 0, "details": ["heavy"]},
        "concept_files": ["features/legacy.md"],
        "summary": "full legacy ingest summary",
        "git": {"commit": "3333333"},
    })
    write_job("aud_fail_001", {
        "id": "aud_fail_001",
        "kind": "audit",
        "parent_job": "ing_legacy_1",
        "status": "failed",
        "created": old_ts,
        "finished": old_ts,
        "error": "transient crash detail",
        "summary": "failed audit full summary",
    })

    # 4. Legacy done audit with verdict_missing (for find_audit_job _verdict_format_failure check).
    write_job("aud_vfmt_001", {
        "id": "aud_vfmt_001",
        "kind": "audit",
        "parent_job": "ing_parent_2",
        "status": "done",
        "created": old_ts,
        "finished": old_ts,
        "audit": {"reason": "verdict_missing", "raw_output": "huge log"},
        "summary": "full audit summary",
    })
    write_job("aud_vfmt_002", {
        "id": "aud_vfmt_002",
        "kind": "audit",
        "parent_job": "ing_parent_2",
        "status": "done",
        "created": recent_ts,
        "finished": recent_ts,
        "audit": {"reason": "verdict_missing", "raw_output": "huge log 2"},
        "summary": "full audit summary 2",
    })

    # 5. Done revert job + active running revert job + retryable failed intake job.
    write_job("rev_done_001", {
        "id": "rev_done_001",
        "kind": "revert",
        "status": "done",
        "created": recent_ts,
        "reverted": ["cs_old_reverted"],
        "changesets": [{"id": "cs_old_reverted"}],
        "git": {"heavy": "x" * 1000},
    })
    write_job("rev_run_0001", {
        "id": "rev_run_0001",
        "kind": "revert",
        "status": "running",
        "created": recent_ts,
        "changesets": [{"id": "cs_active_target"}],
    })
    write_job("intake_fail1", {
        "id": "intake_fail1",
        "kind": "intake",
        "status": "failed",
        "created": old_ts,
        "finished": old_ts,
        "item": "it_bbbbbbbbbbbb",
        "path": "sources/inbox/intake/doc.md",
        "attempt": 1,
        "failure": {"retryable": True, "retry_after_s": 0},
        "extra_payload": "must survive requeue",
    })

    # Populate _JOB_CACHE.
    scanned = {stem: job for stem, job in I._scan_job_entries(bundle)}

    # Terminal non-intake jobs are slimmed in cache.
    cs_cached = scanned["cs_done_0001"]
    assert cs_cached.get("_slim") is True
    dropped_keys = (
        "git", "closeout", "normalizations", "changed_files",
        "bookkeeping_preview", "source_snapshot", "evidence", "service",
    )
    for dropped in dropped_keys:
        assert dropped not in cs_cached
    assert cs_cached["content_hashes"] == {"features/a.md": "h1"}
    assert cs_cached["work_items"] == ["it_aaaaaaaaaaaa"]

    # Audit reviews keep unverified note and drop verified note.
    aud_cached = scanned["aud_done_001"]
    assert aud_cached.get("_slim") is True
    rev_by_path = {r["path"]: r for r in aud_cached["reviews"]}
    assert "note" not in rev_by_path["features/ok.md"]
    assert rev_by_path["features/bad.md"]["note"] == "must keep unverified refusal note"
    assert rev_by_path["features/bad.md"]["downgrade"] == "D_NOVEL_TOKEN"

    # Active jobs and intake jobs stay full.
    assert not scanned["rev_run_0001"].get("_slim")
    assert scanned["rev_run_0001"]["changesets"] == [{"id": "cs_active_target"}]
    assert not scanned["intake_fail1"].get("_slim")
    assert scanned["intake_fail1"]["extra_payload"] == "must survive requeue"

    # Full-job lookups MUST hydrate from disk (no _slim, bloat fields present, caller mutation safe).
    found_cs = I.find_changeset_job(bundle, "process:ai-wiki-maintainer", cs_sha)
    assert found_cs is not None and "_slim" not in found_cs
    assert found_cs["git"]["push"] == "ok" and found_cs["closeout"]["log"] == "log.md"
    found_cs["status"] = "mutated"
    assert I.find_changeset_job(bundle, "process:ai-wiki-maintainer", cs_sha)["status"] == "done"

    found_sha = I.find_job_by_sha(bundle, upload_sha)
    assert found_sha is not None and "_slim" not in found_sha
    assert found_sha["summary"] == "full legacy ingest summary"

    found_aud = I.find_audit_job(bundle, "ing_parent_2")
    assert found_aud is not None and "_slim" not in found_aud
    assert found_aud["summary"] == "full audit summary 2"

    pend = I.pending_audits(bundle, older_than_hours=24, limit=10)
    assert pend["total"] == 1 and pend["shown"] == 1
    p0 = pend["jobs"][0]
    assert "_slim" not in p0 and p0["summary"] == "full legacy ingest summary"
    assert len(p0["failed_audit_attempts"]) == 1
    assert "_slim" not in p0["failed_audit_attempts"][0]
    assert p0["failed_audit_attempts"][0]["summary"] == "failed audit full summary"

    # Downstream readers operate identically on slimmed cached jobs.
    assert I.reverted_by(bundle) == {"cs_old_reverted": "rev_done_001"}
    assert I.active_jobs(bundle) == ["rev_run_0001"]
    assert upload_sha in worker._known_shas(bundle)

    unv = attention.unverified_reviews(bundle)
    assert ("features/bad.md", "c_bad") in unv
    assert unv[("features/bad.md", "c_bad")]["note"] == "must keep unverified refusal note"
    assert ("features/ok.md", "c_ok") not in unv

    reviewed, _seeded, _corrected = audit.review_records(bundle)
    assert ("features/ok.md", "c_ok") in reviewed
    assert ("features/bad.md", "c_bad") in reviewed

    refs = audit.refusals(bundle, after=1)
    assert "features/bad.md" in refs and refs["features/bad.md"][0]["note"] == "must keep unverified refusal note"

    # pending_intakes requeues retryable failed intake without losing extra_payload.
    queued_intakes = inbox.pending_intakes(bundle)
    assert len(queued_intakes) == 1
    requeued_doc = json.loads(queued_intakes[0].read_text(encoding="utf-8"))
    assert requeued_doc["status"] == "queued" and requeued_doc["extra_payload"] == "must survive requeue"

    # audit.answers() reads content_hashes + work_items from slimmed curated changeset job.
    att_item_dir = bundle / ".okf" / "maint" / "items" / "it_aaaaaaaaaaaa"
    att_item_dir.mkdir(parents=True)
    (att_item_dir / "item.json").write_text(
        json.dumps({"id": "it_aaaaaaaaaaaa", "origin": {"kind": "attention", "path": "features/a.md"}}),
        encoding="utf-8",
    )
    assert ("features/a.md", "h1") in audit.answers(bundle, {"features/a.md"})

    # Corrupt job JSON with an unhashable status value (e.g. list) must not crash _scan_job_entries/_slim_job
    # or equality-based callers (changeset_jobs, reverted_by, _known_shas).
    write_job("corrupt_unhashable_status", {
        "id": "corrupt_unhashable_status",
        "kind": "ingest",
        "status": ["bad"],
    })
    rescanned = dict(I._scan_job_entries(bundle))
    assert "corrupt_unhashable_status" in rescanned and not rescanned["corrupt_unhashable_status"].get("_slim")
    assert I.reverted_by(bundle) == {"cs_old_reverted": "rev_done_001"}
    assert len(I.changeset_jobs(bundle)) == 2
    assert upload_sha in worker._known_shas(bundle)

    # _hydrate_job safely falls back without _slim if disk file vanishes/corrupts mid-lookup.
    real_read_job = I.read_job
    monkeypatch.setattr(I, "read_job", lambda b, jid: None if jid == "cs_done_0001" else real_read_job(b, jid))
    fallback = I.find_changeset_job(bundle, "process:ai-wiki-maintainer", cs_sha)
    assert fallback is not None and "_slim" not in fallback and fallback["id"] == "cs_done_0001"
    fallback["status"] = "mutated_fallback"
    assert I._JOB_CACHE[os.fspath(jobs_dir / "cs_done_0001.json")][1]["status"] == "done"
