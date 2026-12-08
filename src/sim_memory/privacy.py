"""Strict public privacy projection and sanitization for SIM ledgers.

Git-tracked SIM ledgers must never leak private customer audio, transcripts,
phone numbers, email addresses, call IDs, absolute local paths, secrets, or raw
evaluator tracebacks.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping

# Includes `#` to support scenario IDs such as `payment_reminder_can_pay#0`.
CASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/@#-]{0,160}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GIT_REV_RE = re.compile(r"^[0-9a-f]{7,64}$")
METRIC_KEY_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

# Patterns that must never appear in public-safe prose or relative file paths.
_FORBIDDEN_PROSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("absolute_posix_path", re.compile(r"(?:^|[\s'\"(\[=:])/(?:Users|home|var|tmp|private|etc|root|opt)/")),
    ("absolute_windows_path", re.compile(r"[A-Za-z]:\\(?:Users|Windows|Temp)\\")),
    ("email_address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("phone_number", re.compile(r"(?<!\w)\+[1-9]\d{6,14}(?!\w)")),
    ("call_id", re.compile(r"\b(?:call|CA|RE|SM)[_-]?[0-9a-fA-F]{16,}\b")),
    ("secret_token", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|xai-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b")),
)

_MAX_PROSE_LEN = 1200
_MAX_NAME_LEN = 240
_MAX_FILE_PATH_LEN = 260


class PrivacyViolationError(ValueError):
    """Raised when data violates the public-safe projection contract."""


def validate_public_prose(text: str, *, field: str, max_len: int = _MAX_PROSE_LEN) -> str:
    """Validate that a prose field contains no forbidden private or secret patterns."""
    if not isinstance(text, str):
        raise PrivacyViolationError(f"{field} must be a string")
    cleaned = text.strip()
    if not cleaned:
        raise PrivacyViolationError(f"{field} must be non-empty")
    if len(cleaned) > max_len:
        raise PrivacyViolationError(f"{field} exceeds maximum length ({len(cleaned)} > {max_len})")
    for label, pattern in _FORBIDDEN_PROSE_PATTERNS:
        if pattern.search(cleaned):
            raise PrivacyViolationError(f"{field} contains forbidden pattern: {label}")
    return cleaned


def validate_optional_metadata(value: str, *, field: str, max_len: int = 120) -> str:
    """Validate optional persisted metadata strings against the public-safe boundary."""
    if not isinstance(value, str):
        raise PrivacyViolationError(f"{field} must be a string")
    cleaned = value.strip()
    if not cleaned:
        return ""
    return validate_public_prose(cleaned, field=field, max_len=max_len)


def validate_optional_uuid(value: str | None, *, field: str) -> str | None:
    """Require a valid canonical UUID string when supplied."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise PrivacyViolationError(f"{field} must be a UUID string")
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = uuid.UUID(cleaned)
    except ValueError as exc:
        raise PrivacyViolationError(f"{field} must be a valid UUID, got {value!r}") from exc
    return str(parsed)


def check_no_forbidden_patterns(text: str, *, field: str) -> None:
    """Reject raw strings containing secrets, PII, or absolute local paths."""
    for label, pattern in _FORBIDDEN_PROSE_PATTERNS:
        if pattern.search(text):
            raise PrivacyViolationError(f"{field} contains forbidden pattern: {label}")


def validate_extra_metrics(metrics: Mapping[str, Any], *, public_safe: bool = True) -> dict[str, float | int | bool | str]:
    """Validate persisted metrics against a closed scalar schema."""
    if not isinstance(metrics, Mapping):
        raise PrivacyViolationError("extra_metrics must be a mapping")
    if len(metrics) > 32:
        raise PrivacyViolationError("extra_metrics exceeds maximum 32 keys")
    clean: dict[str, float | int | bool | str] = {}
    for k, v in metrics.items():
        if not isinstance(k, str) or not METRIC_KEY_RE.match(k):
            raise PrivacyViolationError(f"invalid extra_metrics key: {k!r}")
        if public_safe:
            validate_public_prose(k, field="extra_metrics.key", max_len=64)
        if isinstance(v, bool):
            clean[k] = v
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                raise PrivacyViolationError(f"non-finite numeric metric for {k!r}")
            clean[k] = v
        elif isinstance(v, str):
            clean[k] = (
                validate_optional_metadata(v, field=f"extra_metrics.{k}", max_len=120)
                if public_safe
                else sanitize_prose_for_quarantine(v, max_len=120)
            )
        else:
            raise PrivacyViolationError(f"unsupported extra_metrics value type for {k!r}")
    return clean


