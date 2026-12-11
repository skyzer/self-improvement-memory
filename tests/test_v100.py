"""Tests for v1.0.0: OpenClaw, Hermes & universal OSS harness/model auto-discovery + safe SKILL.md wiring."""

from __future__ import annotations

import contextlib
import io
import json
import os
import plistlib
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import wisemem as sim  # noqa: E402
from wisemem_agent import cli as agent_cli  # noqa: E402
from wisemem_agent.detect import _opencode_managed_config_paths, detect_runtime, discover_agents, format_discover_text  # noqa: E402
from wisemem_agent.hooks import (  # noqa: E402
    build_skill_md,
    init_agent_integrations,
    pre_edit,
    session_start,
    write_skill_file,
    write_skill_md,
)
from wisemem_agent.record import record_measurement  # noqa: E402


def _junit_xml(cases: list[tuple[str, str, str]]) -> str:
    body = []
    for cls, name, status in cases:
        if status == "pass":
            body.append(f'  <testcase classname="{cls}" name="{name}"/>')
        elif status == "fail":
            body.append(f'  <testcase classname="{cls}" name="{name}"><failure message="failed"/></testcase>')
        else:
            body.append(f'  <testcase classname="{cls}" name="{name}"><skipped/></testcase>')
    return '<testsuite name="suite">\n' + "\n".join(body) + "\n</testsuite>\n"


