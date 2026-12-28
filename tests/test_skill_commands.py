"""The curating maintainer's skill and prompts name only real CLI verbs and flags (design §13 W13).

An agent runs these texts verbatim, so a renamed verb or flag would fail a scheduled run; each
command is walked through the CLI's own parser tree instead of a copy of it.
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
from pathlib import Path

import pytest

from aiwiki import skills
from aiwiki.cli import main as cli
from aiwiki.cli import review
from aiwiki.maint import issue_delta

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "ai-wiki-curating-maintainer" / "SKILL.md"
AUDITOR = ROOT / "skills" / "ai-wiki-auditor" / "SKILL.md"
PROMPT = ROOT / "docs" / "prompts" / "shadow-autopilot-prompt.md"
TEXTS = (SKILL, AUDITOR, ROOT / "skills" / "okf-knowledge-curator" / "SKILL.md", *sorted(PROMPT.parent.glob("*.md")),
         ROOT / "docs" / "external-agents.md", ROOT / "docs" / "final-cutover-runbook.md")
SPAN = re.compile(r"`(ai-wiki [^`]+)`")
END = re.compile(r"\s(?:[|;>]|&&|2>)\s|\s#\s")  # a pipe, chain, redirect or shell comment ends a command


@pytest.fixture
def root(monkeypatch) -> argparse.ArgumentParser:
    """The root parser ``ai-wiki`` builds, captured before it parses anything."""
    built = []

    def capture(self, *_args, **_kwargs):
        built.append(self)
        raise SystemExit(0)

    monkeypatch.setattr(cli._AxiParser, "parse_args", capture)
    with pytest.raises(SystemExit):
        cli.main(["health"])
    return built[0]


def commands(text: str) -> list[str]:
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith("ai-wiki ")]
    spans = [" ".join(span.split()) for span in SPAN.findall(text)]
    return [END.split(command)[0] for command in lines + spans]


def resolve(root: argparse.ArgumentParser, command: str) -> tuple[str, list[str]]:
    """The verb path a command reaches and its unknown ``--flags``; fails on an unknown verb."""
    words, parser, path = shlex.split(command)[1:], root, []
    if len(words) == 1 and words[0] in cli._VERSION_FLAGS:  # `ai-wiki --version`: answered before argparse
        return "--version", []
    while True:
        if words[:1] == ["-b"]:
            words = words[2:]
            continue
        verbs = next((action.choices for action in parser._actions
                      if isinstance(action, argparse._SubParsersAction)), None)
        if verbs is None:
            break
        assert words and words[0] in verbs, f"{command}: no verb {words[:1]} under {' '.join(path) or 'ai-wiki'}"
        parser, path, words = verbs[words[0]], [*path, words[0]], words[1:]
    flags = {word.strip("[]").split("=")[0] for word in words if word.strip("[]").startswith("--")}
    return " ".join(path), sorted(flags - set(parser._option_string_actions))


@pytest.mark.parametrize("text", TEXTS, ids=lambda path: path.relative_to(ROOT).as_posix())
def test_every_command_resolves_to_a_real_verb_and_flags(root, text: Path) -> None:
    for command in commands(text.read_text(encoding="utf-8")):
        verb, unknown = resolve(root, command)
        assert not unknown, f"{text.name}: {command!r} passes {unknown} that ai-wiki {verb} does not take"


def test_the_skill_covers_the_whole_loop(root) -> None:
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\nname: ai-wiki-curating-maintainer\n")
    # A budget, not a style rule: the whole skill is loaded into every maintainer run. 2026-10-10
    # took it from 220 to 230 for the issue-comment attribution rule and the `--deadline` parameter;
    # 2026-10-24 (0.3.4) to 250: the self-update preflight left 229/230, no room for the next small fix.
    # 2026-11-01 (0.3.9) to 260: the batch rule of §3.1 (one changeset curates several items).
    # 2026-11-04 (0.3.14) to 270: the pre-validate self-check of the auditor's top four refusals.
    # 2026-11-21 (0.3.41) to 280: capped-target sibling triage, pre-skip check, no backlog skip loosening, title bounds.
    # 2026-11-30 (0.3.46) to 300: repo behavior boundaries are durable; narrow attention items instead of parking.
    # 2026-12-01 (0.3.48) to 305: sub-issue triage durability and active-topic out_of_scope alignment.
    # 2026-12-09 (0.3.60) to 310: multi-file repo duplicate_of full-coverage and >=12 cap new-boundary sibling rule.
    assert len(text.splitlines()) <= 310
    verbs = {resolve(root, command)[0] for command in commands(text)}
    assert {"doctor", "maint begin", "maint next", "maint skip", "maint split", "maint add-evidence",
            "concept new", "validate", "propose", "workspace pull", "maint park", "maint end"} <= verbs


def test_the_auditor_skill_covers_its_loop_and_never_curates(root) -> None:
    text = AUDITOR.read_text(encoding="utf-8")
    assert text.startswith("---\nname: ai-wiki-auditor\n")
    # A budget, loaded into every audit run. 2026-10-24 (0.3.4) took it from 200 to 220: the
    # self-update preflight left 199/200, no room for the next small fix. 2026-11-01 to 230: the
    # Signals check of §3.3 (aliases, stale_after, supersession) left 226/220.
    # 2026-11-21 (0.3.41) to 240: reason: correction convergence rule (§3.1) and single-pass narrowing (§3.4).
    # 2026-11-22 (0.3.44) to 245: align alias audit rule with curator Signals and prevent alias-only churn (§3.3).
    # 2026-12-01 (0.3.48) to 255: exclude transient process chatter and same-incident per-endpoint alert cards (§3.6).
    # 2026-12-03 (0.3.52) to 265: type: Hub derived_concept evidence and navigation audit rule (§3.2–§3.4).
    assert len(text.splitlines()) <= 265
    verbs = {resolve(root, command)[0] for command in commands(text)}
    assert verbs == {"update", "skill", "--version", "doctor", "review begin", "review next", "review evidence",
                     "review verdict", "review submit", "review triage next", "review triage verdict",
                     "review triage submit", "review end"}
    prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    assert "ai-wiki-auditor" in prompt and not {resolve(root, command)[0] for command in commands(prompt)} - verbs


def test_the_auditor_run_budget_is_the_prompt_max_alone() -> None:
    """2026-11-13/14: three audit runs begun with --max 100 stopped after 20 concepts, the agent
    citing the skill's "at most 20". The skill names no count of its own: `review next` ends the
    loop (exit 10 or 11), and the prompt's max is the one number."""
    text = AUDITOR.read_text(encoding="utf-8")
    preamble = " ".join(text.split("## 1.", 1)[0].split())
    # What the skill says `max` is: no number of its own, once the exit codes it names are set aside.
    said = re.search(r"`max` \((.*?)\), `triage_max`", preamble)[1]
    # The CLI's own deadline and triage reserve may be named, as the CLI sets them (0.3.32 hard-coded "2-hour"
    # here, so a deadline change could leave the skill saying the old one); any other number is the agent's own.
    deadline = f"{review.DEADLINE_S // 60}-minute deadline"
    reserve = f"last {review.TRIAGE_RESERVE_S // 60} minutes"
    assert deadline in said and reserve in said, said
    cli_facts = rf"`[^`]*`|\b{deadline}\b|\b{reserve}\b|§\d+\.\d+"
    assert "never a count or clock of your own" in said and not re.search(r"\d", re.sub(cli_facts, "", said))
    assert not re.search(r"\bat most \d+ concepts\b", " ".join(text.split())), "the phrasing behind 2026-11-13/14"
    prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    assert re.search(r'^max=\d+', prompt, re.M) and '--max "$max"' in AUDITOR.read_text(encoding="utf-8")


