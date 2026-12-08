#!/usr/bin/env python3
"""Tier 2: Live LLM Paired Continual Recursive Self-Improvement (CRSI) Benchmark.

Strict anti-circularity, OS-sandboxed isolation & genuine pre-commitment protocol:
  1. Disjoint preregistered `evolve` vs `held_out` task suites (`crsi_tasks.py`).
     Held-out inputs, labels, and scores are NEVER shown to proposer/selector/SIM.
  2. Candidate harnesses execute inside an OS sandbox:
       - macOS: `/usr/bin/sandbox-exec` deny-default Seatbelt profile blocking
         network, process fork/exec, all writes, and all host filesystem reads
         outside the Python runtime and candidate temp directory.
       - Linux: `bwrap` (bubblewrap) with `--unshare-net` and read-only mounts.
       - Fail-closed if no OS sandbox is available unless `--allow-unsandboxed`
         is explicitly passed.
       - Layered with `python3 -I`, sanitized env, POSIX `RLIMIT_CPU`/`RLIMIT_FSIZE`,
         and strict AST checks rejecting forbidden imports, dunder access, and
         reflective builtins.
  3. Genuine pre-commitment: every candidate's original predictions are sealed
     via `SIMStore.propose()` BEFORE isolated evaluation, and EVERY evaluated
     candidate (accepted and rejected) is ingested with baseline artifact evidence.
  4. ONE shared real LLM proposer+selector runs across ALL arms with matched
     budgets and identical source-evolved starting harness (`H_src`):
       - cold_start       : SEED_HARNESS, no memory
       - harness_transfer : H_src, no memory
       - problem_only     : H_src + Problem-Only Memory (root causes only)
       - narrative_memory : H_src + flat prose MEMORY.md-style notes
       - full_sim         : H_src + Full SIM (`render(mode="full")`)
  5. Exact two-sided Wilcoxon signed-rank test computed strictly on unrounded
     integer pass-count differences, with auditable run artifacts saved on disk.
"""

from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "evals"))

from crsi_tasks import (
    SEED_HARNESS_CODE,
    SOURCE_EVOLVE_CASES,
    SOURCE_HELDOUT_CASES,
    TARGET_EVOLVE_CASES,
    TARGET_HELDOUT_CASES,
    verify_case,
)
from sim_memory.core import EvalOutcome, SIMStore, namespace_case_id
from sim_memory.privacy import CASE_ID_RE, sanitize_prose_for_quarantine

ALLOWED_IMPORTS = frozenset({"json", "re", "math", "typing", "collections", "itertools", "functools", "string"})
FORBIDDEN_CALL_NAMES = frozenset({
    "eval",
    "exec",
    "compile",
    "__import__",
    "open",
    "getattr",
    "setattr",
    "delattr",
    "vars",
    "globals",
    "locals",
    "input",
    "breakpoint",
})


