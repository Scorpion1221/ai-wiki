"""Tests for the auditor scripted auto-verdict loop guard (0.3.91)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from aiwiki import skills
from aiwiki.cli import main as cli
from aiwiki.cli import maint, workspace
from aiwiki.cli import review as review_cli

ROOT = Path(__file__).resolve().parents[1]


def _seed_review_state(
    tmp_path: Path,
    *,
    run: str = "RUN-LOOP-1",
    bundle: str = "kb",
    human: bool = False,
    concepts: dict[str, str] | None = None,
    triage_items: dict[str, dict[str, str]] | None = None,
    taken_at: float | None = None,
    evidence_at: float | None = None,
) -> tuple[Path, Path, dict]:
    """Create a minimal local review run state + workspace on disk (no server needed for local verdict verbs)."""
    state_dir = tmp_path / "state"
    folder = review_cli._folder(state_dir, run)
    ws = folder / "ws"
    (ws / workspace.META / "base").mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict] = {}
    taken: list[str] = []
    for rel, body in (concepts or {}).items():
        (ws / rel).parent.mkdir(parents=True, exist_ok=True)
        (ws / rel).write_text(body, encoding="utf-8")
        base_file = ws / workspace.META / "base" / rel
        base_file.parent.mkdir(parents=True, exist_ok=True)
        base_file.write_text(body, encoding="utf-8")
        taken.append(rel)
        entry: dict = {"base": f"ch1:{'a' * 64}", "reason": "generation"}
        if taken_at is not None:
            entry["taken_at"] = taken_at
        if evidence_at is not None:
            entry["evidence_at"] = evidence_at
        entries[rel] = entry

    t_taken: list[str] = []
    t_entries: dict[str, dict] = {}
    for item, files in (triage_items or {}).items():
        t_taken.append(item)
        t_dir = folder / "triage" / item
        t_dir.mkdir(parents=True, exist_ok=True)
        file_map: dict[str, str] = {}
        for name, content in files.items():
            f = t_dir / name
            f.write_text(content, encoding="utf-8")
            file_map[name] = str(f)
        t_entry: dict = {"files": file_map}
        if taken_at is not None:
            t_entry["taken_at"] = taken_at
        t_entries[item] = t_entry

    state = {
        "run": run,
        "bundle": bundle,
        "human": human,
        "max": 100,
        "workspace": str(ws),
        "taken": taken,
        "entries": entries,
        "pending": {},
        "submitted": [],
        "dropped": [],
        "triage": {
            "max": 50,
            "taken": t_taken,
            "entries": t_entries,
            "pending": {},
            "submitted": [],
            "dropped": [],
            "unfetched": [],
            "pulled": False,
        },
    }
    review_cli._save(state_dir, state)
    maint._write(review_cli._pointer(state_dir, bundle), {"run": run, "bundle": bundle})
    return state_dir, ws, state


def _run_cli(capsys, *args: str) -> tuple[int, dict, str]:
    capsys.readouterr()
    try:
        code = cli.main([*args, "--json"])
    except SystemExit as exc:
        code = int(exc.code or 0)
    captured = capsys.readouterr()
    out = captured.out
    payload = json.loads(out[out.rfind("\n{\n") + 1:] if not out.startswith("{") else out)
    return code, payload, captured.err


def test_default_thresholds_and_subprocess_enforcement(tmp_path: Path) -> None:
    """Unpatched production CLI (subprocess without conftest fixtures) enforces the real default dwell thresholds."""
    now_ts = time.time()
    state_dir, _ws, _state = _seed_review_state(
        tmp_path,
        run="RUN-SUBPROC",
        concepts={"metrics/a.md": "---\ntype: Metric\ntitle: A\n---\nBody\n"},
        triage_items={"it_111111111111": {"a.md": "# Title\n"}},
        taken_at=now_ts,
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    proc_c = subprocess.run(
        [
            sys.executable, "-c",
            "from aiwiki.cli import review; "
            "assert review.CONCEPT_MIN_DWELL_S == 1.5; "
            "assert review.TRIAGE_MIN_DWELL_S == 1.0; "
            "assert review.NOTE_TEMPLATE_WARN_AT == 3; "
            "from aiwiki.cli.entry import main; import sys; "
            "raise SystemExit(main(['-b', 'kb', 'review', 'verdict', 'metrics/a.md', 'verified', "
            "'--note', 'checked S1', '--state-dir', sys.argv[1], '--json']))",
            str(state_dir),
        ],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc_c.returncode == 2, (proc_c.returncode, proc_c.stdout, proc_c.stderr)
    body_c = json.loads(proc_c.stdout)
    assert body_c["detail"]["code"] == "rapid_verdict_loop"
    assert body_c["detail"]["phase"] == "concept"
    assert "automated verdict loops are forbidden" in proc_c.stderr

    # Refresh triage taken_at right before invoking subprocess so proc_c startup time does not eat into 1.0s
    st = review_cli._load(state_dir, "kb")
    st["triage"]["entries"]["it_111111111111"]["taken_at"] = time.time()
    review_cli._save(state_dir, st)

    proc_t = subprocess.run(
        [
            sys.executable, "-c",
            "from aiwiki.cli.entry import main; import sys; "
            "raise SystemExit(main(['-b', 'kb', 'review', 'triage', 'verdict', 'it_111111111111', 'upheld', "
            "'--note', 'status only', '--state-dir', sys.argv[1], '--json']))",
            str(state_dir),
        ],
        env=env, capture_output=True, text=True, check=False,
    )
    assert proc_t.returncode == 2, (proc_t.returncode, proc_t.stdout, proc_t.stderr)
    body_t = json.loads(proc_t.stdout)
    assert body_t["detail"]["code"] == "rapid_verdict_loop"
    assert body_t["detail"]["phase"] == "triage"
    assert "automated verdict loops are forbidden" in proc_t.stderr


def test_concept_rapid_dwell_evidence_reset_and_workspace_preservation(tmp_path: Path, capsys, monkeypatch) -> None:
    """Rapid concept verdicts after next or evidence are refused without reverting edits or recording active_fault."""
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    t0 = 1_766_803_200.95  # fractional second to prove whole-second boundary precision
    clock = {"now": t0}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])

    state_dir, ws, _ = _seed_review_state(
        tmp_path,
        run="RUN-CONCEPT",
        concepts={"metrics/a.md": "---\ntype: Metric\ntitle: A\n---\nOriginal body.\n"},
        taken_at=t0,
    )

    # 0.15s after next (crossing a whole-second boundary .95 -> .10!) -> refused, edit NOT reverted, no active_fault
    (ws / "metrics/a.md").write_text("---\ntype: Metric\ntitle: A\n---\nNarrowed body.\n", encoding="utf-8")
    clock["now"] = t0 + 0.15
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed claim", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop" and res["detail"]["trigger"] == "item_dwell"
    assert "metrics/a.md" in err
    assert "Narrowed body." in (ws / "metrics/a.md").read_text(encoding="utf-8")
    saved = review_cli._load(state_dir, "kb")
    assert saved["pending"] == {} and saved.get("active_fault") is None
    assert saved["loop_guard"]["rapid_refusals"] == 1 and saved["loop_guard"]["concept_rapid_refusals"] == 1

    # 1.49s after next -> still refused
    clock["now"] = t0 + 1.49
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed claim", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop"

    # Simulate evidence() refreshing evidence_at at t=10.0s (as audit.py -> step.py does)
    saved = review_cli._load(state_dir, "kb")
    saved["entries"]["metrics/a.md"]["evidence_at"] = t0 + 10.0
    review_cli._save(state_dir, saved)

    # 0.4s after evidence_at (even though 10.4s after taken_at!) -> refused
    clock["now"] = t0 + 10.4
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed claim", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop" and res["detail"]["trigger"] == "item_dwell"

    # 1.5s after evidence_at -> accepted, workspace reverted cleanly
    clock["now"] = t0 + 11.5
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed claim", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1 and "warnings" not in res and err == ""
    assert "Original body." in (ws / "metrics/a.md").read_text(encoding="utf-8")


def test_inter_verdict_rapid_loop_vs_same_target_update_and_skew(tmp_path: Path, capsys, monkeypatch) -> None:
    """Pre-taking multiple concepts then verdicting them back-to-back in <1.5s is refused; updating the same
    target, negative clock skew, legacy state without timestamps, and --as-human runs all pass."""
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    t0 = 1_766_803_200.0
    clock = {"now": t0 + 20.0}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])

    state_dir, _ws, _ = _seed_review_state(
        tmp_path,
        run="RUN-INTER",
        concepts={
            "metrics/a.md": "---\ntype: Metric\ntitle: A\n---\nA\n",
            "metrics/b.md": "---\ntype: Metric\ntitle: B\n---\nB\n",
            "metrics/c.md": "---\ntype: Metric\ntitle: C\n---\nC\n",
        },
        taken_at=t0,
    )
    # Verdict A at t=20s -> succeeds
    code, _, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "verified",
        "--note", "S1 supports metric A", "--state-dir", str(state_dir),
    )
    assert code == 0

    # Re-verdict SAME target A at t=20.2s -> allowed (same target update)
    clock["now"] = t0 + 20.2
    code, _, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "verified",
        "--note", "S1 supports metric A (clarified)", "--state-dir", str(state_dir),
    )
    assert code == 0

    # Verdict DIFFERENT target B at t=20.5s (0.3s after last verdict, even though taken 20.5s ago) -> refused!
    clock["now"] = t0 + 20.5
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/b.md", "verified",
        "--note", "S2 supports metric B", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop"
    assert res["detail"]["trigger"] == "inter_verdict"

    # Wait 1.5s after last accepted verdict (20.2 + 1.5 = 21.7s) -> B succeeds
    clock["now"] = t0 + 21.7
    code, _, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/b.md", "verified",
        "--note", "S2 supports metric B", "--state-dir", str(state_dir),
    )
    assert code == 0

    # Negative clock skew (NTP step backward: now < taken_at) -> fails open
    clock["now"] = t0 - 5.0
    code, _, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/c.md", "verified",
        "--note", "S3 supports metric C", "--state-dir", str(state_dir),
    )
    assert code == 0

    # Legacy state without taken_at/evidence_at -> fails open
    legacy_dir, _, _ = _seed_review_state(
        tmp_path / "legacy",
        run="RUN-LEGACY",
        concepts={"metrics/x.md": "---\ntype: Metric\ntitle: X\n---\nX\n"},
        taken_at=None,
    )
    clock["now"] = t0
    code, _, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/x.md", "verified",
        "--note", "legacy run ok", "--state-dir", str(legacy_dir),
    )
    assert code == 0

    # --as-human run -> completely exempt from rapid dwell & template warnings
    human_dir, _, _ = _seed_review_state(
        tmp_path / "human",
        run="RUN-HUMAN",
        human=True,
        concepts={
            "hubs/h1.md": "---\ntype: Hub\ntitle: H1\n---\nH1\n",
            "hubs/h2.md": "---\ntype: Hub\ntitle: H2\n---\nH2\n",
            "hubs/h3.md": "---\ntype: Hub\ntitle: H3\n---\nH3\n",
        },
        taken_at=t0,
    )
    clock["now"] = t0
    for rel in ("hubs/h1.md", "hubs/h2.md", "hubs/h3.md"):
        code, res, err = _run_cli(
            capsys, "-b", "kb", "review", "verdict", rel, "verified",
            "--note", "owner reviewed hub links", "--state-dir", str(human_dir),
        )
        assert code == 0 and "warnings" not in res and err == ""


def test_triage_rapid_loop_guard(tmp_path: Path, capsys, monkeypatch) -> None:
    """Rapid triage verdicts (<1.0s from triage next or previous triage verdict) are refused with exit 2."""
    monkeypatch.setattr(review_cli, "TRIAGE_MIN_DWELL_S", 1.0)
    t0 = 1_766_803_200.90  # crosses second boundary on +0.25s
    clock = {"now": t0 + 0.25}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])

    state_dir, _, _ = _seed_review_state(
        tmp_path,
        run="RUN-TRIAGE",
        triage_items={
            "it_aaaaaaaaaaaa": {"a.md": "# Issue A\nstatus in_review -> done\n"},
            "it_bbbbbbbbbbbb": {"b.md": "# Issue B\nstatus in_review -> done\n"},
        },
        taken_at=t0,
    )
    # 0.25s after triage next -> refused (catches tri.py / ./tr / triage-status.py)
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_aaaaaaaaaaaa", "upheld",
        "--note", "status change only", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop"
    assert res["detail"]["phase"] == "triage" and res["detail"]["trigger"] == "item_dwell"
    assert "it_aaaaaaaaaaaa" in err
    saved = review_cli._load(state_dir, "kb")
    assert saved["triage"]["pending"] == {} and saved["loop_guard"]["triage_rapid_refusals"] == 1

    # 1.0s after triage next -> succeeds
    clock["now"] = t0 + 1.0
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_aaaaaaaaaaaa", "upheld",
        "--note", "Issue A only changed status", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1 and "warnings" not in res and err == ""

    # 0.4s later for different triage item -> refused (inter_verdict)
    clock["now"] = t0 + 1.4
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_bbbbbbbbbbbb", "upheld",
        "--note", "Issue B only changed status", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop"
    assert res["detail"]["trigger"] == "inter_verdict"

    # 1.0s after previous verdict -> succeeds
    clock["now"] = t0 + 2.0
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_bbbbbbbbbbbb", "upheld",
        "--note", "Issue B only changed status", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 2


def test_repeated_note_template_warning_and_end_summary(tmp_path: Path, capsys, monkeypatch) -> None:
    """Repeated normalized note templates (>=3 distinct targets) warn non-blockingly and surface in review end;
    clean runs omit loop_guard from review end."""
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    t0 = 1_766_803_200.0
    clock = {"now": t0 + 10.0}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])

    state_dir, _, _ = _seed_review_state(
        tmp_path,
        run="RUN-TPL",
        concepts={
            "metrics/c1.md": "---\ntype: Metric\ntitle: C1\n---\nC1\n",
            "metrics/c2.md": "---\ntype: Metric\ntitle: C2\n---\nC2\n",
            "metrics/c3.md": "---\ntype: Metric\ntitle: C3\n---\nC3\n",
        },
        taken_at=t0,
    )

    notes = [
        (
            "metrics/c1.md",
            "description中含524条的表述未在句内注明PROJ-10473；batch-2026-12-24-b88e-07的工单评论只能支持报告。",
        ),
        (
            "metrics/c2.md",
            "description中含16次的表述未在句内注明PROJ-6493；batch-2026-12-25-5d33-24的工单评论只能支持报告。",
        ),
        (
            "metrics/c3.md",
            "description中含2.5%的表述未在句内注明PROJ-10866；batch-2026-12-25-5d33-03的工单评论只能支持报告。",
        ),
    ]
    # 1st and 2nd -> no warning
    for idx, (rel, note) in enumerate(notes[:2]):
        clock["now"] = t0 + 10.0 + idx * 5.0
        code, res, err = _run_cli(
            capsys, "-b", "kb", "review", "verdict", rel, "unverified",
            "--note", note, "--state-dir", str(state_dir),
        )
        assert code == 0 and "warnings" not in res and err == ""

    # Re-recording c2 with same template does NOT count as 3rd distinct target
    clock["now"] = t0 + 18.0
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/c2.md", "unverified",
        "--note", notes[1][1], "--state-dir", str(state_dir),
    )
    assert code == 0 and "warnings" not in res and err == ""

    # 3rd distinct target with same normalized template -> non-blocking exit 0 + warnings + stderr
    clock["now"] = t0 + 25.0
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", notes[2][0], "unverified",
        "--note", notes[2][1], "--state-dir", str(state_dir),
    )
    assert code == 0 and len(res.get("warnings") or []) == 1
    assert "3x" in res["warnings"][0] and "warning:" in err.lower()

    # Check _loop_guard_summary output
    saved = review_cli._load(state_dir, "kb")
    summary = review_cli._loop_guard_summary(saved)
    assert summary is not None
    assert summary["templated_notes"] == 1
    assert summary["rapid_refusals"] == 0
    assert summary["repeated_templates"][0]["count"] == 3
    assert summary["repeated_templates"][0]["phase"] == "concept"
    assert "<ISSUE>" in summary["repeated_templates"][0]["template"]
    assert "<NUM>" in summary["repeated_templates"][0]["template"]

    # Clean state -> _loop_guard_summary returns None (omitted from review end)
    clean_dir, _, _ = _seed_review_state(
        tmp_path / "clean",
        run="RUN-CLEAN",
        concepts={"metrics/ok.md": "---\ntype: Metric\ntitle: OK\n---\nOK\n"},
        taken_at=t0,
    )
    assert review_cli._loop_guard_summary(review_cli._load(clean_dir, "kb")) is None


def test_review_end_surfaces_loop_guard_and_omits_when_clean(tmp_path: Path, capsys, monkeypatch) -> None:
    """`review end` includes `loop_guard` (with redacted template text) only when loop signals occurred."""
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    t0 = 1_766_803_200.0
    clock = {"now": t0 + 10.0}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])
    monkeypatch.setattr(maint, "_call", lambda method, path, **kw: (200, {"released": True, "total": 0}))

    # Clean run -> review end omits loop_guard
    clean_dir, _, _ = _seed_review_state(tmp_path / "clean-end", run="RUN-END-CLEAN", taken_at=t0)
    clean_state = review_cli._load(clean_dir, "kb")
    clean_state["concepts_done"] = "backlog_empty"
    clean_state["triage_done"] = "backlog_empty"
    review_cli._save(clean_dir, clean_state)
    code, end_clean, _ = _run_cli(
        capsys, "-b", "kb", "review", "end", "--run", "RUN-END-CLEAN", "--state-dir", str(clean_dir),
    )
    assert code == 0 and "loop_guard" not in end_clean

    # Triggered run: 1 rapid refusal + 3x repeated notes with hyphenated and non-hyphenated live-format secrets
    dirty_dir, _, _ = _seed_review_state(
        tmp_path / "dirty-end",
        run="RUN-END-DIRTY",
        concepts={
            "metrics/c1.md": "---\ntype: Metric\ntitle: C1\n---\nC1\n",
            "metrics/c2.md": "---\ntype: Metric\ntitle: C2\n---\nC2\n",
            "metrics/c3.md": "---\ntype: Metric\ntitle: C3\n---\nC3\n",
        },
        taken_at=t0,
    )
    clock["now"] = t0 + 0.2
    assert _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/c1.md", "unverified",
        "--note", "too fast", "--state-dir", str(dirty_dir),
    )[0] == 2
    slack_tok = "-".join(("xoxb", "1234567890", "1234567890", "AbCdEfGhIjKlMnOpQrStUvWx"))
    gh_tok = "ghp_" + "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    for idx, rel in enumerate(("metrics/c1.md", "metrics/c2.md", "metrics/c3.md")):
        clock["now"] = t0 + 10.0 + idx * 5.0
        assert _run_cli(
            capsys, "-b", "kb", "review", "verdict", rel, "unverified",
            "--note", f"leak {slack_tok} and {gh_tok} in PROJ-{100 + idx} without attribution",
            "--state-dir", str(dirty_dir),
        )[0] == 0

    # Verify secrets were redacted BEFORE persisting to review.json (loop_guard.templates/samples)
    raw_saved = review_cli._load(dirty_dir, "kb")
    lg_persisted = json.dumps(raw_saved["loop_guard"], ensure_ascii=False)
    for secret_part in (slack_tok, "AbCdEfGhIjKlMnOpQrStUvWx", gh_tok):
        assert secret_part not in lg_persisted
    assert "<redacted" in lg_persisted

    raw_saved["pending"] = {}
    raw_saved["concepts_done"] = "backlog_empty"
    raw_saved["triage_done"] = "backlog_empty"
    review_cli._save(dirty_dir, raw_saved)
    code, end_dirty, _ = _run_cli(
        capsys, "-b", "kb", "review", "end", "--run", "RUN-END-DIRTY", "--state-dir", str(dirty_dir),
    )
    assert code == 0 and "loop_guard" in end_dirty
    lg = end_dirty["loop_guard"]
    assert lg["rapid_refusals"] == 1 and lg["concept_rapid_refusals"] == 1
    assert lg["templated_notes"] == 1
    lg_json = json.dumps(lg, ensure_ascii=False)
    for secret_part in (slack_tok, "AbCdEfGhIjKlMnOpQrStUvWx", gh_tok):
        assert secret_part not in lg_json
    assert "<redacted" in lg_json

    # NOTE_TEMPLATE_WARN_AT <= 0 disables repeated_templates in _loop_guard_summary too
    monkeypatch.setattr(review_cli, "NOTE_TEMPLATE_WARN_AT", 0)
    disabled_summ = review_cli._loop_guard_summary(raw_saved)
    assert disabled_summ is not None and disabled_summ["repeated_templates"] == []


def test_stream_safety_merged_stderr_toon_stderr_triage_templates_and_linear_regex(
    tmp_path: Path, capsys, monkeypatch,
) -> None:
    """R1-02 & R1-03: `--json 2>&1` stays valid JSON on exit-2 rapid refusal and exit-0 template warning;
    non-`--json` TOON refusal mirrors to stderr when stdout is redirected; triage template warning works;
    `_note_template` runs in linear time on long hyphenated strings."""
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    # (1) `--json 2>&1` on rapid_verdict_loop refusal must remain valid single-object JSON (no stderr prefix)
    sd_rapid, _, _ = _seed_review_state(
        tmp_path / "merged-rapid",
        run="RUN-MERGED-RAPID",
        concepts={"metrics/a.md": "---\ntype: Metric\ntitle: A\n---\nA\n"},
        taken_at=time.time(),
    )
    proc_merged_refusal = subprocess.run(
        [
            sys.executable, "-c",
            "from aiwiki.cli.entry import main; import sys; "
            "raise SystemExit(main(['-b', 'kb', 'review', 'verdict', 'metrics/a.md', 'verified', "
            "'--note', 'fast', '--state-dir', sys.argv[1], '--json']))",
            str(sd_rapid),
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
    )
    assert proc_merged_refusal.returncode == 2
    parsed_refusal = json.loads(proc_merged_refusal.stdout)
    assert parsed_refusal["detail"]["code"] == "rapid_verdict_loop"

    # (2) Non-`--json` TOON refusal mirrors to stderr when stdout is /dev/null (as `./tr >/dev/null` does)
    st_r = review_cli._load(sd_rapid, "kb")
    st_r["entries"]["metrics/a.md"]["taken_at"] = time.time()
    review_cli._save(sd_rapid, st_r)
    proc_toon = subprocess.run(
        [
            sys.executable, "-c",
            "from aiwiki.cli.entry import main; import sys; "
            "raise SystemExit(main(['-b', 'kb', 'review', 'verdict', 'metrics/a.md', 'verified', "
            "'--note', 'fast', '--state-dir', sys.argv[1]]))",
            str(sd_rapid),
        ],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, check=False,
    )
    assert proc_toon.returncode == 2
    assert "automated verdict loops are forbidden" in proc_toon.stderr

    # (3) `--json 2>&1` on exit-0 repeated-template warning stays valid JSON (and triage template warning fires)
    t_old = time.time() - 60.0
    sd_tpl, _, _ = _seed_review_state(
        tmp_path / "merged-tpl",
        run="RUN-MERGED-TPL",
        triage_items={
            "it_111111111111": {"a.md": "# A\n"},
            "it_222222222222": {"b.md": "# B\n"},
            "it_333333333333": {"c.md": "# C\n"},
        },
        taken_at=t_old,
    )
    # Seed 2 prior triage verdicts with the same template, then invoke 3rd via subprocess with stderr=STDOUT
    st_tpl = review_cli._load(sd_tpl, "kb")
    for iid in ("it_111111111111", "it_222222222222"):
        review_cli._record_verdict_telemetry(st_tpl, phase="triage", target=iid, note="仅有状态变更，无新增结论。")
    st_tpl["loop_guard"]["last_verdict"]["triage"]["at"] = t_old
    review_cli._save(sd_tpl, st_tpl)

    proc_merged_warn = subprocess.run(
        [
            sys.executable, "-c",
            "from aiwiki.cli.entry import main; import sys; "
            "raise SystemExit(main(['-b', 'kb', 'review', 'triage', 'verdict', 'it_333333333333', 'upheld', "
            "'--note', '仅有状态变更，无新增结论。', '--state-dir', sys.argv[1], '--json']))",
            str(sd_tpl),
        ],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=False,
    )
    assert proc_merged_warn.returncode == 0
    parsed_warn = json.loads(proc_merged_warn.stdout)
    assert len(parsed_warn.get("warnings") or []) == 1 and "3x" in parsed_warn["warnings"][0]

    # (4) Separate stderr on triage 3rd template warning DOES emit warning to stderr
    monkeypatch.setattr(review_cli, "TRIAGE_MIN_DWELL_S", 1.0)
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t_old + 100.0)
    code, res_t, err_t = _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_333333333333", "upheld",
        "--note", "仅有状态变更，无新增结论。", "--state-dir", str(sd_tpl),
    )
    assert code == 0 and len(res_t.get("warnings") or []) == 1 and "warning:" in err_t.lower()

    # (5) Linear-time regex guard across every rule in _NOTE_TEMPLATE_RULES (no quadratic backtracking)
    for sample in ("a-" * 5000 + "end", "batch-" * 5000 + "end"):
        start_m = time.monotonic()
        text = sample
        for pattern, placeholder in review_cli._NOTE_TEMPLATE_RULES:
            text = pattern.sub(placeholder, text)
        elapsed_m = time.monotonic() - start_m
        assert elapsed_m < 0.2 and text.endswith("end"), f"slow _NOTE_TEMPLATE_RULES: {elapsed_m:.3f}s"
    assert review_cli._note_template("metrics/foo-bar.md checked on 2026-12-27") == "<PATH> checked on <DATE>"


def test_next_evidence_and_triage_next_persist_loop_guard_timestamps(tmp_path: Path, capsys, monkeypatch) -> None:
    """Real `review next`, `review evidence`, and `review triage next` persist `taken_at` and `evidence_at`."""
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    monkeypatch.setattr(review_cli, "TRIAGE_MIN_DWELL_S", 1.0)
    clock = {"now": 1_766_803_500.0}
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: clock["now"])

    state_dir, ws, _ = _seed_review_state(tmp_path, run="RUN-PERSIST")
    concept_rel = "metrics/live.md"
    concept_text = "---\ntype: Metric\ntitle: Live\nsources: []\n---\nBody.\n"
    (ws / concept_rel).parent.mkdir(parents=True, exist_ok=True)
    (ws / concept_rel).write_text(concept_text, encoding="utf-8")
    (ws / workspace.META / "base" / concept_rel).parent.mkdir(parents=True, exist_ok=True)
    (ws / workspace.META / "base" / concept_rel).write_text(concept_text, encoding="utf-8")
    (ws / workspace.META / "workspace.json").write_text(
        json.dumps({"bundle": "kb", "base_revision": "rev1", "actor": None, "hashes": {}, "discard": None}),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        review_cli, "_backlog",
        lambda bundle, run=None: {
            "revision": "rev1",
            "concepts": [{"path": concept_rel, "base": "ch1:" + "b" * 64, "reason": "generation", "sources": []}],
        },
    )
    code, taken, _ = _run_cli(capsys, "-b", "kb", "review", "next", "--state-dir", str(state_dir))
    assert code == 0 and taken["path"] == concept_rel
    saved = review_cli._load(state_dir, "kb")
    assert saved["entries"][concept_rel]["taken_at"] == pytest.approx(1_766_803_500.0)

    # Immediately calling verdict after review next -> refused
    clock["now"] = 1_766_803_500.3
    assert _run_cli(
        capsys, "-b", "kb", "review", "verdict", concept_rel, "verified",
        "--note", "too fast after next", "--state-dir", str(state_dir),
    )[0] == 2

    # Calling review evidence at +5.0s refreshes evidence_at -> verdict at +5.3s is refused
    clock["now"] = 1_766_803_505.0
    cfg = tmp_path / "maint.json"
    cfg.write_text("{}", encoding="utf-8")
    code, ev, _ = _run_cli(
        capsys, "-b", "kb", "review", "evidence", concept_rel,
        "--config", str(cfg), "--state-dir", str(state_dir),
    )
    assert code == 0 and ev["path"] == concept_rel
    saved = review_cli._load(state_dir, "kb")
    assert saved["entries"][concept_rel]["evidence_at"] == pytest.approx(1_766_803_505.0)
    clock["now"] = 1_766_803_505.3
    assert _run_cli(
        capsys, "-b", "kb", "review", "verdict", concept_rel, "verified",
        "--note", "too fast after evidence", "--state-dir", str(state_dir),
    )[0] == 2

    # Triage next persists taken_at -> immediate triage verdict is refused
    clock["now"] = 1_766_803_600.0
    triage_bytes = b"# Item 1\nstatus done\n"
    import hashlib
    sha = hashlib.sha256(triage_bytes).hexdigest()
    monkeypatch.setattr(
        review_cli, "_triage_backlog",
        lambda bundle, limit=1000, run=None: {
            "items": [{
                "item": "it_123456789abc",
                "topic_key": "issue:T-1",
                "origin": "issue",
                "status": "skipped",
                "reason": "no_durable_knowledge",
                "files": [{"name": "a.md", "bytes": len(triage_bytes), "sha256": sha}],
            }],
        },
    )
    monkeypatch.setattr(cli, "_http", lambda method, path, **kw: (200, {}, triage_bytes))
    code, t_taken, _ = _run_cli(capsys, "-b", "kb", "review", "triage", "next", "--state-dir", str(state_dir))
    assert code == 0 and t_taken["item"] == "it_123456789abc"
    saved = review_cli._load(state_dir, "kb")
    assert saved["triage"]["entries"]["it_123456789abc"]["taken_at"] == pytest.approx(1_766_803_600.0)
    clock["now"] = 1_766_803_600.2
    assert _run_cli(
        capsys, "-b", "kb", "review", "triage", "verdict", "it_123456789abc", "upheld",
        "--note", "too fast triage", "--state-dir", str(state_dir),
    )[0] == 2


def test_auditor_skill_forbids_scripted_auto_verdict_loops(tmp_path: Path) -> None:
    """Installed ai-wiki-auditor/SKILL.md forbids while/for/regex auto-verdict loops while keeping <= 265 lines."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}
    auditor_md = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    assert len(auditor_md.splitlines()) <= 265
    flat = " ".join(auditor_md.split())
    assert "while" in flat and "for" in flat
    assert "automated verdict loop" in flat.lower() or "auto-verdict" in flat.lower()
    assert "review verdict" in flat and "review triage verdict" in flat
    # Verify prohibition exists in §3, §3.6, and §6
    sec3 = auditor_md.split("## 3. The review loop", 1)[1].split("### 3.1", 1)[0]
    sec36 = auditor_md.split("### 3.6 Triage review", 1)[1].split("## 4.", 1)[0]
    sec6 = auditor_md.split("## 6. Hard prohibitions", 1)[1]
    assert "while" in sec3 and "review verdict" in sec3
    assert "review triage verdict" in sec36 and ("loop" in sec36.lower() or "script" in sec36.lower())
    assert "loop" in sec6.lower() and "verdict" in sec6.lower()
