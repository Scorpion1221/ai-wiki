"""Tests for auditor description-narrowing skill alignment and local `review verdict corrected` narrowing pre-check."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from aiwiki import skills
from aiwiki.cli import main as cli
from aiwiki.cli import maint, workspace
from aiwiki.cli import review as review_cli
from aiwiki.engine import bookkeeping


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_review_run(
    tmp_path: Path,
    *,
    run: str = "RUN-NARROW",
    concepts: dict[str, str],
    sources: dict[str, str] | None = None,
    write_hashes: bool = True,
    taken_at: float = 1_766_800_000.0,
    as_human: bool = False,
) -> tuple[Path, Path]:
    state_dir = tmp_path / "state"
    run_dir = review_cli._folder(state_dir, run)
    ws = run_dir / "ws"
    base_dir = ws / workspace.META / "base"
    base_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    if sources:
        for rel, text in sources.items():
            target = ws / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            raw = text.encode("utf-8")
            target.write_bytes(raw)
            hashes[rel] = _sha256_bytes(raw)
        if write_hashes:
            ledger = ws / "sources" / ".hashes.yaml"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(
                "".join(f"{rel}: {digest}\n" for rel, digest in sorted(hashes.items())),
                encoding="utf-8",
            )
    entries = {}
    for rel, text in concepts.items():
        raw = text.encode("utf-8")
        for root in (ws, base_dir):
            p = root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
        entries[rel] = {"base": "basehash", "reason": "generation", "taken_at": taken_at}
    review_cli._save(state_dir, {
        "run": run,
        "bundle": "kb",
        "workspace": str(ws),
        "mode": "external",
        "human": as_human,
        "max": 100,
        "deadline": "2099-01-01T00:00:00Z",
        "concept_deadline": "2099-01-01T00:00:00Z",
        "taken": list(concepts),
        "entries": entries,
        "pending": {},
        "submitted": [],
        "dropped": [],
        "dry_run": [],
        "triage": {
            "max": 0, "taken": [], "entries": {}, "pending": {}, "submitted": [], "dropped": [], "unfetched": [],
        },
    })
    maint._write(review_cli._pointer(state_dir, "kb"), {"run": run, "bundle": "kb"})
    return state_dir, ws


def _run_cli(capsys, *argv: str) -> tuple[int, dict, str]:
    code = cli.main([*argv, "--json"]) if "--json" not in argv else cli.main(list(argv))
    captured = capsys.readouterr()
    return code, json.loads(captured.out), captured.err


BASE_CONCEPT = """---
type: Metric
title: "Checkout conversion reading (reported by WAIO-10312)"
description: "据 WAIO-10312 数分 agent 自报：12 月首付 8,437 笔。降幅约 77% 对应消耗减少。"
tags:
- metrics
status: stable
generated: {by: process:ai-wiki-maintainer, at: 2026-12-26T00:00:00Z}
stale_after: 2027-01-25
sources:
- id: s1
  resource: ../sources/s1.md.source
---
# Summary

据 WAIO-10312 数分 agent 报告：12 月首付 8,437 笔；降幅约 77% 对应消耗减少，样本不证明因果。[^s1]

