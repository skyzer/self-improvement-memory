import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Strip common prefixes, think blocks, fences
    text = re.sub(r'^<think>.*?</think>\s*', '', text, flags=re.DOTALL)
    text = re.sub(r'```(?:json)?\s*', '', text)
    text = re.sub(r'```\s*$', '', text)
    text = text.strip()
    if not text.startswith('{'):
        obj_match = re.search(r'(\{.*\})', text, re.DOTALL)
        if obj_match:
            text = obj_match.group(1)
    try:
        # Use raw_decode to tolerate trailing commas, extra text, unescaped quotes in strings
        decoder = json.JSONDecoder()
        parsed, _ = decoder.raw_decode(text)
        return parsed
    except json.JSONDecodeError:
        # Final fallback: try stripping outer noise
        text = text.strip('{} ')
        try:
            return json.loads('{' + text + '}')
        except json.JSONDecodeError:
            raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport. Normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload or len(payload) > max_chunk:
        chunks = []
        for line in payload.splitlines(keepends=True):
            line = line.replace('\n', '')  # we'll add ENTER explicitly
            if len(line) > max_chunk:
                for i in range(0, len(line), max_chunk):
                    chunks.append(line[i:i + max_chunk])
            else:
                if line:
                    chunks.append(line)
        result = []
        for c in chunks:
            if c == 'CTRL+C':
                result.append('CTRL+C')
            elif c:
                result.append(c)
            result.append('ENTER')
        # dedup trailing ENTER if payload ended with newline
        if payload.endswith('\n') and result[-1] == 'ENTER' and len(result) > 1:
            pass  # keep it
        return result
    if payload in ('^C', 'C-c', 'CTRL+C'):
        return ['CTRL+C', 'ENTER']
    return [payload]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, tracebacks, suboptimal notices; allows pure conversational replies when finish proposed."""
    for turn in turn_history:
        if turn.get('parse_error'):
            return False, 'parse error detected'
        if 'Traceback' in str(turn.get('output', '')) or 'Error:' in str(turn.get('output', '')):
            return False, 'traceback detected'
    # Check proposed_finish
    if not proposed_finish or not isinstance(proposed_finish, dict) or not proposed_finish.get('task_complete', False):
        return False, 'invalid finish'
    # Suboptimal / missing deliverable detection (case-insensitive)
    all_text = ' '.join(str(turn.get('output', '')) for turn in turn_history).lower()
    notice_keywords = ['optim', 'bound', 'feasib', 'score', 'result.json', 'deliverable', 'file', 'missing']
    if any(kw in all_text for kw in notice_keywords):
        return False, 'suboptimal or missing deliverable notice'
    cmd_count = len([c for c in turn_history if c.get('cmd')])
    if cmd_count == 0:
        # allow pure conversational reply if finish is proposed
        return True, ''
    return True, ''