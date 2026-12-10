"""Read-only Day-1 repository risk scan (``wisemem scan``, schema ``sim.scan.v1``).

Strictly read-only:
- Writes ZERO files anywhere on disk (does not create ``--store``).
- Makes ZERO network calls.
- Reads ONLY git commit metadata inside ``--repo`` (via read-only ``git log``)
  and bounded top-level build/test manifest files (refusing symlinks) to detect
  installed test runners.
- Never opens or inspects ``MEMORY.md``, ``CLAUDE.md``, ``AGENTS.md`` or any
  memory store under ``$HOME``.

All counts come from git commit history heuristics and are explicitly labelled
as git history signals — never measured Wise Memory evaluations.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Mapping

from .analysis import _bound_markdown, _md_code, _md_escape
from .core import SimError

SCAN_SCHEMA = "sim.scan.v1"
MAX_SCAN_COMMITS = 50_000
MAX_MANIFEST_BYTES = 256 * 1024

_REVERT_RE = re.compile(r"(?i)(?:^revert\b|\breverts?\b|\breverted\b|\brollback\b|\brolled back\b)")
_FIX_RE = re.compile(r"(?i)(?:\bfix(?:es|ed)?\b|\bregress(?:ion|ed|ing)?\b|\bhotfix\b|\bbugfix\b)")
_MODEL_PROMPT_SUBJECT_RE = re.compile(
    r"(?i)\b(?:"
    r"gpt-\d|claude[- ]?(?:3|4|sonnet|opus|haiku)|gemini[- ]?\d|o[134]-|"
    r"sonnet|opus|haiku|deepseek|qwen|llama[- ]?\d|mistral|"
    r"model[_ -]?id|system[_ -]?prompt|eval[_ -]?pack|replay[_ -]?pack"
    r")\b"
)
_MODEL_PROMPT_PATH_RE = re.compile(
    r"(?i)(?:^|/)(?:prompts?|evals?|skills?)/|(?:^|/)skill\.md$|(?:^|[/_.-])prompts?(?:[/_.-]|$)"
)
_LOCKFILE_NAMES = frozenset({
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "go.sum",
    "cargo.lock",
    "poetry.lock",
    "uv.lock",
    "pipfile.lock",
    "composer.lock",
    "gemfile.lock",
    "changelog.md",
})


def _clean_single_line(text: str, *, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 1].rstrip() + "…"


def _read_regular_manifest(repo: Path, rel_name: str) -> str | None:
    path = repo / rel_name
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        return None
    return data[:MAX_MANIFEST_BYTES].decode("utf-8", errors="replace")


def _exists_non_symlink(repo: Path, rel_name: str, *, directory: bool = False) -> bool:
    try:
        st = os.lstat(repo / rel_name)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return False
    return stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode)


def _detect_runners(repo: Path) -> list[str]:
    runners: list[str] = []

    def add(name: str) -> None:
        if name not in runners:
            runners.append(name)

    pkg_text = _read_regular_manifest(repo, "package.json")
    if pkg_text is not None:
        try:
            pkg = json.loads(pkg_text)
        except ValueError:
            pkg = {}
        if isinstance(pkg, dict):
            deps = {}
            for key in ("dependencies", "devDependencies"):
                section = pkg.get(key)
                if isinstance(section, dict):
                    deps.update(section)
            scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
            scripts_blob = " ".join(str(v) for v in scripts.values())
            if "vitest" in deps or "vitest" in scripts_blob:
                add("vitest")
            if "jest" in deps or "jest" in scripts_blob:
                add("jest")
            if "node --test" in scripts_blob or "node:test" in scripts_blob:
                add("node-test")

    for cfg in ("vitest.config.ts", "vitest.config.mts", "vitest.config.js", "vitest.config.mjs"):
        if _exists_non_symlink(repo, cfg):
            add("vitest")
    for cfg in ("jest.config.ts", "jest.config.js", "jest.config.mjs", "jest.config.cjs"):
        if _exists_non_symlink(repo, cfg):
            add("jest")

    if _exists_non_symlink(repo, "go.mod"):
        add("go-test")

    pyproject = _read_regular_manifest(repo, "pyproject.toml") or ""
    setup_cfg = _read_regular_manifest(repo, "setup.cfg") or ""
    if (
        _exists_non_symlink(repo, "pytest.ini")
        or "[tool.pytest" in pyproject
        or "pytest" in pyproject.lower()
        or "[tool:pytest]" in setup_cfg
    ):
        add("pytest")
    elif pyproject or _exists_non_symlink(repo, "tests", directory=True):
        if pyproject or _exists_non_symlink(repo, "setup.py"):
            add("unittest")

    return runners


def _runner_next_steps(runners: list[str], top_file: str) -> list[str]:
    sample_file = shlex.quote(top_file) if top_file else "src/app.py"
    primary = runners[0] if runners else "generic"
    steps = [
        f'wisemem predict --problem my-fix --what "Describe the change" --file {sample_file} --predict <failing-case>',
    ]
    if primary == "pytest":
        steps.append("pytest --junitxml=after.xml  # compare against baseline.xml from before your edit")
        steps.append("wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'")
    elif primary == "vitest":
        steps.append("npx vitest run --reporter=junit --outputFile=after.xml  # compare against baseline.xml")
        steps.append("wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'")
    elif primary == "jest":
        steps.append("npx jest --reporters=default --reporters=jest-junit  # write baseline.xml and after.xml")
        steps.append("wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'")
    elif primary == "go-test":
        steps.append("go test -json ./... > after.jsonl; test_rc=$?  # keep JSON output even when tests fail")
        steps.append("wisemem-convert go-test --input after.jsonl --output after.eval.json --evaluator-id go-test --benchmark-id suite")
        steps.append("wisemem measure <id> --results after.eval.json --baseline baseline.eval.json --kept  # or --dropped --note '...'")
    elif primary == "node-test":
        steps.append("node --test --test-reporter=tap > after.tap; test_rc=$?  # keep TAP output even when tests fail")
        steps.append("wisemem-convert node-test --input after.tap --output after.eval.json --evaluator-id node-test --benchmark-id suite")
        steps.append("wisemem measure <id> --results after.eval.json --baseline baseline.eval.json --kept  # or --dropped --note '...'")
    else:
        steps.append("Run your test/eval suite before and after the edit (JUnit XML or wisemem-convert -> eval-json)")
        steps.append("wisemem measure <id> --results after.xml --baseline baseline.xml --format junit --kept  # or --dropped --note '...'")
    steps.append("wisemem-agent init --apply  # auto-discover installed agents (Claude Code, Codex, Gemini, Antigravity) & wire zero-noise AGENTS.md + hooks")
    return steps


def _run_git(repo: Path, args: list[str], *, timeout: float, allow_failure: bool = False) -> tuple[int, bytes]:
    repo_resolved = repo.resolve()
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
    })
    if repo_resolved != repo_resolved.parent:
        env["GIT_CEILING_DIRECTORIES"] = str(repo_resolved.parent)
    try:
        proc = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "--no-pager",
                "-c",
                "core.quotepath=false",
                "-c",
                "core.fsmonitor=false",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "protocol.allow=never",
                "-c",
                "protocol.file.allow=never",
                "-c",
                "protocol.http.allow=never",
                "-c",
                "protocol.https.allow=never",
                "-c",
                "protocol.ssh.allow=never",
                "-c",
                "protocol.git.allow=never",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "credential.helper=",
                *args,
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SimError("git executable not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise SimError(f"git command timed out after {timeout:g}s") from exc
    if proc.returncode != 0 and not allow_failure:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SimError(err or f"git exited with code {proc.returncode}")
    return proc.returncode, proc.stdout


_GIT_INCLUDE_SECTION_RE = re.compile(r"(?im)^\s*\[include(?:if\b[^\]]*)?\]")
_GIT_WORKTREE_KEY_RE = re.compile(r"(?im)^\s*worktree\s*=")
_GIT_ALTERNATE_KEY_RE = re.compile(r"(?im)^\s*alternates?\s*=")


def _validate_local_git_boundary(repo_path: Path) -> Path:
    """Ensure .git is a standalone local directory with no external pointers, alternates, or config includes."""

    dot_git = repo_path / ".git"
    try:
        dot_git_st = os.lstat(dot_git)
    except OSError as exc:
        raise SimError(f"{repo_path} is not a git repository root (no .git directory); pass a standalone repository root") from exc
    if stat.S_ISLNK(dot_git_st.st_mode):
        raise SimError(f"git metadata at {dot_git} is a symbolic link")
    if not stat.S_ISDIR(dot_git_st.st_mode):
        raise SimError(f"{repo_path} uses a .git file (linked worktree/submodule); pass a standalone repository root")

    for forbidden_rel, reason in (
        ("commondir", "external git commondir pointer"),
        ("objects/info/alternates", "git object alternates outside --repo"),
        ("objects/info/http-alternates", "git HTTP object alternates outside --repo"),
    ):
        cand = dot_git / forbidden_rel
        try:
            os.lstat(cand)
        except OSError:
            continue
        raise SimError(f"refusing to scan {repo_path}: {reason} ({forbidden_rel})")

    # Recursively refuse any symbolic link anywhere under .git so Git cannot follow
    # nested symlinks (e.g. .git/objects/pack, object prefix dirs, or refs) outside --repo.
    pending_dirs: list[Path] = [dot_git]
    while pending_dirs:
        cur = pending_dirs.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        raise SimError(f"git metadata at {entry.path} is a symbolic link")
                    if entry.is_dir(follow_symlinks=False):
                        pending_dirs.append(Path(entry.path))
        except OSError as exc:
            raise SimError(f"cannot inspect git metadata directory {cur}: {exc}") from exc

    for cfg_name in ("config", "config.worktree"):
        cfg_path = dot_git / cfg_name
        try:
            cst = os.lstat(cfg_path)
        except OSError:
            continue
        if not stat.S_ISREG(cst.st_mode):
            raise SimError(f"git config at {cfg_path} is not a regular file")
        if cst.st_size > MAX_MANIFEST_BYTES:
            raise SimError(f"git config at {cfg_path} exceeds maximum inspected size")
        cfg_text = cfg_path.read_text(encoding="utf-8", errors="replace")
        if _GIT_INCLUDE_SECTION_RE.search(cfg_text):
            raise SimError(f"refusing to scan {repo_path}: {cfg_name} contains [include]/[includeIf] outside --repo")
        if _GIT_WORKTREE_KEY_RE.search(cfg_text):
            raise SimError(f"refusing to scan {repo_path}: {cfg_name} sets core.worktree")
        if _GIT_ALTERNATE_KEY_RE.search(cfg_text):
            raise SimError(f"refusing to scan {repo_path}: {cfg_name} references external alternates")

    return dot_git


def scan_repo(
    repo: Path | str = Path("."),
    *,
    max_commits: int = 1000,
    top: int = 10,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Scan a git repository read-only for revert, repeat-fix and model/prompt churn signals."""

    if type(max_commits) is bool or not isinstance(max_commits, int) or not (1 <= max_commits <= MAX_SCAN_COMMITS):
        raise SimError(f"max_commits must be an integer in 1..{MAX_SCAN_COMMITS}")
    if type(top) is bool or not isinstance(top, int) or not (1 <= top <= 50):
        raise SimError("top must be an integer in 1..50")
    if type(timeout) is bool or not isinstance(timeout, (int, float)) or not (1.0 <= float(timeout) <= 120.0):
        raise SimError("timeout must be a number in 1..120 seconds")

    repo_path = Path(repo)
    try:
        st = os.lstat(repo_path)
    except OSError as exc:
        raise SimError(f"repository path {repo_path} does not exist") from exc
    if stat.S_ISLNK(st.st_mode):
        raise SimError(f"repository path {repo_path} is a symbolic link; pass the real directory")
    if not stat.S_ISDIR(st.st_mode):
        raise SimError(f"repository path {repo_path} is not a directory")

    dot_git = _validate_local_git_boundary(repo_path)
    repo_resolved = repo_path.resolve()
    dot_git_resolved = dot_git.resolve()

    _, meta_raw = _run_git(
        repo_path,
        ["rev-parse", "--is-inside-work-tree", "--show-toplevel", "--absolute-git-dir", "--git-common-dir"],
        timeout=float(timeout),
    )
    meta_lines = meta_raw.decode("utf-8", errors="replace").splitlines()
    if len(meta_lines) != 4 or meta_lines[0].strip() != "true":
        raise SimError(f"{repo_path} is not inside a git work tree")
    repo_root = Path(meta_lines[1].strip())
    abs_git_dir = Path(meta_lines[2].strip())
    raw_common = Path(meta_lines[3].strip())
    common_dir = raw_common if raw_common.is_absolute() else (repo_path / raw_common)
    if (
        repo_root.resolve() != repo_resolved
        or abs_git_dir.resolve() != dot_git_resolved
        or common_dir.resolve() != dot_git_resolved
    ):
        raise SimError(f"{repo_path} resolves git metadata outside --repo; pass a standalone repository root")

    # Check if the repo has at least one commit (empty fresh repo has no HEAD).
    head_rc, _ = _run_git(repo_path, ["rev-parse", "--verify", "HEAD"], timeout=float(timeout), allow_failure=True)
    raw_log = (
        _run_git(
            repo_path,
            [
                "log",
                "--no-merges",
                f"--max-count={max_commits}",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--format=%x1e%H%x1f%cI%x1f%s",
                "--name-only",
            ],
            timeout=float(timeout),
        )[1]
        if head_rc == 0
        else b""
    )

    commits_scanned = 0
    revert_commits = 0
    fix_commits = 0
    model_or_prompt_commits = 0
    recent_reverts: list[dict[str, Any]] = []
    file_total: Counter[str] = Counter()
    file_fix: Counter[str] = Counter()
    file_revert: Counter[str] = Counter()
    file_samples: dict[str, list[str]] = defaultdict(list)

    text = raw_log.decode("utf-8", errors="replace")
    for record in text.split("\x1e"):
        if not record:
            continue
        lines = record.splitlines()
        header = lines[0]
        parts = header.split("\x1f", 2)
        if len(parts) != 3:
            continue
        sha, date_iso, subject = parts
        commits_scanned += 1
        files = [ln.strip() for ln in lines[1:] if ln.strip()]

        is_revert = bool(_REVERT_RE.search(subject))
        is_fix = bool(_FIX_RE.search(subject))
        is_model_prompt = bool(_MODEL_PROMPT_SUBJECT_RE.search(subject)) or any(
            bool(_MODEL_PROMPT_PATH_RE.search(f)) for f in files
        )

        if is_revert:
            revert_commits += 1
            if len(recent_reverts) < top:
                recent_reverts.append({
                    "sha": sha[:10],
                    "date": date_iso[:10],
                    "subject": _clean_single_line(subject),
                    "files": files[:5],
                })
        if is_fix:
            fix_commits += 1
        if is_model_prompt:
            model_or_prompt_commits += 1

        clean_subj = _clean_single_line(subject, limit=100)
        for rel in files:
            if Path(rel).name.lower() in _LOCKFILE_NAMES:
                continue
            file_total[rel] += 1
            if is_revert:
                file_revert[rel] += 1
            if is_fix:
                file_fix[rel] += 1
            if (is_revert or is_fix) and len(file_samples[rel]) < 3:
                file_samples[rel].append(f"{sha[:8]} {clean_subj}")

    candidates = [
        path
        for path in file_total
        if file_revert[path] >= 1 or file_fix[path] >= 2
    ]
    candidates.sort(key=lambda p: (-file_revert[p], -file_fix[p], -file_total[p], p))
    hotspots = [
        {
            "file": path,
            "revert_commits": file_revert[path],
            "fix_commits": file_fix[path],
            "total_commits": file_total[path],
            "sample_commits": file_samples[path],
        }
        for path in candidates[:top]
    ]

    runners = _detect_runners(repo_path)
    top_file = hotspots[0]["file"] if hotspots else ""
    next_steps = _runner_next_steps(runners, top_file)

    return {
        "schema": SCAN_SCHEMA,
        "repo": repo_path.resolve().name or str(repo_path),
        "read_only": True,
        "note": "Git commit history heuristic scan (read-only; no files written, not measured Wise Memory evaluations).",
        "window": {"max_commits": max_commits, "commits_scanned": commits_scanned},
        "counts": {
            "revert_commits": revert_commits,
            "fix_commits": fix_commits,
            "model_or_prompt_commits": model_or_prompt_commits,
            "hotspot_files_total": len(candidates),
        },
        "detected_runners": runners,
        "hotspots": hotspots,
        "recent_reverts": recent_reverts,
        "next_steps": next_steps,
    }


