import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Remove leading <think>...</think> blocks
    text = re.sub(r'^<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    # Extract first JSON-like object
    json_match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not json_match:
        candidate = text
    else:
        candidate = json_match.group(1)
    # Remove trailing commas before } or ]
    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
    # Improved robust escape for inner unescaped quotes inside cmd values
    candidate = re.sub(
        r'("cmd"\s*:\s*"[^"]*?)(?<!\\)(")([^"]*?")',
        lambda m: m.group(1) + '\\"' + m.group(3),
        candidate,
        flags=re.DOTALL
    )
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Last resort: try to find and parse any JSON substring with better pattern
        json_match2 = re.search(r'(\{[^{}]*\})', text, re.DOTALL)
        if json_match2:
            try:
                return json.loads(json_match2.group(1))
            except json.JSONDecodeError:
                pass
        # Final fallback: replace common unescaped quotes in strings
        candidate = re.sub(r':\s*"(.*?)"(?=\s*[},])', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', candidate)
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits control sequences, respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences and line endings
    normalized = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C')
    normalized = normalized.replace('\r\n', '\n').replace('\r', '\n')
    # Split on control markers, preserving them as tokens
    parts = re.split(r'(CTRL\+C|\n)', normalized)
    chunks = []
    current = []
    current_len = 0
    for part in parts:
        if not part:
            continue
        if part == 'CTRL+C':
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append('CTRL+C')
            continue
        if part == '\n':
            if current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            chunks.append('ENTER')
            continue
        # Regular text; split on whitespace while preserving separators
        words = re.split(r'(\s+)', part)
        for word in words:
            if not word:
                continue
            if current_len + len(word) > max_chunk and current:
                chunks.append(''.join(current))
                current = []
                current_len = 0
            current.append(word)
            current_len += len(word)
    if current:
        chunks.append(''.join(current))
    # Fallback for very long payloads without controls
    if len(normalized) > max_chunk * 2 and not any(c in normalized for c in ('CTRL+C', 'ENTER')):
        return [normalized[i:i+max_chunk] for i in range(0, len(normalized), max_chunk)]
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion. Uses proposed_finish flags/keywords for flexible rejection on suboptimal, missing deliverables, voice blocks."""
    if not proposed_finish or not isinstance(proposed_finish, dict):
        return False, "invalid finish"
    # Check for error tracebacks in history
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = str(turn['output'] or '')
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception')):
                return False, "error_in_history"
    # Use proposed_finish to drive notice-based rejection (flexible, avoids false positives)
    notice = str(proposed_finish.get('notice', '') or '').lower()
    if 'notice_keywords_any' in proposed_finish:
        reject_kws = [k.lower() for k in proposed_finish['notice_keywords_any']]
        if any(kw in notice for kw in reject_kws):
            return False, "suboptimal_notice"
    # Must have registered deliverable or task_complete flag (flexible check)
    if proposed_finish.get('task_complete', False):
        if 'required_files' in proposed_finish:
            req_files = proposed_finish['required_files']
            registered = False
            for turn in turn_history:
                if isinstance(turn, dict) and 'written_files' in turn:
                    written = turn.get('written_files', [])
                    if any(f in written for f in req_files):
                        registered = True
                        break
            if not registered:
                return False, "missing_deliverable"
    elif not proposed_finish.get('deliverable', False):
        return False, "missing_deliverable"
    # Voice / caller speaking block - use proposed_finish flag or keywords
    if proposed_finish.get('end_call', False):
        voice_kws = ('caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice')
        for turn in turn_history:
            if isinstance(turn, dict):
                out = str(turn.get('output', '') or '').lower()
                caller_speaking = turn.get('caller_speaking', False)
                if caller_speaking or any(kw in out for kw in voice_kws):
                    return False, "voice_block"
    return True, ""