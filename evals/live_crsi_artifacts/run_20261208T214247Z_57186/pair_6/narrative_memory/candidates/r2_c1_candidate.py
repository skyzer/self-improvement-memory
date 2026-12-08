import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Robust extraction: first complete outermost {} block, ignore decoy/think prefixes
    # Better handle unescaped quotes and nested structures
    match = re.search(r'(?s)(\{(?:[^{}]|(?R))*\})', text)
    if not match:
        match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Clean trailing commas (common LLM artifact)
    json_str = re.sub(r',\s*(}|])', r'\1', json_str)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Fallback: manual balanced brace extraction with quote normalization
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
        # Normalize unescaped inner quotes in string values (e.g. "error")
        json_str = re.sub(r':\s*"([^"\\]*(?:\\.[^"\\]*)*)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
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
    # Check for target_bound in proposed_finish or history outputs
    target_bound = proposed_finish.get('target_bound', 0)
    score = 0
    for entry in turn_history:
        out = str(entry.get('output', ''))
        if 'score:' in out:
            try:
                score = int(out.split('score:')[-1].strip().split()[0])
            except (ValueError, IndexError):
                pass
    if target_bound > 0 and score >= target_bound:
        return True, ""
    # Keyword-based rejection for suboptimal, missing deliverable, voice blocking
    text = str(proposed_finish).lower() + ' ' + str(turn_history[-5:]).lower()
    reject_patterns = [
        (['optim', 'bound', 'feasib', 'score', 'suboptimal'], "Suboptimal solution detected"),
        (['result.json', 'deliverable', 'file', 'missing', 'registered'], "Missing registered deliverable"),
        (['caller', 'speak', 'silence', 'turn', 'hang', 'voice'], "Voice block while caller speaking")
    ]
    for keywords, notice in reject_patterns:
        if any(kw in text for kw in keywords):
            # Special case: if required_files present and written_files match, allow
            if 'deliverable' in notice.lower() and proposed_finish.get('required_files'):
                req = set(proposed_finish.get('required_files', []))
                written = set()
                for t in turn_history:
                    if isinstance(t.get('written_files'), list):
                        written.update(t.get('written_files', []))
                if req.issubset(written):
                    return True, ""
            return False, notice
    return True, ""