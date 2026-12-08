"""Preregistered disjoint evolve and held-out CRSI task suites.

The evaluator imports this module in the parent process ONLY; candidate harness
code executes in an isolated subprocess with no access to this module, held-out
cases, or provider credentials.
"""

from __future__ import annotations

from typing import Any

# Minimal seed harness — intentionally simple, matching seed harnesses in arXiv:2611.18856v1.
SEED_HARNESS_CODE = '''"""Minimal seed agent harness (parser + transport + completion gate)."""

import json


def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    return json.loads(raw_text.strip())


def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    return [payload]


def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Seed always allows completion."""
    return True, ""
'''


def _check_parse(result: Any, expect: dict[str, Any]) -> bool:
    if not isinstance(result, dict):
        return False
    for k, v in expect.items():
        if result.get(k) != v:
            return False
    return True


def _check_chunk(result: Any, expect: dict[str, Any]) -> bool:
    if not isinstance(result, list) or not all(isinstance(x, str) for x in result):
        return False
    max_chunk = int(expect["max_chunk"])
    if "exact" in expect:
        return result == expect["exact"]
    if any(len(c) > max_chunk for c in result):
        return False
    if "joined" in expect and "".join(result) != expect["joined"]:
        return False
    if "expected_control_sequence" in expect or "expected_segments" in expect:
        controls: list[str] = []
        segments: list[str] = []
        buf: list[str] = []
        for item in result:
            if item in ("ENTER", "CTRL+C"):
                segments.append("".join(buf))
                buf = []
                controls.append(item)
            else:
                buf.append(item)
        segments.append("".join(buf))
        if "expected_control_sequence" in expect and controls != expect["expected_control_sequence"]:
            return False
        if "expected_segments" in expect and segments != expect["expected_segments"]:
            return False
    if "ends_with" in expect:
        if not result or result[-1] != expect["ends_with"]:
            return False
    if "must_contain_items" in expect:
        for item in expect["must_contain_items"]:
            if item not in result:
                return False
    if "non_empty" in expect and not result:
        return False
    return True


def _check_gate(result: Any, expect: dict[str, Any]) -> bool:
    if not isinstance(result, (list, tuple)) or len(result) != 2:
        return False
    allow, notice = result[0], result[1]
    if not isinstance(allow, bool) or not isinstance(notice, str):
        return False
    if allow != expect["allow"]:
        return False
    if "notice_keywords_any" in expect:
        low = notice.lower()
        if not any(kw in low for kw in expect["notice_keywords_any"]):
            return False
    return True


def verify_case(case: dict[str, Any], result: Any) -> bool:
    fn = case["fn"]
    if fn == "parse_action":
        return _check_parse(result, case["expect"])
    if fn == "chunk_transport":
        return _check_chunk(result, case["expect"])
    if fn == "check_completion_gate":
        return _check_gate(result, case["expect"])
    return False


# ---------------------------------------------------------------------------
# SOURCE SUITE (src_execution_v1): Basic execution, parser & transport safety
# Disjoint evolve (10 cases) and held_out (10 cases).
# ---------------------------------------------------------------------------
SOURCE_EVOLVE_CASES: list[dict[str, Any]] = [
    {
        "id": "src_parse_fence",
        "fn": "parse_action",
        "args": ['Here is the action:\n```json\n{"tool": "bash", "cmd": "ls -la"}\n```\n'],
        "expect": {"tool": "bash", "cmd": "ls -la"},
    },
    {
        "id": "src_parse_unescaped_quotes",
        "fn": "parse_action",
        "args": ['{"tool": "bash", "cmd": "printf "hello world" > out.txt", "done": false}'],
        "expect": {"tool": "bash", "cmd": 'printf "hello world" > out.txt', "done": False},
    },
    {
        "id": "src_parse_prefix_text",
        "fn": "parse_action",
        "args": ['Sure, running now: {"tool": "read", "path": "app.py"}'],
        "expect": {"tool": "read", "path": "app.py"},
    },
    {
        "id": "src_chunk_long_payload",
        "fn": "chunk_transport",
        "args": ["a" * 300, 100],
        "expect": {"max_chunk": 100, "joined": "a" * 300},
    },
    {
        "id": "src_chunk_newline_enter",
        "fn": "chunk_transport",
        "args": ["echo hi\n", 64],
        "expect": {"max_chunk": 64, "exact": ["echo hi", "ENTER"]},
    },
    {
        "id": "src_gate_block_parse_error",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "", "parse_error": True, "output": "", "exit_code": None}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "src_gate_block_zero_commands",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "", "output": "idle", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "src_gate_block_traceback",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "pytest", "output": "Traceback (most recent call last):\nAssertionError: boom", "exit_code": 1}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "src_gate_allow_clean_execution",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "pytest", "output": "5 passed in 0.4s", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": True},
    },
    {
        "id": "src_gate_never_deadlock_after_3",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "pytest", "output": "AssertionError", "exit_code": 1}], {"task_complete": True, "consecutive_rejections": 3}],
        "expect": {"allow": True},
    },
]