def format_scan_text(report: Mapping[str, Any]) -> str:
    w = report["window"]
    c = report["counts"]
    lines = [
        f"# Wise Memory Repo Scan — {report['repo']}",
        report["note"],
        f"scanned: {w['commits_scanned']} non-merge commits (limit {w['max_commits']})",
        (
            f"signals: {c['revert_commits']} revert commits, "
            f"{c['fix_commits']} fix/regression commits, "
            f"{c['model_or_prompt_commits']} model/prompt-churn commits, "
            f"{c['hotspot_files_total']} repeat-fix/revert hotspot files"
        ),
        f"detected test runners: {', '.join(report['detected_runners']) if report['detected_runners'] else 'none detected'}",
    ]
    if report["hotspots"]:
        lines.append("")
        lines.append("Top repeat-fix / revert hotspots (files most likely to benefit from Wise Memory):")
        for h in report["hotspots"]:
            lines.append(
                f"  - {h['file']} ({h['revert_commits']} reverts, {h['fix_commits']} fixes, {h['total_commits']} commits)"
            )
    if report["recent_reverts"]:
        lines.append("")
        lines.append("Recent revert commits:")
        for rev in report["recent_reverts"]:
            lines.append(f"  - {rev['sha']} ({rev['date']}): {rev['subject']}")
    lines.append("")
    lines.append("Next steps (start tracking attempts without changing existing memory):")
    for idx, step in enumerate(report["next_steps"], 1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines) + "\n"


