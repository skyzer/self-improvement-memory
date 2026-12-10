"""Isolated runner for the Wise Memory composite GitHub Action.

Invoked via ``python3 -I -B "$GITHUB_ACTION_PATH/scripts/run_action.py"`` so that
``PYTHONPATH`` and the PR workspace working directory are never placed on
``sys.path``.  All Action inputs arrive through ``INPUT_*`` environment
variables rather than shell interpolation.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import secrets
import sys
from pathlib import Path

_MIN_PYTHON = (3, 11)
_SUMMARY_ERROR_LIMIT = 8192


def _parse_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw == "":
        return default
    if raw in ("true", "1", "yes"):
        return True
    if raw in ("false", "0", "no"):
        return False
    raise ValueError(f"{name} must be true or false (got {raw!r})")


def _escape_summary_error(text: str) -> str:
    clipped = text.strip()[:_SUMMARY_ERROR_LIMIT]
    runs = [len(m.group(0)) for m in re.finditer(r"`+", clipped)]
    fence = "`" * max(3, max(runs, default=0) + 1)
    return f"## Wise Memory Check — Error\n\n{fence}text\n{clipped or 'unknown error'}\n{fence}\n"


def _write_untrusted_stream(stream: io.TextIOBase, text: str) -> None:
    """Emit untrusted text safely; in GitHub Actions suspend workflow-command parsing around it."""

    if not text:
        return
    if os.environ.get("GITHUB_ACTIONS", "").lower() == "true":
        token = f"wisemem-stop-{secrets.token_hex(16)}"
        safe = text.replace(token, "[redacted-token]")
        suffix = "" if safe.endswith("\n") else "\n"
        stream.write(f"::stop-commands::{token}\n{safe}{suffix}::{token}::\n")
    else:
        stream.write(text)


def _append_summary(path_str: str, content: str) -> str | None:
    try:
        with open(path_str, "a", encoding="utf-8") as handle:
            handle.write(content)
            if not content.endswith("\n"):
                handle.write("\n")
    except OSError as exc:
        return str(exc)
    return None


def main() -> int:
    if sys.version_info < _MIN_PYTHON:
        found = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
        print(f"wisemem action: Python 3.11 or newer is required (found {found})", file=sys.stderr)
        return 2

    action_src = str(Path(__file__).resolve().parents[1] / "src")
    sys.path.insert(0, action_src)

    from sim_memory import cli  # noqa: E402 - isolated import from trusted action tree

    write_summary = True
    try:
        write_summary = _parse_bool("INPUT_WRITE_SUMMARY", default=True)
        store = os.environ.get("INPUT_STORE", "").strip() or "sim-log"
        attempt = os.environ.get("INPUT_ATTEMPT", "").strip()
        if not attempt:
            raise ValueError("input 'attempt' is required")
        results = os.environ.get("INPUT_RESULTS", "").strip()
        baseline = os.environ.get("INPUT_BASELINE", "").strip()
        fmt = os.environ.get("INPUT_FORMAT", "").strip()
        benchmark = os.environ.get("INPUT_BENCHMARK", "").strip()
        revision = os.environ.get("INPUT_REVISION", "").strip()
        baseline_revision = os.environ.get("INPUT_BASELINE_REVISION", "").strip()
        flags = [
            ("--fail-on-regression", _parse_bool("INPUT_FAIL_ON_REGRESSION", False)),
            ("--fail-on-missed", _parse_bool("INPUT_FAIL_ON_MISSED", False)),
            ("--fail-on-late-prediction", _parse_bool("INPUT_FAIL_ON_LATE_PREDICTION", False)),
            ("--fail-on-unmeasured", _parse_bool("INPUT_FAIL_ON_UNMEASURED", False)),
            ("--fail-on-kept-without-fix", _parse_bool("INPUT_FAIL_ON_KEPT_WITHOUT_FIX", False)),
        ]
    except ValueError as exc:
        msg = f"wisemem action: {exc}\n"
        sys.stderr.write(msg)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if write_summary and summary_path:
            err = _append_summary(summary_path, _escape_summary_error(msg))
            if err:
                sys.stderr.write(f"wisemem action: failed to write GITHUB_STEP_SUMMARY: {err}\n")
        return 2

    # Use --opt=value and `-- <attempt>` so values starting with `-` cannot smuggle options.
    argv: list[str] = [f"--store={store}", "check", "--output=markdown"]
    if results:
        argv.append(f"--results={results}")
    if baseline:
        argv.append(f"--baseline={baseline}")
    if fmt:
        argv.append(f"--format={fmt}")
    if benchmark:
        argv.append(f"--benchmark={benchmark}")
    if revision:
        argv.append(f"--revision={revision}")
    if baseline_revision:
        argv.append(f"--baseline-revision={baseline_revision}")
    for flag, enabled in flags:
        if enabled:
            argv.append(flag)
    argv.extend(["--", attempt])

    out_buf, err_buf = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
        try:
            rc = cli.main(argv, prog="wisemem")
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
            rc = 2 if code != 0 else 0

    stdout_text = out_buf.getvalue()
    stderr_text = err_buf.getvalue()
    _write_untrusted_stream(sys.stdout, stdout_text)
    _write_untrusted_stream(sys.stderr, stderr_text)

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if write_summary and summary_path:
        body = stdout_text if rc in (0, 1) and stdout_text.strip() else _escape_summary_error(stderr_text or stdout_text)
        summary_err = _append_summary(summary_path, body)
        if summary_err:
            sys.stderr.write(f"wisemem action: failed to write GITHUB_STEP_SUMMARY: {summary_err}\n")
            return rc if rc != 0 else 2

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
