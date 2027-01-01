"""ai-wiki CLI — read/maintain a remote OKF wiki over its service API.

One server (URL + token) hosts many *bundles* (knowledge bases). You configure the
connection once, then list / switch / create bundles that live on that server:

    ai-wiki config set --endpoint https://host/   # connect to the server (token: $AIWIKI_TOKEN)
    ai-wiki bundle list                # bundles hosted on the server (active/default state)
    ai-wiki bundle use solvely-web     # switch the active bundle
    ai-wiki bundle create my-kb        # create a new empty bundle on the server
    ai-wiki health                     # reads the active bundle
    ai-wiki -b other search "<q>"      # one-off: read a different bundle for this command

Config lives at ~/.ai-wiki/config.json (override with $AIWIKI_CONFIG):
    {"endpoint": "https://host/", "token": "<tok>", "bundle": "<active-name>"}
$AIWIKI_TOKEN, when set, is used instead of the saved token, so an agent's injected token
never has to be written to the file or a command line (`config set --token` is for a human at
a terminal; hints never advertise it).
Older configs (a flat {endpoint, token}, or the {current, bundles:{...}} form) are read
and migrated transparently.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import math
import os
import posixpath
import random
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Container, Sequence
from pathlib import Path, PurePosixPath

from aiwiki.cli.toon import emit, emit_error, object_lines, scalar, table_lines
from aiwiki.version import VERSION

CONFIG = Path(os.environ.get("AIWIKI_CONFIG", str(Path.home() / ".ai-wiki" / "config.json")))
# Every "how to connect" hint: the token comes from the environment, never a command line an agent may echo.
CONNECT_HINT = "set AIWIKI_TOKEN in the environment, then: ai-wiki config set --endpoint <url>"
# A real User-Agent — the urllib default ("Python-urllib/x") trips Cloudflare bot rules (error 1010).
_UA = f"ai-wiki-cli/{VERSION} (+https://github.com/Scorpion1221/ai-wiki)"
_DESCRIPTION = "Read and maintain a curated OKF knowledge bundle over its service API"
_VERSION_FLAGS = {"-v", "-V", "--version"}
# Commands that never talk to a bundle. Agents told "every ai-wiki command carries -b <bundle>" also send it here
# (`ai-wiki -b kb --version`, `ai-wiki update --check -b kb`; ~2-6 usage errors a day, 2026-11-06): it is dropped.
_BUNDLELESS = {"update", "skill"}
_DEFAULT_MAX_BYTES = 7500
_DEFAULT_CAT_BYTES = 7500
_DEFAULT_CAT_CHARS = 8000
_DEFAULT_SEARCH_TOP_K = 8
_DEFAULT_GREP_LIMIT = 20
_DEFAULT_GREP_SNIPPET_CHARS = 160
_DEFAULT_LS_LIMIT = 30
_DEFAULT_LINKS_LIMIT = 20
_TOP_K_MAX = 1000  # the server's top_k limit (service app.py: le=1000)
# A read (GET) is retried through a restarting server: these statuses (Cloudflare, in front of the
# production server, answers 520-524, or 530 for a tunnel, while its origin restarts), a timeout, a TLS
# read error, or a refused, reset or dropped connection, backing off from _RETRY_BASE_S (doubling,
# jittered) up to _RETRY_CAP_S; a retry may run for what is left of the window, a last one at least
# _RETRY_FLOOR_S. A GET through _http (doctor, admin, maint, review, workspace) retries network
# failures and any HTTP status explicitly passed in retry_statuses (doctor passes _RETRY_STATUSES;
# maint/review/workspace idempotent GETs pass _TRANSIENT_GET_STATUSES, which omits 524);
# other callers read every status themselves.
_RETRY_STATUSES = {502, 503, 504, 520, 521, 522, 523, 524, 530}
# Fail-fast transient proxy/origin statuses without 524 (Cloudflare's 100 s origin timeout):
# retrying 524 on heavy writer GETs (/audit/backlog, /maint/status, /workspace) would double a
# 100 s stall to 200 s+ and pile load onto an already busy writer.
_TRANSIENT_GET_STATUSES = frozenset(_RETRY_STATUSES - {524})
_SECONDS_MAX = 86400  # $AIWIKI_TIMEOUT / $AIWIKI_RETRY_S: a day; far more overflows a socket timeout
_RETRY_BASE_S = 0.5
_RETRY_CAP_S = 4.0
_RETRY_FLOOR_S = 3.0  # the slowest search answers in about 2 s
# Verbs agents type from habit (cat/kubectl/git) and the command that does it here. The read verbs
# run `cat` itself: agents pipe it through `2>/dev/null | grep`, which hides any hint.
_CAT_ALIASES = ("show", "get", "read", "view")
_COMMAND_HABITS = {
    "open": "cat", "print": "cat",
    "find": "search", "query": "search", "lookup": "search",
    "list": "ls", "tree": "ls -R",
    "rg": "grep",
    "help": "--help", "status": "health", "whoami": "config show",
}
_STATE_DIR = Path("~/.ai-wiki/state")  # expanded when used, so help and tests never pin a home
_CACHE_DIR = Path("~/.ai-wiki/cache")  # expanded when used for `cat --save` file handoff
_JSON_ERRORS = False  # set per command line: under --json an error is one JSON object, not TOON
# TOON search/ls rows: every column a command can show, in display order, and the default subset: what the
# Skill's evidence gate reads (status, trust, freshness, current verification and its dates) plus, for search,
# what says why a row matched. `--fields a,b|all` asks for others; --json always returns complete rows.
_SEARCH_FIELDS = ("path", "title", "status", "trust", "freshness", "verification_current", "generated_at",
                  "verified_at", "current_verified_at", "stale_on", "basis", "score", "retrieval", "phrase",
                  "coverage", "fields", "terms", "context")
_SEARCH_DEFAULT = ("path", "title", "status", "trust", "freshness", "verification_current", "stale_on",
                   "retrieval", "terms", "context")
_LS_FIELDS = ("path", "status", "trust", "freshness", "verification_current", "generated_at", "verified_at",
              "current_verified_at", "stale_on", "basis", "summary")
_LS_DEFAULT = ("path", "status", "trust", "freshness", "verification_current", "generated_at", "verified_at",
               "stale_on", "basis", "summary")


class _AxiParser(argparse.ArgumentParser):
    """Argparse with agent-readable usage failures on stdout.

    Abbreviated flags are refused (``--lim`` is not ``--limit``): a guessed flag returns plausible output for
    a flag the caller never meant. A usage error lists the failing command's flags, so one turn corrects it."""

    def __init__(self, *args, command_path: str = "ai-wiki", **kwargs):
        self.command_path = command_path
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def flags(self) -> list[str]:
        """One spelling per visible option (the long one when it has one); ``--help`` always passes."""
        return sorted(max(action.option_strings, key=len) for action in self._actions
                      if action.option_strings and action.help is not argparse.SUPPRESS
                      and not isinstance(action, argparse._HelpAction))

    def leaf(self, args: list[str]) -> _AxiParser:
        """The (sub)command parser ``args`` names: argparse reports a subcommand's unknown flag from the root.

        It stops where argparse would fail at the current level: at ``--``, or at an option missing its value
        (``--bundle --json``), so a root error keeps the root's flags and help."""
        parser, i = self, 0
        while i < len(args):
            arg = args[i]
            if arg == "--":
                break
            if arg.startswith("-"):
                action = parser._option_string_actions.get(arg)
                if action is not None and action.nargs != 0:  # `-b kb`: kb is a value, not a command
                    if i + 1 >= len(args) or args[i + 1].startswith("-"):
                        break
                    i += 1
                i += 1
                continue
            choices = next((action.choices for action in parser._actions
                            if isinstance(action, argparse._SubParsersAction)), None)
            if not choices or arg not in choices:
                break
            parser, i = choices[arg], i + 1
        return parser

    def error(self, message: str) -> None:
        owner = getattr(self, "owner", self)  # the root names the subcommand it was parsing
        # The root's own command_path guesses a subcommand for later failures; a root usage error is the root's.
        commands = [f"{'ai-wiki' if owner is self and hasattr(self, 'owner') else owner.command_path} --help"]
        flags = owner.flags()
        wrong = re.search(r"invalid choice: '([^']+)'", message)
        if wrong and owner.prog == "ai-wiki":  # an unknown command has no help of its own
            word, commands, flags = wrong.group(1), ["ai-wiki --help"], []
            # Agents reach for filesystem/kubectl verbs; name the command they meant.
            meant = _COMMAND_HABITS.get(word)
            if meant:
                message = f"{message}; `{word}` is `ai-wiki {meant}` here"
                # A command that needs no argument is worth running; else read its help.
                if meant in ("health", "config show"):
                    commands.insert(0, f"ai-wiki {meant}")
                elif meant != "--help":
                    commands.insert(0, f"ai-wiki {meant.split()[0]} --help")
        if owner.command_path == "ai-wiki cat" and message.startswith("unrecognized arguments:"):
            raw_args = list(getattr(self, "raw_args", ()))
            cat_paths: list[str] = []
            bundle_arg: str | None = None
            seen_verb = False
            bad_flag = False
            i = 0
            while i < len(raw_args):
                tok = raw_args[i]
                if not seen_verb:
                    if tok == "--":
                        if i + 1 < len(raw_args) and raw_args[i + 1] in ("cat", *_CAT_ALIASES):
                            seen_verb = True
                            cat_paths.extend(raw_args[i + 2:])
                        break
                    if tok in ("-b", "--bundle"):
                        if i + 1 < len(raw_args):
                            bundle_arg = raw_args[i + 1]
                        i += 2
                        continue
                    if tok.startswith("--bundle="):
                        bundle_arg = tok.split("=", 1)[1]
                        i += 1
                        continue
                    if tok.startswith("-"):
                        i += 1
                        continue
                    if tok in ("cat", *_CAT_ALIASES):
                        seen_verb = True
                    i += 1
                    continue
                if tok == "--":
                    cat_paths.extend(raw_args[i + 1:])
                    break
                if tok.startswith("-") and tok != "-":
                    opt_name = tok.split("=", 1)[0]
                    opt = owner._option_string_actions.get(opt_name)
                    if opt is None:
                        bad_flag = True
                        break
                    if opt.nargs != 0 and "=" not in tok:
                        i += 2
                        continue
                    i += 1
                    continue
                cat_paths.append(tok)
                i += 1
            if not bad_flag and len(cat_paths) >= 2:
                prefix = f"ai-wiki -b {shlex.quote(bundle_arg)} cat" if bundle_arg else "ai-wiki cat"
                message = (
                    "cat takes one path per command "
                    "(run each in its own tool call to avoid runtime output truncation)"
                )
                commands = [f"{prefix} {shlex.quote(p)}" for p in cat_paths] + ["ai-wiki cat --help"]
        _error(
            message,
            kind="usage",
            usage=owner.format_usage(),
            flags=flags,
            commands=tuple(commands),
        )
        raise SystemExit(2)


def _error(message: str, *, kind: str, usage: str | None = None, flags: Sequence[str] = (),
           commands: Sequence[str] = ()) -> None:
    """The standard error on stdout: TOON, or under --json one object shaped like the other JSON errors."""
    if _JSON_ERRORS:
        print(json.dumps({"error": message, "kind": kind, **({"valid_flags": list(flags)} if flags else {}),
                          **({"help": commands[0]} if commands else {})}, ensure_ascii=False))
    else:
        emit_error(message, kind=kind, usage=usage, flags=flags, commands=commands)


def _fail(message: str, *, help_command: str | None = None, code: int = 1) -> None:
    _error(message, kind="usage" if code == 2 else "error",
           commands=((help_command,) if help_command else ()))
    raise SystemExit(code)


def _examples(*commands: str) -> str:
    return "examples:\n" + "\n".join(f"  {command}" for command in commands)


