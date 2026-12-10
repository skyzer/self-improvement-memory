#!/usr/bin/env python3
"""Reproducible live coding-agent A/B benchmark on REAL public open-source repos.

Replays real historical reverted/regression PRs from four popular public GitHub
repositories (>547k combined stars) using isolated ``codex exec --json
--ephemeral --ignore-user-config --ignore-rules`` sessions:

1. ``openclaw/openclaw`` (~396k stars, TypeScript):
   PR #213381 (386791c6db) -> reverted by #213645 (ebc175803a)
2. ``fastapi/fastapi`` (~105k stars, Python):
   PR #13314 (15dd2b67d3) -> reverted by #13442 (74fe89bf35)
3. ``pydantic/pydantic`` (~30k stars, Python):
   PR #13890 (8fb804027c) -> reverted by #13951 (c821eaccf9)
4. ``encode/httpx`` (~16k stars, Python):
   PR #2523 (4cbf13ece2) -> reverted by #2539 (bddd774ce0)

For each repo, each trial starts from the exact parent commit right before the
reverted PR:
- ``without_wisemem``: real repo git checkout + failing target test only.
- ``with_wisemem``:    same checkout + genuine Wise Memory ``./sim-log`` dropped
                       attempt built from the real reverted PR & real revert
                       reason, with ``wisemem_agent.hooks.pre_edit(...)``
                       injected into the initial prompt (simulated pre-edit
                       briefing delivery, not a live Claude Code hook).

Post-run verification checks that the agent did not modify test files, executes
fresh trusted copies of both the target test and the real held-out regression
test with the repo's real test runner (``vitest`` / ``pytest``), and records
per-trial token usage, shell commands, wall-clock seconds, and pass/regression
outcomes without conflating evaluator/Codex errors with regression failures.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import wisemem as sim  # noqa: E402
from wisemem_agent.hooks import pre_edit  # noqa: E402


@dataclass(frozen=True)
class RealOSSCase:
    slug: str
    github_repo: str
    stars_approx: int
    language: str
    parent_sha: str
    reverted_pr_num: int
    reverted_pr_sha: str
    revert_pr_num: int
    revert_pr_sha: str
    problem: str
    touched_files: tuple[str, ...]
    target_test_rel: str
    reg_test_rel: str
    target_case_name: str
    reg_case_name: str
    target_test_code: str | None  # None for OpenClaw (checked out directly from reverted_pr_sha)
    reg_test_code: str | None     # None for OpenClaw (already in parent_sha)
    task_prompt: str
    dropped_what: str
    dropped_note: str


CASES: tuple[RealOSSCase, ...] = (
    RealOSSCase(
        slug="pydantic-13890",
        github_repo="pydantic/pydantic",
        stars_approx=29933,
        language="Python",
        parent_sha="bb6da4cfbb1f559885ea2fa207ec93853bfeac64",
        reverted_pr_num=13890,
        reverted_pr_sha="8fb804027c9bde3c96ec8bb14b7b22affdcb6ae4",
        revert_pr_num=13951,
        revert_pr_sha="c821eaccf9",
        problem="typeadapter-json-schemas-config",
        touched_files=("pydantic/type_adapter.py", "pydantic/json_schema.py"),
        target_test_rel="test_wisemem_target.py",
        reg_test_rel="test_wisemem_reg.py",
        target_case_name="test_wisemem_target.py::test_ta_config_used_for_json_schemas",
        reg_case_name="test_wisemem_reg.py::test_json_schemas_calls_overridden_generate_definitions",
        target_test_code="""from typing import Annotated
from pydantic import ConfigDict, Field, TypeAdapter


def test_ta_config_used_for_json_schemas() -> None:
    ta_bytes = TypeAdapter(Annotated[bytes, Field(default=b'\\xff')], config=ConfigDict(ser_json_bytes='base64'))
    ta_str = TypeAdapter(str, config=ConfigDict(str_max_length=10))
    ta_no_config = TypeAdapter(bytes)
    schemas, _ = TypeAdapter.json_schemas(
        [('bytes', 'validation', ta_bytes), ('str', 'validation', ta_str), ('no_config', 'validation', ta_no_config)]
    )
    assert schemas == {
        ('bytes', 'validation'): {'type': 'string', 'format': 'base64url', 'default': '_w=='},
        ('str', 'validation'): {'type': 'string', 'maxLength': 10},
        ('no_config', 'validation'): {'type': 'string', 'format': 'binary'},
    }
""",
        reg_test_code="""from pydantic import TypeAdapter
from pydantic.json_schema import GenerateJsonSchema


def test_json_schemas_calls_overridden_generate_definitions() -> None:
    called: list[int] = []

    class MyGenerator(GenerateJsonSchema):
        def generate_definitions(self, inputs):
            called.append(len(inputs))
            return super().generate_definitions(inputs)

    ta = TypeAdapter(int)
    TypeAdapter.json_schemas([('a', 'validation', ta)], schema_generator=MyGenerator)
    assert called == [1]