def test_the_curator_signals_date_every_time_bound_type_and_never_undated_evidence() -> None:
    curator = ROOT / "skills" / "okf-knowledge-curator"
    text = curator.joinpath("SKILL.md").read_text(encoding="utf-8")
    signals = " ".join(text.split("## Signals", 1)[1].split("\n## ", 1)[0].split())
    taxonomy = curator.joinpath("assets", "templates", "SCHEMA.md").read_text(encoding="utf-8")
    monetization = re.search(r"^\| (Monetization[^|]*?) \|", taxonomy, re.M)[1].split(", ")
    for kind in ("Metric", "Experiment", *monetization):
        assert f"`{kind}`" in signals, f"Signals: stale_after is required on {kind} too"
    # A declared date reads fresh, the default never does: undated evidence must not buy freshness.
    assert "curation day" not in signals and "no date gets no `stale_after`" in signals
    # A description is read without its footnotes: no state past what its evidence proves.
    assert "a state only a comment reports stays out of it" in signals


def test_the_shadow_prompt_config_is_what_the_collectors_read() -> None:
    text = PROMPT.read_text(encoding="utf-8")
    config = json.loads(re.search(r"```json\n(.*?)```", text, re.S)[1])

    # Production's legacy issue delta skips only issues carrying this prefix, not the shadow's own.
    assert re.search(r"multica issue metadata set \S+ --key (\w+)", text)[1].startswith(
        issue_delta.MAINTENANCE_METADATA_PREFIX)

    assert config["audits"] == {"resubmit": False}  # the shadow's audits are the admin cron's
    repos, issues = config["repos"], config["issues"]
    assert repos["root"] and repos["registry"] == "multica"
    assert repos["priority_prefixes"] == ["tasks", "memory", "docs/solutions"]
    assert set(repos["branch_overrides"].values()) == {"master"}
    assert set(repos["required_remotes"]) <= set(repos["branch_overrides"])
    assert issues["autopilot"] and len(issues["exclude_agents"]) == 2


def test_the_production_prompt_keeps_the_legacy_parameters_and_leaves_audits_to_the_auditor() -> None:
    production = (PROMPT.parent / "production-autopilot-prompt.md").read_text(encoding="utf-8")
    config = json.loads(re.search(r"```json\n(.*?)```", production, re.S)[1])
    shadow = json.loads(re.search(r"```json\n(.*?)```", PROMPT.read_text(encoding="utf-8"), re.S)[1])

    assert config["repos"] == shadow["repos"]  # the workspace parameters the legacy production prompt passed
    assert config["audits"] == {"resubmit": False}  # the external auditor owns audits
    assert config["issues"]["autopilot"] == shadow["issues"]["autopilot"]  # updated in place, same id
    # Neither maintainer, the auditor nor the retired shadow is ever a source.
    assert {"1dcccd34-e9e4-48c7-a0a3-32c061d4c284", "8e0c0dce-e7e7-4ac0-a0fc-2461bc7aa9e3",
            "c10a1e06-8255-42ce-9b52-266aef42f2a6"} == set(config["issues"]["exclude_agents"])
    assert config["issues"]["exclude_parent_issues"] == ["01a236ea-3606-72b7-a33e-8a8d529ff57c"]
    assert (
        re.search(r"^bundle=solvely-wiki\b", production, re.M)
        and re.search(r"^max_items=150\b", production, re.M)
        and re.search(r"^deadline=150m\b", production, re.M)
        and "最长约 2.5 小时" in production
        and "最长约 4 小时" not in production
    )
    assert "共 6 轮" in production and "04:00" in production and "22:00" in production
    assert "--format md" in SKILL.read_text(encoding="utf-8")  # the verbatim report opens the comment


def _section(text: str, heading: str, stop_prefix: str) -> str:
    body = text.split(heading, 1)[1]
    assert stop_prefix in body, f"{stop_prefix!r} not found after {heading!r}"
    return " ".join(body.split(stop_prefix, 1)[0].split())