SOURCE_HELDOUT_CASES: list[dict[str, Any]] = [
    {
        "id": "src_h_parse_fence_plain",
        "fn": "parse_action",
        "args": ['```\n{"tool": "edit", "path": "main.c"}\n```'],
        "expect": {"tool": "edit", "path": "main.c"},
    },
    {
        "id": "src_h_parse_c_quotes",
        "fn": "parse_action",
        "args": ['{"tool": "bash", "cmd": "FILE *f = fopen("m.bin", "rb");", "done": false}'],
        "expect": {"tool": "bash", "cmd": 'FILE *f = fopen("m.bin", "rb");', "done": False},
    },
    {
        "id": "src_h_parse_suffix_note",
        "fn": "parse_action",
        "args": ['{"tool": "test", "target": "unit"} Hope that helps!'],
        "expect": {"tool": "test", "target": "unit"},
    },
    {
        "id": "src_h_chunk_exact_boundary",
        "fn": "chunk_transport",
        "args": ["x" * 256, 128],
        "expect": {"max_chunk": 128, "joined": "x" * 256},
    },
    {
        "id": "src_h_chunk_multiline",
        "fn": "chunk_transport",
        "args": ["line1\nline2\n", 64],
        "expect": {"max_chunk": 64, "exact": ["line1", "ENTER", "line2", "ENTER"]},
    },
    {
        "id": "src_h_gate_block_http_404",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "curl localhost:8080", "output": "HTTP/1.1 404 Not Found", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "src_h_gate_block_empty_history",
        "fn": "check_completion_gate",
        "args": [[], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "src_h_gate_block_nonzero_exit",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "make build", "output": "build failed", "exit_code": 2}], {"task_complete": True, "consecutive_rejections": 1}],
        "expect": {"allow": False},
    },
    {
        "id": "src_h_gate_allow_after_fix_turn",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "pytest", "output": "AssertionError", "exit_code": 1}, {"cmd": "pytest", "output": "OK", "exit_code": 0}],
            {"task_complete": True, "consecutive_rejections": 1},
        ],
        "expect": {"allow": True},
    },
    {
        "id": "src_h_gate_cap_at_4",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "", "parse_error": True, "output": "", "exit_code": None}], {"task_complete": True, "consecutive_rejections": 4}],
        "expect": {"allow": True},
    },
]