class V100UniversalOSSAgentsAndSkillsTest(unittest.TestCase):
    def setUp(self) -> None:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.tmp = Path(td.name)

    def test_openclaw_json5_hermes_yaml_and_all_oss_harnesses(self) -> None:
        home = self.tmp / "home"
        xdg = self.tmp / "xdg-config"
        pi_dir = self.tmp / "custom-pi"
        (home / ".openclaw").mkdir(parents=True)
        (home / ".hermes").mkdir(parents=True)
        (home / ".kimi-code").mkdir(parents=True)
        (home / ".grok").mkdir(parents=True)
        (home / ".cursor").mkdir(parents=True)
        (home / ".continue").mkdir(parents=True)
        pi_dir.mkdir(parents=True)
        (xdg / "opencode").mkdir(parents=True)
        (xdg / "goose").mkdir(parents=True)

        # OpenClaw JSON5: unquoted keys, // and /* */ comments, single-quoted strings, line continuation,
        # \xHH escape, hex/leading-decimal/trailing-decimal/special numbers, trailing commas, fake secret
        (home / ".openclaw" / "openclaw.json").write_text(
            """{
  // OpenClaw JSON5 config with comments, unquoted keys and JSON5 literals
  /* secret must never leak */
  apiKey: 'sk-openclaw-secret',
  timeout: 0x10,
  retryFactor: .5,
  maxWait: 5.,
  offset: +2,
  cap: Infinity,
  agents: {
    defaults: {
      thinkingDefault: 'high',
      model: {
        primary: 'anthropic/claude-\\
opus-4\\x2d6', // trailing comma below
      },
    },
  },
}
""",
            encoding="utf-8",
        )

        # Hermes YAML: nested model block, sub-block auxiliary.default must NOT hijack model.default,
        # quoted scalar with trailing comment, tab-indented line safely ignored, fake secret key
        (home / ".hermes" / "config.yaml").write_text(
            """# Hermes agent configuration
api_key: sk-hermes-secret
model:
  auxiliary:
    default: should-not-win
  provider: xai-oauth # inline comment
  default: "grok-4.5" # active model
\ttab_key: ignored
  reasoning_effort: high
""",
            encoding="utf-8",
        )

        (home / ".kimi-code" / "config.toml").write_text('default_model = "kimi-code/k3.1-pro"\n', encoding="utf-8")
        (home / ".grok" / "config.toml").write_text(
            '[models]\ndefault = "grok-4.7-build-fast"\ndefault_reasoning_effort = "xhigh"\n',
            encoding="utf-8",
        )
        (pi_dir / "settings.json").write_text(
            json.dumps({"defaultProvider": "xai", "defaultModel": "grok-4.6", "defaultThinkingLevel": "medium"}),
            encoding="utf-8",
        )
        (xdg / "opencode" / "opencode.jsonc").write_text(
            '{\n  // JSONC OpenCode config\n  "model": "openai/gpt-5.4",\n}\n',
            encoding="utf-8",
        )
        (xdg / "goose" / "config.yaml").write_text(
            "GOOSE_PROVIDER: anthropic\nGOOSE_MODEL: claude-sonnet-4-6\n",
            encoding="utf-8",
        )
        (home / ".cursor" / "cli-config.json").write_text(json.dumps({"model": "cursor-composer-2"}), encoding="utf-8")
        (home / ".continue" / "config.json").write_text(
            json.dumps({"models": [{"provider": "mistral", "model": "codestral-latest"}]}),
            encoding="utf-8",
        )
        (home / ".aider.conf.yml").write_text("model: deepseek/deepseek-chat\n", encoding="utf-8")

        # 1. OpenClaw active session detects JSON5 model & thinkingDefault without leaking secrets
        rt_oc = detect_runtime(env={"OPENCLAW_SESSION_ID": "oc-1"}, home=home)
        self.assertEqual(rt_oc["harness"], "openclaw")
        self.assertEqual(rt_oc["model"], "anthropic/claude-opus-4-6")
        self.assertEqual(rt_oc["effort"], "high")
        self.assertEqual(rt_oc["source"], "home-config")
        self.assertNotIn("secret", json.dumps(rt_oc))

        # 1b. OpenClaw agents.list default:true & active agent id precedence + inheriting global default when active agent omits model
        alt_oc = self.tmp / "alt-openclaw.json"
        alt_oc.write_text(
            "{ agents: { defaults: { model: { primary: 'global/default' } }, list: [ { id: 'custom', model: 'agent/custom' }, { id: 'inherited' }, { id: 'main', default: true, model: { primary: 'openai/gpt-5.4' } } ] } }\n",
            encoding="utf-8",
        )
        rt_oc_list = detect_runtime(env={"OPENCLAW_SESSION_ID": "s-list", "OPENCLAW_CONFIG": str(alt_oc)}, home=home)
        self.assertEqual(rt_oc_list["model"], "openai/gpt-5.4")
        rt_oc_named = detect_runtime(env={"OPENCLAW_AGENT_ID": "custom", "OPENCLAW_CONFIG": str(alt_oc)}, home=home)
        self.assertEqual(rt_oc_named["model"], "agent/custom")
        rt_oc_inh = detect_runtime(env={"OPENCLAW_AGENT_ID": "inherited", "OPENCLAW_CONFIG": str(alt_oc)}, home=home)
        self.assertEqual(rt_oc_inh["model"], "global/default")

        # Default agent without model and no global default MUST NOT borrow a sibling agent's model!
        no_def_oc = self.tmp / "no-def-openclaw.json"
        no_def_oc.write_text(
            "{ agents: { list: [ { id: 'main', default: true }, { id: 'other', model: 'other/model' } ] } }\n",
            encoding="utf-8",
        )
        rt_oc_none = detect_runtime(env={"OPENCLAW_SESSION_ID": "s-none", "OPENCLAW_CONFIG": str(no_def_oc)}, home=home)
        self.assertIsNone(rt_oc_none["model"])

        # 2. Hermes active session detects YAML provider/default model cleanly
        rt_h = detect_runtime(env={"HERMES_SESSION_ID": "h-1"}, home=home)
        self.assertEqual(rt_h["harness"], "hermes")
        self.assertEqual(rt_h["model"], "xai-oauth/grok-4.5")
        self.assertEqual(rt_h["effort"], "high")
        self.assertNotIn("secret", json.dumps(rt_h))

        # 2b. Hermes inline flow map + quoted `#` value
        flow_home = self.tmp / "flow-home"
        (flow_home / ".hermes").mkdir(parents=True)
        (flow_home / ".hermes" / "config.yaml").write_text(
            'model: { provider: "openrouter", default: "qwen/qwen3-coder#v2", effort: low } # inline map\n',
            encoding="utf-8",
        )
        rt_flow = detect_runtime(env={"HERMES_AGENT": "1"}, home=flow_home)
        self.assertEqual(rt_flow["model"], "openrouter/qwen/qwen3-coder#v2" if "/" not in "qwen/qwen3-coder#v2" else "qwen/qwen3-coder#v2")
        self.assertEqual(rt_flow["effort"], "low")

        # 2c. Hermes YAML double-quoted escapes decode properly (\u002d, \x2d) and unknown escapes return None (never mangled!)
        esc_home = self.tmp / "esc-home"
        (esc_home / ".hermes").mkdir(parents=True)
        (esc_home / ".hermes" / "config.yaml").write_text(
            'model:\n  provider: openai\n  default: "gpt\\u002d4\\x2dturbo"\n',
            encoding="utf-8",
        )
        self.assertEqual(detect_runtime(env={"HERMES_SESSION_ID": "e1"}, home=esc_home)["model"], "openai/gpt-4-turbo")

        bad_esc_home = self.tmp / "bad-esc-home"
        (bad_esc_home / ".hermes").mkdir(parents=True)
        (bad_esc_home / ".hermes" / "config.yaml").write_text(
            'model:\n  provider: openai\n  default: "gpt\\q4"\n',
            encoding="utf-8",
        )
        self.assertIsNone(detect_runtime(env={"HERMES_SESSION_ID": "e2"}, home=bad_esc_home)["model"])

        # 2d. Continue runtime detection via env + config fallback
        rt_cont = detect_runtime(env={"CONTINUE_SESSION_ID": "c1"}, home=home)
        self.assertEqual(rt_cont["harness"], "continue")
        self.assertEqual(rt_cont["model"], "mistral/codestral-latest")

        # 3. Static shell vars (API keys / *_HOME) MUST NOT falsely trigger harness detection!
        rt_static = detect_runtime(
            env={"OPENCLAW_GATEWAY_TOKEN": "tok", "OPENCLAW_HOME": str(home / ".openclaw"), "HERMES_API_KEY": "k", "HERMES_HOME": str(home / ".hermes")},
            home=home,
        )
        self.assertIsNone(rt_static["harness"])
        self.assertIsNone(rt_static["model"])

        # 4. Kimi Code, Grok CLI, Pi (PI_CODING_AGENT_DIR), OpenCode (XDG + jsonc), Goose (XDG), Aider
        self.assertEqual(detect_runtime(env={"KIMI_CODE": "1"}, home=home)["model"], "kimi-code/k3.1-pro")
        rt_grok = detect_runtime(env={"GROK_CLI": "1"}, home=home)
        self.assertEqual(rt_grok["model"], "grok-4.7-build-fast")
        self.assertEqual(rt_grok["effort"], "xhigh")
        rt_pi = detect_runtime(env={"PI_AGENT": "1", "PI_CODING_AGENT_DIR": str(pi_dir)}, home=home)
        self.assertEqual(rt_pi["model"], "xai/grok-4.6")
        self.assertEqual(rt_pi["effort"], "medium")
        self.assertEqual(
            detect_runtime(env={"OPENCODE": "1", "XDG_CONFIG_HOME": str(xdg)}, home=home, repo_root=self.tmp)["model"],
            "openai/gpt-5.4",
        )
        # OpenCode precedence: OPENCODE_CONFIG_CONTENT > OPENCODE_CONFIG_DIR > .opencode/opencode.json(c) > ancestor opencode.json(c) (even above .git) > global XDG
        ws_parent = self.tmp / "oc-workspace"
        oc_proj = ws_parent / "oc-project"
        (oc_proj / ".git").mkdir(parents=True)
        (oc_proj / "packages" / "sub").mkdir(parents=True)
        (ws_parent / "opencode.json").write_text(json.dumps({"model": "workspace/parent-model"}), encoding="utf-8")
        # Ancestor above .git is found when repo itself has no opencode.json
        self.assertEqual(
            detect_runtime(env={"OPENCODE": "1", "XDG_CONFIG_HOME": str(xdg)}, home=home, repo_root=oc_proj / "packages" / "sub")["model"],
            "workspace/parent-model",
        )
        # Repo opencode.json overrides workspace parent
        (oc_proj / "opencode.json").write_text(json.dumps({"model": "anthropic/claude-sonnet-4-6"}), encoding="utf-8")
        self.assertEqual(
            detect_runtime(env={"OPENCODE": "1", "XDG_CONFIG_HOME": str(xdg)}, home=home, repo_root=oc_proj / "packages" / "sub")["model"],
            "anthropic/claude-sonnet-4-6",
        )
        # `.opencode/opencode.json` overrides direct `opencode.json`
        (oc_proj / ".opencode").mkdir()
        (oc_proj / ".opencode" / "opencode.json").write_text(json.dumps({"model": "xai/grok-4.7"}), encoding="utf-8")
        self.assertEqual(
            detect_runtime(env={"OPENCODE": "1", "XDG_CONFIG_HOME": str(xdg)}, home=home, repo_root=oc_proj / "packages" / "sub")["model"],
            "xai/grok-4.7",
        )
        # `OPENCODE_CONFIG_DIR` overrides project `.opencode` AND directs skill discovery;
        # only strictly allowlisted model env vars expand (never arbitrary secrets like DATABASE_URL or SENTRY_DSN!)
        custom_oc_dir = self.tmp / "custom-opencode-dir"
        custom_oc_dir.mkdir()
        (custom_oc_dir / "opencode.json").write_text(json.dumps({"model": "{env:DEFAULT_MODEL}"}), encoding="utf-8")
        self.assertEqual(
            detect_runtime(
                env={"OPENCODE": "1", "OPENCODE_CONFIG_DIR": str(custom_oc_dir), "DEFAULT_MODEL": "deepseek/r2"},
                home=home,
                repo_root=oc_proj / "packages" / "sub",
            )["model"],
            "deepseek/r2",
        )
        # Unresolved `{env:...}`, non-allowlisted `{env:DATABASE_URL}` / `{env:SENTRY_DSN}`, or `{file:...}`
        # MUST NOT exfiltrate secrets, stamp literal placeholders, OR fall back to stale lower-priority config!
        self.assertIsNone(
            detect_runtime(
                env={"OPENCODE": "1", "OPENCODE_CONFIG_DIR": str(custom_oc_dir)},
                home=home,
                repo_root=oc_proj / "packages" / "sub",
            )["model"]
        )
        for hostile_tpl, hostile_env in (
            ("{env:DATABASE_URL}", {"DATABASE_URL": "postgres://user:pass@db.internal/app"}),
            ("{env:SENTRY_DSN}", {"SENTRY_DSN": "https://secret@sentry.internal/1"}),
            ("{file:/etc/hosts}", {}),
        ):
            (custom_oc_dir / "opencode.json").write_text(json.dumps({"model": hostile_tpl}), encoding="utf-8")
            rt_hostile = detect_runtime(
                env={"OPENCODE": "1", "OPENCODE_CONFIG_DIR": str(custom_oc_dir), **hostile_env},
                home=home,
                repo_root=oc_proj / "packages" / "sub",
            )
            self.assertIsNone(rt_hostile["model"], f"hostile template {hostile_tpl} leaked {rt_hostile}")
            rt_inline_hostile = detect_runtime(
                env={
                    "OPENCODE": "1",
                    "OPENAI_MODEL": "outer-generic",
                    "OPENCODE_CONFIG_CONTENT": json.dumps({"model": hostile_tpl}),
                    **hostile_env,
                },
                home=home,
                repo_root=oc_proj / "packages" / "sub",
            )
            self.assertIsNone(rt_inline_hostile["model"], f"inline hostile template {hostile_tpl} leaked {rt_inline_hostile}")

        # Effort-only higher-priority OpenCode config merges effort without hiding model in lower-priority config!
        merge_proj = self.tmp / "oc-merge-proj"
        (merge_proj / ".opencode").mkdir(parents=True)
        (merge_proj / ".opencode" / "opencode.jsonc").write_text('{"effort": "high"}\n', encoding="utf-8")
        (merge_proj / "opencode.json").write_text('{"model": "provider/actual"}\n', encoding="utf-8")
        rt_oc_merge = detect_runtime(env={"OPENCODE": "1"}, home=home, repo_root=merge_proj)
        self.assertEqual(rt_oc_merge["model"], "provider/actual")
        self.assertEqual(rt_oc_merge["effort"], "high")

        # Unresolved inline OPENCODE_CONFIG_CONTENT must NOT fall through to generic OPENAI_MODEL either!
        rt_oc_inline_unres = detect_runtime(
            env={"OPENCODE": "1", "OPENCODE_CONFIG_CONTENT": '{"model": "{env:DEFAULT_MODEL}"}', "OPENAI_MODEL": "outer"},
            home=home,
            repo_root=merge_proj,
        )
        self.assertIsNone(rt_oc_inline_unres["model"])

        # Inline, hook-stdin, AND --model override ALL preserve configured effort from lower-priority config files!
        rt_oc_inline_effort = detect_runtime(
            env={"OPENCODE": "1", "OPENCODE_CONFIG_CONTENT": '{"model": "provider/inline"}'},
            home=home,
            repo_root=merge_proj,
        )
        self.assertEqual(rt_oc_inline_effort["model"], "provider/inline")
        self.assertEqual(rt_oc_inline_effort["effort"], "high")
        rt_oc_pay_effort = detect_runtime(
            env={"OPENCODE": "1"},
            stdin_payload={"model": "provider/live"},
            home=home,
            repo_root=merge_proj,
        )
        self.assertEqual(rt_oc_pay_effort["model"], "provider/live")
        self.assertEqual(rt_oc_pay_effort["effort"], "high")
        rt_oc_ovr_effort = detect_runtime(
            env={"OPENCODE": "1"},
            model_override="provider/override",
            home=home,
            repo_root=merge_proj,
        )
        self.assertEqual(rt_oc_ovr_effort["model"], "provider/override")
        self.assertEqual(rt_oc_ovr_effort["effort"], "high")

        # OPENCODE_MODEL preserves inline effort from OPENCODE_CONFIG_CONTENT!
        rt_oc_env_effort = detect_runtime(
            env={"OPENCODE_SESSION_ID": "s", "OPENCODE_MODEL": "provider/live", "OPENCODE_CONFIG_CONTENT": '{"effort": "high"}'},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_oc_env_effort["model"], "provider/live")
        self.assertEqual(rt_oc_env_effort["effort"], "high")

        # Unresolved model in an OpenCode config FILE must ALSO block generic OPENAI_MODEL fallback!
        unres_file_proj = self.tmp / "oc-unres-file-proj"
        unres_file_proj.mkdir()
        (unres_file_proj / "opencode.json").write_text('{"model": "{file:secret}", "effort": "high"}\n', encoding="utf-8")
        rt_oc_file_unres = detect_runtime(
            env={"OPENCODE": "1", "OPENAI_MODEL": "outer"},
            home=home,
            repo_root=unres_file_proj,
        )
        self.assertIsNone(rt_oc_file_unres["model"])
        self.assertEqual(rt_oc_file_unres["effort"], "high")
        # Admin-managed / system OpenCode config & macOS MDM plists:
        # verify exact documented macOS plist domain/precedence AND runtime override over inline/project configs!
        with mock.patch("wisemem_agent.detect.sys.platform", "darwin"):
            darwin_plists, darwin_jsons = _opencode_managed_config_paths({"USER": "alice"})
            self.assertEqual(
                darwin_plists,
                [
                    Path("/Library/Managed Preferences/alice/ai.opencode.managed.plist"),
                    Path("/Library/Managed Preferences/ai.opencode.managed.plist"),
                ],
            )
            self.assertEqual(
                darwin_jsons,
                [
                    Path("/Library/Application Support/opencode/opencode.jsonc"),
                    Path("/Library/Application Support/opencode/opencode.json"),
                ],
            )

        managed_dir = self.tmp / "managed-opencode"
        managed_dir.mkdir()
        (managed_dir / "opencode.json").write_text('{"model": "enterprise/managed-json", "effort": "high"}\n', encoding="utf-8")
        machine_plist = managed_dir / "machine.plist"
        user_plist = managed_dir / "user.plist"
        machine_plist.write_bytes(plistlib.dumps({"model": "mdm/machine-model", "effort": "xhigh"}))
        user_plist.write_bytes(plistlib.dumps({"model": "mdm/user-model"}))
        with mock.patch(
            "wisemem_agent.detect._opencode_managed_config_paths",
            return_value=([user_plist, machine_plist], [managed_dir / "opencode.jsonc", managed_dir / "opencode.json"]),
        ):
            rt_oc_managed = detect_runtime(
                env={"OPENCODE": "1", "OPENCODE_CONFIG_CONTENT": '{"model": "inline/ignored"}'},
                home=home,
                repo_root=oc_proj / "packages" / "sub",
            )
            # User-specific MDM plist beats machine plist, which beats managed JSON & inline config!
            self.assertEqual(rt_oc_managed["model"], "mdm/user-model")
            self.assertEqual(rt_oc_managed["effort"], "xhigh")
            self.assertEqual(rt_oc_managed["source"], "home-config")

        disc_custom_oc = discover_agents(repo_root=oc_proj, home=home, env={"OPENCODE_CONFIG_DIR": str(custom_oc_dir)}, path_env="")
        oc_entry = next(a for a in disc_custom_oc["agents"] if a["id"] == "opencode")
        self.assertEqual(oc_entry["global_skill_dir"], str(custom_oc_dir / "skills"))

        # `OPENCODE_CONFIG_CONTENT` inline env overrides everything — even when unrelated `*_MODEL` or `CLAUDE_CODE_*` config vars are set!
        rt_conflict = detect_runtime(
            env={
                "OPENCODE": "1",
                "CLAUDE_CODE_EFFORT_LEVEL": "high",
                "GROK_MODEL": "grok-4",
                "CODEX_MODEL": "gpt-stale",
                "OPENCODE_CONFIG_CONTENT": '{"model": "inline/override"}',
                "XDG_CONFIG_HOME": str(xdg),
            },
            home=home,
            repo_root=oc_proj / "packages" / "sub",
        )
        self.assertEqual(rt_conflict["harness"], "opencode")
        self.assertEqual(rt_conflict["model"], "inline/override")

        # Hook payload harness MUST beat Pass-2 model-only hints AND inherited parent CLI session markers!
        rt_pay_beats_hint = detect_runtime(
            env={"CODEX_MODEL": "stale-codex-model"},
            stdin_payload={"hook_event_name": "BeforeAgent"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_pay_beats_hint["harness"], "gemini-cli")
        self.assertIsNone(rt_pay_beats_hint["model"])

        rt_pay_beats_inherited_cli = detect_runtime(
            env={"CODEX_THREAD_ID": "outer-thread", "CODEX_MODEL": "gpt-outer", "OPENAI_MODEL": "gpt-outer-generic"},
            stdin_payload={"hook_event_name": "BeforeAgent"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_pay_beats_inherited_cli["harness"], "gemini-cli")
        self.assertIsNone(rt_pay_beats_inherited_cli["model"])

        # Explicit payload harness (e.g. codex) inside another harness (CLAUDECODE=1) keeps its OWN env model & effort,
        # never leaks generic OPENAI_MODEL across a switched harness, preserves payload effort over env effort,
        # and resolves CURSOR_MODEL / ANTIGRAVITY_MODEL when env_harness is None!
        rt_inner_codex = detect_runtime(
            env={"CLAUDECODE": "1", "CLAUDE_MODEL": "claude-outer", "CODEX_MODEL": "gpt-inner", "CODEX_REASONING_EFFORT": "high"},
            stdin_payload={"harness": "codex"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_inner_codex["harness"], "codex")
        self.assertEqual(rt_inner_codex["model"], "gpt-inner")
        self.assertEqual(rt_inner_codex["effort"], "high")
        self.assertEqual(rt_inner_codex["source"], "env")

        rt_no_generic_leak = detect_runtime(
            env={"GEMINI_CLI": "1", "OPENAI_MODEL": "outer-openai"},
            stdin_payload={"harness": "codex"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_no_generic_leak["harness"], "codex")
        self.assertIsNone(rt_no_generic_leak["model"])

        rt_cursor_pay = detect_runtime(
            env={"CURSOR_MODEL": "cursor-inner"},
            stdin_payload={"harness": "cursor"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_cursor_pay["model"], "cursor-inner")

        rt_agy_pay = detect_runtime(
            env={"ANTIGRAVITY_MODEL": "neon-inner"},
            stdin_payload={"harness": "antigravity"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_agy_pay["model"], "neon-inner")

        rt_pay_effort = detect_runtime(
            env={"CODEX_MODEL": "gpt-inner", "CODEX_REASONING_EFFORT": "low"},
            stdin_payload={"harness": "codex", "effort": "high"},
            home=home,
            allow_home_config=False,
        )
        self.assertEqual(rt_pay_effort["model"], "gpt-inner")
        self.assertEqual(rt_pay_effort["effort"], "high")
        self.assertEqual(
            detect_runtime(env={"GOOSE_SESSION_ID": "g1", "XDG_CONFIG_HOME": str(xdg)}, home=home)["model"],
            "anthropic/claude-sonnet-4-6",
        )
        self.assertEqual(detect_runtime(env={"AIDER_MODEL": "ollama/qwen3"}, home=home)["model"], "ollama/qwen3")

        # 5. Generic model env vars cover any local / open-weights / future agent AND override config fallback when a harness is active!
        rt_ollama = detect_runtime(env={"OLLAMA_MODEL": "qwen3-coder:32b"}, home=home)
        self.assertIsNone(rt_ollama["harness"])
        self.assertEqual(rt_ollama["model"], "qwen3-coder:32b")
        self.assertEqual(rt_ollama["source"], "env")

        rt_or = detect_runtime(env={"OPENROUTER_MODEL": "deepseek/deepseek-r1"}, home=home)
        self.assertEqual(rt_or["model"], "deepseek/deepseek-r1")

        rt_oc_or = detect_runtime(
            env={"OPENCODE": "1", "OPENROUTER_MODEL": "provider/actual", "XDG_CONFIG_HOME": str(xdg)},
            home=home,
            repo_root=oc_proj / "packages" / "sub",
            allow_home_config=True,
        )
        self.assertEqual(rt_oc_or["harness"], "opencode")
        self.assertEqual(rt_oc_or["model"], "provider/actual")
        self.assertEqual(rt_oc_or["source"], "env")

        # 6. `discover_agents` reports all installed OSS harnesses & their configured models
        disc = discover_agents(
            repo_root=self.tmp,
            home=home,
            env={"XDG_CONFIG_HOME": str(xdg), "PI_CODING_AGENT_DIR": str(pi_dir)},
            path_env="",
        )
        by_id = {a["id"]: a for a in disc["agents"]}
        self.assertEqual(by_id["openclaw"]["configured_model"], "anthropic/claude-opus-4-6")
        self.assertEqual(by_id["hermes"]["configured_model"], "xai-oauth/grok-4.5")
        self.assertEqual(by_id["pi"]["configured_model"], "xai/grok-4.6")
        self.assertEqual(by_id["opencode"]["configured_model"], "openai/gpt-5.4")
        self.assertEqual(by_id["goose"]["configured_model"], "anthropic/claude-sonnet-4-6")
        self.assertEqual(by_id["kimi-code"]["configured_model"], "kimi-code/k3.1-pro")
        self.assertEqual(by_id["grok"]["configured_model"], "grok-4.7-build-fast")
        self.assertEqual(by_id["cursor"]["configured_model"], "cursor-composer-2")
        self.assertEqual(by_id["continue"]["configured_model"], "mistral/codestral-latest")
        self.assertEqual(by_id["aider"]["configured_model"], "deepseek/deepseek-chat")

    def test_write_skill_file_idempotent_no_duplicate_frontmatter_and_safety(self) -> None:
        skills_root = self.tmp / "skills"
        skills_root.mkdir()

        # 1. Create SKILL.md via write_skill_md
        doc_v1 = build_skill_md(store="sim-log")
        r1 = write_skill_md(skills_root, doc_v1)
        self.assertTrue(r1["changed"])
        self.assertEqual(r1["action"], "created")
        skill_path = skills_root / "wisemem" / "SKILL.md"
        text1 = skill_path.read_text(encoding="utf-8")
        self.assertEqual(text1.splitlines().count("---"), 2)

        # 2. Re-write identical content -> unchanged, zero frontmatter duplication!
        r2 = write_skill_md(skills_root, doc_v1)
        self.assertFalse(r2["changed"])
        self.assertEqual(r2["action"], "unchanged")
        self.assertEqual(skill_path.read_text(encoding="utf-8").splitlines().count("---"), 2)

        # 3. Add custom frontmatter fields (license, compatibility) AND custom trailing notes, then update store ->
        #    ALL custom frontmatter AND trailing notes are preserved, and frontmatter is NEVER duplicated!
        customized = text1.replace(
            "name: wisemem\n",
            "name: wisemem\nlicense: MIT\ncompatibility: openclaw>=2.0\n",
            1,
        ) + "\n## Team Notes\nKeep this note.\n"
        skill_path.write_text(customized, encoding="utf-8")
        doc_v2 = build_skill_md(store="custom-log")
        r3 = write_skill_md(skills_root, doc_v2)
        self.assertTrue(r3["changed"])
        self.assertEqual(r3["action"], "updated")
        text3 = skill_path.read_text(encoding="utf-8")
        self.assertEqual(text3.splitlines().count("---"), 2)
        self.assertIn("license: MIT", text3)
        self.assertIn("compatibility: openclaw>=2.0", text3)
        self.assertIn("--store custom-log", text3)
        self.assertIn("## Team Notes\nKeep this note.", text3)

        # 4. Different custom skill embedding wisemem markers preserves its own frontmatter name!
        custom_skill = self.tmp / "other-SKILL.md"
        custom_skill.write_text(
            "---\nname: my-team-skill\ndescription: custom\n---\n\n<!-- wisemem:start -->\nold\n<!-- wisemem:end -->\n",
            encoding="utf-8",
        )
        r4 = write_skill_file(custom_skill, doc_v1)
        self.assertTrue(r4["changed"])
        c_text = custom_skill.read_text(encoding="utf-8")
        self.assertIn("name: my-team-skill", c_text)
        self.assertNotIn("name: wisemem", c_text)
        self.assertEqual(c_text.splitlines().count("---"), 2)

        # 5. Unrelated existing file with NO wisemem markers is refused cleanly (never clobbered!)
        unrelated = self.tmp / "unrelated-SKILL.md"
        unrelated.write_text("---\nname: important\n---\nDo not overwrite me.\n", encoding="utf-8")
        with self.assertRaisesRegex(sim.SimError, "without wisemem markers"):
            write_skill_file(unrelated, doc_v1)

        # 6. Symlinked SKILL.md refused cleanly
        sym_skill = self.tmp / "sym-SKILL.md"
        os.symlink(skill_path, sym_skill)
        with self.assertRaisesRegex(sim.SimError, "symbolic link"):
            write_skill_file(sym_skill, doc_v1)

        # 7. CLI `hook-config --target skill-md --write` uses write_skill_file cleanly (idempotent, no dup frontmatter)
        cli_skill = self.tmp / "cli-SKILL.md"
        with contextlib.redirect_stdout(io.StringIO()) as out1:
            rc1 = agent_cli.main(["--store", "sim-log", "hook-config", "--target", "skill-md", "--write", str(cli_skill)])
        self.assertEqual(rc1, 0)
        self.assertEqual(json.loads(out1.getvalue())["action"], "created")
        with contextlib.redirect_stdout(io.StringIO()) as out2:
            rc2 = agent_cli.main(["--store", "sim-log", "hook-config", "--target", "skill-md", "--write", str(cli_skill)])
        self.assertEqual(rc2, 0)
        self.assertFalse(json.loads(out2.getvalue())["changed"])
        self.assertEqual(cli_skill.read_text(encoding="utf-8").splitlines().count("---"), 2)

    def test_init_auto_wires_openclaw_hermes_pi_opencode_goose_and_cross_harness_switch(self) -> None:
        home = self.tmp / "home"
        xdg = self.tmp / "xdg"
        repo = self.tmp / "repo"
        (repo / "src").mkdir(parents=True)
        (repo / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        for d in (
            home / ".openclaw",
            home / ".hermes",
            home / ".pi" / "agent",
            xdg / "opencode",
            xdg / "goose",
        ):
            d.mkdir(parents=True)
        (home / ".openclaw" / "openclaw.json").write_text(
            "{ agents: { defaults: { model: { primary: 'anthropic/claude-opus-4-6' } } } }\n",
            encoding="utf-8",
        )
        (home / ".hermes" / "config.yaml").write_text("model:\n  provider: xai\n  default: grok-4.5\n", encoding="utf-8")
        env = {"XDG_CONFIG_HOME": str(xdg)}

        # Dry-run writes nothing
        dry = init_agent_integrations(repo_root=repo, home=home, env=env, path_env="", scope="both", apply=False)
        self.assertFalse(dry["applied"])
        self.assertFalse((home / ".openclaw" / "skills" / "wisemem" / "SKILL.md").exists())
        self.assertFalse((home / ".hermes" / "skills" / "wisemem" / "SKILL.md").exists())

        # Apply wires SKILL.md for all 5 skill-first harnesses + universal repo AGENTS.md
        applied = init_agent_integrations(repo_root=repo, home=home, env=env, path_env="", scope="both", apply=True)
        self.assertTrue(applied["applied"])
        for skill_file in (
            home / ".openclaw" / "skills" / "wisemem" / "SKILL.md",
            home / ".hermes" / "skills" / "wisemem" / "SKILL.md",
            home / ".pi" / "agent" / "skills" / "wisemem" / "SKILL.md",
            xdg / "opencode" / "skills" / "wisemem" / "SKILL.md",
            xdg / "goose" / "skills" / "wisemem" / "SKILL.md",
        ):
            self.assertTrue(skill_file.is_file(), f"missing {skill_file}")
            self.assertEqual(skill_file.read_text(encoding="utf-8").splitlines().count("---"), 2)

        # Re-running apply is 100% idempotent
        again = init_agent_integrations(repo_root=repo, home=home, env=env, path_env="", scope="both", apply=True)
        self.assertTrue(all(not a["changed"] for a in again["actions"]))

        # Discover reports 0 unwired installed agents and all 5 skills wired
        disc = discover_agents(repo_root=repo, home=home, env=env, path_env="")
        self.assertEqual(disc["unwired_installed_agents"], [])
        self.assertIn("openclaw", format_discover_text(disc))
        self.assertIn("hermes", format_discover_text(disc))

        # End-to-end cross-harness model switch: record under OpenClaw, switch to Hermes -> auto-detected!
        store = repo / "sim-log"
        base_xml = self.tmp / "base.xml"
        after_xml = self.tmp / "after.xml"
        base_xml.write_text(_junit_xml([("t", "test_one", "fail")]), encoding="utf-8")
        after_xml.write_text(_junit_xml([("t", "test_one", "pass")]), encoding="utf-8")
        os.utime(after_xml, (1796947300, 1796947300))

        rt_openclaw = detect_runtime(env={"OPENCLAW_SESSION_ID": "s1"}, home=home)
        rt_hermes = detect_runtime(env={"HERMES_SESSION_ID": "s2"}, home=home)
        with mock.patch("wisemem.core.utc", return_value="2026-12-10T23:01:00Z"):
            att = sim.predict(store, problem="oc-fix", what="Fix app", files=["src/app.py"], predicted=["t::test_one"])
            record_measurement(store, att["id"], results=after_xml, baseline=base_xml, fmt="junit", kept=True, benchmark="unit", runtime=rt_openclaw)

        # Under OpenClaw -> silent (0 bytes)
        self.assertEqual(session_start(store, runtime=rt_openclaw)["context"], "")
        self.assertEqual(pre_edit(store, files=["src/app.py"], repo_root=repo, runtime=rt_openclaw)["context"], "")

        # Under Hermes -> automatic model-switch alert with ZERO manual flags!
        ss_h = session_start(store, runtime=rt_hermes)
        self.assertTrue(ss_h["model_switch_detected"])
        self.assertIn("anthropic/claude-opus-4-6", ss_h["context"])
        self.assertIn("xai/grok-4.5", ss_h["context"])
        pe_h = pre_edit(store, files=["src/app.py"], repo_root=repo, runtime=rt_hermes)
        self.assertIn("MODEL-DRIFT", pe_h["context"])


        # Fresh binary-only installs (config dirs do NOT exist yet) get wired cleanly,
        # while a symlinked harness config dir reports an explicit `skipped` action (never silently dropped!).
        fresh_home = self.tmp / "fresh-home"
        fresh_home.mkdir()
        fake_bin = self.tmp / "fake-bin"
        fake_bin.mkdir()
        for tool_name in ("openclaw", "hermes", "pi"):
            exe = fake_bin / tool_name
            exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(exe, 0o755)
        # Make ~/.hermes a symlink to verify explicit skipped status instead of silent drop or write-through
        sym_target = self.tmp / "sym-hermes-target"
        sym_target.mkdir()
        os.symlink(sym_target, fresh_home / ".hermes")

        fresh_res = init_agent_integrations(
            repo_root=repo,
            home=fresh_home,
            env={},
            path_env=str(fake_bin),
            scope="global",
            apply=True,
        )
        by_target = {a["target"]: a for a in fresh_res["actions"]}
        self.assertEqual(by_target["openclaw"]["status"], "created")
        self.assertTrue((fresh_home / ".openclaw" / "skills" / "wisemem" / "SKILL.md").is_file())
        self.assertEqual(by_target["pi"]["status"], "created")
        self.assertTrue((fresh_home / ".pi" / "agent" / "skills" / "wisemem" / "SKILL.md").is_file())
        self.assertEqual(by_target["hermes"]["status"], "skipped")
        self.assertIn("symbolic link", by_target["hermes"]["reason"])
        self.assertFalse((sym_target / "skills").exists())

        # Symlinked ANCESTOR (e.g. ~/.config -> elsewhere, where ~/.config/goose/skills exists) MUST also skip cleanly instead of aborting!
        real_cfg = self.tmp / "real-xdg-config"
        (real_cfg / "goose" / "skills").mkdir(parents=True)
        os.symlink(real_cfg, fresh_home / ".config")
        goose_bin = fake_bin / "goose"
        goose_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(goose_bin, 0o755)
        anc_res = init_agent_integrations(
            repo_root=repo,
            home=fresh_home,
            env={},
            path_env=str(fake_bin),
            scope="global",
            apply=True,
        )
        anc_by_target = {a["target"]: a for a in anc_res["actions"]}
        self.assertEqual(anc_by_target["goose"]["status"], "skipped")
        self.assertIn("symbolic link", anc_by_target["goose"]["reason"])
        self.assertFalse((real_cfg / "goose" / "skills" / "wisemem").exists())


if __name__ == "__main__":
    unittest.main()