[^s1]: sources/s1.md.source
"""

BASE_SOURCE = "WAIO-10312 comment: 12-20 window had 8,437 first-paid orders, 77% spend drop, cohort_id=us_web_2026.\n"


def test_auditor_skill_aligns_description_narrowing_with_writer_contract(tmp_path: Path) -> None:
    """2026-12-27 (0.3.93): `description` is NOT in SERVICE_KEYS['review'] and must not be placed
    unconditionally in the §3.3 Unverified list; auditor must narrow description via `corrected` when
    the body/cited sources already support bounded facts."""
    assert "description" not in bookkeeping.SERVICE_KEYS["review"]

    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    assert len(auditor.splitlines()) <= 265

    signals = " ".join(
        auditor.split("- okf-knowledge-curator's Signals", 1)[1].split("\n- **`type: Hub`", 1)[0].split()
    )
    # Old contradicting phrasing must be gone.
    assert "a `description` past the body's latest state or its evidence boundary" not in signals
    # New aligned rule must explicitly allow narrowing `description` via `corrected`.
    assert "`description`" in signals and "not writer-restored" in signals
    assert "narrow `description` via `corrected`" in signals
    assert "+20%" in signals
    # Unverified list still keeps undated stale_after and retired/superseded concepts.
    unv_part = signals.split("Unverified,", 1)[1]
    assert "`stale_after`" in unv_part and "retired" in unv_part

    verdict_sec = " ".join(auditor.split("### 3.4 Record a verdict", 1)[1].split("\n### 3.5 ", 1)[0].split())
    assert "`description`" in verdict_sec
    assert "exit `2`" in verdict_sec and "keeping your edit" in verdict_sec


def test_description_narrowing_within_bounds_passes_and_reverts_workspace(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    edited = BASE_CONCEPT.replace(
        "降幅约 77% 对应消耗减少。",
        "据报降幅约 77% 对应消耗减少。",
    )
    (ws / "metrics/a.md").write_text(edited, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "added attribution to second sentence in description",
        "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1 and err == ""
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == BASE_CONCEPT


def test_description_growth_past_20_percent_is_refused_locally_without_reverting(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    # Grow description by >20%
    overlong = BASE_CONCEPT.replace(
        "降幅约 77% 对应消耗减少。",
        "据 WAIO-10312 数分 agent 报告，降幅约 77% 对应消耗减少，但该观察窗口样本不证明任何因果结论。",
    )
    (ws / "metrics/a.md").write_text(overlong, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed description", "--state-dir", str(state_dir),
    )
    assert code == 2, res
    assert res["detail"]["code"] == "correction_would_downgrade"
    assert res["detail"]["downgrade"] == "D_GROWTH"
    fields = res["detail"]["fields"]
    assert fields and fields[0]["field"] == "description"
    assert fields[0]["after_len"] > fields[0]["max_len"] >= fields[0]["before_len"]
    # Edit MUST remain in workspace so auditor can trim and retry; no active_fault recorded.
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == overlong
    saved = review_cli._load(state_dir, "kb")
    assert saved["pending"] == {} and saved.get("active_fault") is None
    assert "D_GROWTH" in err and "description" in err

    # Trimming to stay within +20% immediately succeeds on retry.
    trimmed = BASE_CONCEPT.replace("降幅约 77% 对应消耗减少。", "据报降幅约 77% 对应消耗减少。")
    (ws / "metrics/a.md").write_text(trimmed, encoding="utf-8")
    code2, res2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "trimmed description attribution within 20%", "--state-dir", str(state_dir),
    )
    assert code2 == 0 and res2["pending"] == 1
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == BASE_CONCEPT


def test_novel_token_checked_against_cited_sources_and_fails_open_without_ledger(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        write_hashes=True,
        taken_at=t0,
    )
    # 1) Token present in cited frozen source (`us_web_2026`) is accepted.
    from_source = BASE_CONCEPT.replace("12 月首付", "us_web_2026")
    (ws / "metrics/a.md").write_text(from_source, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "bounded to us_web_2026 from S1", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1

    # 2) Token absent from concept AND cited frozen sources (`99.4%`) is refused locally.
    novel = BASE_CONCEPT.replace("77%", "99.4%")
    (ws / "metrics/a.md").write_text(novel, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "changed number", "--state-dir", str(state_dir),
    )
    assert code == 2
    assert res["detail"]["code"] == "correction_would_downgrade"
    assert res["detail"]["downgrade"] == "D_NOVEL_TOKEN"
    assert "99.4" in res["detail"]["novel_tokens"]
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == novel
    assert "D_NOVEL_TOKEN" in err

    # 3) Without sources/.hashes.yaml on a concept citing local sources: D_NOVEL_TOKEN fails open,
    #    but D_GROWTH is STILL caught!
    state2, ws2 = _make_review_run(
        tmp_path / "no-ledger",
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        write_hashes=False,
        taken_at=t0,
    )
    (ws2 / "metrics/a.md").write_text(novel, encoding="utf-8")
    code_open, res_open, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "fail open without ledger", "--state-dir", str(state2),
    )
    assert code_open == 0 and res_open["pending"] == 1

    # Even without ledger, D_GROWTH (plus novel token) must still be refused!
    both = novel.replace(
        "降幅约 99.4% 对应消耗减少。",
        "据 WAIO-10312 报告，降幅约 99.4% 对应消耗减少且不证明因果结论。",
    )
    (ws2 / "metrics/a.md").write_text(both, encoding="utf-8")
    code_grow, res_grow, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "grew too much", "--state-dir", str(state2),
    )
    assert code_grow == 2 and res_grow["detail"]["downgrade"] == "D_GROWTH"


def test_new_link_caveat_removed_and_restored_only_are_refused_locally(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )

    # 1) D_NEW_LINK
    new_link = BASE_CONCEPT.replace("样本不证明因果。", "见 [other](other.md)，不证明因果。")
    (ws / "metrics/a.md").write_text(new_link, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "added link", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_NEW_LINK" and "other.md" in res["detail"]["new_links"]

    # 2) D_CAVEAT_REMOVED (dropped hedge while keeping bounded claim)
    dropped_hedge = BASE_CONCEPT.replace("，样本不证明因果。", "。")
    (ws / "metrics/a.md").write_text(dropped_hedge, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "dropped hedge", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_CAVEAT_REMOVED" and res["detail"]["hedge"]

    # 3) D_RESTORED: editing ONLY title
    title_only = BASE_CONCEPT.replace("Checkout conversion reading", "Narrowed reading")
    (ws / "metrics/a.md").write_text(title_only, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "edited title only", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_RESTORED" and "title" in res["detail"]["restored_keys"]

    # 4) D_RESTORED: moving stale_after LATER
    stale_later = BASE_CONCEPT.replace("stale_after: 2027-01-25", "stale_after: 2027-03-01")
    (ws / "metrics/a.md").write_text(stale_later, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "pushed stale_after later", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_RESTORED"

    # 5) Moving stale_after EARLIER is allowed (narrows freshness)!
    stale_earlier = BASE_CONCEPT.replace("stale_after: 2027-01-25", "stale_after: 2027-01-10")
    (ws / "metrics/a.md").write_text(stale_earlier, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "shortened stale_after", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1


def test_invalid_yaml_and_secret_redaction_refused_locally(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )

    # 1) Unquoted colon in description breaks YAML
    bad_yaml = BASE_CONCEPT.replace(
        'description: "据 WAIO-10312 数分 agent 自报：12 月首付 8,437 笔。降幅约 77% 对应消耗减少。"',
        "description: 据 WAIO-10312: 未加引号冒号",
    )
    (ws / "metrics/a.md").write_text(bad_yaml, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "broken yaml", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "correction_invalid_okf"
    assert isinstance(res["detail"].get("line"), int) and "quote" in (res["detail"].get("hint") or "").lower()
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == bad_yaml
    assert "yaml" in err.lower() or "quote" in err.lower()

    # 2) Secret pasted into correction is refused without echoing the secret
    fake_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    with_secret = BASE_CONCEPT.replace("12 月首付 8,437 笔", fake_secret)
    (ws / "metrics/a.md").write_text(with_secret, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "leaked secret", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "correction_secret_detected"
    assert fake_secret not in json.dumps(res) and fake_secret not in err
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == with_secret


def test_hub_derived_target_tokens_allowed_only_for_hub(tmp_path: Path, capsys, monkeypatch) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    target_doc = """---
type: Feature
title: "Checkout Feature"
description: "Feature summary."
tags: [checkout]
status: stable
generated: {by: process:ai-wiki-maintainer, at: 2026-12-26T00:00:00Z}
sources: []
---
# Summary

