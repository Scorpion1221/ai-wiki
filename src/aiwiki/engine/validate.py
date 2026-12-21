#!/usr/bin/env python3
"""Validate an Open Knowledge Format v0.2 bundle and AI Wiki profile.

``validate_okf_conformance`` implements the deliberately permissive OKF v0.2
interoperability contract.  ``validate_profile`` adds this deployment's producer
contract.  The CLI/default ``validate`` runs both: a bundle may use extension
fields, but it may not keep emitting the superseded v0.1 shape.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import threading
from collections import OrderedDict
from collections.abc import Mapping
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .document import (
    EVERGREEN_STALE_TYPES,
    OKFDocumentError,
    _instant,
    declared_stale_date,
    generated_fields,
    has_symlink_component,
    load_document,
    parse_document,
)

OKF_VERSION = "0.2"
EVERGREEN_SHORT_STALE_WARN_DAYS = 95
OKF_RESERVED = {"index.md", "log.md"}
PROFILE_STRUCTURAL = {"SCHEMA.md", "purpose.md"}
PROFILE_REQUIRED = ("type", "title", "description", "tags", "status", "generated", "sources")
VALID_STATUS = {"draft", "stable", "deprecated"}
LEGACY_KEYS = {"timestamp", "last_verified_at"}
LEGACY_STATUSES = {"reviewed", "canonical", "stale"}
LEGACY_CITATIONS_RE = re.compile(r"(?m)^# Citations\s*$")
LOG_H2_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")
ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ACTOR_RE = re.compile(r"^(?:human:[^\s/]+|process:[^\s/]+|[^\s/]+/[^\s/]+)$")
H1_RE = re.compile(r"^ {0,3}#(?:\s+|$)")
COMPUTATION_H1_RE = re.compile(r"^ {0,3}#\s+Computation(?:\s+#+)?\s*$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
# Frontmatter that slipped below the closing delimiter, e.g. an audit event written one
# line too low. Such lines are Markdown to every parser, so they never count as history.
SPILL_KEYS = set(PROFILE_REQUIRED) | {
    "verified", "stale_after", "usage_window", "confidence", "aliases", "contested",
    "contradictions", *LEGACY_KEYS,
}
SPILL_FLOW_EVENT_RE = re.compile(r"^\s*(?:-\s*)?\{(?=[^}]*\bby\s*:)(?=[^}]*\bat\s*:)[^}]*\}\s*$")
SPILL_BLOCK_EVENT_RE = re.compile(r"^\s*-\s+(by|at)\s*:\s*\S")
SPILL_EVENT_FIELD_RE = re.compile(r"^\s+(by|at)\s*:\s*\S")
SPILL_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*:(?:\s|$)")


def parse_doc(path: Path) -> tuple[dict[str, Any], str]:
    """Backward-compatible function name, now parsing only OKF v0.2 documents."""
    if path.is_symlink():
        raise OKFDocumentError("symlinks are not allowed in an OKF bundle")
    document = load_document(path)
    return document.frontmatter, document.body


def _walk(root: Path) -> tuple[list[Path], list[str]]:
    """One walk of the bundle: its markdown files and its symlink errors, exactly what the walks of
    ``_markdown_files`` and ``_bundle_symlink_errors`` find (same entries, same order) but with
    each entry's type read from its directory listing instead of another ``lstat``. The writer's
    bundle holds ~17,700 operational files under ``.okf``, and validate() walked it four times:
    ~2.7 s of the ~3.7 s one validation took on the writer host (2026-11-06). As in
    ``os.walk(followlinks=False)``, an entry counts as a directory when ``is_dir()`` (which follows a
    link) says so, an unreadable directory is skipped, and a linked directory is never entered."""
    files: list[Path] = []
    errors: list[str] = []

    def visit(directory: str, rel: str) -> None:
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError:
            return
        dirs, others = [], []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            (dirs if is_dir else others).append(entry)
        errors.extend(f"{rel}{entry.name}: symlinks are not allowed in an OKF bundle"
                      for entry in dirs + others if entry.is_symlink())
        files.extend(Path(entry.path) for entry in others  # Path.suffix, as before: '..md' differs by version
                     if Path(entry.name).suffix == ".md" and not entry.is_symlink()
                     and entry.is_file(follow_symlinks=False))
        for entry in dirs:
            if entry.name != ".git" and not entry.is_symlink():
                visit(entry.path, f"{rel}{entry.name}/")

    visit(os.fspath(root), "")
    return sorted(files), errors


def _markdown_files(root: Path) -> list[Path]:
    return _walk(root)[0]


def _bundle_symlink_errors(root: Path) -> list[str]:
    """Find bundle symlinks without following or opening their targets."""
    if root.is_symlink():
        return [".: symlinks are not allowed in an OKF bundle"]
    return _walk(root)[1]


def _is_profile_concept(path: Path, root: Path) -> bool:
    rel = path.relative_to(root)
    return path.name not in OKF_RESERVED | PROFILE_STRUCTURAL and ".okf" not in rel.parts


def should_check(path: Path, root: Path) -> bool:
    """Whether ``path`` is subject to the strict AI Wiki concept profile."""
    return path.suffix == ".md" and _is_profile_concept(path, root)


def _non_empty(value: Any) -> bool:
    return value not in (None, "", [])


def _valid_iso_datetime(value: Any) -> bool:
    if isinstance(value, datetime):
        return value.tzinfo is not None
    if not isinstance(value, str) or not value.strip():
        return False
    raw = value.strip()
    # A date alone is not a datetime, and a timezone makes audit events
    # unambiguous across runtimes.
    if "T" not in raw and " " not in raw:
        return False
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _valid_iso_date(value: Any) -> bool:
    if isinstance(value, datetime):
        return False
    if isinstance(value, date):
        return True
    if not isinstance(value, str) or not ISO_DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _validate_actor(value: Any, field: str) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return [f"{field} must be a non-empty actor"]
    if not ACTOR_RE.fullmatch(value.strip()):
        return [
            f"{field} must use human:<id>, process:<id>, or <producer>/<version>; got {value!r}"
        ]
    return []


def _validate_event(value: Any, field: str) -> list[str]:
    if not isinstance(value, dict):
        return [f"{field} must be a mapping with by and at"]
    errors = _validate_actor(value.get("by"), f"{field}.by")
    if not _valid_iso_datetime(value.get("at")):
        errors.append(f"{field}.at must be an ISO 8601 datetime with timezone")
    return errors


def _validate_generated(value: Any) -> list[str]:
    return _validate_event(value, "generated")


def _validate_verified(value: Any) -> list[str]:
    if value is None:
        return []
    events = [value] if isinstance(value, dict) else value
    if not isinstance(events, list) or not events:
        return ["verified must be a mapping or non-empty list of mappings"]
    errors: list[str] = []
    for i, event in enumerate(events):
        errors.extend(_validate_event(event, f"verified[{i}]"))
    return errors


def _validate_sources(value: Any) -> list[str]:
    if not isinstance(value, list) or not value:
        return ["sources must be a non-empty list of mappings"]
    errors: list[str] = []
    source_ids: set[str] = set()
    for i, source in enumerate(value):
        field = f"sources[{i}]"
        if not isinstance(source, dict):
            errors.append(f"{field} must be a mapping; legacy string sources are not supported")
            continue
        resource = source.get("resource")
        if not isinstance(resource, str) or not resource.strip():
            errors.append(f"{field}.resource must be a non-empty string")
        source_id = source.get("id")
        if source_id is not None:
            if not isinstance(source_id, str) or not source_id.strip():
                errors.append(f"{field}.id must be a non-empty string when present")
            elif source_id in source_ids:
                errors.append(f"{field}.id duplicates {source_id!r}")
            else:
                source_ids.add(source_id)
        usage_count = source.get("usage_count")
        if usage_count is not None and (
            not isinstance(usage_count, int) or isinstance(usage_count, bool) or usage_count < 0
        ):
            errors.append(f"{field}.usage_count must be a non-negative integer")
        last_modified = source.get("last_modified")
        if last_modified is not None and not _valid_iso_date(last_modified):
            errors.append(f"{field}.last_modified must be YYYY-MM-DD")
        if "usage_window" in source:
            errors.extend(_validate_usage_window(source.get("usage_window"), f"{field}.usage_window"))
    return errors


def _validate_usage_window(value: Any, field: str = "usage_window") -> list[str]:
    if not isinstance(value, dict):
        return [f"{field} must be a mapping with from and to dates"]
    errors: list[str] = []
    for key in ("from", "to"):
        if not _valid_iso_date(value.get(key)):
            errors.append(f"{field}.{key} must be YYYY-MM-DD")
    return errors


def _fenced_blocks_by_computation_section(body: str) -> list[int]:
    """Count complete fenced blocks under each top-level ``# Computation``.

    The small state machine deliberately ignores headings inside fenced code and
    accepts either backtick or tilde fences. Markdown permits a closing fence to
    be longer than its opener, so counting with a single regex is error-prone.
    """
    sections: list[int] = []
    current_section: int | None = None
    open_fence: tuple[str, int] | None = None

    for line in body.splitlines():
        if open_fence is not None:
            marker, minimum = open_fence
            if re.fullmatch(rf" {{0,3}}{re.escape(marker)}{{{minimum},}}\s*", line):
                if current_section is not None:
                    sections[current_section] += 1
                open_fence = None
            continue

        fence = FENCE_OPEN_RE.match(line)
        if fence:
            token = fence.group(1)
            open_fence = (token[0], len(token))
            continue

        if not H1_RE.match(line):
            continue
        if COMPUTATION_H1_RE.fullmatch(line):
            sections.append(0)
            current_section = len(sections) - 1
        else:
            current_section = None
    return sections


def _validate_resource_mapping(value: Any, field: str) -> list[str]:
    if not isinstance(value, dict):
        return [f"{field} must be a mapping with resource"]
    resource = value.get("resource")
    if not isinstance(resource, str) or not resource.strip():
        return [f"{field}.resource must be a non-empty string"]
    return []


def _validate_attested_computation(frontmatter: dict[str, Any], body: str) -> list[str]:
    errors: list[str] = []

    runtime = frontmatter.get("runtime")
    if not isinstance(runtime, str) or not runtime.strip():
        errors.append("Attested Computation.runtime must be a non-empty string")

    errors.extend(_validate_resource_mapping(frontmatter.get("executor"), "Attested Computation.executor"))
    errors.extend(_validate_resource_mapping(frontmatter.get("attester"), "Attested Computation.attester"))

    computation = frontmatter.get("computation")
    has_computation_path = isinstance(computation, str) and bool(computation.strip())
    if computation is not None and not has_computation_path:
        errors.append("Attested Computation.computation must be a non-empty path string")

    sections = _fenced_blocks_by_computation_section(body)
    inline_block_count = sum(sections)
    has_valid_inline_computation = len(sections) == 1 and inline_block_count == 1

    if has_computation_path and sections:
        errors.append(
            "Attested Computation must use computation path or one inline # Computation fence, not both"
        )
    elif not has_computation_path:
        if len(sections) != 1:
            errors.append(
                "Attested Computation without computation path must have exactly one # Computation section"
            )
        if inline_block_count != 1 or not has_valid_inline_computation:
            errors.append("Attested Computation # Computation section must contain exactly one fenced code block")
    return errors


def split_body_spill(body: str) -> tuple[list[str], str]:
    """Split leading spilled frontmatter/verification lines from a concept body.

    Returns the spilled lines (without newlines) and the remaining body. A body that
    does not start with spill is returned unchanged, including its leading blank lines.
    """
    lines = body.splitlines(keepends=True)
    spilled: list[str] = []
    in_key = False
    index = 0
    while index < len(lines):
        line = lines[index]
        following = lines[index + 1] if index + 1 < len(lines) else ""
        block = SPILL_BLOCK_EVENT_RE.match(line)
        field = SPILL_EVENT_FIELD_RE.match(following)
        key = SPILL_KEY_RE.match(line)
        if not line.strip():
            index += 1
            continue
        if line.strip() == "---":
            # A stray fence counts only when spill follows it; otherwise it is Markdown.
            if not split_body_spill("".join(lines[index + 1:]))[0]:
                break
            spilled.append(line)
            in_key = False
        elif SPILL_FLOW_EVENT_RE.match(line):
            spilled.append(line)
            in_key = False
        elif block and field and {block.group(1), field.group(1)} == {"by", "at"}:
            spilled.extend((line, following))
            in_key = False
            index += 1
        elif key and key.group(1) in SPILL_KEYS:
            spilled.append(line)
            in_key = True
        elif in_key and line[:1] in (" ", "\t", "-"):
            spilled.append(line)  # nested value of a spilled frontmatter key
        else:
            break
        index += 1
    if not spilled:
        return [], body
    return [line.rstrip("\r\n") for line in spilled], "".join(lines[index:])


def body_spill_errors(body: str) -> list[str]:
    """Document-local gate for concepts written by the current job or changeset."""
    spilled, _rest = split_body_spill(body)
    if not spilled:
        return []
    return [
        f"body starts with {len(spilled)} spilled frontmatter/verification line(s), "
        f"first {spilled[0].strip()!r}"
    ]


def validate_profile_document(frontmatter: dict[str, Any], body: str) -> list[str]:
    """Validate one concept against the strict AI Wiki OKF v0.2 profile.

    This filesystem-independent helper is shared with read surfaces so an invalid
    or legacy document cannot be presented as trusted knowledge merely because its
    YAML parses.  Returned errors are document-local; bundle validation adds paths.
    """
    errors: list[str] = []
    for key in PROFILE_REQUIRED:
        if not _non_empty(frontmatter.get(key)):
            errors.append(f"missing required frontmatter key {key}")

    for key in ("type", "title", "description"):
        value = frontmatter.get(key)
        if _non_empty(value) and (not isinstance(value, str) or not value.strip()):
            errors.append(f"{key} must be a non-empty string")

    for key in sorted(LEGACY_KEYS & frontmatter.keys()):
        errors.append(f"legacy frontmatter key {key} is not supported")

    status = frontmatter.get("status")
    if status not in VALID_STATUS:
        suffix = " (legacy status is not supported)" if status in LEGACY_STATUSES else ""
        errors.append(f"invalid status {status!r}; expected draft|stable|deprecated{suffix}")

    tags = frontmatter.get("tags")
    if not isinstance(tags, list) or not tags or any(
        not isinstance(tag, str) or not tag.strip() for tag in tags
    ):
        errors.append("tags must be a non-empty list of strings")

    errors.extend(_validate_generated(frontmatter.get("generated")))
    errors.extend(_validate_sources(frontmatter.get("sources")))
    errors.extend(_validate_verified(frontmatter.get("verified")))
    if frontmatter.get("type") == "Attested Computation":
        errors.extend(_validate_attested_computation(frontmatter, body))

    stale_after = frontmatter.get("stale_after")
    if stale_after is not None and not _valid_iso_date(stale_after):
        errors.append("stale_after must be YYYY-MM-DD")
    if "usage_window" in frontmatter:
        errors.extend(_validate_usage_window(frontmatter.get("usage_window")))
    if LEGACY_CITATIONS_RE.search(body):
        errors.append(
            "legacy # Citations section is not supported; "
            "use structured sources and source-id footnotes"
        )
    return errors


# Exact-byte validation cache for valid concepts. Every check in ``validate_okf_conformance`` and
# ``validate_profile`` on a single concept is a pure function of its bytes (no filesystem or clock
# dependence). Only bytes that pass *both* conformance and strict profile with zero errors are
# cached, so any invalid or edited file is always parsed and reported fresh.
_VALID_CONCEPT_CACHE: OrderedDict[bytes, None] = OrderedDict()
_VALID_CONCEPT_LOCK = threading.Lock()
_VALID_CONCEPT_MAX = 16384
_VALID_SENTINEL = object()  # stored in per-call ``documents`` dict when a file hit the valid cache


def _cache_has_valid(digest: bytes) -> bool:
    with _VALID_CONCEPT_LOCK:
        if digest in _VALID_CONCEPT_CACHE:
            _VALID_CONCEPT_CACHE.move_to_end(digest)
            return True
    return False


def _cache_mark_valid(digest: bytes) -> None:
    with _VALID_CONCEPT_LOCK:
        _VALID_CONCEPT_CACHE[digest] = None
        _VALID_CONCEPT_CACHE.move_to_end(digest)
        while len(_VALID_CONCEPT_CACHE) > _VALID_CONCEPT_MAX:
            _VALID_CONCEPT_CACHE.popitem(last=False)


def _loader(documents: dict | None):
    """``load_document`` for concept files, remembering each result (or its error) in ``documents``
    when the caller shares one dict between the two checks of a single validate().

    Returns ``_VALID_SENTINEL`` when ``path``'s exact bytes already passed both conformance and
    profile validation in ``_VALID_CONCEPT_CACHE``, skipping redundant YAML parsing and regex
    checks on unchanged concepts.
    """
    def load(path: Path):
        if documents is not None and path in documents:
            result = documents[path]
            if isinstance(result, Exception):
                raise result
            return result
        try:
            raw = path.read_bytes()
        except OSError as exc:
            if documents is not None:
                documents[path] = exc
            raise
        digest = hashlib.sha256(raw).digest()
        if _cache_has_valid(digest):
            if documents is not None:
                documents[path] = _VALID_SENTINEL
            return _VALID_SENTINEL
        try:
            text = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            doc = parse_document(text)
        except (UnicodeError, OKFDocumentError) as exc:
            if documents is not None:
                documents[path] = exc
            raise
        if _non_empty(doc.frontmatter.get("type")) and not validate_profile_document(doc.frontmatter, doc.body):
            _cache_mark_valid(digest)
            if documents is not None:
                documents[path] = _VALID_SENTINEL
            return _VALID_SENTINEL
        if documents is not None:
            documents[path] = doc
        return doc
    return load


def validate_okf_conformance(root: Path, walked: tuple[list[Path], list[str]] | None = None,
                             documents: dict | None = None) -> list[str]:
    """Validate the exact minimum OKF v0.2 bundle contract. ``walked`` (``_walk(root)``) and
    ``documents`` let validate() read the bundle once for both checks."""
    if root.is_symlink():
        return _bundle_symlink_errors(root)
    files, symlink_errors = walked or _walk(root)
    errors = list(symlink_errors)
    load = _loader(documents)
    for path in files:
        rel = path.relative_to(root)
        if path.name == "index.md":
            errors.extend(f"{rel}: {error}" for error in _validate_index(path, root))
            continue
        if path.name == "log.md":
            errors.extend(f"{rel}: {error}" for error in _validate_log(path))
            continue
        try:
            document = load(path)
        except (OSError, UnicodeError, OKFDocumentError) as exc:
            errors.append(f"{rel}: {exc}")
            continue
        if document is _VALID_SENTINEL:
            continue
        if not _non_empty(document.frontmatter.get("type")):
            errors.append(f"{rel}: missing required frontmatter key type")
    return errors


def _validate_index(path: Path, root: Path) -> list[str]:
    try:
        document = load_document(path, require_frontmatter=False)
    except (OSError, UnicodeError, OKFDocumentError) as exc:
        return [str(exc)]
    is_root = path.parent.resolve() == root.resolve()
    if document.frontmatter and not is_root:
        return ["only the bundle-root index.md may contain frontmatter"]
    if document.frontmatter and set(document.frontmatter) != {"okf_version"}:
        return ["root index.md frontmatter may contain only okf_version"]
    return []


def _validate_log(path: Path) -> list[str]:
    try:
        document = load_document(path, require_frontmatter=False)
    except (OSError, UnicodeError, OKFDocumentError) as exc:
        return [str(exc)]
    errors: list[str] = []
    dates: list[date] = []
    seen: set[date] = set()
    for heading in LOG_H2_RE.findall(document.body):
        if not ISO_DATE_RE.fullmatch(heading):
            errors.append(f"log date heading must be YYYY-MM-DD; got {heading!r}")
            continue
        try:
            parsed = date.fromisoformat(heading)
        except ValueError:
            errors.append(f"log date heading must be a valid calendar date; got {heading!r}")
            continue
        if parsed in seen:
            errors.append(f"log date heading must not be repeated; got {heading!r}")
        seen.add(parsed)
        dates.append(parsed)
    if any(older >= newer for newer, older in zip(dates, dates[1:], strict=False)):
        errors.append("log date headings must be unique and newest first")
    return errors


def validate_profile(root: Path, walked: tuple[list[Path], list[str]] | None = None,
                     documents: dict | None = None) -> list[str]:
    """Validate the stricter AI Wiki producer profile for OKF v0.2 concepts."""
    if root.is_symlink():
        return _bundle_symlink_errors(root)
    files, symlink_errors = walked or _walk(root)
    errors = list(symlink_errors)
    load = _loader(documents)
    root_index = root / "index.md"
    if root_index.is_symlink():
        pass  # the filesystem safety error above is sufficient; never read target
    elif not root_index.is_file():
        errors.append("missing root index.md")
    else:
        try:
            index_document = load_document(root_index, require_frontmatter=False)
        except (OSError, UnicodeError, OKFDocumentError) as exc:
            errors.append(f"index.md: {exc}")
        else:
            if str(index_document.frontmatter.get("okf_version") or "") != OKF_VERSION:
                errors.append(f'index.md: okf_version must be "{OKF_VERSION}"')

    for path in files:
        if not should_check(path, root):
            continue
        rel = path.relative_to(root)
        try:
            document = load(path)
        except (OSError, UnicodeError, OKFDocumentError):
            # Exact conformance reports the more useful parser error.
            continue
        if document is _VALID_SENTINEL:
            continue
        frontmatter, body = document.frontmatter, document.body
        errors.extend(f"{rel}: {error}" for error in validate_profile_document(frontmatter, body))

    return errors


def validate(root: Path) -> list[str]:
    """Run exact OKF v0.2 conformance followed by the strict AI Wiki profile."""
    walked = None if root.is_symlink() else _walk(root)
    documents: dict = {}  # neither check edits a document it reads
    return list(dict.fromkeys(validate_okf_conformance(root, walked, documents)
                              + validate_profile(root, walked, documents)))


def _body_spill_findings(root: Path, rels) -> list[str]:
    findings: list[str] = []
    for rel in sorted(set(rels)):
        path = root / rel
        if path.is_symlink() or not path.is_file() or not should_check(path, root):
            continue
        try:
            document = load_document(path)
        except (OSError, UnicodeError, OKFDocumentError):
            continue  # conformance reports the parser error
        findings.extend(f"{rel}: {error}" for error in body_spill_errors(document.body))
    return findings


def validate_changed(root: Path, rels) -> list[str]:
    """Strict checks for concepts the current job or changeset writes.

    Existing bundle content is not re-judged here, so a legacy defect elsewhere never
    blocks unrelated work; ``spill_warnings`` reports it instead.
    """
    return _body_spill_findings(root, rels)


def spill_warnings(root: Path) -> list[str]:
    """Bundle-wide spilled-frontmatter findings, reported as warnings only."""
    return _body_spill_findings(
        root, (path.relative_to(root).as_posix() for path in _markdown_files(root)),
    )


def evergreen_short_stale_after_warning(
    frontmatter: Mapping[str, Any],
    *,
    reference_date: date | None = None,
    before_frontmatter: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a non-blocking warning when an evergreen concept declares a short ``stale_after``.

    Evergreen types (``Decision``, ``Contract``, ``Data Source``, ``Hub``) default to 180 days.
    When ``before_frontmatter`` is supplied, edits that leave a pre-existing legacy ``stale_after``
    untouched on an already-evergreen concept stay silent so legacy pages and ``bundle-source``
    attention fixes are never spammed.
    """
    raw_type = frontmatter.get("type")
    if not isinstance(raw_type, str) or raw_type.strip() not in EVERGREEN_STALE_TYPES:
        return None
    if frontmatter.get("status") == "deprecated":
        return None
    raw_stale = frontmatter.get("stale_after")
    if not _valid_iso_date(raw_stale):
        return None
    after_stale = declared_stale_date(frontmatter)  # type: ignore[arg-type]
    if after_stale is None:
        return None
    if before_frontmatter is not None:
        before_type = before_frontmatter.get("type")
        was_evergreen = isinstance(before_type, str) and before_type.strip() in EVERGREEN_STALE_TYPES
        before_raw = before_frontmatter.get("stale_after")
        before_stale = declared_stale_date(before_frontmatter) if _valid_iso_date(before_raw) else None  # type: ignore[arg-type]
        if was_evergreen and after_stale == before_stale:
            return None
    if reference_date is not None:
        ref = reference_date
    else:
        _gen_by, gen_at = generated_fields(frontmatter)  # type: ignore[arg-type]
        instant = _instant(gen_at)
        if instant is None:
            return None
        ref = instant.astimezone(UTC).date()
    delta_days = (after_stale - ref).days
    if delta_days > EVERGREEN_SHORT_STALE_WARN_DAYS:
        return None
    concept_type = raw_type.strip()
    return (
        f"{concept_type} declares stale_after {after_stale.isoformat()} "
        f"({delta_days}d from {ref.isoformat()}, <={EVERGREEN_SHORT_STALE_WARN_DAYS}d); "
        "evergreen 180d default: omit stale_after unless genuinely short-lived, or use +180d"
    )


