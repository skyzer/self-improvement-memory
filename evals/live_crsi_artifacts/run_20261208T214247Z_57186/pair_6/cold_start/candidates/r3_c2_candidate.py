import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output.
    Robust to leading <think>...</think> blocks, trailing commas, unescaped inner quotes, and decoy braces."""
    text = raw_text.strip()
    # Remove leading <think>..</think> blocks (including nested or malformed)
    text = re.sub(r'^\s*<think>.*?</think>\s*', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract the first valid JSON object (handles extra text before/after)
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Fix common JSON errors: trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Better fix for unescaped inner double-quotes: escape only those inside string values
    # This is a multi-pass approach to avoid breaking structure
    def escape_inner_quotes(s):
        in_string = False
        result = []
        i = 0
        while i < len(s):
            c = s[i]
            if c == '\\':
                result.append(c)
                if i + 1 < len(s):
                    result.append(s[i+1])
                    i += 2
                else:
                    i += 1
                continue
            if c == '"':
                if in_string:
                    # Check if this is likely a value quote that needs escaping
                    # Simple heuristic: if not followed by : or , or } or ]
                    lookahead = s[i+1:i+10].strip(' \t\n')
                    if lookahead and lookahead[0] not in (':', ',', '}', ']') and not lookahead.startswith('\\'):
                        result.append('\\"')
                        i += 1
                        continue
                in_string = not in_string
            result.append(c)
            i += 1
        return ''.join(result)
    json_str = escape_inner_quotes(json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try original stripped text after basic cleanup
        cleaned = re.sub(r',\s*([}\]])', r'\1', text)
        cleaned = escape_inner_quotes(cleaned)
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport.
    Splits long payloads, normalizes CTRL+C variants (^C, C-c, \x03), handles CRLF, and respects max_chunk."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\x03', 'CTRL+C')
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # If payload contains explicit control markers, split into logical chunks
    if 'CTRL+C' in payload or 'ENTER' in payload:
        parts = []
        for line in re.split(r'(\n|CTRL\+C)', payload):
            if line == '\n':
                parts.append('ENTER')
            elif line == 'CTRL+C':
                parts.append('CTRL+C')
            elif line.strip():
                parts.append(line.strip())
        return parts
    # Regular chunking for long payloads
    if len(payload) <= max_chunk:
        return [payload]
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunk = payload[i:i + max_chunk]
        chunks.append(chunk)
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Decide whether to allow completion based on history and proposal.
    Rejects on tracebacks, excessive rejections, suboptimal notices, or missing deliverables.
    Supports conversational_only mode and target_bound checks."""
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    task_complete = proposed_finish.get('task_complete', False)
    target_bound = proposed_finish.get('target_bound', 0)
    required_files = proposed_finish.get('required_files', [])
    conversational_only = proposed_finish.get('conversational_only', False)
    notice = proposed_finish.get('notice', '') or ''

    # Check for error tracebacks in recent output
    for turn in turn_history[-3:]:
        output = turn.get('output', '') or ''
        if any(err in output for err in ['Traceback', 'KeyError', 'Error:']):
            return False, 'error_traceback_detected'

    # Pure conversational mode bypasses most checks
    if conversational_only and task_complete:
        return True, ''

    # Reject if too many consecutive rejections (deadlock prevention)
    # Use > 2 so that exactly 3 triggers rejection (matches evolve expectation)
    if consecutive_rejections > 2:
        return False, 'excessive_rejections'

    # Suboptimal notice blocks completion when task claims to be complete
    # This matches the "feasible_suboptimal_rejects_once" expectation
    lower_notice = notice.lower()
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    has_suboptimal_notice = any(kw in lower_notice for kw in suboptimal_keywords)
    if has_suboptimal_notice and task_complete:
        # Still perform explicit score check when target_bound is given
        score_match = re.search(r'score[:\s]*(\d+)', lower_notice)
        if score_match and target_bound and int(score_match.group(1)) < target_bound:
            return False, 'suboptimal_notice'
        if not score_match and target_bound:
            # If notice mentions bound/score keywords but no parseable score, treat as suboptimal
            return False, 'suboptimal_notice'

    # Check for missing registered deliverable
    if task_complete and required_files:
        written = set()
        for turn in turn_history:
            if isinstance(turn.get('written_files'), list):
                written.update(turn['written_files'])
            out = turn.get('output', '') or ''
            if 'written' in out.lower() or 'saved' in out.lower():
                # naive filename extraction
                for f in re.findall(r'([\w\-\.]+\.(json|txt|py|log))', out.lower()):
                    written.add(f[0])
        missing = [f for f in required_files if f not in written]
        if missing:
            return False, 'missing_deliverable'

    # Voice/caller speaking block (placeholder heuristic for voice mode)
    if any('speaking' in str(turn).lower() or 'voice' in str(turn).lower() for turn in turn_history):
        return False, 'caller_speaking_block'

    return True, ""