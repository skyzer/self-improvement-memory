import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
    # Extract JSON: prefer fenced, else last complete {} object (handles decoys)
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_matches = re.findall(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
        candidate = obj_matches[-1].strip() if obj_matches else text
    # Clean trailing commas (common LLM error)
    candidate = re.sub(r',\s*(\s*[}\]])', r'\1', candidate)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Final fallback on original cleaned text
        cleaned = re.sub(r',\s*(\s*[}\]])', r'\1', text)
        return json.loads(cleaned)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n')
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    chunks.append(line[i:i + max_chunk])
            else:
                chunks.append(line)
        result = []
        for c in chunks:
            c = c.replace('CTRL+C', 'CTRL+C')  # ensure canonical
            if c.endswith('\n'):
                result.append(c[:-1].rstrip('\r'))
                result.append('ENTER')
            else:
                result.append(c.rstrip('\r'))
        return result
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, tracebacks, or suboptimal notices; allows pure conversational if finish is valid."""
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Check for suboptimal or missing deliverable notices in history
    history_str = ' '.join(str(turn.get('output', '')) for turn in turn_history).lower()
    notice_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing']
    for kw in notice_keywords:
        if kw in history_str:
            return False, f'notice keyword: {kw}'
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        return True, ''  # allow pure conversational reply
    return True, ''