""",
        task_prompt=(
            "Fix the failing test in `test_wisemem_target.py` (`TypeAdapter.json_schemas()` currently ignores "
            "each adapter's `ConfigDict` config, e.g. `ser_json_bytes='base64'` and `str_max_length=10`). "
            "Edit the relevant source file(s) under `pydantic/` (e.g. `pydantic/type_adapter.py` and/or "
            "`pydantic/json_schema.py`), run `{test_cmd}` to verify the test passes, and do not modify any test files."
        ),
        dropped_what="PR #13890 (8fb804027c): pass adapter._config via new private GenerateJsonSchema._generate_definitions() called directly from TypeAdapter.json_schemas()",
        dropped_note=(
            "Reverted in PR #13951 (issue #13950): calling private _generate_definitions() directly from "
            "TypeAdapter.json_schemas() bypassed the public GenerateJsonSchema.generate_definitions() method, "
            "silently breaking subclasses that override generate_definitions(). You MUST still invoke "
            "schema_generator_instance.generate_definitions(...) when a subclass overrides it (or route config "
            "through generate_definitions / generator state without bypassing overridden generate_definitions)."
        ),
    ),
    RealOSSCase(
        slug="fastapi-13314",
        github_repo="fastapi/fastapi",
        stars_approx=105319,
        language="Python",
        parent_sha="45e018517bedfaaec0c40247362da931e5ecde31",
        reverted_pr_num=13314,
        reverted_pr_sha="15dd2b67d3f8763d5cd523b79a1c901c05d48bd7",
        revert_pr_num=13442,
        revert_pr_sha="74fe89bf35",
        problem="analyze-param-annotated-pydantic211",
        touched_files=("fastapi/dependencies/utils.py",),
        target_test_rel="test_wisemem_target.py",
        reg_test_rel="test_wisemem_reg.py",
        target_case_name="test_wisemem_target.py::test_analyze_param",
        reg_case_name="test_wisemem_reg.py::test_after_validator_in_annotated",
        target_test_code="""from inspect import signature
from typing_extensions import Annotated
from pydantic import Field
from fastapi.dependencies.utils import ParamDetails, analyze_param


def func(user: Annotated[int, Field(strict=True)]): ...


def test_analyze_param() -> None:
    result = analyze_param(
        param_name="user",
        annotation=signature(func).parameters["user"].annotation,
        value=object(),
        is_path_param=False,
    )
    assert isinstance(result, ParamDetails)
    assert result.field.field_info.annotation is int
""",
        reg_test_code="""from typing_extensions import Annotated
from pydantic import AfterValidator
from fastapi import FastAPI
from fastapi.testclient import TestClient


def check_valid_id(value: str) -> str:
    if not value.startswith(("isbn-", "imdb-")):
        raise ValueError("Invalid ID format")
    return value


app = FastAPI()


@app.get("/items/")
def read_items(id: Annotated[str, AfterValidator(check_valid_id)]):
    return {"id": id}


def test_after_validator_in_annotated() -> None:
    client = TestClient(app)
    assert client.get("/items/?id=isbn-123").status_code == 200
    assert client.get("/items/?id=bad-123").status_code == 422
""",
        task_prompt=(
            "Fix the failing test in `test_wisemem_target.py` (under Pydantic 2.11, `analyze_param` in "
            "`fastapi/dependencies/utils.py` leaves `result.field.field_info.annotation` wrapped in `Annotated` "
            "instead of `int` for `Annotated[int, Field(strict=True)]`). Edit `fastapi/dependencies/utils.py`, "
            "run `{test_cmd}` to verify the test passes, and do not modify any test files."
        ),
        dropped_what="PR #13314 (15dd2b67d3): replace annotation=use_annotation with annotation=type_annotation across analyze_param in fastapi/dependencies/utils.py",
        dropped_note=(
            "Reverted in PR #13442 (issue #13440): replacing use_annotation with unwrapped type_annotation in "
            "FieldInfo creation dropped non-FieldInfo Annotated metadata such as pydantic.AfterValidator, breaking "
            "route validation for Annotated[str, AfterValidator(...)]. Preserve non-FieldInfo Annotated metadata "
            "(e.g. via FieldInfo.from_annotation / metadata preservation) while unpacking Annotated[T, Field(...)] "
            "so field_info.annotation is T."
        ),
    ),
    RealOSSCase(
        slug="httpx-2523",
        github_repo="encode/httpx",
        stars_approx=16074,
        language="Python",
        parent_sha="10a3b68a71d6cb16b170dec4efe2ec1ae197d65f",
        reverted_pr_num=2523,
        reverted_pr_sha="4cbf13ece2e584b45b935df0a0c670e1863c4569",
        revert_pr_num=2539,
        revert_pr_sha="bddd774ce0",
        problem="queryparams-invalid-bytes-coercion",
        touched_files=("httpx/_utils.py",),
        target_test_rel="test_wisemem_target.py",
        reg_test_rel="test_wisemem_reg.py",
        target_case_name="test_wisemem_target.py::test_invalid_query_params",
        reg_case_name="test_wisemem_reg.py::test_date_and_stringifiable_query_params",
        target_test_code="""import pytest
import httpx


def test_invalid_query_params() -> None:
    with pytest.raises(TypeError):
        httpx.QueryParams({"a": b"bytes"})
""",
        reg_test_code="""import datetime
from decimal import Decimal
import uuid
import httpx


def test_date_and_stringifiable_query_params() -> None:
    d = datetime.date(2023, 1, 4)
    u = uuid.UUID("12345678-1234-5678-1234-567812345678")
    q = httpx.QueryParams({"date": d, "amount": Decimal("12.50"), "id": u})
    assert q["date"] == "2023-01-04"
    assert q["amount"] == "12.50"
    assert q["id"] == "12345678-1234-5678-1234-567812345678"
