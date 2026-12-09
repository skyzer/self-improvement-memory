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

**Text matching a short list of private-looking patterns is refused.**  Only
case names, statuses, hashes and the author's own short text are written, and
each is checked against the patterns in ``_PRIVATE``.  It is a pattern check,
not a guarantee.

This code writes only inside its store directory, and reads only the store
and the two results files it is given.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "sim.attempt.v1"
PASS, FAIL, SKIP = STATUSES = ("pass", "fail", "skip")
_MOVE = {"id": str, "was": str, "now": str}
#: The exact keys and value types of an attempt file.  A tuple is a choice, ``[x]`` a list of x, ``{str: x}`` any keys.
_ATTEMPT = {
    "schema": str, "id": str, "problem": str, "what": str, "files": [str], "predicted": [str], "predicted_at": str,
    "measured": (None, {
        "at": str, "results_sha256": str, "baseline_sha256": str, "results_time": str, "results_time_from": str,
        "prediction_written_after_results": bool, "counts": {PASS: int, FAIL: int, SKIP: int},
        "fixed": [_MOVE], "missed": [_MOVE], "regressed": [_MOVE], "also_improved": [_MOVE], "already_passing": [str],
        "setting": {"evaluator": str, "benchmark": str, "instrument": {str: str}, "labels": {str: str}, "revision": str,
                    "baseline_revision": str, "uncommitted_edits": [str], "comparison_rule": str, "stated_by_author": [str]},
    }),
    "decided": (None, {"kept": bool, "at": str, "note": str}),
}
DEFAULT_RULE = "sim-default"

ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[0-9a-f]{8}$")
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.:/@#\[\]()=,+-]{0,299}$")
PROBLEM_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_PRIVATE = (
    ("a path on someone's machine", re.compile(r"(?:^|[\s'\"(\[=:])(?:~|/(?:Users|home|var|tmp|private|etc|root|opt))/|(?<![A-Za-z0-9])[A-Za-z]:[\\/]")),
    ("an email address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("a phone number", re.compile(r"(?<!\w)\+\d(?:[ ().-]*\d){6,14}(?!\w)")),
    ("a call id", re.compile(r"\b(?:call|CA|RE|SM)[_-]?[0-9a-fA-F]{16,}\b")),
    ("a key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[po]_[A-Za-z0-9]{20,}|glpat-[A-Za-z0-9_-]{16,}|xai-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})")),
)


class SimError(ValueError):
    """The log refuses this; the message says why."""


def _not_private(text: str, *, what: str) -> str:
    for label, pattern in _PRIVATE:
        if pattern.search(text):
            raise SimError(f"{what} looks like it contains {label}; text matching that pattern is refused")
    return text


def public_text(value: Any, *, what: str, limit: int = 600) -> str:
    """The author's free text with its white space collapsed, or a refusal when it matches a private pattern."""

    text = " ".join(value.split()) if isinstance(value, str) else ""
    if not text or len(text) > limit:
        raise SimError(f"{what} must be text of 1 to {limit} characters")
    return _not_private(text, what=what)


def public_name(value: Any, *, what: str) -> str:
    """An id or a key exactly as given, or a refusal: an evaluator, a benchmark, a revision, a rule, a label key."""

    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        raise SimError(f"{what} {repr(value)[:80]} is not a plain identifier "
                       "(letters, digits and _ . : / @ # [ ] ( ) = , + - with no spaces, starting with a letter, a digit or _)")
    return _not_private(value, what=what)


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
    return _not_private(value, what=what)


def repository_path(value: Any) -> str:
    text = public_text(value, what="--file", limit=260)  # as written, so C:\Users\... is seen before any rewrite
    parts = Path(text.replace("\\", "/")).parts
    if text.startswith(("/", "\\", "~")) or ".." in parts or re.match(r"[A-Za-z]:", text):
        raise SimError(f"--file {text!r} must be a path inside the repository")
    return "/".join(part for part in parts if part != ".")


def utc(moment: float | None = None) -> str:
    stamp = datetime.now(timezone.utc) if moment is None else datetime.fromtimestamp(moment, timezone.utc)
    return stamp.strftime(TIME_FORMAT)


# -- the store: one file per attempt -----------------------------------------


