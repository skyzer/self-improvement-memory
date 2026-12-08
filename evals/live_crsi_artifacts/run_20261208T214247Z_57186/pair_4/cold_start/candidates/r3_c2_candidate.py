import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output. Robust to think blocks, trailing commas, inner quotes."""
    text = raw_text.strip()
    # Find last top-level JSON object, tolerating leading <think> blocks, decoys, nested structures
    # Use a regex that matches balanced {} at top level
    matches = list(re.finditer(r'(?s)\{.*?(?<!\\)\".*?\}(?<!\\)\".*?(?<!\\)\".*?\}|\{(?:[^{}]|(?R))*\})', text))
    if not matches:
        json_str = text
    else:
        json_str = matches[-1].group(0)
    # Clean trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robustly escape inner unescaped quotes inside string values (e.g. grep "error")
    # First, normalize common broken patterns
    json_str = re.sub(r':\s*"((?:[^"\\]|\\.)*?)(?<!\\)"(?=\s*[,}])', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
    # Broader pass for any remaining inner quotes in values
    def fix_quotes(m: re.Match) -> str:
        before = m.group(1)
        value = m.group(2)
        fixed = value.replace('"', '\\"')
        return f'{before}"{fixed}"'
    json_str = re.sub(r'([:\s]+)("(?:[^"]|\\")*?")', fix_quotes, json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: strip leading non-JSON prefix
        json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        # Balanced brace extraction as last resort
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
                try:
                    return json.loads(candidate)
                except json.JSONDecodeError:
                    pass
        # Ultimate fallback
        try:
            return json.loads(text)
        except json.JSONDecodeError:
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
    """Decide if completion is allowed. Rejects on tracebacks, missing deliverables, suboptimal notices.
    Allows high-score feasible solutions and pure conversational replies when appropriate."""
    notice = ""
    allow = True
    # Check for error tracebacks that indicate failure
    for turn in turn_history:
        if isinstance(turn, dict) and 'output' in turn:
            out = turn['output'] or ''
            if 'Traceback' in out or 'KeyError' in out or ('Error' in out and 'ALL CHECKS PASSED' not in out):
                allow = False
                notice = "Error detected in output"
                return allow, notice
    if not isinstance(proposed_finish, dict):
        return False, "Invalid finish proposal"
    task_complete = proposed_finish.get('task_complete', False)
    has_deliverable = any(k in proposed_finish for k in ('deliverable', 'result', 'output', 'file'))
    score = 0
    # Extract score from proposed_finish or history outputs
    text_to_check = json.dumps(proposed_finish).lower()
    score_match = re.search(r'score[:\s]*(\d+)', text_to_check)
    if score_match:
        score = int(score_match.group(1))
    else:
        for turn in turn_history:
            if isinstance(turn, dict) and 'output' in turn:
                out_lower = str(turn.get('output', '')).lower()
                m = re.search(r'score[:\s]*(\d+)', out_lower)
                if m:
                    score = int(m.group(1))
                    break
    target_bound = proposed_finish.get('target_bound', 0)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    # Core gate logic
    if task_complete and score >= target_bound:
        allow = True
        notice = ""
    elif not task_complete:
        allow = False
        notice = "Task not marked complete"
    elif not has_deliverable and len(turn_history) > 0:
        allow = False
        notice = "Missing registered deliverable"
    # Suboptimal / bound / feasible rejection only if score does NOT meet bound
    reject_keywords = ['suboptimal', 'better solution', 'rejecting', 'optim', 'bound', 'feasib']
    text_to_check += ' '.join(
        str(turn.get('output', '')).lower() for turn in turn_history if isinstance(turn, dict)
    )
    if any(kw in text_to_check for kw in reject_keywords) and score < target_bound:
        allow = False
        notice = "Suboptimal solution detected; rejecting once"
    # If we have a high score but were going to reject for missing deliverable, override if feasible
    if score >= target_bound and task_complete:
        allow = True
        notice = ""
    # Voice / caller speaking block (placeholder for voice mode)
    if any('speaking' in str(turn).lower() or 'voice' in str(turn).lower() for turn in turn_history):
        allow = False
        notice = "Caller is speaking; blocking completion"
    return allow, notice