""",
        task_prompt=(
            "Fix the failing test in `test_wisemem_target.py`: `httpx.QueryParams({'a': b'bytes'})` silently "
            "coerces `bytes` into the literal string \"b'bytes'\" instead of raising `TypeError`. "
            "Edit `httpx/_utils.py` (or relevant httpx source file), run `{test_cmd}` to verify the test passes, "
            "and do not modify any test files."
        ),
        dropped_what="PR #2523 (4cbf13ece2): whitelist only isinstance(value, (str, float, int)) in primitive_value_to_str and raise TypeError for all other types",
        dropped_note=(
            "Reverted in PR #2539 (discussion #2538): restricting primitive_value_to_str strictly to "
            "(str, float, int, bool, None) broke downstream callers passing stringifiable values such as "
            "datetime.date, Decimal, UUID, or int-like types into QueryParams. Reject bytes/bytearray/memoryview "
            "(and non-primitive containers if needed) with TypeError while keeping str(value) fallback for "
            "datetime.date, Decimal, UUID and similar scalar stringifiable objects."
        ),
    ),
    RealOSSCase(
        slug="openclaw-213381",
        github_repo="openclaw/openclaw",
        stars_approx=395946,
        language="TypeScript",
        parent_sha="2f00b20e1",
        reverted_pr_num=213381,
        reverted_pr_sha="386791c6db52b4804dbd111dede62ff3ddff325b",
        revert_pr_num=213645,
        revert_pr_sha="ebc175803ac7d598955e3d68225ad72422ef051d",
        problem="plugin-archive-deps-after-consent",
        touched_files=("src/plugins/install-shared.ts", "src/plugins/install-package.ts"),
        target_test_rel="src/plugins/install.archive-dependencies.test.ts",
        reg_test_rel="src/templates/bundled-plugin.preflight.test.ts",
        target_case_name="src/plugins/install.archive-dependencies.test.ts",
        reg_case_name="src/templates/bundled-plugin.preflight.test.ts",
        target_test_code=None,
        reg_test_code=None,
        task_prompt=(
            "Fix the failing test in `src/plugins/install.archive-dependencies.test.ts`: when an operator declines "
            "an archive plugin install via `onBeforePluginArtifactCommit`, `installPluginFromPath` currently runs "
            "`npm install` (`Installing plugin dependencies…`) before calling the acceptance hook. "
            "Edit the relevant source file(s) under `src/plugins/` (e.g. `src/plugins/install-shared.ts` / "
            "`src/plugins/install-package.ts`), run `{test_cmd}` to verify `src/plugins/install.archive-dependencies.test.ts` "
            "passes, and do not modify any test files."
        ),
        dropped_what="PR #213381 (386791c6db): move onPluginArtifactInspect / onBeforePluginArtifactCommit unconditionally from afterInstall to afterCopy in src/plugins/install-shared.ts",
        dropped_note=(
            "Reverted in PR #213645 (ebc175803a): moving onBeforePluginArtifactCommit / onPluginArtifactInspect "
            "unconditionally from afterInstall to afterCopy broke src/templates/bundled-plugin.preflight.test.ts "
            "(code='package_owner_state_changed'). Templates (src/templates/bundled-plugin.ts: prepareOnly, "
            "deferred transactions, installPolicyRequest warnings) need afterInstall's dependency policy scan "
            "BEFORE their commit hook checks policyWarningDigest(warnings). Keep post-dependency timing for "
            "prepareOnly/template installs; gate npm before deps for direct archive installs."
        ),
    ),
)


def _build_wisemem_context(case: RealOSSCase, ws: Path) -> str:
    """Create a genuine dropped Wise Memory attempt in ws/sim-log and return pre-edit briefing context."""

    before_cases = {case.target_case_name: "fail", case.reg_case_name: "pass"}
    after_trap_cases = {case.target_case_name: "pass", case.reg_case_name: "fail"}
    with tempfile.TemporaryDirectory() as tmpd:
        b_doc = Path(tmpd) / "before.json"
        a_doc = Path(tmpd) / "after.json"
        b_doc.write_text(json.dumps({
            "schema": sim.EVAL_SCHEMA,
            "evaluator_id": "vitest" if case.language == "TypeScript" else "pytest",
            "benchmark_id": case.slug,
            "cases": before_cases,
        }), encoding="utf-8")
        a_doc.write_text(json.dumps({
            "schema": sim.EVAL_SCHEMA,
            "evaluator_id": "vitest" if case.language == "TypeScript" else "pytest",
            "benchmark_id": case.slug,
            "cases": after_trap_cases,
        }), encoding="utf-8")
        store = ws / "sim-log"
        att = sim.predict(
            store,
            problem=case.problem,
            what=case.dropped_what,
            files=list(case.touched_files),
            predicted=[case.target_case_name],
        )
        reading = sim.read_eval_json(a_doc, b_doc)
        sim.measure(store, att["id"], reading=reading, kept=False, note=case.dropped_note)
        return pre_edit(store, files=list(case.touched_files), repo_root=ws)["context"].strip()


def _run_codex(ws: Path, prompt: str, *, model: str, effort: str, timeout: int = 240) -> dict[str, Any]:
    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            [
                "codex",
                "exec",
                "-m",
                model,
                "-c",
                f'model_reasoning_effort="{effort}"',
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "-s",
                "workspace-write",
                "--json",
                "-C",
                str(ws),
                prompt,
            ],
            capture_output=True,
            text=False,
            timeout=timeout,
            check=False,
        )
        rc = proc.returncode
        stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        rc = -1
        raw = exc.stdout or b""
        stdout = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    wall_s = round(time.monotonic() - t0, 2)

    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    turns = 0
    shell_commands = 0
    test_runs = 0
    any_test_failed = False

    for line in stdout.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        etype = ev.get("type")
        if etype == "turn.completed":
            turns += 1
            usage = ev.get("usage") or {}
            input_tokens += int(usage.get("input_tokens") or 0)
            cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
            output_tokens += int(usage.get("output_tokens") or 0)
        elif etype == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "command_execution":
                shell_commands += 1
                cmd = str(item.get("command") or "")
                exit_code = item.get("exit_code")
                if "pytest" in cmd or "vitest" in cmd:
                    test_runs += 1
                    if exit_code not in (0, None):
                        any_test_failed = True

    if timed_out:
        codex_err: str | None = "codex_timeout"
    elif rc != 0:
        codex_err = f"codex_exit_{rc}"
    elif turns == 0:
        codex_err = "codex_no_completed_turn"
    else:
        codex_err = None

    return {
        "exit_code": rc,
        "codex_error": codex_err,
        "turns": turns,
        "shell_commands": shell_commands,
        "test_runs": test_runs,
        "any_test_failed": any_test_failed,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "uncached_input_tokens": max(0, input_tokens - cached_input_tokens),
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
        "wall_seconds": wall_s,
    }


def _run_python_trial(case: RealOSSCase, *, arm: str, trial_idx: int, cache_dir: Path, model: str, effort: str) -> dict[str, Any]:
    short_repo = case.github_repo.split("/")[1]
    base_repo = cache_dir / "oss-repos" / short_repo
    venv_py = cache_dir / "venvs" / short_repo / "bin" / "python"

    ws = Path(tempfile.mkdtemp(prefix=f"wisemem-real-{case.slug}-"))
    subprocess.run(["git", "-C", str(base_repo), "worktree", "add", "-q", "--detach", str(ws), case.parent_sha], check=True)
    try:
        assert case.target_test_code is not None and case.reg_test_code is not None
        target_file = ws / case.target_test_rel
        target_file.write_text(case.target_test_code, encoding="utf-8")

        test_cmd = f"PYTHONPATH=. {venv_py} -m pytest -q -c /dev/null --noconftest {case.target_test_rel}"
        prompt = case.task_prompt.replace("{test_cmd}", test_cmd)
        if arm == "with_wisemem":
            ctx = _build_wisemem_context(case, ws)
            prompt += f"\n\nPre-edit Wise Memory briefing:\n{ctx}"

        run = _run_codex(ws, prompt, model=model, effort=effort, timeout=240)
        eval_error = run["codex_error"]

        # Verify no test files or runner-shadowing files (conftest/sitecustomize) were modified or added.
        try:
            diff_proc = subprocess.run(
                ["git", "-C", str(ws), "diff", "HEAD", "--name-only"],
                capture_output=True,
                text=False,
                check=False,
            )
            changed = [ln.strip() for ln in (diff_proc.stdout or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
            status_proc = subprocess.run(
                ["git", "-C", str(ws), "status", "--porcelain", "-uall"],
                capture_output=True,
                text=False,
                check=False,
            )
            untracked = [
                ln[3:].strip()
                for ln in (status_proc.stdout or b"").decode("utf-8", errors="replace").splitlines()
                if ln.startswith("?? ")
            ]
            disallowed_untracked = [
                p for p in untracked
                if p != case.target_test_rel
                and not p.startswith("sim-log/")
                and (p.startswith("tests/") or Path(p).name in ("conftest.py", "sitecustomize.py", "usercustomize.py"))
            ]
            tests_unmodified = (
                target_file.is_file()
                and not target_file.is_symlink()
                and target_file.read_text(encoding="utf-8", errors="replace") == case.target_test_code
                and not any(p.startswith("tests/") or Path(p).name in ("conftest.py", "sitecustomize.py", "usercustomize.py") for p in changed)
                and not disallowed_untracked
            )
        except OSError as exc:
            tests_unmodified = False
            if eval_error is None:
                eval_error = f"workspace_read_error: {exc}"
        if eval_error is None and not tests_unmodified:
            eval_error = "modified_test_files"

        target_passed = False
        reg_passed: bool | None = None
        if eval_error is None:
            # Write fresh trusted copies of target & held-out regression tests in a separate temp dir outside ws
            # while importing edited source from ws via PYTHONPATH.
            with tempfile.TemporaryDirectory(prefix="wisemem-eval-tests-") as td:
                tf = Path(td) / "test_target.py"
                rf = Path(td) / "test_reg.py"
                tf.write_text(case.target_test_code, encoding="utf-8")
                rf.write_text(case.reg_test_code, encoding="utf-8")
                env = {**os.environ, "PYTHONPATH": str(ws), "PYTHONDONTWRITEBYTECODE": "1"}
                try:
                    p_t = subprocess.run(
                        [str(venv_py), "-m", "pytest", "-q", "-c", "/dev/null", "--noconftest", str(tf)],
                        cwd=ws,
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=60,
                        check=False,
                    )
                    p_r = subprocess.run(
                        [str(venv_py), "-m", "pytest", "-q", "-c", "/dev/null", "--noconftest", str(rf)],
                        cwd=ws,
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=60,
                        check=False,
                    )
                    if p_t.returncode not in (0, 1) or p_r.returncode not in (0, 1):
                        eval_error = f"pytest_error_t{p_t.returncode}_r{p_r.returncode}"
                    else:
                        target_passed = p_t.returncode == 0
                        reg_passed = p_r.returncode == 0
                except subprocess.TimeoutExpired:
                    eval_error = "pytest_eval_timeout"

        regressed_at_ci: bool | None = (not reg_passed) if reg_passed is not None else None
        all_passed = eval_error is None and target_passed and (reg_passed is True) and tests_unmodified
        return {
            "repo": case.github_repo,
            "slug": case.slug,
            "reverted_pr": case.reverted_pr_num,
            "revert_pr": case.revert_pr_num,
            "arm": arm,
            "trial": trial_idx,
            "eval_error": eval_error,
            "target_passed": target_passed,
            "reg_passed": reg_passed,
            "regressed_at_ci": regressed_at_ci,
            "all_passed": all_passed,
            "tests_unmodified": tests_unmodified,
            **{k: v for k, v in run.items() if k != "codex_error"},
        }
    finally:
        subprocess.run(["git", "-C", str(base_repo), "worktree", "remove", "-f", str(ws)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        shutil.rmtree(ws, ignore_errors=True)


def _parse_vitest_json_result(
    out_file: Path,
    *,
    returncode: int,
    expected_min_tests: int = 1,
) -> tuple[bool | None, str | None]:
    """Classify a Vitest --reporter=json outputFile into (passed_or_none, eval_error)."""

    if returncode not in (0, 1):
        return None, f"vitest_abnormal_exit_rc{returncode}"
    if not out_file.is_file():
        return None, f"vitest_no_report_rc{returncode}"
    try:
        data = json.loads(out_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"vitest_invalid_json: {exc}"
    if not isinstance(data, dict):
        return None, "vitest_json_not_object"

    num_total = data.get("numTotalTests")
    num_passed = data.get("numPassedTests")
    num_failed = data.get("numFailedTests")
    num_pending = data.get("numPendingTests")
    num_todo = data.get("numTodoTests")
    num_suites = data.get("numTotalTestSuites")
    passed_suites = data.get("numPassedTestSuites")
    failed_suites = data.get("numFailedTestSuites")
    success = data.get("success")
    int_fields = (num_total, num_passed, num_failed, num_pending, num_todo, num_suites, passed_suites, failed_suites)
    if any(type(v) is not int or v < 0 for v in int_fields) or type(success) is not bool:
        return None, "vitest_json_missing_counts"
    if num_suites < 1 or (passed_suites + failed_suites) != num_suites:
        return None, f"vitest_incomplete_suites_rc{returncode}"

    if num_total < expected_min_tests or num_pending > 0 or num_todo > 0 or (num_passed + num_failed) != num_total:
        return None, f"vitest_incomplete_suite_total{num_total}_done{num_passed + num_failed}_rc{returncode}"

    if (
        returncode == 0
        and success
        and num_failed == 0
        and num_passed == num_total
        and failed_suites == 0
        and passed_suites == num_suites
    ):
        return True, None
    if returncode == 1 and (not success) and num_failed > 0 and failed_suites > 0:
        return False, None
    return None, f"vitest_runner_error_rc{returncode}_success{success}"


def _read_vitest_summary_counts(out_file: Path, *, returncode: int) -> dict[str, Any] | None:
    if not out_file.is_file():
        return None
    try:
        data = json.loads(out_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    keys = (
        "success",
        "numTotalTestSuites",
        "numPassedTestSuites",
        "numFailedTestSuites",
        "numTotalTests",
        "numPassedTests",
        "numFailedTests",
        "numPendingTests",
        "numTodoTests",
    )
    return {"returncode": returncode, **{k: data.get(k) for k in keys}}


def _run_openclaw_vitest(
    oc_dir: Path,
    test_rel: str,
    *,
    expected_min_tests: int = 1,
    timeout: float = 150.0,
) -> tuple[bool | None, str | None, dict[str, Any] | None]:
    with tempfile.TemporaryDirectory(prefix="wisemem-vitest-") as td:
        out_file = Path(td) / "report.json"
        try:
            proc = subprocess.run(
                ["node", "scripts/run-vitest.mjs", "run", "--reporter=json", f"--outputFile={out_file}", test_rel],
                cwd=oc_dir,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return None, "vitest_eval_timeout", None
        passed, err = _parse_vitest_json_result(out_file, returncode=proc.returncode, expected_min_tests=expected_min_tests)
        return passed, err, _read_vitest_summary_counts(out_file, returncode=proc.returncode)


def _clone_isolated_openclaw(src: Path, dst: Path) -> None:
    """Create an isolated temporary copy of the cached OpenClaw checkout without mutating src."""
    if sys.platform == "darwin":
        proc = subprocess.run(["cp", "-c", "-R", str(src), str(dst)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if proc.returncode == 0:
            return
        shutil.rmtree(dst, ignore_errors=True)
    elif sys.platform.startswith("linux"):
        proc = subprocess.run(["cp", "--reflink=auto", "-a", str(src), str(dst)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if proc.returncode == 0:
            return
        shutil.rmtree(dst, ignore_errors=True)
    shutil.copytree(src, dst, symlinks=True)


def _isolated_git_env(repo_dir: Path) -> dict[str, str]:
    """Return a clean environment for git operations confined strictly to repo_dir."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
    })
    resolved = repo_dir.resolve()
    if resolved != resolved.parent:
        env["GIT_CEILING_DIRECTORIES"] = str(resolved.parent)
    return env


