"""Empty or unexpanded shell-variable --run arguments fail with an actionable diagnostic (0.3.88).

2026-12-24 backtest: across 10 days (56 Maintainer + 56 Auditor issues), `$MULTICA_ISSUE_ID` was
never exported in the Multica shell environment (6/6 direct probes printed empty; 0/112 runs
succeeded with it). After Maintainer switched to claude-opus-5-6-combos, 10/12 (83.3%) runs hit
empty `$MULTICA_ISSUE_ID` (4/12 `maint begin --run` exit 2, 6/12 `multica issue` empty-id errors),
and 7/12 Dec 22-23 Auditor issues also tripped over it (`review begin`, `review end`, and `multica`).
"""
from __future__ import annotations

import argparse
import json

import pytest

from aiwiki.cli import main as cli


def _invoke(capsys, *args: str) -> tuple[int, str, str]:
    capsys.readouterr()
    try:
        code = cli.main(list(args))
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 1
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("raw", ["", " ", "   ", "\t\n"])
def test_run_validator_diagnoses_empty_and_whitespace_values(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError) as exc_info:
        cli._run(raw)
    msg = str(exc_info.value)
    assert "empty" in msg.lower()
    assert "$MULTICA_ISSUE_ID" in msg
    assert "issue UUID" in msg
    assert "1-128 of A-Z a-z 0-9 _ . : @ / -" in msg


@pytest.mark.parametrize("raw", ["$MULTICA_ISSUE_ID", "${MULTICA_ISSUE_ID}", "$run", "  $MULTICA_ISSUE_ID  "])
def test_run_validator_diagnoses_unexpanded_shell_variables(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError) as exc_info:
        cli._run(raw)
    msg = str(exc_info.value)
    assert "unexpanded shell variable" in msg.lower()
    assert "$MULTICA_ISSUE_ID" in msg
    assert "issue UUID" in msg
    assert "1-128 of A-Z a-z 0-9 _ . : @ / -" in msg


@pytest.mark.parametrize("raw", [
    "bad id",
    " lead",
    "trail ",
    "bad!id",
    "<issue-uuid>",
    "a" * 129,
])
def test_run_validator_keeps_standard_regex_error_for_other_invalid_values(raw: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError) as exc_info:
        cli._run(raw)
    msg = str(exc_info.value)
    assert msg == "1-128 of A-Z a-z 0-9 _ . : @ / -"


@pytest.mark.parametrize("raw", [
    "01a2a47e-8a7d-70bb-be10-0a55de49768d",
    "WAIO-10605",
    "maint:import-v4",
    "run_1.2@a/b",
    "a" * 128,
])
def test_run_validator_preserves_valid_run_ids(raw: str) -> None:
    assert cli._run(raw) == raw


@pytest.mark.parametrize("argv", [
    ("maint", "begin", "--run", "", "--json"),
    ("maint", "end", "--run", "", "--json"),
    ("propose", "--item", "it_deadbeef1234", "--run", "", "--json"),
    ("review", "begin", "--run", "", "--json"),
    ("review", "end", "--run", "", "--json"),
])
def test_cli_verbs_emit_empty_run_diagnostic_in_json_mode(capsys, argv: tuple[str, ...]) -> None:
    code, out, err = _invoke(capsys, "-b", "solvely-wiki", *argv)
    assert code == 2
    assert err == ""
    payload = json.loads(out)
    assert payload["kind"] == "usage"
    assert "empty" in payload["error"].lower()
    assert "$MULTICA_ISSUE_ID" in payload["error"]
    assert "issue UUID" in payload["error"]
    assert "--run" in payload["valid_flags"]


def test_cli_verb_emits_unexpanded_var_diagnostic_in_toon_mode(capsys) -> None:
    code, out, err = _invoke(capsys, "-b", "solvely-wiki", "maint", "begin", "--run", "$MULTICA_ISSUE_ID")
    assert code == 2
    assert err == ""
    assert "unexpanded shell variable" in out.lower()
    assert "$MULTICA_ISSUE_ID" in out
    assert "issue UUID" in out


@pytest.mark.parametrize("argv", [
    ("maint", "--help"),
    ("maint", "begin", "--help"),
    ("maint", "end", "--help"),
    ("review", "--help"),
    ("review", "begin", "--help"),
    ("review", "end", "--help"),
])
def test_cli_help_examples_never_prescribe_multica_issue_id_env_var(capsys, argv: tuple[str, ...]) -> None:
    code, out, _err = _invoke(capsys, *argv)
    assert code == 0
    assert "$MULTICA_ISSUE_ID" not in out
    assert "<issue-uuid>" in out