def evergreen_stale_warnings(root: Path, rels) -> list[str]:
    """Non-blocking short-``stale_after`` warnings for changed evergreen concepts only."""
    warnings: list[str] = []
    root_resolved = root.resolve()
    for rel in sorted(set(rels)):
        path = root / rel
        if path.is_symlink() or has_symlink_component(root, path):
            continue
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.is_relative_to(root_resolved) or not resolved.is_file():
            continue
        if not should_check(resolved, root_resolved):
            continue
        try:
            document = load_document(resolved)
        except (OSError, UnicodeError, OKFDocumentError):
            continue
        warning = evergreen_short_stale_after_warning(document.frontmatter)
        if warning:
            warnings.append(f"{rel}: {warning}")
    return warnings


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Validate an OKF v0.2 bundle.")
    parser.add_argument("bundle", type=Path)
    parser.add_argument(
        "--conformance-only",
        action="store_true",
        help="check only the permissive official OKF v0.2 interoperability contract",
    )
    parser.add_argument(
        "--changed",
        nargs="+",
        default=[],
        metavar="REL",
        help="bundle-relative concepts written by this change; spilled frontmatter in them is an error",
    )
    args = parser.parse_args(argv)
    root_input = args.bundle.expanduser()
    if root_input.is_symlink():
        print("ERROR: .: symlinks are not allowed in an OKF bundle", file=sys.stderr)
        print("FAILED: 1 error(s)", file=sys.stderr)
        return 1
    root = root_input.resolve()
    if not root.is_dir():
        print(f"not a directory: {root}", file=sys.stderr)
        return 2
    errors = validate_okf_conformance(root) if args.conformance_only else validate(root)
    if not args.conformance_only:
        errors.extend(validate_changed(root, args.changed))
        for warning in spill_warnings(root) + evergreen_stale_warnings(root, args.changed):
            if warning not in errors:
                print(f"WARNING: {warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print(f"FAILED: {len(errors)} error(s)", file=sys.stderr)
        return 1
    mode = "OKF v0.2 conformance" if args.conformance_only else "OKF v0.2 + AI Wiki profile"
    print(f"OK: {root} ({mode})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
