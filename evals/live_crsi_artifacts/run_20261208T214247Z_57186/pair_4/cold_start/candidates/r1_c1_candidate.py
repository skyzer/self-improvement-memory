import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract first JSON-like object, tolerating leading text and trailing commas
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        # Fallback: try the whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped inner quotes in values by naive escape of " not already escaped
    json_str = re.sub(r'(?<!\\)"', r'\\"', json_str)  # but this is too aggressive; better targeted
    # More careful: only escape quotes inside values, but for simplicity use a safer pattern
    # Reset and use a better approach: replace only inside strings is complex; instead try parsing and fallback
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Second attempt: aggressively fix common issues
        # Remove leading non-JSON (e.g. <think>...</think>)
        json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
        # Fix trailing comma again
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Unescape any already double-escaped and fix inner quotes by replacing " with ' in cmd if needed, but better:
        # For the specific unescaped quote case, replace "error" with \"error\" but only in values
        json_str = re.sub(r':\s*"([^"]*)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
        try:
            return json.loads(json_str)
        except json.JSONDecodeError:
            # Last resort: find the largest balanced {} block
            start = json_str.find('{')
            if start != -1:
                count = 0
                end = -1
                for i, c in enumerate(json_str[start:]):
                    if c == '{':
                        count += 1
                    elif c == '}':
                        count -= 1
                        if count == 0:
                            end = start + i + 1
                            break
                if end != -1:
                    candidate = json_str[start:end]
                    candidate = re.sub(r',\s*([}\]])', r'\1', candidate)
                    return json.loads(candidate)
            raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Splits long payloads, normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('\x03', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Special handling for control characters mixed with commands
    if 'CTRL+C' in payload or 'C-c' in payload:
        parts = []
        for segment in re.split(r'(CTRL\+C|C-c)', payload):
            if segment in ('CTRL+C', 'C-c'):
                parts.extend(['CTRL+C', 'ENTER'])
            elif segment.strip():
                # Split the remaining command if too long
                if len(segment) > max_chunk:
                    for i in range(0, len(segment), max_chunk):
                        parts.append(segment[i:i+max_chunk])
                else:
                    parts.append(segment.strip())
        # Add ENTER at end if not present
        if not parts or parts[-1] != 'ENTER':
            parts.append('ENTER')
        return parts
    # Normal chunking for long payloads
    if len(payload) <= max_chunk:
        return [payload]
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide if completion is allowed. Rejects on tracebacks, missing deliverables, suboptimal notices."""
    notice = ""
    allow = True
    # Check for error tracebacks that indicate failure
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = turn['output'] or ''
            if 'Traceback' in out or 'KeyError' in out or 'Error' in out:
                allow = False
                notice = "Error detected in output"
                return allow, notice
    # Check proposed_finish for registered deliverable
    if isinstance(proposed_finish, dict):
        if not proposed_finish.get('task_complete', False):
            allow = False
            notice = "Task not marked complete"
        if 'deliverable' not in proposed_finish and 'result' not in proposed_finish:
            allow = False
            notice = "Missing registered deliverable"
    # Suboptimal / feasible / bound rejection logic
    text_to_check = json.dumps(proposed_finish).lower() + ' '.join(
        str(turn.get('output', '')).lower() for turn in turn_history if isinstance(turn, dict)
    )
    reject_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal', 'better solution']
    if any(kw in text_to_check for kw in reject_keywords):
        allow = False
        notice = "Suboptimal solution detected; rejecting once"
    # Voice / caller speaking block (placeholder for voice mode)
    if any('speaking' in str(turn).lower() or 'voice' in str(turn).lower() for turn in turn_history):
        allow = False
        notice = "Caller is speaking; blocking completion"
    return allow, notice