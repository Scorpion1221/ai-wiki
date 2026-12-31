"""Secret rules shared by collector redaction and the changeset gate scan.

Each rule is high-precision: a hit blocks a changeset (``secret_detected``) or is
redacted before evidence is frozen, so a rule must match credential shapes, not prose
that merely talks about tokens or passwords. Findings name the rule and the line only;
the matched value is never returned, logged, or echoed.
"""
from __future__ import annotations

import math
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterator

# A standalone Lark document word right before the key (``docx token``, never ``ai-wiki token``).
_LARK_DOCUMENT = "(?:" + "|".join(
    rf"(?<=(?<![A-Za-z0-9_-]){word}[ \t])" for word in ("doc", "docs", "docx", "wiki", "sheet", "sheets", "bitable")
) + ")"
# An environment name in capitals with at least one underscore (``CS_IDENTITY_REQUEUE_MAX``).
_ENV_NAME = r"(?-i:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"
# Browser-shipped publishable keys and public client identifiers, never private credentials.
_PUBLIC_VALUE_PREFIXES = ("phc_", "pk_live_", "pk_test_", "sdk-", "sb_publishable_")
_HAS_LOWER = re.compile(r"[a-z]")
_HAS_UPPER = re.compile(r"[A-Z]")
_HAS_DIGIT = re.compile(r"[0-9]")
_DOTTED_CONT = re.compile(r"\.[A-Za-z0-9_]")
_KEY_TAIL_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-")
# Pure 32+ hex literal; entropy >= 3.4 mathematically excludes digits-only (<=3.32) and a-f-only (<=2.58).
_PURE_HEX_32 = re.compile(r"^(?:[0-9a-f]{32,}|[0-9A-F]{32,})$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_UNIX_PATH = re.compile(r"^/(?:home|Users|var|etc|opt|tmp|usr|srv|mnt|app|dev|proc|sys|root|bin|lib|Volumes)/")
# Synthetic fixture / placeholder token prefixes (case-insensitive word, followed by separator, camelCase, or end).
_PLACEHOLDER_PREFIX = re.compile(
    r"^(?i:test|fake|dummy|mock|invalid|sample|example|placeholder|changeme|redacted|your|replace|demo)"
    r"(?:[_-]|[A-Z]|$)"
)
# Unambiguously non-credential uppercase *_KEY stems (UI/storage/feature/experiment/public/digest keys).
_NON_SECRET_KEY_STEMS = (
    r"(?:FEATURE|I18N|STORAGE|SNAPSHOT|TRACKING|THEME|OWNER|COUNT|SAMPLE|CACHE|"
    r"EXPERIMENT|VARIATION|IDEMPOTENCY|PUBLIC|PUBLISHABLE|SITE|"
    r"HASH|DIGEST|FINGERPRINT|SHA\d*|ID|IDS|NAME|REF|LABEL|TITLE|LOCALE|LANG|LANGUAGE|"
    r"SORT|FILTER|COLUMN|FIELD)"
)


def _shannon_entropy(value: str) -> float:
    if not value:
        return 0.0
    length = len(value)
    counts = Counter(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _is_high_entropy_literal(value: str, *, min_len: int, min_entropy: float) -> bool:
    if value.startswith(_PUBLIC_VALUE_PREFIXES) or _UUID.match(value) or _UNIX_PATH.match(value):
        return False
    if _PLACEHOLDER_PREFIX.match(value):
        return False
    entropy = _shannon_entropy(value)
    if (
        len(value) >= min_len
        and _HAS_LOWER.search(value)
        and _HAS_UPPER.search(value)
        and _HAS_DIGIT.search(value)
        and entropy >= min_entropy
    ):
        return True
    return bool(_PURE_HEX_32.match(value) and entropy >= 3.4)


def _validate_credential_assignment(match: re.Match[str]) -> bool:
    end = match.end("value")
    if end < len(match.string) and match.string[end] == ".":
        return False
    value = match.group("value")
    return bool(_HAS_DIGIT.search(value) and (_HAS_LOWER.search(value) or _HAS_UPPER.search(value)))


def _validate_custom_key(match: re.Match[str]) -> bool:
    if _DOTTED_CONT.match(match.string, match.end("value")):
        return False
    return _is_high_entropy_literal(match.group("value"), min_len=24, min_entropy=3.8)


def _validate_authorization_bearer(match: re.Match[str]) -> bool:
    return _is_high_entropy_literal(match.group("value"), min_len=20, min_entropy=3.7)


RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    # The whole block when it is complete, so redaction removes the key material too.
    ("private_key", re.compile(
        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----"
        r"(?:[\s\S]*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----)?")),
    ("aws_access_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("aws_secret_access_key", re.compile(
        r"(?i)\baws_?secret_?access_?key\b[\"']?\s*[:=]\s*[\"']?[A-Za-z0-9/+=]{40}(?![A-Za-z0-9/+=])")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{22,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("webhook_url", re.compile(
        r"https://(?:hooks\.slack\.com/services|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook)"
        r"/[A-Za-z0-9/_-]{8,}")),
    ("api_key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_live_[0-9A-Za-z]{16,}")),
    ("ai_wiki_token", re.compile(r"\baiw_[a-z]_[A-Za-z0-9_-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    # Placeholder passwords (``user:password@``) and ``${VAR}`` templates are documentation.
    ("url_credentials", re.compile(
        r"(?i)(?<=://)[^/\s:@\"'<>]+:"
        r"(?!(?:password|passwd|pass|pwd|secret|changeme|x+|\*+)@)[^/\s@\"'<>{}$]{3,}(?=@[^\s/@])")),
    # A credential-named key assigned a bare random value (a deployment secret's ``"JWT_SECRET": "…"``,
    # ``E2B_API_KEY=…``, ``apiKey: …``): no vendor prefix, so only the key name and the value's shape tell.
    # The value must be 12+ characters mixing letters and digits, so prose, booleans, numbers, ``${VAR}``
    # templates and code expressions (anything with a dot) never match. A hash or an id the key names as one
    # is not a secret; a key word in prose (``tokens: 1234…``) has no assignment shape and is not either.
    # A value that assigns an environment name (``Secret: QUEUE_MAX=2000``) is checked after the ``=``.
    # Two public ids pass in their exact shape only: a Lark document's token in prose (``PRD docx token:``
    # and 27 letters and digits) and an Adjust app token (``appToken: '…'``, 12 lowercase letters and digits,
    # which the web SDK ships to every browser). Only the ``value`` group is replaced, so the key name
    # stays readable.
    ("credential_assignment", re.compile(
        r"(?i)(?<![A-Za-z0-9_.-])[\"']?"
        r"(?![A-Za-z0-9_.-]*(?:sha\d*|hash|digest|fingerprint|_id|_ids|name|ref|tokens|count)[\"']?[ \t]*[:=])"
        r"(?!" + _LARK_DOCUMENT + r"token[ \t]*[:=][ \t]*[A-Za-z0-9]{27}(?![A-Za-z0-9+/_=.-]))"
        r"(?!(?:[A-Za-z0-9_.-]*[_.-])?(?:adjust[_-]?)?app[_-]?token[\"']?[ \t]*[:=][ \t]*[\"']?"
        r"(?-i:[a-z0-9]{12})(?![A-Za-z0-9+/_=.-]))"
        r"(?>[A-Za-z0-9_-]*+\.)*+"
        r"(?>[A-Za-z0-9_-]*?(?:secret|token|api_?key|password|passwd|private_?key|access_?key|auth_?key|"
        r"signing_?key|webhook_?key|encryption_?key|encrypt_?key|credential_?key|master_?key|"
        r"admin_?key|service_?key|hmac_?key)[A-Za-z0-9_-]*+)"
        r"[\"']?[ \t]*[:=][ \t]*[\"']?(?:" + _ENV_NAME + r"=)?"
        # Mixed letter+digit shape and dotted-expression exclusion are checked by
        # ``_validate_credential_assignment`` so uninterrupted runs scan in strict O(N).
        r"(?P<value>(?!" + _ENV_NAME + r"=)[A-Za-z0-9+/_=-]{12,}+)")),
    # Custom uppercase environment-style ``*_KEY=<high-entropy literal>`` assignments whose stem is not one of
    # the named credential keywords above (e.g. ``APP_SYNC_KEY=…``). Non-secret key suffixes are excluded by
    # lookahead before consuming the value; dotted continuations, entropy, 3-class or 32+ hex shape, and
    # public-prefix/placeholder exclusions are checked by ``_validate_custom_key``.
    ("custom_key_assignment", re.compile(
        r"(?<![A-Za-z0-9_.-])[\"'`]?"
        r"(?!(?:[A-Z0-9_]*_)?" + _NON_SECRET_KEY_STEMS + r"_KEY[\"'`]?[ \t]*[:=])"
        r"[A-Z][A-Z0-9_]*_KEY"
        r"[\"'`]?[ \t]*[:=][ \t]*[\"'`]?"
        r"(?P<value>(?!" + _ENV_NAME + r"=)[A-Za-z0-9+/_=-]{24,}+)")),
    # Explicit ``Authorization: Bearer <high-entropy literal>`` headers (never bare ``Bearer`` prose).
    ("authorization_bearer", re.compile(
        r"(?i)(?<![A-Za-z0-9_.-])[\"'`]?authorization[\"'`]?[ \t]*[:=][ \t]*[\"'`]?"
        r"bearer[ \t]+(?P<value>[A-Za-z0-9+/_=-]{20,}+)"
        r"(?!(?:[A-Za-z0-9+/_=-]|\.[A-Za-z0-9_]))")),
)


_VALIDATORS: dict[str, Callable[[re.Match[str]], bool]] = {
    "credential_assignment": _validate_credential_assignment,
    "custom_key_assignment": _validate_custom_key,
    "authorization_bearer": _validate_authorization_bearer,
}

# Catch-all rules: a value a specific rule (or an earlier fallback rule) already names is reported once.
_FALLBACK = frozenset({"credential_assignment", "custom_key_assignment", "authorization_bearer"})


def _span(match: re.Match[str]) -> tuple[int, int]:
    return match.span("value") if "value" in match.re.groupindex else match.span()


def _iter_rule_matches(name: str, pattern: re.Pattern[str], text: str) -> Iterator[re.Match[str]]:
    validator = _VALIDATORS.get(name)
    if validator is None:
        yield from pattern.finditer(text)
        return
    pos = 0
    while (match := pattern.search(text, pos)) is not None:
        if validator(match):
            yield match
            pos = match.end()
        else:
            # Resume at the trailing key-token suffix of the rejected value run so a slash-joined
            # next key (e.g. ``/a.b.key = ...`` or ``/NEXT_KEY: ...``) is still scanned while
            # keeping rejected value runs pairwise-disjoint (strict O(N) total time).
            vstart, vend = match.span("value")
            resume = vend
            while resume > vstart and text[resume - 1] in _KEY_TAIL_CHARS:
                resume -= 1
            pos = max(resume, match.start() + 1)


def _select_matches(text: str) -> list[tuple[str, re.Match[str]]]:
    """Return validated matches with pairwise-disjoint spans in RULES priority order.

    Specific (non-fallback) rules are accepted first in RULES order, followed by fallback rules,
    so ``scan()`` and ``redact()`` choose the exact same disjoint spans.
    """
    found = [
        (name, match)
        for name, pattern in RULES
        for match in _iter_rule_matches(name, pattern, text)
    ]
    starts: list[int] = []
    ends: list[int] = []
    selected: list[tuple[str, re.Match[str]]] = []
    for is_fallback in (False, True):
        for name, match in found:
            if (name in _FALLBACK) is not is_fallback:
                continue
            start, end = _span(match)
            idx = bisect_left(starts, start)
            if (idx > 0 and ends[idx - 1] > start) or (idx < len(starts) and starts[idx] < end):
                continue
            starts.insert(idx, start)
            ends.insert(idx, end)
            selected.append((name, match))
    return selected


def scan(text: str) -> list[tuple[str, int]]:
    """Return sorted ``(rule, 1-based line)`` pairs, one per line where a match starts."""
    findings = {
        (name, text.count("\n", 0, match.start()) + 1)
        for name, match in _select_matches(text)
    }
    return sorted(findings, key=lambda finding: (finding[1], finding[0]))


def redact(text: str) -> tuple[str, int]:
    """Replace every rule match with ``<redacted:rule>``; return the text and the count."""
    count = 0
    while selected := _select_matches(text):
        replacements = sorted(
            ((*_span(match), f"<redacted:{name}>") for name, match in selected),
            key=lambda item: item[0],
        )
        chunks: list[str] = []
        cursor = 0
        for start, end, marker in replacements:
            chunks.append(text[cursor:start])
            chunks.append(marker)
            cursor = end
        chunks.append(text[cursor:])
        updated = "".join(chunks)
        if updated == text:
            break
        count += len(replacements)
        text = updated
    return text, count
