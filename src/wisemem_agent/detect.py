"""Harness-agnostic runtime model detection & installed-agent auto-discovery.

Explicit filesystem authority (strictly opt-in inside ``wisemem_agent`` — core
``wisemem`` never imports this module and never touches ``$HOME``):

- Strictly read-only: writes zero files and makes zero network calls.
- Refuses symbolic links and non-regular files (``O_NOFOLLOW | O_NONBLOCK``)
  and caps reads at 256 KiB.
- Parses local harness config files in ``$HOME`` (skipped when
  ``allow_home_config=False`` / ``--no-home-config``) solely to extract
  whitelisted non-secret model/effort/hook/skill keys, and never emits,
  copies, or logs API keys, tokens, credentials, or ``env`` maps.

Supports Claude Code, Codex, Gemini CLI, Antigravity (Gemini Neon), OpenClaw,
Hermes, Kimi Code, Grok CLI, Pi, OpenCode, Goose, Cursor, Windsurf, Continue,
Aider, plus generic environment variables for any future agent or model.
"""

from __future__ import annotations

import getpass
import json
import os
import plistlib
import re
import shutil
import stat
import sys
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


def _format_provider_model(provider: str | None, model: str | None) -> str | None:
    if not model:
        return None
    if provider and "/" not in model:
        return _clean_scalar(f"{provider}/{model}")
    return model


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


