"""Harness-agnostic runtime model detection & installed-agent auto-discovery.

Explicit filesystem authority (strictly opt-in inside ``wisemem_agent`` — core
``wisemem`` never imports this module and never touches ``$HOME``):

- Strictly read-only: writes zero files and makes zero network calls.
- Refuses symbolic links and non-regular files (``O_NOFOLLOW | O_NONBLOCK``)
  and caps reads at 256 KiB.
- Parses local harness config files in ``$HOME`` (skipped when
  ``allow_home_config=False`` / ``--no-home-config``) solely to extract
  whitelisted non-secret model/effort/hook-presence keys, and never emits,
  copies, or logs API keys, tokens, credentials, or ``env`` maps.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tomllib
from pathlib import Path
from typing import Any, Mapping

from wisemem.core import _open_dir_chain

RUNTIME_SCHEMA = "sim.runtime.v1"
DISCOVER_SCHEMA = "sim.discover.v1"
MAX_CONFIG_BYTES = 256 * 1024
_NOFOLLOW_READ = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WISEMEM_MARKER_START = "<!-- wisemem:start -->"
_WISEMEM_CMD_TOKEN = "wisemem-agent"


def _clean_scalar(value: Any, *, limit: int = 128) -> str | None:
    if type(value) is not str:
        return None
    cleaned = " ".join(_CONTROL_RE.sub(" ", value).split())
    if not cleaned or len(cleaned) > limit:
        return None
    return cleaned


def _read_regular_file_safe(path: Path, *, max_bytes: int = MAX_CONFIG_BYTES) -> bytes | None:
    """Read a regular non-symlink file safely (no symlinked target or parent, no FIFO, bounded)."""

    target = path if path.is_absolute() else (Path.cwd() / path)
    if not target.name or target.name in (".", ".."):
        return None
    try:
        parent_fd = _open_dir_chain(target.parent)
    except (OSError, Exception):
        return None
    try:
        try:
            st = os.lstat(target.name, dir_fd=parent_fd)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        try:
            fd = os.open(target.name, _NOFOLLOW_READ, dir_fd=parent_fd)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                return None
            raw = handle.read(max_bytes + 1)
        if len(raw) > max_bytes:
            return None
        return raw
    finally:
        os.close(parent_fd)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    raw = _read_regular_file_safe(path)
    if raw is None or not raw.strip():
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _read_toml_safe(path: Path) -> dict[str, Any] | None:
    raw = _read_regular_file_safe(path)
    if raw is None or not raw.strip():
        return None
    try:
        parsed = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_model_from_json(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    model: str | None = None
    for key in ("model", "selectedModel", "defaultModel"):
        val = data.get(key)
        if isinstance(val, Mapping):
            val = val.get("name") or val.get("id")
        model = _clean_scalar(val)
        if model:
            break
    effort = _clean_scalar(data.get("effortLevel") or data.get("reasoningEffort") or data.get("effort"))
    return model, effort


def _extract_model_from_codex_toml(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    profile = _clean_scalar(data.get("profile"))
    model = None
    effort = None
    if profile:
        profiles = data.get("profiles")
        if isinstance(profiles, Mapping):
            prof_obj = profiles.get(profile)
            if isinstance(prof_obj, Mapping):
                model = _clean_scalar(prof_obj.get("model"))
                effort = _clean_scalar(prof_obj.get("model_reasoning_effort"))
    if not model:
        model = _clean_scalar(data.get("model"))
    if not effort:
        effort = _clean_scalar(data.get("model_reasoning_effort"))
    return model, effort


def _extract_runtime_from_payload(payload: Mapping[str, Any] | None) -> tuple[str | None, str | None, str | None]:
    """Return ``(harness, model, effort)`` inferred from a hook stdin JSON payload."""

    if not isinstance(payload, Mapping):
        return None, None, None

    model = None
    for key in ("model", "session_model", "model_id", "modelName"):
        model = _clean_scalar(payload.get(key))
        if model:
            break
    if not model and isinstance(payload.get("session"), Mapping):
        model = _clean_scalar(payload["session"].get("model"))

    effort = _clean_scalar(
        payload.get("reasoning_effort") or payload.get("effort") or payload.get("effort_level")
    )

    harness = _clean_scalar(payload.get("harness") or payload.get("agent"))
    if harness:
        harness = harness.lower()
    else:
        event_name = _clean_scalar(payload.get("hook_event_name") or payload.get("hookEventName") or payload.get("event"))
        tool_name = _clean_scalar(payload.get("tool_name") or payload.get("toolName"))
        if event_name in ("BeforeAgent", "BeforeTool", "AfterAgent", "AfterTool") or tool_name in (
            "write_file",
            "replace",
            "run_shell_command",
        ):
            harness = "gemini-cli"
        elif tool_name in ("Edit", "Write", "MultiEdit"):
            harness = "claude-code"
    return harness, model, effort


def _detect_env_harness(env: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    """Detect the currently executing harness & any env-provided model from process env vars.

    Specific CLI subprocess env vars (Claude Code, Codex, Gemini CLI) are checked before
    outer IDE/session env vars (Antigravity, Cursor, Windsurf) so a CLI launched inside an
    IDE terminal still identifies itself accurately.
    """

    if any(env.get(k) for k in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID")) or any(
        k.startswith("CLAUDE_CODE_") for k in env
    ):
        return (
            "claude-code",
            _clean_scalar(env.get("CLAUDE_MODEL") or env.get("ANTHROPIC_MODEL")),
            _clean_scalar(env.get("CLAUDE_EFFORT") or env.get("CLAUDE_CODE_EFFORT_LEVEL")),
        )

    if any(env.get(k) for k in ("CODEX_CI", "CODEX_SANDBOX", "CODEX_THREAD_ID", "CODEX_MANAGED_BY_NPM", "CODEX_MODEL")):
        return (
            "codex",
            _clean_scalar(env.get("CODEX_MODEL") or env.get("OPENAI_MODEL")),
            _clean_scalar(env.get("CODEX_REASONING_EFFORT")),
        )

    if any(env.get(k) for k in ("GEMINI_CLI", "GEMINI_CLI_VERSION", "GEMINI_PROJECT_DIR", "GEMINI_MODEL")):
        return "gemini-cli", _clean_scalar(env.get("GEMINI_MODEL")), None

    if any(env.get(k) for k in ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_CONVERSATION_ID")):
        return "antigravity", _clean_scalar(env.get("ANTIGRAVITY_MODEL")), _clean_scalar(env.get("ANTIGRAVITY_EFFORT"))

    if env.get("OPENCODE") or env.get("OPENCODE_MODEL"):
        return "opencode", _clean_scalar(env.get("OPENCODE_MODEL")), None
    if env.get("CURSOR_AGENT") or env.get("CURSOR_TRACE_ID"):
        return "cursor", _clean_scalar(env.get("CURSOR_MODEL")), None
    if env.get("WINDSURF_AGENT") or env.get("WINDSURF_MODEL"):
        return "windsurf", _clean_scalar(env.get("WINDSURF_MODEL")), None
    if env.get("CLINE_TASK_ID"):
        return "cline", _clean_scalar(env.get("CLINE_MODEL")), None
    if env.get("AIDER_MODEL"):
        return "aider", _clean_scalar(env.get("AIDER_MODEL")), None
    if env.get("GOOSE_MODEL"):
        return "goose", _clean_scalar(env.get("GOOSE_MODEL")), None

    generic_model = _clean_scalar(
        env.get("AGENT_MODEL") or env.get("LLM_MODEL") or env.get("ANTHROPIC_MODEL") or env.get("OPENAI_MODEL")
    )
    if generic_model:
        return None, generic_model, None
    return None, None, None


def _read_harness_home_model(
    harness: str,
    *,
    env: Mapping[str, str],
    home: Path,
) -> tuple[str | None, str | None]:
    if harness == "antigravity":
        app_dir_raw = env.get("ANTIGRAVITY_APP_DATA_DIR")
        candidates: list[Path] = []
        if app_dir_raw:
            candidates.append(Path(app_dir_raw) / "settings.json")
        candidates.append(home / ".gemini" / "antigravity-cli" / "settings.json")
        for cand in candidates:
            model, effort = _extract_model_from_json(_read_json_safe(cand))
            if model or effort:
                return model, effort
        return None, None

    if harness == "claude-code":
        cfg_dir = Path(env["CLAUDE_CONFIG_DIR"]) if env.get("CLAUDE_CONFIG_DIR") else (home / ".claude")
        return _extract_model_from_json(_read_json_safe(cfg_dir / "settings.json"))

    if harness == "codex":
        codex_home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else (home / ".codex")
        return _extract_model_from_codex_toml(_read_toml_safe(codex_home / "config.toml"))

    if harness == "gemini-cli":
        return _extract_model_from_json(_read_json_safe(home / ".gemini" / "settings.json"))

    return None, None


def detect_runtime(
    *,
    stdin_payload: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    allow_home_config: bool = True,
    model_override: str | None = None,
    harness_override: str | None = None,
) -> dict[str, Any]:
    """Detect the currently active coding-agent harness, model and reasoning effort."""

    active_env = os.environ if env is None else env
    resolved_home = Path.home() if home is None else home

    env_harness, env_model, env_effort = _detect_env_harness(active_env)
    pay_harness, pay_model, pay_effort = _extract_runtime_from_payload(stdin_payload)

    override_harness = _clean_scalar(harness_override or active_env.get("WISEMEM_HARNESS"))
    override_model = _clean_scalar(model_override or active_env.get("WISEMEM_MODEL"))
    override_effort = _clean_scalar(active_env.get("WISEMEM_EFFORT"))

    # Hook payload harness overrides inherited outer IDE env (e.g. Gemini CLI or Claude Code
    # running inside an Antigravity terminal), while explicit CLI env vars still win over heuristics.
    if override_harness:
        harness = override_harness.lower()
    elif pay_harness and env_harness in (None, "antigravity", "cursor", "windsurf"):
        harness = pay_harness
    else:
        harness = env_harness or pay_harness
    # Discard harness-specific env model/effort when the resolved harness differs from the
    # outer environment's harness (e.g. Gemini CLI hook running inside an Antigravity terminal).
    env_matches_harness = env_harness is None or env_harness == harness
    effective_env_model = env_model if env_matches_harness else None
    effective_env_effort = env_effort if env_matches_harness else None

    model: str | None = None
    effort: str | None = None
    source = "none"

    if override_model:
        model = override_model
        effort = override_effort or pay_effort or effective_env_effort
        source = "override"
    elif pay_model:
        model = pay_model
        effort = override_effort or pay_effort or effective_env_effort
        source = "hook-stdin"
    elif effective_env_model:
        model = effective_env_model
        effort = override_effort or effective_env_effort
        source = "env"
    elif allow_home_config and harness is not None:
        cfg_model, cfg_effort = _read_harness_home_model(harness, env=active_env, home=resolved_home)
        if cfg_model:
            model = cfg_model
            effort = override_effort or pay_effort or effective_env_effort or cfg_effort
            source = "home-config"
        elif cfg_effort:
            effort = override_effort or pay_effort or effective_env_effort or cfg_effort

    return {
        "schema": RUNTIME_SCHEMA,
        "harness": harness,
        "model": model,
        "effort": effort,
        "source": source,
    }


def _json_has_wisemem_hook(path: Path) -> bool:
    data = _read_json_safe(path)
    if not data:
        return False
    hooks = data.get("hooks")
    if not isinstance(hooks, Mapping):
        return False
    for entries in hooks.values():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            subhooks = entry.get("hooks")
            if not isinstance(subhooks, list):
                continue
            for item in subhooks:
                if isinstance(item, Mapping):
                    cmd = item.get("command")
                    if isinstance(cmd, str) and _WISEMEM_CMD_TOKEN in cmd:
                        return True
    return False


def _file_has_wisemem_marker(path: Path) -> bool:
    raw = _read_regular_file_safe(path)
    if raw is None:
        return False
    text = raw.decode("utf-8", errors="replace")
    return _WISEMEM_MARKER_START in text


def _which(binary: str, path_env: str | None) -> str | None:
    return shutil.which(binary, path=path_env) if path_env is not None else shutil.which(binary)


def discover_agents(
    *,
    repo_root: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    path_env: str | None = None,
) -> dict[str, Any]:
    """Auto-discover installed coding agents, active runtime model, and instruction/hook wiring."""

    active_env = os.environ if env is None else env
    resolved_home = Path.home() if home is None else home
    effective_path = active_env.get("PATH") if path_env is None else path_env
    root = Path.cwd() if repo_root is None else repo_root

    runtime = detect_runtime(env=active_env, home=resolved_home, allow_home_config=True)

    claude_dir = Path(active_env["CLAUDE_CONFIG_DIR"]) if active_env.get("CLAUDE_CONFIG_DIR") else (resolved_home / ".claude")
    codex_dir = Path(active_env["CODEX_HOME"]) if active_env.get("CODEX_HOME") else (resolved_home / ".codex")
    gemini_dir = resolved_home / ".gemini"
    agy_dir = (
        Path(active_env["ANTIGRAVITY_APP_DATA_DIR"])
        if active_env.get("ANTIGRAVITY_APP_DATA_DIR")
        else (gemini_dir / "antigravity-cli")
    )

    claude_model, claude_effort = _extract_model_from_json(_read_json_safe(claude_dir / "settings.json"))
    codex_model, codex_effort = _extract_model_from_codex_toml(_read_toml_safe(codex_dir / "config.toml"))
    gemini_model, gemini_effort = _extract_model_from_json(_read_json_safe(gemini_dir / "settings.json"))
    agy_model, agy_effort = _extract_model_from_json(_read_json_safe(agy_dir / "settings.json"))

    agents: list[dict[str, Any]] = [
        {
            "id": "claude-code",
            "installed": bool(_which("claude", effective_path) or (claude_dir / "settings.json").is_file() or claude_dir.is_dir()),
            "supports_native_hooks": True,
            "configured_model": claude_model,
            "configured_effort": claude_effort,
            "global_hook_path": str(claude_dir / "settings.json"),
            "global_hook_wired": _json_has_wisemem_hook(claude_dir / "settings.json"),
            "project_hook_path": str(root / ".claude" / "settings.local.json"),
            "project_hook_wired": (
                _json_has_wisemem_hook(root / ".claude" / "settings.local.json")
                or _json_has_wisemem_hook(root / ".claude" / "settings.json")
            ),
            "global_instructions_path": str(claude_dir / "CLAUDE.md"),
            "global_instructions_wired": _file_has_wisemem_marker(claude_dir / "CLAUDE.md"),
        },
        {
            "id": "codex",
            "installed": bool(_which("codex", effective_path) or (codex_dir / "config.toml").is_file() or codex_dir.is_dir()),
            "supports_native_hooks": True,
            "configured_model": codex_model,
            "configured_effort": codex_effort,
            "global_hook_path": str(codex_dir / "hooks.json"),
            "global_hook_wired": _json_has_wisemem_hook(codex_dir / "hooks.json"),
            "project_hook_path": str(root / ".codex" / "hooks.json"),
            "project_hook_wired": _json_has_wisemem_hook(root / ".codex" / "hooks.json"),
            "global_instructions_path": str(codex_dir / "AGENTS.md"),
            "global_instructions_wired": _file_has_wisemem_marker(codex_dir / "AGENTS.md"),
        },
        {
            "id": "gemini-cli",
            "installed": bool(_which("gemini", effective_path) or (gemini_dir / "settings.json").is_file()),
            "supports_native_hooks": True,
            "configured_model": gemini_model,
            "configured_effort": gemini_effort,
            "global_hook_path": str(gemini_dir / "settings.json"),
            "global_hook_wired": _json_has_wisemem_hook(gemini_dir / "settings.json"),
            "project_hook_path": str(root / ".gemini" / "settings.json"),
            "project_hook_wired": _json_has_wisemem_hook(root / ".gemini" / "settings.json"),
            "global_instructions_path": str(gemini_dir / "GEMINI.md"),
            "global_instructions_wired": _file_has_wisemem_marker(gemini_dir / "GEMINI.md"),
        },
        {
            "id": "antigravity",
            "installed": bool(
                _which("agy", effective_path)
                or (agy_dir / "settings.json").is_file()
                or active_env.get("ANTIGRAVITY_AGENT")
            ),
            "supports_native_hooks": False,
            "configured_model": agy_model,
            "configured_effort": agy_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": str(gemini_dir / "GEMINI.md"),
            "global_instructions_wired": _file_has_wisemem_marker(gemini_dir / "GEMINI.md"),
        },
    ]

    # Auto-discover additional / future agents that consume universal AGENTS.md.
    for extra_id, binary, cfg_dir in (
        ("cursor", "cursor", resolved_home / ".cursor"),
        ("opencode", "opencode", resolved_home / ".config" / "opencode"),
        ("aider", "aider", resolved_home / ".aider"),
        ("windsurf", "windsurf", resolved_home / ".codeium" / "windsurf"),
    ):
        if _which(binary, effective_path) or cfg_dir.is_dir():
            agents.append({
                "id": extra_id,
                "installed": True,
                "supports_native_hooks": False,
                "configured_model": None,
                "configured_effort": None,
                "global_hook_path": None,
                "global_hook_wired": False,
                "project_hook_path": None,
                "project_hook_wired": False,
                "global_instructions_path": None,
                "global_instructions_wired": False,
            })

    instruction_files = []
    for rel in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        p = root / rel
        instruction_files.append({
            "file": rel,
            "exists": p.is_file() and not p.is_symlink(),
            "wisemem_wired": _file_has_wisemem_marker(p),
        })

    agents_md_wired = instruction_files[0]["wisemem_wired"]
    unwired_installed = [
        a["id"]
        for a in agents
        if a["installed"]
        and (
            (a["supports_native_hooks"] and not (a["global_hook_wired"] or a["project_hook_wired"]))
            or (not a["supports_native_hooks"] and not (a["global_instructions_wired"] or agents_md_wired))
        )
    ]

    return {
        "schema": DISCOVER_SCHEMA,
        "runtime": runtime,
        "repo_root": str(root),
        "installed_agents": [a["id"] for a in agents if a["installed"]],
        "unwired_installed_agents": unwired_installed,
        "agents": agents,
        "project_instruction_files": instruction_files,
    }


def format_discover_text(report: Mapping[str, Any]) -> str:
    rt = report["runtime"]
    lines = [
        "# Wise Memory Agent Discovery",
        f"active runtime: harness={rt['harness'] or 'none'}, model={rt['model'] or 'unknown'}"
        + (f", effort={rt['effort']}" if rt.get("effort") else "")
        + f" (source: {rt['source']})",
        f"installed agents: {', '.join(report['installed_agents']) or '(none detected)'}",
        "",
        "## Detected Harnesses",
    ]
    for a in report["agents"]:
        if not a["installed"]:
            continue
        model_info = a["configured_model"] or "unknown"
        if a["configured_effort"]:
            model_info += f" ({a['configured_effort']})"
        if a["supports_native_hooks"]:
            wired = (
                "global+project"
                if (a["global_hook_wired"] and a["project_hook_wired"])
                else "global"
                if a["global_hook_wired"]
                else "project"
                if a["project_hook_wired"]
                else "not wired"
            )
            lines.append(f"- {a['id']}: model={model_info}; hooks={wired}; global_instructions={'wired' if a['global_instructions_wired'] else 'no'}")
        else:
            lines.append(
                f"- {a['id']}: model={model_info}; universal AGENTS.md / global_instructions="
                f"{'wired' if a['global_instructions_wired'] else 'via repo AGENTS.md'}"
            )
    lines += ["", "## Project Instruction Files"]
    for f in report["project_instruction_files"]:
        status = "wired" if f["wisemem_wired"] else ("present (not wired)" if f["exists"] else "absent")
        lines.append(f"- {f['file']}: {status}")
    if report["unwired_installed_agents"]:
        lines += [
            "",
            f"Unwired installed agents: {', '.join(report['unwired_installed_agents'])}",
            "Run `wisemem-agent init --apply` (project) or `wisemem-agent init --scope both --apply` (project + global) to wire automatically.",
        ]
    return "\n".join(lines) + "\n"