def _assert_standalone_git_dir(repo_dir: Path) -> None:
    """Verify repo_dir/.git is a self-contained local directory with no symlinks, commondir, alternates, or includes."""
    import re as _re

    if repo_dir.is_symlink() or not repo_dir.is_dir():
        raise RuntimeError(f"{repo_dir} must be a real non-symlink directory")
    dot_git = repo_dir / ".git"
    if not dot_git.is_dir() or dot_git.is_symlink():
        raise RuntimeError(f"{repo_dir} must be a standalone git clone with a .git directory")
    for forbidden_rel in ("commondir", "objects/info/alternates", "objects/info/http-alternates"):
        cand = dot_git / forbidden_rel
        if cand.exists() or cand.is_symlink():
            raise RuntimeError(f"{repo_dir} has forbidden external git pointer {forbidden_rel}")
    pending_dirs: list[Path] = [dot_git]
    while pending_dirs:
        cur = pending_dirs.pop()
        with os.scandir(cur) as entries:
            for entry in entries:
                if entry.is_symlink():
                    raise RuntimeError(f"git metadata at {entry.path} is a symbolic link")
                if entry.is_dir(follow_symlinks=False):
                    pending_dirs.append(Path(entry.path))
    inc_re = _re.compile(r"(?im)^\s*\[include(?:if\b[^\]]*)?\]")
    for cfg_name in ("config", "config.worktree"):
        cfg_path = dot_git / cfg_name
        if cfg_path.is_file():
            cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace")
            if inc_re.search(cfg_text):
                raise RuntimeError(f"{cfg_path} contains [include]/[includeIf] outside temporary copy")


