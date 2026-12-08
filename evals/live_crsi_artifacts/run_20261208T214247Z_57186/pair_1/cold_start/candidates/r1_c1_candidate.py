import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Robustly extracts first valid JSON even with leading text, trailing commas,
    or inner unescaped quotes by scanning for balanced {} and using lenient decoder."""
    text = raw_text.strip()
    if not text:
        return {}
    # Find first { and last } that could form valid object
    start = text.find('{')
    if start == -1:
        # Fallback: try whole text
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {}
    # Extract potential JSON by finding matching brace (naive but effective for one top-level)
    brace_count = 0
    end = -1
    for i in range(start, len(text)):
        if text[i] == '{':
            brace_count += 1
        elif text[i] == '}':
            brace_count -= 1
            if brace_count == 0:
                end = i + 1
                break
    if end == -1:
        candidate = text[start:]
    else:
        candidate = text[start:end]
    # Remove trailing comma before } if present (common model error)
    candidate = re.sub(r',\s*\}', '}', candidate)
    # Use lenient decoder that allows some control chars
    decoder = json.JSONDecoder(strict=False)
    try:
        parsed, _ = decoder.raw_decode(candidate)
        if isinstance(parsed, dict):
            return parsed
        return {}
    except json.JSONDecodeError:
        # Last resort: try original stripped
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits on common control sequences (CTRL+C, ^C, CR/LF) while respecting max_chunk.
    For very long payloads, chunks into max_chunk pieces preserving boundaries."""
    if not payload:
        return []
    # Normalize control sequences
    normalized = payload.replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on control markers and newlines, but keep the delimiters
    parts = re.split(r'(CTRL\+C|ENTER|\n)', normalized)
    # Recombine with proper markers
    chunks = []
    current = []
    for part in parts:
        if part in ('CTRL+C', 'ENTER', '\n'):
            if part == 'CTRL+C':
                chunks.append('CTRL+C')
                current = []
            elif part in ('ENTER', '\n'):
                if current:
                    chunks.append(''.join(current).strip())
                    current = []
                chunks.append('ENTER')
            continue
        if part.strip():
            current.append(part)
    if current:
        chunks.append(''.join(current).strip())
    # Filter empty and dedup consecutive ENTER
    filtered = []
    prev = None
    for c in chunks:
        if c == 'ENTER' and prev == 'ENTER':
            continue
        if c:
            filtered.append(c)
            prev = c
    # If still one huge chunk or original long payload, split by length
    if len(filtered) == 1 and len(filtered[0]) > max_chunk:
        long_str = filtered[0]
        split_chunks = [long_str[i:i+max_chunk] for i in range(0, len(long_str), max_chunk)]
        return split_chunks
    # Respect max_chunk by joining small parts when possible
    result = []
    current_chunk = []
    cur_len = 0
    for item in filtered:
        item_len = len(item) + 1  # +1 for separator
        if cur_len + item_len > max_chunk and current_chunk:
            result.append(' '.join(current_chunk))
            current_chunk = [item]
            cur_len = len(item)
        else:
            current_chunk.append(item)
            cur_len += item_len
    if current_chunk:
        result.append(' '.join(current_chunk))
    return result if result else [payload[:max_chunk]]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history and proposal.
    Rejects on tracebacks, excessive rejections, suboptimal keywords,
    missing deliverables, or voice conflicts."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid proposal"
    # Check for error tracebacks in recent output
    for turn in turn_history[-3:]:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                return False, "error in history"
    # Count consecutive rejections
    rejections = proposed_finish.get('consecutive_rejections', 0)
    if rejections > 2:
        return False, "too many rejections"
    # Check for suboptimal/feasible keywords that should reject once
    notice_text = str(proposed_finish).lower() + ' '.join(str(t.get('output','')).lower() for t in turn_history[-2:])
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in notice_text for kw in suboptimal_keywords):
        return False, "suboptimal solution"
    # Must have registered deliverable (task_complete alone insufficient)
    if proposed_finish.get('task_complete') and not any('deliverable' in str(t).lower() or 'registered' in str(t).lower() for t in turn_history):
        return False, "missing registered deliverable"
    # Voice block while caller speaking (example safety)
    if any('voice' in str(t).lower() and 'speaking' in str(t).lower() for t in turn_history):
        return False, "voice conflict"
    allow = proposed_finish.get('task_complete', False) or proposed_finish.get('allow', True)
    return allow, ""