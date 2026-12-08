import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust extraction of outermost JSON block (handles think, decoy braces, prefixes)
    # Non-greedy match preferring last well-formed JSON after any <think> or decoy
    match = re.search(r'(?s)(?<=\n|^)\s*(\{.*\})', text)
    if not match:
        match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
    if not match:
        match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas (common LLM artifact)
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
    # Fix unescaped inner quotes ONLY inside cmd values (e.g. grep "error" -> grep \"error\")
    # Avoid over-matching by scoping to :\s*"..." near cmd
    json_str = re.sub(
        r'("cmd"\s*:\s*"((?:[^"\\]|\\.)*?)")',
        lambda m: '"cmd": "' + m.group(2).replace('"', '\\"') + '"',
        json_str
    )
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: balanced brace extraction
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
        json_str = re.sub(r',\s*(}|])', r'\1', json_str)
        # Re-apply cmd-specific quote escaping on fallback
        json_str = re.sub(
            r'("cmd"\s*:\s*"((?:[^"\\]|\\.)*?)")',
            lambda m: '"cmd": "' + m.group(2).replace('"', '\\"') + '"',
            json_str
        )
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport; normalizes CTRL+C variants."""
    if not payload:
        return []
    # Normalize control sequences
    payload = (payload.replace('^C', 'CTRL+C')
               .replace('C-c', 'CTRL+C')
               .replace('\r\n', '\n')
               .replace('\r', '\n'))
    if '\n' in payload or 'CTRL+C' in payload:
        # Split on newlines, handle ENTER and CTRL+C
        parts = re.split(r'(\n|CTRL\+C)', payload)
        chunks = []
        for part in parts:
            if not part:
                continue
            if part == '\n':
                chunks.append('ENTER')
            elif part == 'CTRL+C':
                chunks.append('CTRL+C')
            elif part.strip():
                chunks.append(part.strip())
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    chunks = []
    for i in range(0, len(payload), max_chunk):
        chunks.append(payload[i:i + max_chunk])
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on errors, insufficient cmds, or specific notice keywords."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    if last.get('error') or 'traceback' in str(last).lower():
        return False, "Blocked due to error/traceback"
    cmds = [t for t in turn_history if t.get('tool') == 'bash' or 'cmd' in t]
    if len(cmds) == 0:
        return False, "Blocked: zero commands executed"
    # Parse error check
    if any('parse' in str(t).lower() and 'error' in str(t).lower() for t in turn_history):
        return False, "Blocked due to parse error"
    # Score / bound check: allow if meets or exceeds target_bound
    score_match = re.search(r'score[:\s]*(\d+)', str(last.get('output', '')))
    score = int(score_match.group(1)) if score_match else 0
    target_bound = proposed_finish.get('target_bound', 0)
    if (proposed_finish.get('task_complete') and score < target_bound and
        proposed_finish.get('consecutive_rejections', 0) < 3):
        return False, "Suboptimal solution detected"
    # Registered deliverable check
    required = proposed_finish.get('required_files', [])
    if required:
        delivered = last.get('written_files', [])
        if not any(f in delivered for f in required):
            return False, "Missing registered deliverable"
    # Keyword-based rejection for other cases (voice, etc.)
    text = str(proposed_finish).lower() + ' ' + str(turn_history[-5:]).lower()
    reject_patterns = [
        (['caller', 'speak', 'silence', 'turn', 'hang', 'voice'], "Voice block while caller speaking")
    ]
    for keywords, notice in reject_patterns:
        if any(kw in text for kw in keywords):
            return False, notice
    return True, ""