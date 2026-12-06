"""CLI config + server-side bundle commands: connect, active resolution, list/use/create,
legacy config migration. The network layer (_api/_post) is stubbed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from aiwiki.cli import main as cli


def _point_config(monkeypatch, tmp_path: Path) -> Path:
    p = tmp_path / "config.json"
    monkeypatch.setattr(cli, "CONFIG", p)
    return p


def test_connect_hints_never_put_a_token_in_argv(monkeypatch, tmp_path: Path, capsys) -> None:
    """Agents run hints verbatim: a `--token <...>` hint would put the token in argv, history and logs."""
    from aiwiki.cli import doctor

    _point_config(monkeypatch, tmp_path)                       # empty: not configured, no token
    assert cli.main([]) == 0                                   # home view
    with pytest.raises(SystemExit):
        cli.main(["health"])                                   # _conn's help_command
    with pytest.raises(SystemExit):
        cli.main(["config", "set"])                            # config set without a flag
    shown = capsys.readouterr().out
    detail = next(row["detail"] for row in doctor.run("member", bundle=None, state_dir=tmp_path / "st",
                                                      skills_dir=None, tools=())["checks"] if row["check"] == "config")
    for hint in (shown, detail, cli.CONNECT_HINT):
        assert "--token <" not in hint
    assert shown.count(cli.CONNECT_HINT) == 3 and cli.CONNECT_HINT in detail
    assert "AIWIKI_TOKEN" in cli.CONNECT_HINT and "--endpoint <url>" in cli.CONNECT_HINT


def test_config_set_and_conn(monkeypatch, tmp_path: Path) -> None:
    p = _point_config(monkeypatch, tmp_path)
    assert cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"]) == 0
    cfg = json.loads(p.read_text())
    assert cfg == {"endpoint": "https://h/", "token": "tok", "bundle": None}
    assert cli._conn() == ("https://h/", "tok")
    assert cli._active() is None              # no active bundle yet → server default
    assert cli._active("override") == "override"


@pytest.mark.parametrize("connection", [
    {}, {"endpoint": "https://h/", "token": "tok"},
    {"current": "old", "bundles": {"old": {"endpoint": "https://h/", "token": "tok"}}},
])
def test_connection_commands_preserve_local_agent_settings(monkeypatch, tmp_path: Path, capsys, connection) -> None:
    p = _point_config(monkeypatch, tmp_path)
    agent = {"bin": "/opt/codex-9router", "model": "gpt-6-astra-combos", "reasoning_effort": "xhigh"}
    p.write_text(json.dumps({**connection, "agent": agent}))
    assert cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"]) == 0
    assert json.loads(p.read_text())["agent"] == agent
    assert cli.main(["bundle", "use", "kb"]) == 0
    assert json.loads(p.read_text())["agent"] == agent
    assert p.stat().st_mode & 0o777 == 0o600
    capsys.readouterr()
    assert cli.main(["config", "show", "--json"]) == 0
    # Connection inspection does not expose wrapper configuration or credentials.
    assert "agent" not in json.loads(capsys.readouterr().out)


def test_use_sets_active_and_minus_b_overrides(monkeypatch, tmp_path: Path) -> None:
    p = _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    assert cli.main(["bundle", "use", "solvely-web"]) == 0
    assert json.loads(p.read_text())["bundle"] == "solvely-web"
    assert cli._active() == "solvely-web"
    assert cli._active("other") == "other"    # -b override wins


def test_bundle_list_marks_active_and_default(monkeypatch, tmp_path, capsys) -> None:
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    cli.main(["bundle", "use", "kb-b"])
    monkeypatch.setattr(cli, "_api", lambda route, **kw: {
        "bundles": [{"name": "kb-a", "concepts": 3}, {"name": "kb-b", "concepts": 7}],
        "default": "kb-a",
    })
    assert cli.main(["bundle", "list"]) == 0
    out = capsys.readouterr().out
    assert '"kb-b",7,"active"' in out
    assert '"kb-a",3,"default"' in out


def test_bundle_create_posts_and_switches(monkeypatch, tmp_path) -> None:
    p = _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    seen = {}

    def fake_post(route, payload, **kw):
        seen["route"], seen["payload"] = route, payload
        return {"name": payload["name"], "created": True, "concepts": 0}

    monkeypatch.setattr(cli, "_post", fake_post)
    assert cli.main(["bundle", "create", "fresh-kb"]) == 0
    assert seen == {"route": "/bundles", "payload": {"name": "fresh-kb"}}
    assert json.loads(p.read_text())["bundle"] == "fresh-kb"  # auto-switched to the new bundle


def test_active_bundle_is_sent_as_query_param(monkeypatch, tmp_path) -> None:
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    cli.main(["bundle", "use", "kb-x"])
    calls = []
    monkeypatch.setattr(cli, "_api", lambda route, **kw: calls.append((route, kw)) or
                        {"bundle": "kb-x", "concepts": 0, "by_type": {}, "by_status": {}})
    cli.main(["health"])                       # uses active
    assert calls[-1][1]["bundle"] == "kb-x"
    cli.main(["-b", "kb-y", "health"])          # -b override
    assert calls[-1][1]["bundle"] == "kb-y"


def test_not_configured_errors(monkeypatch, tmp_path) -> None:
    _point_config(monkeypatch, tmp_path)
    import pytest
    with pytest.raises(SystemExit):
        cli._conn()


def test_legacy_flat_config_is_read(monkeypatch, tmp_path: Path) -> None:
    p = _point_config(monkeypatch, tmp_path)
    p.write_text('{"endpoint": "https://old/", "token": "tok"}')
    assert cli._conn() == ("https://old/", "tok")
    assert cli._active() is None


def test_ingest_multiple_files_base64(monkeypatch, tmp_path: Path) -> None:
    import base64
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    cli.main(["bundle", "use", "kb"])
    (tmp_path / "f1.md").write_text("alpha", encoding="utf-8")
    (tmp_path / "f2.pdf").write_bytes(b"%PDF-1.4 binary\x00bytes")  # binary survives via base64
    posts = []

    def fake_post(route, payload, **kw):
        posts.append((payload["filename"], base64.b64decode(payload["content_b64"]), kw.get("bundle")))
        return {"source": f"sources/inbox/{payload['filename']}", "id": f"job{len(posts)}", "curation": "queued"}

    monkeypatch.setattr(cli, "_post", fake_post)
    assert cli.main(["ingest", str(tmp_path / "f1.md"), str(tmp_path / "f2.pdf")]) == 0
    # one POST per file, raw bytes round-trip through base64, filename + active bundle carried
    assert posts == [("f1.md", b"alpha", "kb"), ("f2.pdf", b"%PDF-1.4 binary\x00bytes", "kb")]


def test_ingest_stdin_text(monkeypatch, tmp_path: Path) -> None:
    import io
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    captured = {}
    monkeypatch.setattr(cli, "_post", lambda route, payload, **kw: captured.update(payload) or
                        {"source": "sources/inbox/x.md", "id": "j1", "curation": "queued"})
    monkeypatch.setattr("sys.stdin", io.StringIO("pasted note"))
    assert cli.main(["ingest", "--title", "My Note"]) == 0
    assert captured == {"text": "pasted note", "title": "My Note"}  # stdin → text path


def test_ingest_duplicate_reports_noop(monkeypatch, tmp_path: Path, capsys) -> None:
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    (tmp_path / "same.md").write_text("same", encoding="utf-8")
    monkeypatch.setattr(cli, "_post", lambda *args, **kwargs: {
        "source": "sources/n.md", "id": "oldjob", "status": "done", "deduplicated": True,
    })

    assert cli.main(["ingest", str(tmp_path / "same.md")]) == 0
    out = capsys.readouterr().out
    assert "submissions[1]{input,source,job,state}:" in out
    assert "no-op:done" in out


def test_legacy_multi_endpoint_config_migrates(monkeypatch, tmp_path: Path) -> None:
    p = _point_config(monkeypatch, tmp_path)
    # the old {current, bundles:{name:{endpoint,token}}} schema: adopt the active one's conn
    p.write_text(json.dumps({
        "current": "aliyun",
        "bundles": {"aliyun": {"endpoint": "https://a/", "token": "t1"},
                    "local": {"endpoint": "http://127.0.0.1:8787", "token": "t2"}},
    }))
    assert cli._conn() == ("https://a/", "t1")
    assert cli._active() is None


def test_version_fast_paths_are_bare(capsys) -> None:
    from aiwiki.cli import entry
    from aiwiki.version import VERSION

    project = Path(__file__).parents[1] / "pyproject.toml"
    import tomllib

    assert tomllib.loads(project.read_text())["project"]["version"] == VERSION

    assert entry.main(["--version"]) == 0
    assert capsys.readouterr().out == f"{VERSION}\n"
    assert cli.main(["-V"]) == 0
    assert capsys.readouterr().out == f"{VERSION}\n"


@pytest.mark.parametrize("args", [["-b", "kb", "--version"], ["--bundle", "kb", "-V"], ["--bundle=kb", "-v"]])
def test_a_version_probe_with_a_bundle_is_still_the_bare_version(capsys, args) -> None:
    """2026-11-06: the auditor runs `ai-wiki -b solvely-wiki --version` every run and got a usage error."""
    from aiwiki.cli import entry
    from aiwiki.version import VERSION

    assert entry.main(args) == 0
    assert capsys.readouterr().out == f"{VERSION}\n"


def test_update_and_skill_ignore_a_bundle_they_never_use(monkeypatch) -> None:
    """`ai-wiki update --check -b solvely-wiki` was `unrecognized arguments: -b solvely-wiki` (2026-11-06)."""
    from aiwiki.cli import update

    seen = []
    monkeypatch.setattr(update, "update_command", lambda a: seen.append(("update", a.check, a.bundle)) or 0)
    monkeypatch.setattr(update, "skill_command", lambda a: seen.append(("skill", a.action, a.bundle)) or 0)
    assert cli.main(["update", "--check", "-b", "solvely-wiki"]) == 0
    assert cli.main(["-b", "solvely-wiki", "update", "--check"]) == 0
    assert cli.main(["skill", "--bundle=solvely-wiki"]) == 0
    assert seen == [("update", True, None), ("update", True, None), ("skill", None, None)]


@pytest.mark.parametrize("args,expect", [
    (["-b", "kb", "search", "x"], "kb"),                         # a bundle command keeps it
    (["search", "x", "-b", "kb"], "usage"),                      # after the command it was, and stays, an error
    (["-b", "--check", "update"], "usage"),                      # an option is not a bundle name: still an error
    (["update", "-b", "--check"], "usage"),                      # (an empty $BUNDLE): never a full install
    (["-b", "kb"], "usage"),                                     # no command: argparse still says what is missing
    (["-b"], "usage"),
])
def test_only_a_well_formed_bundle_on_an_unbundled_command_is_dropped(monkeypatch, capsys, args, expect) -> None:
    from aiwiki.cli import update

    ran, asked = [], []
    monkeypatch.setattr(update, "update_command", lambda a: ran.append(a) or 0)
    monkeypatch.setattr(cli, "_api", lambda route, bundle=None, **k: asked.append((route, bundle)) or {"results": []})
    if expect == "usage":
        with pytest.raises(SystemExit) as stop:
            cli.main(args)
        assert stop.value.code == 2 and 'kind: "usage"' in capsys.readouterr().out and not ran and not asked
    else:
        cli.main(args)
        assert asked == [("/search", expect)]


def test_skill_names_after_a_double_dash_are_left_alone(monkeypatch) -> None:
    """`ai-wiki skill install -- -b kb` passes `-b` and `kb` as skill names, as before."""
    from aiwiki.cli import update

    seen = []
    monkeypatch.setattr(update, "skill_command", lambda a: seen.append(a.names) or 0)
    cli.main(["skill", "install", "--", "-b", "kb"])
    assert seen == [["-b", "kb"]]


def test_home_view_is_live_content(monkeypatch, tmp_path: Path, capsys) -> None:
    _point_config(monkeypatch, tmp_path)
    cli.main(["config", "set", "--endpoint", "https://h/", "--token", "tok"])
    capsys.readouterr()

    def fake_api(route, **kw):
        if route == "/health":
            return {
                "bundle": "kb", "concepts": 7, "okf_version": "0.2",
                "by_status": {"stable": 7}, "by_trust": {"unverified": 7},
                "by_freshness": {"unspecified": 7},
            }
        assert route == "/ls"
        return {"items": [{"path": "metrics/", "kind": "dir", "concepts": 3}]}

    monkeypatch.setattr(cli, "_api", fake_api)
    assert cli.main([]) == 0
    out = capsys.readouterr().out
    assert "bin:" in out and "description:" in out
    assert 'name: "kb"' in out and "concepts: 7" in out
    assert 'okf_version: "0.2"' in out
    assert "trust_counts:" in out and "freshness_counts:" in out
    assert 'directories[1]{path,concepts}:\n  "metrics/",3' in out
    assert "usage:" not in out


def test_usage_errors_are_structured_on_stdout(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit) as exc:
        cli.main(["search", "--stat", "closed"])
    captured = capsys.readouterr()
    assert exc.value.code == 2
    assert captured.err == ""
    assert "error:" in captured.out
    assert 'kind: "usage"' in captured.out
    assert "unrecognized arguments: --stat" in captured.out
    assert '"ai-wiki search --help"' in captured.out
    # --limit/--top hidden, --help implied
    assert 'valid_flags[6]: "--fields","--full","--json","--max-bytes","--offset","--top-k"' in captured.out


@pytest.mark.parametrize(("argv", "flag", "help_command", "valid"), [
    (["search", "x", "--to", "2"], "--to", "ai-wiki search --help", "--top-k"),         # prefix of --top / --top-k
    (["search", "x", "--top-", "2"], "--top-", "ai-wiki search --help", "--top-k"),     # prefix of --top-k
    (["grep", "x", "--lim", "0"], "--lim", "ai-wiki grep --help", "--limit"),           # was --limit 0
    (["grep", "x", "--top", "2"], "--top", "ai-wiki grep --help", "--limit"),           # prefix of hidden --top-k
    (["grep", "x", "--top-", "2"], "--top-", "ai-wiki grep --help", "--limit"),         # prefix of hidden --top-k
    (["-b", "kb", "ls", "--rec"], "--rec", "ai-wiki ls --help", "--recursive"),
    (["cat", "x.md", "--fu"], "--fu", "ai-wiki cat --help", "--full"),
    (["admin", "changesets", "--lim", "3"], "--lim", "ai-wiki admin changesets --help", "--limit"),
    (["review", "triage", "next", "--state"], "--state", "ai-wiki review triage next --help", "--state-dir"),
])
def test_abbreviated_flags_are_refused_with_the_commands_own_flags(monkeypatch, capsys, argv, flag, help_command,
                                                                  valid) -> None:
    """argparse took any unambiguous prefix: `--lim 0` ran as `--limit 0`, a flag the caller never wrote."""
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: pytest.fail("a usage error is decided before any request"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    out = capsys.readouterr().out
    assert exc.value.code == 2 and 'kind: "usage"' in out and flag in out
    assert f'"{help_command}"' in out
    valid_line = next(line for line in out.splitlines() if line.strip().startswith("valid_flags["))
    assert f'"{valid}"' in valid_line and '"--help"' not in valid_line


def test_search_top_hidden_alias(monkeypatch, capsys, tmp_path) -> None:
    """Explicit full-word `--top` alias on `search` works like `--top-k` while staying hidden from `valid_flags`."""
    import pytest

    monkeypatch.setattr(cli, "CONFIG", tmp_path / "config.json")
    calls = []

    def fake_api(route, **kw):
        calls.append((route, kw))
        return {"results": [{"path": "x.md"}], "total": 1}

    monkeypatch.setattr(cli, "_api", fake_api)

    assert cli.main(["search", "q", "--top", "5"]) == 0
    capsys.readouterr()
    assert cli.main(["search", "q", "--top=7", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["shown"] == 1
    assert cli.main(["search", "q"]) == 0
    capsys.readouterr()
    assert [kw["top_k"] for route, kw in calls if route == "/search"] == [5, 7, 8]

    # Enforces _top_k bounds before hitting the server
    calls.clear()
    for bad, expected in (("0", "must be > 0"), ("2000", "must be <= 1000"), ("abc", "must be an integer")):
        with pytest.raises(SystemExit) as exc:
            cli.main(["search", "q", "--top", bad])
        assert exc.value.code == 2 and expected in capsys.readouterr().out
    assert calls == []


def test_grep_top_k_hidden_alias(monkeypatch, capsys, tmp_path) -> None:
    """Explicit full-word `--top-k` alias on `grep` works like `--limit` and stays hidden from `valid_flags`."""
    import pytest

    monkeypatch.setattr(cli, "CONFIG", tmp_path / "config.json")
    calls = []
    hits = [{"path": "x.md", "line": i, "text": f"hit {i}"} for i in range(3)]

    def fake_api(route, **kw):
        calls.append((route, kw))
        return {"hits": hits}

    monkeypatch.setattr(cli, "_api", fake_api)

    # Without dir, with --fixed: value must not be parsed as positional `dir`
    assert cli.main(["grep", "hit", "--fixed", "--top-k", "2"]) == 0
    out = capsys.readouterr().out
    assert "shown: 2" in out and "total: 3" in out and "truncated: true" in out
    assert calls[-1] == ("/grep", {"bundle": None, "q": "hit", "dir": None, "fixed": "true"})

    # With positional dir, `--top-k` after or before positionals (works on Python 3.11 and 3.12)
    assert cli.main(["grep", "hit", "risks", "--fixed", "--top-k", "2"]) == 0
    capsys.readouterr()
    assert calls[-1] == ("/grep", {"bundle": None, "q": "hit", "dir": "risks", "fixed": "true"})

    assert cli.main(["grep", "--top-k=2", "hit", "risks"]) == 0
    capsys.readouterr()
    assert calls[-1] == ("/grep", {"bundle": None, "q": "hit", "dir": "risks", "fixed": None})

    # 0 means all hits, matching --limit 0
    assert cli.main(["grep", "hit", "--top-k", "0"]) == 0
    out = capsys.readouterr().out
    assert "shown: 3" in out and "total: 3" in out and "truncated: false" in out

    # Enforces _limit bounds before hitting the server
    calls.clear()
    for bad, expected in (("-1", "must be >= 0"), ("abc", "must be an integer")):
        with pytest.raises(SystemExit) as exc:
            cli.main(["grep", "hit", "--top-k", bad])
        assert exc.value.code == 2 and expected in capsys.readouterr().out
    assert calls == []

    # Hidden alias stays out of grep's valid_flags
    with pytest.raises(SystemExit) as exc:
        cli.main(["grep", "hit", "--stat"])
    out = capsys.readouterr().out
    assert exc.value.code == 2
    expected_flags = (
        'valid_flags[9]: "--fixed","--full","--ignore-case","--json",'
        '"--limit","--line-number","--max-bytes","--offset","--recursive"'
    )
    assert expected_flags in out
    assert '"--top-k"' not in out


@pytest.mark.parametrize("argv", [
    ["--bundle", "--json", "cat", "x.md"],   # the root's --bundle has no value: a root error, not cat's
    ["-b"],
])
def test_a_root_usage_error_keeps_the_roots_flags_and_help(monkeypatch, capsys, argv) -> None:
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: pytest.fail("a usage error is decided before any request"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    out = capsys.readouterr().out
    assert exc.value.code == 2 and '"ai-wiki --help"' in out and "cat --help" not in out
    assert "search --help" not in out and '"--max-chars"' not in out and '"--top-k"' not in out


def test_an_unknown_command_names_no_flags_and_points_at_the_root_help(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.main(["serach", "x"])
    out = capsys.readouterr().out
    assert exc.value.code == 2 and "invalid choice: 'serach'" in out
    assert "valid_flags" not in out and '"ai-wiki --help"' in out and "serach --help" not in out


@pytest.mark.parametrize(("argv", "message"), [
    (["search", "x", "--fields", "path,nope"], "unknown field(s) for ai-wiki search: nope"),
    (["search", "x", "--fields", " , "], "unknown field(s) for ai-wiki search: (none given)"),
    (["ls", "--fields", "score"], "unknown field(s) for ai-wiki ls: score"),       # a search-only column
    (["search", "x", "--fields", "path", "--json"], "--json already returns complete rows"),
])
def test_fields_are_checked_before_any_request(monkeypatch, capsys, argv, message) -> None:
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: pytest.fail("checked before any request"))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    out = capsys.readouterr().out
    assert exc.value.code == 2 and message in out


def test_fields_pick_columns_in_the_order_given_and_carry_into_the_more_hint(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: {
        "results": [{"path": "x.md", "title": "X", "score": 2.5, "status": "stable"}], "total": 3})
    assert cli.main(["search", "x", "--fields", "score, path,score"]) == 0
    out = capsys.readouterr().out
    assert 'results[1]{score,path}:\n  2.5,"x.md"' in out
    assert '"ai-wiki search \\"x\\" --offset 1 --fields score,path"' in out


def test_empty_results_state_the_zero(monkeypatch, capsys) -> None:
    """An empty table header made agents rerun the same command to confirm "nothing"."""
    routes = {"/search": {"results": [], "total": 0, "retrieval": {"mode": "hybrid"}}, "/grep": {"hits": []},
              "/ls": {"items": []}}
    monkeypatch.setattr(cli, "_api", lambda route, **kw: routes[route])
    assert cli.main(["search", "订阅 率"]) == 0
    out = capsys.readouterr().out
    assert out.startswith('search:\n  result: "0 concepts match \\"订阅 率\\""') and "results[" not in out
    assert 'mode: "hybrid"' in out and "grep" in out and "--fixed" in out
    assert cli.main(["grep", "x"]) == 0
    out = capsys.readouterr().out
    assert out.startswith('grep:\n  result: "0 lines match \\"x\\""') and "hits[" not in out
    assert cli.main(["ls"]) == 0
    out = capsys.readouterr().out
    assert out == 'ls:\n  result: "0 entries in the bundle root"\n'
    assert cli.main(["search", "x", "--json"]) == 0  # JSON stays the envelope with its counts
    assert json.loads(capsys.readouterr().out)["total"] == 0


def test_bundle_rm_requires_flag_without_prompt_or_api(monkeypatch, capsys) -> None:
    import pytest

    monkeypatch.setattr(cli, "_post", lambda *a, **kw: pytest.fail("must validate before API call"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["bundle", "rm", "old-kb"])
    captured = capsys.readouterr()
    assert exc.value.code == 2
    assert captured.err == ""
    assert '"ai-wiki bundle rm old-kb --yes"' in captured.out


def test_cat_truncates_with_full_escape_hatch(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: {"content": "abcdefghij"})
    assert cli.main(["cat", "x.md", "--max-chars", "4"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("abcd\n")
    assert "truncated at 4 of 10 chars" in out
    assert "ai-wiki cat x.md --full" in out

    assert cli.main(["cat", "x.md", "--full"]) == 0
    assert capsys.readouterr().out == "abcdefghij"


def test_cat_json_and_read_tables_surface_okf_metadata(monkeypatch, capsys) -> None:
    metadata = {
        "status": "stable", "trust": "machine-confirmed", "freshness": "stale",
        "verification_current": True,
        "generated_at": "2026-08-13T10:00:00Z", "verified_at": "2026-08-13T11:00:00Z",
        "current_verified_at": "2026-08-13T11:00:00Z", "stale_after": "", "stale_on": "2026-11-11",
        "freshness_basis": "default",  # stale by the 90-day default: a table must tell it from a declared date
    }

    def fake_api(route, **_kwargs):
        if route == "/cat":
            return {"path": "x.md", "content": "body", "metadata": metadata}
        if route == "/ls":
            return {"items": [{"path": "x.md", "kind": "concept", "title": "X", **metadata}]}
        if route == "/search":
            return {
                "results": [{
                    "path": "x.md",
                    "title": "X",
                    "score": 8,
                    "match": {
                        "phrase": True,
                        "coverage": 1.0,
                        "fields": ["title", "body"],
                        "terms": ["x"],
                    },
                    **metadata,
                }],
                "total": 1,
            }
        raise AssertionError(route)

    monkeypatch.setattr(cli, "_api", fake_api)
    assert cli.main(["cat", "x.md", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["metadata"] == metadata

    assert cli.main(["ls"]) == 0
    ls_out = capsys.readouterr().out
    assert "concepts[1]{path,status,trust,freshness,verification_current" in ls_out
    assert "generated_at,verified_at,stale_on,basis,summary}" in ls_out  # the evidence gate's columns
    assert '"machine-confirmed","stale",true' in ls_out and '"2026-11-11","default","stable — X"' in ls_out
    assert cli.main(["ls", "--fields", "all"]) == 0
    assert "generated_at,verified_at,current_verified_at,stale_on,basis,summary}" in capsys.readouterr().out

    assert cli.main(["search", "x"]) == 0
    search_out = capsys.readouterr().out
    assert (
        "verification_current,stale_on,retrieval,terms,context}"
        in search_out
    )
    assert '"2026-11-11","lexical","x",""' in search_out
    assert cli.main(["search", "x", "--fields", "all"]) == 0
    search_out = capsys.readouterr().out
    assert "verification_current,generated_at,verified_at,current_verified_at,stale_on,basis,score" in search_out
    assert '"2026-11-11","default",8' in search_out
    assert "score,retrieval,phrase,coverage,fields,terms,context" in search_out
    assert '8,"lexical",true,1.0,"title|body","x"' in search_out


def test_ls_separates_structural_entries_from_concepts_without_null_columns(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_api", lambda *args, **kwargs: {"items": [
        {
            "path": "features/x.md", "kind": "concept", "type": "Feature", "title": "X",
            "status": "stable", "trust": "machine-confirmed", "freshness": "fresh",
            "verification_current": True, "generated_at": "2026-09-01T00:00:00Z",
            "verified_at": "2026-09-01T00:01:00Z", "current_verified_at": "2026-09-01T00:01:00Z",
        },
        {"path": "features/", "kind": "dir", "concepts": 1, "description": "Product features"},
        {"path": "SCHEMA.md", "kind": "doc", "description": "read first"},
    ]})

    assert cli.main(["ls"]) == 0

    out = capsys.readouterr().out
    assert "concepts[1]{path,status,trust,freshness,verification_current" in out
    assert "entries[2]{path,kind,summary}:" in out
    assert '"features/","dir","1 concepts — Product features"' in out
    assert '"SCHEMA.md","doc","document — read first"' in out
    assert "null" not in out


def test_json_search_and_grep_preserve_truncation_counts(monkeypatch, capsys) -> None:
    def fake_api(route, **_kwargs):
        if route == "/search":
            return {"results": [{"path": "x.md"}], "total": 4}
        if route == "/grep":
            return {"hits": [{"path": "x.md", "line": i, "text": "hit"} for i in range(3)]}
        raise AssertionError(route)

    monkeypatch.setattr(cli, "_api", fake_api)
    assert cli.main(["search", "x", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "results": [{"path": "x.md"}], "shown": 1, "total": 4, "truncated": True,
    }

    assert cli.main(["grep", "x", "--limit", "2", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["shown"] == 2 and result["total"] == 3 and result["truncated"] is True
    assert len(result["hits"]) == 2


def test_log_surfaces_server_total_and_full_escape_hatch(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_api", lambda *args, **kwargs: {
        "lines": ["newest", "next"], "total": 7,
    })

    assert cli.main(["log", "--tail", "2"]) == 0
    out = capsys.readouterr().out
    assert "shown: 2" in out and "total: 7" in out and "truncated: true" in out
    assert '"ai-wiki log --tail 7","show all 7 lines"' in out

    assert cli.main(["log", "--tail", "2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "lines": ["newest", "next"], "shown": 2, "total": 7, "truncated": True,
    }


def test_grep_limit_reports_total_and_escape_hatch(monkeypatch, capsys) -> None:
    hits = [{"path": "x.md", "line": i, "text": f"hit {i}"} for i in range(3)]
    monkeypatch.setattr(cli, "_api", lambda *a, **kw: {"hits": hits})
    assert cli.main(["grep", "hit", "--limit", "2"]) == 0
    out = capsys.readouterr().out
    assert "shown: 2" in out and "total: 3" in out and "truncated: true" in out
    assert "hits[2]{path,line,text}:" in out
    assert '"ai-wiki grep \\"hit\\" --offset 2 --limit 2"' in out


def test_ingest_title_rejects_multiple_inputs_before_api(monkeypatch, capsys) -> None:
    import pytest

    monkeypatch.setattr(cli, "_post", lambda *a, **kw: pytest.fail("must validate before API call"))
    with pytest.raises(SystemExit) as exc:
        cli.main(["ingest", "a.md", "b.md", "--title", "ignored before"])
    assert exc.value.code == 2
    assert "--title requires exactly one input" in capsys.readouterr().out


def test_audit_posts_under_jobs_and_reuses_jobs_polling(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(cli, "_post", lambda route, payload, **kw: calls.append((route, payload, kw)) or {
        "id": "audit1", "kind": "audit", "parent_job": "ingest1", "status": "queued",
    })
    assert cli.main(["-b", "kb", "audit", "ingest1"]) == 0
    assert calls == [("/jobs/ingest1/audit", {}, {"bundle": "kb"})]
    out = capsys.readouterr().out
    assert "audit1" in out and "ai-wiki jobs audit1" in out


def test_ingest_json_submission_receipt(monkeypatch, tmp_path, capsys):
    source = tmp_path / "evidence.md"
    source.write_text("source")
    monkeypatch.setattr(cli, "_active", lambda *_: "kb")
    monkeypatch.setattr(cli, "_post", lambda *args, **kwargs: {
        "id": "existing", "source": "sources/evidence.md.source", "status": "done", "deduplicated": True,
    })
    assert cli.main(["ingest", str(source), "--json"]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["submissions"] == [{
        "input": str(source), "job": "existing", "source": "sources/evidence.md.source", "state": "no-op:done",
    }]


def test_jobs_pending_audit_discovery(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "_active", lambda *_: "kb")
    monkeypatch.setattr(cli, "_api", lambda route, **kw: calls.append((route, kw)) or
                        {"jobs": [], "shown": 0, "total": 0, "truncated": False})
    assert cli.main(["jobs", "--pending-audit", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["total"] == 0
    assert calls == [("/jobs/pending-audit", {"bundle": "kb", "older_than_hours": 24})]


def test_aiwiki_token_env_wins_and_stays_out_of_the_config(monkeypatch, tmp_path: Path, capsys) -> None:
    p = _point_config(monkeypatch, tmp_path)
    assert cli.main(["config", "set", "--endpoint", "https://h/"]) == 0
    assert json.loads(p.read_text())["token"] is None  # an injected agent token is never saved

    monkeypatch.setenv("AIWIKI_TOKEN", "aiw_c_from-env")
    assert cli._conn() == ("https://h/", "aiw_c_from-env")
    cli.main(["config", "set", "--token", "saved"])
    assert cli._conn() == ("https://h/", "aiw_c_from-env")  # env wins over the saved token
    seen = {}
    monkeypatch.setattr(cli, "_send", lambda request, *_: seen.update(auth=request.get_header("Authorization")) or {})
    cli._api("/whoami")
    assert seen["auth"] == "Bearer aiw_c_from-env"

    capsys.readouterr()
    assert cli.main(["config", "show", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["token"] == "aiw_…" and shown["token_source"] == "env:AIWIKI_TOKEN"
    assert "from-env" not in json.dumps(shown)

    monkeypatch.delenv("AIWIKI_TOKEN")
    assert cli._conn() == ("https://h/", "saved")


def test_grep_accepts_grep_habits_and_stays_case_insensitive(monkeypatch, capsys) -> None:
    calls = []
    monkeypatch.setattr(cli, "_api", lambda path, **kw: calls.append((path, kw)) or {"hits": []})
    assert cli.main(["grep", "-i", "Gotenberg"]) == 0
    assert cli.main(["grep", "-F", "a.b(c)"]) == 0
    capsys.readouterr()
    assert calls[0][1]["q"] == "Gotenberg" and calls[0][1]["fixed"] is None
    assert calls[1][1]["fixed"] == "true"


def test_habit_verbs_name_the_real_command(capsys) -> None:
    import pytest

    with pytest.raises(SystemExit) as exc:
        cli.main(["open", "metrics/x.md"])
    assert exc.value.code == 2
    out = capsys.readouterr().out
    assert "`open` is `ai-wiki cat` here" in out
    assert '"ai-wiki cat --help"' in out and "ai-wiki open --help" not in out


def test_read_habit_verbs_run_cat(monkeypatch, capsys) -> None:
    # Agents type `ai-wiki show <path> 2>/dev/null | grep …`: a hint would be filtered away, so these run `cat`.
    calls = []
    document = {"path": "metrics/x.md", "content": "# X\n", "metadata": None}
    monkeypatch.setattr(cli, "_api", lambda route, **kw: calls.append((route, kw)) or document)
    assert cli.main(["cat", "metrics/x.md"]) == 0
    expected = capsys.readouterr().out
    for verb in ("show", "get", "read", "view"):
        assert cli.main(["-b", "solvely-wiki", verb, "./metrics/x.md", "--full"]) == 0
        assert capsys.readouterr().out == expected
    assert {route for route, _ in calls} == {"/cat"} and {kw["path"] for _, kw in calls} == {"metrics/x.md"}
    assert cli.main(["show", "metrics/x.md", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == document

    import pytest

    with pytest.raises(SystemExit):  # a usage error points at `cat`, the command that runs
        cli.main(["view", "--bogus", "metrics/x.md"])
    out = capsys.readouterr().out
    assert '"ai-wiki cat --help"' in out and "ai-wiki view --help" not in out
