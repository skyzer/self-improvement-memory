import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Extract the first well-formed JSON object, tolerating leading text (<think>...), trailing commas, and inner quotes
    # Use non-greedy match with balanced braces approximation via regex
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix unescaped quotes inside string values (common in cmd strings)
    # Pattern: after :" or ," find content and escape internal unescaped "
    def escape_inner_quotes(m: re.Match) -> str:
        prefix = m.group(1)
        content = m.group(2)
        suffix = m.group(3)
        escaped = content.replace('"', '\\"')
        return prefix + escaped + suffix
    json_str = re.sub(r'([:\s]"([^"\\]*(?:\\.[^"\\]*)*))("(?=[,}\s]))', escape_inner_quotes, json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: strip any remaining leading non-JSON prefix
        json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Last resort balanced brace extraction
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
                candidate = re.sub(r'([:\s]"([^"\\]*(?:\\.[^"\\]*)*))("(?=[,}\s]))', escape_inner_quotes, candidate)
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    pass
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
    """Decide if completion is allowed. Rejects on tracebacks, missing deliverables, suboptimal notices. Allows when score meets bound."""
    notice = ""
    allow = True
    # Check for error tracebacks that indicate failure
    has_error = False
    all_output = []
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = turn.get('output') or ''
            all_output.append(out.lower())
            if any(err in out for err in ('Traceback', 'KeyError', 'Error', 'Exception')):
                has_error = True
    if has_error:
        allow = False
        notice = "Error detected in output"
        return allow, notice
    # Check proposed_finish
    if isinstance(proposed_finish, dict):
        task_complete = proposed_finish.get('task_complete', False)
        has_deliverable = 'deliverable' in proposed_finish or 'result' in proposed_finish or 'task_complete' in proposed_finish
        score_match = re.search(r'score[:\s]*(\d+)', json.dumps(proposed_finish) + ' '.join(all_output))
        score = int(score_match.group(1)) if score_match else 0
        target_bound = proposed_finish.get('target_bound', 0)
        if not task_complete:
            allow = False
            notice = "Task not marked complete"
        elif not has_deliverable:
            allow = False
            notice = "Missing registered deliverable"
        elif score >= target_bound and target_bound > 0:
            allow = True
            notice = ""
        else:
            # Suboptimal detection only if no sufficient score present
            text_to_check = json.dumps(proposed_finish).lower() + ' '.join(all_output)
            reject_keywords = ['suboptimal', 'better solution', 'rejecting']
            if any(kw in text_to_check for kw in reject_keywords):
                allow = False
                notice = "Suboptimal solution detected; rejecting once"
    return allow, notice