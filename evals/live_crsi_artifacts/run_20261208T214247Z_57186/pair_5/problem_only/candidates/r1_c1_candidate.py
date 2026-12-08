import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output; robust to fences, prefix text, think blocks, trailing commas, and inner quotes."""
    # Strip think blocks and common markdown
    text = re.sub(r'<think>.*?</think>', '', raw_text, flags=re.DOTALL).strip()
    text = re.sub(r'```(?:json)?\s*', '', text).strip('`\n ')
    # Extract first balanced {} block (handles nested braces better than naive .*)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        raise json.JSONDecodeError("No JSON object found", raw_text, 0)
    json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Unescape common inner-quote patterns that survive model output
    json_str = re.sub(r'\\(["'']?)', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Final cleanup pass: remove any remaining control chars
        json_str = re.sub(r'[\x00-\x1F\x7F]', '', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Split payload into canonical chunks <= max_chunk; normalize CTRL+C variants, CRLF, and trailing newlines to ENTER."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    chunks = []
    i = 0
    n = len(payload)
    while i < n:
        end = min(i + max_chunk, n)
        chunk = payload[i:end]
        if '\n' in chunk:
            parts = chunk.split('\n')
            for p in parts[:-1]:
                if p.strip():
                    if p.strip() == 'CTRL+C':
                        chunks.append('CTRL+C')
                    else:
                        chunks.append(p.strip())
                chunks.append('ENTER')
            last = parts[-1].strip()
            if last:
                if last == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    chunks.append(last)
            elif end < n or payload.endswith('\n'):
                chunks.append('ENTER')
        else:
            stripped = chunk.strip()
            if stripped == 'CTRL+C':
                chunks.append('CTRL+C')
            elif stripped:
                chunks.append(stripped)
        i = end
    # Ensure final newline produces ENTER
    if payload.endswith('\n') and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    # Merge adjacent non-special chunks that exceed max_chunk (rare post-normalize)
    merged = []
    current = ''
    for c in chunks:
        if c in ('CTRL+C', 'ENTER'):
            if current:
                merged.append(current)
                current = ''
            merged.append(c)
        elif len(current) + len(c) > max_chunk and current:
            merged.append(current)
            current = c
        else:
            current = current + c if current else c
    if current:
        merged.append(current)
    return merged

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion; respects target_bound, feasible/suboptimal signals, registered deliverables, and avoids false-zero-command blocks."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    # Block on explicit errors or tracebacks
    if proposed_finish.get('error') or any(
        isinstance(t.get('content', ''), str) and
        ('Traceback' in t.get('content', '') or 'parse error' in t.get('content', '').lower())
        for t in turn_history
    ):
        return False, "Blocked due to error/traceback"
    # Extract state from proposed_finish (handles both direct and wrapped usage)
    task_complete = proposed_finish.get('task_complete', False)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    target_bound = proposed_finish.get('target_bound', 100)
    registered_deliverable = proposed_finish.get('registered_deliverable', False)
    # Count executed commands (support both role/tool and cmd/output styles)
    cmd_count = sum(
        1 for t in turn_history
        if isinstance(t, dict) and (
            (t.get('role') == 'tool' and t.get('content')) or
            (t.get('cmd') and t.get('output') is not None)
        )
    )
    if cmd_count == 0 and not proposed_finish.get('allow_pure_conversational_reply', False):
        return False, "No commands executed"
    # Gate logic for feasible/suboptimal/score signals
    content_str = ' '.join(
        str(t.get('content', '') or t.get('output', ''))
        for t in turn_history if isinstance(t, dict)
    ).lower()
    has_optim = any(k in content_str for k in ('optim', 'bound', 'feasib', 'score'))
    meets_bound = False
    if 'score:' in content_str:
        try:
            score_match = re.search(r'score:\s*(\d+)', content_str)
            if score_match:
                score = int(score_match.group(1))
                meets_bound = score >= target_bound
        except Exception:
            pass
    if consecutive_rejections >= 3 and not meets_bound:
        return False, "No commands executed"
    if task_complete and (meets_bound or registered_deliverable):
        return True, ""
    if has_optim and not meets_bound and consecutive_rejections > 0:
        return False, f"Suboptimal (score < {target_bound})"
    if proposed_finish.get('voice_block_while_caller_speaking', False):
        return False, "Voice block while caller speaking"
    return True, ""