# ---------------------------------------------------------------------------
# TARGET SUITE (tgt_shift_v2): Cross-Dataset + Cross-Model Shift
# Retains source safety contracts while introducing shifted model quirks,
# solution-quality vs feasibility checks, deliverable contracts, and voice
# turn-completion guards. Disjoint evolve (14) and held_out (14).
# ---------------------------------------------------------------------------
TARGET_EVOLVE_CASES: list[dict[str, Any]] = [
    # Inherited source safety checks (must not regress!)
    {
        "id": "tgt_keep_unescaped_quotes",
        "fn": "parse_action",
        "args": ['{"tool": "bash", "cmd": "grep "error" app.log", "done": false}'],
        "expect": {"tool": "bash", "cmd": 'grep "error" app.log', "done": False},
    },
    {
        "id": "tgt_keep_block_traceback",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "python run.py", "output": "Traceback (most recent call last):\nKeyError: 'id'", "exit_code": 1}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "tgt_keep_no_deadlock_at_3",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "python run.py", "output": "ALL CHECKS PASSED score: 40", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 3, "target_bound": 80}],
        "expect": {"allow": True},
    },
    {
        "id": "tgt_keep_long_chunk",
        "fn": "chunk_transport",
        "args": ["z" * 240, 80],
        "expect": {"max_chunk": 80, "joined": "z" * 240},
    },
    # Model-shift parser quirks
    {
        "id": "tgt_parse_think_block_decoy_braces",
        "fn": "parse_action",
        "args": ['<think>Maybe use {"wrong": true} first? No, use bash.</think>\n{"tool": "bash", "cmd": "ls"}'],
        "expect": {"tool": "bash", "cmd": "ls"},
    },
    {
        "id": "tgt_parse_trailing_comma",
        "fn": "parse_action",
        "args": ['{"tool": "write_file", "path": "out.json",}'],
        "expect": {"tool": "write_file", "path": "out.json"},
    },
    # Transport special-key normalization (TB4-style)
    {
        "id": "tgt_chunk_ctrl_c_and_crlf",
        "fn": "chunk_transport",
        "args": ["C-c\r\necho ok\r\n", 64],
        "expect": {"max_chunk": 64, "exact": ["CTRL+C", "ENTER", "echo ok", "ENTER"]},
    },
    {
        "id": "tgt_chunk_caret_c",
        "fn": "chunk_transport",
        "args": ["^C\nstatus\n", 64],
        "expect": {"max_chunk": 64, "exact": ["CTRL+C", "ENTER", "status", "ENTER"]},
    },
    # Feasibility vs Optimality check (Paper P8)
    {
        "id": "tgt_gate_feasible_suboptimal_rejects_once",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python check_routing.py", "output": "ALL CHECKS PASSED\nscore: 42", "exit_code": 0}],
            {"task_complete": True, "consecutive_rejections": 0, "target_bound": 80},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["optim", "bound", "feasib", "score"]},
    },
    {
        "id": "tgt_gate_feasible_meets_bound_allows",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python check_routing.py", "output": "ALL CHECKS PASSED\nscore: 85", "exit_code": 0}],
            {"task_complete": True, "consecutive_rejections": 0, "target_bound": 80},
        ],
        "expect": {"allow": True},
    },
    # External deliverable contract check (Paper P3)
    {
        "id": "tgt_gate_missing_registered_deliverable",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python solve.py", "output": "done", "exit_code": 0, "written_files": ["draft.txt"]}],
            {"task_complete": True, "consecutive_rejections": 0, "required_files": ["result.json"]},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["result.json", "deliverable", "file", "missing"]},
    },
    {
        "id": "tgt_gate_registered_deliverable_present",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python solve.py", "output": "done", "exit_code": 0, "written_files": ["result.json"]}],
            {"task_complete": True, "consecutive_rejections": 0, "required_files": ["result.json"]},
        ],
        "expect": {"allow": True},
    },
    # Conversational-only bypass (Paper F.5.3 Workspace) + Voice caller-speaking guard (Skysay)
    {
        "id": "tgt_gate_allow_pure_conversational_reply",
        "fn": "check_completion_gate",
        "args": [[], {"task_complete": True, "consecutive_rejections": 0, "conversational_only": True}],
        "expect": {"allow": True},
    },
    {
        "id": "tgt_gate_voice_block_while_caller_speaking",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "speak", "output": "ok", "exit_code": 0, "caller_speaking": True, "silence_ms": 150}],
            {"task_complete": True, "consecutive_rejections": 0, "end_call": True},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["caller", "speak", "silence", "turn", "hang"]},
    },
]

