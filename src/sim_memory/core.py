"""An experiment log for changes that were measured by a test.

One JSON file per attempt in a store directory: what was changed, which cases
the author predicted the change would fix, what the test measured against a
baseline run, and whether the author kept the change.  Attempts are grouped by
the problem they address and a dropped attempt stays in the log, so the next
person sees what was already tried.  The shape follows arXiv:2611.18856.

What a reader of the log can rely on, and what they cannot:

**Measured and decided are different fields.**  ``measured`` is computed here
from two results files.  ``decided`` is what the author says they did with the
change.  A change can be kept although it fixed nothing, and the view says so
in those words.

**A run that cannot be compared is refused, not recorded.**  The readers in
``readers.py`` decide that; nothing half-measured reaches the store.

**The order of prediction and measurement is recorded, not enforced.**  Both
times are clock times.  When the results are the older of the two the view
says the prediction was written after the results.

**The store keeps what it is given.**  Case names, statuses, hashes and the
author's own short text are written as they are; put no secret in them.

This code writes only inside its store directory, and reads only the store
and the two results files it is given.
"""

from __future__ import annotations

import errno
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import math
import os
import re
import stat
import sys
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

SCHEMA = "sim.attempt.v1"
PASS, FAIL, SKIP = STATUSES = ("pass", "fail", "skip")
MAX_METRICS = 20
MAX_METRIC_VALUE = 1e15


class _Opt:
    """Marks an optional key inside a ``_fits`` schema dictionary."""

    __slots__ = ("shape",)

    def __init__(self, shape: Any) -> None:
        self.shape = shape


_MOVE = {"id": str, "was": str, "now": str}
_METRIC_PAIR = {"before": (int, float), "after": (int, float)}
#: The exact keys and value types of an attempt file.  A tuple is a choice, ``[x]`` a list of x, ``{str: x}`` any keys.
_ATTEMPT = {
    "schema": str, "id": str, "problem": str, "what": str, "files": [str], "predicted": [str], "predicted_at": str,
    "measured": (None, {
        "at": str, "results_sha256": str, "baseline_sha256": str, "results_time": str, "results_time_from": str,
        "prediction_written_after_results": bool, "counts": {PASS: int, FAIL: int, SKIP: int},
        "before_counts": _Opt({PASS: int, FAIL: int, SKIP: int}),
        "metrics": _Opt({str: _METRIC_PAIR}),
        "fixed": [_MOVE], "missed": [_MOVE], "regressed": [_MOVE], "also_improved": [_MOVE], "already_passing": [str],
        "setting": {"evaluator": str, "benchmark": str, "instrument": {str: str}, "labels": {str: str}, "revision": str,
                    "baseline_revision": str, "uncommitted_edits": [str], "comparison_rule": str, "stated_by_author": [str]},
    }),
    "decided": (None, {"kept": bool, "at": str, "note": str}),
}
DEFAULT_RULE = "sim-default"
MAX_ATTEMPT_BYTES = 2 * 1024 * 1024
_MOVE_STATUS_RE = re.compile(r"^(?:(pass|fail|skip)(?: \d{1,9}/\d{1,9})?|(not asked))$")

ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@#\[\]()=,+-]{0,299}$")
PROBLEM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_DIR_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_FILE_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_FILE_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)


class SimError(ValueError):
    """The log refuses this; the message says why."""


class ConflictError(SimError):
    """A conditional import or sync update conflicted with the attempt already in the store."""


def short_text(value: Any, *, what: str, limit: int = 600) -> str:
    """The author's free text with its white space collapsed."""

    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > limit or not text.isprintable():
        raise SimError(f"{what} must be printable text of 1 to {limit} characters")
    return text


def identifier(value: Any, *, what: str) -> str:
    """An id or a key exactly as given, or a refusal: an evaluator, a benchmark, a revision, a rule, a label key."""

    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise SimError(f"{what} {repr(value)[:80]} is not a plain identifier "
                       "(letters, digits and _ . : / @ # [ ] ( ) = , + - with no spaces, starting with a letter, a digit or _)")
    return value


def case_name(value: Any, *, what: str) -> str:
    """A case name exactly as given, or a refusal.

    A test runner names its cases freely ("Header renders::should show the
    logo", "test_get[GET /users]"), so a case name is any one line of
    printable text.  It is never trimmed or rewritten: two different names
    stay two different cases, and a prediction matches character by character.
    """

    if not isinstance(value, str) or not 1 <= len(value) <= 300 or value != value.strip() or not value.isprintable():
        raise SimError(f"{what} {repr(value)[:80]} is not a case name: one line of printable text, 1 to 300 characters, "
                       "with no white space at either end")
    return value


def repository_path(value: Any) -> str:
    text = short_text(value, what="--file", limit=260)
    parts = Path(text.replace("\\", "/")).parts
    if text.startswith(("/", "\\", "~")) or ".." in parts or re.match(r"[A-Za-z]:", text):
        raise SimError(f"--file {text!r} must be a path inside the repository")
    normalized = "/".join(part for part in parts if part != ".")
    if not normalized:
        raise SimError(f"--file {text!r} must be a path inside the repository")
    return normalized


