"""Zero-dependency stdio JSON-RPC 2.0 MCP server (`sim-mem-mcp`) for SIM.

Exposes explicit canonical workspace/store routing on every tool call so
multiple concurrent agents (Claude Code, Codex, Antigravity, Hermes, OpenClaw)
never silently read or write the wrong project store.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .core import SIMError, SIMStore, resolve_store_dir
from .ingesters import (
    parse_eval_json,
    parse_pytest_junit,
    parse_replay_pack_results,
    parse_workflow_decision_replay,
)

SERVER_INFO = {"name": "sim-memory", "version": "0.1.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "sim_read_context",
        "description": (
            "Read verified Self-Improvement Memory (SIM) context + Appendix D.2 rules for a canonical "
            "workspace or store before editing prompts, harnesses, replay packs, skills, or hooks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string", "description": "Canonical project directory (resolves git common-dir/.sim)"},
                "store_dir": {"type": "string", "description": "Explicit SIM store path (overrides workspace)"},
                "mode": {"type": "string", "enum": ["paper", "full", "audit"], "default": "paper"},
                "max_chars": {"type": "integer", "default": 24000},
                "include_directives": {"type": "boolean", "default": True},
                "directive_scope": {"type": "string"},
            },
        },
    },
    {
        "name": "sim_propose",
        "description": (
            "Commit an immutable pre-evaluation hypothesis envelope BEFORE running tests/replays. "
            "Requires problem_id or problem_name, rationale, relative files, and predicted case/test IDs."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["what", "predicted", "benchmark_id", "evaluator_id", "candidate_ref"],
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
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
            },
        },
    },
    {
        "name": "sim_ingest_eval",
        "description": (
            "Ingest an objective evaluator artifact (replay-pack, workflow-replay, pytest-junit, eval-json) "
            "against a pre-committed proposal_id. Invalid or non-comparable runs route to quarantine.json."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["proposal_id", "format", "artifact_path"],
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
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
            },
        },
    },
    {
        "name": "sim_carry",
        "description": "Carry a verified SIM ledger into a target model or benchmark store with provenance & re-verification flags.",
        "inputSchema": {
            "type": "object",
            "required": ["dest_store_dir", "into_domain", "into_benchmark", "into_model"],
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
                "dest_store_dir": {"type": "string"},
                "into_domain": {"type": "string"},
                "into_benchmark": {"type": "string"},
                "into_model": {"type": "string"},
                "into_provider": {"type": "string"},
            },
        },
    },
    {
        "name": "sim_audit",
        "description": "Audit SIM ledger integrity, pending proposals, regressions, unresolved predictions, and directive budget.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "sim_directive_list",
        "description": "List compact operational facts/preferences/constraints/decoys (strictly separate from SIM ledger).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
                "scope": {"type": "string"},
                "active_only": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "sim_directive_set",
        "description": "Record or supersede a compact operational directive (fact, preference, constraint, or decoy).",
        "inputSchema": {
            "type": "object",
            "required": ["scope", "category", "summary", "source"],
            "properties": {
                "workspace": {"type": "string"},
                "store_dir": {"type": "string"},
                "scope": {"type": "string"},
                "category": {"type": "string", "enum": ["fact", "preference", "constraint", "decoy"]},
                "summary": {"type": "string"},
                "source": {"type": "string"},
                "supersedes": {"type": "string"},
            },
        },
    },
]


def _resolve_store(args: dict[str, Any]) -> SIMStore:
    store_dir = resolve_store_dir(
        explicit_store=args.get("store_dir"),
        workspace=args.get("workspace"),
    )
    return SIMStore(store_dir, public_safe=True)


def handle_tool_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    store = _resolve_store(args)
    if name == "sim_read_context":
        store.init()
        rendered = store.render(
            mode=args.get("mode", "paper"),
            max_chars=int(args.get("max_chars", 24000)),
        )
        payload: dict[str, Any] = {"store_dir": str(store.store_dir), **rendered}
        if args.get("include_directives", True):
            payload["directives"] = store.list_directives(scope=args.get("directive_scope"), active_only=True)
        return payload

    if name == "sim_propose":
        store.init()
        return store.propose(
            problem_id=args.get("problem_id"),
            problem_name=args.get("problem_name"),
            what=args["what"],
            files=args.get("files") or [],
            predicted=args["predicted"],
            benchmark_id=args["benchmark_id"],
            evaluator_id=args["evaluator_id"],
            candidate_ref=args["candidate_ref"],
            baseline_ref=args.get("baseline_ref", ""),
            patch_sha256=args.get("patch_sha256", ""),
            round_num=int(args.get("round_num", 1)),
            domain=args.get("domain", ""),
            model=args.get("model", ""),
            provider=args.get("provider", ""),
            harness=args.get("harness", ""),
            supersedes_attempt_uuid=args.get("supersedes_attempt_uuid"),
        )

    if name == "sim_ingest_eval":
        fmt = args["format"]
        art = args["artifact_path"]
        base = args.get("baseline_artifact_path")
        if fmt == "replay-pack":
            outcome = parse_replay_pack_results(
                art,
                baseline_path=base,
                candidate_content_sha256=args.get("candidate_content_sha256", ""),
                model=args.get("model", ""),
                provider=args.get("provider", ""),
                domain=args.get("domain", "voice_replay"),
                harness=args.get("harness", "skysay_replay_pack"),
            )
        elif fmt == "workflow-replay":
            outcome = parse_workflow_decision_replay(
                art,
                benchmark_id=args.get("benchmark_id", "workflow_decision_replay"),
                candidate_ref=args.get("candidate_ref", ""),
                baseline_ref=args.get("baseline_ref", ""),
                corpus_sha256=args.get("corpus_sha256", ""),
                baseline_corpus_sha256=args.get("baseline_corpus_sha256", ""),
                baseline_path=base,
                pass_threshold=float(args.get("pass_threshold", 0.8)),
                regression_drop_threshold=float(args.get("regression_drop_threshold", 0.2)),
                provider=args.get("provider", "google"),
                domain=args.get("domain", "workflow_decision"),
                harness=args.get("harness", "workflow_decision_replay"),
            )
        elif fmt == "pytest-junit":
            outcome = parse_pytest_junit(
                art,
                benchmark_id=args["benchmark_id"],
                candidate_ref=args["candidate_ref"],
                baseline_ref=args.get("baseline_ref", ""),
                baseline_xml_path=base,
                evaluator_id=args.get("evaluator_id", "pytest.junit"),
                model=args.get("model", ""),
                provider=args.get("provider", ""),
                domain=args.get("domain", "coding"),
                harness=args.get("harness", ""),
            )
        elif fmt == "eval-json":
            outcome = parse_eval_json(art, baseline_path=base)
        else:
            raise SIMError(f"unsupported format: {fmt!r}")
        return store.record_evaluated_outcome(
            proposal_id=args["proposal_id"],
            outcome=outcome,
            accepted=bool(args.get("accepted", True)),
        )

    if name == "sim_carry":
        dst = SIMStore(Path(args["dest_store_dir"]).expanduser().resolve(), public_safe=store.public_safe)
        return store.carry_to(
            dst,
            into_domain=args["into_domain"],
            into_benchmark=args["into_benchmark"],
            into_model=args["into_model"],
            into_provider=args.get("into_provider", ""),
        )

    if name == "sim_audit":
        store.init()
        return {"store_dir": str(store.store_dir), **store.audit()}

    if name == "sim_directive_list":
        store.init()
        rows = store.list_directives(scope=args.get("scope"), active_only=bool(args.get("active_only", True)))
        return {"store_dir": str(store.store_dir), "count": len(rows), "directives": rows}

    if name == "sim_directive_set":
        store.init()
        return store.upsert_directive(
            scope=args["scope"],
            category=args["category"],
            summary=args["summary"],
            source=args["source"],
            supersedes=args.get("supersedes"),
        )

    raise SIMError(f"unknown tool: {name!r}")


def _write_message(msg: dict[str, Any]) -> None:
    raw = json.dumps(msg, ensure_ascii=False)
    sys.stdout.write(raw + "\n")
    sys.stdout.flush()


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def process_jsonrpc_request(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

    has_id = "id" in req
    req_id = req.get("id")
    if has_id and req_id is not None and (isinstance(req_id, bool) or not isinstance(req_id, (str, int))):
        return _jsonrpc_error(None, -32600, "Invalid Request: id must be string, integer, or null")

    if req.get("jsonrpc") != "2.0":
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: jsonrpc must be '2.0'")

    method = req.get("method")
    if not isinstance(method, str) or not method:
        return _jsonrpc_error(req_id if has_id else None, -32600, "Invalid Request: method must be a non-empty string")

    raw_params = req.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        if not has_id:
            return None
        return _jsonrpc_error(req_id, -32602, "Invalid params: expected JSON object")

    # JSON-RPC 2.0 notifications omit `id` and MUST NOT receive a response.
    if not has_id or method.startswith("notifications/"):
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        tname = params.get("name")
        raw_targs = params.get("arguments")
        if not isinstance(tname, str) or not tname:
            return _jsonrpc_error(req_id, -32602, "Invalid params: tools/call requires string 'name'")
        if raw_targs is None:
            targs: dict[str, Any] = {}
        elif isinstance(raw_targs, dict):
            targs = raw_targs
        else:
            return _jsonrpc_error(req_id, -32602, "Invalid params: 'arguments' must be a JSON object")
        try:
            result = handle_tool_call(tname, targs)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"error: {exc}"}],
                    "isError": True,
                },
            }
    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError as exc:
            _write_message(_jsonrpc_error(None, -32700, f"Parse error: {exc}"))
            continue
        try:
            resp = process_jsonrpc_request(req)
        except Exception as exc:
            req_id = req.get("id") if isinstance(req, dict) and "id" in req else None
            if not isinstance(req, dict) or "id" in req:
                resp = _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")
            else:
                resp = None
        if resp is not None:
            _write_message(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