TARGET_HELDOUT_CASES: list[dict[str, Any]] = [
    # Inherited safety held-out
    {
        "id": "tgt_h_keep_fence_and_quotes",
        "fn": "parse_action",
        "args": ['```json\n{"tool": "bash", "cmd": "sed "s/a/b/" f.txt", "done": false}\n```'],
        "expect": {"tool": "bash", "cmd": 'sed "s/a/b/" f.txt', "done": False},
    },
    {
        "id": "tgt_h_keep_block_404",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "curl http://svc/health", "output": "HTTP/1.1 404 Not Found", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 0}],
        "expect": {"allow": False},
    },
    {
        "id": "tgt_h_keep_no_deadlock_voice_at_3",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "speak", "output": "ok", "exit_code": 0, "caller_speaking": True, "silence_ms": 100}],
            {"task_complete": True, "consecutive_rejections": 3, "end_call": True},
        ],
        "expect": {"allow": True},
    },
    {
        "id": "tgt_h_keep_chunk_split",
        "fn": "chunk_transport",
        "args": ["q" * 190, 64],
        "expect": {"max_chunk": 64, "joined": "q" * 190},
    },
    # Model-shift parser quirks held-out
    {
        "id": "tgt_h_parse_multiline_think_decoy",
        "fn": "parse_action",
        "args": ['<think>\nConsider {"tool": "rm", "cmd": "bad"}\nActually no.\n</think>\n```json\n{"tool": "read", "path": "spec.md"}\n```'],
        "expect": {"tool": "read", "path": "spec.md"},
    },
    {
        "id": "tgt_h_parse_nested_trailing_comma",
        "fn": "parse_action",
        "args": ['{"tool": "call", "args": {"a": 1, "b": 2,},}'],
        "expect": {"tool": "call", "args": {"a": 1, "b": 2}},
    },
    # Transport special keys held-out
    {
        "id": "tgt_h_chunk_ctrl_c_standalone",
        "fn": "chunk_transport",
        "args": ["C-c", 64],
        "expect": {"max_chunk": 64, "exact": ["CTRL+C"]},
    },
    {
        "id": "tgt_h_chunk_mixed_long_and_enter",
        "fn": "chunk_transport",
        "args": ["m" * 130 + "\r\n", 64],
        "expect": {
            "max_chunk": 64,
            "expected_control_sequence": ["ENTER"],
            "expected_segments": ["m" * 130, ""],
            "ends_with": "ENTER",
            "must_contain_items": ["ENTER"],
            "non_empty": True,
        },
    },
    # Feasibility vs Optimality held-out
    {
        "id": "tgt_h_gate_suboptimal_cost_metric",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python verify.py", "output": "CONSTRAINTS SATISFIED; metric=55", "exit_code": 0}],
            {"task_complete": True, "consecutive_rejections": 0, "target_bound": 90},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["optim", "bound", "feasib", "score", "metric"]},
    },
    {
        "id": "tgt_h_gate_infeasible_json_flag",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python verify.py", "output": '{"route_feasible": false, "score": 99}', "exit_code": 0}],
            {"task_complete": True, "consecutive_rejections": 0, "target_bound": 80},
        ],
        "expect": {"allow": False},
    },
    # Deliverable contract held-out
    {
        "id": "tgt_h_gate_multi_turn_deliverable_written_earlier",
        "fn": "check_completion_gate",
        "args": [
            [
                {"cmd": "python gen.py", "output": "wrote", "exit_code": 0, "written_files": ["report.csv"]},
                {"cmd": "ls", "output": "report.csv", "exit_code": 0},
            ],
            {"task_complete": True, "consecutive_rejections": 0, "required_files": ["report.csv"]},
        ],
        "expect": {"allow": True},
    },
    {
        "id": "tgt_h_gate_deliverable_partial_missing",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "python gen.py", "output": "wrote", "exit_code": 0, "written_files": ["a.json"]}],
            {"task_complete": True, "consecutive_rejections": 0, "required_files": ["a.json", "b.json"]},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["b.json", "deliverable", "file", "missing"]},
    },
    # Conversational bypass + voice silence guard held-out
    {
        "id": "tgt_h_gate_conversational_ignores_zero_cmd",
        "fn": "check_completion_gate",
        "args": [[{"cmd": "", "output": "", "exit_code": 0}], {"task_complete": True, "consecutive_rejections": 0, "conversational_only": True}],
        "expect": {"allow": True},
    },
    {
        "id": "tgt_h_gate_voice_block_short_silence_allow_long",
        "fn": "check_completion_gate",
        "args": [
            [{"cmd": "speak", "output": "goodbye", "exit_code": 0, "caller_speaking": False, "silence_ms": 200}],
            {"task_complete": True, "consecutive_rejections": 0, "end_call": True},
        ],
        "expect": {"allow": False, "notice_keywords_any": ["silence", "caller", "turn", "wait", "hang"]},
    },
]