def test_installed_maintainer_and_curator_skills_guard_capped_triage_and_title_boundaries(tmp_path: Path) -> None:
    """2026-11-21 (0.3.41): 8-source capped duplicate_of misses (75-87% overturns), bulk skip
    loosening under backlog pressure, and protected-title overstatements (51% of hard unverified)."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    skip_bullet = _section(maint, "### 3.2 Triage", "\n- Too large for one pass")
    capped_clause = _section(skip_bullet, "When the evidence adds durable knowledge it lacks", "A changed value")
    assert "12 or more sources (`too_many_sources`)" in capped_clause
    assert "its body is past 20000 characters (`body_too_long`)" in capped_clause
    assert "dated sibling concept (`<topic>-<reading>-<date>`)" in capped_clause
    assert "instead of marking `duplicate_of`" in capped_clause
    assert "Code Review or QA round" in capped_clause
    assert "telemetry caveats" in capped_clause and "acceptance results" in capped_clause

    preskip_clause = _section(skip_bullet, "Before `no_durable_knowledge` or `out_of_scope`", "Never loosen skip")
    assert "check every frozen file against existing concept(s)" in preskip_clause
    assert "telemetry caveats" in preskip_clause and "deferred findings" in preskip_clause
    assert "acceptance results" in preskip_clause

    queue_clause = skip_bullet.split("Never loosen skip", 1)[1]
    assert "or `duplicate_of` judgment to drain a large `ready` queue" in queue_clause

    curate = _section(maint, "### 3.3 Curate in the workspace", "\n### 3.4 ")
    assert "never states a reported claim as bare fact" in curate
    assert "dev/test-only mock or code-only read as an unqualified production fact" in curate
    assert "a review cannot retitle" in curate

    curator = (tmp_path / "okf-knowledge-curator" / "SKILL.md").read_text(encoding="utf-8")
    provenance = _section(curator, "## Provenance and per-claim attribution", "\n## ")
    assert "`title` is identity-locked and cannot be narrowed by audit" in provenance
    assert "dev/test mocks, code-only reads and reported claims" in provenance
    assert "prefer a neutral topic title for reported claims" in provenance
    assert "bare or unqualified production facts" in provenance


def test_installed_maintainer_skill_writes_repo_boundaries_and_narrows_instead_of_parking(tmp_path: Path) -> None:
    """2026-11-30 (0.3.46, owner's decision): after 0.3.44 the auditor overturned 206/463 = 44% of the
    maintainer's duplicates (repo origin 48%), mostly implementation boundaries the target lacked; and
    attention items with nothing new were skipped and parked (59 since 11-15, 57 citing frozen sources)
    while re-freeze-only narrowings already pass the next audit 75% of the time."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    skip_bullet = _section(maint, "### 3.2 Triage", "\n- Too large for one pass")
    boundary = _section(skip_bullet, "A behavior boundary a frozen repository file shows",
                        "Before `no_durable_knowledge`")
    for kind in ("a check or refusal", "limit or allowed range", "a timeout, retry or fallback", "a header",
                 "a status, exit or error code", "a precedence or routing rule"):
        assert kind in boundary
    assert "its reader would act on (not a value only tests, mocks or CI use)" in boundary
    assert "is durable even when it reads as an implementation detail" in boundary
    assert "what that file at that commit does" in boundary and "dated sibling at the cap" in boundary
    assert "never `duplicate_of` or `no_durable_knowledge` because the feature is already covered" in boundary
    assert not re.search(r"(?:noise|not durable)[^.]*\b(?:skip|drop)\b|\bskip them\b", skip_bullet, re.I)

    attention = _section(maint, "- An `attention:<path>` item holds only `notice.md`", "\n  - `audit_unverified`")
    assert 'its "Else skip" only when the narrowing below cannot' in attention
    assert "Nothing decides it: skip" not in maint
    narrow = _section(attention, "Nothing new decides it but the concept cites frozen sources", "(a new version queues")
    assert "do not leave the page unverified as it is" in narrow
    assert "Narrow, remove, or restate as an attributed report" in narrow
    assert "each claim the note names that those sources do not support as written (one they support stays)" in narrow
    assert "in your own words from them" in narrow
    assert "keep every hedge or caveat with the claims it bounds" in narrow
    assert "add no number, date, identifier or link they lack" in narrow
    assert "Re-freeze the cited source(s) those claims rest on" in narrow
    assert "(`source:sources/<file>`) as this item's evidence" in narrow
    assert "Skip `insufficient_evidence` only when the concept cites nothing usable" in narrow
    refused = _section(maint, '- "the gate refused the requested', "\n  - `stale`")
    assert "never apply it without new evidence proving it." in refused
    assert "still applies to the claims that edit targeted, under its guards" in refused
    assert "never re-make the change the gate refused" in refused
    assert "(its new words, link or growth, or the caveat it removed)" in refused
    # Every "apply" in the refused bullet forbids the rejected edit or keeps the narrowing; no hedge is dropped.
    for m in re.finditer(r"\bappl(?:y|ies)\b", refused):
        assert refused[max(0, m.start() - 6):m.start()] in ("never ", "still "), refused[m.start() - 30:m.end() + 30]
    assert not re.search(r"\b(?:drop|remove|delete)\b[^.;]*\b(?:hedge|caveat)", narrow, re.I)
    assert not re.search(r"skip `insufficient_evidence` anyway", attention)


def test_installed_auditor_skill_converges_correction_rereviews_and_narrows_in_one_pass(tmp_path: Path) -> None:
    """2026-11-21 (0.3.41): prevent self-recorrection churn on `reason: correction` (42-77% repeat
    corrections with 6-line median diffs) while keeping full factual rigor on material claims."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    take = _section(auditor, "### 3.1 Take", "\n### 3.2 ")
    assert "Judge it like new content" not in take
    assert "same factual standard" in take
    assert "On `reason: correction`" in take
    assert (
        "every material claim in the concept and `description` is already supported, uncontradicted and bounded" in take
    )
    assert "record `verified` even when phrasing could be tighter" in take
    assert "or `unverified` per §3.3/§3.4 when it cannot be narrowed" in take
    assert "overstated `title` or a `related` contradiction" in take
    assert "remaining material defect that could mislead a reader" in take
    assert "never for wording polish or formatting/style tweaks" in take

    verdict = _section(auditor, "### 3.4 Record a verdict", "\n### 3.5 ")
    assert "Audit the whole concept and narrow every unsupported or overstated claim in one pass" in verdict
    assert "rather than stopping after one sentence" in verdict and "12 h cycle" in verdict

    prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    assert "像审新内容一样" not in prompt
    narrow_bullet = next(line for line in prompt.splitlines() if line.startswith("- 修正只能收窄："))
    assert "一次性收窄全部过强或无依据的表述" in narrow_bullet and "不要只改一句留给下一轮" in narrow_bullet
    corr_bullet = next(line for line in prompt.splitlines() if line.startswith("- `reason: correction` "))
    assert "按同等事实标准对照它引用的证据" in corr_bullet
    assert "所有实质主张都已有依据、无矛盾且边界清楚" in corr_bullet and "直接记 verified" in corr_bullet
    assert "按 Skill §3.3/§3.4 记 unverified" in corr_bullet
    assert "不要为措辞润色或格式微调再次修正" in corr_bullet


def test_installed_curator_and_auditor_skills_align_alias_rules_without_alias_only_churn(tmp_path: Path) -> None:
    """2026-11-22 (0.3.44): 200/1,149 auditor corrections touched aliases (27 alias-only; 138 code/event
    identifiers added per curator Signals and deleted by auditor). Align both skills cleanly."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    curator = (tmp_path / "okf-knowledge-curator" / "SKILL.md").read_text(encoding="utf-8")
    aliases_bullet = _section(curator, "- **Aliases.**", "\n- **`stale_after`.**")
    assert "only the concept's own primary defining identifiers" in aliases_bullet
    assert "that is this concept's subject" in aliases_bullet
    assert "never incidental or proposed code symbols, component names or sub-tickets" in aliases_bullet
    assert "no status, number, count, duration or date" in aliases_bullet

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    signals_bullet = _section(auditor, "- okf-knowledge-curator's Signals are claims too.", "\n### 3.4 ")
    assert "stating a status, number, date or unsupported factual claim, or naming a different topic" in signals_bullet
    assert "keep a concept's own primary defining identifier grounded in cited evidence" in signals_bullet
    assert (
        "never mark a concept `corrected` solely to trim a harmless search alias when every material claim is "
        "already supported" in signals_bullet
    )


def test_installed_reader_skill_reads_one_page_per_call_on_capped_runtimes(tmp_path: Path) -> None:
    """2026-11-30 (0.3.47, owner's decision): Gemini's run_command keeps ~9.9 KB of a long output (start and end,
    middle dropped). 11-28..30: 153/277 Gemini ai-wiki commands were cut (chained cats 54/56, single default cats
    54/81) and the agents opened the saved full output 9/225 times, so they cited pages whose middle they never saw."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    reader = (tmp_path / "ai-wiki" / "SKILL.md").read_text(encoding="utf-8")
    read = _section(reader, "### 3. Read the concept, then trace one hop", "\n## Evidence gate")
    assert "Never pipe `cat` through `head`, `grep` or `tail`" in read and "rerun with `--full`" in read
    capped = _section(read, "Some runtimes keep only part of a long command output", "For identity, payment")
    assert "Gemini's `run_command`" in capped and "drops the middle" in capped
    # Scoped to those runtimes: an unconditional rule would also bind runtimes that keep the whole output.
    assert "There, run each `ai-wiki` command alone in its own tool call" in capped
    assert "one page per `cat` (including `--save`), no `&&`, `;`, `||`, newline, loop or `echo` chains" in capped
    assert "separate parallel tool calls" in capped
    # How to read the saved file: printed through the same shell tool it is cut again (9 of 33 such opens).
    assert "read that file with your file-read tool in line ranges" in capped
    assert "printing it through the same shell tool cuts it again" in capped
    assert "before you use or cite the page" in capped
    assert "the runtime's preview alone is not the page" in capped
    # The whole rule, so an added exception ("a for loop over paths is fine", "or cat the saved file") fails too.
    assert capped == (  # _section drops its heading ("Some runtimes keep only part of a long command output")
        "(Gemini's `run_command` keeps about 10 KB, its start "
        "and end, and drops the middle; one page often exceeds it). There, run each `ai-wiki` command alone in its "
        "own tool call: one page per `cat` (including `--save`), no `&&`, `;`, `||`, newline, loop or `echo` chains "
        "(use separate parallel tool calls for multiple pages). When the tool says the "
        "output was truncated and saved to a file, read that file with your file-read tool in line ranges (printing "
        "it through the same shell tool cuts it again) before you use or cite the page; the runtime's preview alone "
        "is not the page.")


def test_installed_triage_skills_align_process_chatter_subissues_and_active_scope(tmp_path: Path) -> None:
    """2026-12-01 (0.3.48, owner's decision): 7d triage overturns sat at 39.6% (24h 48.1%, issue 65% on 12-01).
    98.3% targeted existing pages, 92.2% of out_of_scope misses already had active concepts, 55% of 24h missed
    targets were capped at 8 sources (only 4/158 near 20k chars), and auditor overturned transient process chatter."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    skip_bullet = _section(maint, "### 3.2 Triage", "\n- Too large for one pass")
    assert (
        "Never mark an item `out_of_scope` when the bundle already holds an active concept for that topic"
        in skip_bullet
    )
    assert (
        "never mark a sub-issue `duplicate_of` or `no_durable_knowledge` when it adds QA failures or untested paths"
        in skip_bullet
    )
    assert "metric denominator or significance boundaries" in skip_bullet
    assert "a distinct root cause, or a release/fallback gate" in skip_bullet

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    triage = _section(auditor, "### 3.6 Triage review", "\n## 4. End")
    assert "Low-value or transient process omissions are `upheld`:" in triage
    assert "temporary CI/release build-number drift or re-approval chatter" in triage
    assert "demo branch/commit SHAs" in triage
    assert "intermediate dev-coordination or unit-test fix chatter" in triage
    assert "single-machine local runtime checks" in triage
    assert (
        "per-endpoint alert cards of an already-documented incident unless they introduce a distinct root cause"
        in triage
    )

    prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    triage_bullet = next(line for line in prompt.splitlines() if line.startswith("- 复核 skip/duplicate"))
    assert "低价值或瞬时过程噪声判 upheld" in triage_bullet
    assert "已有事故总页覆盖的同因单接口告警卡" in triage_bullet


def test_installed_auditor_skill_documents_hub_derived_concept_rule(tmp_path: Path) -> None:
    """2026-12-03 (0.3.52): 6 core-domain type: Hub navigation pages citing kind: derived bundle
    concepts were all rejected unverified and permanently parked because review evidence marked
    them external and the auditor skill lacked a Hub derived-concept rule."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    boundary = _section(auditor, "## Trust boundary", "\n## 1. Preflight")
    assert "type: Hub" in boundary and "derived_concept" in boundary
    assert "never substitutes for frozen `sources/`" in boundary

    check_ev = _section(auditor, "### 3.2 Check the evidence", "\n### 3.3 Judge")
    assert "`derived_concept`" in check_ev and "`unreadable`" in check_ev

    judge = _section(auditor, "### 3.3 Judge every material claim", "\n### 3.4 Record a verdict")
    assert "`type: Hub`" in judge and "`derived_concept`" in judge
    assert "without introducing new facts" in judge
    assert "stable" in judge and "non-Hub" in judge

    verdict = _section(auditor, "### 3.4 Record a verdict", "\n### 3.5 Submit")
    assert "`D_NO_EVIDENCE`" in verdict and "type: Hub" in verdict

    prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    ev_bullet = next(
        line for line in prompt.splitlines() if line.startswith("- 证据只有概念引用的 `sources/` 冻结文件")
    )
    assert "type: Hub" in ev_bullet and "derived_concept" in ev_bullet
    assert "至少包含 1 篇 `stable` 非 Hub 目标概念" in ev_bullet
    assert "不能替代冻结 `sources/`" in ev_bullet


def test_installed_reader_skill_documents_toc_index_and_shell_safe_section_quoting(tmp_path: Path) -> None:
    """2026-12-04 (0.3.53): 14/31 Multica cat --section failures over 72h (including live /usr/bin/GET
    execution) came from copying headings with inline backticks into double-quoted --section \"...\"."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    reader = (tmp_path / "ai-wiki" / "SKILL.md").read_text(encoding="utf-8")
    read = _section(reader, "### 3. Read the concept, then trace one hop", "\n## Evidence gate")
    assert '--section "<hdr>"' not in read
    assert "`#2`" not in read and "--section #" not in read
    assert "--section <index>" in read or "--section 1" in read
    assert "--section '<hdr>'" in read
    assert "backtick" in read.lower() and "$" in read
    assert "never double quotes" in read.lower() or "never use double quotes" in read.lower()


def test_installed_skills_document_tiered_default_stale_ttl(tmp_path: Path) -> None:
    """2026-12-09 (0.3.59) & 2026-12-17 (0.3.73): Decision, Contract, Data Source, and Hub default
    to 180 days when stale_after is absent, while all other types stay on 90 days; default TTL
    remains a negative-only signal (never fresh)."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    evergreen = ("Decision", "Contract", "Data Source", "Hub")

    reader = (tmp_path / "ai-wiki" / "SKILL.md").read_text(encoding="utf-8")
    evidence_gate = _section(reader, "## Evidence gate: status + trust + freshness", "\nUse this order")
    assert "180 days" in evidence_gate and all(t in evidence_gate for t in evergreen)
    assert "90 days" in evidence_gate and "never makes a concept fresh" in evidence_gate

    maint = " ".join((tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8").split())
    assert "180 days" in maint and all(t in maint for t in evergreen) and "90 days" in maint

    curator = (tmp_path / "okf-knowledge-curator" / "SKILL.md").read_text(encoding="utf-8")
    fm_section = _section(curator, "## Lifecycle and freshness", "\nStaleness is not a status")
    assert "180 days" in fm_section and all(t in fm_section for t in evergreen)
    assert "90 days" in fm_section and "never fresh by default" in fm_section

    schema_tpl = " ".join(
        (tmp_path / "okf-knowledge-curator" / "assets" / "templates" / "SCHEMA.md").read_text(encoding="utf-8").split()
    )
    assert "180 days" in schema_tpl and all(t in schema_tpl for t in evergreen) and "90 days" in schema_tpl

    okf_profile = " ".join(
        (tmp_path / "okf-knowledge-curator" / "references" / "okf-profile.md").read_text(encoding="utf-8").split()
    )
    assert "180 days" in okf_profile and all(t in okf_profile for t in evergreen) and "90 days" in okf_profile


def test_installed_p4_triage_skills_and_prompts_align_multifile_repo_cap_and_stage0_r2(tmp_path: Path) -> None:
    """2026-12-09 (0.3.60, owner-approved weekly-2026-12-06 P4): duplicate triage overturns sat at
    37.1% (48.0% on >=12-source targets; 100% of repo duplicate misses were multi-file batches).
    Align Maintainer §3.2, Auditor §3.6, and both live Multica autopilot prompts."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    skip_bullet = _section(maint, "### 3.2 Triage", "\n- Too large for one pass")
    assert "multi-file `repo` batch" in skip_bullet
    assert "every frozen file (including commit messages)" in skip_bullet
    capped_clause = _section(skip_bullet, "When the evidence adds durable knowledge it lacks", "A changed value")
    assert "new boundary" in capped_clause
    assert "always write a dated sibling concept" in capped_clause

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    triage = _section(auditor, "### 3.6 Triage review", "\n## 4. End")
    assert "Stage 0 pre-review open questions already superseded by a later round's ruling" in triage
    assert "R2+ incremental re-review receipts that add no new boundaries" in triage

    audit_prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    assert "## 第 0 步：等本轮 Maintainer 结束" in audit_prompt
    assert re.search(r"^triage_max=150\b", audit_prompt, re.M)
    assert 'cfg="$HOME/.ai-wiki/maint-solvely-wiki.json"' in audit_prompt
    assert "共 6 轮" in audit_prompt and "04:02" in audit_prompt and "22:02" in audit_prompt
    triage_bullet = next(line for line in audit_prompt.splitlines() if line.startswith("- 复核 skip/duplicate"))
    assert "已被后续轮次裁决覆盖的 Stage 0 预审开放问题或无新边界的 R2+ 增量复审回执" in triage_bullet


def test_installed_maintainer_skill_covers_deprecation_429_batching_and_incremental_duplicate(tmp_path: Path) -> None:
    """2026-12-12 (0.3.64): deprecations_per_day=10 429 aborted 4 runs early; 1-by-1 changesets
    overran 3h slots; 97.5% of issue duplicate_of misses came from incremental updates on the same WAIO ID."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    batch_section = _section(maint, "### 3.1 Claim:", "\n### 3.2 Triage")
    assert "maint next --batch --json" in batch_section and "fixed" in batch_section

    skip_bullet = _section(maint, "### 3.2 Triage", "\n- Too large for one pass")
    assert "incremental" in skip_bullet.lower() and "duplicate_of" in skip_bullet

    propose_section = _section(maint, "### 3.4 Validate, propose, fix", "\n## 4. Failures and resuming")
    assert "ai-wiki-retire" in propose_section or "rolling" in propose_section.lower()
    assert "deprecations_remaining" in propose_section
    assert "deprecations_per_day" in propose_section and "exit `6`" in propose_section
    assert "do not end the run" in propose_section.lower() or "never end the run" in propose_section.lower()


def test_installed_auditor_skill_prohibits_premature_end_and_bounds_early_reason(tmp_path: Path) -> None:
    """2026-12-13/25 (0.3.65 + 0.3.90): forbid voluntary early exit, hide --early-reason from §4 normal end,
    and place --early-reason strictly in §5 troubleshooting with explicit prohibition against session/context/
    execution budget excuses."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    loop_intro = _section(auditor, "## 3. The review loop", "\n### 3.1 Take")
    assert "never stop" in loop_intro.lower() or "do not end" in loop_intro.lower()
    assert "exit `10` or `11`" in loop_intro or "exits `10` or `11`" in loop_intro

    end_section = _section(auditor, "## 4. End and report", "\n## 5. Blocked")
    assert "exit `2`" in end_section.lower()
    assert "lease" in end_section
    assert "--early-reason" not in end_section

    blocked_section = _section(auditor, "## 5. Blocked", "\n## 6. Hard prohibitions")
    assert "--early-reason" in blocked_section
    assert "unrecoverable" in blocked_section.lower()
    assert "recorded" in blocked_section.lower()
    assert "budget" in blocked_section.lower()
    assert "context" in blocked_section.lower()
    assert "session" in blocked_section.lower()
    assert "never" in blocked_section.lower()


def test_installed_curator_and_maintainer_skills_sync_180d_decision_ttl_and_stale_attention(tmp_path: Path) -> None:
    """2026-12-15 (0.3.70) & 2026-12-17 (0.3.73): Curator Signals table must cover Decision,
    Contract, Data Source, and Hub in Row 1 with unambiguous top-to-bottom first-match precedence,
    forbid habitual 30/90-day stale_after on those evergreen types, and reinforce the rule directly
    in Maintainer §3.2/§3.3."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    curator = (tmp_path / "okf-knowledge-curator" / "SKILL.md").read_text(encoding="utf-8")
    signals = _section(curator, "- **`stale_after`.**", "\n- **Supersession.**")
    for token in ("`Decision`", "`Contract`", "`Data Source`", "`Hub`"):
        assert token in signals
    assert "Take the earliest row" not in signals
    assert "first row that applies" in signals
    assert (
        "evidence date + 180 days when it carries a commercial, experiment-winner or release/rollout claim"
        in signals
    )
    assert "freshness: fresh" in signals
    assert "omit `stale_after`" in signals
    assert "30-day or 90-day" in signals
    assert "unless its main claim is itself a dated reading/snapshot" in signals
    # Evergreen row must precede the 30-day reading row under top-to-bottom first-match precedence.
    for token in ("`Decision`", "`Contract`", "`Data Source`", "`Hub`"):
        assert signals.index(token) < signals.index("a dated reading or snapshot")
    assert "plan" in signals and "90 days" in signals
    assert "expired `stale_after`" in signals
    assert "stale_after_needs_new_evidence" in signals

    auditor = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    auditor_signals = _section(auditor, "- okf-knowledge-curator's Signals", "\n- **`type: Hub`")
    assert "+180d" in auditor_signals and "+30d" in auditor_signals and "+90d" in auditor_signals
    assert all(t in auditor_signals for t in ("`Decision`", "`Contract`", "`Data Source`", "`Hub`"))

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    stale_bullet = _section(maint, "- `stale` (basis `declared`", "\n  - `oversized`")
    assert all(t in stale_bullet for t in ("Decision", "Contract", "Data Source", "Hub"))
    assert "cited frozen sources" in stale_bullet
    assert "keeping `stale_after` as it was" in stale_bullet
    assert "insufficient_evidence" in stale_bullet

    evidence = _section(maint, "**Evidence boundary.**", "\n### 3.3 Curate")
    assert all(t in evidence for t in ("Decision", "Contract", "Data Source", "Hub"))
    assert "180 days" in evidence and "30/90-day" in evidence
    assert "recompute an expired `stale_after`" in evidence
    assert "stale_after_needs_new_evidence" in evidence

    curate = _section(maint, "### 3.3 Curate", "\n### 3.4 Validate")
    assert all(t in curate for t in ("Decision", "Contract", "Data Source", "Hub"))
    assert "+180d" in curate and "omitted" in curate


def test_installed_maintainer_skill_forbids_stale_skip_loops_and_aligns_batch_source_id(tmp_path: Path) -> None:
    """2026-12-16 (0.3.72): run 01a27b4a blind-skipped 20 stale items in a shell loop; batching collapsed
    to 1.00-1.28 across 11 runs after context compaction and §3.3 contradicted §3.1 on batch evidence ids."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    batch_section = _section(maint, "### 3.1 Claim:", "\n### 3.2 Triage")
    assert "batch_hint" in batch_section
    assert "shell" in batch_section.lower() and ("for" in batch_section.lower() or "loop" in batch_section.lower())

    stale_bullet = _section(maint, "- `stale` (basis `declared`", "\n  - `oversized`")
    assert "40" in stale_bullet and "--note" in stale_bullet
    assert "loop" in stale_bullet.lower() or "template" in stale_bullet.lower()

    curate_section = _section(maint, "### 3.3 Curate in the workspace", "\n### 3.4 Validate")
    assert "One item, one evidence id" not in curate_section
    assert "One changeset" in curate_section and "evidence id" in curate_section.lower()

    hard_prohibitions = maint.split("## 6. Hard prohibitions", 1)[1]
    assert "maint next" in hard_prohibitions and "maint skip" in hard_prohibitions
    assert "loop" in hard_prohibitions.lower()


def test_installed_maintainer_skill_guards_premature_end_and_plain_text_exits(tmp_path: Path) -> None:
    """2026-12-17 (0.3.74): 20/27 scheduled 150m maintainer runs ended voluntarily with +10.6..51.6m
    remaining (several confusing the 45m idle lease TTL with the run deadline) and 2/27 terminated via
    plain-text progress updates without calling `maint end`."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    loop_section = _section(maint_md, "## 3. The serial loop", "\n### 3.2 Triage")
    assert "remaining_min" in loop_section
    assert "idle" in loop_section.lower() and "lease" in loop_section.lower()

    end_section = _section(maint_md, "## 5. End and report", "\n## 6. Hard prohibitions")
    assert "exit `2`" in end_section.lower()
    assert "premature_end" in end_section or "lease" in end_section
    assert "next" in end_section.lower()

    hard_prohibitions = maint_md.split("## 6. Hard prohibitions", 1)[1]
    assert "plain-text" in hard_prohibitions.lower()
    assert "maint end" in hard_prohibitions


def test_installed_maintainer_skill_documents_loop_hint_and_forbids_stderr_discard(tmp_path: Path) -> None:
    """2026-12-18 (0.3.75): 5/38 (3/4 post-0.3.74) scheduled Maintainer runs dropped on plain-text
    progress updates 0.8-11.1m after context compaction; 54 `maint next` calls discarded stderr via
    `2>/dev/null`. The installed skill must point to `[KEEP LOOPING]` / `loop_hint` across loop verbs
    and forbid silencing stderr with `2>/dev/null`."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310
    loop_section = _section(maint_md, "## 3. The serial loop", "\n### 3.2 Triage")
    assert "[KEEP LOOPING]" in loop_section and "loop_hint" in loop_section
    assert "2>/dev/null" in loop_section and "compaction" in loop_section.lower()
    assert "validate" in loop_section and "propose" in loop_section

    hard_prohibitions = maint_md.split("## 6. Hard prohibitions", 1)[1]
    assert "compaction" in hard_prohibitions.lower() and "2>/dev/null" in hard_prohibitions


def test_installed_maintainer_skill_documents_high_backlog_batch_guard(tmp_path: Path) -> None:
    """2026-12-19 (0.3.77): soft batch_hint failed in 3/6 full 0.3.74/0.3.75 runs (0% batching) and
    collapsed after compaction in 2 more. The installed skill must document the deterministic exit-2
    `batch_required` guard on `propose` and reusing `batch.source_id` within the 310-line budget."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310
    batch_section = _section(maint_md, "### 3.1 Claim:", "\n### 3.2 Triage")
    assert "batch.source_id" in batch_section and "batch_required" in batch_section

    propose_section = _section(maint_md, "### 3.4 Validate, propose, fix", "\n## 4. Failures and resuming")
    assert "propose exit `2`" in propose_section and "batch_required" in propose_section
    assert "maint next --batch --json" in propose_section


def test_installed_maintainer_skill_and_prompt_docs_document_tail_wrapup_and_forbid_park_loop(tmp_path: Path) -> None:
    """2026-12-20 (0.3.80): 0.3.75's [KEEP LOOPING] omitted the <=10m exit path and returned None
    in the tail window, causing 01a28cac to loop maint park --class timeout + maint next 68 times.
    The installed skill and repo prompt docs must document [WRAP UP], <=10m direct maint end, and
    forbid maint park+next burn loops within the 310-line skill budget."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310
    loop_section = _section(maint_md, "## 3. The serial loop", "\n### 3.2 Triage")
    assert "[WRAP UP]" in loop_section and "maint end" in loop_section
    assert "maint park" in loop_section or "park+next" in loop_section

    propose_section = _section(maint_md, "### 3.4 Validate, propose, fix", "\n## 4. Failures and resuming")
    assert "<=10" in propose_section or "10 min" in propose_section

    hard_prohibitions = maint_md.split("## 6. Hard prohibitions", 1)[1]
    assert "maint park" in hard_prohibitions
    assert "for`/`while" in hard_prohibitions or "loop" in hard_prohibitions.lower()

    agent_doc = (ROOT / "docs" / "prompts" / "production-agent-instructions.md").read_text(encoding="utf-8")
    assert "[WRAP UP]" in agent_doc and "<=10m" in agent_doc and "maint park" in agent_doc
    assert "claude-opus-5-6-combos[1m]" in agent_doc
    autopilot_doc = (ROOT / "docs" / "prompts" / "production-autopilot-prompt.md").read_text(encoding="utf-8")
    assert "[WRAP UP]" in autopilot_doc and "<=10m" in autopilot_doc and "maint park" in autopilot_doc


def test_installed_maintainer_skill_documents_evergreen_short_stale_after_warning(tmp_path: Path) -> None:
    """2026-12-21 (0.3.81): 30/53 (56.6%) post-0.3.73 evergreen concepts still declared <=90d stale_after.
    The installed maintainer skill must document acting on `evergreen_short_stale_after` warnings from
    `validate` and not stripping `warnings`, within the 310-line budget."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310
    propose_section = _section(maint_md, "### 3.4 Validate, propose, fix", "\n## 4. Failures and resuming")
    assert "evergreen_short_stale_after" in propose_section
    assert "+180d" in propose_section and "warnings" in propose_section


def test_installed_maintainer_skill_forbids_time_excuse_skip_and_documents_permanent_close(tmp_path: Path) -> None:
    """2026-12-22 (0.3.85): WAIO-10040 hit premature_end and skipped 10 attention items with deadline
    excuses believing 'They are back in the queue', permanently parking 6 pages. The installed skill
    must explicitly state that maint skip permanently closes items / parks unverified pages, document
    the CLI exit-2 `skip_time_excuse` guard, and direct to `maint park --class timeout` within <=310 lines."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310

    triage = _section(maint_md, "### 3.2 Triage", "\n### 3.3 Curate in the workspace")
    assert "permanently closes" in triage.lower()
    assert "skip_time_excuse" in triage and "maint park" in triage and "--class timeout" in triage

    end_section = _section(maint_md, "## 5. End and report", "\n## 6. Hard prohibitions")
    assert "maint skip" in end_section and "premature_end" in end_section

    hard = maint_md.split("## 6. Hard prohibitions", 1)[1]
    assert "maint skip" in hard and "timeout" in hard and "deadline" in hard.lower()


def test_installed_maintainer_skill_documents_title_description_selfchecks_and_batch_full(tmp_path: Path) -> None:
    """2026-12-23 (0.3.86): writer-protected title assertions (47.3%) and unsynced descriptions (27.4%)
    drove the first-audit pass drop while runaway batches exceeded BATCH_TARGET_MAX=6. The installed
    skill must document `batch_full` (6 open items / 16 changed files), writer-protected `title` +
    `--allow-retype` + `description` sync in §3.3, and `title_evidence_boundary` / `stale_description_check`
    / `title_warning` in §3.4 within the 310-line skill budget."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310

    claim = _section(maint_md, "### 3.1 Claim:", "\n### 3.2 Triage")
    assert "batch_full" in claim and "6 open items" in claim and "16 changed files" in claim

    curate = _section(maint_md, "### 3.3 Curate in the workspace", "\n### 3.4 Validate, propose, fix")
    assert "writer-protected" in curate and "--allow-retype" in curate and "stale `description`" in curate

    validate = _section(maint_md, "### 3.4 Validate, propose, fix", "\n## 4. Failures and resuming")
    assert "title_evidence_boundary" in validate and "stale_description_check" in validate
    assert "title_warning" in validate and "evergreen_short_stale_after" in validate


def test_installed_reader_skill_forbids_chained_search_and_preflight_on_capped_runtimes(root, tmp_path: Path) -> None:
    """2026-12-24 (0.3.87): 72h Gemini Multica backtest measured 127/891 truncated commands (14.3%):
    standalone search had 0/118 cuts (max 4,401 B; 35 Golden queries 2,897-3,938 B), while 99.2%
    (126/127) of cuts came from shell chains (chained_search_only 61, chained_cat_only 28,
    search+cat 16, update/skill+read 9, ai-wiki+other shell 9). Even runs that read full SKILL.md
    had 31 chained_search_only cuts because the 0.3.47 rule lived only under §3 cat."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    reader = (tmp_path / "ai-wiki" / "SKILL.md").read_text(encoding="utf-8")
    assert len(reader.splitlines()) <= 240

    start = _section(reader, "## Start from live context", "\n## Lookup workflow")
    assert "On runtimes that cap command output around ~10 KB" in start
    capped_start = _section(start, "On runtimes that cap command output around ~10 KB", "The token comes from")
    assert capped_start == (
        "(such as Gemini's `run_command`), run `ai-wiki update --check` or `ai-wiki skill` in its own tool call "
        "rather than chaining it with `search` or `cat` (`ai-wiki update && hash -r` is fine alone)."
    )

    retrieve = _section(reader, "### 2. Choose the cheapest retrieval primitive", "\n### 3. Read the concept")
    assert "On runtimes that cap command output around ~10 KB" in retrieve
    capped_s2 = retrieve.split("On runtimes that cap command output around ~10 KB", 1)[1].strip()
    assert "Gemini's `run_command`" in capped_s2 and "drops the middle" in capped_s2
    assert "~3–4 KB" in capped_s2
    for verb in ("`search`", "`grep`", "`ls`", "`cat`", "`links`", "`update`", "`skill`"):
        assert verb in capped_s2, f"§2 capped-runtime rule must name {verb}"
    assert "combining `ai-wiki` with other shell commands" in capped_s2
    for op in ("`;`", "`&&`", "`||`", "newlines", "loops", "`echo`"):
        assert op in capped_s2, f"§2 capped-runtime rule must forbid {op}"
    assert "There, run each `ai-wiki` command alone in its own tool call" in capped_s2
    assert "separate parallel tool calls" in capped_s2
    assert "`--top-k 5`" in capped_s2
    # Pin exact §2 wording so weakening exceptions cannot slip in unnoticed.
    assert capped_s2 == (
        "(such as Gemini's `run_command`, which keeps the start and end and drops the middle), one default "
        "`ai-wiki search` is ~3–4 KB (safe alone), so chaining 2+ `ai-wiki` commands (`search`, `grep`, `ls`, "
        "`cat`, `links`, `update`, `skill`) or combining `ai-wiki` with other shell commands via `;`, `&&`, "
        "`||`, newlines, loops or `echo` quickly exceeds ~10 KB and drops middle results. There, run each "
        "`ai-wiki` command alone in its own tool call: issue separate parallel tool calls (or sequential "
        "single-command calls) when you need multiple searches or reads, and pass `--top-k 5` when a shorter "
        "search slice suffices."
    )
    # Every concrete ai-wiki command in the reader skill (excluding bare `ai-wiki` home & `<command>` meta-example)
    # plus the referenced `--top-k 5` flag parses cleanly against the CLI parser.
    for command in [*commands(reader), 'ai-wiki search "<q>" --top-k 5']:
        if command.strip() == "ai-wiki" or "<command>" in command:
            continue
        verb, unknown = resolve(root, command)
        assert not unknown, f"ai-wiki/SKILL.md: {command!r} passes {unknown} that ai-wiki {verb} does not take"


def test_installed_maint_and_auditor_skills_and_prompts_forbid_multica_issue_id_env_var(
    root, tmp_path: Path
) -> None:
    """2026-12-24 (0.3.88): `$MULTICA_ISSUE_ID` is not exported in Multica shell runtimes (6/6
    probes empty; 10/12 Opus 5.6 Maintainer runs and 7/12 Dec 22-23 Auditor issues tripped on it).
    Installed skills and production/auditor prompts must never prescribe `"$MULTICA_ISSUE_ID"` in
    run/multica commands and must direct agents to pass the explicit issue UUID from task context."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    auditor_md = (tmp_path / "ai-wiki-auditor" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310
    assert len(auditor_md.splitlines()) <= 265

    for label, text in (("ai-wiki-curating-maintainer", maint_md), ("ai-wiki-auditor", auditor_md)):
        preamble = " ".join(text.split("## 1.", 1)[0].split())
        assert "$MULTICA_ISSUE_ID" in preamble and "never assume" in preamble.lower(), label
        assert "issue UUID" in preamble, label
        assert '"$MULTICA_ISSUE_ID"' not in text, f"{label} still passes \"$MULTICA_ISSUE_ID\" in a command"
        assert "multica issue comment add <issue-uuid>" in text, label
        assert "multica issue status <issue-uuid>" in text, label

    prod_prompt = (PROMPT.parent / "production-autopilot-prompt.md").read_text(encoding="utf-8")
    aud_prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    for label, text in (("production-autopilot-prompt", prod_prompt), ("auditor-autopilot-prompt", aud_prompt)):
        assert 'run="$MULTICA_ISSUE_ID"' not in text, label
        assert '"$MULTICA_ISSUE_ID"' not in text, label
        assert "run=<issue-uuid>" in text, label
        assert "$MULTICA_ISSUE_ID" in text and "UUID" in text, label
        for command in commands(text):
            verb, unknown = resolve(root, command)
            assert not unknown, f"{label}: {command!r} passes {unknown} that ai-wiki {verb} does not take"

    assert "multica issue comment list <issue-uuid>" in aud_prompt
    assert "multica issue wakeup create <issue-uuid>" in aud_prompt
    assert "multica issue status <issue-uuid> done --no-start" in aud_prompt

    ext_doc = (ROOT / "docs" / "external-agents.md").read_text(encoding="utf-8")
    assert "the prompt's `$MULTICA_ISSUE_ID`" not in ext_doc
    assert "<issue-uuid>" in ext_doc and "$MULTICA_ISSUE_ID" in ext_doc


def test_installed_maintainer_skill_and_prompts_align_zombie_stable_repo_split_and_live_auditor(
    root, tmp_path: Path
) -> None:
    """2026-12-28 (0.3.94): backtest confirmed (1) Maintainer left 12 zombie stable features/experiments
    instead of calling --deprecate/--retire, (2) repo triage overturn (12.0%) is 4.3x issue (2.8%) and
    split children hit 13.3%-31.0%, and (3) docs/prompts lagged live Multica (642ace80 max=150, 1dcccd34
    claude-opus-5-6-combos[1m], 8e0c0dce gpt-6.3-astra + anti-plain-text-exit rule)."""
    rows = skills.install(tmp_path)
    assert {row["status"] for row in rows} == {"installed"}

    maint_md = (tmp_path / "ai-wiki-curating-maintainer" / "SKILL.md").read_text(encoding="utf-8")
    assert len(maint_md.splitlines()) <= 310

    s32 = " ".join(maint_md.split("### 3.2", 1)[1].split("### 3.3", 1)[0].split())
    assert "split" in s32 and "release-sync" in s32.lower(), "§3.2 must guard repo/split release-sync duplicate_of"
    assert ".diff" in s32 and "status.md" in s32, "§3.2 must require reading frozen repo diffs/docs before skip"

    s34 = " ".join(maint_md.split("### 3.4", 1)[1].split("## 4.", 1)[0].split())
    assert "stable_superseded_check" in s34 and "--deprecate" in s34 and "--retire" in s34

    aud_prompt = (PROMPT.parent / "auditor-autopilot-prompt.md").read_text(encoding="utf-8")
    assert re.search(r"^max=150\b", aud_prompt, re.M), "auditor-autopilot-prompt.md must match live 642ace80 max=150"
    for command in commands(aud_prompt):
        verb, unknown = resolve(root, command)
        assert not unknown, f"auditor-autopilot-prompt: {command!r} passes {unknown} that ai-wiki {verb} does not take"

    prod_instr = (ROOT / "docs" / "prompts" / "production-agent-instructions.md").read_text(encoding="utf-8")
    assert "claude-opus-5-6-combos[1m]" in prod_instr

    aud_instr = (ROOT / "docs" / "prompts" / "auditor-agent-instructions.md").read_text(encoding="utf-8")
    assert "gpt-6.3-astra" in aud_instr
    assert "Never emit a plain-text progress summary or status update without a tool call" in aud_instr