def utc(moment: float | None = None) -> str:
    stamp = datetime.now(timezone.utc) if moment is None else datetime.fromtimestamp(moment, timezone.utc)
    return stamp.strftime(TIME_FORMAT)


# -- the store: one file per attempt -----------------------------------------


def _open_dir_chain(path: Path) -> int:
    """Open ``path`` by traversing every component via ``dir_fd`` with ``O_NOFOLLOW | O_DIRECTORY``.

    Allows only macOS's top-level ``/var``, ``/tmp`` and ``/etc`` system aliases
    (resolving into ``/private/<name>`` via no-follow opens) so temporary test
    directories on macOS work while rejecting every user/project symlinked ancestor.
    """

    target = path if path.is_absolute() else (Path.cwd() / path)
    parts = [part for part in target.parts[1:] if part not in ("", ".")]
    root_fd = os.open(target.anchor or "/", _DIR_OPEN_FLAGS)
    cur_fd = root_fd
    cur_path = Path(target.anchor or "/")
    try:
        for index, part in enumerate(parts):
            next_path = cur_path / part
            try:
                next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        is_link = stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode)
                    except OSError:
                        is_link = exc.errno == errno.ELOOP
                    if is_link and index == 0 and sys.platform == "darwin" and part in ("var", "tmp", "etc"):
                        priv_fd = os.open("private", _DIR_OPEN_FLAGS, dir_fd=cur_fd)
                        try:
                            next_fd = os.open(part, _DIR_OPEN_FLAGS, dir_fd=priv_fd)
                        finally:
                            os.close(priv_fd)
                    elif is_link:
                        raise SimError(f"{next_path} is a symbolic link; the log refuses symlinked store directories") from exc
                    else:
                        raise SimError(f"{next_path} is not a directory") from exc
                else:
                    raise
            os.close(cur_fd)
            cur_fd = next_fd
            cur_path = next_path
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


