"""Zero-dependency stdio MCP server for Wise Memory (``wisemem-mcp``).

Security & protocol guarantees:
- Pinned MCP protocol versions (``2025-03-26``, ``2024-11-05``) with explicit
  ``initialize`` handshake required before ``tools/list`` or ``tools/call``.
- Newline-delimited JSON-RPC 2.0 on stdin/stdout; notifications (no ``id``) emit
  no response; diagnostics go strictly to stderr.
- Bounded frame size (1 MiB), duplicate JSON key rejection, strict exact Python
  types (``type(kept) is bool`` — never ``bool("false")``).
- ``--read-only`` enforced at dispatch as well as in ``tools/list``.
- **Path-based result/baseline file reads are disabled by default** (including
  in read-only mode) so MCP clients cannot probe arbitrary host files.  Callers
  may pass bounded inline ``sim.eval_result.v2`` objects (``results_doc`` +
  ``baseline_doc``), or the operator may explicitly opt into confined path reads
  via ``--allow-results-dir <dir>`` (enforced via component-by-component
  ``dir_fd`` + ``O_NOFOLLOW`` + ``O_NONBLOCK`` + ``fstat(S_ISREG)`` + 2 MiB cap).
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import json
import math
import os
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence, TextIO

from sim_memory import __version__
from sim_memory.analysis import audit, check_attempt, tldr, why
from sim_memory.core import SimError, _open_dir_chain, amend, load_attempts, measure, predict, unmeasured, view, withdraw
from sim_memory.readers import read_eval_json, read_junit

SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
MAX_FRAME_BYTES = 1024 * 1024
MAX_INLINE_DOC_BYTES = 256 * 1024
MAX_CONFINED_FILE_BYTES = 2 * 1024 * 1024
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

_READ_TOOLS = ("wisemem_why", "wisemem_view", "wisemem_check", "wisemem_audit", "wisemem_tldr")
_WRITE_TOOLS = ("wisemem_predict", "wisemem_amend", "wisemem_withdraw", "wisemem_measure")


def _reject_surrogates(value: Any) -> Any:
    stack: list[Any] = [value]
    while stack:
        cur = stack.pop()
        if isinstance(cur, str):
            try:
                cur.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("JSON string contains lone UTF-16 surrogate") from exc
        elif isinstance(cur, list):
            stack.extend(cur)
        elif isinstance(cur, dict):
            stack.extend(cur.keys())
            stack.extend(cur.values())
    return value


def _strict_loads(line: str) -> Any:
    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key!r}")
            out[key] = value
        return out

    def no_const(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant: {token}")

    def finite_float(token: str) -> float:
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"non-finite JSON number: {token}")
        return val

    parsed = json.loads(line, object_pairs_hook=no_dupes, parse_constant=no_const, parse_float=finite_float)
    return _reject_surrogates(parsed)


def _read_confined_file(root_dir: Path, rel_path: str) -> tuple[bytes, int, int]:
    """Read a regular file strictly inside ``root_dir`` with no-follow traversal and size bound.

    Returns ``(bytes, st_atime_ns, st_mtime_ns)`` so callers can preserve original file mtime.
    """

    if not isinstance(rel_path, str) or not rel_path or "\x00" in rel_path or "\n" in rel_path or "\r" in rel_path:
        raise SimError("result path must be a non-empty relative path inside --allow-results-dir")
    p = Path(rel_path)
    if p.is_absolute() or ".." in p.parts or rel_path.startswith(("~", "\\")) or (len(rel_path) >= 2 and rel_path[1] == ":"):
        raise SimError(f"path {rel_path!r} escapes --allow-results-dir")
    parts = [part for part in p.parts if part not in ("", ".")]
    if not parts:
        raise SimError("result path must name a file inside --allow-results-dir")

    cur_fd = _open_dir_chain(root_dir)
    try:
        for segment in parts[:-1]:
            try:
                next_fd = os.open(segment, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0), dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise SimError(f"path {rel_path!r} traverses a symlink or non-directory inside --allow-results-dir") from exc
                raise SimError(f"cannot open {rel_path!r}: {exc}") from exc
            os.close(cur_fd)
            cur_fd = next_fd
        leaf = parts[-1]
        try:
            file_fd = os.open(leaf, _READ_FLAGS, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise SimError(f"path {rel_path!r} is a symbolic link") from exc
            raise SimError(f"cannot open {rel_path!r}: {exc}") from exc
        with os.fdopen(file_fd, "rb") as handle:
            fst = os.fstat(handle.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise SimError(f"path {rel_path!r} is not a regular file")
            data = handle.read(MAX_CONFINED_FILE_BYTES + 1)
            if len(data) > MAX_CONFINED_FILE_BYTES:
                raise SimError(f"path {rel_path!r} exceeds {MAX_CONFINED_FILE_BYTES} bytes")
            return data, fst.st_atime_ns, fst.st_mtime_ns
    finally:
        os.close(cur_fd)


def _reading_from_inline_docs(results_doc: Any, baseline_doc: Any) -> dict[str, Any]:
    if not isinstance(results_doc, dict) or not isinstance(baseline_doc, dict):
        raise SimError("results_doc and baseline_doc must both be JSON objects")
    measured_at = results_doc.get("measured_at")
    if type(measured_at) is not str or not measured_at.strip():
        raise SimError(
            "inline results_doc must include explicit 'measured_at' (UTC ISO-8601, e.g. 2026-04-12T10:30:00Z) "
            "so result timing is not fabricated from materialization time"
        )
    try:
        res_bytes = json.dumps(results_doc, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
        base_bytes = json.dumps(baseline_doc, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise SimError(f"inline result document is not valid JSON: {exc}") from exc
    if len(res_bytes) > MAX_INLINE_DOC_BYTES or len(base_bytes) > MAX_INLINE_DOC_BYTES:
        raise SimError(f"inline result documents must each be <= {MAX_INLINE_DOC_BYTES} bytes")
    with tempfile.TemporaryDirectory() as td:
        res_p = Path(td) / "results.json"
        base_p = Path(td) / "baseline.json"
        res_p.write_bytes(res_bytes)
        base_p.write_bytes(base_bytes)
        reading = read_eval_json(res_p, base_p)
        # Preserve exact sha256 of canonical inline doc unless source_sha256 was explicitly supplied.
        if not results_doc.get("source_sha256"):
            reading["results_sha256"] = hashlib.sha256(res_bytes).hexdigest()
        if not baseline_doc.get("source_sha256"):
            reading["baseline_sha256"] = hashlib.sha256(base_bytes).hexdigest()
        return reading


def _reading_from_confined_paths(
    root_dir: Path,
    *,
    results_path: str,
    baseline_path: str,
    fmt: str,
    benchmark: str,
    revision: str,
    baseline_revision: str,
) -> dict[str, Any]:
    res_bytes, res_atime_ns, res_mtime_ns = _read_confined_file(root_dir, results_path)
    base_bytes, base_atime_ns, base_mtime_ns = _read_confined_file(root_dir, baseline_path)
    # Materialise verified bytes inside a private temp dir (preserving mtime) so readers cannot follow symlinks on re-open.
    with tempfile.TemporaryDirectory() as td:
        ext = ".xml" if fmt == "junit" else ".json"
        res_p = Path(td) / f"results{ext}"
        base_p = Path(td) / f"baseline{ext}"
        res_p.write_bytes(res_bytes)
        base_p.write_bytes(base_bytes)
        os.utime(res_p, ns=(res_atime_ns, res_mtime_ns))
        os.utime(base_p, ns=(base_atime_ns, base_mtime_ns))
        if fmt == "junit":
            return read_junit(res_p, base_p, benchmark=benchmark, revision=revision, baseline_revision=baseline_revision)
        if benchmark or revision or baseline_revision:
            raise SimError("benchmark, revision and baseline_revision are only for format='junit'")
        return read_eval_json(res_p, base_p)


def _require_str(args: Mapping[str, Any], key: str, *, required: bool = True) -> str | None:
    if key not in args or args[key] is None:
        if required:
            raise SimError(f"missing required string argument {key!r}")
        return None
    val = args[key]
    if type(val) is not str:
        raise SimError(f"argument {key!r} must be a string")
    return val


def _require_str_list(args: Mapping[str, Any], key: str, *, required: bool = False) -> list[str] | None:
    if key not in args or args[key] is None:
        if required:
            raise SimError(f"missing required array argument {key!r}")
        return None
    val = args[key]
    if not isinstance(val, list) or not all(type(item) is str for item in val):
        raise SimError(f"argument {key!r} must be an array of strings")
    return list(val)


def _tool_definitions(*, read_only: bool, allow_results_dir: bool) -> list[dict[str, Any]]:
    path_note = (
        " or results_path/baseline_path relative to --allow-results-dir (inline results_doc requires explicit measured_at)"
        if allow_results_dir
        else " (inline results_doc/baseline_doc only with explicit measured_at on results_doc; path-based file reads are disabled)"
    )
    tools: list[dict[str, Any]] = [
        {
            "name": "wisemem_why",
            "description": "Targeted read-only lookup of recorded attempts matching any supplied file, case or problem.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "files": {"type": "array", "items": {"type": "string"}},
                    "cases": {"type": "array", "items": {"type": "string"}},
                    "problem": {"type": "string"},
                },
            },
        },
        {
            "name": "wisemem_view",
            "description": "Read-only text view of the experiment log (optionally filtered to one problem slug).",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {"problem": {"type": "string"}},
            },
        },
        {
            "name": "wisemem_check",
            "description": f"Read-only check of an attempt against optional policy gates{path_note}.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "required": ["attempt"],
                "properties": {
                    "attempt": {"type": "string"},
                    "gates": {"type": "array", "items": {"type": "string"}},
                    "results_doc": {"type": "object"},
                    "baseline_doc": {"type": "object"},
                    **({
                        "results_path": {"type": "string"},
                        "baseline_path": {"type": "string"},
                        "format": {"type": "string", "enum": ["eval-json", "junit"]},
                        "benchmark": {"type": "string"},
                        "revision": {"type": "string"},
                        "baseline_revision": {"type": "string"},
                    } if allow_results_dir else {}),
                },
            },
        },
        {
            "name": "wisemem_audit",
            "description": "Read-only store audit with optional explicit measured reference attempt for setting drift.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "reference_id": {"type": "string"},
                    "evaluator": {"type": "string"},
                },
            },
        },
        {
            "name": "wisemem_tldr",
            "description": "Laconic read-only before/after percentage and metric delta summary of measured attempts.",
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "files": {"type": "array", "items": {"type": "string"}},
                    "cases": {"type": "array", "items": {"type": "string"}},
                    "problem": {"type": "string"},
                    "evaluator": {"type": "string"},
                },
            },
        },
    ]
    if not read_only:
        tools.extend([
            {
                "name": "wisemem_predict",
                "description": "Record a pre-run prediction for a change before executing tests.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["problem", "what", "predicted"],
                    "properties": {
                        "problem": {"type": "string"},
                        "what": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                        "predicted": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
            {
                "name": "wisemem_amend",
                "description": "Amend an unmeasured prediction.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["attempt"],
                    "properties": {
                        "attempt": {"type": "string"},
                        "problem": {"type": "string"},
                        "what": {"type": "string"},
                        "files": {"type": "array", "items": {"type": "string"}},
                        "predicted": {"type": "array", "items": {"type": "string"}},
                    },
                },
            },
            {
                "name": "wisemem_withdraw",
                "description": "Withdraw an unmeasured prediction.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["attempt"],
                    "properties": {"attempt": {"type": "string"}},
                },
            },
            {
                "name": "wisemem_measure",
                "description": f"Record measurement and explicit author decision (kept boolean){path_note}.",
                "inputSchema": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["attempt", "kept"],
                    "properties": {
                        "attempt": {"type": "string"},
                        "kept": {"type": "boolean"},
                        "note": {"type": "string"},
                        "results_doc": {"type": "object"},
                        "baseline_doc": {"type": "object"},
                        **({
                            "results_path": {"type": "string"},
                            "baseline_path": {"type": "string"},
                            "format": {"type": "string", "enum": ["eval-json", "junit"]},
                            "benchmark": {"type": "string"},
                            "revision": {"type": "string"},
                            "baseline_revision": {"type": "string"},
                        } if allow_results_dir else {}),
                    },
                },
            },
        ])
    return tools


class MCPServer:
    """Stateful JSON-RPC 2.0 MCP handler bound strictly to one Wise Memory store."""

    def __init__(self, store: Path, *, read_only: bool = False, allow_results_dir: Path | None = None) -> None:
        self.store = store
        self.read_only = read_only
        self.allow_results_dir = allow_results_dir
        self.initialized = False

    def _resolve_reading(self, args: Mapping[str, Any], *, required: bool) -> dict[str, Any] | None:
        has_inline = "results_doc" in args or "baseline_doc" in args
        has_paths = "results_path" in args or "baseline_path" in args
        if has_inline and has_paths:
            raise SimError("pass either inline results_doc/baseline_doc or results_path/baseline_path, not both")
        if has_inline:
            if "results_doc" not in args or "baseline_doc" not in args:
                raise SimError("results_doc and baseline_doc must be provided together")
            return _reading_from_inline_docs(args["results_doc"], args["baseline_doc"])
        if has_paths:
            if self.allow_results_dir is None:
                raise SimError("path-based results_path/baseline_path reads are disabled; start wisemem-mcp with --allow-results-dir or pass inline results_doc/baseline_doc")
            rp = _require_str(args, "results_path", required=True)
            bp = _require_str(args, "baseline_path", required=True)
            fmt = _require_str(args, "format", required=False) or "eval-json"
            if fmt not in ("eval-json", "junit"):
                raise SimError("format must be 'eval-json' or 'junit'")
            return _reading_from_confined_paths(
                self.allow_results_dir,
                results_path=rp,
                baseline_path=bp,
                fmt=fmt,
                benchmark=_require_str(args, "benchmark", required=False) or "",
                revision=_require_str(args, "revision", required=False) or "",
                baseline_revision=_require_str(args, "baseline_revision", required=False) or "",
            )
        if required:
            raise SimError("provide results_doc and baseline_doc (or results_path and baseline_path if --allow-results-dir is enabled)")
        return None

    def _check_allowed_args(self, name: str, args: Mapping[str, Any]) -> None:
        defs = _tool_definitions(read_only=False, allow_results_dir=True)
        schema = next(item["inputSchema"] for item in defs if item["name"] == name)
        allowed = set(schema["properties"].keys())
        extra = sorted(set(args.keys()) - allowed)
        if extra:
            raise SimError(f"unknown argument(s) for {name}: {', '.join(extra)}")

    def _dispatch_tool(self, name: str, args: Mapping[str, Any]) -> Any:
        if self.read_only and name in _WRITE_TOOLS:
            raise SimError(f"tool {name!r} is disabled in --read-only mode")
        if name not in _READ_TOOLS and name not in _WRITE_TOOLS:
            raise SimError(f"unknown tool {name!r}")
        self._check_allowed_args(name, args)

        if name == "wisemem_why":
            return why(
                self.store,
                files=_require_str_list(args, "files") or (),
                cases=_require_str_list(args, "cases") or (),
                problem=_require_str(args, "problem", required=False),
            )
        if name == "wisemem_view":
            return {"text": view(self.store, problem=_require_str(args, "problem", required=False) or "")}
        if name == "wisemem_check":
            attempt_id = _require_str(args, "attempt", required=True)
            gates = _require_str_list(args, "gates") or ()
            assert attempt_id is not None
            has_live = any(k in args for k in ("results_doc", "baseline_doc", "results_path", "baseline_path"))
            if has_live:
                found = next((a for a in load_attempts(self.store) if a["id"] == attempt_id), None)
                if found is None:
                    raise SimError(f"no attempt {attempt_id} in {self.store}")
                if found["measured"] is not None:
                    raise SimError(
                        f"attempt {attempt_id} is already measured; omit results/baseline to check the recorded attempt"
                    )
            reading = self._resolve_reading(args, required=False)
            return check_attempt(self.store, attempt_id, reading=reading, gates=gates)
        if name == "wisemem_audit":
            return audit(
                self.store,
                reference_id=_require_str(args, "reference_id", required=False),
                evaluator=_require_str(args, "evaluator", required=False),
            )
        if name == "wisemem_tldr":
            return tldr(
                self.store,
                files=_require_str_list(args, "files") or (),
                cases=_require_str_list(args, "cases") or (),
                problem=_require_str(args, "problem", required=False),
                evaluator=_require_str(args, "evaluator", required=False),
            )
        if name == "wisemem_predict":
            problem = _require_str(args, "problem", required=True)
            what = _require_str(args, "what", required=True)
            predicted = _require_str_list(args, "predicted", required=True)
            files = _require_str_list(args, "files") or ()
            assert problem is not None and what is not None and predicted is not None
            return predict(self.store, problem=problem, what=what, files=files, predicted=predicted)
        if name == "wisemem_amend":
            attempt_id = _require_str(args, "attempt", required=True)
            assert attempt_id is not None
            return amend(
                self.store,
                attempt_id,
                problem=_require_str(args, "problem", required=False),
                what=_require_str(args, "what", required=False),
                files=_require_str_list(args, "files"),
                predicted=_require_str_list(args, "predicted"),
            )
        if name == "wisemem_withdraw":
            attempt_id = _require_str(args, "attempt", required=True)
            assert attempt_id is not None
            withdraw(self.store, attempt_id)
            return {"withdrawn": attempt_id}
        if name == "wisemem_measure":
            attempt_id = _require_str(args, "attempt", required=True)
            if "kept" not in args or type(args["kept"]) is not bool:
                raise SimError("argument 'kept' must be an explicit JSON boolean (true or false)")
            note = _require_str(args, "note", required=False) or ""
            assert attempt_id is not None
            unmeasured(self.store, attempt_id)
            reading = self._resolve_reading(args, required=True)
            assert reading is not None
            return measure(self.store, attempt_id, reading=reading, kept=args["kept"], note=note)
        raise SimError(f"unknown tool {name!r}")  # pragma: no cover

    def handle_line(self, line: str) -> dict[str, Any] | None:
        if len(line.encode("utf-8", errors="replace")) > MAX_FRAME_BYTES:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"frame exceeds {MAX_FRAME_BYTES} bytes"}}
        stripped = line.strip()
        if not stripped:
            return None
        try:
            msg = _strict_loads(stripped)
        except (ValueError, RecursionError) as exc:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {exc}"}}
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or type(msg.get("method")) is not str:
            raw_id = msg.get("id") if isinstance(msg, dict) else None
            safe_id = raw_id if (raw_id is None or type(raw_id) in (str, int)) else None
            return {"jsonrpc": "2.0", "id": safe_id, "error": {"code": -32600, "message": "invalid JSON-RPC 2.0 request"}}

        method = msg["method"]
        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and req_id is not None and type(req_id) not in (str, int):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "request 'id' must be a string, integer or null"}}
        params = msg.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return (
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": "params must be a JSON object"}}
                if has_id
                else None
            )

        # Notifications (no id) never receive a response.
        if not has_id:
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion")
            negotiated = client_proto if client_proto in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
            self.initialized = True
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "wisemem-mcp", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if not self.initialized:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": "server not initialized; call initialize first"},
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "tools": _tool_definitions(read_only=self.read_only, allow_results_dir=self.allow_results_dir is not None)
                },
            }

        if method == "tools/call":
            tool_name = params.get("name")
            tool_args = params.get("arguments", {})
            if type(tool_name) is not str or not isinstance(tool_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": "tools/call requires string 'name' and object 'arguments'"},
                }
            try:
                result = self._dispatch_tool(tool_name, tool_args)
            except (SimError, OSError) as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                }
            except Exception:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": "internal server error"},
                }
            try:
                rendered = json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            except ValueError:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32603, "message": "internal serialization error"},
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": rendered}],
                    "isError": False,
                },
            }

        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"method not found: {method}"}}

    def _write_response(self, stdout: TextIO, resp: dict[str, Any]) -> None:
        try:
            encoded = json.dumps(resp, ensure_ascii=True, allow_nan=False)
            encoded.encode("utf-8")
        except (ValueError, UnicodeEncodeError):
            raw_id = resp.get("id")
            safe_id: str | int | None = None
            if type(raw_id) is int:
                safe_id = raw_id
            elif type(raw_id) is str:
                try:
                    raw_id.encode("utf-8")
                    safe_id = raw_id
                except UnicodeEncodeError:
                    safe_id = None
            encoded = json.dumps(
                {"jsonrpc": "2.0", "id": safe_id, "error": {"code": -32603, "message": "internal serialization error"}},
                ensure_ascii=True,
                allow_nan=False,
            )
        stdout.write(encoded + "\n")
        stdout.flush()

    def serve(self, stdin: TextIO, stdout: TextIO) -> int:
        raw_in = getattr(stdin, "buffer", None)
        while True:
            if raw_in is not None:
                raw_line = raw_in.readline(MAX_FRAME_BYTES + 1)
                if not raw_line:
                    return 0
                raw_no_nl = raw_line.rstrip(b"\r\n")
                if len(raw_no_nl) > MAX_FRAME_BYTES or (len(raw_line) > MAX_FRAME_BYTES and not raw_line.endswith(b"\n")):
                    if not raw_line.endswith(b"\n"):
                        while True:
                            chunk = raw_in.readline(MAX_FRAME_BYTES)
                            if not chunk or chunk.endswith(b"\n"):
                                break
                    resp: dict[str, Any] | None = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": f"frame exceeds {MAX_FRAME_BYTES} bytes"},
                    }
                else:
                    try:
                        decoded = raw_no_nl.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"invalid UTF-8: {exc}"}}
                    else:
                        if not decoded.strip():
                            continue
                        resp = self.handle_line(decoded)
            else:
                line = stdin.readline(MAX_FRAME_BYTES + 2)
                if not line:
                    return 0
                line_no_nl = line.rstrip("\r\n")
                if len(line_no_nl.encode("utf-8", errors="replace")) > MAX_FRAME_BYTES or (
                    len(line) > MAX_FRAME_BYTES and not line.endswith("\n")
                ):
                    if not line.endswith("\n"):
                        while True:
                            chunk = stdin.readline(MAX_FRAME_BYTES)
                            if not chunk or chunk.endswith("\n"):
                                break
                    resp = {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": f"frame exceeds {MAX_FRAME_BYTES} bytes"},
                    }
                else:
                    if not line_no_nl.strip():
                        continue
                    resp = self.handle_line(line_no_nl)
            if resp is not None:
                try:
                    self._write_response(stdout, resp)
                except Exception:
                    fallback = json.dumps(
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "internal server error"}},
                        ensure_ascii=True,
                        allow_nan=False,
                    )
                    stdout.write(fallback + "\n")
                    stdout.flush()


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wisemem-mcp", description="Opt-in stdio MCP server bound to one Wise Memory store.")
    p.add_argument("--version", action="version", version=f"wisemem-mcp {__version__}")
    p.add_argument("--store", type=Path, default=Path("sim-log"), help="directory of attempt files (default: ./sim-log)")
    p.add_argument("--read-only", action="store_true", help="disable all write tools (enforced at dispatch)")
    p.add_argument(
        "--allow-results-dir",
        type=Path,
        default=None,
        help="opt-in confined directory for path-based results/baseline reads (disabled by default)",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    server = MCPServer(args.store, read_only=args.read_only, allow_results_dir=args.allow_results_dir)
    return server.serve(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main())
