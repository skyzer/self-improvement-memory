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
    # Robustly escape only unescaped inner double-quotes inside string values
    def escape_inner_quotes(m):
        s = m.group(0)
        # Escape unescaped " inside the string content (negative lookbehind)
        s = re.sub(r'(?<!\\)("(?:(?<!\\)"|[^"])*)"', lambda q: q.group(1).replace('"', '\\"') + '"', s)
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
    # Positive signals that allow completion
    full_output = (last.get('output') or '').lower()
    score_match = re.search(r'score:\s*(\d+)', full_output)
    bound = proposed_finish.get('target_bound', 0) if isinstance(proposed_finish, dict) else 0
    if score_match:
        score_val = int(score_match.group(1))
        if score_val >= bound and 'all checks passed' in full_output:
            return True, ""
    if full_output.strip() == 'done' or last.get('exit_code') == 0 and ('done' in full_output or 'all checks passed' in full_output):
        return True, ""
    # Check for registered deliverables via written_files
    required = proposed_finish.get('required_files', []) if isinstance(proposed_finish, dict) else []
    written = last.get('written_files', []) if isinstance(last, dict) else []
    if required and any(f in written for f in required):
        return True, ""
    # Block on suboptimal/feasible language, missing deliverables, or voice/caller protocol
    block_keywords = ['suboptimal', 'infeasible', 'missing', 'caller', 'speak', 'silence', 'turn', 'hang', 'voice', 'feasible but suboptimal']
    for kw in block_keywords:
        if kw in history_str or kw in proposed_str:
            return False, f"Blocked: detected {kw} in output"
    return True, ""