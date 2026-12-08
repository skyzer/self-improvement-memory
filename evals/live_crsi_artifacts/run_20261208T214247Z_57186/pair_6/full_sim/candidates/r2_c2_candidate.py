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
    # Robust escape for unescaped inner double-quotes inside string values only
    def escape_inner_quotes(m):
        s = m.group(0)
        # Escape unescaped " inside the string content
        s = re.sub(r'(?<!\\)("(?:(?<!\\)\\"|[^"])*(?<!\\)")', lambda q: q.group(1).replace('"', '\\"'), s)
        return s
    json_str = re.sub(r'"(?:[^"\\]|\\.)*"', escape_inner_quotes, json_str)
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
        json_str = re.sub(r'"(?:[^"\\]|\\.)*"', escape_inner_quotes, json_str)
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
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, tracebacks, suboptimal language, missing deliverables, or voice protocol violations."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    history_str = str(turn_history).lower()
    proposed_str = str(proposed_finish).lower() if proposed_finish else ""
    if last.get('error') or 'traceback' in history_str:
        return False, "Blocked due to error/traceback"
    # Count executed commands (bash or any with cmd)
    cmds = [t for t in turn_history if t.get('tool') in ('bash', 'write_file', 'read_file') or 'cmd' in t or 'path' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Simple parse error check via history flags
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Refined block logic: allow positive bound/score/deliverable when task_complete and meets criteria
    task_complete = proposed_finish.get('task_complete', False) if proposed_finish else False
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0) if proposed_finish else 0
    target_bound = proposed_finish.get('target_bound', 0) if proposed_finish else 0
    required_files = proposed_finish.get('required_files', []) if proposed_finish else []
    # Check for positive signals
    has_bound_score = any(k in history_str or k in proposed_str for k in ['score:', 'bound', 'optim'])
    has_deliverable = any(f in str(last.get('written_files', [])) for f in required_files) or any(f in history_str for f in required_files)
    if task_complete:
        if target_bound > 0 and has_bound_score and 'ALL CHECKS PASSED' in str(last.get('output', '')):
            if 'score:' in str(last.get('output', '')):
                try:
                    score_match = re.search(r'score:\s*(\d+)', str(last.get('output', '')))
                    if score_match and int(score_match.group(1)) >= target_bound:
                        return True, ""
                except:
                    pass
        if required_files and has_deliverable:
            return True, ""
    # Block on suboptimal/feasible language, missing deliverables, or voice/caller protocol
    block_keywords = ['suboptim', 'feasib', 'missing', 'caller', 'speak', 'silence', 'turn', 'hang', 'voice']
    for kw in block_keywords:
        if kw in history_str or kw in proposed_str:
            return False, f"Blocked: detected {kw} in output"
    # Allow clean completion
    return True, ""