Feature introduces `checkout_entry_v2` gate.
"""
    hub_doc = """---
type: Hub
title: "Checkout Hub"
description: "Navigation hub for checkout concepts."
tags: [hub]
status: stable
generated: {by: process:ai-wiki-maintainer, at: 2026-12-26T00:00:00Z}
sources:
- id: f1
  kind: derived
  resource: ../features/checkout.md
---
# Summary

See [Checkout Feature](../features/checkout.md).
"""
    non_hub_doc = hub_doc.replace("type: Hub", "type: Feature").replace("Checkout Hub", "Checkout Overview")
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={
            "hubs/checkout.md": hub_doc,
            "features/overview.md": non_hub_doc,
            "features/checkout.md": target_doc,
        },
        sources={},
        taken_at=t0,
    )
    # Hub can use token from stable non-Hub derived target (`checkout_entry_v2`).
    hub_edit = hub_doc.replace("Navigation hub for checkout concepts.", "Hub covering checkout_entry_v2.")
    (ws / "hubs/checkout.md").write_text(hub_edit, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "hubs/checkout.md", "corrected",
        "--note", "narrowed hub description using derived target token", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1

    # Non-Hub citing `kind: derived` does NOT gain tokens from derived target -> D_NOVEL_TOKEN!
    non_hub_edit = non_hub_doc.replace("Navigation hub for checkout concepts.", "Overview of checkout_entry_v2.")
    (ws / "features/overview.md").write_text(non_hub_edit, encoding="utf-8")
    code2, res2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "features/overview.md", "corrected",
        "--note", "used derived token on non-Hub", "--state-dir", str(state_dir),
    )
    assert code2 == 2 and res2["detail"]["downgrade"] == "D_NOVEL_TOKEN"


def test_rapid_loop_guard_precedes_narrowing_preflight(tmp_path: Path, capsys, monkeypatch) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "CONCEPT_MIN_DWELL_S", 1.5)
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 0.2)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    overlong = BASE_CONCEPT.replace(
        "降幅约 77% 对应消耗减少。",
        "据 WAIO-10312 数分 agent 报告，降幅约 77% 对应消耗减少，但样本不证明因果结论。",
    )
    (ws / "metrics/a.md").write_text(overlong, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "too fast and too long", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["code"] == "rapid_verdict_loop"
    assert (ws / "metrics/a.md").read_text(encoding="utf-8") == overlong


def test_body_growth_and_key_widening_refused_locally(tmp_path: Path, capsys, monkeypatch) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    grown_body = BASE_CONCEPT + "\n" + ("补充说明文字。" * 25) + "\n"
    (ws / "metrics/a.md").write_text(grown_body, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "grew body", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_GROWTH"
    assert any(f["field"] == "body" for f in res["detail"]["fields"])

    added_tag = BASE_CONCEPT.replace("- metrics\n", "- metrics\n- extra\n")
    (ws / "metrics/a.md").write_text(added_tag, encoding="utf-8")
    code2, res2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "added tag", "--state-dir", str(state_dir),
    )
    assert code2 == 2 and res2["detail"]["downgrade"] == "D_GROWTH"
    assert any(f["field"] == "tags" for f in res2["detail"]["fields"])


def test_exact_20_percent_boundary_and_mixed_title_desc_edit(tmp_path: Path, capsys, monkeypatch) -> None:
    """Exact max_len (<= 1.2x) passes; max_len + 1 fails; editing both title and description is NOT D_RESTORED."""
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    short_doc = BASE_CONCEPT.replace(
        'description: "据 WAIO-10312 数分 agent 自报：12 月首付 8,437 笔。降幅约 77% 对应消耗减少。"',
        'description: "abcdefghij"',  # len = 10 -> max_len = 12
    )
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": short_doc},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    # 12 chars == 1.2 * 10 -> accepted
    (ws / "metrics/a.md").write_text(short_doc.replace("abcdefghij", "abcdefghijkl"), encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "exact 20%", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1

    # 13 chars > 1.2 * 10 -> refused (D_GROWTH, before_len=10, after_len=13, max_len=12)
    (ws / "metrics/a.md").write_text(short_doc.replace("abcdefghij", "abcdefghijklm"), encoding="utf-8")
    code2, res2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "1 char over", "--state-dir", str(state_dir),
    )
    assert code2 == 2 and res2["detail"]["downgrade"] == "D_GROWTH"
    assert res2["detail"]["fields"] == [{"field": "description", "before_len": 10, "after_len": 13, "max_len": 12}]

    # Exact 1.2x body boundary passes (len=10 -> 12 accepted; len=10 -> 13 refused).
    short_body_doc = short_doc.split("---\n", 2)[0] + "---\n" + short_doc.split("---\n", 2)[1] + "---\nabcdefghij\n"
    state_b, ws_b = _make_review_run(
        tmp_path / "body-edge",
        concepts={"metrics/b.md": short_body_doc},
        sources={"sources/s1.md.source": BASE_SOURCE},
        taken_at=t0,
    )
    (ws_b / "metrics/b.md").write_text(short_body_doc.replace("\nabcdefghij\n", "\nabcdefghijkl\n"), encoding="utf-8")
    code_b1, res_b1, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/b.md", "corrected",
        "--note", "exact 20% body", "--state-dir", str(state_b),
    )
    assert code_b1 == 0 and res_b1["pending"] == 1
    (ws_b / "metrics/b.md").write_text(short_body_doc.replace("\nabcdefghij\n", "\nabcdefghijklm\n"), encoding="utf-8")
    code_b2, res_b2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/b.md", "corrected",
        "--note", "1 char over body", "--state-dir", str(state_b),
    )
    assert code_b2 == 2 and res_b2["detail"]["downgrade"] == "D_GROWTH"
    assert res_b2["detail"]["fields"] == [{"field": "body", "before_len": 10, "after_len": 13, "max_len": 12}]

    # Editing BOTH title (writer-restored) AND description (editable narrowing) is NOT D_RESTORED (matches writer).
    both = short_doc.replace("Checkout conversion reading", "Other title").replace("abcdefghij", "abcdef")
    (ws / "metrics/a.md").write_text(both, encoding="utf-8")
    code3, res3, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "edited title and narrowed description", "--state-dir", str(state_dir),
    )
    assert code3 == 0 and res3["pending"] == 1


def test_missing_recorded_source_fails_open_on_novel_token_and_stderr_same_stream_guard(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        write_hashes=True,
        taken_at=t0,
    )
    # Remove the recorded frozen source file locally -> D_NOVEL_TOKEN must fail open, D_GROWTH still blocks.
    (ws / "sources/s1.md.source").unlink()
    novel = BASE_CONCEPT.replace("77%", "99.4%")
    (ws / "metrics/a.md").write_text(novel, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "missing local source fails open", "--state-dir", str(state_dir),
    )
    assert code == 0 and res["pending"] == 1

    # Same-stream guard suppresses duplicate stderr output when stdout and stderr share a stream.
    monkeypatch.setattr(maint, "_same_stream", lambda *_a: True)
    overlong = BASE_CONCEPT.replace(
        "降幅约 77% 对应消耗减少。",
        "据 WAIO-10312 数分 agent 报告，降幅约 77% 对应消耗减少，但该观察窗口样本不证明任何因果结论。",
    )
    (ws / "metrics/a.md").write_text(overlong, encoding="utf-8")
    code2, res2, err2 = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "same stream test", "--state-dir", str(state_dir),
    )
    assert code2 == 2 and res2["detail"]["downgrade"] == "D_GROWTH" and err2 == ""


def test_end_to_end_local_refusal_then_trim_commits_cleanly_on_writer(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """After local D_GROWTH refusal, trimming description passes both CLI pre-check and real writer evaluate_review."""
    from datetime import UTC, datetime

    from aiwiki.runtime import audit as runtime_audit
    from aiwiki.runtime import changeset

    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": BASE_CONCEPT},
        sources={"sources/s1.md.source": BASE_SOURCE},
        write_hashes=True,
        taken_at=t0,
    )
    # 1. Overlong edit is caught locally before submit.
    overlong = BASE_CONCEPT.replace(
        "降幅约 77% 对应消耗减少。",
        "据 WAIO-10312 数分 agent 报告，降幅约 77% 对应消耗减少，但该观察窗口样本不证明任何因果结论。",
    )
    (ws / "metrics/a.md").write_text(overlong, encoding="utf-8")
    code, res, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "narrowed description", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_GROWTH"

    # 2. Trim within +20% and retry -> accepted locally.
    trimmed = BASE_CONCEPT.replace("降幅约 77% 对应消耗减少。", "据报降幅约 77% 对应消耗减少。")
    (ws / "metrics/a.md").write_text(trimmed, encoding="utf-8")
    code2, res2, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "trimmed attribution in description", "--state-dir", str(state_dir),
    )
    assert code2 == 0 and res2["pending"] == 1

    # 3. Feed the recorded pending payload into the real writer evaluate_review -> lands as `corrected`, zero downgrade.
    (ws / "SCHEMA.md").write_text("# Schema\n", encoding="utf-8")
    (ws / "purpose.md").write_text("# Purpose\n", encoding="utf-8")
    saved = review_cli._load(state_dir, "kb")
    pending_rec = saved["pending"]["metrics/a.md"]
    req = {
        "schema": "ai-wiki.changeset/v1",
        "kind": "audit",
        "base_revision": "a" * 40,
        "run": "RUN-NARROW",
        "reviews": [{
            "path": "metrics/a.md",
            "base": changeset.content_hash(BASE_CONCEPT),
            "verdict": pending_rec["verdict"],
            "note": pending_rec["note"],
            "content": pending_rec["content"],
        }],
    }
    scope = {"metrics/a.md": {"path": "metrics/a.md", "reason": "generation", "base": req["reviews"][0]["base"]}}
    judged = runtime_audit.evaluate_review(
        ws,
        req,
        actor="process:ai-wiki-auditor",
        now=datetime(2026, 12, 27, 13, 0, tzinfo=UTC),
        scope=scope,
        auditors=frozenset({"process:ai-wiki-auditor"}),
    )
    assert judged["status"] == "would_apply", judged
    assert judged["reviews"][0]["outcome"] == "corrected"
    assert "downgrade" not in judged["reviews"][0]
    assert "据报降幅约 77% 对应消耗减少。" in judged["files"]["metrics/a.md"]


def test_r1_fixes_non_string_keys_confidence_raise_and_novel_token_shortcircuit(
    tmp_path: Path, capsys, monkeypatch
) -> None:
    """Regression tests for R1-1 (non-string YAML keys & mixed-key frozen dicts), R1-2 (confidence
    raise diagnostic), and R1-3 (short-circuiting D_NOVEL_TOKEN scan at 8 hits)."""
    from aiwiki.runtime import audit as runtime_audit

    t0 = 1_766_800_000.0
    monkeypatch.setattr(review_cli, "_clock_ts", lambda: t0 + 10.0)
    conf_doc = BASE_CONCEPT.replace("status: stable\n", "status: stable\nconfidence: medium\n")
    state_dir, ws = _make_review_run(
        tmp_path,
        concepts={"metrics/a.md": conf_doc},
        sources={"sources/s1.md.source": BASE_SOURCE},
        write_hashes=True,
        taken_at=t0,
    )

    # R1-2: raising confidence: medium -> high must NOT report bogus char growth ("6 to 4 chars").
    raised = conf_doc.replace("confidence: medium", "confidence: high")
    (ws / "metrics/a.md").write_text(raised, encoding="utf-8")
    code, res, err = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "raised confidence", "--state-dir", str(state_dir),
    )
    assert code == 2 and res["detail"]["downgrade"] == "D_GROWTH"
    assert res["detail"]["fields"] == [{"field": "confidence", "reason": "widened"}]
    assert "grew from" not in res["error"] and "revert the widened field" in res["error"]
    assert "grew from" not in err

    # R1-1a: non-string YAML frontmatter keys (bool `true:` and date `2027-01-25:` already in before)
    # must return exit 2 cleanly (never TypeError in sorted() or json.dumps()).
    for extra_key, expected_field in (("true: note\n", "True"), ("2027-01-25: note\n", "2027-01-25")):
        with_non_str = conf_doc.replace("status: stable\n", f"status: stable\n{extra_key}")
        (ws / "metrics/a.md").write_text(with_non_str, encoding="utf-8")
        code_k, res_k, _ = _run_cli(
            capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
            "--note", f"non-string key {expected_field}", "--state-dir", str(state_dir),
        )
        assert code_k == 2 and res_k["detail"]["downgrade"] == "D_GROWTH", res_k
        assert res_k["detail"]["fields"] == [{"field": expected_field, "reason": "widened"}]

    # R1-1b: mixed int/str mapping inside a writer-restored key (`sources:`) must return exit 2
    # (`correction_invalid_okf`) rather than crashing with TypeError in bookkeeping.substantive_change.
    mixed_frozen = conf_doc.replace(
        "sources:\n- id: s1\n  resource: ../sources/s1.md.source\n",
        "sources:\n  1: a\n  b: c\n",
    )
    (ws / "metrics/a.md").write_text(mixed_frozen, encoding="utf-8")
    code_m, res_m, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "mixed key frozen dict", "--state-dir", str(state_dir),
    )
    assert code_m == 2 and res_m["detail"]["code"] == "correction_invalid_okf", res_m

    # R1-3: D_NOVEL_TOKEN stops scanning `known` after 8 novel hits.
    extra_tokens = " ".join(f"novel_tok_{i:02d}" for i in range(20))
    many_novel = conf_doc.replace("样本不证明因果。", f"{extra_tokens}，样本不证明因果。")
    (ws / "metrics/a.md").write_text(many_novel, encoding="utf-8")
    real_known = runtime_audit._known
    calls_against_known = 0

    def counting_known(tok: str, text: str) -> bool:
        nonlocal calls_against_known
        if BASE_SOURCE in text:
            calls_against_known += 1
        return real_known(tok, text)

    monkeypatch.setattr(runtime_audit, "_known", counting_known)
    code_n, res_n, _ = _run_cli(
        capsys, "-b", "kb", "review", "verdict", "metrics/a.md", "corrected",
        "--note", "20 novel tokens", "--state-dir", str(state_dir),
    )
    assert code_n == 2 and res_n["detail"]["downgrade"] == "D_NOVEL_TOKEN"
    assert len(res_n["detail"]["novel_tokens"]) == 8
    assert calls_against_known == 8
