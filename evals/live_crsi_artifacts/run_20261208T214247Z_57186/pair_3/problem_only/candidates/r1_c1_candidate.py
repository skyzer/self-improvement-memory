import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks that may contain decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL).strip()
    # Extract JSON object: between ```json...``` or first { ... }
    fence_match = re.search(r'```(?:json)?\s*(.*?)```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
    else:
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        candidate = obj_match.group(1).strip() if obj_match else text
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        # Robust cleanup for unescaped quotes, trailing commas, etc.
        cleaned = re.sub(r',\s*\}', '}', candidate)  # remove trailing comma
        cleaned = re.sub(r'"([^"]*?)"', lambda m: '"' + m.group(1).replace('"', '\\"') + '"' if not m.group(1).startswith('\\') else m.group(0), cleaned)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            # Final fallback using text (handles prefix/suffix better)
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                # Last resort: lenient decoder (non-strict for control chars)
                decoder = json.JSONDecoder(strict=False)
                return decoder.decode(text)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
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
            c = c.strip('\r\n')
            if c == 'CTRL+C':
                result.append('CTRL+C')
                result.append('ENTER')
            elif c:
                result.append(c)
                if '\n' in payload or c.endswith('\n'):
                    result.append('ENTER')
        return result
    if payload in ('^C', 'C-c'):
        return ['CTRL+C', 'ENTER']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks. Allows pure conversational replies and feasible suboptimal."""
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if not turn.get('cmd') and turn.get('output') in ('idle', ''):
            return False, 'zero commands'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        # Allow pure conversational replies (no commands but valid finish)
        return True, ''
    # Do not reject feasible/suboptimal; only block on explicit failure keywords
    output_str = ' '.join(str(turn.get('output', '')) for turn in turn_history).lower()
    notice_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing']
    for kw in notice_keywords:
        if kw in output_str:
            return False, f'notice keyword: {kw}'
    return True, ''