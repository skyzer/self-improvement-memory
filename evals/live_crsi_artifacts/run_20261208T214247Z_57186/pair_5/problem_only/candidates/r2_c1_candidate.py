import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, inner quotes, and trailing commas."""
    # Strip think blocks and common markdown fences (handle decoy braces inside think)
    cleaned = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
    cleaned = re.sub(r'```(?:json)?\s*', '', cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip('`')
    # Extract the first balanced {} block (handles nested braces and decoys)
    start = cleaned.find('{')
    if start == -1:
        raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    # Simple brace counter for extraction (no regex greed issues)
    brace_count = 0
    end = -1
    for i in range(start, len(cleaned)):
        if cleaned[i] == '{':
            brace_count += 1
        elif cleaned[i] == '}':
            brace_count -= 1
            if brace_count == 0:
                end = i + 1
                break
    if end == -1:
        raise json.JSONDecodeError("Unbalanced braces", raw_text, start)
    json_str = cleaned[start:end]
    # Tolerate trailing commas (common in LLM output)
    json_str = re.sub(r',\s*(?=\s*[}\]])', '', json_str)
    # Robustly escape unescaped inner double quotes inside string values (before any key colons)
    # First, normalize obvious unescaped quotes in values
    json_str = re.sub(r':\s*"([^"{}\n]*?)(?<!\\)"(?=\s*[:,}])', r': "\1\\"', json_str)
    # Broader pass for any remaining unescaped " not followed by key-like pattern
    json_str = re.sub(r'(?<!\\)"(?![\s:,}\]]|[^{}]*?:)', '\\"', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final fallback: strip any remaining outer noise
        json_str = json_str.strip().strip('```').strip()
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
    # Check for explicit error signals or tracebacks (block on errors)
    has_traceback = any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'KeyError' in t.get('content', '') or 'parse error' in t.get('content', '').lower())
        for t in turn_history
    )
    if proposed_finish.get('error') or has_traceback:
        return False, "Blocked due to error/traceback"
    # Count non-empty tool commands (ignore empty or status-only)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and t.get('role') == 'tool' and t.get('content') and not t.get('content', '').strip().startswith('status')
    )
    if cmd_count == 0:
        return False, "No commands executed"
    # Gate on bound/score feasibility (allow meets-bound even if suboptimal; reject suboptimal below bound)
    score = None
    for t in turn_history:
        if isinstance(t.get('content'), str) and 'score:' in t.get('content', ''):
            try:
                score = int(re.search(r'score:\s*(\d+)', t.get('content')).group(1))
            except (AttributeError, ValueError, TypeError):
                pass
    bound = proposed_finish.get('target_bound', 0)
    if score is not None and score >= bound:
        return True, ""
    # Reject suboptimal feasible once (unless repeated rejections)
    if proposed_finish.get('consecutive_rejections', 0) < 3 and bound > 0 and (score is None or score < bound):
        notice = "optim" if score is not None else "bound"
        return False, f"Suboptimal score {score} below bound {bound}"
    if proposed_finish.get('consecutive_rejections', 0) >= 3 and proposed_finish.get('target_bound', 0) > 0:
        # Avoid deadlock on repeated near-miss
        return True, ""
    # Additional keyword-based blocking for missing deliverable or voice rules
    content_str = ' '.join(
        str(t.get('content', '')) for t in turn_history if isinstance(t.get('content'), str)
    ).lower()
    if 'result.json' not in content_str and 'deliverable' not in content_str and proposed_finish.get('registered_deliverable') is None:
        if any(k in content_str for k in ('missing', 'file')):
            return False, "Missing registered deliverable"
    if any(k in content_str for k in ('caller', 'speak', 'silence', 'turn', 'hang', 'voice')):
        return False, "Voice block while caller speaking"
    return True, ""