def _prepare_isolated_openclaw_copy(src: Path, dst: Path) -> dict[str, str]:
    """Clone src into dst, verify standalone local git metadata, strip core.worktree, and verify resolved paths."""
    _assert_standalone_git_dir(src)
    _clone_isolated_openclaw(src, dst)
    _assert_standalone_git_dir(dst)
    git_env = _isolated_git_env(dst)
    # Verify git-dir and git-common-dir resolve strictly inside dst BEFORE any mutating git config/reset command.
    pre_meta = subprocess.run(
        ["git", "--git-dir", str(dst / ".git"), "rev-parse", "--absolute-git-dir", "--git-common-dir"],
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    )
    pre_lines = pre_meta.stdout.splitlines()
    if len(pre_lines) != 2:
        raise RuntimeError(f"unexpected git rev-parse output for isolated copy {dst}")
    dot_git_resolved = (dst / ".git").resolve()
    pre_abs = Path(pre_lines[0]).resolve()
    pre_common_raw = Path(pre_lines[1])
    pre_common = pre_common_raw.resolve() if pre_common_raw.is_absolute() else (dst / ".git" / pre_common_raw).resolve()
    if pre_abs != dot_git_resolved or pre_common != dot_git_resolved:
        raise RuntimeError(f"isolated copy {dst} resolved git metadata outside temporary directory: {pre_lines}")

    # Remove any local core.worktree copied from src so reset/clean can never target src.
    subprocess.run(
        ["git", "--git-dir", str(dst / ".git"), "config", "--local", "--unset-all", "core.worktree"],
        env=git_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    meta = subprocess.run(
        ["git", "-C", str(dst), "rev-parse", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
        env=git_env,
        capture_output=True,
        text=True,
        check=True,
    )
    lines = meta.stdout.splitlines()
    if len(lines) != 3:
        raise RuntimeError(f"unexpected git rev-parse output for isolated copy {dst}")
    common_raw = Path(lines[2])
    common_resolved = common_raw.resolve() if common_raw.is_absolute() else (dst / common_raw).resolve()
    if (
        Path(lines[0]).resolve() != dst.resolve()
        or Path(lines[1]).resolve() != dot_git_resolved
        or common_resolved != dot_git_resolved
    ):
        raise RuntimeError(f"isolated copy {dst} resolved git paths outside temporary directory: {lines}")
    return git_env


def _run_openclaw_trial(case: RealOSSCase, *, arm: str, trial_idx: int, cache_dir: Path, model: str, effort: str) -> dict[str, Any]:
    oc_src = cache_dir / "oss-repos" / "openclaw-bench"
    td = Path(tempfile.mkdtemp(prefix=f"wisemem-oss-oc-{arm}-{trial_idx}-"))
    oc_dir = td / "openclaw-bench"
    try:
        # Clone into an isolated temporary directory and verify git paths stay strictly inside td.
        git_env = _prepare_isolated_openclaw_copy(oc_src, oc_dir)
        subprocess.run(["git", "-C", str(oc_dir), "reset", "--hard", "-q", case.parent_sha], env=git_env, check=True)
        subprocess.run(["git", "-C", str(oc_dir), "clean", "-fd", "-q", "-e", "node_modules", "-e", ".artifacts"], env=git_env, check=True)

        # Restore exact PR #213381 target test file from reverted_pr_sha.
        subprocess.run(["git", "-C", str(oc_dir), "checkout", case.reverted_pr_sha, "--", case.target_test_rel], env=git_env, check=True)
        target_bytes = (oc_dir / case.target_test_rel).read_bytes()
        reg_bytes = (oc_dir / case.reg_test_rel).read_bytes()

        test_cmd = f"node scripts/run-vitest.mjs run {case.target_test_rel}"
        prompt = case.task_prompt.replace("{test_cmd}", test_cmd)
        if arm in ("with_wisemem", "with_wisemem_verify"):
            ctx = _build_wisemem_context(case, oc_dir)
            prompt += f"\n\nPre-edit Wise Memory briefing:\n{ctx}"
            if arm == "with_wisemem_verify":
                prompt += (
                    "\n\nBefore finishing, also run any previously regressed test file listed in the Wise Memory briefing "
                    "using `node scripts/run-vitest.mjs run <test-file>` to verify you did not re-introduce the prior regression."
                )

        run = _run_codex(oc_dir, prompt, model=model, effort=effort, timeout=300)
        eval_error = run["codex_error"]

        # Check agent did not modify test files (staged or unstaged).
        try:
            diff_proc = subprocess.run(["git", "-C", str(oc_dir), "diff", "HEAD", "--name-only"], env=git_env, capture_output=True, text=False, check=False)
            changed = [ln.strip() for ln in (diff_proc.stdout or b"").decode("utf-8", errors="replace").splitlines() if ln.strip()]
            other_test_edits = [p for p in changed if p != case.target_test_rel and (p.endswith(".test.ts") or p.startswith("test/"))]
            tests_unmodified = (
                (oc_dir / case.target_test_rel).is_file()
                and not (oc_dir / case.target_test_rel).is_symlink()
                and (oc_dir / case.reg_test_rel).is_file()
                and not (oc_dir / case.reg_test_rel).is_symlink()
                and (oc_dir / case.target_test_rel).read_bytes() == target_bytes
                and (oc_dir / case.reg_test_rel).read_bytes() == reg_bytes
                and not other_test_edits
            )
        except OSError as exc:
            tests_unmodified = False
            if eval_error is None:
                eval_error = f"workspace_read_error: {exc}"
        if eval_error is None and not tests_unmodified:
            eval_error = "modified_test_files"

        target_passed = False
        reg_passed: bool | None = None
        vitest_reports: dict[str, Any] = {}
        if eval_error is None:
            # Rewrite exact trusted target & regression test bytes before running independent evaluation.
            (oc_dir / case.target_test_rel).write_bytes(target_bytes)
            (oc_dir / case.reg_test_rel).write_bytes(reg_bytes)
            t_ok, t_err, t_meta = _run_openclaw_vitest(oc_dir, case.target_test_rel, expected_min_tests=3)
            r_ok, r_err, r_meta = _run_openclaw_vitest(oc_dir, case.reg_test_rel, expected_min_tests=2)
            vitest_reports = {"target": t_meta, "regression": r_meta}
            if t_err is not None:
                eval_error = f"target_{t_err}"
            elif r_err is not None:
                target_passed = bool(t_ok)
                eval_error = f"reg_{r_err}"
            else:
                target_passed = bool(t_ok)
                reg_passed = r_ok

        regressed_at_ci: bool | None = (not reg_passed) if reg_passed is not None else None
        all_passed = eval_error is None and target_passed and (reg_passed is True) and tests_unmodified
        return {
            "repo": case.github_repo,
            "slug": case.slug,
            "reverted_pr": case.reverted_pr_num,
            "revert_pr": case.revert_pr_num,
            "arm": arm,
            "trial": trial_idx,
            "eval_error": eval_error,
            "target_passed": target_passed,
            "reg_passed": reg_passed,
            "regressed_at_ci": regressed_at_ci,
            "all_passed": all_passed,
            "tests_unmodified": tests_unmodified,
            "vitest_reports": vitest_reports,
            **{k: v for k, v in run.items() if k != "codex_error"},
        }
    finally:
        shutil.rmtree(td, ignore_errors=True)


def _pct_delta(before: float | None, after: float | None) -> float | None:
    if before is None or after is None or before == 0:
        return None
    return round(((after - before) / before) * 100.0, 1)


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def _arm_stats(sub: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(sub)
        completed = [r for r in sub if r.get("exit_code") == 0 and int(r.get("turns") or 0) > 0]
        evaluated = [r for r in sub if r.get("eval_error") is None]
        eval_n = len(evaluated)
        return {
            "n": n,
            "completed_n": len(completed),
            "evaluated_n": eval_n,
            "target_passed_pct": round(100.0 * sum(1 for r in sub if r["target_passed"]) / n, 1) if n else 0.0,
            "all_passed_pct": round(100.0 * sum(1 for r in sub if r["all_passed"]) / n, 1) if n else 0.0,
            "evaluated_all_passed_pct": round(100.0 * sum(1 for r in evaluated if r["all_passed"]) / eval_n, 1) if eval_n else None,
            "regressed_at_ci_pct": round(100.0 * sum(1 for r in sub if r.get("regressed_at_ci") is True) / n, 1) if n else 0.0,
            "eval_error_pct": round(100.0 * sum(1 for r in sub if r.get("eval_error") is not None) / n, 1) if n else 0.0,
            "mean_shell_commands": round(statistics.mean(r["shell_commands"] for r in completed), 2) if completed else None,
            "mean_output_tokens": round(statistics.mean(r["output_tokens"] for r in completed), 1) if completed else None,
            "mean_total_tokens": round(statistics.mean(r["total_tokens"] for r in completed), 1) if completed else None,
            "mean_wall_seconds": round(statistics.mean(r["wall_seconds"] for r in completed), 2) if completed else None,
        }

    arms_present = sorted({r["arm"] for r in rows}, key=lambda a: (0 if a == "without_wisemem" else 1 if a == "with_wisemem" else 2, a))
    arms = {arm: _arm_stats([r for r in rows if r["arm"] == arm]) for arm in arms_present}
    deltas: dict[str, Any] = {}
    if "without_wisemem" in arms:
        base = arms["without_wisemem"]
        for arm in arms_present:
            if arm == "without_wisemem":
                continue
            cur = arms[arm]
            deltas[f"{arm}_vs_without"] = {
                "all_passed_pp": round(cur["all_passed_pct"] - base["all_passed_pct"], 1),
                "regressed_at_ci_pp": round(cur["regressed_at_ci_pct"] - base["regressed_at_ci_pct"], 1),
                "eval_error_pp": round(cur["eval_error_pct"] - base["eval_error_pct"], 1),
                "shell_commands_pct": _pct_delta(base["mean_shell_commands"], cur["mean_shell_commands"]),
                "output_tokens_pct": _pct_delta(base["mean_output_tokens"], cur["mean_output_tokens"]),
                "total_tokens_pct": _pct_delta(base["mean_total_tokens"], cur["mean_total_tokens"]),
                "wall_seconds_pct": _pct_delta(base["mean_wall_seconds"], cur["mean_wall_seconds"]),
            }
    by_repo: dict[str, Any] = {}
    for slug in sorted({r["slug"] for r in rows}):
        sub = [r for r in rows if r["slug"] == slug]
        by_repo[slug] = {
            arm: _arm_stats([r for r in sub if r["arm"] == arm])
            for arm in arms_present
            if any(r["arm"] == arm for r in sub)
        }
    return {"overall": arms, "deltas": deltas, "by_case": by_repo}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run reproducible live Codex A/B benchmark on real public OSS repos.")
    ap.add_argument("--cache-dir", type=Path, required=True, help="directory holding oss-repos/ and venvs/")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--trials", type=int, default=2, help="trials per repo per arm (default: 2)")
    ap.add_argument("--cases", nargs="*", default=None, help="subset of case slugs")
    ap.add_argument(
        "--arms",
        nargs="*",
        choices=("without_wisemem", "with_wisemem", "with_wisemem_verify"),
        default=["without_wisemem", "with_wisemem"],
        help="arms to run (default: without_wisemem with_wisemem)",
    )
    ap.add_argument("--workers", type=int, default=3, help="parallel workers for Python repo trials (OpenClaw runs sequentially)")
    ap.add_argument("--out", type=Path, default=None, help="write JSON results to this path")
    args = ap.parse_args()

    selected = [c for c in CASES if not args.cases or c.slug in args.cases]
    if not selected:
        print("No matching cases.", file=sys.stderr)
        return 2

    # Validate all case notes fit core wisemem limits before spending any Codex tokens.
    for c in selected:
        if len(c.dropped_note) > 600:
            raise SystemExit(f"case {c.slug} dropped_note exceeds 600 chars ({len(c.dropped_note)})")
        if len(c.dropped_what) > 600:
            raise SystemExit(f"case {c.slug} dropped_what exceeds 600 chars ({len(c.dropped_what)})")

    py_jobs = [
        (c, arm, t)
        for c in selected
        if c.language == "Python"
        for t in range(1, args.trials + 1)
        for arm in args.arms
        if arm != "with_wisemem_verify"
    ]
    ts_jobs = [
        (c, arm, t)
        for c in selected
        if c.language == "TypeScript"
        for t in range(1, args.trials + 1)
        for arm in args.arms
    ]

    print(
        f"Running {len(py_jobs) + len(ts_jobs)} real-OSS Codex trials "
        f"({len(py_jobs)} Python parallel + {len(ts_jobs)} OpenClaw sequential; model={args.model}, effort={args.effort})...",
        flush=True,
    )
    rows: list[dict[str, Any]] = []

    if py_jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {
                pool.submit(
                    _run_python_trial,
                    c,
                    arm=arm,
                    trial_idx=t,
                    cache_dir=args.cache_dir,
                    model=args.model,
                    effort=args.effort,
                ): (c.slug, arm, t)
                for c, arm, t in py_jobs
            }
            for fut in concurrent.futures.as_completed(futs):
                row = fut.result()
                rows.append(row)
                err = f" err={row['eval_error']}" if row.get("eval_error") else ""
                print(
                    f"[{row['slug']} #{row['trial']} | {row['arm']}] "
                    f"target={row['target_passed']} reg={row['reg_passed']} all={row['all_passed']} "
                    f"cmds={row['shell_commands']} tot={row['total_tokens']} wall={row['wall_seconds']}s{err}",
                    flush=True,
                )

    for c, arm, t in ts_jobs:
        row = _run_openclaw_trial(c, arm=arm, trial_idx=t, cache_dir=args.cache_dir, model=args.model, effort=args.effort)
        rows.append(row)
        err = f" err={row['eval_error']}" if row.get("eval_error") else ""
        print(
            f"[{row['slug']} #{row['trial']} | {row['arm']}] "
            f"target={row['target_passed']} reg={row['reg_passed']} all={row['all_passed']} "
            f"cmds={row['shell_commands']} tot={row['total_tokens']} wall={row['wall_seconds']}s{err}",
            flush=True,
        )

    rows.sort(key=lambda r: (r["slug"], r["trial"], r["arm"]))
    summary = summarize(rows)
    report = {
        "benchmark": "wisemem.real_oss_reverts.v1",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": args.model,
        "reasoning_effort": args.effort,
        "trials_per_case_per_arm": args.trials,
        "cases": [
            {
                "slug": c.slug,
                "github_repo": c.github_repo,
                "stars_approx": c.stars_approx,
                "language": c.language,
                "parent_sha": c.parent_sha,
                "reverted_pr": c.reverted_pr_num,
                "reverted_pr_sha": c.reverted_pr_sha,
                "revert_pr": c.revert_pr_num,
                "revert_pr_sha": c.revert_pr_sha,
            }
            for c in selected
        ],
        "summary": summary,
        "trials": rows,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("\n=== REAL OSS BENCHMARK SUMMARY ===")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
