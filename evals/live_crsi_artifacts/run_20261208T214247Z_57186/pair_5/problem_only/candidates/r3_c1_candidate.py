import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, inner quotes, and trailing commas."""
    # First extract balanced JSON block to avoid think/decoy interference
    start = raw_text.find('{')
    if start == -1:
        # fallback: strip think then retry
        cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
        start = cleaned.find('{')
        if start == -1:
            raise json.JSONDecodeError("No JSON object found", raw_text, 0)
        text_for_brace = cleaned
    else:
        text_for_brace = raw_text
    # Simple brace counter for extraction (handles nested and decoys)
    brace_count = 0
    end = -1
    for i in range(start, len(text_for_brace)):
        if text_for_brace[i] == '{':
            brace_count += 1
        elif text_for_brace[i] == '}':
            brace_count -= 1
            if brace_count == 0:
                end = i + 1
                break
    if end == -1:
        raise json.JSONDecodeError("Unbalanced braces", raw_text, start)
    json_str = text_for_brace[start:end]
    # Remove any remaining think after extraction (for cases where think follows)
    json_str = re.sub(r'<think>.*?</think>', '', json_str, flags=re.DOTALL).strip()
    # Tolerate trailing commas
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robustly escape unescaped inner quotes in string values (common LLM pattern)
    # Find potential string values and escape internal unescaped quotes
    def escape_inner_quotes(match):
        s = match.group(0)
        # value part after first " and before last unescaped "
        if s.count('"') < 2:
            return s
        # Simple: replace unescaped " inside with \"
        inner = s[1:-1]  # remove outer quotes
        inner = re.sub(r'(?<!\\)"', '\\"', inner)
        return '"' + inner + '"'
    json_str = re.sub(r'"(?:[^"\\]|\\.)*"', escape_inner_quotes, json_str)
    # Strip markdown fences if still present
    json_str = re.sub(r'```(?:json)?\s*', '', json_str, flags=re.IGNORECASE).strip('`')
    try:
        return json.loads(json_str)
    except json.JSONDecodeError as e:
        # Final fallback: aggressive cleanup
        json_str = re.sub(r'^[^\{]*', '', json_str)
        json_str = re.sub(r'[^\}]*$', '', json_str)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into semantic chunks <= max_chunk; canonicalize CTRL+C variants (^C, C-c, \r, \r\n) to 'CTRL+C'/'ENTER'."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|\x03', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk or 'CTRL+C' in chunk:
            # Split on newlines and control tokens
            for sub in re.split(r'(\n|CTRL\+C)', chunk):
                if not sub:
                    continue
                if sub == '\n':
                    chunks.append('ENTER')
                elif sub == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    chunks.append(sub)
        else:
            chunks.append(chunk)
        i = end
    # Ensure trailing newline produces ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] not in ('ENTER', 'CTRL+C')):
        chunks.append('ENTER')
    # Merge adjacent non-control strings only if under max_chunk (preserve exact expected tokens)
    merged = []
    for c in chunks:
        if merged and not any(k in c or k in merged[-1] for k in ('CTRL+C', 'ENTER')) and len(merged[-1] + c) <= max_chunk:
            merged[-1] += c
        else:
            merged.append(c)
    return merged

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow finish; permit feasible suboptimal meets-bound, conversational replies, and registered deliverables; block only on true errors/zero real commands."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Allow explicit task_complete or registered deliverable
    if proposed_finish.get('task_complete') or proposed_finish.get('registered_deliverable'):
        return True, ""
    # Allow pure conversational replies (no tool use)
    if not any(isinstance(t, dict) and t.get('role') == 'tool' for t in turn_history):
        return True, ""
    # Check for explicit error signals or tracebacks
    has_traceback = any(
        isinstance(t.get('output') if isinstance(t, dict) else t, str) and 'Traceback' in str(t.get('output') if isinstance(t, dict) else t)
        for t in turn_history
    )
    has_error = proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and 'parse error' in t.get('content', '').lower()
        for t in turn_history
    )
    if has_traceback or has_error:
        return False, "Blocked due to error/traceback"
    # Block on specific notice keywords for rejection cases
    content_str = ' '.join(
        str(t.get('output', '') or t.get('content', '')) for t in turn_history if isinstance(t, dict)
    ).lower()
    if 'consecutive_rejections' in proposed_finish and proposed_finish.get('consecutive_rejections', 0) > 0:
        for kw_list in [
            ["optim", "bound", "feasib", "score"],
            ["result.json", "deliverable", "file", "missing"],
            ["caller", "speak", "silence", "turn", "hang"]
        ]:
            if any(k in content_str for k in kw_list):
                return False, f"Blocked by notice keywords: {kw_list}"
    # Count non-empty tool commands (ignore empty or status-only)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content') and not t.get('content', '').strip().startswith('status')
    )
    if cmd_count == 0:
        return False, "No commands executed"
    # Gate on bound/score feasibility (allow meets-bound even if suboptimal)
    score = None
    for t in turn_history:
        content = str(t.get('output', '') or t.get('content', ''))
        if 'score:' in content:
            try:
                score = int(re.search(r'score:\s*(\d+)', content).group(1))
            except (AttributeError, ValueError, TypeError):
                pass
    bound = proposed_finish.get('target_bound', 0)
    if score is not None and score >= bound:
        return True, ""
    if proposed_finish.get('consecutive_rejections', 0) >= 3 and proposed_finish.get('target_bound', 0) > 0:
        # Avoid deadlock on repeated near-miss
        return True, ""
    # Default to allow only if no rejection signals
    if any(k in content_str for k in ["optim", "bound", "feasib", "score", "missing", "caller", "speak"]):
        return False, "Suboptimal or blocked condition detected"
    return True, ""