def _suite_sha256() -> str:
    payload = {
        "seed": SEED_HARNESS_CODE,
        "source_evolve": SOURCE_EVOLVE_CASES,
        "source_heldout": SOURCE_HELDOUT_CASES,
        "target_evolve": TARGET_EVOLVE_CASES,
        "target_heldout": TARGET_HELDOUT_CASES,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _check_safe_ast(code: str) -> str | None:
    """Reject candidate harnesses that import I/O/OS/network modules or access dunders/reflection."""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return f"syntax_error: {exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod not in ALLOWED_IMPORTS:
                    return f"forbidden_import:{root_mod}"
        elif isinstance(node, ast.ImportFrom):
            root_mod = (node.module or "").split(".")[0]
            if root_mod not in ALLOWED_IMPORTS:
                return f"forbidden_import:{root_mod}"
            for alias in node.names:
                if alias.name == "*" or alias.name.startswith("_") or alias.name in FORBIDDEN_CALL_NAMES:
                    return f"forbidden_import_symbol:{root_mod}.{alias.name}"
                if alias.asname and (alias.asname.startswith("_") or alias.asname in FORBIDDEN_CALL_NAMES):
                    return f"forbidden_import_alias:{alias.asname}"
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr.endswith("__"):
                return f"forbidden_private_attr:{node.attr}"
        elif isinstance(node, ast.Name):
            if node.id.startswith("__") or node.id.endswith("__"):
                return f"forbidden_dunder_name:{node.id}"
            if node.id in FORBIDDEN_CALL_NAMES:
                return f"forbidden_builtin:{node.id}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_CALL_NAMES:
                return f"forbidden_call:{node.func.id}"
    return None


def _escape_sb(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def _build_macos_seatbelt_profile(tdir_real: str) -> str:
    py_prefixes = sorted({
        os.path.realpath(sys.base_prefix),
        os.path.realpath(sys.base_exec_prefix),
        os.path.realpath(sys.prefix),
        os.path.dirname(os.path.realpath(sys.executable)),
    })
    exec_rules = "\n".join(f'  (subpath "{_escape_sb(p)}")' for p in py_prefixes)
    read_rules = "\n".join(f'  (subpath "{_escape_sb(p)}")' for p in py_prefixes)
    return f"""(version 1)
(deny default)
(import "bsd.sb")
(deny network*)
(deny process-fork)
(deny process-exec*)
(deny file-write*)
(deny file-read*
  (subpath "/private/etc")
  (subpath "/etc")
  (subpath "/Users")
  (subpath "/home")
  (subpath "/private/tmp")
  (subpath "/tmp")
)
(allow process-exec
{exec_rules}
)
(allow file-read*
  (subpath "{_escape_sb(tdir_real)}")
{read_rules}
  (subpath "/opt/homebrew/opt")
  (subpath "/opt/homebrew/Cellar")
)
"""


def _sandbox_command(tdir_real: str, py_cmd: list[str], *, allow_unsandboxed: bool) -> tuple[list[str], str]:
    """Wrap Python command in an OS sandbox; fail closed unless explicitly allowed."""
    system = platform.system()
    if system == "Darwin" and Path("/usr/bin/sandbox-exec").is_file():
        profile = _build_macos_seatbelt_profile(tdir_real)
        return ["/usr/bin/sandbox-exec", "-p", profile, *py_cmd], "macos_seatbelt"
    bwrap = shutil.which("bwrap")
    if system == "Linux" and bwrap:
        cmd = [
            bwrap,
            "--unshare-all",
            "--die-with-parent",
            "--ro-bind", "/usr", "/usr",
            "--ro-bind", "/lib", "/lib",
        ]
        if Path("/lib64").exists():
            cmd.extend(["--ro-bind", "/lib64", "/lib64"])
        cmd.extend([
            "--ro-bind", tdir_real, tdir_real,
            "--proc", "/proc",
            "--dev", "/dev",
            "--chdir", tdir_real,
            *py_cmd,
        ])
        return cmd, "linux_bwrap"
    if allow_unsandboxed:
        return py_cmd, "unsandboxed_explicit_override"
    raise RuntimeError(
        "No supported OS sandbox (/usr/bin/sandbox-exec on macOS or bwrap on Linux) available; "
        "refusing to execute LLM-generated code unsandboxed (pass --allow-unsandboxed to override)."
    )


def evaluate_harness_isolated(
    code: str,
    cases: list[dict[str, Any]],
    *,
    benchmark_id: str,
    allow_unsandboxed: bool = False,
) -> dict[str, Any]:
    """Run candidate harness inside an OS sandboxed subprocess against `cases`."""
    ast_err = _check_safe_ast(code)
    if ast_err:
        statuses = {c["id"]: "fail" for c in cases}
        return {
            "valid": False,
            "error": ast_err,
            "sandbox": "blocked_before_exec",
            "statuses": statuses,
            "passed": 0,
            "total": len(cases),
            "score": 0.0,
            "traces": [ast_err],
            "benchmark_id": benchmark_id,
        }

    runner_script = r'''
import json, resource, sys
_dumps = json.dumps
_loads = json.loads
try:
    resource.setrlimit(resource.RLIMIT_CPU, (2, 2))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
except Exception:
    pass
sys.path.insert(0, sys.argv[1])
import harness
cases = _loads(sys.stdin.read())
out = {}
for c in cases:
    fn = getattr(harness, c["fn"], None)
    if fn is None:
        out[c["id"]] = {"ok": False, "error": f"missing_fn:{c['fn']}"}
        continue
    try:
        res = fn(*c["args"])
        out[c["id"]] = {"ok": True, "result": res}
    except Exception as exc:
        out[c["id"]] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
sys.stdout.write(_dumps(out, ensure_ascii=False) + "\n")
'''
    with tempfile.TemporaryDirectory(prefix="sim-iso-") as td:
        tdir_real = os.path.realpath(td)
        h_path = Path(tdir_real) / "harness.py"
        h_path.write_text(code, encoding="utf-8")
        os.chmod(h_path, 0o444)
        payload = json.dumps([{"id": c["id"], "fn": c["fn"], "args": c["args"]} for c in cases])
        safe_env = {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"}
        py_real = os.path.realpath(sys.executable)
        cmd, sandbox_mode = _sandbox_command(
            tdir_real,
            [py_real, "-I", "-c", runner_script, tdir_real],
            allow_unsandboxed=allow_unsandboxed,
        )
        try:
            proc = subprocess.run(
                cmd,
                input=payload,
                capture_output=True,
                text=True,
                timeout=3.0,
                env=safe_env,
                cwd=tdir_real,
            )
        except subprocess.TimeoutExpired:
            statuses = {c["id"]: "fail" for c in cases}
            return {
                "valid": False,
                "error": "timeout",
                "sandbox": sandbox_mode,
                "statuses": statuses,
                "passed": 0,
                "total": len(cases),
                "score": 0.0,
                "traces": ["timeout"],
                "benchmark_id": benchmark_id,
            }

        if proc.returncode != 0 or not proc.stdout.strip():
            err = (proc.stderr or f"subprocess_error_rc_{proc.returncode}").strip()[:240]
            statuses = {c["id"]: "fail" for c in cases}
            return {
                "valid": False,
                "error": err,
                "sandbox": sandbox_mode,
                "statuses": statuses,
                "passed": 0,
                "total": len(cases),
                "score": 0.0,
                "traces": [err],
                "benchmark_id": benchmark_id,
            }

        try:
            raw_out = json.loads(proc.stdout)
        except ValueError:
            statuses = {c["id"]: "fail" for c in cases}
            return {
                "valid": False,
                "error": "bad_json_stdout",
                "sandbox": sandbox_mode,
                "statuses": statuses,
                "passed": 0,
                "total": len(cases),
                "score": 0.0,
                "traces": ["bad_json_stdout"],
                "benchmark_id": benchmark_id,
            }
        if not isinstance(raw_out, dict):
            statuses = {c["id"]: "fail" for c in cases}
            return {
                "valid": False,
                "error": "non_dict_json_stdout",
                "sandbox": sandbox_mode,
                "statuses": statuses,
                "passed": 0,
                "total": len(cases),
                "score": 0.0,
                "traces": ["non_dict_json_stdout"],
                "benchmark_id": benchmark_id,
            }

    statuses: dict[str, str] = {}
    traces: list[str] = []
    passed = 0
    for c in cases:
        cid = c["id"]
        entry = raw_out.get(cid)
        if not isinstance(entry, dict):
            entry = {"ok": False, "error": "missing_or_malformed_output"}
        if entry.get("ok") is True and verify_case(c, entry.get("result")):
            statuses[cid] = "pass"
            passed += 1
        else:
            statuses[cid] = "fail"
            if not entry.get("ok"):
                traces.append(f"{cid}: ERROR {entry.get('error')}")
            else:
                traces.append(f"{cid} ({c['fn']}): got={json.dumps(entry.get('result'))[:120]} expect={json.dumps(c['expect'])[:120]}")

    total = len(cases)
    return {
        "valid": True,
        "error": "",
        "sandbox": sandbox_mode,
        "statuses": statuses,
        "passed": passed,
        "total": total,
        "score": round(100.0 * passed / total, 2) if total else 0.0,
        "traces": traces,
        "benchmark_id": benchmark_id,
    }


class LLMClient:
    """Minimal stdlib OpenAI-compatible chat client tracking exact tokens & cost."""

    def __init__(self, *, model: str, api_key: str, base_url: str = "https://api.x.ai/v1") -> None:
        self.model = model
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.prompt_tokens = 0
        self.cached_tokens = 0
        self.completion_tokens = 0
        self.cost_usd_ticks = 0
        self.calls = 0

    def chat_json(self, system: str, user: str, *, temperature: float = 0.4, max_tokens: int = 2400) -> dict[str, Any]:
        body = {
            "model": self.model,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        req = urllib.request.Request(
            f"{self.base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "sim-eval/0.2",
            },
        )
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                usage = data.get("usage") or {}
                self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.cached_tokens += int((usage.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)
                self.completion_tokens += int(usage.get("completion_tokens") or 0)
                self.cost_usd_ticks += int(usage.get("cost_in_usd_ticks") or 0)
                self.calls += 1
                content = data["choices"][0]["message"]["content"]
                return _extract_json_dict(content)
            except Exception as exc:
                last_err = exc
                time.sleep(1.0 * (attempt + 1))
        raise RuntimeError(f"LLM call failed after retries: {last_err}")


def _extract_json_dict(text: str) -> dict[str, Any]:
    s = text.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S)
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(s[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("LLM response did not contain a valid JSON object")


def _sanitize_original_predictions(raw_pred: Any) -> list[str]:
    """Preserve candidate's original pre-eval predictions without inspecting eval outputs."""
    out: list[str] = []
    if isinstance(raw_pred, list):
        for item in raw_pred:
            tok = str(item).strip()
            if tok and CASE_ID_RE.match(tok) and tok not in out:
                out.append(tok)
    return out if out else ["unpredicted_by_proposer"]


def _sanitize_llm_prose(text: str, *, fallback: str, max_len: int) -> str:
    cleaned = sanitize_prose_for_quarantine(str(text or ""), max_len=max_len)
    cleaned = re.sub(r"/(?:Users|home|var|tmp|private|etc|root|opt)/", "<PATH>/", cleaned)
    cleaned = re.sub(r"[A-Za-z]:\\(?:Users|Windows|Temp)\\", "<WINPATH>/", cleaned)
    cleaned = cleaned.strip()
    return cleaned[:max_len] if cleaned else fallback


def _build_proposer_prompts(
    *,
    harness_code: str,
    eval_summary: dict[str, Any],
    evolve_cases: list[dict[str, Any]],
    ordinary_history: list[str],
    memory_block: str,
    benchmark_id: str,
    round_num: int,
    candidate_idx: int,
) -> tuple[str, str]:
    failing_ids = [cid for cid, st in eval_summary["statuses"].items() if st != "pass"]
    failing_inputs = [
        {"id": c["id"], "fn": c["fn"], "args": c["args"]}
        for c in evolve_cases
        if c["id"] in failing_ids
    ][:5]

    system = (
        "You are an automated agent-harness engineer improving `harness.py` (Python 3.11 stdlib only; "
        "allowed imports: json, re, math, typing, collections, itertools, functools, string; "
        "no dunder attribute access or dynamic reflection). "
        "Write GENERAL, clean, reusable logic — never hardcode specific input strings or task IDs. "
        "Return ONLY a JSON object with keys: "
        '`{"problem_name": str, "what": str, "predicted": [str, ...], "code": str}`.\n'
        "- `problem_name`: concise recurring harness root-cause hypothesis.\n"
        "- `what`: concise edit rationale explaining what changed and why.\n"
        "- `predicted`: list of failing evolve case IDs you predict this edit will fix.\n"
        "- `code`: complete updated `harness.py` defining `parse_action`, `chunk_transport`, and `check_completion_gate`.\n"
        "Preserve working safeguards and exact payload/command content; avoid regressions on already-passing cases."
    )
    if memory_block:
        system = system + "\n\n" + memory_block

    user_parts = [
        f"Benchmark: {benchmark_id} | Round: {round_num} | Candidate slot: {candidate_idx}",
        f"Current evolve score: {eval_summary['passed']}/{eval_summary['total']} ({eval_summary['score']}%)",
        f"Failing evolve case IDs: {failing_ids}",
        "Sample failing evolve inputs (max 5):\n" + json.dumps(failing_inputs, indent=1, ensure_ascii=False),
        "Recent failure traces:\n" + "\n".join(eval_summary["traces"][:8]),
    ]
    if ordinary_history:
        user_parts.append("Ordinary current-run history:\n" + "\n".join(ordinary_history[-4:]))
    user_parts.append("Current harness.py:\n```python\n" + harness_code + "\n```")
    return system, "\n\n".join(user_parts)


def run_rsi_stage(
    *,
    client: LLMClient,
    start_code: str,
    evolve_cases: list[dict[str, Any]],
    benchmark_id: str,
    model_label: str,
    rounds: int,
    candidates_per_round: int,
    memory_mode: str,
    sim_store: SIMStore | None,
    narrative_notes: list[str] | None,
    seed_temp_offset: float,
    allow_unsandboxed: bool = False,
    stage_artifacts_dir: Path | None = None,
) -> dict[str, Any]:
    """Run one matched-budget RSI stage with genuine pre-commitment BEFORE evaluation."""
    tok_p0, tok_c0 = client.prompt_tokens, client.completion_tokens
    current_code = start_code
    current_eval = evaluate_harness_isolated(
        current_code, evolve_cases, benchmark_id=benchmark_id, allow_unsandboxed=allow_unsandboxed
    )
    ordinary_history: list[str] = []
    round_scores: list[float] = [current_eval["score"]]
    total_regressions = 0
    accepted_attempts = 0
    rejected_attempts = 0
    quarantined_attempts = 0
    cand_art_dir = (stage_artifacts_dir / "candidates") if stage_artifacts_dir is not None else None
    if cand_art_dir is not None:
        cand_art_dir.mkdir(parents=True, exist_ok=True)

    for r in range(1, rounds + 1):
        if current_eval["passed"] == current_eval["total"]:
            round_scores.append(current_eval["score"])
            continue

        base_code_sha = hashlib.sha256(current_code.encode("utf-8")).hexdigest()
        base_ref = f"rev-{base_code_sha[:12]}"
        base_flat = {namespace_case_id(benchmark_id, cid): st for cid, st in current_eval["statuses"].items()}
        base_bytes = json.dumps(base_flat, sort_keys=True).encode("utf-8")
        base_artifact_sha = hashlib.sha256(base_bytes).hexdigest()
        if cand_art_dir is not None:
            (cand_art_dir / f"r{r}_baseline_eval.json").write_bytes(base_bytes)

        memory_block = ""
        if memory_mode == "full_sim" and sim_store is not None:
            memory_block = sim_store.render(mode="full")["text"]
        elif memory_mode == "problem_only" and sim_store is not None:
            memory_block = sim_store.render_problem_only()["text"]
        elif memory_mode == "narrative_memory" and narrative_notes:
            memory_block = "# Legacy MEMORY.md Notes\n" + "\n".join(f"- {n}" for n in narrative_notes)

        candidates: list[dict[str, Any]] = []
        for k in range(candidates_per_round):
            sys_p, usr_p = _build_proposer_prompts(
                harness_code=current_code,
                eval_summary=current_eval,
                evolve_cases=evolve_cases,
                ordinary_history=ordinary_history,
                memory_block=memory_block,
                benchmark_id=benchmark_id,
                round_num=r,
                candidate_idx=k + 1,
            )
            temp = min(0.85, 0.25 + seed_temp_offset + 0.15 * k)
            try:
                proposal = client.chat_json(sys_p, usr_p, temperature=temp, max_tokens=3200)
            except Exception as exc:
                ordinary_history.append(f"R{r}C{k+1}: LLM error ({exc})")
                continue

            cand_code = str(proposal.get("code") or "").strip()
            if not cand_code:
                continue

            cand_hash = hashlib.sha256(cand_code.encode("utf-8")).hexdigest()
            cand_ref = f"rev-{cand_hash[:12]}"
            pname = _sanitize_llm_prose(proposal.get("problem_name") or "", fallback=f"round {r} harness issue", max_len=200)
            what = _sanitize_llm_prose(proposal.get("what") or "", fallback="updated harness logic", max_len=600)
            original_pred = _sanitize_original_predictions(proposal.get("predicted"))

            # GENUINE PRE-COMMITMENT: seal envelope_sha256 BEFORE executing the evaluator!
            proposal_id: str | None = None
            if sim_store is not None:
                try:
                    env = sim_store.propose(
                        problem_name=pname,
                        what=what,
                        files=["harness.py"],
                        predicted=original_pred,
                        benchmark_id=benchmark_id,
                        evaluator_id="crsi_iso_eval.v2",
                        candidate_ref=cand_ref,
                        baseline_ref=base_ref,
                        patch_sha256=cand_hash,
                        round_num=r,
                        domain="agent_harness",
                        model=model_label,
                        provider="xai",
                        harness="voice_tool_harness",
                        sample=f"s{k+1}",
                    )
                    proposal_id = env["proposal_id"]
                except Exception as exc:
                    ordinary_history.append(f"R{r}C{k+1}: proposal rejected ({exc})")
                    continue

            # Save candidate code + pre-eval proposal seal across ALL arms for full auditability.
            cand_prefix = f"r{r}_c{k+1}"
            pre_eval_record = {
                "round": r,
                "sample": f"s{k+1}",
                "proposal_id": proposal_id,
                "problem_name": pname,
                "what": what,
                "predicted": original_pred,
                "candidate_ref": cand_ref,
                "baseline_ref": base_ref,
                "code_sha256": cand_hash,
            }
            if cand_art_dir is not None:
                (cand_art_dir / f"{cand_prefix}_candidate.py").write_text(cand_code, encoding="utf-8")
                (cand_art_dir / f"{cand_prefix}_pre_eval_proposal.json").write_text(
                    json.dumps(pre_eval_record, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                )

            # Now execute the candidate in the OS sandbox!
            cand_eval = evaluate_harness_isolated(
                cand_code, evolve_cases, benchmark_id=benchmark_id, allow_unsandboxed=allow_unsandboxed
            )
            regs = [
                cid for cid, st in current_eval["statuses"].items()
                if st == "pass" and cand_eval["statuses"].get(cid) != "pass"
            ]
            total_regressions += len(regs)
            c_flat = {namespace_case_id(benchmark_id, cid): st for cid, st in cand_eval["statuses"].items()}
            c_eval_bytes = json.dumps(
                {"statuses": c_flat, "valid": cand_eval["valid"], "error": cand_eval["error"]},
                sort_keys=True,
            ).encode("utf-8")
            c_art_sha = hashlib.sha256(c_eval_bytes).hexdigest()
            if cand_art_dir is not None:
                (cand_art_dir / f"{cand_prefix}_eval.json").write_bytes(c_eval_bytes)
            candidates.append({
                "proposal": proposal,
                "proposal_id": proposal_id,
                "problem_name": pname,
                "what": what,
                "code": cand_code,
                "cand_ref": cand_ref,
                "eval": cand_eval,
                "flat_statuses": c_flat,
                "artifact_sha256": c_art_sha,
                "regressions": regs,
                "sample": f"s{k+1}",
            })

        # Shared deterministic selector across ALL arms: require strict evolve pass-count gain.
        best: dict[str, Any] | None = None
        for cand in candidates:
            if not cand["eval"]["valid"]:
                continue
            if cand["eval"]["passed"] > current_eval["passed"]:
                if best is None or (
                    cand["eval"]["passed"], -len(cand["regressions"]), -len(cand["code"])
                ) > (
                    best["eval"]["passed"], -len(best["regressions"]), -len(best["code"])
                ):
                    best = cand

        # Ingest EVERY evaluated candidate (both accepted AND rejected/quarantined) into SIM!
        if sim_store is not None:
            for cand in candidates:
                pid = cand["proposal_id"]
                if pid is None:
                    continue
                is_accepted = cand is best
                c_eval = cand["eval"]
                flat = cand["flat_statuses"]
                art_sha = cand["artifact_sha256"]
                outcome = EvalOutcome(
                    evaluator_id="crsi_iso_eval.v2",
                    benchmark_id=benchmark_id,
                    benchmark_version="v2",
                    artifact_sha256=art_sha,
                    candidate_ref=cand["cand_ref"],
                    baseline_ref=base_ref,
                    baseline_artifact_sha256=base_artifact_sha,
                    case_statuses=flat,
                    passed=c_eval["passed"],
                    failed=c_eval["total"] - c_eval["passed"],
                    skipped=0,
                    total=c_eval["total"],
                    valid=bool(c_eval["valid"]),
                    comparable=True,
                    invalid_reasons=() if c_eval["valid"] else (c_eval["error"][:120] or "invalid_eval",),
                    regressions=tuple({"case": cid, "judge": "case", "was": "pass", "now": "fail"} for cid in cand["regressions"]),
                    model=model_label,
                    provider="xai",
                    domain="agent_harness",
                    harness="voice_tool_harness",
                )
                ing = sim_store.record_evaluated_outcome(proposal_id=pid, outcome=outcome, accepted=is_accepted)
                if ing["destination"] == "quarantine":
                    quarantined_attempts += 1
                elif is_accepted:
                    accepted_attempts += 1
                else:
                    rejected_attempts += 1
        else:
            for cand in candidates:
                if cand is best:
                    accepted_attempts += 1
                elif not cand["eval"]["valid"]:
                    quarantined_attempts += 1
                else:
                    rejected_attempts += 1

        if best is not None:
            current_code = best["code"]
            current_eval = best["eval"]
            ordinary_history.append(
                f"R{r}: ACCEPTED ({current_eval['passed']}/{current_eval['total']}, regs={len(best['regressions'])}) — {best['what'][:120]}"
            )
            if narrative_notes is not None:
                narrative_notes.append(f"{best['problem_name']}: {best['what'][:160]}")
        else:
            ordinary_history.append(f"R{r}: NO_CANDIDATE_ACCEPTED (score stayed {current_eval['passed']}/{current_eval['total']})")

        round_scores.append(current_eval["score"])

    return {
        "final_code": current_code,
        "final_code_sha256": hashlib.sha256(current_code.encode("utf-8")).hexdigest(),
        "evolve_passed": current_eval["passed"],
        "evolve_total": current_eval["total"],
        "evolve_score": current_eval["score"],
        "evolve_statuses": current_eval["statuses"],
        "round_evolve_scores": round_scores,
        "accepted_attempts": accepted_attempts,
        "rejected_attempts": rejected_attempts,
        "quarantined_attempts": quarantined_attempts,
        "candidate_regressions_observed": total_regressions,
        "prompt_tokens": client.prompt_tokens - tok_p0,
        "cached_tokens": client.cached_tokens,
        "completion_tokens": client.completion_tokens - tok_c0,
        "cost_usd_ticks": client.cost_usd_ticks,
        "llm_calls": client.calls,
    }


def exact_wilcoxon_signed_rank_p(diffs: list[int]) -> float | None:
    """Exact two-sided Wilcoxon signed-rank p-value over exact integer paired differences."""
    nz = [int(d) for d in diffs if int(d) != 0]
    n = len(nz)
    if n == 0:
        return 1.0
    if n > 20:
        return None
    # Integer ranks scaled by 2 (2 * avg_rank is always an exact integer — zero float tie drift!).
    abs_vals = sorted((abs(d), i) for i, d in enumerate(nz))
    ranks2 = [0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs_vals[j + 1][0] == abs_vals[i][0]:
            j += 1
        avg_rank2 = (i + 1) + (j + 1)
        for k in range(i, j + 1):
            ranks2[abs_vals[k][1]] = avg_rank2
        i = j + 1
    w_plus2 = sum(r for r, d in zip(ranks2, nz) if d > 0)
    total_rank2 = sum(ranks2)
    obs_dist2 = abs(2 * w_plus2 - total_rank2)
    extreme = 0
    total_masks = 1 << n
    for mask in range(total_masks):
        wp2 = sum(ranks2[b] for b in range(n) if (mask >> b) & 1)
        if abs(2 * wp2 - total_rank2) >= obs_dist2:
            extreme += 1
    return round(extreme / total_masks, 6)


def _copy_store_artifacts(src_dir: Path, dst_dir: Path) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for fname in ("ledger.json", "proposals.json", "quarantine.json", "directives.json"):
        fp = src_dir / fname
        if fp.is_file():
            shutil.copy2(fp, dst_dir / fname)


def run_paired_study(
    *,
    pairs: int,
    rounds: int,
    candidates: int,
    model: str,
    out_path: Path | None,
    artifacts_dir: Path | None = None,
    allow_unsandboxed: bool = False,
) -> dict[str, Any]:
    api_key = os.environ.get("XAI_API_KEY", "")
    if not api_key:
        raise RuntimeError("XAI_API_KEY is required to run live paired CRSI evaluation")

    total_calls = 0
    total_prompt_tokens = 0
    total_cached_tokens = 0
    total_completion_tokens = 0
    total_cost_ticks = 0

    seed_src_ev = evaluate_harness_isolated(
        SEED_HARNESS_CODE, SOURCE_HELDOUT_CASES, benchmark_id="src_execution_v1", allow_unsandboxed=allow_unsandboxed
    )
    seed_tgt_ev = evaluate_harness_isolated(
        SEED_HARNESS_CODE, TARGET_HELDOUT_CASES, benchmark_id="tgt_shift_v2", allow_unsandboxed=allow_unsandboxed
    )
    sandbox_mode = seed_src_ev["sandbox"]

    # Never delete caller-supplied directories (e.g. `--artifacts-dir .`).
    # Write each run into a fresh, uniquely named run subdirectory inside `artifacts_dir`.
    run_artifacts_dir: Path | None = None
    if artifacts_dir is not None:
        base_art = artifacts_dir.expanduser().resolve()
        base_art.mkdir(parents=True, exist_ok=True)
        run_tag = time.strftime("run_%Y%m%dT%H%M%SZ", time.gmtime()) + f"_{os.getpid()}"
        candidate_dir = base_art / run_tag
        suffix = 1
        while candidate_dir.exists():
            candidate_dir = base_art / f"{run_tag}_{suffix}"
            suffix += 1
        candidate_dir.mkdir(parents=True, exist_ok=False)
        run_artifacts_dir = candidate_dir

    pair_records: list[dict[str, Any]] = []
    for p_idx in range(pairs):
        with tempfile.TemporaryDirectory(prefix=f"sim-pair-{p_idx}-") as td:
            tdir = Path(td)
            src_store = SIMStore(tdir / "src_sim", public_safe=True)
            src_store.init(domain="agent_harness", benchmark="src_execution_v1", model=f"{model}-src", provider="xai")
            src_narrative: list[str] = []
            pair_art = (run_artifacts_dir / f"pair_{p_idx + 1}") if run_artifacts_dir is not None else None

            src_client = LLMClient(model=model, api_key=api_key)
            src_run = run_rsi_stage(
                client=src_client,
                start_code=SEED_HARNESS_CODE,
                evolve_cases=SOURCE_EVOLVE_CASES,
                benchmark_id="src_execution_v1",
                model_label=f"{model}-src",
                rounds=rounds,
                candidates_per_round=candidates,
                memory_mode="full_sim",
                sim_store=src_store,
                narrative_notes=src_narrative,
                seed_temp_offset=0.05 * (p_idx % 4),
                allow_unsandboxed=allow_unsandboxed,
                stage_artifacts_dir=(pair_art / "source_stage") if pair_art is not None else None,
            )
            total_calls += src_client.calls
            total_prompt_tokens += src_client.prompt_tokens
            total_cached_tokens += src_client.cached_tokens
            total_completion_tokens += src_client.completion_tokens
            total_cost_ticks += src_client.cost_usd_ticks

            h_src = src_run["final_code"]
            h_src_src_ev = evaluate_harness_isolated(
                h_src, SOURCE_HELDOUT_CASES, benchmark_id="src_execution_v1", allow_unsandboxed=allow_unsandboxed
            )
            h_src_tgt_ev = evaluate_harness_isolated(
                h_src, TARGET_HELDOUT_CASES, benchmark_id="tgt_shift_v2", allow_unsandboxed=allow_unsandboxed
            )
            src_audit = src_store.audit()

            if pair_art is not None:
                pair_art.mkdir(parents=True, exist_ok=True)
                (pair_art / "source_harness.py").write_text(h_src, encoding="utf-8")
                _copy_store_artifacts(src_store.store_dir, pair_art / "source_sim")

            print(
                f"[pair {p_idx+1}/{pairs}] source done: evolve={src_run['evolve_passed']}/{src_run['evolve_total']} "
                f"src_heldout={h_src_src_ev['passed']}/{h_src_src_ev['total']} "
                f"start_tgt={h_src_tgt_ev['passed']}/{h_src_tgt_ev['total']} "
                f"accepted={src_run['accepted_attempts']} rejected={src_run['rejected_attempts']} "
                f"problems={src_audit['problems_count']}",
                file=sys.stderr,
                flush=True,
            )

            def _run_arm(arm: str) -> tuple[str, dict[str, Any], LLMClient]:
                start_code = SEED_HARNESS_CODE if arm == "cold_start" else h_src
                arm_store: SIMStore | None = None
                arm_narr: list[str] | None = None
                if arm in ("full_sim", "problem_only"):
                    arm_store = SIMStore(tdir / f"tgt_{arm}", public_safe=True)
                    src_store.carry_to(
                        arm_store,
                        into_domain="agent_harness",
                        into_benchmark="tgt_shift_v2",
                        into_model=f"{model}-tgt",
                        into_provider="xai",
                    )
                elif arm == "narrative_memory":
                    arm_narr = list(src_narrative)

                arm_client = LLMClient(model=model, api_key=api_key)
                a_art = (pair_art / arm) if pair_art is not None else None
                tgt_run = run_rsi_stage(
                    client=arm_client,
                    start_code=start_code,
                    evolve_cases=TARGET_EVOLVE_CASES,
                    benchmark_id="tgt_shift_v2",
                    model_label=f"{model}-tgt",
                    rounds=rounds,
                    candidates_per_round=candidates,
                    memory_mode=arm,
                    sim_store=arm_store,
                    narrative_notes=arm_narr,
                    seed_temp_offset=0.05 * (p_idx % 4),
                    allow_unsandboxed=allow_unsandboxed,
                    stage_artifacts_dir=a_art,
                )
                heldout_tgt_ev = evaluate_harness_isolated(
                    tgt_run["final_code"], TARGET_HELDOUT_CASES, benchmark_id="tgt_shift_v2", allow_unsandboxed=allow_unsandboxed
                )
                heldout_src_ev = evaluate_harness_isolated(
                    tgt_run["final_code"], SOURCE_HELDOUT_CASES, benchmark_id="src_execution_v1", allow_unsandboxed=allow_unsandboxed
                )

                if a_art is not None:
                    a_art.mkdir(parents=True, exist_ok=True)
                    (a_art / "final_harness.py").write_text(tgt_run["final_code"], encoding="utf-8")
                    if arm_store is not None:
                        _copy_store_artifacts(arm_store.store_dir, a_art / "sim_store")

                return arm, {
                    "final_code_sha256": tgt_run["final_code_sha256"],
                    "evolve_passed": tgt_run["evolve_passed"],
                    "evolve_total": tgt_run["evolve_total"],
                    "evolve_score": tgt_run["evolve_score"],
                    "heldout_target_passed": heldout_tgt_ev["passed"],
                    "heldout_target_total": heldout_tgt_ev["total"],
                    "heldout_target_score": heldout_tgt_ev["score"],
                    "heldout_target_statuses": heldout_tgt_ev["statuses"],
                    "heldout_source_passed": heldout_src_ev["passed"],
                    "heldout_source_total": heldout_src_ev["total"],
                    "heldout_source_retention": heldout_src_ev["score"],
                    "heldout_source_statuses": heldout_src_ev["statuses"],
                    "accepted_attempts": tgt_run["accepted_attempts"],
                    "rejected_attempts": tgt_run["rejected_attempts"],
                    "quarantined_attempts": tgt_run["quarantined_attempts"],
                    "candidate_regressions_observed": tgt_run["candidate_regressions_observed"],
                    "prompt_tokens": arm_client.prompt_tokens,
                    "cached_tokens": arm_client.cached_tokens,
                    "completion_tokens": arm_client.completion_tokens,
                    "cost_usd": round(arm_client.cost_usd_ticks / 1e10, 6),
                }, arm_client

            arms_out: dict[str, dict[str, Any]] = {}
            arm_names = ("cold_start", "harness_transfer", "problem_only", "narrative_memory", "full_sim")
            with ThreadPoolExecutor(max_workers=5) as pool:
                for arm, res_dict, arm_client in pool.map(_run_arm, arm_names):
                    arms_out[arm] = res_dict
                    total_calls += arm_client.calls
                    total_prompt_tokens += arm_client.prompt_tokens
                    total_cached_tokens += arm_client.cached_tokens
                    total_completion_tokens += arm_client.completion_tokens
                    total_cost_ticks += arm_client.cost_usd_ticks

            rec = {
                "pair": p_idx + 1,
                "source_final_code_sha256": src_run["final_code_sha256"],
                "source_evolve_passed": src_run["evolve_passed"],
                "source_evolve_total": src_run["evolve_total"],
                "source_evolve_score": src_run["evolve_score"],
                "source_heldout_passed": h_src_src_ev["passed"],
                "source_heldout_total": h_src_src_ev["total"],
                "source_heldout_score": h_src_src_ev["score"],
                "start_target_heldout_passed": h_src_tgt_ev["passed"],
                "start_target_heldout_total": h_src_tgt_ev["total"],
                "start_target_heldout_score": h_src_tgt_ev["score"],
                "source_accepted_attempts": src_run["accepted_attempts"],
                "source_rejected_attempts": src_run["rejected_attempts"],
                "source_quarantined_attempts": src_run["quarantined_attempts"],
                "source_sim_problems": src_audit["problems_count"],
                "source_sim_ledger_attempts_total": src_audit["attempts_total"],
                "arms": arms_out,
            }
            pair_records.append(rec)
            print(
                f"[pair {p_idx+1}/{pairs}] start_tgt={h_src_tgt_ev['passed']}/{h_src_tgt_ev['total']} | "
                + " | ".join(f"{a}={arms_out[a]['heldout_target_passed']}/{arms_out[a]['heldout_target_total']}" for a in arm_names),
                file=sys.stderr,
                flush=True,
            )

    def _mean(vals: list[float]) -> float:
        return round(sum(vals) / len(vals), 2) if vals else 0.0

    n_tgt_cases = len(TARGET_HELDOUT_CASES)
    n_src_cases = len(SOURCE_HELDOUT_CASES)

    summary_arms: dict[str, dict[str, Any]] = {}
    for arm in ("cold_start", "harness_transfer", "problem_only", "narrative_memory", "full_sim"):
        t_passed = [r["arms"][arm]["heldout_target_passed"] for r in pair_records]
        s_passed = [r["arms"][arm]["heldout_source_passed"] for r in pair_records]
        t_scores = [round(100.0 * p / n_tgt_cases, 2) for p in t_passed]
        p_toks = [r["arms"][arm]["prompt_tokens"] for r in pair_records]
        c_toks = [r["arms"][arm]["cached_tokens"] for r in pair_records]
        summary_arms[arm] = {
            "mean_heldout_target_passed": round(sum(t_passed) / len(t_passed), 3) if t_passed else 0.0,
            "mean_heldout_target": round(100.0 * sum(t_passed) / (len(t_passed) * n_tgt_cases), 2) if t_passed else 0.0,
            "mean_source_retention_passed": round(sum(s_passed) / len(s_passed), 3) if s_passed else 0.0,
            "mean_source_retention": round(100.0 * sum(s_passed) / (len(s_passed) * n_src_cases), 2) if s_passed else 0.0,
            "mean_prompt_tokens": round(sum(p_toks) / len(p_toks)) if p_toks else 0,
            "mean_cached_tokens": round(sum(c_toks) / len(c_toks)) if c_toks else 0,
            "passed_counts": t_passed,
            "source_passed_counts": s_passed,
            "scores": t_scores,
        }

    comparisons: dict[str, dict[str, Any]] = {}
    for ctrl in ("cold_start", "harness_transfer", "problem_only", "narrative_memory"):
        int_diffs = [
            int(r["arms"]["full_sim"]["heldout_target_passed"]) - int(r["arms"][ctrl]["heldout_target_passed"])
            for r in pair_records
        ]
        pct_diffs = [round(100.0 * d / n_tgt_cases, 2) for d in int_diffs]
        src_int_diffs = [
            int(r["arms"]["full_sim"]["heldout_source_passed"]) - int(r["arms"][ctrl]["heldout_source_passed"])
            for r in pair_records
        ]
        comparisons[f"full_sim_vs_{ctrl}"] = {
            "mean_delta_cases": round(sum(int_diffs) / len(int_diffs), 3) if int_diffs else 0.0,
            "mean_delta_pct": round(100.0 * sum(int_diffs) / (len(int_diffs) * n_tgt_cases), 2) if int_diffs else 0.0,
            "wins": sum(1 for d in int_diffs if d > 0),
            "ties": sum(1 for d in int_diffs if d == 0),
            "losses": sum(1 for d in int_diffs if d < 0),
            "wilcoxon_p_two_sided": exact_wilcoxon_signed_rank_p(int_diffs),
            "int_diffs": int_diffs,
            "pct_diffs": pct_diffs,
            "source_retention_int_diffs": src_int_diffs,
            "source_retention_wilcoxon_p": exact_wilcoxon_signed_rank_p(src_int_diffs),
        }

    report = {
        "suite": "sim.live_crsi_eval.v2",
        "suite_sha256": _suite_sha256(),
        "sandbox_mode": sandbox_mode,
        "sim_render_mode": "full",
        "model": model,
        "pairs": pairs,
        "rounds_per_stage": rounds,
        "candidates_per_round": candidates,
        "seed_source_heldout_passed": seed_src_ev["passed"],
        "seed_source_heldout_total": seed_src_ev["total"],
        "seed_source_heldout": seed_src_ev["score"],
        "seed_target_heldout_passed": seed_tgt_ev["passed"],
        "seed_target_heldout_total": seed_tgt_ev["total"],
        "seed_target_heldout": seed_tgt_ev["score"],
        "total_llm_calls": total_calls,
        "total_prompt_tokens": total_prompt_tokens,
        "total_cached_tokens": total_cached_tokens,
        "total_completion_tokens": total_completion_tokens,
        "total_cost_usd": round(total_cost_ticks / 1e10, 6),
        "artifacts_dir": str(run_artifacts_dir.relative_to(ROOT)) if (run_artifacts_dir and run_artifacts_dir.is_relative_to(ROOT)) else (str(run_artifacts_dir) if run_artifacts_dir else ""),
        "summary_arms": summary_arms,
        "paired_comparisons": comparisons,
        "pair_records": pair_records,
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Live LLM paired CRSI evaluation for SIM")
    ap.add_argument("--pairs", type=int, default=6)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--candidates", type=int, default=2)
    ap.add_argument("--model", default="grok-4.20-0309-non-reasoning")
    ap.add_argument("--out", default=str(ROOT / "evals" / "live_crsi_results.json"))
    ap.add_argument("--artifacts-dir", default=str(ROOT / "evals" / "live_crsi_artifacts"))
    ap.add_argument("--allow-unsandboxed", action="store_true", help="Explicitly allow unsandboxed fallback if OS sandbox is absent")
    args = ap.parse_args()
    report = run_paired_study(
        pairs=args.pairs,
        rounds=args.rounds,
        candidates=args.candidates,
        model=args.model,
        out_path=Path(args.out),
        artifacts_dir=Path(args.artifacts_dir) if args.artifacts_dir else None,
        allow_unsandboxed=bool(args.allow_unsandboxed),
    )
    print(json.dumps({k: v for k, v in report.items() if k != "pair_records"}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
