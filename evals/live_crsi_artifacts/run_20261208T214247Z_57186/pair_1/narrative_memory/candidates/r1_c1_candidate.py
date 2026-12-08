import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first JSON-like object, handling markdown fences, prefixes, think blocks, etc.
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        # Fallback: try full text if no braces found
        json_str = text
    else:
        json_str = match.group(1)
    # Tolerate trailing commas (common in LLM output)
    json_str = re.sub(r',\s*(\s*[}\]])', r'\1', json_str)
    # Tolerate unescaped inner quotes by normalizing common patterns
    json_str = re.sub(r':\s*"([^"]*?)"([^"\n]*?)(?=[,}])', r': "\1\2"', json_str)
    # Remove any remaining control prefixes or think artifacts
    json_str = re.sub(r'^.*?(\{)', r'\1', json_str, flags=re.DOTALL)
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: replace problematic inner quotes
        json_str = re.sub(r'(?<!\\)"', '\\"', json_str)
        json_str = re.sub(r'\\"([^"]*?)\\"', r'"\1"', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    # Split on newlines; emit ENTER for blank lines or after controls
    lines = payload.split('\n')
    chunks: List[str] = []
    for line in lines:
        line = line.strip()
        if not line:
            if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
                chunks.append('ENTER')
            continue
        if line in ('CTRL+C', 'C-c', '^C'):
            chunks.append('CTRL+C')
            chunks.append('ENTER')
            continue
        # Split long lines into max_chunk pieces
        for i in range(0, len(line), max_chunk):
            chunk = line[i:i + max_chunk]
            chunks.append(chunk)
            if i + max_chunk < len(line):
                chunks.append('ENTER')
    # Final ENTER if payload ended with newline or control
    if (payload.endswith(('\n', '\r')) or 'CTRL+C' in payload) and chunks and chunks[-1] != 'ENTER':
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal outputs, voice blocks, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', ''))
    if not content.strip() or 'Traceback' in content or 'Error:' in content:
        return False, "Zero commands or traceback detected"
    # New: keyword-based rejection for suboptimal, voice, missing deliverable
    lower_content = content.lower()
    notice_keywords = ["optim", "bound", "feasib", "score", "voice", "caller", "speaking", "result.json", "deliverable", "file", "missing"]
    if any(kw in lower_content for kw in notice_keywords):
        return False, "Suboptimal, voice, or missing deliverable detected"
    # Also inspect proposed_finish
    if proposed_finish and isinstance(proposed_finish, dict):
        finish_str = str(proposed_finish).lower()
        if any(kw in finish_str for kw in ["optim", "bound", "feasib", "score", "voice", "missing"]):
            return False, "Suboptimal or missing deliverable in proposal"
    return True, ""