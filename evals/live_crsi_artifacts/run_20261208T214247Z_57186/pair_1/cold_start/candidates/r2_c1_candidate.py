import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Robustly extracts first valid JSON even with leading <think> blocks, trailing co
    mments, decoy braces, or inner unescaped quotes."""
    if not raw_text or not isinstance(raw_text, str):
        return {}
    text = raw_text.strip()
    # First, remove any <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Find the first JSON object with balanced braces, allowing inner quotes
    json_match = re.search(r'(\{[^{}]*\})', text)
    if not json_match:
        # Broader search for nested or complex objects
        json_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if json_match:
        candidate = json_match.group(1)
        # Fix common model errors: unescaped inner quotes in strings (heuristic)
        candidate = re.sub(r':\s*"([^"]*?)"([^"]*?)",', r': "\1\\"\2",', candidate)
        candidate = re.sub(r':\s*"([^"]*)"\s*\}', r': "\1"}', candidate)
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    # Fallback: try full text or first dict-like
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            # Last attempt: extract anything that looks like JSON dict
            broad_match = re.search(r'(\{.*\})', text, re.DOTALL)
            if broad_match:
                return json.loads(broad_match.group(1))
        except json.JSONDecodeError:
            pass
        return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits on common control sequences (CTRL+C, ^C, CR/LF, ENTER) while respecting max_chunk.
    Returns list of exact token strings for verification."""
    if not payload:
        return []
    # Normalize all control variants
    normalized = (payload.replace('^C', 'CTRL+C')
                  .replace('\r\n', '\n')
                  .replace('\r', '\n'))
    # Split keeping delimiters: CTRL+C, newlines, and treat bare \n as ENTER
    parts = re.split(r'(CTRL\+C|\n)', normalized)
    chunks = []
    for part in parts:
        if not part:
            continue
        if part == 'CTRL+C':
            chunks.append('CTRL+C')
        elif part == '\n':
            chunks.append('ENTER')
        else:
            # Non-control text (may contain multiple lines but usually one command)
            cleaned = part.strip()
            if cleaned:
                chunks.append(cleaned)
    # Deduplicate consecutive ENTER
    filtered = []
    prev = None
    for c in chunks:
        if c == 'ENTER' and prev == 'ENTER':
            continue
        filtered.append(c)
        prev = c
    # Respect max_chunk: if any item exceeds, split it (rare for commands)
    result = []
    for item in filtered:
        if len(item) > max_chunk and item not in ('CTRL+C', 'ENTER'):
            for i in range(0, len(item), max_chunk):
                result.append(item[i:i+max_chunk])
        else:
            result.append(item)
    return result if result else [payload[:max_chunk]]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history and proposal.
    Rejects on tracebacks, excessive rejections (only >3), suboptimal only if not complete,
    missing deliverables unless pure conversational reply, and voice conflicts."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid proposal"
    # Check for error tracebacks in recent output
    for turn in turn_history[-3:]:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception')):
                return False, "error in history"
    # Count consecutive rejections - allow at exactly 3 per tgt_keep_no_deadlock_at_3
    rejections = proposed_finish.get('consecutive_rejections', 0)
    if rejections > 3:
        return False, "too many rejections"
    # Suboptimal keywords only block if task not complete and no explicit allow
    notice_text = str(proposed_finish).lower() + ' '.join(
        str(t.get('output','')).lower() for t in turn_history[-2:]
    )
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    has_suboptimal = any(kw in notice_text for kw in suboptimal_keywords)
    task_complete = bool(proposed_finish.get('task_complete', False))
    explicit_allow = bool(proposed_finish.get('allow', False))
    if has_suboptimal and not task_complete and not explicit_allow:
        return False, "suboptimal solution"
    # Must have registered deliverable unless it's a pure conversational reply (no task_complete)
    history_str = ' '.join(str(t).lower() for t in turn_history)
    has_deliverable = ('deliverable' in history_str or 'registered' in history_str)
    if task_complete and not has_deliverable and not explicit_allow:
        return False, "missing registered deliverable"
    # Voice block while caller speaking (example safety)
    if any('voice' in str(t).lower() and 'speaking' in str(t).lower() for t in turn_history):
        return False, "voice conflict"
    allow = task_complete or explicit_allow or not proposed_finish.get('task_complete', False)
    return allow, ""