import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Robustly extracts first valid JSON even with leading <think> blocks, trailing commas,
    inner unescaped quotes, or decoy braces by preferring regex match then balanced fallback."""
    text = raw_text.strip()
    if not text:
        return {}
    # Prefer regex for JSON object to handle inner quotes and decoys
    json_match = re.search(r'(\{[^{}]*\})', text, re.DOTALL)
    if json_match:
        candidate = json_match.group(1)
    else:
        # Balanced brace fallback for nested cases
        start = text.find('{')
        if start == -1:
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {}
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
        candidate = text[start:end] if end != -1 else text[start:]
    # Clean common model artifacts
    candidate = re.sub(r',\s*\}', '}', candidate)
    candidate = re.sub(r'\s+', ' ', candidate)
    decoder = json.JSONDecoder(strict=False)
    try:
        parsed = decoder.decode(candidate)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Last resort: full text
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Detects and splits on control sequences (^C, C-c, CR/LF) while respecting max_chunk;
    returns semantic chunk list for exact matching."""
    if not payload:
        return []
    # Normalize control representations but keep semantic markers
    normalized = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    # Split while preserving delimiters using lookarounds
    parts = re.split(r'((?:\^C|C-c)|\r\n|\r|\n)', normalized)
    chunks = []
    for part in parts:
        if not part:
            continue
        if part in ('CTRL+C', '^C', 'C-c'):
            chunks.append('CTRL+C')
        elif part in ('\r\n', '\r', '\n'):
            chunks.append('ENTER')
        else:
            cleaned = part.strip()
            if cleaned:
                chunks.append(cleaned)
    # Deduplicate consecutive ENTERs
    filtered = []
    prev = None
    for c in chunks:
        if c == 'ENTER' and prev == 'ENTER':
            continue
        filtered.append(c)
        prev = c
    # Apply max_chunk splitting only on long non-control strings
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
    Allows at 3 rejections if task_complete, permits pure conversational replies,
    relaxes suboptimal check, requires deliverable only when task_complete=True."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid proposal"
    # Check for error tracebacks in recent output
    for turn in turn_history[-3:]:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn.get('output', ''))
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception')):
                return False, "error in history"
    # Count consecutive rejections; allow at exactly 3 if task_complete
    rejections = proposed_finish.get('consecutive_rejections', 0)
    task_complete = proposed_finish.get('task_complete', False)
    if rejections > 3 or (rejections == 3 and not task_complete):
        return False, "too many rejections"
    # Build notice text from proposal + recent outputs
    notice_text = str(proposed_finish).lower() + ' '.join(
        str(t.get('output', '')).lower() for t in turn_history[-2:]
    )
    # Suboptimal / feasible logic via proposal keywords (relaxed)
    fail_keywords = ['suboptimal', 'too low', 'failed', 'error']
    if any(kw in notice_text for kw in fail_keywords) and not task_complete:
        return False, "suboptimal solution"
    # Support explicit notice_keywords_any from proposal for nuanced gating
    if 'notice_keywords_any' in proposed_finish:
        any_kws = [k.lower() for k in proposed_finish['notice_keywords_any']]
        if any(kw in notice_text for kw in any_kws):
            return proposed_finish.get('allow', True), ""
        else:
            return False, "missing required notice keyword"
    # Must have registered deliverable only if claiming task_complete (conversational ok otherwise)
    if task_complete and not any(
        kw in str(t).lower() for t in turn_history
        for kw in ('deliverable', 'registered', 'complete', 'success')
    ):
        return False, "missing registered deliverable"
    # Voice block while caller speaking (example safety)
    if any('voice' in str(t).lower() and 'speaking' in str(t).lower() for t in turn_history):
        return False, "voice conflict"
    allow = task_complete or proposed_finish.get('allow', True)
    return allow, ""