def validate_quarantine_provenance(
    provenance: Mapping[str, Any] | None, *, public_safe: bool = True
) -> dict[str, float | int | bool | str | None]:
    """Validate or sanitize quarantine provenance against a closed scalar schema."""
    if provenance is None:
        return {}
    if not isinstance(provenance, Mapping):
        raise PrivacyViolationError("quarantine provenance must be a mapping")
    if len(provenance) > 24:
        raise PrivacyViolationError("quarantine provenance exceeds maximum 24 keys")
    clean: dict[str, float | int | bool | str | None] = {}
    for k, v in provenance.items():
        if not isinstance(k, str) or not METRIC_KEY_RE.match(k):
            raise PrivacyViolationError(f"invalid provenance key: {k!r}")
        if public_safe:
            validate_public_prose(k, field="provenance.key", max_len=64)
        if v is None or isinstance(v, bool):
            clean[k] = v
        elif isinstance(v, (int, float)):
            if isinstance(v, float) and (v != v or v in (float("inf"), float("-inf"))):
                raise PrivacyViolationError(f"non-finite numeric provenance value for {k!r}")
            clean[k] = v
        elif isinstance(v, str):
            clean[k] = (
                validate_optional_metadata(v, field=f"provenance.{k}", max_len=160)
                if public_safe
                else sanitize_prose_for_quarantine(v, max_len=160)
            )
        else:
            raise PrivacyViolationError(f"unsupported provenance value type for {k!r}")
    return clean


def validate_case_id(case_id: str) -> str:
    """Validate an opaque, bounded case/test identifier."""
    if not isinstance(case_id, str):
        raise PrivacyViolationError("case_id must be a string")
    cleaned = case_id.strip()
    if not cleaned or not CASE_ID_RE.match(cleaned):
        raise PrivacyViolationError(f"invalid opaque case_id: {case_id!r}")
    for label, pattern in _FORBIDDEN_PROSE_PATTERNS:
        if pattern.search(cleaned):
            raise PrivacyViolationError(f"case_id contains forbidden pattern ({label}): {case_id!r}")
    return cleaned


def normalize_relative_repo_path(raw: str) -> str:
    """Require a clean relative repository path (no absolute paths or traversal)."""
    if not isinstance(raw, str):
        raise PrivacyViolationError("file path must be a string")
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        raise PrivacyViolationError("file path must be non-empty")
    if len(cleaned) > _MAX_FILE_PATH_LEN:
        raise PrivacyViolationError(f"file path exceeds max length: {cleaned!r}")
    if cleaned.startswith("/") or cleaned.startswith("~") or re.match(r"^[A-Za-z]:/", cleaned):
        raise PrivacyViolationError(f"absolute file path forbidden in public ledger: {raw!r}")
    parts = Path(cleaned).parts
    if any(part in ("..", "") for part in parts):
        raise PrivacyViolationError(f"parent-traversal path forbidden: {raw!r}")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise PrivacyViolationError(f"invalid relative path: {raw!r}")
    for label, pattern in _FORBIDDEN_PROSE_PATTERNS:
        if pattern.search(normalized):
            raise PrivacyViolationError(f"file path contains forbidden pattern ({label}): {raw!r}")
    return normalized


def normalize_file_list(files: Iterable[str], *, public_safe: bool = True) -> list[str]:
    """Deduplicate and sort touched file paths."""
    out: list[str] = []
    seen: set[str] = set()
    for raw in files:
        norm = normalize_relative_repo_path(raw) if public_safe else str(raw).strip()
        if not norm:
            continue
        if norm not in seen:
            seen.add(norm)
            out.append(norm)
    return sorted(out)


def sanitize_prose_for_quarantine(text: str, *, max_len: int = 800) -> str:
    """Redact secret-like tokens, PII, and absolute local paths when quarantining legacy notes."""
    out = text.strip()
    out = re.sub(r"(?:^|(?<=[\s'\"(\[=:]))/(?:Users|home|var|tmp|private|etc|root|opt)/[^\s'\"\])]*", "<REDACTED:path>", out)
    out = re.sub(r"[A-Za-z]:\\(?:Users|Windows|Temp)\\[^\s'\"\])]*", "<REDACTED:path>", out)
    for label, pattern in _FORBIDDEN_PROSE_PATTERNS:
        if label in ("secret_token", "phone_number", "email_address", "call_id"):
            out = pattern.sub(f"<REDACTED:{label}>", out)
    if len(out) > max_len:
        out = out[: max_len - 3] + "..."
    return out


def ensure_not_inside_dir(candidate: Path, forbidden_parent: Path) -> None:
    """Refuse writing private artifacts inside a public repository tree."""
    c_real = Path(os.path.realpath(candidate))
    f_real = Path(os.path.realpath(forbidden_parent))
    try:
        c_real.relative_to(f_real)
    except ValueError:
        return
    raise PrivacyViolationError(
        f"private artifact path {c_real} must not live inside repository {f_real}"
    )