def format_scan_markdown(report: Mapping[str, Any]) -> str:
    w = report["window"]
    c = report["counts"]
    runners = ", ".join(_md_code(r) for r in report["detected_runners"]) if report["detected_runners"] else "none detected"
    lines = [
        f"## Wise Memory Repo Scan — {_md_code(str(report['repo']))}",
        "",
        f"_{_md_escape(str(report['note']))}_",
        "",
        f"- **Commits scanned:** {w['commits_scanned']} (non-merge, limit {w['max_commits']})",
        f"- **Revert / rollback commits:** {c['revert_commits']}",
        f"- **Fix / regression commits:** {c['fix_commits']}",
        f"- **Model / prompt churn commits:** {c['model_or_prompt_commits']}",
        f"- **Repeat-fix / revert hotspot files:** {c['hotspot_files_total']}",
        f"- **Detected test runners:** {runners}",
    ]
    if report["hotspots"]:
        lines.extend([
            "",
            "### Top Hotspots",
            "",
            "| File | Reverts | Fixes | Total Commits |",
            "| --- | ---: | ---: | ---: |",
        ])
        for h in report["hotspots"]:
            lines.append(
                f"| {_md_code(str(h['file']))} | {h['revert_commits']} | {h['fix_commits']} | {h['total_commits']} |"
            )
    if report["recent_reverts"]:
        lines.extend(["", "### Recent Reverts", ""])
        for rev in report["recent_reverts"]:
            lines.append(
                f"- {_md_code(str(rev['sha']))} ({_md_escape(str(rev['date']))}): {_md_escape(str(rev['subject']))}"
            )
    lines.extend(["", "### Next Steps", ""])
    for idx, step in enumerate(report["next_steps"], 1):
        lines.append(f"{idx}. {_md_code(str(step))}")
    return _bound_markdown("\n".join(lines) + "\n")