def _limit(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("must be an integer") from None
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0 (0 means no limit)")
    return parsed


def _positive(value: str) -> int:
    parsed = _limit(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return parsed


def _top_k(value: str) -> int:
    parsed = _positive(value)
    if parsed > _TOP_K_MAX:
        raise argparse.ArgumentTypeError(f"must be <= {_TOP_K_MAX}, the server's maximum")
    return parsed


def _pair(value: str) -> tuple[str, str]:
    path, _sep, reason = value.partition(":")
    if not path or not reason.strip():
        raise argparse.ArgumentTypeError("expected PATH:REASON")
    return path, reason


def _retirement(value: str) -> tuple[str, str]:
    path, reason = _pair(value)
    # PATH:SUPERSEDED_BY:REASON is --deprecate's form: a reason opening with a concept path and a colon
    # would silently drop that successor. A source file (sources/…, or a bare file name) opens a reason fine.
    successor = re.match(r"((?!sources/)[\w.-]+(?:/[\w.-]+)+\.md):", reason.strip())
    if successor:
        raise argparse.ArgumentTypeError(
            f"the reason opens with the concept path {successor.group(1)}: name a successor with "
            "--deprecate PATH:SUPERSEDED_BY:REASON, or reword the reason")
    return path, reason


def _triple(value: str) -> tuple[str, str, str]:
    path, successor, reason = (value.split(":", 2) + ["", ""])[:3]
    if not path or not successor or not reason.strip():
        raise argparse.ArgumentTypeError("expected PATH:SUPERSEDED_BY:REASON")
    return path, successor, reason


def _run(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise argparse.ArgumentTypeError(
            "empty value (do not assume $MULTICA_ISSUE_ID is exported in the shell; "
            "pass the explicit issue UUID or run id, 1-128 of A-Z a-z 0-9 _ . : @ / -)"
        )
    if stripped.startswith("$"):
        raise argparse.ArgumentTypeError(
            f"unexpanded shell variable {stripped!r} (do not assume $MULTICA_ISSUE_ID is exported in the shell; "
            "pass the explicit issue UUID or run id, 1-128 of A-Z a-z 0-9 _ . : @ / -)"
        )
    if not re.fullmatch(r"[\w.:@/-]{1,128}", value):
        raise argparse.ArgumentTypeError("1-128 of A-Z a-z 0-9 _ . : @ / -")
    return value


def _compatible(service_version: object) -> bool:
    """Client and writer interoperate when their major.minor versions match."""
    def major_minor(value: object) -> list[str] | None:
        parts = str(value or "").split(".")[:2]
        return parts if len(parts) == 2 and all(part.isdigit() for part in parts) else None

    client = major_minor(VERSION)
    return client is not None and client == major_minor(service_version)


def _drop_unused_bundle(args: list[str]) -> list[str]:
    """``args`` without its ``-b/--bundle NAME`` (or ``--bundle=NAME``) when the command uses no bundle: a bare
    version probe or ``update``/``skill``. Any other command keeps it exactly as given, and so does anything that
    was not a well-formed bundle argument: a NAME that looks like an option (``update -b --check``, from an empty
    ``$BUNDLE``, must stay a usage error, not become a full install) and anything after ``--``."""
    rest, bundle, i = [], False, 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            rest += args[i:]
            break
        if arg in ("-b", "--bundle"):
            if i + 1 >= len(args) or args[i + 1].startswith("-"):
                return args
            bundle, i = True, i + 2
            continue
        if arg.startswith("--bundle="):
            bundle, i = True, i + 1
            continue
        rest.append(arg)
        i += 1
    if not bundle or not rest:
        return args
    if (len(rest) == 1 and rest[0] in _VERSION_FLAGS) or rest[0] in _BUNDLELESS:
        return rest
    return args


def _command_path(args: list[str]) -> str:
    """Best command path for self-correcting root-level argparse errors."""
    positionals: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg in ("-b", "--bundle"):
            skip = True
            continue
        if not arg.startswith("-"):
            positionals.append(arg)
    if not positionals:
        return "ai-wiki"
    if positionals[0] in _CAT_ALIASES:
        positionals[0] = "cat"
    depth = 2 if positionals[0] in ("bundle", "config", "workspace", "concept", "admin", "maint", "review") \
        and len(positionals) > 1 else 1
    return "ai-wiki " + " ".join(positionals[:depth])


def _load() -> dict:
    if not CONFIG.is_file():
        return {}
    try:
        data = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _fail(f"cannot read valid JSON config from {CONFIG}", help_command="ai-wiki config set --help")
    if not isinstance(data, dict):
        _fail(f"config must contain a JSON object: {CONFIG}", help_command="ai-wiki config set --help")
    return data


def _normalize(cfg: dict) -> dict:
    """Coerce historical connection config, preserving optional local agent settings.

    - new form: {endpoint, token, bundle} — passed through.
    - legacy flat: {endpoint, token} — gets bundle=None.
    - old multi-endpoint: {current, bundles:{name:{endpoint,token}}} — those "bundles" were
      really separate servers; we adopt the active one's endpoint+token as the connection.
    """
    agent = {"agent": cfg["agent"]} if "agent" in cfg else {}
    if "endpoint" in cfg:
        return {**agent, "endpoint": cfg.get("endpoint"), "token": cfg.get("token"), "bundle": cfg.get("bundle")}
    if "bundles" in cfg:  # migrate the old multi-endpoint schema
        b = (cfg.get("bundles") or {}).get(cfg.get("current") or "") or {}
        return {**agent, "endpoint": b.get("endpoint"), "token": b.get("token"), "bundle": None}
    return {**agent, "endpoint": None, "token": None, "bundle": None}


def _save(cfg: dict) -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")
    CONFIG.chmod(0o600)


def _token(cfg: dict) -> str | None:
    """$AIWIKI_TOKEN wins over the saved token; surrounding whitespace (a CRLF line end) is not part of it."""
    return str(os.environ.get("AIWIKI_TOKEN") or cfg.get("token") or "").strip() or None


def _conn(*, network: bool = False) -> tuple[str, str]:
    """The configured endpoint and token, else the CLI's error. With ``network`` (``_http``) an endpoint
    that is no http(s) URL raises OSError instead, so doctor, admin, maint, review and workspace report
    it in their own result, as they report an unreachable server."""
    cfg = _normalize(_load())
    token = _token(cfg)
    if not cfg.get("endpoint") or not token:
        _fail("not configured: endpoint and token (saved or $AIWIKI_TOKEN) are required",
              help_command=CONNECT_HINT)
    if not token.isprintable():  # a header cannot carry it, and the error must not echo it
        _fail("the token (saved or $AIWIKI_TOKEN) contains an unprintable character", help_command=CONNECT_HINT)
    try:
        scheme = urllib.parse.urlsplit(cfg["endpoint"]).scheme
    except ValueError:
        scheme = ""
    if scheme.lower() not in ("http", "https"):
        message = f"the endpoint {cfg['endpoint']!r} is not an http(s) URL"
        if network:
            raise OSError(message)
        _fail(message, help_command=CONNECT_HINT)
    return cfg["endpoint"], token


def _active(override: str | None = None) -> str | None:
    """The bundle a command targets: -b override, else the saved active bundle, else None
    (let the server pick its default)."""
    return override or _normalize(_load()).get("bundle")


def _api(route: str, *, bundle: str | None = None, raise_on: Container[int] = (), **params) -> dict:
    endpoint, token = _conn()
    if bundle is not None:
        params["bundle"] = bundle
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    url = f"{endpoint.rstrip('/')}{route}" + (f"?{qs}" if qs else "")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": _UA})
    return _send(req, raise_on)


def _post(route: str, payload: dict, *, bundle: str | None = None, method: str = "POST") -> dict:
    endpoint, token = _conn()
    url = f"{endpoint.rstrip('/')}{route}"
    if bundle is not None:
        url += "?" + urllib.parse.urlencode({"bundle": bundle})
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": _UA},
        method=method,
    )
    return _send(req)


def _http(method: str, route: str, *, bundle: str | None = None, params: dict | None = None,
          data: bytes | None = None, headers: dict | None = None, timeout: float = 60,
          retry_s: float | None = None, retry_statuses: Container[int] = ()):
    """One request, answered as ``(status, headers, body)`` whatever its status.

    Only a network failure raises (``OSError``: ``URLError``, a timeout, a truncated or
    garbled answer, an endpoint that is no http(s) URL), so a caller can retry it; the
    returned headers are looked up case-insensitively.

    A GET whose failure a lossy line causes (``_transient``: a timeout, the TLS handshake's
    included, or a refused, reset or dropped connection) or whose HTTP status is listed in
    ``retry_statuses`` is sent again with jittered backoff until ``retry_s`` (default
    $AIWIKI_RETRY_S, else 20; 0 never retries) seconds after that first failure, each attempt
    with the whole ``timeout``: counted from the first attempt, a window shorter than the
    timeout would never resend the one that timed out. So a GET gives up within 2 x ``timeout``
    + the window. Any other method is sent once.
    """
    endpoint, token = _conn(network=True)
    query = {k: v for k, v in {**(params or {}), "bundle": bundle}.items() if v is not None}
    url = f"{endpoint.rstrip('/')}{route}" + (f"?{urllib.parse.urlencode(query)}" if query else "")
    sent = {"Authorization": f"Bearer {token}", "User-Agent": _UA, **(headers or {})}
    if data is not None:
        sent.setdefault("Content-Type", "application/json")
    window = 0 if method != "GET" else _seconds("AIWIKI_RETRY_S", 20) if retry_s is None else retry_s
    deadline, attempt = None, 0
    while True:
        attempt += 1
        # A new Request each attempt: a proxy handler rewrites the one it sends (host, type,
        # selector), so a resent one would leave the TLS tunnel with the token in plain text.
        req = urllib.request.Request(url, data=data, headers=sent, method=method)
        try:
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return r.status, r.headers, r.read()
            except urllib.error.HTTPError as e:  # every non-2xx, a 304 included
                body = e.read()
                if method == "GET" and e.code in retry_statuses:
                    if deadline is None:
                        deadline = time.monotonic() + window
                    if _backoff(attempt, deadline, f"status {e.code}"):
                        continue
                return e.code, e.headers, body
        except (OSError, http.client.HTTPException) as exc:
            if deadline is None:
                deadline = time.monotonic() + window
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if _transient(exc) and _backoff(attempt, deadline, _why(cause)):
                continue
            if isinstance(exc, http.client.HTTPException):  # IncompleteRead, BadStatusLine: the answer was lost
                raise OSError(f"{type(exc).__name__}: {exc}") from exc
            raise


class _Refused(Exception):
    """An error answer whose status the caller asked to handle itself (``_api``'s ``raise_on``)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _seconds(name: str, default: float, *, positive: bool = False) -> float:
    """A duration in seconds from the environment, at most _SECONDS_MAX; a malformed one is a usage error naming it."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0 or value > _SECONDS_MAX or (positive and value == 0):
        _fail(f"${name} must be a number of seconds {'> 0' if positive else '>= 0'} and <= {_SECONDS_MAX}, "
              f"not {raw!r}", code=2)
    return value


def _transient(exc: object) -> bool:
    """A failure a restarting server or a lossy line causes: a read may try again.

    urllib wraps a failure while connecting (the TLS handshake included) in ``URLError`` and leaves
    one while reading the answer bare. Any TLS error reading the answer is a garbled or cut answer;
    of the handshake's only a cut stream is one, a certificate or protocol fault is setup and fails.
    """
    if isinstance(exc, ssl.SSLError) and not isinstance(exc, ssl.SSLCertVerificationError):
        return True
    cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(cause, http.client.InvalidURL):
        return False
    return isinstance(cause, (TimeoutError, ConnectionError, http.client.HTTPException, ssl.SSLEOFError,
                              ssl.SSLZeroReturnError, ssl.SSLSyscallError))


def _why(exc: object) -> str:
    for kind, text in ((TimeoutError, "timed out"),
                       (http.client.RemoteDisconnected, "the server closed the connection without answering"),
                       (http.client.IncompleteRead, "the answer was cut short"),
                       (ConnectionRefusedError, "connection refused"), (ConnectionResetError, "connection reset")):
        if isinstance(exc, kind):
            return text
    return f"{type(exc).__name__}: {exc}" if isinstance(exc, BaseException) and str(exc) else str(exc)


def _backoff(attempt: int, deadline: float, why: str) -> bool:
    """Wait before trying a read again; False once its retry budget is spent."""
    left = deadline - time.monotonic()
    if left <= 0:
        return False
    step = min(_RETRY_CAP_S, _RETRY_BASE_S * 2 ** min(attempt - 1, 64))  # 2 ** 1024 overflows a float
    delay = min(left, step / 2 + random.uniform(0, step / 2))  # jittered, so clients do not retry in step
    print(f"ai-wiki: {why}; retrying in {delay:.1f}s", file=sys.stderr)  # stdout stays the answer alone
    time.sleep(delay)
    return True


def _rejection(status: int, raw: bytes) -> str:
    """The message for an error answer, with the server's detail; a 422 names each field and its fault."""
    try:
        payload = json.loads(raw)
    except ValueError:
        payload = None
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, list):  # FastAPI validation: [{"loc": ["query", "top_k"], "msg": "…"}, …]
        faults = []
        for item in detail:
            if isinstance(item, dict):
                loc = item.get("loc")  # [where, field, …]; any other shape names no field
                field = ".".join(str(part) for part in loc[1:]) if isinstance(loc, list) else ""
                faults.append(f"{field or 'request'}: {item.get('msg')}")
        detail = "; ".join(faults)
    message = f"server rejected the request (status {status})"
    if isinstance(detail, str) and detail.strip():
        message += f": {detail.strip()}"
    return message


def _send(req: urllib.request.Request, raise_on: Container[int] = ()) -> dict:
    """One API call: its JSON answer, else the CLI's error and exit 1, never a traceback.

    A read (GET) rides out a restarting server: a 502/503/504 (or Cloudflare's 520-524/530), a timeout,
    a TLS read error, or a refused, reset or dropped connection is tried again with jittered exponential backoff until
    $AIWIKI_RETRY_S seconds after its first attempt began (default 20; 0 never retries). A write is
    never sent twice: the server may have applied it. $AIWIKI_TIMEOUT bounds each attempt (default
    30 s) and a retry gets only what is left of the window, a last one at least _RETRY_FLOOR_S, so a
    read gives up within max($AIWIKI_TIMEOUT, $AIWIKI_RETRY_S + _RETRY_FLOOR_S) seconds (30 at the
    defaults, as before retries) and a timed-out one is resent only when the timeout is the shorter.
    An error answer whose status is in ``raise_on`` raises ``_Refused`` for the caller instead.
    """
    timeout = _seconds("AIWIKI_TIMEOUT", 30, positive=True)
    read = req.get_method() == "GET"
    deadline = time.monotonic() + (_seconds("AIWIKI_RETRY_S", 20) if read else 0)
    attempt = 0

    while True:
        attempt += 1
        tried = f" (after {attempt} attempts)" if attempt > 1 else ""
        wait = timeout if attempt == 1 else min(timeout, max(deadline - time.monotonic(), _RETRY_FLOOR_S))
        # A new Request each attempt, as in _http: a proxy handler rewrites the one it sends.
        sent = urllib.request.Request(req.full_url, data=req.data, headers=req.headers, method=req.get_method())
        try:
            with urllib.request.urlopen(sent, timeout=wait) as r:
                body = r.read()
            break
        except urllib.error.HTTPError as e:
            try:
                raw = e.read()
            except (OSError, http.client.HTTPException):
                raw = b""
            if read and e.code in _RETRY_STATUSES and _backoff(attempt, deadline, f"status {e.code}"):
                continue
            message = _rejection(e.code, raw) + tried
            if not read and e.code in (502, 504, 520, 524):  # a gateway may have passed it on before it gave up
                message += "; the write may have been applied, so check before sending it again"
            if e.code in raise_on:
                raise _Refused(e.code, message) from None
            _fail(message, help_command="ai-wiki config show" if e.code == 401 else None)
        except (OSError, http.client.HTTPException) as exc:
            cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if read and _transient(exc) and _backoff(attempt, deadline, _why(cause)):
                continue
            if isinstance(cause, TimeoutError):
                knob = "$AIWIKI_TIMEOUT" if wait == timeout else "$AIWIKI_RETRY_S"  # the window cut it short
                message = f"the ai-wiki server did not answer within {round(wait, 1):g}s (timed out; {knob})"
            else:
                message = f"cannot reach the configured ai-wiki server: {_why(cause)}"
            if not read and _transient(exc) and not isinstance(cause, ConnectionRefusedError):
                message += "; the write may have been applied, so check before sending it again"
            _fail(message + tried, help_command="ai-wiki config show")
        except ValueError:  # a host or header urllib cannot encode; its text may quote the token, so not shown
            _fail("cannot build a request from the configured endpoint and token", help_command="ai-wiki config show")
    if not body:
        return {}
    try:
        return json.loads(body)
    except ValueError:
        _fail("server returned an invalid response (expected JSON)")


def _executable() -> str:
    raw = shutil.which(sys.argv[0]) or sys.argv[0]
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except OSError:
        resolved = raw
    home = str(Path.home())
    return "~" + resolved[len(home):] if resolved.startswith(home + os.sep) else resolved


def _ls_summary(item: dict) -> str:
    kind = item.get("kind")
    if kind == "dir":
        prefix = f"{item.get('concepts', 0)} concepts"
        detail = item.get("description") or ""
    elif kind == "file":
        prefix, detail = f"{item.get('bytes', 0)}B", ""
    elif kind == "doc":
        prefix, detail = "document", item.get("description") or ""
    else:
        prefix = "/".join(value for value in (item.get("type"), item.get("status")) if value) or "concept"
        detail = item.get("title") or ""
    return f"{prefix} — {detail}" if detail else prefix


def _search_context(result: dict, max_chars: int = 100) -> str:
    """Compact relevance context for TOON search rows: snippet/description plus hub or supersession cue."""
    snippet = " ".join(str(result.get("snippet") or "").split())
    desc = " ".join(str(result.get("description") or "").split())
    body = snippet or desc
    if snippet and desc and len(snippet) < 48:
        body = f"{desc[:55]} — {snippet}"
    tags: list[str] = []
    sup = result.get("superseded_by")
    if isinstance(sup, str) and sup.strip():
        tags.append(f"[superseded_by: {sup.strip()}]")
    hub = result.get("hub")
    if isinstance(hub, str) and hub.strip():
        tags.append(f"[hub: {hub.strip()}]")
    suffix = (" " + " ".join(tags)) if tags else ""
    if not body:
        return suffix.strip()
    budget = max(32, max_chars - len(suffix))
    if len(body) > budget:
        body = body[:budget - 1].rstrip() + "…"
    return f"{body}{suffix}"


def _search_row(result: dict) -> dict:
    match = result.get("match") if isinstance(result.get("match"), dict) else {}
    return {
        "path": result.get("path"),
        "title": result.get("title"),
        "status": result.get("status"),
        "trust": result.get("trust"),
        "freshness": result.get("freshness"),
        "verification_current": result.get("verification_current"),
        "generated_at": result.get("generated_at"),
        "verified_at": result.get("verified_at"),
        "current_verified_at": result.get("current_verified_at"),
        "stale_on": result.get("stale_on") or "",
        "basis": result.get("freshness_basis") or "",
        "score": result.get("score"),
        "retrieval": result.get("retrieval") or "lexical",
        "phrase": bool(match.get("phrase")),
        "coverage": match.get("coverage"),
        "fields": "|".join(map(str, match.get("fields") or [])),
        "terms": "|".join(map(str, match.get("terms") or [])),
        "context": _search_context(result),
    }


def _bundle_path(value: str | None) -> str | None:
    """A bundle-relative path as agents type it: a leading `/` or `./` names the bundle root."""
    if value is None:
        return None
    value = value.removeprefix("/")
    while value.startswith("./"):
        value = value[2:]
    return "" if value == "." else value


def _require_dir(path: str, bundle: str | None) -> None:
    """After an empty ls/grep of `path`: fail unless it is a directory (one listing of its parent)."""
    parent, _sep, name = path.strip("/").rpartition("/")
    items = _api("/ls", bundle=bundle, dir=parent or None, show_all="true").get("items") or []
    kinds = {item.get("kind") for item in items if str(item.get("path", "")).rstrip("/").rpartition("/")[2] == name}
    if "dir" not in kinds:
        _fail(f"{path}: {'not a directory' if kinds else 'no such directory'} in this bundle",
              help_command=f"ai-wiki ls {parent}" if parent and items else "ai-wiki ls")


def _not_found(refused: _Refused, verb: str, path: str, bundle: str | None) -> None:
    """A 404 from cat/links: the error, naming the concepts the path probably meant.

    Candidates share its file name (``.md`` added when missing) in any directory; finding them
    costs one recursive listing, only on this path, and a failed listing just suggests a search.
    """
    if "no such bundle" in str(refused):
        _fail(str(refused), help_command="ai-wiki bundle list")
    name = posixpath.basename(path.rstrip("/"))
    name += "" if name.endswith(".md") else ".md"
    ls_params = {
        "recursive": "true",
        "kind": "concept" if verb == "links" else "concept,doc",
        "paths_only": "true",
    }
    if verb != "links":
        ls_params["exclude_sources"] = "true"
    try:
        status, _headers, body = _http("GET", "/ls", bundle=bundle, params=ls_params,
                                       timeout=_seconds("AIWIKI_TIMEOUT", 30, positive=True), retry_s=0)
        items = json.loads(body).get("items") if status == 200 else None
    except (OSError, ValueError, AttributeError):
        items = None
    paths = [str(item.get("path")) for item in items or () if isinstance(item, dict)
             and item.get("kind") in (("concept",) if verb == "links" else ("concept", "doc"))]
    found = [candidate for candidate in paths
             if posixpath.basename(candidate).lower() == name.lower() and candidate != path]
    found = sorted(found, key=lambda candidate: candidate != f"{path}.md")[:5]  # the path plus .md first
    commands = [f"ai-wiki {verb} {candidate}" for candidate in found]
    if not found and any(candidate.startswith(path.rstrip("/") + "/") for candidate in paths):
        commands = [f"ai-wiki ls {path.rstrip('/')}"]  # a directory
    stem = name.removesuffix(".md").replace("-", " ").replace("_", " ")
    _error(str(refused) + (f"; did you mean {', '.join(found)}?" if found else ""), kind="error",
           commands=commands or [f"ai-wiki search {json.dumps(stem, ensure_ascii=False)}"])
    raise SystemExit(1)


def _fold_sources(content: str, path: str) -> str:
    """A concept preview: its frontmatter's top-level ``sources:`` list becomes a one-line count.

    The list can outweigh the whole preview budget. Lines are removed as written, never
    re-serialized, so every other key stays verbatim; an unusual shape is left alone.
    """
    lines = content.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return content
    close = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
    start = next((i for i in range(1, close or 0) if re.fullmatch(r"sources:[ \t]*", lines[i].rstrip("\r\n"))),
                 None)
    if start is None:
        return content
    end = start + 1  # the block runs to the next top-level line; a comment, even at column 0, is not one
    while end < close and (not lines[end].strip() or lines[end][:1] in " \t-#"):
        end += 1
    while not lines[end - 1].strip() or lines[end - 1].startswith("#"):  # those after it stay with the next key
        end -= 1
    block = [line for line in lines[start + 1:end] if line.strip() and not line.lstrip().startswith("#")]
    first = re.match(r"( *)-(?:[ \t]|$)", block[0]) if block else None
    if first is None:  # a flow list or a scalar: not the shape this folds
        return content
    item = re.compile(f"{first.group(1)}-(?:[ \t]|$)")
    count = sum(1 for line in block if item.match(line))
    folded = (f"sources: <{count} {'entry' if count == 1 else 'entries'}; "
              f"run `ai-wiki cat {path} --full` to see them>\n")
    return "".join(lines[:start]) + folded + "".join(lines[end:])


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _utf8_prefix_len(text: str, max_bytes: int) -> int:
    if not text:
        return 0
    if max_bytes <= 0:
        return 1
    prefix = text[:max_bytes].encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return len(prefix) if prefix else 1


def _resolve_max_bytes(cli_val: int | None, default: int = _DEFAULT_MAX_BYTES) -> int:
    if cli_val is not None:
        return cli_val
    raw = os.environ.get("AIWIKI_MAX_BYTES", "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        _fail(f"AIWIKI_MAX_BYTES must be an integer >= 0 (got {raw!r})", code=2)
    if parsed < 0:
        _fail(f"AIWIKI_MAX_BYTES must be >= 0 (got {raw!r})", code=2)
    return parsed


def _chunk_body_budget(max_bytes: int) -> int:
    """Reserve room for compact gate banner + remaining TOC / next-chunk help footer."""
    if max_bytes <= 0:
        return 0
    if max_bytes < 450:
        return max(1, max_bytes - (max_bytes // 4))
    reserve = min(1500, max(350, max_bytes // 5))
    return max(1, min(max_bytes, max_bytes - reserve))


def _chunk_text(text: str, max_bytes: int) -> list[str]:
    """Losslessly partition ``text`` into UTF-8 byte-bounded chunks along heading/paragraph/line boundaries.

    Invariant: ``"".join(_chunk_text(text, max_bytes)) == text`` for every input.
    """
    if not text or max_bytes <= 0 or _utf8_len(text) <= max_bytes:
        return [text]
    lines = text.splitlines(keepends=True)
    meta: list[tuple[str, int, bool, bool]] = []
    fence: str | None = None
    for line in lines:
        raw = line.rstrip("\r\n")
        stripped = raw.lstrip()
        is_heading = False
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
        elif fence is None and re.match(r"^#{1,6}\s+\S", raw):
            is_heading = True
        meta.append((line, _utf8_len(line), is_heading, not raw.strip()))

    chunks: list[str] = []
    i = 0
    n = len(meta)
    min_bytes = int(max_bytes * 0.45)
    while i < n:
        if meta[i][1] > max_bytes:
            rem = meta[i][0]
            while rem:
                if _utf8_len(rem) <= max_bytes:
                    chunks.append(rem)
                    break
                cut = _utf8_prefix_len(rem, max_bytes)
                chunks.append(rem[:cut])
                rem = rem[cut:]
            i += 1
            continue
        acc = 0
        j = i
        while j < n and acc + meta[j][1] <= max_bytes:
            acc += meta[j][1]
            j += 1
        if j == n:
            chunks.append("".join(m[0] for m in meta[i:j]))
            break
        best = j
        running = acc
        found_heading = False
        for k in range(j, i, -1):
            if k < n and meta[k][2] and running >= min_bytes:
                best = k
                found_heading = True
                break
            running -= meta[k - 1][1]
        if not found_heading:
            running = acc
            for k in range(j, i, -1):
                if meta[k - 1][3] and running >= min_bytes:
                    best = k
                    break
                running -= meta[k - 1][1]
        chunks.append("".join(m[0] for m in meta[i:best]))
        i = best
    return chunks


def _trim_grep_line(text: str, pattern: str, fixed: bool, max_chars: int = _DEFAULT_GREP_SNIPPET_CHARS) -> str:
    """Keep a match-centered window of a long grep hit line so one wide table row cannot blow the byte budget."""
    clean = " ".join(text.splitlines())
    if len(clean) <= max_chars:
        return clean
    start = 0
    end = 0
    if fixed:
        idx = clean.lower().find(pattern.lower())
        if idx >= 0:
            start, end = idx, idx + len(pattern)
    else:
        try:
            m = re.search(pattern, clean, re.IGNORECASE)
        except re.error:
            m = None
        if m is not None:
            start, end = m.start(), m.end()
    match_len = max(1, end - start)
    pad = max(16, (max_chars - match_len) // 2)
    win_start = max(0, start - pad)
    win_end = min(len(clean), win_start + max_chars)
    if win_end - win_start < max_chars:
        win_start = max(0, win_end - max_chars)
    prefix = "…" if win_start > 0 else ""
    suffix = "…" if win_end < len(clean) else ""
    return f"{prefix}{clean[win_start:win_end].strip()}{suffix}"


def _budget_table_rows(rows: Sequence[dict], fields: Sequence[str], name: str,
                       max_bytes: int, reserve_bytes: int = 0, *,
                       allow_empty: bool = False) -> tuple[list[dict], bool]:
    """Keep as many complete TOON table rows as fit inside ``max_bytes - reserve_bytes``.

    When ``allow_empty`` is False (default), keeps at least 1 row if non-empty; when True,
    drops all rows if even the first row would exceed ``max_bytes``.
    """
    data = list(rows)
    if not data or max_bytes <= 0:
        return data, False
    header = f"{name}[{len(data)}]{{{','.join(fields)}}}:\n"
    used = _utf8_len(header) + reserve_bytes
    kept: list[dict] = []
    for row in data:
        line = "  " + ",".join(scalar(row.get(f)) for f in fields) + "\n"
        line_b = _utf8_len(line)
        if (kept or allow_empty) and used + line_b > max_bytes:
            return kept, True
        kept.append(row)
        used += line_b
    return kept, False


def _save_concept_file(content: str, path: str, bundle: str | None, out_path: str | None) -> Path:
    """Atomically write complete raw concept content to disk for file-tool reading."""
    if out_path:
        dest = Path(out_path).expanduser().resolve()
    else:
        pure = PurePosixPath(path)
        if (
            pure.is_absolute()
            or not pure.parts
            or any(part in ("..", ".", "") or "\\" in part for part in pure.parts)
        ):
            _fail(f"cannot cache unsafe concept path: {path!r}", code=2)
        bname = re.sub(r"[^A-Za-z0-9._-]+", "_", (bundle or "default").strip()) or "default"
        if bname in (".", ".."):
            bname = "default"
        cache_root = (_CACHE_DIR.expanduser() / bname).resolve()
        dest = (cache_root / Path(*pure.parts)).resolve()
        if not dest.is_relative_to(cache_root) or dest == cache_root:
            _fail(f"cannot cache unsafe concept path: {path!r}", code=2)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(dest)
    except OSError as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        _fail(
            f"cannot write {dest}: {exc.strerror or exc}",
            help_command=f"ai-wiki cat {shlex.quote(path)} --out /tmp/concept.md",
            code=1,
        )
    return dest


def _parse_markdown_sections(content: str) -> list[dict]:
    """Extract markdown ATX heading sections from a concept body (ignoring frontmatter and code fences)."""
    lines = content.splitlines(keepends=True)
    line_offsets: list[int] = []
    pos = 0
    for line in lines:
        line_offsets.append(pos)
        pos += len(line)
    line_offsets.append(pos)
    body_start = 0
    if lines and lines[0].rstrip("\r\n") == "---":
        close = next((i for i in range(1, len(lines)) if lines[i].rstrip("\r\n") == "---"), None)
        if close is not None:
            body_start = close + 1
    headings: list[tuple[int, int, str]] = []  # (line_idx, level, title)
    fence: str | None = None
    for idx in range(body_start, len(lines)):
        raw = lines[idx].rstrip("\r\n")
        stripped = raw.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if fence is None:
                fence = marker
            elif fence == marker:
                fence = None
            continue
        if fence is not None:
            continue
        m = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", raw)
        if m:
            headings.append((idx, len(m.group(1)), m.group(2).strip()))
    sections: list[dict] = []
    for pos_i, (start, level, title) in enumerate(headings):
        end = len(lines)
        for next_start, next_level, _ in headings[pos_i + 1:]:
            if next_level <= level:
                end = next_start
                break
        text = "".join(lines[start:end])
        sections.append({
            "index": pos_i + 1,
            "level": level,
            "heading": title,
            "bytes": _utf8_len(text),
            "chars": len(text),
            "start_line": start,
            "end_line": end,
            "start_char": line_offsets[start],
            "end_char": line_offsets[end],
            "content": text,
        })
    return sections


def _norm_section(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("`", "")).strip().lower()


def _match_section(sections: list[dict], query: str) -> tuple[dict | None, list[str]]:
    """Find best heading match: 1-based --toc index (N or #N), then raw exact/substring,
    then backtick-stripped and whitespace-collapsed exact/substring."""
    raw = query.strip()
    if not raw:
        return None, []
    idx_match = re.fullmatch(r"#?([0-9]+)", raw)
    if idx_match:
        idx = int(idx_match.group(1))
        if 1 <= idx <= len(sections):
            return sections[idx - 1], []
        return None, []
    needle = raw.lower()
    exact = [s for s in sections if s["heading"].strip().lower() == needle]
    if exact:
        return exact[0], [s["heading"] for s in exact[1:]]
    sub = [s for s in sections if needle in s["heading"].strip().lower()]
    if sub:
        return sub[0], [s["heading"] for s in sub[1:]]
    norm_needle = _norm_section(raw)
    if not norm_needle:
        return None, []
    norm_exact = [s for s in sections if _norm_section(s["heading"]) == norm_needle]
    if norm_exact:
        return norm_exact[0], [s["heading"] for s in norm_exact[1:]]
    norm_sub = [s for s in sections if norm_needle in _norm_section(s["heading"])]
    if norm_sub:
        return norm_sub[0], [s["heading"] for s in norm_sub[1:]]
    return None, []


def _resolve_sections(sections: list[dict], query: str) -> tuple[list[dict], list[str]]:
    """Resolve a --section spec: single index/heading, range (2-4), or comma list (1,3-5).

    Deduplicates nested subsections already spanned by a selected parent heading.
    Plain single indices (N / #N) fail closed when out of range; multi-part numeric specs
    that fall outside section bounds (e.g. dated headings like '2026-12' or '1,000') fall
    through to heading substring matching.
    """
    raw = query.strip()
    if not raw:
        return [], []
    if re.fullmatch(r"#?[0-9]+", raw):
        matched, others = _match_section(sections, raw)
        return ([matched] if matched is not None else []), others
    if re.fullmatch(r"#?[0-9]+(?:\s*-\s*#?[0-9]+)?(?:\s*,\s*#?[0-9]+(?:\s*-\s*#?[0-9]+)?)*", raw):
        picked: list[dict] = []
        seen_idx: set[int] = set()
        valid_spec = True
        for part in raw.split(","):
            token = part.strip()
            m_range = re.fullmatch(r"#?([0-9]+)\s*-\s*#?([0-9]+)", token)
            if m_range:
                lo, hi = int(m_range.group(1)), int(m_range.group(2))
                if lo < 1 or hi < lo or hi > len(sections):
                    valid_spec = False
                    break
                indices: Sequence[int] = range(lo, hi + 1)
            else:
                idx = int(token.lstrip("#"))
                if idx < 1 or idx > len(sections):
                    valid_spec = False
                    break
                indices = (idx,)
            for idx in indices:
                if idx not in seen_idx:
                    seen_idx.add(idx)
                    picked.append(sections[idx - 1])
        if valid_spec and picked:
            deduped: list[dict] = []
            for s in picked:
                if any(
                    other is not s
                    and other["start_line"] <= s["start_line"]
                    and s["end_line"] <= other["end_line"]
                    for other in picked
                ):
                    continue
                deduped.append(s)
            return deduped, []
    matched, others = _match_section(sections, raw)
    return ([matched] if matched is not None else []), others


def _cat_meta_banner(path: str, metadata: dict | None, section: str | None = None,
                     chunk: tuple[int, int] | None = None) -> str:
    parts: list[str] = []
    if isinstance(metadata, dict):
        parts.extend([
            f"status={metadata.get('status')}",
            f"trust={metadata.get('trust')}",
            f"freshness={metadata.get('freshness')}",
            f"verification_current={metadata.get('verification_current')}",
        ])
        if metadata.get("verified_at"):
            parts.append(f"verified_at={metadata['verified_at']}")
        if metadata.get("stale_on"):
            parts.append(f"stale_on={metadata['stale_on']}")
    if section:
        parts.append(f"section={section}")
    if chunk is not None:
        parts.append(f"chunk={chunk[0]}/{chunk[1]}")
    tail = f" | {' | '.join(parts)}" if parts else ""
    return f"<!-- ai-wiki: {path}{tail} -->\n"


def _count_lines(shown: int, total: int | None = None, *, offset: int = 0) -> list[str]:
    values: dict[str, object] = {"shown": shown}
    if offset > 0:
        values["offset"] = offset
    if total is not None:
        values["total"] = total
        values["truncated"] = (offset + shown) < total
    return object_lines("count", values)


def _fields(raw: str | None, default: tuple[str, ...], valid: tuple[str, ...], command: str,
            as_json: bool) -> tuple[str, ...]:
    """``--fields a,b`` / ``--fields all`` -> the TOON columns, checked before any request (exit 2 if wrong)."""
    if raw is None:
        return default
    if as_json:
        _fail(f"--fields picks TOON columns; {command} --json already returns complete rows: drop one of them",
              help_command=f"{command} --help", code=2)
    if raw.strip() == "all":
        return valid
    chosen = tuple(dict.fromkeys(name.strip() for name in raw.split(",") if name.strip()))
    unknown = [name for name in chosen if name not in valid]
    if unknown or not chosen:
        _fail(f"unknown field(s) for {command}: {', '.join(unknown) or '(none given)'}; "
              f"valid: {','.join(valid)} or all", help_command=f"{command} --help", code=2)
    return chosen


LARK_TIMEOUT = "lark-cli timed out"


def _lark_fetch(url: str, identity: str | None = None) -> tuple[dict | None, str | None]:
    """A Feishu/Lark doc read here with lark-cli: ``(payload, None)``, else ``(None, why)``;
    ``why`` is LARK_TIMEOUT when it took too long, which is no answer about access.

    The writer never fetches URLs: a member reads a doc as themself, the maintainer's host as
    the wiki's read-only app (``identity`` bot)."""
    tool = shutil.which("lark-cli")
    if tool is None:
        return None, "lark-cli is not installed here"
    try:
        done = subprocess.run([tool, "docs", "+fetch", "--doc", url, "--doc-format", "markdown",
                               *(("--as", identity) if identity else ())],
                              capture_output=True, text=True, timeout=120, check=False)
        document = json.loads(done.stdout)["data"]["document"]
        content = document["content"]
    except subprocess.TimeoutExpired:
        return None, LARK_TIMEOUT
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None, "lark-cli could not read it"
    if done.returncode or not isinstance(content, str) or not content.strip():
        return None, f"lark-cli could not read it (exit {done.returncode})"
    heading = next((line[2:].strip() for line in content.splitlines() if line.startswith("# ")), None)
    fetched = {"tool": "lark-cli", **({"as": identity} if identity else {}),
               **{key: document[key] for key in ("document_id", "revision_id")
                  if isinstance(document.get(key), str | int)}}
    return {"text": content, "title": heading, "url": url, "fetched": fetched}, None


def _home() -> int:
    from aiwiki.cli.update import cached_notice

    notice = cached_notice()  # what the last `ai-wiki update [--check]` saw; no network here
    identity = object_lines(None, {"bin": _executable(), "description": _DESCRIPTION,
                                   **({"update": f"{notice}: run `ai-wiki update && hash -r`"} if notice else {})})
    print("\n".join(identity))
    cfg = _normalize(_load())
    if not cfg.get("endpoint") or not _token(cfg):
        print()
        emit(
            object_lines("connection", {"configured": False}),
            table_lines("help", ({
                "command": CONNECT_HINT,
                "purpose": "connect to a server",
            },), ("command", "purpose")),
        )
        return 0

    bundle = _active()
    health = _api("/health", bundle=bundle)
    listing = _api("/ls", bundle=bundle)
    directories = [item for item in listing.get("items", []) if item.get("kind") == "dir"]
    print()
    emit(
        object_lines("bundle", {
            "name": health.get("bundle"),
            "concepts": health.get("concepts", 0),
            "okf_version": health.get("okf_version"),
            "git_revision": health.get("git_revision"),
            "status_counts": health.get("by_status") or {},
            "trust_counts": health.get("by_trust") or {},
            "freshness_counts": health.get("by_freshness") or {},
        }),
        table_lines("directories", directories, ("path", "concepts")),
        table_lines("help", (
            {"command": "ai-wiki cat SCHEMA.md", "purpose": "read conventions"},
            {"command": "ai-wiki search \"<query>\"", "purpose": "find concepts"},
            {"command": "ai-wiki ls <dir>", "purpose": "browse a directory"},
        ), ("command", "purpose")),
    )
    return 0


def main(argv=None) -> int:
    global _JSON_ERRORS
    args = list(sys.argv[1:] if argv is None else argv)
    # A prefix of --json is a usage error (abbreviations are refused), but the caller asked for JSON: so is the error.
    _JSON_ERRORS = any(len(arg) > 2 and "--json".startswith(arg) for arg in args)
    args = _drop_unused_bundle(args)
    if len(args) == 1 and args[0] in _VERSION_FLAGS:
        print(VERSION)
        return 0
    if not args:
        return _home()

    common = {"formatter_class": argparse.RawDescriptionHelpFormatter}
    ap = _AxiParser(
        prog="ai-wiki",
        description=_DESCRIPTION,
        epilog=_examples(
            "ai-wiki",
            "ai-wiki search \"subscription rate\"",
            "ai-wiki -b other cat SCHEMA.md",
        ),
        **common,
    )
    # global: one-off override of the active bundle, e.g. `ai-wiki -b other search "…"`
    ap.add_argument("-b", "--bundle", metavar="NAME",
                    help="target this bundle on the server for this command (overrides active)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # bundle management — bundles live on the server; these talk to it (except `use`)
    pb = sub.add_parser(
        "bundle", help="list/switch/create bundles hosted on the server",
        command_path="ai-wiki bundle",
        epilog=_examples("ai-wiki bundle list", "ai-wiki bundle use <name>"),
        **common,
    )
    pbsub = pb.add_subparsers(dest="action", required=True)
    pbl = pbsub.add_parser(
        "list", help="list bundles hosted on the server",
        command_path="ai-wiki bundle list",
        epilog=_examples("ai-wiki bundle list"), **common,
    )
    pbl.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    pbu = pbsub.add_parser(
        "use", help="switch the active bundle (saved locally)",
        command_path="ai-wiki bundle use",
        epilog=_examples("ai-wiki bundle use solvely-web"), **common,
    )
    pbu.add_argument("name")
    pbc = pbsub.add_parser(
        "create", help="create a new empty bundle on the server",
        command_path="ai-wiki bundle create",
        epilog=_examples("ai-wiki bundle create my-kb"), **common,
    )
    pbc.add_argument("name")
    pbr = pbsub.add_parser(
        "rm", help="delete a bundle on the server (requires --yes)",
        command_path="ai-wiki bundle rm",
        epilog=_examples("ai-wiki bundle rm old-kb --yes"), **common,
    )
    pbr.add_argument("name")
    pbr.add_argument("-y", "--yes", action="store_true", help="confirm irreversible deletion (required)")

    # connection config
    c = sub.add_parser(
        "config", help="show config / set the server endpoint+token",
        command_path="ai-wiki config",
        epilog=_examples("ai-wiki config show", "ai-wiki config set --endpoint <url>")
        + "\n\nThe token comes from $AIWIKI_TOKEN in the environment, which wins over a saved one.",
        **common,
    )
    csub = c.add_subparsers(dest="action", required=True)
    cset = csub.add_parser(
        "set", help="save an endpoint and/or token",
        command_path="ai-wiki config set",
        epilog=_examples(
            "ai-wiki config set --endpoint https://wiki.example.com",
        ) + "\n\nThe token comes from $AIWIKI_TOKEN in the environment, which wins over a saved one.", **common,
    )
    cset.add_argument("--endpoint")
    cset.add_argument("--token", help="save a token: for a human at a terminal; agents use AIWIKI_TOKEN")
    cshow = csub.add_parser(
        "show", help="show the current connection with token redacted",
        command_path="ai-wiki config show",
        epilog=_examples("ai-wiki config show"), **common,
    )
    cshow.add_argument("--json", action="store_true", help="emit JSON instead of TOON")

    p_health = sub.add_parser(
        "health", help="bundle status manifest", command_path="ai-wiki health",
        epilog=_examples("ai-wiki health", "ai-wiki -b other health"), **common,
    )
    p_health.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    p_ls = sub.add_parser(
        "ls", help="list a level (like ls); -R recurse, -a hidden", command_path="ai-wiki ls",
        epilog=_examples("ai-wiki ls", "ai-wiki ls metrics", "ai-wiki ls features --offset 30",
                         "ai-wiki ls metrics --fields path,status,current_verified_at"), **common,
    )
    p_ls.add_argument("dir", nargs="?")
    p_ls.add_argument("-R", "--recursive", action="store_true", help="recurse, flat (like ls -R)")
    p_ls.add_argument("-a", "--all", action="store_true", help="include dotfiles (like ls -a)")
    p_ls.add_argument("--limit", type=_limit, default=_DEFAULT_LS_LIMIT,
                      help=f"maximum items to print; 0 means all (default: {_DEFAULT_LS_LIMIT})")
    p_ls.add_argument("--offset", type=_limit, default=0, help="skip the first N items (default: 0)")
    p_ls.add_argument("--full", action="store_true", help="print all items without limit or byte cap")
    p_ls.add_argument("--max-bytes", type=_limit, default=None,
                      help=f"UTF-8 byte budget for TOON output; 0 disables cap "
                           f"(default: {_DEFAULT_MAX_BYTES} or $AIWIKI_MAX_BYTES)")
    p_ls.add_argument("--json", action="store_true", help="emit the complete entry array as JSON")
    p_ls.add_argument("--fields", metavar="A,B|all",
                      help=f"concept columns (default: {','.join(_LS_DEFAULT)}; all: {','.join(_LS_FIELDS)})")
    p_cat = sub.add_parser(
        "cat", aliases=_CAT_ALIASES, help="print a concept; large files use progressive chunked reads by default",
        command_path="ai-wiki cat",
        epilog=_examples("ai-wiki cat metrics/subscription-rate.md",
                         "ai-wiki cat metrics/subscription-rate.md --chunk 2",
                         "ai-wiki cat metrics/subscription-rate.md --toc",
                         "ai-wiki cat metrics/subscription-rate.md --section 2",
                         "ai-wiki cat metrics/subscription-rate.md --section 2-4",
                         "ai-wiki cat metrics/subscription-rate.md --section 'SQL'",
                         "ai-wiki cat metrics/subscription-rate.md --save",
                         "ai-wiki cat SCHEMA.md --full"), **common,
    )
    p_cat.set_defaults(cmd="cat")  # an alias dispatches as `cat`
    p_cat.add_argument("path")
    p_cat.add_argument("--json", action="store_true",
                       help="emit content plus derived OKF metadata as JSON")
    p_cat.add_argument("--full", action="store_true", help="print complete content verbatim")
    p_cat.add_argument("--max-chars", type=_positive, default=None,
                       help="character preview cap (legacy override; "
                            f"default uses UTF-8 byte budget {_DEFAULT_CAT_BYTES}B)")
    p_cat.add_argument("--max-bytes", type=_limit, default=None,
                       help="UTF-8 byte budget for progressive output; 0 disables cap "
                            f"(default: {_DEFAULT_CAT_BYTES} or $AIWIKI_MAX_BYTES)")
    p_cat.add_argument("--toc", action="store_true",
                       help="print metadata and 1-based numbered heading outline with byte/char sizes")
    p_cat.add_argument("--offset", type=_limit, default=0,
                       help="skip the first N sections in --toc output (default: 0)")
    p_cat.add_argument("--section", metavar="SPEC",
                       help="print markdown section(s) by 1-based --toc index (N, N-M, N,M, or quoted '#N') or "
                            "case-insensitive heading substring (use single quotes if heading has backticks or $)")
    p_cat.add_argument("--chunk", type=_positive, default=None,
                       help="read 1-based lossless sequential chunk K (works on full doc or giant --section)")
    p_cat.add_argument("--save", action="store_true",
                       help="save raw doc to ~/.ai-wiki/cache/ and print a compact receipt for file-read tools")
    p_cat.add_argument("--out", metavar="FILE",
                       help="save complete raw doc to FILE and print a compact receipt for file-read tools")
    p_grep = sub.add_parser(
        "grep", help="regex search across concepts", command_path="ai-wiki grep",
        epilog=_examples("ai-wiki grep \"subscription.*rate\"", "ai-wiki grep \"metrics/x.md\" --fixed",
                         "ai-wiki grep gotenberg features --offset 20",
                         "ai-wiki grep -rni gotenberg   # always recursive, numbered, case-insensitive"),
        **common,
    )
    p_grep.add_argument("pattern")
    p_grep.add_argument("dir", nargs="?", help="only concepts under this directory (default: all)")
    p_grep.add_argument("-F", "--fixed", action="store_true", help="literal search (escape regex metacharacters)")
    # grep habits: matching is always case-insensitive, recursive and line-numbered, so -i, -r
    # and -n are accepted and change nothing.
    p_grep.add_argument("-i", "--ignore-case", action="store_true",
                        help="accepted for grep habit; matching is always case-insensitive")
    p_grep.add_argument("-r", "--recursive", action="store_true",
                        help="accepted for grep habit; every concept below the directory is searched")
    p_grep.add_argument("-n", "--line-number", action="store_true",
                        help="accepted for grep habit; every hit carries its line number")
    p_grep.add_argument("--limit", type=_limit, default=_DEFAULT_GREP_LIMIT,
                        help=f"maximum hits to print; 0 means all "
                             f"(default: {_DEFAULT_GREP_LIMIT}; --top-k N is the same)")
    # search habit: --top-k N is --limit N.
    p_grep.add_argument("--top-k", dest="limit", type=_limit, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p_grep.add_argument("--offset", type=_limit, default=0, help="skip the first N hits (default: 0)")
    p_grep.add_argument("--full", action="store_true", help="print untruncated hit lines without byte cap")
    p_grep.add_argument("--max-bytes", type=_limit, default=None,
                        help="UTF-8 byte budget for TOON output; 0 disables cap "
                             f"(default: {_DEFAULT_MAX_BYTES} or $AIWIKI_MAX_BYTES)")
    p_grep.add_argument("--json", action="store_true", help="emit hits and truncation counts as JSON")
    p_search = sub.add_parser(
        "search", help="ranked lexical/hybrid search (CJK-aware)", command_path="ai-wiki search",
        epilog=_examples("ai-wiki search \"subscription rate\"", "ai-wiki search \"订阅率\" --offset 8",
                         "ai-wiki search \"订阅率\" --fields path,title,score,phrase,context"),
        **common,
    )
    p_search.add_argument("query")
    p_search.add_argument("--top-k", type=_top_k, default=_DEFAULT_SEARCH_TOP_K,
                          help=f"maximum results, at most {_TOP_K_MAX} "
                               f"(default: {_DEFAULT_SEARCH_TOP_K}; --top N and --limit N are the same)")
    # head/SQL and search habits: --limit N and --top N are --top-k N.
    p_search.add_argument("--limit", dest="top_k", type=_top_k, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p_search.add_argument("--top", dest="top_k", type=_top_k, default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    p_search.add_argument("--offset", type=_limit, default=0, help="skip the first N ranked results (default: 0)")
    p_search.add_argument("--full", action="store_true", help="disable UTF-8 byte cap on TOON search output")
    p_search.add_argument("--max-bytes", type=_limit, default=None,
                          help="UTF-8 byte budget for TOON output; 0 disables cap "
                               f"(default: {_DEFAULT_MAX_BYTES} or $AIWIKI_MAX_BYTES)")
    p_search.add_argument("--json", action="store_true", help="emit results and truncation counts as JSON")
    p_search.add_argument("--fields", metavar="A,B|all",
                          help=f"result columns (default: {','.join(_SEARCH_DEFAULT)}; "
                               f"all: {','.join(_SEARCH_FIELDS)})")
    p_links = sub.add_parser(
        "links", help="link graph of a concept: outbound + inbound (backlinks)", command_path="ai-wiki links",
        epilog=_examples("ai-wiki links metrics/subscription-rate.md",
                         "ai-wiki links hubs/ai-writing-tools-hub.md --offset 20"), **common,
    )
    p_links.add_argument("path")
    p_links.add_argument("--limit", type=_limit, default=_DEFAULT_LINKS_LIMIT,
                         help=f"maximum links per direction; 0 means all (default: {_DEFAULT_LINKS_LIMIT})")
    p_links.add_argument("--offset", type=_limit, default=0, help="skip the first N links per direction (default: 0)")
    p_links.add_argument("--full", action="store_true", help="print all links without limit or byte cap")
    p_links.add_argument("--max-bytes", type=_limit, default=None,
                         help="UTF-8 byte budget for TOON output; 0 disables cap "
                              f"(default: {_DEFAULT_MAX_BYTES} or $AIWIKI_MAX_BYTES)")
    p_links.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    p_log = sub.add_parser(
        "log", help="recent change ledger", command_path="ai-wiki log",
        epilog=_examples("ai-wiki log", "ai-wiki log --tail 100"), **common,
    )
    p_log.add_argument("--tail", type=_limit, default=30, help="number of lines; 0 returns none (default: 30)")
    p_log.add_argument("--json", action="store_true", help="emit lines and truncation counts as JSON")
    p_ing = sub.add_parser(
        "ingest", help="submit source(s) for curation into the active bundle", command_path="ai-wiki ingest",
        epilog=_examples(
            "ai-wiki ingest notes.md",
            "ai-wiki ingest report.pdf chart.png",
            "cat notes.md | ai-wiki ingest - --title \"Research notes\"",
            "ai-wiki ingest https://example.feishu.cn/docx/<token>",
        ), **common,
    )
    p_ing.add_argument("files", nargs="*", help="file(s) or http(s) link(s); omit or '-' to read stdin; lark-cli "
                                                "reads a Feishu/Lark doc link here, as you")
    p_ing.add_argument("--title", help="title for the source (requires exactly one input)")
    p_ing.add_argument("--json", action="store_true", help="emit submission receipts as JSON")
    p_audit = sub.add_parser(
        "audit", help="adversarially review a completed ingest job", command_path="ai-wiki audit",
        epilog=_examples("ai-wiki audit <ingest-job-id>"), **common,
    )
    p_audit.add_argument("ingest_job_id")
    p_audit.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    p_jobs = sub.add_parser(
        "jobs", help="check an ingest or audit job by id", command_path="ai-wiki jobs",
        epilog=_examples("ai-wiki jobs <job-id>"), **common,
    )
    p_jobs.add_argument("job_id", nargs="?")
    p_jobs.add_argument("--pending-audit", action="store_true", help="list successful ingests missing an audit")
    p_jobs.add_argument("--older-than-hours", type=_limit, default=24, help="minimum pending age (default: 24)")
    p_jobs.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    p_maintain = sub.add_parser(
        "maintain", help="resume a durable source manifest through ingest and audit",
        command_path="ai-wiki maintain",
        epilog=_examples(
            "ai-wiki -b my-kb maintain --manifest sources.json --state-dir ~/.ai-wiki/maintenance/my-kb",
            "ai-wiki -b my-kb maintain --state-dir ~/.ai-wiki/maintenance/my-kb --retry-now",
            "ai-wiki maintain --state-dir ~/.ai-wiki/maintenance/my-kb --status",
            "ai-wiki maintain --state-dir ~/.ai-wiki/maintenance/my-kb --drop 1fcfb67c --reason 'superseded by X'",
        ), **common,
    )
    p_maintain.add_argument("--manifest", type=Path, help="add sources; omit to resume saved work only")
    p_maintain.add_argument("--state-dir", required=True, type=Path, help="persistent, single-writer state directory")
    p_maintain.add_argument("--audit-pending", action="store_true",
                            help="also discover orphaned ingests older than 24h")
    p_maintain.add_argument("--retry-now", action="store_true",
                            help="skip retry cooldowns once; never bypasses attempt caps, "
                                 "non-retryable failures, or rollback gates")
    p_maintain.add_argument("--status", action="store_true",
                            help="print the saved state summary offline (no network, no lock)")
    p_maintain.add_argument("--drop", metavar="SHA256_PREFIX",
                            help="abandon one pending/needs_repair source for good (needs --reason); "
                                 "newer versions of its identity stop waiting behind it")
    p_maintain.add_argument("--reason", help="why the --drop source is abandoned (kept in state)")
    p_maintain.add_argument("--import-only", action="store_true",
                            help="freeze manifest sources and import listed job receipts; submit nothing")
    p_maintain.add_argument("--poll-seconds", type=_limit, default=15, help="job poll interval (default: 15)")
    p_maintain.add_argument("--wait-seconds", type=_positive, default=3600,
                            help="maximum wait per stage; timeout preserves job ID (default: 3600)")
    p_maintain.add_argument("--json", action="store_true",
                            help="emit the run summary as JSON (receipts stay in <state-dir>/state.json)")
    from aiwiki.cli import admin, maint, review

    admin.add_parser(sub, common)
    maint.add_parser(sub, common)
    review.add_parser(sub, common)

    # curation through changesets (design §3): a local workspace judged by the gate's own code
    p_doctor = sub.add_parser(
        "doctor", help="preflight a role: API contract, exact scopes, bundle, state dir, tools (exit 4 fails)",
        command_path="ai-wiki doctor",
        epilog=_examples("ai-wiki doctor --role curator", "ai-wiki doctor --role auditor --json"), **common,
    )
    p_doctor.add_argument("--role", required=True, choices=("curator", "auditor", "reviewer", "member"))
    p_doctor.add_argument("--state-dir", type=Path, default=_STATE_DIR, help=f"default: {_STATE_DIR}")
    p_doctor.add_argument("--skills-dir", type=Path, help="report the role's installed skills by digest")
    p_doctor.add_argument("--json", action="store_true", help="emit JSON instead of TOON")
    p_skill = sub.add_parser(
        "skill", help="the agent skills this ai-wiki ships: status, or install them (they move with the CLI)",
        command_path="ai-wiki skill",
        epilog=_examples("ai-wiki skill", "ai-wiki skill install", "ai-wiki skill install --dir <skills dir>"),
        **common,
    )
    p_skill.add_argument("action", nargs="?", choices=("install",), help="install (default: show status)")
    p_skill.add_argument("names", nargs="*", metavar="SKILL", help="install only these (default: all)")
    p_skill.add_argument("--dir",
                         help="the agent's skills directory (default: $AIWIKI_SKILLS_HOME, else "
                              "~/.agents/shared-skills if it exists, else ~/.agents/skills)")
    p_update = sub.add_parser(
        "update", help="install main's head with uv, then its skills (--check only reports)",
        command_path="ai-wiki update", epilog=_examples("ai-wiki update --check", "ai-wiki update"), **common,
    )
    p_update.add_argument("--check", action="store_true", help="report installed vs latest and skill status")
    p_update.add_argument("--state-dir", action="append", metavar="DIR",
                          help=f"also refuse while a run of this state directory is live, e.g. a legacy `maintain` "
                               f"ledger (repeatable; {_STATE_DIR} is always checked)")
    p_ws = sub.add_parser(
        "workspace", help="pull the published bundle into a local workspace; show local changes",
        command_path="ai-wiki workspace",
        epilog=_examples("ai-wiki workspace pull --dir ws", "ai-wiki workspace status --dir ws",
                         "ai-wiki workspace diff --dir ws --stamped --item <item>"), **common,
    )
    wsub = p_ws.add_subparsers(dest="action", required=True)
    p_pull = wsub.add_parser(
        "pull", help="fetch the published revision; local edits of paths the server changed become <path>.mine "
                     "(exit 7)", command_path="ai-wiki workspace pull",
        epilog=_examples("ai-wiki -b solvely-wiki workspace pull --dir ws"), **common,
    )
    p_status = wsub.add_parser(
        "status", help="list local changes against the pulled base", command_path="ai-wiki workspace status",
        epilog=_examples("ai-wiki workspace status --dir ws"), **common,
    )
    p_diff = wsub.add_parser(
        "diff", help="unified diff of local changes; --stamped shows the bytes the service would commit",
        command_path="ai-wiki workspace diff",
        epilog=_examples("ai-wiki workspace diff --dir ws", "ai-wiki workspace diff --dir ws --stamped --item <item>"),
        **common,
    )
    p_diff.add_argument("--stamped", action="store_true", help="diff against the service-stamped result")
    p_concept = sub.add_parser(
        "concept", help="scaffold a concept without service-owned keys", command_path="ai-wiki concept",
        epilog=_examples("ai-wiki concept new metrics/x.md --type Metric --title X --description D --tags a,b "
                         "--source-id s"), **common,
    )
    p_new = p_concept.add_subparsers(dest="action", required=True).add_parser(
        "new", help="write the frontmatter skeleton; you write the body", command_path="ai-wiki concept new",
        epilog=_examples('ai-wiki concept new decisions/x.md --type Decision --title "X" --description "…" '
                         "--tags checkout,recovery --source-id x-status"), **common,
    )
    p_new.add_argument("path", help="bundle-relative concept path, e.g. decisions/x.md")
    p_new.add_argument("--type", required=True)
    p_new.add_argument("--title", required=True)
    p_new.add_argument("--description", required=True)
    p_new.add_argument("--tags", required=True, help="comma-separated")
    p_new.add_argument("--source-id", required=True, help="the evidence id the concept cites as evidence:packet")
    p_validate = sub.add_parser(
        "validate", help="judge the workspace's changeset locally with the service gate's code (exit 6 rejects)",
        command_path="ai-wiki validate",
        epilog=_examples("ai-wiki validate --dir ws --item <item>", "ai-wiki validate --dir ws --json"), **common,
    )
    p_propose = sub.add_parser(
        "propose", help="validate, then submit the workspace's changeset to the writer gate",
        command_path="ai-wiki propose",
        epilog=_examples("ai-wiki propose --dir ws --item <item> --run WAIO-612",
                         "ai-wiki propose --dir ws --upload notes.md --source-id notes-2026-09 --dry-run"), **common,
    )
    p_propose.add_argument("--dry-run", action="store_true", help="ask the writer for its verdict; commit nothing")
    p_propose.add_argument("--no-close", action="store_true", help="leave the work item open (more changesets follow)")
    p_propose.add_argument("--wait", type=_positive, default=1800,
                           help="seconds to follow a queued job (default: 1800)")
    p_propose.add_argument("--state-dir", type=Path, default=_STATE_DIR,
                           help=f"the maintenance run's state directory, where it records the proposal "
                                f"(default: {_STATE_DIR})")
    for parser in (p_pull, p_status, p_diff, p_new, p_validate, p_propose):
        parser.add_argument("--dir", default=".", help="the workspace directory (default: .)")
    for parser in (p_diff, p_validate, p_propose):
        evidence = parser.add_mutually_exclusive_group(required=parser is p_propose)
        evidence.add_argument("--item", action="append",
                              help="cite the frozen evidence of this work item (it_<id>); repeat it to curate "
                                   "a batch the run holds in one changeset")
        evidence.add_argument("--upload", help="cite this file as the evidence packet (needs --source-id)")
        parser.add_argument("--source-id", help="the evidence id the concepts cite (default: the one they cite)")
        parser.add_argument("--deprecate", action="append", type=_triple, metavar="PATH:SUPERSEDED_BY:REASON",
                            help="deprecate PATH in favour of the live concept SUPERSEDED_BY, for REASON")
        parser.add_argument("--retire", action="append", type=_retirement, metavar="PATH:REASON",
                            help="deprecate PATH with no successor: what it describes ended and nothing replaced "
                                 "it (an experiment that stopped), for REASON")
        parser.add_argument("--allow-shrink", action="append", type=_pair, metavar="PATH:REASON",
                            help="let PATH's body shrink below 70%% of its base, for REASON")
        parser.add_argument("--allow-retype", action="append", type=_pair, metavar="PATH:REASON",
                            help="let PATH's type or title change, for REASON")
        parser.add_argument("--allow-grow", action="append", type=_pair, metavar="PATH:REASON",
                            help="let PATH grow past the size cap (20000 characters) or take a source past the "
                                 "source cap (8), for REASON")
        parser.add_argument("--run", type=_run, help="the maintenance run (X-AIWiki-Run), e.g. WAIO-612")
    for parser in (p_pull, p_status, p_diff, p_validate, p_propose):
        parser.add_argument("--json", action="store_true", help="emit JSON instead of TOON")

    ap.command_path = _command_path(args)
    ap.owner = ap.leaf(args)  # an unknown flag is reported by the root; name the subcommand's own flags
    ap.raw_args = list(args)
    a = ap.parse_args(args)

    if a.cmd in ("skill", "update"):
        from aiwiki import skills
        from aiwiki.cli import update

        if a.cmd == "skill" and a.names and a.action != "install":
            _fail("skill names go with `install`", help_command="ai-wiki skill --help", code=2)
        try:
            return update.skill_command(a) if a.cmd == "skill" else update.update_command(a)
        except skills.SkillError as exc:
            _fail(str(exc), help_command=exc.help_command or f"{ap.command_path} --help", code=exc.code)
    if a.cmd == "bundle":
        return _cmd_bundle(a)
    if a.cmd == "config":
        return _cmd_config(a)

    bsel = _active(a.bundle)  # bundle to target on the server (None → server default)

    if a.cmd == "doctor":
        from aiwiki.cli import doctor

        result = doctor.run(a.role, bundle=bsel, state_dir=a.state_dir.expanduser(),
                            skills_dir=a.skills_dir.expanduser() if a.skills_dir else None)
        if a.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            emit(object_lines("doctor", {"role": result["role"], "ok": result["ok"]}),
                 table_lines("checks", result["checks"], ("check", "ok", "detail")))
        return 0 if result["ok"] else 4
    if a.cmd in ("workspace", "concept", "validate", "propose"):
        from aiwiki.cli import workspace

        if getattr(a, "upload", None) and not a.source_id:
            _fail("--upload needs --source-id", help_command=f"{ap.command_path} --help", code=2)
        try:
            return workspace.run(a, a.bundle)  # a workspace keeps its bundle; only -b may contradict it
        except workspace.WorkspaceError as exc:
            _fail(str(exc), help_command=f"{ap.command_path} --help", code=exc.code)
        except OSError as exc:  # the writer unreachable, or the workspace unwritable
            _fail(str(exc), help_command="ai-wiki config show")
    if a.cmd == "admin":
        return admin.command(a, bsel)
    if a.cmd == "maint":
        return maint.command(a, a.bundle)  # a run keeps its bundle; only -b may contradict it
    if a.cmd == "review":
        return review.command(a, a.bundle)

    if a.cmd == "maintain":
        from aiwiki.cli import maintain

        if a.status and (a.manifest or a.import_only or a.retry_now or a.audit_pending):
            _fail("--status only reads saved state; drop the other maintenance flags",
                  help_command="ai-wiki maintain --help", code=2)
        if a.drop and (a.status or a.manifest or a.import_only or a.retry_now or a.audit_pending):
            _fail("--drop only changes one saved source; drop the other maintenance flags",
                  help_command="ai-wiki maintain --help", code=2)
        if bool(a.drop) != bool(a.reason):
            _fail("--drop and --reason go together", help_command="ai-wiki maintain --help", code=2)
        if a.import_only and not a.manifest:
            _fail("--import-only needs --manifest", help_command="ai-wiki maintain --help", code=2)
        try:
            if a.status:
                result = maintain.status(a.state_dir.expanduser())
            elif a.drop:
                result = maintain.drop(a.state_dir.expanduser(), a.drop, a.reason)
            else:
                # Resolve a default to a concrete name before binding durable state to it.
                bsel = bsel or _api("/health").get("bundle")
                if not bsel:
                    _fail("maintenance needs a bundle", help_command="ai-wiki bundle use <name>", code=2)
                result = maintain.run(manifest=a.manifest.expanduser() if a.manifest else None,
                                      state_dir=a.state_dir.expanduser(), bundle=bsel,
                                      audit_pending=a.audit_pending, retry_now=a.retry_now,
                                      poll=a.poll_seconds, wait=a.wait_seconds, import_only=a.import_only)
        except (maintain.Pending, ValueError, OSError, KeyError, TypeError) as exc:
            # Pending (another runner holds the lock, the writer is unreachable before any work)
            # resumes on the next run: 1. Usage and state errors are fatal: 2.
            code = 1 if isinstance(exc, maintain.Pending) else 2
            if a.json:
                print(json.dumps({"error": str(exc), "help": "ai-wiki maintain --help"}, ensure_ascii=False))
                return code
            _fail(str(exc), help_command="ai-wiki maintain --help", code=code)
        if a.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            emit(object_lines("count", {k: result[k] for k in maintain.STATUSES}),
                 object_lines("writer_retry", result["writer_retry"]) if result.get("writer_retry") else [],
                 table_lines("warnings", ({"warning": w} for w in result.get("warnings", [])), ("warning",))
                 if result.get("warnings") else [],
                 table_lines("sources", result["sources"], ("identity", "status", "action", "retry_at")))
        return maintain.exit_code(result)
    elif a.cmd == "health":
        d = _api("/health", bundle=bsel)
        if a.json:
            d = {**d, "client_version": VERSION, "compatible": _compatible(d.get("service_version"))}
            print(json.dumps(d, ensure_ascii=False, indent=2))
        else:
            emit(
                object_lines("bundle", {
                    "name": d.get("bundle"),
                    "concepts": d.get("concepts", 0),
                    "okf_version": d.get("okf_version"),
                    "service_version": d.get("service_version"),
                    "git_revision": d.get("git_revision"),
                }),
                table_lines("types", ({"name": name, "count": count}
                                      for name, count in (d.get("by_type") or {}).items()), ("name", "count")),
                table_lines("statuses", ({"name": name, "count": count}
                                         for name, count in (d.get("by_status") or {}).items()), ("name", "count")),
                table_lines("trust", ({"name": name, "count": count}
                                      for name, count in (d.get("by_trust") or {}).items()), ("name", "count")),
                table_lines("freshness", ({"name": name, "count": count}
                                          for name, count in (d.get("by_freshness") or {}).items()), ("name", "count")),
                table_lines("freshness_basis", ({"name": name, "count": count}
                                                for name, count in (d.get("by_freshness_basis") or {}).items()),
                            ("name", "count")),
            )
    elif a.cmd == "ls":
        columns = _fields(a.fields, _LS_DEFAULT, _LS_FIELDS, "ai-wiki ls", a.json)
        directory = _bundle_path(a.dir)
        d = _api("/ls", bundle=bsel, dir=directory or None,
                 recursive=("true" if a.recursive else None), show_all=("true" if a.all else None))
        items = d.get("items") or []
        if not items and directory:  # the server lists a missing directory as empty
            _require_dir(directory, bsel)
        if a.json:
            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif not items:  # an empty directory (a missing one failed above): the zero is the answer
            groups = [object_lines("ls", {"result": f"0 entries in {directory or 'the bundle root'}"})]
            if directory:
                groups.append(table_lines("help", ({"command": "ai-wiki ls", "purpose": "list the bundle root"},),
                                          ("command", "purpose")))
            emit(*groups)
        else:
            max_bytes = 0 if a.full else _resolve_max_bytes(a.max_bytes)
            concepts_all = [item for item in items if item.get("kind") == "concept"]
            entries_all = [item for item in items if item.get("kind") != "concept"]
            ordered = concepts_all + entries_all
            sliced = ordered[a.offset:]
            if not a.full and a.limit > 0:
                sliced = sliced[:a.limit]
            concept_rows = [
                {
                    "path": item.get("path"),
                    "status": item.get("status"),
                    "trust": item.get("trust"),
                    "freshness": item.get("freshness"),
                    "verification_current": item.get("verification_current"),
                    "generated_at": item.get("generated_at"),
                    "verified_at": item.get("verified_at"),
                    "current_verified_at": item.get("current_verified_at"),
                    "stale_on": item.get("stale_on") or "",  # an older writer sends none
                    # declared | default | none: a table tells "stale (default)" from a declared date
                    "basis": item.get("freshness_basis") or "",
                    "summary": _ls_summary(item),
                }
                for item in sliced if item.get("kind") == "concept"
            ]
            entry_rows = [
                {
                    "path": item.get("path"),
                    "kind": item.get("kind"),
                    "summary": _ls_summary(item),
                }
                for item in sliced if item.get("kind") != "concept"
            ]
            reserve = 340 + _utf8_len(directory or "") + _utf8_len(a.fields or "")
            if max_bytes > 0 and concept_rows:
                concept_rows, c_cut = _budget_table_rows(concept_rows, columns, "concepts", max_bytes, reserve)
                if c_cut:
                    entry_rows = []
            if max_bytes > 0 and entry_rows:
                used = _utf8_len("\n".join(table_lines("concepts", concept_rows, columns))) if concept_rows else 0
                entry_rows, _ = _budget_table_rows(
                    entry_rows,
                    ("path", "kind", "summary"),
                    "entries",
                    max_bytes,
                    reserve + used,
                    allow_empty=bool(concept_rows),
                )
            shown_n = len(concept_rows) + len(entry_rows)
            groups = [_count_lines(shown_n, len(items), offset=a.offset)]
            if concept_rows:
                groups.append(table_lines("concepts", concept_rows, columns))
            if entry_rows:
                groups.append(table_lines("entries", entry_rows, ("path", "kind", "summary")))
            if a.offset + shown_n < len(items):
                next_off = a.offset + shown_n
                parts = ["ai-wiki ls"]
                if directory:
                    parts.append(directory)
                if a.recursive:
                    parts.append("-R")
                if a.all:
                    parts.append("-a")
                parts.append(f"--offset {next_off}")
                if a.limit != _DEFAULT_LS_LIMIT and a.limit > 0:
                    parts.append(f"--limit {a.limit}")
                if a.fields:
                    parts.append(f"--fields {','.join(columns)}")
                next_end = min(len(items), next_off + max(1, shown_n))
                groups.append(table_lines("help", ({
                    "command": " ".join(parts),
                    "purpose": f"next page ({next_off + 1}..{next_end} of {len(items)})",
                },), ("command", "purpose")))
            emit(*groups)
    elif a.cmd == "cat":
        save_mode = bool(a.save or a.out)
        if a.save and a.out:
            _fail("use either --save or --out, not both", help_command="ai-wiki cat --help", code=2)
        if save_mode and any((a.toc, a.full, a.section is not None, a.chunk is not None, a.max_chars is not None)):
            _fail("--save/--out writes the complete file; drop --toc/--full/--section/--chunk/--max-chars",
                  help_command="ai-wiki cat --help", code=2)
        if a.toc and any((a.full, a.section is not None, a.chunk is not None, a.max_chars is not None)):
            _fail("--toc cannot be combined with --full/--section/--chunk/--max-chars",
                  help_command="ai-wiki cat --help", code=2)
        if a.full and any((a.chunk is not None, a.max_chars is not None)):
            _fail("--full cannot be combined with --chunk or --max-chars",
                  help_command="ai-wiki cat --help", code=2)
        if a.max_chars is not None and any((a.chunk is not None, a.section is not None)):
            _fail("--max-chars cannot be combined with --chunk or --section",
                  help_command="ai-wiki cat --help", code=2)

        path = _bundle_path(a.path) or a.path
        try:
            document = _api("/cat", bundle=bsel, path=path, raise_on=(404,))
        except _Refused as refused:
            _not_found(refused, "cat", path, bsel)
        content = document["content"]
        metadata = document.get("metadata")
        max_bytes = 0 if a.full else _resolve_max_bytes(a.max_bytes, _DEFAULT_CAT_BYTES)

        if save_mode:
            dest = _save_concept_file(content, path, bsel, a.out)
            saved_obj: dict[str, object] = {
                "path": path,
                "file": str(dest),
                "bytes": _utf8_len(content),
                "chars": len(content),
                "lines": len(content.splitlines()),
            }
            if isinstance(metadata, dict):
                for key in ("status", "trust", "freshness", "verification_current", "verified_at", "stale_on"):
                    if metadata.get(key) not in (None, ""):
                        saved_obj[key] = metadata[key]
            if a.json:
                print(json.dumps(saved_obj, ensure_ascii=False, indent=2))
            else:
                emit(object_lines("saved", saved_obj))
            return 0

        if a.toc:
            sections = _parse_markdown_sections(content)
            toc_rows = [
                {
                    "index": s["index"],
                    "level": f"H{s['level']}",
                    "heading": s["heading"],
                    "bytes": s["bytes"],
                    "chars": s["chars"],
                }
                for s in sections
            ]
            if a.json:
                print(json.dumps({
                    "path": path,
                    "bytes": _utf8_len(content),
                    "chars": len(content),
                    **({"metadata": metadata} if metadata is not None else {}),
                    "sections": [
                        {
                            "index": s["index"],
                            "level": s["level"],
                            "heading": s["heading"],
                            "bytes": s["bytes"],
                            "chars": s["chars"],
                        }
                        for s in sections
                    ],
                }, ensure_ascii=False, indent=2))
                return 0
            doc_obj: dict[str, object] = {
                "path": path,
                "bytes": _utf8_len(content),
                "chars": len(content),
                "sections": len(sections),
            }
            if isinstance(metadata, dict):
                meta_keys = (
                    "status", "trust", "freshness", "verification_current",
                    "generated_at", "verified_at", "stale_on",
                )
                for key in meta_keys:
                    if metadata.get(key) not in (None, ""):
                        doc_obj[key] = metadata[key]
            groups = [object_lines("document", doc_obj)]
            sliced_toc = toc_rows[a.offset:]
            toc_fields = ("index", "level", "heading", "bytes", "chars")
            if max_bytes > 0 and sliced_toc:
                # Account for document block + up to 4 help commands repeating `path`
                reserve = _utf8_len("\n".join(groups[0])) + 520 + 4 * _utf8_len(path)
                shown_toc, _ = _budget_table_rows(sliced_toc, toc_fields, "sections", max_bytes, reserve)
            else:
                shown_toc = sliced_toc
            if shown_toc:
                groups.append(table_lines("sections", shown_toc, toc_fields))
            help_rows: list[dict[str, str]] = []
            if a.offset + len(shown_toc) < len(toc_rows):
                next_off = a.offset + len(shown_toc)
                help_rows.append({
                    "command": f"ai-wiki cat {path} --toc --offset {next_off}",
                    "purpose": f"show remaining sections ({next_off + 1}..{len(toc_rows)} of {len(toc_rows)})",
                })
            if toc_rows:
                help_rows.append({
                    "command": f"ai-wiki cat {path} --section 1",
                    "purpose": "read section 1 by --toc index (supports N-M ranges or single-quoted heading)",
                })
                help_rows.append({
                    "command": f"ai-wiki cat {path} --chunk 1",
                    "purpose": "read sequentially in lossless byte-bounded chunks",
                })
                help_rows.append({
                    "command": f"ai-wiki cat {path} --save",
                    "purpose": "save full document to a file for file-read tools",
                })
            if help_rows:
                groups.append(table_lines("help", help_rows, ("command", "purpose")))
            emit(*groups)
            return 0

        if a.section is not None:
            sections = _parse_markdown_sections(content)
            matched_list, others = _resolve_sections(sections, a.section)
            if not matched_list:
                avail = (
                    ", ".join(f"{s['index']}: {s['heading']}" for s in sections[:12])
                    or "(no markdown headings)"
                )
                _error(f"section {a.section!r} not found in {path}; available: {avail}",
                       kind="error", commands=[f"ai-wiki cat {path} --toc"])
                return 1
            if len(matched_list) == 1:
                sec_text = matched_list[0]["content"]
                sec_label = matched_list[0]["heading"]
            else:
                sec_text = "\n".join(s["content"].rstrip("\n") for s in matched_list) + "\n"
                idx_csv = ",".join(str(s["index"]) for s in matched_list)
                sec_label = f"sections {idx_csv}"
            if a.json:
                first = matched_list[0]
                payload: dict[str, object] = {
                    "path": path,
                    "index": first["index"],
                    "section": sec_label,
                    "level": first["level"],
                    "bytes": _utf8_len(sec_text),
                    "chars": len(sec_text),
                    "content": sec_text,
                    **({"metadata": metadata} if metadata is not None else {}),
                    **({"other_matches": others} if others else {}),
                }
                if len(matched_list) > 1:
                    payload["sections"] = [
                        {"index": s["index"], "level": s["level"], "heading": s["heading"],
                         "bytes": s["bytes"], "chars": s["chars"]}
                        for s in matched_list
                    ]
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0
            others_line = ""
            if others:
                others_text = ", ".join(others[:5])
                if len(others_text) > 200:
                    others_text = others_text[:199].rstrip() + "…"
                others_line = f"<!-- ai-wiki: also matched sections: {others_text} -->\n"
            banner = _cat_meta_banner(path, metadata, sec_label)
            fits_unchunked = (
                a.chunk is None
                and (
                    a.full
                    or max_bytes == 0
                    or (_utf8_len(banner) + _utf8_len(sec_text) + _utf8_len(others_line) <= max_bytes)
                )
            )
            if fits_unchunked:
                print(banner, end="")
                print(sec_text, end="" if sec_text.endswith("\n") else "\n")
                if others_line:
                    print(others_line, end="")
                return 0
            spec_str = a.section.strip()
            is_num_spec = re.fullmatch(r"[0-9]+(?:-[0-9]+)?(?:,[0-9]+(?:-[0-9]+)?)*", spec_str) is not None
            safe_spec = spec_str if is_num_spec else shlex.quote(spec_str)
            if max_bytes > 0:
                sec_help_est = 280 + 2 * _utf8_len(path) + _utf8_len(safe_spec)
                sec_overhead = _utf8_len(banner) + 32 + _utf8_len(others_line) + sec_help_est
                body_budget = max(1, min(max_bytes, max_bytes - sec_overhead))
            else:
                body_budget = _utf8_len(sec_text)
            sec_chunks = _chunk_text(sec_text, body_budget)
            chunk_idx = a.chunk or 1
            if chunk_idx > len(sec_chunks):
                _error(f"chunk {chunk_idx} out of range for section {a.section!r} (1..{len(sec_chunks)})",
                       kind="error",
                       commands=[f"ai-wiki cat {path} --section {safe_spec} --chunk {len(sec_chunks)}"])
                return 1
            part_text = sec_chunks[chunk_idx - 1]
            print(_cat_meta_banner(path, metadata, sec_label, chunk=(chunk_idx, len(sec_chunks))), end="")
            print(part_text, end="" if part_text.endswith("\n") else "\n")
            if chunk_idx < len(sec_chunks):
                print(f"<!-- ai-wiki: section chunk {chunk_idx}/{len(sec_chunks)} "
                      f"({_utf8_len(part_text)} of {_utf8_len(sec_text)} bytes) -->")
                emit(table_lines("help", (
                    {
                        "command": f"ai-wiki cat {path} --section {safe_spec} --chunk {chunk_idx + 1}",
                        "purpose": f"read next section chunk ({chunk_idx + 1}/{len(sec_chunks)})",
                    },
                    {"command": f"ai-wiki cat {path} --save", "purpose": "save full document to file for read_file"},
                ), ("command", "purpose")))
            else:
                print(f"<!-- ai-wiki: end of section (chunk {chunk_idx}/{len(sec_chunks)}, "
                      f"{_utf8_len(sec_text)} bytes) -->")
            if others_line:
                print(others_line, end="")
            return 0

        if a.json:
            print(json.dumps(document, ensure_ascii=False, indent=2))
            return 0
        if a.full:
            print(content, end="")
            return 0
        if a.max_chars is not None:
            if len(content) <= a.max_chars:
                print(content, end="")
            else:
                shown = _fold_sources(content, path) if metadata is not None else content
                preview = shown[:a.max_chars]
                print(preview, end="" if preview.endswith("\n") else "\n")
                print(f"\n<!-- ai-wiki: truncated at {a.max_chars} of {len(content)} chars; "
                      f"run `ai-wiki cat {path} --full` (or `--chunk 2` / `--toc` / `--section 1`) -->")
            return 0

        # Progressive byte-bounded reading: always fold sources: in non---full text reads.
        folded = _fold_sources(content, path) if metadata is not None else content
        total_bytes = _utf8_len(folded)
        if a.chunk is None and (max_bytes == 0 or total_bytes <= max_bytes):
            print(folded, end="")
            return 0

        body_budget = _chunk_body_budget(max_bytes) if max_bytes > 0 else total_bytes
        chunks = _chunk_text(folded, body_budget)
        total_chunks = len(chunks)
        if a.chunk is not None:
            if a.chunk > total_chunks:
                _error(f"chunk {a.chunk} out of range for {path} (1..{total_chunks})",
                       kind="error", commands=[f"ai-wiki cat {path} --chunk {total_chunks}"])
                return 1
            chunk_body = chunks[a.chunk - 1]
            print(_cat_meta_banner(path, metadata, chunk=(a.chunk, total_chunks)), end="")
            print(chunk_body, end="" if chunk_body.endswith("\n") else "\n")
            if a.chunk < total_chunks:
                print(f"<!-- ai-wiki: chunk {a.chunk}/{total_chunks} "
                      f"({_utf8_len(chunk_body)} of {total_bytes} bytes) -->")
                emit(table_lines("help", (
                    {
                        "command": f"ai-wiki cat {path} --chunk {a.chunk + 1}",
                        "purpose": f"read chunk {a.chunk + 1}/{total_chunks} sequentially (lossless)",
                    },
                    {"command": f"ai-wiki cat {path} --toc", "purpose": "full section outline"},
                    {"command": f"ai-wiki cat {path} --save", "purpose": "save full document to file for read_file"},
                ), ("command", "purpose")))
            else:
                print(f"<!-- ai-wiki: end of document (chunk {a.chunk}/{total_chunks}, {total_bytes} bytes) -->")
            return 0

        # Default progressive output for long docs: Chunk 1 + Remaining Sections TOC + shell-safe next steps.
        chunk1 = chunks[0]
        c1_chars = len(chunk1)
        c1_bytes = _utf8_len(chunk1)
        folded_sections = _parse_markdown_sections(folded)
        rem_sections: list[dict[str, object]] = []
        for s in folded_sections:
            if s["end_char"] > c1_chars:
                heading = s["heading"]
                if s["start_char"] < c1_chars:
                    heading = f"{heading} (continued)"
                rem_sections.append({
                    "index": s["index"],
                    "level": f"H{s['level']}",
                    "heading": heading,
                    "bytes": s["bytes"],
                })
        help_rows = [
            {
                "command": f"ai-wiki cat {path} --chunk 2",
                "purpose": f"read chunk 2/{total_chunks} sequentially (lossless)",
            },
        ]
        if rem_sections:
            first_idx = rem_sections[0]["index"]
            help_rows.append({
                "command": f"ai-wiki cat {path} --section {first_idx}",
                "purpose": f"jump to section {first_idx} (supports N-M ranges)",
            })
        help_rows.extend([
            {"command": f"ai-wiki cat {path} --toc", "purpose": "full section outline"},
            {"command": f"ai-wiki cat {path} --save", "purpose": "save full document to file for read_file"},
        ])
        help_block = table_lines("help", help_rows, ("command", "purpose"))
        help_bytes = _utf8_len("\n".join(help_block)) + 160
        rem_fields = ("index", "level", "heading", "bytes")
        shown_rem: list[dict[str, object]] = []
        if rem_sections and max_bytes > 0:
            rem_room = max_bytes - c1_bytes - help_bytes
            if rem_room >= 120:
                shown_rem, _ = _budget_table_rows(
                    rem_sections, rem_fields, "remaining_sections", rem_room, allow_empty=True
                )
        elif rem_sections:
            shown_rem = rem_sections
        omitted = len(rem_sections) - len(shown_rem)
        more_note = f"; +{omitted} more sections in --toc" if omitted > 0 else ""
        print(chunk1, end="" if chunk1.endswith("\n") else "\n")
        print(f"<!-- ai-wiki: chunk 1/{total_chunks} ({c1_bytes} of {total_bytes} bytes; "
              f"{len(rem_sections)} remaining sections{more_note}) -->")
        footer_groups: list[list[str]] = []
        if shown_rem:
            footer_groups.append(table_lines("remaining_sections", shown_rem, rem_fields))
        footer_groups.append(help_block)
        emit(*footer_groups)
    elif a.cmd == "grep":
        directory = _bundle_path(a.dir)
        hits = _api("/grep", bundle=bsel, q=a.pattern, dir=directory or None,
                    fixed=("true" if a.fixed else None)).get("hits") or []
        if not hits and directory:  # the server greps a missing directory as empty
            _require_dir(directory, bsel)
        sliced = hits[a.offset:]
        page = sliced if (a.full or a.limit == 0) else sliced[:a.limit]
        if a.json:
            print(json.dumps({
                "hits": page,
                "shown": len(page),
                **({"offset": a.offset} if a.offset > 0 else {}),
                "total": len(hits),
                "truncated": (a.offset + len(page)) < len(hits),
            }, ensure_ascii=False, indent=2))
        elif not hits:
            scope = f" under {directory}" if directory else ""
            emit(object_lines("grep", {"result": f"0 lines match {json.dumps(a.pattern, ensure_ascii=False)}{scope}"}),
                 table_lines("help", ({"command": 'ai-wiki search "<words>"',
                                       "purpose": "ranked search tolerates other wording"},), ("command", "purpose")))
        else:
            max_bytes = 0 if a.full else _resolve_max_bytes(a.max_bytes)
            display_rows = [
                {
                    "path": h.get("path"),
                    "line": h.get("line"),
                    "text": (
                        h.get("text", "") if a.full
                        else _trim_grep_line(str(h.get("text", "")), a.pattern, a.fixed)
                    ),
                }
                for h in page
            ]
            if max_bytes > 0 and display_rows:
                grep_reserve = 320 + _utf8_len(a.pattern) + _utf8_len(directory or "")
                display_rows, _ = _budget_table_rows(
                    display_rows, ("path", "line", "text"), "hits", max_bytes, grep_reserve
                )
            groups = [_count_lines(len(display_rows), len(hits), offset=a.offset),
                      table_lines("hits", display_rows, ("path", "line", "text"))]
            if a.offset + len(display_rows) < len(hits):
                next_off = a.offset + len(display_rows)
                parts = ["ai-wiki grep", json.dumps(a.pattern, ensure_ascii=False)]
                if directory:
                    parts.append(directory)
                if a.fixed:
                    parts.append("--fixed")
                parts.append(f"--offset {next_off}")
                if a.limit != _DEFAULT_GREP_LIMIT and a.limit > 0:
                    parts.append(f"--limit {a.limit}")
                next_end = min(len(hits), next_off + max(1, len(display_rows)))
                groups.append(table_lines("help", ({
                    "command": " ".join(parts),
                    "purpose": f"next page ({next_off + 1}..{next_end} of {len(hits)} hits)",
                },), ("command", "purpose")))
            emit(*groups)
    elif a.cmd == "search":
        columns = _fields(a.fields, _SEARCH_DEFAULT, _SEARCH_FIELDS, "ai-wiki search", a.json)
        if a.offset >= _TOP_K_MAX:
            _fail(
                f"--offset must be < {_TOP_K_MAX}, the server's maximum search window",
                help_command="ai-wiki search --help",
                code=2,
            )
        fetch_k = min(a.offset + a.top_k, _TOP_K_MAX)
        d = _api("/search", bundle=bsel, q=a.query, top_k=fetch_k)
        all_results = d.get("results") or []
        page = all_results[a.offset : a.offset + a.top_k]
        total = d.get("total") if isinstance(d.get("total"), int) else len(all_results)
        if a.json:
            print(json.dumps({
                "results": page,
                "shown": len(page),
                **({"offset": a.offset} if a.offset > 0 else {}),
                "total": total,
                "truncated": (a.offset + len(page)) < total,
                **({"retrieval": d["retrieval"]} if isinstance(d.get("retrieval"), dict) else {}),
            }, ensure_ascii=False, indent=2))
        else:
            max_bytes = 0 if a.full else _resolve_max_bytes(a.max_bytes)
            query = json.dumps(a.query, ensure_ascii=False)
            retrieval = d.get("retrieval") if isinstance(d.get("retrieval"), dict) else None
            if not page:
                if a.offset > 0 and isinstance(total, int) and total > 0:
                    groups = [_count_lines(0, total, offset=a.offset)]
                    if retrieval and (retrieval.get("mode") == "hybrid" or retrieval.get("reason")):
                        mode = {"mode": retrieval.get("mode")}
                        if retrieval.get("reason"):
                            mode["reason"] = retrieval["reason"]
                        groups.append(object_lines("retrieval", mode))
                    groups.append(table_lines("help", (
                        {
                            "command": f"ai-wiki search {query} --offset 0",
                            "purpose": f"offset {a.offset} is past the {total} available matches; restart from page 1",
                        },
                    ), ("command", "purpose")))
                    emit(*groups)
                    return 0
                groups = [object_lines("search", {"result": f"0 concepts match {query}"})]
                if retrieval and (retrieval.get("mode") == "hybrid" or retrieval.get("reason")):
                    mode = {"mode": retrieval.get("mode")}
                    if retrieval.get("reason"):
                        mode["reason"] = retrieval["reason"]
                    groups.append(object_lines("retrieval", mode))
                groups.append(table_lines("help", (
                    {"command": 'ai-wiki search "<other wording or language>"', "purpose": "rewrite the query once"},
                    {"command": 'ai-wiki grep "<table, event or field name>" --fixed', "purpose": "an exact name"},
                ), ("command", "purpose")))
                emit(*groups)
                return 0
            rendered_rows = [_search_row(result) for result in page]
            if max_bytes > 0:
                search_reserve = 380 + _utf8_len(query) + _utf8_len(",".join(columns) if a.fields else "")
                rendered_rows, _ = _budget_table_rows(rendered_rows, columns, "results", max_bytes, search_reserve)
            groups = [_count_lines(len(rendered_rows), total, offset=a.offset)]
            if retrieval and (retrieval.get("mode") == "hybrid" or retrieval.get("reason")):
                mode = {"mode": retrieval.get("mode")}
                if retrieval.get("reason"):
                    mode["reason"] = retrieval["reason"]
                groups.append(object_lines("retrieval", mode))
            groups.append(table_lines("results", rendered_rows, columns))
            next_off = a.offset + len(rendered_rows)
            if isinstance(total, int) and next_off < total and next_off < _TOP_K_MAX:
                top_part = f" --top-k {a.top_k}" if a.top_k != _DEFAULT_SEARCH_TOP_K else ""
                more = f" --fields {','.join(columns)}" if a.fields else ""
                next_end = min(total, _TOP_K_MAX, next_off + a.top_k)
                groups.append(table_lines("help", ({
                    "command": f'ai-wiki search {query} --offset {next_off}{top_part}{more}',
                    "purpose": f"next page ({next_off + 1}..{next_end} of {total} matches)",
                },), ("command", "purpose")))
            emit(*groups)
    elif a.cmd == "links":
        path = _bundle_path(a.path) or a.path
        try:
            d = _api("/links", bundle=bsel, path=path, raise_on=(404,))
        except _Refused as refused:
            _not_found(refused, "links", path, bsel)
        if a.json:
            print(json.dumps(d, ensure_ascii=False, indent=2))
        else:
            max_bytes = 0 if a.full else _resolve_max_bytes(a.max_bytes)
            out_all = d.get("outbound") or []
            in_all = d.get("inbound") or []
            out_page = out_all[a.offset:] if (a.full or a.limit == 0) else out_all[a.offset : a.offset + a.limit]
            in_page = in_all[a.offset:] if (a.full or a.limit == 0) else in_all[a.offset : a.offset + a.limit]
            link_fields = ("path", "title", "type")
            concept_block = object_lines("concept", {"path": d.get("path"), "title": d.get("title")})
            if max_bytes > 0:
                base_reserve = _utf8_len("\n".join(concept_block)) + 360 + _utf8_len(path)
                avail = max(0, max_bytes - base_reserve)
                out_budget = avail // 2 if in_page else avail
                if out_page:
                    out_page, _ = _budget_table_rows(out_page, link_fields, "outbound", out_budget)
                used_out = _utf8_len("\n".join(table_lines("outbound", out_page, link_fields))) if out_page else 0
                in_budget = max(0, avail - used_out)
                if in_page:
                    in_page, _ = _budget_table_rows(
                        in_page, link_fields, "inbound", in_budget, allow_empty=bool(out_page)
                    )
            out_more = (a.offset + len(out_page)) < len(out_all)
            in_more = (a.offset + len(in_page)) < len(in_all)
            groups = [concept_block]
            if out_more or in_more or a.offset > 0:
                groups.append(object_lines("count", {
                    "outbound_shown": len(out_page),
                    "outbound_total": len(out_all),
                    "inbound_shown": len(in_page),
                    "inbound_total": len(in_all),
                    **({"offset": a.offset} if a.offset > 0 else {}),
                    "truncated": out_more or in_more,
                }))
            groups.append(table_lines("outbound", out_page, link_fields))
            groups.append(table_lines("inbound", in_page, link_fields))
            if out_more or in_more:
                steps = [n for n, more in ((len(out_page), out_more), (len(in_page), in_more)) if more and n > 0]
                step = min(steps) if steps else 1
                next_off = a.offset + step
                lim_part = f" --limit {a.limit}" if (a.limit != _DEFAULT_LINKS_LIMIT and a.limit > 0) else ""
                groups.append(table_lines("help", ({
                    "command": f"ai-wiki links {path} --offset {next_off}{lim_part}",
                    "purpose": "next page of outbound/inbound links",
                },), ("command", "purpose")))
            emit(*groups)
    elif a.cmd == "log":
        d = _api("/log", bundle=bsel, tail=a.tail)
        lines = d.get("lines") or []
        total = d.get("total") if isinstance(d.get("total"), int) else len(lines)
        if a.json:
            print(json.dumps({
                "lines": lines,
                "shown": len(lines),
                "total": total,
                "truncated": len(lines) < total,
            }, ensure_ascii=False, indent=2))
        else:
            groups = [
                _count_lines(len(lines), total),
                table_lines("lines", ({"text": line} for line in lines), ("text",)),
            ]
            if len(lines) < total:
                groups.append(table_lines("help", ({
                    "command": f"ai-wiki log --tail {total}",
                    "purpose": f"show all {total} lines",
                },), ("command", "purpose")))
            emit(*groups)
    elif a.cmd == "ingest":
        if not a.files and sys.stdin.isatty():
            _fail("no input provided: pass a file or pipe text on stdin",
                  help_command="ai-wiki ingest <file>", code=2)
        files = a.files or ["-"]
        if a.title and len(files) != 1:
            _fail("--title requires exactly one input",
                  help_command='ai-wiki ingest <file> --title "<title>"', code=2)
        from aiwiki.maint import planner

        links = {}  # every link is resolved before anything is sent: a refusal sends nothing
        for link in dict.fromkeys(f for f in files if re.match(r"https?://", f)):
            payload, note = {"url": link}, None
            if planner.lark_link(link):  # its content when lark-cli reads it here, as you; else the link alone
                fetched, note = _lark_fetch(link)
                payload = fetched or payload
            payload["title"] = a.title or payload.get("title")
            links[link] = payload, note
        bare = next((f for f, (payload, _note) in links.items() if "text" not in payload), None)
        if bare is not None:
            modes = _api("/whoami").get("modes") or {}
            target = bsel or _api("/health").get("bundle")
            if modes.get("intake") != "inbox" or target not in (modes.get("changesets_commit") or ()):
                note = links[bare][1]
                _fail(f"{bare}: {note + '; ' if note else ''}bundle {target} takes content, not links: export it "
                      "and ingest the file", help_command="ai-wiki ingest <file>", code=2)
        submitted = []
        for f in files:
            single, note = len(files) == 1, None
            if f == "-":  # pasted text from stdin → stored as raw Markdown evidence
                payload = {"text": sys.stdin.read(), "title": a.title if single else None}
            elif f in links:
                payload, note = links[f]
            else:  # any file: ship raw bytes base64 so binaries (pdf/image/…) survive intact
                p = Path(f).expanduser()
                try:
                    content = p.read_bytes()
                except OSError as exc:
                    _fail(f"cannot read input file {p}: {exc.strerror or 'read failed'}",
                          help_command="ai-wiki ingest <readable-file>", code=2)
                payload = {"content_b64": base64.b64encode(content).decode("ascii"),
                           "filename": p.name, "title": a.title if (a.title and single) else None}
            job = _post("/ingest", payload, bundle=bsel)
            label = f if f != "-" else "(stdin)"
            state = f"no-op:{job.get('status')}" if job.get("deduplicated") else (
                job.get("curation") or job.get("status")
            )
            waiting = f in links and "text" not in payload and job.get("status") == "ready"
            intake = job.get("intake") if isinstance(job.get("intake"), dict) else {}  # inbox intake's Git commit
            detail = "; ".join(str(part) for part in (note, job.get("reason"), waiting and
                                                      "the maintainer reads it as the wiki's Feishu app",
                                                      intake.get("detail")) if part)
            submitted.append({"input": label, "source": job.get("source"), "job": job.get("id"), "state": state,
                              **({"commit": intake["commit"]} if intake.get("commit") else {}),
                              **({"detail": detail} if detail else {})})
        if a.json:
            print(json.dumps({"submissions": submitted}, ensure_ascii=False, indent=2))
            return 0
        emit(
            _count_lines(len(submitted), len(submitted)),
            table_lines("submissions", submitted, ("input", "source", "job", "state")
                        + tuple(key for key in ("commit", "detail") if any(key in row for row in submitted))),
            table_lines("help", ({"command": "ai-wiki jobs <job-id>", "purpose": "check curation status"},),
                        ("command", "purpose")),
        )
    elif a.cmd == "audit":
        job = _post(f"/jobs/{urllib.parse.quote(a.ingest_job_id, safe='')}/audit", {}, bundle=bsel)
        if a.json:
            print(json.dumps(job, ensure_ascii=False, indent=2))
        else:
            emit(
                object_lines("job", job),
                table_lines("help", ({
                    "command": f"ai-wiki jobs {job.get('id')}",
                    "purpose": "check adversarial audit status",
                },), ("command", "purpose")),
            )
    elif a.cmd == "jobs":
        if bool(a.job_id) == a.pending_audit:
            _fail("provide a job ID or --pending-audit, not both", help_command="ai-wiki jobs --help", code=2)
        job = (_api("/jobs/pending-audit", bundle=bsel, older_than_hours=a.older_than_hours) if a.pending_audit
               else _api(f"/jobs/{a.job_id}", bundle=bsel))
        if a.json:
            print(json.dumps(job, ensure_ascii=False, indent=2))
        else:
            emit(object_lines("job", job))
    return 0


def _cmd_bundle(a) -> int:
    if a.action == "list":
        d = _api("/bundles")
        active = _active()
        default = d.get("default")
        rows = d.get("bundles") or []
        if a.json:
            print(json.dumps(d, ensure_ascii=False, indent=2))
            return 0
        output = []
        for it in rows:
            name = it["name"]
            state = ",".join(label for label, enabled in (("active", name == active), ("default", name == default))
                             if enabled) or "available"
            output.append({"name": name, "concepts": it.get("concepts", 0), "state": state})
        groups = [_count_lines(len(output), len(output)), table_lines("bundles", output, ("name", "concepts", "state"))]
        if active and active not in {it["name"] for it in rows}:
            groups.append(object_lines("warning", {
                "message": f"active bundle {active!r} is not hosted by this server",
                "command": "ai-wiki bundle use <name>",
            }))
        elif not rows:
            groups.append(object_lines("empty", {"message": "server hosts no bundles"}))
        emit(*groups)
        return 0

    if a.action == "use":
        cfg = _normalize(_load())
        unchanged = cfg.get("bundle") == a.name
        cfg["bundle"] = a.name
        _save(cfg)
        emit(object_lines("bundle", {"name": a.name, "active": True,
                                     "changed": not unchanged, "no_op": unchanged}))
        return 0

    if a.action == "create":
        d = _post("/bundles", {"name": a.name})
        cfg = _normalize(_load())
        cfg["bundle"] = d["name"]  # switch to the bundle you just made
        _save(cfg)
        emit(object_lines("bundle", {"name": d["name"], "created": True, "active": True}))
        return 0

    if a.action == "rm":
        if not a.yes:
            _fail(f"deletion not confirmed for bundle {a.name!r}: --yes is required",
                  help_command=f"ai-wiki bundle rm {a.name} --yes", code=2)
        d = _post(f"/bundles/{urllib.parse.quote(a.name)}", None, method="DELETE")
        cfg = _normalize(_load())
        cleared = cfg.get("bundle") == a.name
        if cleared:
            cfg["bundle"] = None
            _save(cfg)
        emit(object_lines("bundle", {"name": d.get("name", a.name), "deleted": True,
                                     "active_cleared": cleared}))
        return 0
    return 0


def _cmd_config(a) -> int:
    cfg = _normalize(_load())
    if a.action == "set":
        if not a.endpoint and not a.token:
            _fail("provide --endpoint (the token comes from $AIWIKI_TOKEN)",
                  help_command=CONNECT_HINT, code=2)
        if a.endpoint:
            cfg["endpoint"] = a.endpoint
        if a.token:
            cfg["token"] = a.token
        _save(cfg)
        emit(object_lines("config", {"path": str(CONFIG), "saved": True,
                                     "endpoint": cfg.get("endpoint"),
                                     "token_set": bool(cfg.get("token")),
                                     "bundle": cfg.get("bundle") or "server default"}))
    else:
        tok = _token(cfg) or ""
        output = {"path": str(CONFIG), "endpoint": cfg.get("endpoint"),
                  "token": (tok[:4] + "…") if tok else None,
                  "token_source": ("env:AIWIKI_TOKEN" if os.environ.get("AIWIKI_TOKEN")
                                   else "config" if tok else None),
                  "bundle": cfg.get("bundle") or "server default"}
        if a.json:
            print(json.dumps(output, ensure_ascii=False, indent=2))
        else:
            emit(object_lines("config", output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
