"""Hermes Agent standalone plugin for Self-Improvement Memory (SIM).

Coexists cleanly with conversational memory providers (e.g., OpenViking):
  - OpenViking/native memory owns general conversational facts & recall.
  - This SIM plugin owns ONLY the harness/skill self-improvement ledger
    (`$HERMES_HOME/sim/`), recording skill lifecycle mutations with
    model/provider/profile provenance into quarantine until objectively
    verified, and exposing `sim_*` tools so Hermes can read verified SIM
    before patching skills or workflows.

Uses only stdlib + `sim_memory` (imported from installed package or sibling
repo path) and never raises unhandled exceptions into Hermes hook dispatch.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)


def _ensure_sim_importable() -> None:
    try:
        import sim_memory  # noqa: F401
        return
    except ImportError:
        pass
    candidates = [
        Path(__file__).resolve().parents[2] / "src",
        Path.home() / "projects" / "self-improvement-memory" / "src",
        Path.home() / "agent-hermes" / "repos" / "self-improvement-memory" / "src",
    ]
    for cand in candidates:
        if (cand / "sim_memory").is_dir() and str(cand) not in sys.path:
            sys.path.insert(0, str(cand))
            return


def _hermes_sim_store_dir(ctx: Any) -> Path:
    custom = None
    try:
        custom = ctx.get_config("store_dir", None)
    except Exception:
        custom = None
    if custom:
        return Path(str(custom)).expanduser().resolve()
    hermes_home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser().resolve()
    return hermes_home / "sim"


def _active_model_info() -> tuple[str, str]:
    """Best-effort read of active Hermes model/provider without touching secrets."""
    hermes_home = Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser()
    cfg_path = hermes_home / "config.yaml"
    model = os.environ.get("HERMES_MODEL", "")
    provider = os.environ.get("HERMES_PROVIDER", "")
    if model and provider:
        return model, provider
    try:
        import yaml  # type: ignore

        if cfg_path.is_file():
            cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            m_cfg = cfg.get("model") or {}
            if isinstance(m_cfg, dict):
                model = model or str(m_cfg.get("default") or "")
                provider = provider or str(m_cfg.get("provider") or "")
    except Exception:
        pass
    return model, provider


def register(ctx: Any) -> None:
    """Register SIM tools, lifecycle observers, and frozen session prompt section."""
    _ensure_sim_importable()
    from sim_memory.core import SIMStore
    from sim_memory.mcp_server import handle_tool_call

    store_dir = _hermes_sim_store_dir(ctx)
    profile = getattr(ctx, "profile_name", "default")
    store = SIMStore(store_dir, public_safe=True, lock_timeout=2.0)
    try:
        model, provider = _active_model_info()
        store.init(domain="hermes_skills", benchmark=f"hermes:{profile}", model=model, provider=provider)
    except Exception as exc:
        logger.warning("sim-memory plugin init failed (non-fatal): %s", exc)
        return

    # 1. Bounded, frozen-at-session-start SIM notice (does not mutate mid-session).
    def _render_section(session_info: Mapping[str, Any]) -> str:
        try:
            audit = store.audit()
            if audit["problems_count"] == 0 and audit["active_directives"] == 0 and audit["quarantined_count"] == 0:
                return ""
            lines = [
                "## Self-Improvement Memory (SIM)",
                f"Store: {store_dir} | verified_problems={audit['problems_count']} "
                f"accepted_attempts={audit['attempts_accepted']} "
                f"pending_proposals={len(audit['pending_proposals'])} "
                f"quarantined={audit['quarantined_count']} "
                f"directives={audit['active_directives']}",
                "Before editing or patching any skill/prompt/workflow harness, call `sim_read_context` to inspect "
                "prior diagnoses, rationales, predicted vs observed outcomes, and model provenance.",
            ]
            return "\n".join(lines)
        except Exception:
            return ""

    if hasattr(ctx, "register_system_prompt_section"):
        try:
            ctx.register_system_prompt_section(
                "sim_memory_status",
                _render_section,
                position="after_memory",
                max_chars=1200,
            )
        except Exception as exc:
            logger.debug("sim-memory could not register system prompt section: %s", exc)

    # 2. Observer hooks: record skill lifecycle events into quarantine with provenance & dedup.
    session_models: dict[str, tuple[str, str]] = {}

    def _on_session_start(**kwargs: Any) -> None:
        try:
            sid = str(kwargs.get("session_id") or "")
            model = str(kwargs.get("model") or "")
            provider = str(kwargs.get("provider") or "")
            if sid and (model or provider):
                session_models[sid] = (model, provider)
                if len(session_models) > 256:
                    session_models.pop(next(iter(session_models)))
        except Exception:
            pass

    def _on_skill_lifecycle(**kwargs: Any) -> None:
        try:
            action = str(kwargs.get("action") or "unknown")
            skill_name = str(kwargs.get("skill_name") or "unknown")
            sid = str(kwargs.get("session_id") or "")
            if action not in ("create", "edit", "patch", "delete", "archive", "restore", "consolidate"):
                return
            model, provider = session_models.get(sid) or _active_model_info()
            event_payload = {
                "action": action,
                "skill_name": skill_name,
                "session_id": sid,
                "use_count": kwargs.get("use_count"),
                "reuse_after_patch": kwargs.get("reuse_after_patch"),
                "model": model,
                "provider": provider,
                "profile": profile,
            }
            ev_sha = hashlib.sha256(
                json.dumps(event_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()
            store.add_quarantine_item(
                kind="hermes_skill_lifecycle",
                summary=f"Hermes skill '{skill_name}' {action} (model={model or '-'}, provider={provider or '-'})",
                source=f"hermes_hook:on_skill_lifecycle:{skill_name}",
                source_sha256=ev_sha,
                problem_hint=f"skill:{skill_name}",
                provenance=event_payload,
            )
        except Exception as exc:
            logger.debug("sim-memory on_skill_lifecycle observer failed: %s", exc)

    ctx.register_hook("on_session_start", _on_session_start)
    ctx.register_hook("on_skill_lifecycle", _on_skill_lifecycle)

    # 3. Native Hermes tools backed by canonical SIMStore.
    def _make_handler(tool_name: str):
        def _handler(args: dict[str, Any], **_kwargs: Any) -> str:
            merged = dict(args or {})
            merged.setdefault("store_dir", str(store_dir))
            try:
                res = handle_tool_call(tool_name, merged)
                return json.dumps(res, indent=2, sort_keys=True, ensure_ascii=False)
            except Exception as exc:
                return json.dumps({"error": str(exc)}, ensure_ascii=False)
        return _handler

    tool_specs = [
        (
            "sim_read_context",
            "Read verified Self-Improvement Memory (SIM) ledger + Appendix D.2 decision rules before editing skills/harnesses.",
            {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["paper", "full", "audit"], "default": "paper"},
                    "store_dir": {"type": "string"},
                    "include_directives": {"type": "boolean", "default": True},
                },
            },
        ),
        (
            "sim_propose",
            "Pre-commit a falsifiable hypothesis envelope before running an eval or skill/harness test.",
            {
                "type": "object",
                "required": ["what", "predicted", "benchmark_id", "evaluator_id", "candidate_ref"],
                "properties": {
                    "problem_id": {"type": "string"},
                    "problem_name": {"type": "string"},
                    "what": {"type": "string"},
                    "files": {"type": "array", "items": {"type": "string"}},
                    "predicted": {"type": "array", "items": {"type": "string"}},
                    "benchmark_id": {"type": "string"},
                    "evaluator_id": {"type": "string"},
                    "candidate_ref": {"type": "string"},
                    "baseline_ref": {"type": "string"},
                    "patch_sha256": {"type": "string"},
                    "round_num": {"type": "integer", "default": 1},
                    "domain": {"type": "string"},
                    "model": {"type": "string"},
                    "provider": {"type": "string"},
                    "harness": {"type": "string"},
                    "supersedes_attempt_uuid": {"type": "string"},
                    "store_dir": {"type": "string"},
                },
            },
        ),
        (
            "sim_ingest_eval",
            "Ingest an objective evaluator artifact (replay-pack, workflow-replay, pytest-junit, eval-json) against a pre-committed proposal_id.",
            {
                "type": "object",
                "required": ["proposal_id", "format", "artifact_path"],
                "properties": {
                    "proposal_id": {"type": "string"},
                    "format": {"type": "string", "enum": ["replay-pack", "workflow-replay", "pytest-junit", "eval-json"]},
                    "artifact_path": {"type": "string"},
                    "baseline_artifact_path": {"type": "string"},
                    "accepted": {"type": "boolean", "default": True},
                    "benchmark_id": {"type": "string"},
                    "evaluator_id": {"type": "string"},
                    "candidate_ref": {"type": "string"},
                    "baseline_ref": {"type": "string"},
                    "candidate_content_sha256": {"type": "string"},
                    "corpus_sha256": {"type": "string"},
                    "baseline_corpus_sha256": {"type": "string"},
                    "pass_threshold": {"type": "number", "default": 0.8},
                    "regression_drop_threshold": {"type": "number", "default": 0.2},
                    "domain": {"type": "string"},
                    "model": {"type": "string"},
                    "provider": {"type": "string"},
                    "harness": {"type": "string"},
                    "store_dir": {"type": "string"},
                },
            },
        ),
        (
            "sim_carry",
            "Carry a verified SIM ledger into a target model or benchmark store with provenance and re-verification flags.",
            {
                "type": "object",
                "required": ["dest_store_dir", "into_domain", "into_benchmark", "into_model"],
                "properties": {
                    "dest_store_dir": {"type": "string"},
                    "into_domain": {"type": "string"},
                    "into_benchmark": {"type": "string"},
                    "into_model": {"type": "string"},
                    "into_provider": {"type": "string"},
                    "store_dir": {"type": "string"},
                },
            },
        ),
        (
            "sim_audit",
            "Inspect SIM ledger health, pending proposals, unresolved predictions, and quarantined skill mutations.",
            {"type": "object", "properties": {"store_dir": {"type": "string"}}},
        ),
        (
            "sim_directive_list",
            "List compact operational directives (facts, preferences, constraints, decoys).",
            {"type": "object", "properties": {"scope": {"type": "string"}, "store_dir": {"type": "string"}}},
        ),
        (
            "sim_directive_set",
            "Record or supersede a compact operational directive.",
            {
                "type": "object",
                "required": ["scope", "category", "summary", "source"],
                "properties": {
                    "scope": {"type": "string"},
                    "category": {"type": "string", "enum": ["fact", "preference", "constraint", "decoy"]},
                    "summary": {"type": "string"},
                    "source": {"type": "string"},
                    "supersedes": {"type": "string"},
                    "store_dir": {"type": "string"},
                },
            },
        ),
    ]

    for tname, tdesc, tschema in tool_specs:
        try:
            ctx.register_tool(
                name=tname,
                toolset="sim_memory",
                schema={"name": tname, "description": tdesc, "parameters": tschema},
                handler=_make_handler(tname),
                description=tdesc,
            )
        except Exception as exc:
            logger.warning("sim-memory failed to register tool %s: %s", tname, exc)
