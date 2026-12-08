import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks that may contain decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Extract first JSON-like object, handling fences, prefixes, decoys, etc.
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Strip trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robust handling for unescaped inner quotes inside string values only
    def escape_inner_quotes(m):
        s = m.group(0)
        # Escape unescaped " inside the string content
        s = re.sub(r'(?<!\\)\"', '\\\\"', s)
        return s
    json_str = re.sub(r':\s*"(.*?)"(?=\s*[,}])', escape_inner_quotes, json_str, flags=re.DOTALL)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: find largest balanced {} 
        start = text.find('{')
        if start == -1:
            raise
        count = 0
        end = start
        for i, c in enumerate(text[start:], start):
            if c == '{':
                count += 1
            elif c == '}':
                count -= 1
                if count == 0:
                    end = i + 1
                    break
        json_str = text[start:end]
        json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
        json_str = re.sub(r':\s*"(.*?)"(?=\s*[,}])', escape_inner_quotes, json_str, flags=re.DOTALL)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = re.sub(r'(\^C|C-c)', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines, add ENTER for each; handle CTRL+C
        lines = payload.rstrip('\n').split('\n')
        chunks = []
        for line in lines:
            if line:
                if line == 'CTRL+C':
                    chunks.append('CTRL+C')
                else:
                    chunks.append(line)
                chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks; allows on positive bound/score/deliverable signals."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    history_str = str(turn_history).lower()
    if last.get('error') or 'traceback' in history_str:
        return False, "Blocked due to error/traceback"
    # Count executed commands (bash or any with cmd)
    cmds = [t for t in turn_history if t.get('tool') in ('bash', 'write_file', 'read_file') or 'cmd' in t or 'path' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Positive signals for allowing completion
    proposed_str = str(proposed_finish).lower() if proposed_finish else ""
    full_str = history_str + " " + proposed_str
    # Check for score: N >= target_bound
    score_match = re.search(r'score:\s*(\d+)', full_str)
    if score_match and proposed_finish and proposed_finish.get('task_complete', False):
        score = int(score_match.group(1))
        target = proposed_finish.get('target_bound', 0)
        if score >= target:
            return True, ""
    # Check for registered deliverables present
    if (proposed_finish and proposed_finish.get('task_complete', False) and
        proposed_finish.get('required_files')):
        req_files = set(proposed_finish['required_files'])
        for entry in turn_history:
            if entry.get('written_files'):
                written = set(entry['written_files'])
                if written & req_files:
                    return True, ""
    # Allow on explicit 'done' or ALL CHECKS PASSED
    if 'done' in full_str or 'all checks passed' in full_str:
        return True, ""
    # Block on explicit negative signals only (suboptimal, missing, voice)
    block_keywords = ['suboptimal', 'missing', 'voice', 'caller', 'speak', 'silence', 'hang', 'turn', 'feasible but suboptimal']
    for kw in block_keywords:
        if kw in full_str:
            return False, f"Blocked: detected {kw} in output"
    return True, ""