def _write(store: Path, attempt: Mapping[str, Any]) -> None:
    if not store.parent.is_dir():
        raise SimError(f"{store.parent} is not a directory; the log creates its store directory and nothing above it")
    store.mkdir(exist_ok=True)
    path = store / f"{attempt['id']}.json"
    partial = path.with_name(f".{path.name}.tmp")
    partial.write_text(json.dumps(attempt, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(partial, path)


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
        return isinstance(value, dict) and set(value) == set(shape) and all(_fits(value[key], part) for key, part in shape.items())
    return type(value) is shape


def load_attempts(store: Path) -> list[dict[str, Any]]:
    """Every attempt in the store, oldest prediction first.  A missing store is an empty one.

    Anything else in the directory is an error that names the file: a file the
    view skipped would be an attempt nobody can see, and one with a field of
    the wrong type would fail later without saying which file it was.
    """

    attempts = []
    for path in sorted(store.iterdir()) if store.is_dir() else ():
        try:
            attempt = json.loads(path.read_text(encoding="utf-8")) if path.suffix == ".json" and ID_RE.fullmatch(path.stem) else None
        except (OSError, ValueError):
            attempt = None
        if (not _fits(attempt, _ATTEMPT) or attempt["schema"] != SCHEMA or attempt["id"] != path.stem
                or (attempt["measured"] is None) != (attempt["decided"] is None)):
            raise SimError(f"{path.name} in {store} is not a {SCHEMA} attempt file named after its id; move it out of the store")
        attempts.append(attempt)
    return sorted(attempts, key=lambda attempt: (attempt["predicted_at"], attempt["id"]))


def unmeasured(store: Path, attempt_id: str, *, verb: str = "measured again") -> dict[str, Any]:
    """The attempt, or a refusal when it is missing or already measured."""

    found = [attempt for attempt in load_attempts(store) if attempt["id"] == attempt_id]
    if not found:
        raise SimError(f"no attempt {attempt_id} in {store}")
    if found[0]["measured"] is not None:
        raise SimError(f"{attempt_id} is already measured and cannot be {verb}; a second run of a change is a new attempt")
    return found[0]


def _prediction(*, problem: str, what: str, files: Sequence[str], predicted: Sequence[str]) -> dict[str, Any]:
    if not isinstance(problem, str) or not PROBLEM_RE.fullmatch(problem):
        raise SimError("--problem is a short slug such as flaky-retry-on-timeout (a-z, 0-9, hyphens)")
    if not predicted:
        raise SimError("name at least one case the change is expected to fix")
    return {
        "problem": public_text(problem, what="--problem"),
        "what": public_text(what, what="--what"),
        "files": sorted({repository_path(path) for path in files}),
        "predicted": sorted({case_name(item, what="--predict") for item in predicted}),
        "predicted_at": utc(),
    }


def predict(store: Path, *, problem: str, what: str, files: Sequence[str], predicted: Sequence[str]) -> dict[str, Any]:
    """Write down a change and what it is expected to fix, as a new attempt file."""

    load_attempts(store)
    fields = _prediction(problem=problem, what=what, files=files, predicted=predicted)
    # No counter: two branches that each add an attempt add two files.
    attempt = {"schema": SCHEMA, "id": f"{fields['predicted_at'][:10]}-{uuid.uuid4().hex[:8]}", **fields,
               "measured": None, "decided": None}
    if (store / f"{attempt['id']}.json").exists():
        raise SimError(f"an attempt {attempt['id']} already exists and is not overwritten; run the command again")
    _write(store, attempt)
    return attempt


def amend(store: Path, attempt_id: str, *, problem: str | None = None, what: str | None = None,
          files: Sequence[str] | None = None, predicted: Sequence[str] | None = None) -> dict[str, Any]:
    """Correct a prediction that has not been measured.  Its time becomes now: it is a new prediction."""

    attempt = unmeasured(store, attempt_id, verb="amended")
    if problem is None and what is None and files is None and predicted is None:
        raise SimError("nothing to amend: give --problem, --what, --file or --predict")
    attempt.update(_prediction(
        problem=attempt["problem"] if problem is None else problem,
        what=attempt["what"] if what is None else what,
        files=attempt["files"] if files is None else files,
        predicted=attempt["predicted"] if predicted is None else predicted,
    ))
    _write(store, attempt)
    return attempt


def withdraw(store: Path, attempt_id: str) -> None:
    """Remove a prediction that has not been measured."""

    unmeasured(store, attempt_id, verb="withdrawn")
    (store / f"{attempt_id}.json").unlink()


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

    return {
        "counts": {status: sum(1 for value in after.values() if value == status) for status in STATUSES},
        "fixed": [moved(name) for name in predicted if name in improved],
        "already_passing": [name for name in predicted if after.get(name) == PASS and name not in improved],
        "missed": [moved(name) for name in predicted if after.get(name) != PASS],
        "regressed": [moved(name) for name in reading["regressed"]],
        "also_improved": [moved(name) for name in sorted(improved - set(predicted))],
    }


def measure(store: Path, attempt_id: str, *, reading: Mapping[str, Any], kept: bool, note: str = "") -> dict[str, Any]:
    """Fill in an attempt's ``measured`` from a reading of two results files, and ``decided`` from the author.

    ``reading`` comes from ``readers.read_eval_json`` or ``readers.read_junit``,
    which refuse two runs that cannot be compared.
    """

    attempt = unmeasured(store, attempt_id)
    now = utc()
    decided = {"kept": bool(kept), "at": now, "note": public_text(note, what="--note") if note else ""}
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
    _write(store, attempt)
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