def _strip_json5(text: str) -> str:
    """Convert a JSON5 subset (comments, single-quoted strings, line continuations, ``\\xHH``,
    trailing commas, unquoted keys, hex/leading-decimal/special numbers) to standard JSON in O(n)."""

    out: list[str] = []
    n = len(text)
    i = 0
    in_str = False
    quote_ch = ""
    while i < n:
        ch = text[i]
        if in_str:
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                # JSON5 line continuation: \<CR><LF>, \<LF>, \<CR>
                if nxt == "\r":
                    i += 3 if (i + 2 < n and text[i + 2] == "\n") else 2
                    continue
                if nxt == "\n":
                    i += 2
                    continue
                if nxt == "'":
                    out.append("'")
                    i += 2
                    continue
                if nxt == "x" and i + 3 < n and all(c in "0123456789abcdefABCDEF" for c in text[i + 2 : i + 4]):
                    out.append("\\u00" + text[i + 2 : i + 4])
                    i += 4
                    continue
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if ch == quote_ch:
                out.append('"')
                in_str = False
                i += 1
                continue
            if quote_ch == "'" and ch == '"':
                out.append('\\"')
            else:
                out.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            in_str = True
            quote_ch = ch
            out.append('"')
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
            continue
        out.append(ch)
        i += 1

    # Pass 2: remove trailing commas, quote unquoted keys, and normalize JSON5 numbers/special values.
    cleaned = "".join(out)
    res: list[str] = []
    m = len(cleaned)
    j = 0
    in_dq = False
    prev_sig = ""
    _DELIMS = (" ", "\t", "\n", "\r", ",", "}", "]", ":")
    while j < m:
        ch = cleaned[j]
        if in_dq:
            res.append(ch)
            if ch == "\\" and j + 1 < m:
                res.append(cleaned[j + 1])
                j += 2
                continue
            if ch == '"':
                in_dq = False
                prev_sig = '"'
            j += 1
            continue
        if ch == '"':
            in_dq = True
            res.append(ch)
            j += 1
            continue
        if ch == ",":
            k = j + 1
            while k < m and cleaned[k] in (" ", "\t", "\n", "\r"):
                k += 1
            if k < m and cleaned[k] in ("}", "]"):
                j += 1
                continue
            res.append(ch)
            prev_sig = ","
            j += 1
            continue
        if prev_sig in ("{", ",") and (ch.isalpha() or ch in ("_", "$")):
            k = j + 1
            while k < m and (cleaned[k].isalnum() or cleaned[k] in ("_", "$", "-")):
                k += 1
            ws = k
            while ws < m and cleaned[ws] in (" ", "\t", "\n", "\r"):
                ws += 1
            if ws < m and cleaned[ws] == ":":
                res.append('"')
                res.append(cleaned[j:k])
                res.append('"')
                prev_sig = '"'
                j = k
                continue
        # JSON5 value literals (only in value positions, never breaking keys): hex ints, +num, .5, 5., Infinity, NaN
        if prev_sig in (":", "[", ",") and ch in ("+", "-", ".", "0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "I", "N"):
            k = j
            while k < m and cleaned[k] not in _DELIMS:
                k += 1
            tok = cleaned[j:k]
            if tok in ("Infinity", "+Infinity", "-Infinity", "NaN", "+NaN", "-NaN"):
                res.append("null")
                prev_sig = "n"
                j = k
                continue
            sign = ""
            body = tok
            if body.startswith(("+", "-")):
                sign = "-" if body[0] == "-" else ""
                body = body[1:]
            if body.startswith(("0x", "0X")) and len(body) > 2 and all(c in "0123456789abcdefABCDEF" for c in body[2:]):
                res.append(sign + str(int(body[2:], 16)))
                prev_sig = "0"
                j = k
                continue
            if body.startswith(".") and len(body) > 1 and body[1].isdigit():
                res.append(sign + "0" + body)
                prev_sig = "0"
                j = k
                continue
            if body.endswith(".") and len(body) > 1 and body[:-1].isdigit():
                res.append(sign + body + "0")
                prev_sig = "0"
                j = k
                continue
            if tok.startswith("+") and body and body[0].isdigit():
                res.append(body)
                prev_sig = "0"
                j = k
                continue
        res.append(ch)
        if ch not in (" ", "\t", "\n", "\r"):
            prev_sig = ch
        j += 1
    return "".join(res)


def _read_json_safe(path: Path, *, allow_json5: bool = False) -> dict[str, Any] | None:
    raw = _read_regular_file_safe(path)
    if raw is None or not raw.strip():
        return None
    try:
        text = raw.decode("utf-8")
        try:
            parsed = json.loads(text)
        except ValueError:
            if not allow_json5:
                return None
            parsed = json.loads(_strip_json5(text))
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


def _unquote_yaml_scalar(raw: str) -> str | None:
    s = raw.strip()
    if not s or s.startswith("#"):
        return None
    if s[0] in ("{", "["):
        return None
    if s[0] == "'":
        buf: list[str] = []
        i = 1
        n = len(s)
        while i < n:
            ch = s[i]
            if ch == "'" and i + 1 < n and s[i + 1] == "'":
                buf.append("'")
                i += 2
                continue
            if ch == "'":
                trailing = s[i + 1 :].strip()
                if not trailing or trailing.startswith("#"):
                    return _clean_scalar("".join(buf))
                return None
            buf.append(ch)
            i += 1
        return None
    if s[0] == '"':
        # Find closing unescaped double quote, then decode JSON/YAML escapes strictly
        # (never silently mangling escapes like \u002d or \x2d).
        i = 1
        n = len(s)
        close_idx = -1
        while i < n:
            ch = s[i]
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                close_idx = i
                break
            i += 1
        if close_idx == -1:
            return None
        trailing = s[close_idx + 1 :].strip()
        if trailing and not trailing.startswith("#"):
            return None
        literal = s[: close_idx + 1]
        # Translate YAML \xHH escapes into JSON \u00HH before strict json.loads decoding.
        norm: list[str] = []
        k = 0
        ln = len(literal)
        while k < ln:
            if literal[k] == "\\" and k + 3 < ln and literal[k + 1] == "x" and all(
                c in "0123456789abcdefABCDEF" for c in literal[k + 2 : k + 4]
            ):
                norm.append("\\u00" + literal[k + 2 : k + 4])
                k += 4
                continue
            if literal[k] == "\\" and k + 1 < ln:
                norm.append(literal[k])
                norm.append(literal[k + 1])
                k += 2
                continue
            norm.append(literal[k])
            k += 1
        try:
            decoded = json.loads("".join(norm))
        except ValueError:
            return None
        return _clean_scalar(decoded)
    # Strip trailing inline comment preceded by whitespace.
    for idx, ch in enumerate(s):
        if ch == "#" and idx > 0 and s[idx - 1].isspace():
            s = s[:idx].strip()
            break
    if s.lower() in ("null", "~", "none", "{}", "[]"):
        return None
    return _clean_scalar(s)


def _extract_inline_yaml_model_map(raw: str) -> tuple[str | None, str | None, str | None]:
    """Parse a single-line YAML flow mapping like ``{provider: xai, default: grok-4.5}`` safely."""

    s = raw.strip()
    if not s.startswith("{"):
        return None, None, None
    close = s.rfind("}")
    if close <= 0:
        return None, None, None
    trailing = s[close + 1 :].strip()
    if trailing and not trailing.startswith("#"):
        return None, None, None
    inner = s[1:close]
    # Split top-level comma-separated pairs while respecting quoted strings.
    parts: list[str] = []
    cur: list[str] = []
    in_q = ""
    i = 0
    while i < len(inner):
        ch = inner[i]
        if in_q:
            cur.append(ch)
            if in_q == '"' and ch == "\\" and i + 1 < len(inner):
                cur.append(inner[i + 1])
                i += 2
                continue
            if ch == in_q:
                in_q = ""
            i += 1
            continue
        if ch in ('"', "'"):
            in_q = ch
            cur.append(ch)
        elif ch == ",":
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    if cur:
        parts.append("".join(cur))

    parsed: dict[str, str] = {}
    for pair in parts:
        if ":" not in pair:
            continue
        k_raw, v_raw = pair.split(":", 1)
        k = _unquote_yaml_scalar(k_raw)
        v = _unquote_yaml_scalar(v_raw)
        if k and v:
            parsed[k] = v
    model = parsed.get("default") or parsed.get("primary") or parsed.get("name") or parsed.get("id")
    provider = parsed.get("provider")
    effort = parsed.get("reasoning_effort") or parsed.get("effort")
    return model, provider, effort


def _extract_yaml_model(raw: bytes | None) -> tuple[str | None, str | None]:
    """Minimal stdlib YAML reader for Hermes / Goose / Aider model & effort keys (zero PyYAML dep)."""

    if raw is None or not raw.strip():
        return None, None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, None

    top_model: str | None = None
    top_provider: str | None = None
    nested_model: str | None = None
    nested_provider: str | None = None
    effort: str | None = None

    in_model_block = False
    model_indent: int | None = None

    for line in text.splitlines():
        if line.startswith("\t"):
            continue
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if in_model_block:
            if indent == 0:
                in_model_block = False
                model_indent = None
            else:
                if model_indent is None:
                    model_indent = indent
                if indent == model_indent and ":" in stripped:
                    k, v = stripped.split(":", 1)
                    k = k.strip()
                    val = _unquote_yaml_scalar(v)
                    if k in ("default", "primary", "name", "id") and val and not nested_model:
                        nested_model = val
                    elif k == "provider" and val and not nested_provider:
                        nested_provider = val
                    elif k in ("reasoning_effort", "effort") and val and not effort:
                        effort = val
                continue

        if indent == 0 and ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            rest = v.strip()
            if k == "model":
                if not rest or rest.startswith("#"):
                    in_model_block = True
                    model_indent = None
                elif rest.startswith("{"):
                    m_val, p_val, e_val = _extract_inline_yaml_model_map(rest)
                    if m_val and not nested_model:
                        nested_model = m_val
                    if p_val and not nested_provider:
                        nested_provider = p_val
                    if e_val and not effort:
                        effort = e_val
                else:
                    val = _unquote_yaml_scalar(rest)
                    if val:
                        top_model = val
            elif k in ("GOOSE_MODEL", "default_model") and not top_model:
                val = _unquote_yaml_scalar(rest)
                if val:
                    top_model = val
            elif k in ("GOOSE_PROVIDER", "provider") and not top_provider:
                val = _unquote_yaml_scalar(rest)
                if val:
                    top_provider = val
            elif k in ("reasoning_effort", "effort") and not effort:
                val = _unquote_yaml_scalar(rest)
                if val:
                    effort = val

    if nested_model:
        return _format_provider_model(nested_provider, nested_model), effort
    if top_model:
        return _format_provider_model(top_provider, top_model), effort
    return None, effort


def _extract_model_from_json(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    model: str | None = None
    for key in ("model", "selectedModel", "defaultModel"):
        val = data.get(key)
        if isinstance(val, Mapping):
            val = val.get("primary") or val.get("default") or val.get("name") or val.get("id")
        model = _clean_scalar(val)
        if model:
            break
    provider = _clean_scalar(data.get("defaultProvider") or data.get("provider"))
    if model and provider:
        model = _format_provider_model(provider, model)
    effort = _clean_scalar(
        data.get("effortLevel")
        or data.get("reasoningEffort")
        or data.get("defaultThinkingLevel")
        or data.get("effort")
    )
    return model, effort


_OPENCODE_SUBST_RE = re.compile(r"\{(env|file):([^{}]+)\}")
_SAFE_OPENCODE_MODEL_ENV_VARS = frozenset({
    "WISEMEM_MODEL",
    "WISEMEM_EFFORT",
    "OPENCODE_MODEL",
    "AGENT_MODEL",
    "LLM_MODEL",
    "DEFAULT_MODEL",
    "ANTHROPIC_MODEL",
    "OPENAI_MODEL",
    "OPENROUTER_MODEL",
    "OLLAMA_MODEL",
    "DEEPSEEK_MODEL",
    "QWEN_MODEL",
    "XAI_MODEL",
    "MISTRAL_MODEL",
    "BEDROCK_MODEL",
    "VERTEX_MODEL",
    "GEMINI_MODEL",
    "CLAUDE_MODEL",
    "CODEX_MODEL",
    "GROK_MODEL",
    "KIMI_MODEL",
    "HERMES_MODEL",
    "OPENCLAW_MODEL",
    "GOOSE_MODEL",
    "AIDER_MODEL",
    "PI_MODEL",
})


def _resolve_opencode_value(value: str | None, *, env: Mapping[str, str]) -> str | None:
    """Resolve allowlisted ``{env:NAME}`` model substitutions in OpenCode configs.

    Never reads arbitrary ``{file:...}`` paths and never expands arbitrary env vars
    (such as ``DATABASE_URL`` or ``SENTRY_DSN``) from untrusted repository configs;
    only explicit model/effort env vars in ``_SAFE_OPENCODE_MODEL_ENV_VARS`` are
    expanded. Returns ``None`` whenever any placeholder cannot be safely resolved so
    literal ``{env:...}`` / ``{file:...}`` strings are never stamped as model names.
    """

    if not value:
        return None
    if "{env:" not in value and "{file:" not in value:
        return value
    failed = False

    def _sub(match: re.Match[str]) -> str:
        nonlocal failed
        kind, arg = match.group(1), match.group(2).strip()
        if kind != "env" or arg not in _SAFE_OPENCODE_MODEL_ENV_VARS:
            failed = True
            return ""
        resolved = _clean_scalar(env.get(arg))
        if not resolved:
            failed = True
            return ""
        return resolved

    out = _OPENCODE_SUBST_RE.sub(_sub, value)
    if failed or "{env:" in out or "{file:" in out:
        return None
    return _clean_scalar(out)


def _extract_model_from_opencode_json(
    data: Mapping[str, Any] | None,
    *,
    env: Mapping[str, str],
) -> tuple[str | None, str | None]:
    model, effort = _extract_model_from_json(data)
    return _resolve_opencode_value(model, env=env), _resolve_opencode_value(effort, env=env)


def _extract_model_from_openclaw_json(
    data: Mapping[str, Any] | None,
    *,
    active_agent_id: str | None = None,
) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    agents = data.get("agents")
    if isinstance(agents, Mapping):
        defaults = agents.get("defaults")
        default_effort = (
            _clean_scalar(defaults.get("thinkingDefault") or defaults.get("effort"))
            if isinstance(defaults, Mapping)
            else None
        )

        def _entry_model(entry: Mapping[str, Any]) -> tuple[str | None, str | None]:
            m = entry.get("model")
            primary = (
                _clean_scalar(m.get("primary") or m.get("default") or m.get("id"))
                if isinstance(m, Mapping)
                else _clean_scalar(m)
            )
            eff = _clean_scalar(entry.get("thinkingDefault") or entry.get("effort")) or default_effort
            return primary, eff

        def _defaults_model() -> tuple[str | None, str | None]:
            if isinstance(defaults, Mapping):
                m = defaults.get("model")
                if isinstance(m, Mapping):
                    primary = _clean_scalar(m.get("primary") or m.get("default") or m.get("id"))
                    if primary:
                        return primary, default_effort
                elif isinstance(m, str):
                    cleaned = _clean_scalar(m)
                    if cleaned:
                        return cleaned, default_effort
            return None, default_effort

        agent_list = agents.get("list")
        if isinstance(agent_list, list):
            dict_entries = [item for item in agent_list if isinstance(item, Mapping)]
            # 1. Explicit active agent override: if found, use its model or inherit agents.defaults
            #    (never borrowing a different agent's override).
            if active_agent_id:
                for item in dict_entries:
                    if _clean_scalar(item.get("id")) == active_agent_id:
                        primary, eff = _entry_model(item)
                        if primary:
                            return primary, eff
                        def_model, def_eff = _defaults_model()
                        return def_model, eff or def_eff
            # 2. Default agent override: if present, use its model or inherit agents.defaults
            #    (never borrowing a non-default agent's model).
            for item in dict_entries:
                if item.get("default") is True:
                    primary, eff = _entry_model(item)
                    if primary:
                        return primary, eff
                    def_model, def_eff = _defaults_model()
                    return def_model, eff or def_eff
            # 3. Global agents.defaults.model fallback.
            def_model, def_eff = _defaults_model()
            if def_model:
                return def_model, def_eff
            # 4. Single-agent list fallback (never guessing among multiple unlabeled agents).
            if len(dict_entries) == 1:
                primary, eff = _entry_model(dict_entries[0])
                if primary:
                    return primary, eff
            return None, default_effort
        def_model, def_eff = _defaults_model()
        if def_model or def_eff:
            return def_model, def_eff
    return _extract_model_from_json(data)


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


def _extract_model_from_kimi_toml(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    model = _clean_scalar(data.get("default_model") or data.get("model"))
    effort = _clean_scalar(data.get("reasoning_effort") or data.get("effort"))
    return model, effort


def _extract_model_from_grok_toml(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    models = data.get("models")
    if isinstance(models, Mapping):
        model = _clean_scalar(models.get("default") or models.get("model"))
        effort = _clean_scalar(models.get("default_reasoning_effort") or models.get("reasoning_effort"))
        if model or effort:
            return model, effort
    return _clean_scalar(data.get("default_model") or data.get("model")), _clean_scalar(data.get("reasoning_effort"))


def _extract_model_from_continue_json(data: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    if not isinstance(data, Mapping):
        return None, None
    models = data.get("models")
    if isinstance(models, list) and models and isinstance(models[0], Mapping):
        m0 = models[0]
        model = _clean_scalar(m0.get("model") or m0.get("title"))
        provider = _clean_scalar(m0.get("provider"))
        return _format_provider_model(provider, model), None
    return _extract_model_from_json(data)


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


_GENERIC_MODEL_ENV_KEYS = (
    "AGENT_MODEL",
    "LLM_MODEL",
    "ANTHROPIC_MODEL",
    "OPENAI_MODEL",
    "OPENROUTER_MODEL",
    "OLLAMA_MODEL",
    "DEEPSEEK_MODEL",
    "QWEN_MODEL",
    "XAI_MODEL",
    "MISTRAL_MODEL",
    "BEDROCK_MODEL",
    "VERTEX_MODEL",
)


def _detect_generic_env_model(env: Mapping[str, str]) -> str | None:
    for generic_key in _GENERIC_MODEL_ENV_KEYS:
        val = _clean_scalar(env.get(generic_key))
        if val:
            return val
    return None


def _opencode_inline_env_state(env: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
    """Return ``(model, effort, model_blocked)`` from ``OPENCODE_MODEL`` / ``OPENCODE_CONFIG_CONTENT``.

    ``model_blocked`` is True when ``OPENCODE_CONFIG_CONTENT`` explicitly sets a model key
    whose value cannot be safely resolved (e.g. ``{file:...}`` or unset ``{env:...}``), so
    callers must not fall back to a stale generic env var or lower-priority config file.
    """

    oc_model = _clean_scalar(env.get("OPENCODE_MODEL"))
    inline_model: str | None = None
    inline_effort: str | None = None
    inline_blocked = False
    inline_raw = env.get("OPENCODE_CONFIG_CONTENT")
    if inline_raw and len(inline_raw.encode("utf-8", errors="replace")) <= MAX_CONFIG_BYTES:
        try:
            try:
                parsed = json.loads(inline_raw)
            except ValueError:
                parsed = json.loads(_strip_json5(inline_raw))
            if isinstance(parsed, Mapping):
                inline_model, inline_effort = _extract_model_from_opencode_json(parsed, env=env)
                inline_blocked = inline_model is None and any(
                    k in parsed for k in ("model", "selectedModel", "defaultModel")
                )
        except (ValueError, RecursionError):
            pass
    if oc_model:
        return oc_model, inline_effort, False
    return inline_model, inline_effort, inline_blocked


def _opencode_inline_env_model(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    m, e, _blocked = _opencode_inline_env_state(env)
    return m, e


def _env_model_for_harness(harness: str | None, env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """Return harness-specific ``(model, effort)`` from ``env`` for ``harness``."""

    if harness == "claude-code":
        return (
            _clean_scalar(env.get("CLAUDE_MODEL")),
            _clean_scalar(env.get("CLAUDE_EFFORT") or env.get("CLAUDE_CODE_EFFORT_LEVEL")),
        )
    if harness == "codex":
        return (
            _clean_scalar(env.get("CODEX_MODEL")),
            _clean_scalar(env.get("CODEX_REASONING_EFFORT")),
        )
    if harness == "gemini-cli":
        return _clean_scalar(env.get("GEMINI_MODEL")), None
    if harness == "openclaw":
        return _clean_scalar(env.get("OPENCLAW_MODEL")), _clean_scalar(env.get("OPENCLAW_THINKING"))
    if harness == "hermes":
        return (
            _format_provider_model(_clean_scalar(env.get("HERMES_PROVIDER")), _clean_scalar(env.get("HERMES_MODEL"))),
            _clean_scalar(env.get("HERMES_REASONING_EFFORT")),
        )
    if harness == "kimi-code":
        return _clean_scalar(env.get("KIMI_MODEL")), None
    if harness == "grok":
        return _clean_scalar(env.get("GROK_MODEL")), _clean_scalar(env.get("GROK_REASONING_EFFORT"))
    if harness == "pi":
        return _clean_scalar(env.get("PI_MODEL")), _clean_scalar(env.get("PI_THINKING_LEVEL"))
    if harness == "opencode":
        return _opencode_inline_env_model(env)
    if harness == "goose":
        return (
            _format_provider_model(_clean_scalar(env.get("GOOSE_PROVIDER")), _clean_scalar(env.get("GOOSE_MODEL"))),
            None,
        )
    if harness == "continue":
        return _clean_scalar(env.get("CONTINUE_MODEL")), None
    if harness == "cline":
        return _clean_scalar(env.get("CLINE_MODEL")), None
    if harness == "aider":
        return _clean_scalar(env.get("AIDER_MODEL")), None
    if harness == "antigravity":
        return _clean_scalar(env.get("ANTIGRAVITY_MODEL")), _clean_scalar(env.get("ANTIGRAVITY_EFFORT"))
    if harness == "cursor":
        return _clean_scalar(env.get("CURSOR_MODEL")), None
    if harness == "windsurf":
        return _clean_scalar(env.get("WINDSURF_MODEL")), None
    return None, None


def _detect_env_harness(env: Mapping[str, str]) -> tuple[str | None, str | None, str | None, bool]:
    """Detect the currently executing harness & any env-provided model from process env vars.

    Returns ``(harness, model, effort, is_model_hint)``.
    Pass 1 checks ONLY explicit active-session / harness runtime markers (inner CLI tools
    first, then outer IDE hosts) with ``is_model_hint=False`` so static config or ``*_MODEL``
    variables exported for another tool can never override an explicitly active harness.
    Pass 2 falls back to harness-specific config/model hints with ``is_model_hint=True`` only
    when no active session marker is present.
    """

    # --- Pass 1A: Explicit inner CLI active-session / runtime markers ---
    for cand_harness, keys in (
        ("claude-code", ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SSE_PORT")),
        ("codex", ("CODEX_CI", "CODEX_SANDBOX", "CODEX_THREAD_ID", "CODEX_MANAGED_BY_NPM")),
        ("gemini-cli", ("GEMINI_CLI", "GEMINI_CLI_VERSION", "GEMINI_PROJECT_DIR")),
        ("openclaw", ("OPENCLAW_SESSION_ID", "OPENCLAW_AGENT", "OPENCLAW_AGENT_ID")),
        ("hermes", ("HERMES_SESSION_ID", "HERMES_AGENT")),
        ("kimi-code", ("KIMI_CODE", "KIMI_SESSION_ID")),
        ("grok", ("GROK_CLI", "GROK_SESSION_ID")),
        ("pi", ("PI_AGENT", "PI_CODING_AGENT", "PI_SESSION_ID")),
        ("opencode", ("OPENCODE", "OPENCODE_SESSION_ID")),
        ("goose", ("GOOSE_SESSION_ID",)),
        ("continue", ("CONTINUE_SESSION_ID",)),
        ("cline", ("CLINE_TASK_ID",)),
        # --- Pass 1B: Explicit outer IDE / desktop agent host markers ---
        ("antigravity", ("ANTIGRAVITY_AGENT", "ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_CONVERSATION_ID")),
        ("cursor", ("CURSOR_AGENT", "CURSOR_TRACE_ID")),
        ("windsurf", ("WINDSURF_AGENT",)),
    ):
        if any(env.get(k) for k in keys):
            m, e = _env_model_for_harness(cand_harness, env)
            return cand_harness, m, e, False

    # --- Pass 2: Model-only / config-only hints (never override active session markers or hook payloads) ---
    for cand_harness, keys in (
        ("claude-code", ("CLAUDE_MODEL",)),
        ("codex", ("CODEX_MODEL",)),
        ("gemini-cli", ("GEMINI_MODEL",)),
        ("openclaw", ("OPENCLAW_MODEL",)),
        ("hermes", ("HERMES_MODEL",)),
        ("kimi-code", ("KIMI_MODEL",)),
        ("grok", ("GROK_MODEL",)),
        ("pi", ("PI_MODEL",)),
        ("opencode", ("OPENCODE_MODEL", "OPENCODE_CONFIG_CONTENT")),
        ("goose", ("GOOSE_MODEL",)),
        ("continue", ("CONTINUE_MODEL",)),
        ("cline", ("CLINE_MODEL",)),
        ("aider", ("AIDER_MODEL",)),
        ("windsurf", ("WINDSURF_MODEL",)),
    ):
        if any(env.get(k) for k in keys):
            m, e = _env_model_for_harness(cand_harness, env)
            return cand_harness, m, e, True

    return None, None, None, False


def _xdg_config_home(env: Mapping[str, str], home: Path) -> Path:
    raw = env.get("XDG_CONFIG_HOME")
    if raw and raw.strip():
        cand = Path(raw)
        if cand.is_absolute():
            return cand
    return home / ".config"


def _pi_agent_dir(env: Mapping[str, str], home: Path) -> Path:
    raw = env.get("PI_CODING_AGENT_DIR")
    if raw and raw.strip():
        cand = Path(raw)
        if cand.is_absolute():
            return cand
    return home / ".pi" / "agent"


def _opencode_config_dir(env: Mapping[str, str], home: Path) -> Path:
    raw = env.get("OPENCODE_CONFIG_DIR")
    if raw and raw.strip():
        cand = Path(raw)
        if cand.is_absolute():
            return cand
    return _xdg_config_home(env, home) / "opencode"


def _project_ancestors(start: Path, *, max_depth: int = 64) -> list[Path]:
    """Return ``start`` and ancestor directories up to the filesystem root (bounded)."""

    ancestors: list[Path] = []
    cur = start if start.is_absolute() else (Path.cwd() / start)
    for _ in range(max_depth):
        ancestors.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return ancestors


def _read_plist_safe(path: Path) -> dict[str, Any] | None:
    raw = _read_regular_file_safe(path)
    if raw is None or not raw.strip():
        return None
    try:
        parsed = plistlib.loads(raw)
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _opencode_managed_config_paths(env: Mapping[str, str]) -> tuple[list[Path], list[Path]]:
    """Return ``(managed_plist_paths, managed_json_paths)`` for OpenCode system/MDM configs."""

    plists: list[Path] = []
    jsons: list[Path] = []
    if sys.platform == "darwin":
        user = _clean_scalar(env.get("USER") or env.get("LOGNAME"))
        if not user:
            try:
                user = _clean_scalar(getpass.getuser())
            except Exception:
                user = None
        if user and "/" not in user and "\\" not in user and user not in (".", ".."):
            plists.append(Path("/Library/Managed Preferences") / user / "ai.opencode.managed.plist")
        plists.append(Path("/Library/Managed Preferences/ai.opencode.managed.plist"))
        m_dir = Path("/Library/Application Support/opencode")
    elif os.name == "nt":
        m_dir = Path(env.get("ProgramData") or r"C:\ProgramData") / "opencode"
    else:
        m_dir = Path("/etc/opencode")
    jsons.extend([m_dir / "opencode.jsonc", m_dir / "opencode.json"])
    return plists, jsons


def _resolve_opencode_managed_config(*, env: Mapping[str, str]) -> tuple[str | None, str | None, bool]:
    """Resolve admin-managed OpenCode ``(model, effort, model_blocked)`` (highest precedence)."""

    plists, jsons = _opencode_managed_config_paths(env)
    resolved_model: str | None = None
    resolved_effort: str | None = None
    model_blocked = False
    docs: list[dict[str, Any]] = []
    for p in plists:
        doc = _read_plist_safe(p)
        if doc is not None:
            docs.append(doc)
    for j in jsons:
        doc = _read_json_safe(j, allow_json5=True)
        if doc is not None:
            docs.append(doc)
    for raw_doc in docs:
        m, e = _extract_model_from_opencode_json(raw_doc, env=env)
        if resolved_effort is None and e is not None:
            resolved_effort = e
        if resolved_model is None and not model_blocked:
            if m is not None:
                resolved_model = m
            elif any(k in raw_doc for k in ("model", "selectedModel", "defaultModel")):
                model_blocked = True
        if resolved_effort is not None and (resolved_model is not None or model_blocked):
            break
    return resolved_model, resolved_effort, model_blocked


def _resolve_opencode_config(
    *,
    env: Mapping[str, str],
    home: Path,
    repo_root: Path | None = None,
) -> tuple[str | None, str | None, bool, str]:
    """Resolve OpenCode ``(model, effort, model_blocked, origin)`` across managed, inline & file layers.

    ``origin`` is ``"managed"``, ``"env"``, ``"file"``, or ``"none"``.
    """

    resolved_model, resolved_effort, model_blocked = _resolve_opencode_managed_config(env=env)
    origin = "managed" if resolved_model is not None else "none"
    inline_model, inline_effort, inline_blocked = _opencode_inline_env_state(env)
    if resolved_effort is None and inline_effort is not None:
        resolved_effort = inline_effort
    if resolved_model is None and not model_blocked:
        if inline_model is not None:
            resolved_model = inline_model
            origin = "env"
        elif inline_blocked:
            model_blocked = True
    if resolved_effort is not None and (resolved_model is not None or model_blocked):
        return resolved_model, resolved_effort, model_blocked, origin

    xdg = _xdg_config_home(env, home)
    proj_root = repo_root if repo_root is not None else Path.cwd()
    ancestors = _project_ancestors(proj_root)
    candidates: list[Path] = []
    # Official OpenCode file precedence (highest -> lowest), merging model & effort independently:
    # 1. Custom `OPENCODE_CONFIG_DIR`
    if env.get("OPENCODE_CONFIG_DIR"):
        oc_dir = Path(env["OPENCODE_CONFIG_DIR"])
        candidates.append(oc_dir / "opencode.jsonc")
        candidates.append(oc_dir / "opencode.json")
    # 2. `.opencode/opencode.json(c)` walking upward to filesystem root
    for anc in ancestors:
        candidates.append(anc / ".opencode" / "opencode.jsonc")
        candidates.append(anc / ".opencode" / "opencode.json")
    # 3. Project `opencode.json(c)` walking upward to filesystem root
    for anc in ancestors:
        candidates.append(anc / "opencode.jsonc")
        candidates.append(anc / "opencode.json")
    # 4. Custom `OPENCODE_CONFIG` path
    if env.get("OPENCODE_CONFIG"):
        candidates.append(Path(env["OPENCODE_CONFIG"]))
    # 5. Global XDG / home config
    candidates.extend([
        xdg / "opencode" / "opencode.jsonc",
        xdg / "opencode" / "opencode.json",
        home / ".opencode" / "opencode.jsonc",
        home / ".opencode" / "opencode.json",
    ])
    for cand in candidates:
        raw_doc = _read_json_safe(cand, allow_json5=True)
        if raw_doc is None:
            continue
        m, e = _extract_model_from_opencode_json(raw_doc, env=env)
        if resolved_effort is None and e is not None:
            resolved_effort = e
        if resolved_model is None and not model_blocked:
            if m is not None:
                resolved_model = m
                origin = "file"
            elif any(k in raw_doc for k in ("model", "selectedModel", "defaultModel")):
                model_blocked = True
        if resolved_effort is not None and (resolved_model is not None or model_blocked):
            break
    return resolved_model, resolved_effort, model_blocked, origin


def _read_harness_home_model(
    harness: str,
    *,
    env: Mapping[str, str],
    home: Path,
    repo_root: Path | None = None,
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

    if harness == "openclaw":
        oc_cfg = Path(env["OPENCLAW_CONFIG"]) if env.get("OPENCLAW_CONFIG") else (
            (Path(env["OPENCLAW_HOME"]) if env.get("OPENCLAW_HOME") else (home / ".openclaw")) / "openclaw.json"
        )
        active_agent = _clean_scalar(env.get("OPENCLAW_AGENT_ID") or env.get("OPENCLAW_AGENT"))
        return _extract_model_from_openclaw_json(
            _read_json_safe(oc_cfg, allow_json5=True),
            active_agent_id=active_agent,
        )

    if harness == "hermes":
        h_dir = Path(env["HERMES_HOME"]) if env.get("HERMES_HOME") else (home / ".hermes")
        return _extract_yaml_model(_read_regular_file_safe(h_dir / "config.yaml"))

    if harness == "kimi-code":
        for cand in (home / ".kimi-code" / "config.toml", home / ".kimi" / "config.toml"):
            model, effort = _extract_model_from_kimi_toml(_read_toml_safe(cand))
            if model or effort:
                return model, effort
        return None, None

    if harness == "grok":
        return _extract_model_from_grok_toml(_read_toml_safe(home / ".grok" / "config.toml"))

    if harness == "pi":
        return _extract_model_from_json(_read_json_safe(_pi_agent_dir(env, home) / "settings.json"))

    if harness == "opencode":
        m, e, _blocked, _from_env = _resolve_opencode_config(env=env, home=home, repo_root=repo_root)
        return m, e

    if harness == "goose":
        xdg = _xdg_config_home(env, home)
        return _extract_yaml_model(_read_regular_file_safe(xdg / "goose" / "config.yaml"))

    if harness == "cursor":
        return _extract_model_from_json(_read_json_safe(home / ".cursor" / "cli-config.json"))

    if harness == "continue":
        return _extract_model_from_continue_json(_read_json_safe(home / ".continue" / "config.json"))

    if harness == "aider":
        return _extract_yaml_model(_read_regular_file_safe(home / ".aider.conf.yml"))

    return None, None


def detect_runtime(
    *,
    stdin_payload: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    repo_root: Path | None = None,
    allow_home_config: bool = True,
    model_override: str | None = None,
    harness_override: str | None = None,
) -> dict[str, Any]:
    """Detect the currently active coding-agent harness, model and reasoning effort."""

    active_env = os.environ if env is None else env
    resolved_home = Path.home() if home is None else home

    env_harness, _env_model, _env_effort, _env_is_model_hint = _detect_env_harness(active_env)
    pay_harness, pay_model, pay_effort = _extract_runtime_from_payload(stdin_payload)

    override_harness = _clean_scalar(harness_override or active_env.get("WISEMEM_HARNESS"))
    override_model = _clean_scalar(model_override or active_env.get("WISEMEM_MODEL"))
    override_effort = _clean_scalar(active_env.get("WISEMEM_EFFORT"))

    # Unambiguous hook payload harness always identifies the immediate invoking agent and
    # therefore overrides any inherited shell/parent session markers (e.g. Gemini CLI running
    # inside a Codex or Antigravity terminal) as well as Pass-2 model-only hints.
    if override_harness:
        harness = override_harness.lower()
    elif pay_harness:
        harness = pay_harness
    else:
        harness = env_harness

    # Resolve harness-specific env model/effort for the *actually selected* harness (covering
    # every harness even when env_harness is None, e.g. CURSOR_MODEL / ANTIGRAVITY_MODEL),
    # and only apply generic provider env vars when we did not switch away from a different
    # outer env_harness.
    env_matches_harness = env_harness is None or env_harness == harness
    effective_env_model, effective_env_effort = _env_model_for_harness(harness, active_env)
    inline_oc_blocked = harness == "opencode" and _opencode_inline_env_state(active_env)[2]
    generic_env_model = _detect_generic_env_model(active_env) if (env_matches_harness and not inline_oc_blocked) else None

    model: str | None = None
    effort: str | None = override_effort or pay_effort or effective_env_effort
    source = "none"
    cfg_checked = False

    if override_model:
        model = override_model
        source = "override"
    elif pay_model:
        model = pay_model
        source = "hook-stdin"
    elif allow_home_config and harness == "opencode":
        # OpenCode managed/inline settings beat provider env vars; provider env vars beat
        # ordinary project/global config defaults (unless a higher config explicitly blocked model).
        oc_cfg_model, oc_cfg_effort, oc_cfg_blocked, oc_origin = _resolve_opencode_config(
            env=active_env, home=resolved_home, repo_root=repo_root
        )
        cfg_checked = True
        effort = override_effort or pay_effort or oc_cfg_effort or effective_env_effort
        if oc_cfg_model and oc_origin in ("managed", "env"):
            model = oc_cfg_model
            source = "env" if oc_origin == "env" else "home-config"
        elif oc_cfg_blocked:
            model = None
        elif generic_env_model:
            model = generic_env_model
            source = "env"
        elif oc_cfg_model:
            model = oc_cfg_model
            source = "home-config"
    elif effective_env_model:
        model = effective_env_model
        source = "env"
    elif generic_env_model:
        model = generic_env_model
        source = "env"
    elif allow_home_config and harness is not None:
        cfg_model, cfg_effort = _read_harness_home_model(harness, env=active_env, home=resolved_home, repo_root=repo_root)
        cfg_checked = True
        if cfg_model:
            model = cfg_model
            source = "home-config"
        effort = effort or cfg_effort

    if effort is None and not cfg_checked and allow_home_config and harness is not None:
        _, cfg_effort = _read_harness_home_model(harness, env=active_env, home=resolved_home, repo_root=repo_root)
        effort = cfg_effort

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


def _is_non_symlink_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _is_non_symlink_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _which(binary: str, path_env: str | None) -> str | None:
    return shutil.which(binary, path=path_env) if path_env is not None else shutil.which(binary)


def discover_agents(
    *,
    repo_root: Path | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    path_env: str | None = None,
) -> dict[str, Any]:
    """Auto-discover installed coding agents, active runtime model, and hook/skill/AGENTS.md wiring."""

    active_env = os.environ if env is None else env
    resolved_home = Path.home() if home is None else home
    effective_path = active_env.get("PATH") if path_env is None else path_env
    root = Path.cwd() if repo_root is None else repo_root

    runtime = detect_runtime(env=active_env, home=resolved_home, repo_root=root, allow_home_config=True)

    claude_dir = Path(active_env["CLAUDE_CONFIG_DIR"]) if active_env.get("CLAUDE_CONFIG_DIR") else (resolved_home / ".claude")
    codex_dir = Path(active_env["CODEX_HOME"]) if active_env.get("CODEX_HOME") else (resolved_home / ".codex")
    gemini_dir = resolved_home / ".gemini"
    agy_dir = (
        Path(active_env["ANTIGRAVITY_APP_DATA_DIR"])
        if active_env.get("ANTIGRAVITY_APP_DATA_DIR")
        else (gemini_dir / "antigravity-cli")
    )
    openclaw_dir = Path(active_env["OPENCLAW_HOME"]) if active_env.get("OPENCLAW_HOME") else (resolved_home / ".openclaw")
    hermes_dir = Path(active_env["HERMES_HOME"]) if active_env.get("HERMES_HOME") else (resolved_home / ".hermes")
    kimi_code_dir = resolved_home / ".kimi-code"
    kimi_dir = resolved_home / ".kimi"
    grok_dir = resolved_home / ".grok"
    pi_agent_dir = _pi_agent_dir(active_env, resolved_home)
    xdg_cfg = _xdg_config_home(active_env, resolved_home)
    opencode_dir = _opencode_config_dir(active_env, resolved_home)
    goose_dir = xdg_cfg / "goose"

    claude_model, claude_effort = _read_harness_home_model("claude-code", env=active_env, home=resolved_home)
    codex_model, codex_effort = _read_harness_home_model("codex", env=active_env, home=resolved_home)
    gemini_model, gemini_effort = _read_harness_home_model("gemini-cli", env=active_env, home=resolved_home)
    agy_model, agy_effort = _read_harness_home_model("antigravity", env=active_env, home=resolved_home)
    openclaw_model, openclaw_effort = _read_harness_home_model("openclaw", env=active_env, home=resolved_home)
    hermes_model, hermes_effort = _read_harness_home_model("hermes", env=active_env, home=resolved_home)
    kimi_model, kimi_effort = _read_harness_home_model("kimi-code", env=active_env, home=resolved_home)
    grok_model, grok_effort = _read_harness_home_model("grok", env=active_env, home=resolved_home)
    pi_model, pi_effort = _read_harness_home_model("pi", env=active_env, home=resolved_home)
    opencode_model, opencode_effort = _read_harness_home_model("opencode", env=active_env, home=resolved_home, repo_root=root)
    goose_model, goose_effort = _read_harness_home_model("goose", env=active_env, home=resolved_home)
    cursor_model, cursor_effort = _read_harness_home_model("cursor", env=active_env, home=resolved_home)
    continue_model, continue_effort = _read_harness_home_model("continue", env=active_env, home=resolved_home)
    aider_model, aider_effort = _read_harness_home_model("aider", env=active_env, home=resolved_home)

    def _skill_wired(skills_dir: Path) -> bool:
        return _file_has_wisemem_marker(skills_dir / "wisemem" / "SKILL.md")

    agents: list[dict[str, Any]] = [
        {
            "id": "claude-code",
            "installed": bool(_which("claude", effective_path) or _is_non_symlink_file(claude_dir / "settings.json") or _is_non_symlink_dir(claude_dir)),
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
            "global_skill_dir": None,
            "global_skill_wired": False,
        },
        {
            "id": "codex",
            "installed": bool(_which("codex", effective_path) or _is_non_symlink_file(codex_dir / "config.toml") or _is_non_symlink_dir(codex_dir)),
            "supports_native_hooks": True,
            "configured_model": codex_model,
            "configured_effort": codex_effort,
            "global_hook_path": str(codex_dir / "hooks.json"),
            "global_hook_wired": _json_has_wisemem_hook(codex_dir / "hooks.json"),
            "project_hook_path": str(root / ".codex" / "hooks.json"),
            "project_hook_wired": _json_has_wisemem_hook(root / ".codex" / "hooks.json"),
            "global_instructions_path": str(codex_dir / "AGENTS.md"),
            "global_instructions_wired": _file_has_wisemem_marker(codex_dir / "AGENTS.md"),
            "global_skill_dir": None,
            "global_skill_wired": False,
        },
        {
            "id": "gemini-cli",
            "installed": bool(_which("gemini", effective_path) or _is_non_symlink_file(gemini_dir / "settings.json")),
            "supports_native_hooks": True,
            "configured_model": gemini_model,
            "configured_effort": gemini_effort,
            "global_hook_path": str(gemini_dir / "settings.json"),
            "global_hook_wired": _json_has_wisemem_hook(gemini_dir / "settings.json"),
            "project_hook_path": str(root / ".gemini" / "settings.json"),
            "project_hook_wired": _json_has_wisemem_hook(root / ".gemini" / "settings.json"),
            "global_instructions_path": str(gemini_dir / "GEMINI.md"),
            "global_instructions_wired": _file_has_wisemem_marker(gemini_dir / "GEMINI.md"),
            "global_skill_dir": None,
            "global_skill_wired": False,
        },
        {
            "id": "antigravity",
            "installed": bool(
                _which("agy", effective_path)
                or _is_non_symlink_file(agy_dir / "settings.json")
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
            "global_skill_dir": None,
            "global_skill_wired": False,
        },
        {
            "id": "openclaw",
            "installed": bool(_which("openclaw", effective_path) or _is_non_symlink_file(openclaw_dir / "openclaw.json") or _is_non_symlink_dir(openclaw_dir)),
            "supports_native_hooks": False,
            "configured_model": openclaw_model,
            "configured_effort": openclaw_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": None,
            "global_instructions_wired": False,
            "global_skill_dir": str(openclaw_dir / "skills"),
            "global_skill_wired": _skill_wired(openclaw_dir / "skills"),
        },
        {
            "id": "hermes",
            "installed": bool(_which("hermes", effective_path) or _is_non_symlink_file(hermes_dir / "config.yaml") or _is_non_symlink_dir(hermes_dir)),
            "supports_native_hooks": False,
            "configured_model": hermes_model,
            "configured_effort": hermes_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": None,
            "global_instructions_wired": False,
            "global_skill_dir": str(hermes_dir / "skills"),
            "global_skill_wired": _skill_wired(hermes_dir / "skills"),
        },
        {
            "id": "pi",
            "installed": bool(_which("pi", effective_path) or _is_non_symlink_file(pi_agent_dir / "settings.json") or _is_non_symlink_dir(pi_agent_dir)),
            "supports_native_hooks": False,
            "configured_model": pi_model,
            "configured_effort": pi_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": None,
            "global_instructions_wired": False,
            "global_skill_dir": str(pi_agent_dir / "skills"),
            "global_skill_wired": _skill_wired(pi_agent_dir / "skills"),
        },
        {
            "id": "opencode",
            "installed": bool(
                _which("opencode", effective_path)
                or _is_non_symlink_file(opencode_dir / "opencode.json")
                or _is_non_symlink_file(opencode_dir / "opencode.jsonc")
                or _is_non_symlink_dir(opencode_dir)
            ),
            "supports_native_hooks": False,
            "configured_model": opencode_model,
            "configured_effort": opencode_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": None,
            "global_instructions_wired": False,
            "global_skill_dir": str(opencode_dir / "skills"),
            "global_skill_wired": _skill_wired(opencode_dir / "skills"),
        },
        {
            "id": "goose",
            "installed": bool(_which("goose", effective_path) or _is_non_symlink_file(goose_dir / "config.yaml") or _is_non_symlink_dir(goose_dir)),
            "supports_native_hooks": False,
            "configured_model": goose_model,
            "configured_effort": goose_effort,
            "global_hook_path": None,
            "global_hook_wired": False,
            "project_hook_path": None,
            "project_hook_wired": False,
            "global_instructions_path": None,
            "global_instructions_wired": False,
            "global_skill_dir": str(goose_dir / "skills"),
            "global_skill_wired": _skill_wired(goose_dir / "skills"),
        },
    ]

    # Auto-discover additional coding agents (CLI / IDE) consuming universal AGENTS.md.
    for extra_id, binary, cfg_path, cfg_model, cfg_effort in (
        ("kimi-code", "kimi", kimi_code_dir if _is_non_symlink_dir(kimi_code_dir) else kimi_dir, kimi_model, kimi_effort),
        ("grok", "grok", grok_dir, grok_model, grok_effort),
        ("cursor", "cursor", resolved_home / ".cursor", cursor_model, cursor_effort),
        ("windsurf", "windsurf", resolved_home / ".codeium" / "windsurf", None, None),
        ("continue", "continue", resolved_home / ".continue", continue_model, continue_effort),
        ("aider", "aider", resolved_home / ".aider.conf.yml", aider_model, aider_effort),
    ):
        present = bool(_which(binary, effective_path) or _is_non_symlink_dir(cfg_path) or _is_non_symlink_file(cfg_path))
        if present:
            agents.append({
                "id": extra_id,
                "installed": True,
                "supports_native_hooks": False,
                "configured_model": cfg_model,
                "configured_effort": cfg_effort,
                "global_hook_path": None,
                "global_hook_wired": False,
                "project_hook_path": None,
                "project_hook_wired": False,
                "global_instructions_path": None,
                "global_instructions_wired": False,
                "global_skill_dir": None,
                "global_skill_wired": False,
            })

    instruction_files = []
    for rel in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        p = root / rel
        instruction_files.append({
            "file": rel,
            "exists": _is_non_symlink_file(p),
            "wisemem_wired": _file_has_wisemem_marker(p),
        })

    agents_md_wired = instruction_files[0]["wisemem_wired"]
    unwired_installed = [
        a["id"]
        for a in agents
        if a["installed"]
        and (
            (a["supports_native_hooks"] and not (a["global_hook_wired"] or a["project_hook_wired"]))
            or (
                not a["supports_native_hooks"]
                and not (a["global_instructions_wired"] or a["global_skill_wired"] or agents_md_wired)
            )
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
        f"installed agents ({len(report['installed_agents'])}): {', '.join(report['installed_agents']) or '(none detected)'}",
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
            lines.append(
                f"- {a['id']}: model={model_info}; hooks={wired}; "
                f"global_instructions={'wired' if a['global_instructions_wired'] else 'no'}"
            )
        elif a.get("global_skill_dir"):
            lines.append(
                f"- {a['id']}: model={model_info}; global_skill={'wired' if a['global_skill_wired'] else 'not wired'} "
                f"({a['global_skill_dir']}/wisemem/SKILL.md)"
            )
        else:
            lines.append(
                f"- {a['id']}: model={model_info}; instructions="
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