@contextmanager
def _locked_store_fd(store: Path, *, create: bool = False) -> Iterator[int | None]:
    """Open ``store`` safely via component-by-component ``dir_fd`` traversal and hold an exclusive ``flock``."""

    if create:
        target = store if store.is_absolute() else (Path.cwd() / store)
        if not target.name or target.name in (".", ".."):
            raise SimError(f"{store} is not a valid store directory path")
        try:
            parent_fd = _open_dir_chain(target.parent)
        except FileNotFoundError as exc:
            raise SimError(f"{store.parent} is not a directory; the log creates its store directory and nothing above it") from exc
        except SimError as exc:
            if "is not a directory" in str(exc) and "symbolic link" not in str(exc):
                raise SimError(f"{store.parent} is not a directory; the log creates its store directory and nothing above it") from exc
            raise
        try:
            try:
                os.mkdir(target.name, dir_fd=parent_fd)
            except FileExistsError:
                pass
            try:
                store_fd = os.open(target.name, _DIR_OPEN_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    try:
                        is_link = stat.S_ISLNK(os.lstat(target.name, dir_fd=parent_fd).st_mode)
                    except OSError:
                        is_link = exc.errno == errno.ELOOP
                    if is_link:
                        raise SimError(f"{store} is a symbolic link; the log refuses symlinked store directories") from exc
                    raise SimError(f"{store} is not a directory") from exc
                raise
        finally:
            os.close(parent_fd)
    else:
        try:
            store_fd = _open_dir_chain(store)
        except FileNotFoundError:
            yield None
            return
    try:
        if fcntl is not None:
            fcntl.flock(store_fd, fcntl.LOCK_EX)
        yield store_fd
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(store_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(store_fd)


def _write_in_fd(store_fd: int, store: Path, attempt: Mapping[str, Any]) -> None:
    final_name = f"{attempt['id']}.json"
    tmp_name = f".{final_name}.{uuid.uuid4().hex[:8]}.tmp"
    payload = (json.dumps(attempt, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(payload) > MAX_ATTEMPT_BYTES:
        raise SimError(f"attempt {attempt['id']} exceeds maximum attempt size ({MAX_ATTEMPT_BYTES} bytes)")
    created_tmp = False
    try:
        try:
            existing = os.lstat(final_name, dir_fd=store_fd)
        except FileNotFoundError:
            existing = None
        if existing is not None and stat.S_ISLNK(existing.st_mode):
            raise SimError(f"{final_name} in {store} is a symbolic link; move it out of the store")
        try:
            file_fd = os.open(tmp_name, _FILE_CREATE_FLAGS, 0o644, dir_fd=store_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"{tmp_name} in {store} is a symbolic link; move it out of the store") from exc
            raise
        created_tmp = True
        with os.fdopen(file_fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_name, final_name, src_dir_fd=store_fd, dst_dir_fd=store_fd)
        created_tmp = False
    finally:
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=store_fd)
            except OSError:
                pass


def _write(store: Path, attempt: Mapping[str, Any]) -> None:
    with _locked_store_fd(store, create=True) as store_fd:
        assert store_fd is not None
        _write_in_fd(store_fd, store, attempt)


def _fits(value: Any, shape: Any) -> bool:
    """Whether a value read from an attempt file has the keys and types of ``shape``."""

    if isinstance(shape, tuple):
        return any(_fits(value, choice) for choice in shape)
    if shape is None:
        return value is None
    if isinstance(shape, list):
        return isinstance(value, list) and all(_fits(item, shape[0]) for item in value)
    if isinstance(shape, dict) and str in shape:
        return isinstance(value, dict) and all(_fits(item, shape[str]) for item in value.values())
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return False
        required = {key for key, part in shape.items() if not isinstance(part, _Opt)}
        allowed = set(shape)
        val_keys = set(value)
        if not (required <= val_keys <= allowed):
            return False
        return all(
            _fits(value[key], shape[key].shape if isinstance(shape[key], _Opt) else shape[key])
            for key in val_keys
        )
    return type(value) is shape


def _is_utc_timestamp(value: str) -> bool:
    try:
        return datetime.strptime(value, TIME_FORMAT).strftime(TIME_FORMAT) == value
    except ValueError:
        return False


def _is_single_line_printable(value: str, *, min_len: int = 1, max_len: int = 600) -> bool:
    return min_len <= len(value) <= max_len and value.isprintable() and "\n" not in value and "\r" not in value


def _is_valid_case(value: str) -> bool:
    return 1 <= len(value) <= 300 and value == value.strip() and value.isprintable() and "\n" not in value and "\r" not in value


def _is_valid_repo_path(value: str) -> bool:
    try:
        return repository_path(value) == value and _is_single_line_printable(value, max_len=260)
    except SimError:
        return False


def _move_base_status(status_text: str) -> str | None:
    match = _MOVE_STATUS_RE.fullmatch(status_text)
    if not match:
        return None
    return match.group(1) or match.group(2)


def _valid_attempt_semantics(attempt: Mapping[str, Any], *, stem: str) -> bool:
    if attempt["schema"] != SCHEMA or attempt["id"] != stem:
        return False
    if (attempt["measured"] is None) != (attempt["decided"] is None):
        return False
    if not PROBLEM_RE.fullmatch(attempt["problem"]):
        return False
    if not _is_single_line_printable(attempt["what"], min_len=1, max_len=600):
        return False
    if not all(_is_valid_repo_path(path) for path in attempt["files"]) or len(set(attempt["files"])) != len(attempt["files"]):
        return False
    if (
        not attempt["predicted"]
        or not all(_is_valid_case(item) for item in attempt["predicted"])
        or len(set(attempt["predicted"])) != len(attempt["predicted"])
    ):
        return False
    if not _is_utc_timestamp(attempt["predicted_at"]):
        return False
    measured = attempt["measured"]
    if measured is not None:
        if not (_is_utc_timestamp(measured["at"]) and _is_utc_timestamp(measured["results_time"])):
            return False
        if measured["results_time_from"] not in ("file", "document"):
            return False
        if measured["prediction_written_after_results"] != (measured["results_time"] < attempt["predicted_at"]):
            return False
        if not (SHA256_RE.fullmatch(measured["results_sha256"]) and SHA256_RE.fullmatch(measured["baseline_sha256"])):
            return False
        if any(value < 0 for value in measured["counts"].values()) or sum(measured["counts"].values()) < 1:
            return False
        if not all(_is_valid_case(name) for name in measured["already_passing"]):
            return False
        for key in ("fixed", "missed", "regressed", "also_improved"):
            for row in measured[key]:
                if not (
                    _is_valid_case(row["id"])
                    and _is_single_line_printable(row["was"], min_len=1, max_len=200)
                    and _is_single_line_printable(row["now"], min_len=1, max_len=200)
                ):
                    return False
        pred_set = set(attempt["predicted"])
        fixed_ids = [row["id"] for row in measured["fixed"]]
        ap_ids = list(measured["already_passing"])
        missed_ids = [row["id"] for row in measured["missed"]]
        reg_ids = [row["id"] for row in measured["regressed"]]
        also_ids = [row["id"] for row in measured["also_improved"]]
        if (
            len(set(fixed_ids)) != len(fixed_ids)
            or len(set(ap_ids)) != len(ap_ids)
            or len(set(missed_ids)) != len(missed_ids)
            or len(set(reg_ids)) != len(reg_ids)
            or len(set(also_ids)) != len(also_ids)
        ):
            return False
        fixed_set, ap_set, missed_set, reg_set, also_set = (
            set(fixed_ids),
            set(ap_ids),
            set(missed_ids),
            set(reg_ids),
            set(also_ids),
        )
        if (fixed_set & ap_set) or (fixed_set & missed_set) or (ap_set & missed_set):
            return False
        if (fixed_set | ap_set | missed_set) != pred_set:
            return False
        if also_set & pred_set:
            return False
        if reg_set & (fixed_set | also_set):
            return False
        missed_map = {row["id"]: row for row in measured["missed"]}
        reg_map = {row["id"]: row for row in measured["regressed"]}

        known_now: dict[str, str] = {cid: PASS for cid in (fixed_set | ap_set | also_set)}
        for row in (*measured["fixed"], *measured["also_improved"]):
            was_b, now_b = _move_base_status(row["was"]), _move_base_status(row["now"])
            if was_b is None or now_b != PASS or was_b == PASS:
                return False
        for row in measured["missed"]:
            was_b, now_b = _move_base_status(row["was"]), _move_base_status(row["now"])
            if was_b is None or now_b is None or now_b == PASS:
                return False
            if now_b in STATUSES:
                known_now[row["id"]] = now_b
        for cid, row in reg_map.items():
            was_b, now_b = _move_base_status(row["was"]), _move_base_status(row["now"])
            if was_b is None or now_b is None:
                return False
            if was_b != PASS and now_b == PASS:
                return False  # An improved transition cannot be labeled regressed.
            if cid in ap_set and not (was_b == PASS and now_b == PASS):
                return False
            if cid in missed_map and (row["was"], row["now"]) != (missed_map[cid]["was"], missed_map[cid]["now"]):
                return False
            if now_b in STATUSES:
                if cid in known_now and known_now[cid] != now_b:
                    return False
                known_now[cid] = now_b
        for status in STATUSES:
            needed = sum(1 for value in known_now.values() if value == status)
            if measured["counts"][status] < needed:
                return False
        if "before_counts" in measured:
            before_counts = measured["before_counts"]
            if any(value < 0 for value in before_counts.values()):
                return False
            if sum(before_counts.values()) != sum(measured["counts"].values()):
                return False
            known_transitions: dict[str, tuple[str, str]] = {cid: (PASS, PASS) for cid in ap_set}
            for row in (*measured["fixed"], *measured["also_improved"], *measured["missed"], *measured["regressed"]):
                was_b = _move_base_status(row["was"])
                now_b = _move_base_status(row["now"])
                if was_b in STATUSES and now_b in STATUSES:
                    cid = row["id"]
                    if cid in known_transitions and known_transitions[cid] != (was_b, now_b):
                        return False
                    known_transitions[cid] = (was_b, now_b)
            rem_before: dict[str, int] = {}
            rem_after: dict[str, int] = {}
            for status in STATUSES:
                kb = sum(1 for wb, _ in known_transitions.values() if wb == status)
                ka = sum(1 for _, nb in known_transitions.values() if nb == status)
                rem_before[status] = before_counts[status] - kb
                rem_after[status] = measured["counts"][status] - ka
                if rem_before[status] < 0 or rem_after[status] < 0:
                    return False
            # Unlisted cases cannot have improved (all improvements appear in fixed or also_improved).
            if rem_after[PASS] > rem_before[PASS]:
                return False
            # On v0.5.0+ records (carrying before_counts), comparison.rule == 'sim-default' is reserved for the
            # built-in rule; enforce exact default_regressed membership on known and unlisted transitions while
            # keeping legacy pre-0.5.0 records without before_counts readable.
            if measured["setting"]["comparison_rule"] == DEFAULT_RULE:
                for row in measured["regressed"]:
                    if _move_base_status(row["was"]) not in STATUSES or _move_base_status(row["now"]) not in STATUSES:
                        return False
                for cid, (was_b, now_b) in known_transitions.items():
                    is_def_reg = (was_b == PASS and now_b != PASS) or (was_b, now_b) in ((FAIL, SKIP), (SKIP, FAIL))
                    if is_def_reg != (cid in reg_set):
                        return False
                if any(rem_before[status] != rem_after[status] for status in STATUSES):
                    return False
        if "metrics" in measured:
            metrics = measured["metrics"]
            if not metrics or len(metrics) > MAX_METRICS:
                return False
            for mkey, pair in metrics.items():
                if not NAME_RE.fullmatch(mkey):
                    return False
                try:
                    bval = float(pair["before"])
                    aval = float(pair["after"])
                except OverflowError:
                    return False
                if not (
                    math.isfinite(bval)
                    and 0.0 <= bval <= MAX_METRIC_VALUE
                    and math.isfinite(aval)
                    and 0.0 <= aval <= MAX_METRIC_VALUE
                ):
                    return False
        setting = measured["setting"]
        if not (NAME_RE.fullmatch(setting["evaluator"]) and NAME_RE.fullmatch(setting["comparison_rule"])):
            return False
        for opt in ("benchmark", "revision", "baseline_revision"):
            if setting[opt] != "" and not NAME_RE.fullmatch(setting[opt]):
                return False
        for ns in ("instrument", "labels"):
            for key, val in setting[ns].items():
                if not NAME_RE.fullmatch(key) or not _is_single_line_printable(val, min_len=0, max_len=200):
                    return False
        if (
            any(side not in ("results", "baseline") for side in setting["uncommitted_edits"])
            or len(set(setting["uncommitted_edits"])) != len(setting["uncommitted_edits"])
        ):
            return False
        if (
            any(not NAME_RE.fullmatch(key) for key in setting["stated_by_author"])
            or len(set(setting["stated_by_author"])) != len(setting["stated_by_author"])
        ):
            return False
        decided = attempt["decided"]
        if not _is_utc_timestamp(decided["at"]):
            return False
        if decided["note"] != "" and not _is_single_line_printable(decided["note"], min_len=1, max_len=600):
            return False
    return True


def _load_attempts_from_fd(store_fd: int, store: Path) -> list[dict[str, Any]]:
    attempts = []
    for name in sorted(os.listdir(store_fd)):
        st = os.lstat(name, dir_fd=store_fd)
        if stat.S_ISLNK(st.st_mode):
            raise SimError(f"{name} in {store} is a symbolic link; move it out of the store")
        attempt = None
        if stat.S_ISREG(st.st_mode) and name.endswith(".json") and ID_RE.fullmatch(name[:-5]):
            try:
                file_fd = os.open(name, _FILE_READ_FLAGS, dir_fd=store_fd)
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise SimError(f"{name} in {store} is a symbolic link; move it out of the store") from exc
                attempt = None
            else:
                try:
                    fst = os.fstat(file_fd)
                    if not stat.S_ISREG(fst.st_mode):
                        os.close(file_fd)
                        attempt = None
                    else:
                        with os.fdopen(file_fd, "rb") as handle:
                            # Keep reading existing legacy v0.3.0 store files of any size for backward compatibility;
                            # MAX_ATTEMPT_BYTES is enforced on all new writes and imports.
                            attempt = json.loads(handle.read().decode("utf-8"))
                except (OSError, ValueError):
                    attempt = None
        if not _fits(attempt, _ATTEMPT) or not _valid_attempt_semantics(attempt, stem=name[:-5]):
            raise SimError(f"{name} in {store} is not a {SCHEMA} attempt file named after its id; move it out of the store")
        attempts.append(attempt)
    return sorted(attempts, key=lambda attempt: (attempt["predicted_at"], attempt["id"]))


def load_attempts(store: Path) -> list[dict[str, Any]]:
    """Every attempt in the store, oldest prediction first.  A missing store is an empty one.

    Anything else in the directory is an error that names the file: a file the
    view skipped would be an attempt nobody can see, and one with a field of
    the wrong type or invalid shape would fail later without saying which file it was.
    """

    with _locked_store_fd(store, create=False) as store_fd:
        if store_fd is None:
            return []
        return _load_attempts_from_fd(store_fd, store)


def _find_unmeasured(attempts: Sequence[dict[str, Any]], store: Path, attempt_id: str, *, verb: str = "measured again") -> dict[str, Any]:
    found = [attempt for attempt in attempts if attempt["id"] == attempt_id]
    if not found:
        raise SimError(f"no attempt {attempt_id} in {store}")
    if found[0]["measured"] is not None:
        raise SimError(f"{attempt_id} is already measured and cannot be {verb}; a second run of a change is a new attempt")
    return found[0]


def attempt_sha256(attempt: Mapping[str, Any]) -> str:
    """Canonical SHA-256 hex digest of an attempt record for conditional sync/import."""

    canonical = json.dumps(attempt, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _prediction_identity(attempt: Mapping[str, Any]) -> tuple[Any, ...]:
    """Every immutable field that defines the exact prediction being measured."""

    return (
        attempt["schema"],
        attempt["id"],
        attempt["problem"],
        attempt["what"],
        tuple(attempt["files"]),
        tuple(attempt["predicted"]),
        attempt["predicted_at"],
    )


def validate_attempt(attempt: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an attempt mapping against the full ``sim.attempt.v1`` schema, semantics and size bound."""

    if not isinstance(attempt, Mapping):
        raise SimError("attempt must be a JSON object")
    try:
        serialized = json.dumps(attempt, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
        raw_bytes = serialized.encode("utf-8")
        candidate = json.loads(serialized)
    except (TypeError, ValueError, UnicodeEncodeError) as exc:
        raise SimError(f"attempt is not valid JSON data: {exc}") from exc
    if len(raw_bytes) > MAX_ATTEMPT_BYTES:
        raise SimError(f"attempt exceeds maximum attempt size ({MAX_ATTEMPT_BYTES} bytes)")
    stem = candidate.get("id") if isinstance(candidate, dict) and isinstance(candidate.get("id"), str) else ""
    if not ID_RE.fullmatch(stem) or not _fits(candidate, _ATTEMPT) or not _valid_attempt_semantics(candidate, stem=stem):
        raise SimError(f"attempt {stem!r} is not a valid {SCHEMA} record")
    return candidate


def import_attempt(
    store: Path,
    attempt: Mapping[str, Any],
    *,
    expected_sha256: str | None = None,
    allow_create: bool = True,
    max_attempts: int | None = None,
) -> dict[str, Any]:
    """Transactionally validate and import an author-supplied attempt record under the store lock.

    Returns ``{"status": "created"|"unchanged"|"upgraded", "id": ..., "etag": ...}``.
    Upgrades an unmeasured attempt to measured ONLY when every prediction field
    (including ``predicted_at``) matches identically.  Raises ``ConflictError``
    on stale ``expected_sha256``, divergent unmeasured edits, or attempts to
    overwrite an already-measured record.
    """

    candidate = validate_attempt(attempt)
    stem = candidate["id"]

    new_etag = attempt_sha256(candidate)
    with _locked_store_fd(store, create=True) as store_fd:
        assert store_fd is not None
        attempts = _load_attempts_from_fd(store_fd, store)
        existing = next((item for item in attempts if item["id"] == stem), None)
        cur_etag = attempt_sha256(existing) if existing is not None else ""

        if expected_sha256 is not None and expected_sha256 != cur_etag:
            raise ConflictError(
                f"precondition failed for {stem}: expected etag {expected_sha256 or '(absent)'}, found {cur_etag or '(absent)'}"
            )

        if existing is None:
            if not allow_create:
                raise ConflictError(f"attempt {stem} does not exist in {store}")
            if max_attempts is not None and len(attempts) >= max_attempts:
                raise SimError(f"store quota exceeded: {len(attempts)} >= max {max_attempts} attempts")
            _write_in_fd(store_fd, store, candidate)
            return {"status": "created", "id": stem, "etag": new_etag}

        if cur_etag == new_etag:
            return {"status": "unchanged", "id": stem, "etag": cur_etag}

        if (
            existing["measured"] is None
            and candidate["measured"] is not None
            and _prediction_identity(existing) == _prediction_identity(candidate)
        ):
            _write_in_fd(store_fd, store, candidate)
            return {"status": "upgraded", "id": stem, "etag": new_etag}

        raise ConflictError(
            f"conflict for {stem}: existing record ({'measured' if existing['measured'] else 'unmeasured'}, {cur_etag[:12]}) "
            f"cannot be replaced by incoming record ({'measured' if candidate['measured'] else 'unmeasured'}, {new_etag[:12]})"
        )


def unmeasured(store: Path, attempt_id: str, *, verb: str = "measured again") -> dict[str, Any]:
    """The attempt, or a refusal when it is missing or already measured."""

    return _find_unmeasured(load_attempts(store), store, attempt_id, verb=verb)


def _prediction(*, problem: str, what: str, files: Sequence[str], predicted: Sequence[str]) -> dict[str, Any]:
    if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
        raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    if not predicted:
        raise SimError("name at least one case the change is expected to fix")
    return {
        "problem": short_text(problem, what="--problem"),
        "what": short_text(what, what="--what"),
        "files": sorted({repository_path(path) for path in files}),
        "predicted": sorted({case_name(item, what="--predict") for item in predicted}),
        "predicted_at": utc(),
    }


def predict(store: Path, *, problem: str, what: str, files: Sequence[str], predicted: Sequence[str]) -> dict[str, Any]:
    """Write down a change and what it is expected to fix, as a new attempt file."""

    # Validate before creating the store directory so malformed input creates nothing.
    fields = _prediction(problem=problem, what=what, files=files, predicted=predicted)
    with _locked_store_fd(store, create=True) as store_fd:
        assert store_fd is not None
        _load_attempts_from_fd(store_fd, store)
        # Stamp predicted_at inside the lock immediately before writing so lock waits cannot backdate predictions.
        fields["predicted_at"] = utc()
        # No counter: two branches that each add an attempt add two files.
        attempt = {"schema": SCHEMA, "id": f"{fields['predicted_at'][:10]}-{uuid.uuid4().hex[:8]}", **fields,
                   "measured": None, "decided": None}
        try:
            os.lstat(f"{attempt['id']}.json", dir_fd=store_fd)
            exists = True
        except FileNotFoundError:
            exists = False
        if exists:
            raise SimError(f"an attempt {attempt['id']} already exists and is not overwritten; run the command again")
        _write_in_fd(store_fd, store, attempt)
    return attempt


def amend(store: Path, attempt_id: str, *, problem: str | None = None, what: str | None = None,
          files: Sequence[str] | None = None, predicted: Sequence[str] | None = None) -> dict[str, Any]:
    """Correct a prediction that has not been measured.  Its time becomes now: it is a new prediction."""

    if problem is None and what is None and files is None and predicted is None:
        raise SimError("nothing to amend: give --problem, --what, --file or --predict")
    with _locked_store_fd(store, create=False) as store_fd:
        if store_fd is None:
            raise SimError(f"no attempt {attempt_id} in {store}")
        attempt = _find_unmeasured(_load_attempts_from_fd(store_fd, store), store, attempt_id, verb="amended")
        attempt.update(_prediction(
            problem=attempt["problem"] if problem is None else problem,
            what=attempt["what"] if what is None else what,
            files=attempt["files"] if files is None else files,
            predicted=attempt["predicted"] if predicted is None else predicted,
        ))
        _write_in_fd(store_fd, store, attempt)
    return attempt


def withdraw(store: Path, attempt_id: str) -> None:
    """Remove a prediction that has not been measured."""

    with _locked_store_fd(store, create=False) as store_fd:
        if store_fd is None:
            raise SimError(f"no attempt {attempt_id} in {store}")
        _find_unmeasured(_load_attempts_from_fd(store_fd, store), store, attempt_id, verb="withdrawn")
        name = f"{attempt_id}.json"
        st = os.lstat(name, dir_fd=store_fd)
        if stat.S_ISLNK(st.st_mode):
            raise SimError(f"{name} in {store} is a symbolic link; move it out of the store")
        os.unlink(name, dir_fd=store_fd)


# -- measuring an attempt ----------------------------------------------------


def default_regressed(before: Mapping[str, str], after: Mapping[str, str]) -> list[str]:
    """What regressed by this library's own rule, for an evaluator that supplies none.

    A pass that is no longer a pass, a fail that became a skip (it did not get
    better, it stopped being measured), a skip that became a fail.
    """

    return sorted(name for name, was in before.items()
                  if (was == PASS and after[name] != PASS) or (was, after[name]) in ((FAIL, SKIP), (SKIP, FAIL)))


def score(predicted: Sequence[str], reading: Mapping[str, Any]) -> dict[str, Any]:
    """What the two runs say about one prediction.

    Fixed, already passing, missed and improved-without-being-predicted come
    from the two status maps alone: a case improved when it did not pass in
    the baseline and passes now.  Only ``regressed`` can come from an
    evaluator's own rule.
    """

    before, after = reading["before"], reading["after"]
    shares = reading.get("detail") or {"before": {}, "after": {}}
    improved = {name for name, now in after.items() if now == PASS and before.get(name) != PASS}

    def moved(name: str) -> dict[str, str]:
        return {"id": name, **{key: " ".join(filter(None, (statuses.get(name, "not asked"), shares[side].get(name, ""))))
                               for key, side, statuses in (("was", "before", before), ("now", "after", after))}}

    out: dict[str, Any] = {
        "counts": {status: sum(1 for value in after.values() if value == status) for status in STATUSES},
        "before_counts": {status: sum(1 for value in before.values() if value == status) for status in STATUSES},
        "fixed": [moved(name) for name in predicted if name in improved],
        "already_passing": [name for name in predicted if after.get(name) == PASS and name not in improved],
        "missed": [moved(name) for name in predicted if after.get(name) != PASS],
        "regressed": [moved(name) for name in reading["regressed"]],
        "also_improved": [moved(name) for name in sorted(improved - set(predicted))],
    }
    if reading.get("metrics"):
        out["metrics"] = {k: {"before": v["before"], "after": v["after"]} for k, v in sorted(reading["metrics"].items())}
    return out


def measure(store: Path, attempt_id: str, *, reading: Mapping[str, Any], kept: bool, note: str = "") -> dict[str, Any]:
    """Fill in an attempt's ``measured`` from a reading of two results files, and ``decided`` from the author.

    ``reading`` comes from ``readers.read_eval_json`` or ``readers.read_junit``,
    which refuse two runs that cannot be compared.
    """

    note_clean = short_text(note, what="--note") if note else ""
    with _locked_store_fd(store, create=False) as store_fd:
        if store_fd is None:
            raise SimError(f"no attempt {attempt_id} in {store}")
        attempt = _find_unmeasured(_load_attempts_from_fd(store_fd, store), store, attempt_id)
        now = utc()
        decided = {"kept": bool(kept), "at": now, "note": note_clean}
        attempt["measured"] = {
            "at": now,
            "setting": reading["setting"],
            "results_sha256": reading["results_sha256"],
            "baseline_sha256": reading["baseline_sha256"],
            "results_time": reading["results_time"],
            "results_time_from": reading["results_time_from"],
            # Two clocks, both editable: evidence of order, not proof.
            "prediction_written_after_results": reading["results_time"] < attempt["predicted_at"],
            **score(attempt["predicted"], reading),
        }
        attempt["decided"] = decided
        validate_attempt(attempt)
        _write_in_fd(store_fd, store, attempt)
    return attempt


# -- the readable view --------------------------------------------------------


def _short(value: Any) -> str:
    text = str(value or "")
    return (text[:12] if re.fullmatch(r"[0-9a-f]{40,64}", text) else text) or "-"


def _name(name: str) -> str:
    """A case name as the view prints it: in quotes when it holds a space or anything else outside the identifier alphabet."""

    return name if NAME_RE.fullmatch(name) else json.dumps(name, ensure_ascii=False)


def _moves(rows: Sequence[Any]) -> str:
    return ", ".join(_name(row) if isinstance(row, str) else f"{_name(row['id'])} ({row['was']} -> {row['now']})" for row in rows)


def _comparable(setting: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of a setting that make two attempts' numbers comparable, by the name the view prints."""

    return {"benchmark": setting["benchmark"], **setting["instrument"], **setting["labels"]}


def view(store: Path, *, problem: str = "") -> str:
    """The whole log as text, built by reading every attempt file."""

    attempts = load_attempts(store)
    measured = [attempt for attempt in attempts if attempt["measured"]]
    newest: dict[str, Mapping[str, Any]] = {}
    for attempt in sorted(measured, key=lambda attempt: (attempt["measured"]["at"], attempt["id"])):
        newest[attempt["measured"]["setting"]["evaluator"]] = attempt["measured"]["setting"]
    problems: dict[str, list[dict[str, Any]]] = {}
    for attempt in attempts:
        if not problem or attempt["problem"] == problem:
            problems.setdefault(attempt["problem"], []).append(attempt)
    lines = [
        "# Experiment log",
        f"{len(attempts)} attempt(s) on {len({attempt['problem'] for attempt in attempts})} problem(s); {len(measured)} measured.",
        "measured = computed from the results against the baseline. decided = what the author did with the change,",
        "as the author stated it. A kept change is not thereby a change that worked. Prediction times are recorded, not enforced.",
    ]
    for evaluator, setting in sorted(newest.items()):
        lines.append(f"newest {evaluator} setting: " + ", ".join(f"{key} {_short(value)}" for key, value in _comparable(setting).items()))
    if not problems:
        lines.append("(no attempts)")
    for name, group in sorted(problems.items()):
        lines += ["", f"## {name}"]
        for attempt in group:
            lines.append(f"- {attempt['id']}: {attempt['what']}")
            if attempt["files"]:
                lines.append(f"    files: {', '.join(attempt['files'])}")
            lines.append(f"    predicted to fix ({len(attempt['predicted'])}): {_moves(attempt['predicted'])}")
            result = attempt["measured"]
            if result is None:
                lines.append(f"    NOT MEASURED (prediction written {attempt['predicted_at']})")
                continue
            lines.append(
                f"    measured: {len(result['fixed'])} of {len(attempt['predicted'])} predicted fixed, {len(result['missed'])} missed, "
                f"{len(result['already_passing'])} already passing, {len(result['regressed'])} regressed, "
                f"{len(result['also_improved'])} improved without being predicted"
            )
            for label in ("fixed", "missed", "already_passing", "regressed", "also_improved"):
                if result[label]:
                    lines.append(f"      {label.replace('_', ' ')}: {_moves(result[label])}")
            if result.get("metrics"):
                metric_parts = []
                for mkey, pair in sorted(result["metrics"].items()):
                    bval, aval = pair["before"], pair["after"]
                    pct = None
                    if bval > 0:
                        try:
                            raw_pct = ((aval - bval) / bval) * 100.0
                            if math.isfinite(raw_pct):
                                pct = raw_pct
                        except OverflowError:
                            pct = None
                    if pct is not None:
                        pct_txt = f"{pct:+.1f}%".replace(".0%", "%")
                        metric_parts.append(f"{mkey} {bval:g} -> {aval:g} ({pct_txt})")
                    else:
                        metric_parts.append(f"{mkey} {bval:g} -> {aval:g}")
                lines.append("      metrics: " + ", ".join(metric_parts))
            doubts = [text for text, applies in (("nothing predicted was fixed", not result["fixed"]),
                                                 (f"{len(result['regressed'])} regressed", result["regressed"])) if applies]
            decided = attempt["decided"]
            lines.append("    decided: " + ("KEPT by the author" + (f", although {' and '.join(doubts)}" if doubts else "")
                                            if decided["kept"] else "DROPPED by the author")
                         + (f" -- {decided['note']}" if decided["note"] else ""))
            setting, counts = result["setting"], result["counts"]
            stated = setting["stated_by_author"]
            lines.append(
                f"    setting: {setting['evaluator']}, "
                + ", ".join(f"{key} {_short(value)}" + (" (stated)" if key in stated else "") for key, value in _comparable(setting).items())
                + f", revision {_short(setting['revision'])}" + (" (stated)" if "revision" in stated else "")
                + (f" against {_short(setting['baseline_revision'])}" + (" (stated)" if "baseline_revision" in stated else "")
                   if setting["baseline_revision"] else "")
                + f"; compared by {setting['comparison_rule']}; now {counts[PASS]} pass, {counts[FAIL]} fail, {counts[SKIP]} skip"
            )
            mine, reference = _comparable(setting), _comparable(newest[setting["evaluator"]])
            other = [f"{key} {_short(mine.get(key))} (newest {_short(reference.get(key))})"
                     for key in dict.fromkeys([*mine, *reference]) if mine.get(key) != reference.get(key)]
            if other:
                lines.append(f"    DIFFERENT SETTING from the newest attempt: {'; '.join(other)}")
            if setting["uncommitted_edits"]:
                lines.append(f"    UNCOMMITTED EDITS in the tree behind the {' and the '.join(setting['uncommitted_edits'])} run: "
                             "its revision does not name what was measured")
            times = f"results {result['results_time']} (from the {result['results_time_from']}), prediction {attempt['predicted_at']}"
            if result["prediction_written_after_results"]:
                lines.append(f"    PREDICTION WRITTEN AFTER THE RESULTS: {times}; read it as a description, not a prediction")
            else:
                lines.append(f"    {times} (clock times, not proof)")
    return "\n".join(lines) + "\n"
