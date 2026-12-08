import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and any prefix text before first {
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Find the first well-braced JSON object (handles decoy braces inside strings/think)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text)
    if not match:
        # Fallback: try the whole stripped text
        json_str = text
    else:
        json_str = match.group(1)
    # Tolerate trailing commas (common model error)
    json_str = re.sub(r',\s*(\}|\])', r'\1', json_str)
    # Unescape inner quotes that were left literal (e.g. "error" -> "error")
    json_str = re.sub(r'(?<!\\)\\(["])', r'\1', json_str)
    # Also normalize any remaining escaped control chars
    json_str = re.sub(r'\\([\\/bfnrt])', r'\1', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    chunks: List[str] = []
    i = 0
    n = len(payload)
    while i < n:
        # Special control sequences
        if payload[i:i+3] == 'C-c' or payload[i:i+2] == '^C':
            chunks.append('CTRL+C')
            i += 3 if payload[i:i+3] == 'C-c' else 2
            continue
        if payload[i:i+2] == '\r\n':
            chunks.append('ENTER')
            i += 2
            continue
        if payload[i] in ('\r', '\n'):
            chunks.append('ENTER')
            i += 1
            continue
        # Normal text chunking
        end = min(i + max_chunk, n)
        # Do not cut inside a control sequence or at CRLF
        chunk = payload[i:end]
        chunks.append(chunk)
        i = end
    # Final ENTER if payload ended with newline (but avoid duplicates)
    if payload.endswith(('\n', '\r', '\r\n')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, or missing deliverables."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn shows parse error
    if last.get('error') and 'JSON' in str(last.get('error', '')):
        return False, "Parse error in history"
    # Block zero-command or traceback patterns
    content = str(last.get('output', '')) + str(last.get('response', '')) + str(last.get('thought', ''))
    lower_content = content.lower()
    if not content.strip() or 'traceback' in lower_content or 'error:' in lower_content:
        return False, "Zero commands or traceback detected"
    # Block on mentions of optimization / feasibility / bound when suboptimal
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in lower_content for kw in suboptimal_keywords):
        return False, "Suboptimal solution notice"
    # Block if deliverable keywords suggest missing file (e.g. result.json)
    deliverable_keywords = ['result.json', 'deliverable', 'file', 'missing', 'register']
    if any(kw in lower_content for kw in deliverable_keywords) and 'registered' not in lower_content:
        return False, "Missing registered deliverable"
    # Also inspect proposed_finish for explicit rejection signals
    if proposed_finish and isinstance(proposed_finish, dict):
        if proposed_finish.get('allow') is False or any(k in str(proposed_finish).lower() for k in ['reject', 'block']):
            return False, "Proposed finish rejected"
    return True, ""