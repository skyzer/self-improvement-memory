import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Extract first top-level JSON object (non-greedy, skip think/prefix, balanced braces)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Remove trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Do not unescape; preserve valid JSON (inner quotes stay escaped or literal as emitted)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = payload.replace('C-c', 'CTRL+C').replace('^C', 'CTRL+C').replace('\r\n', '\n').replace('\r', '\n')
    lines = payload.split('\n')
    chunks: List[str] = []
    for i, line in enumerate(lines):
        if not line:
            if i > 0 or (i == 0 and len(lines) > 1):  # emit ENTER for newlines
                chunks.append('ENTER')
            continue
        # Split long lines; never insert ENTER between sub-chunks of one logical line
        for j in range(0, len(line), max_chunk):
            chunk = line[j:j + max_chunk]
            chunks.append(chunk)
    # Final ENTER if original ended with newline (or control)
    if payload.endswith(('\n', 'CTRL+C')) and (not chunks or chunks[-1] != 'ENTER'):
        chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on errors, missing deliverables, suboptimal notices."""
    if not turn_history:
        return True, ""
    # Scan full history for blocking patterns
    full_content = ' '.join(str(turn.get('output', '')) + str(turn.get('response', '')) for turn in turn_history).lower()
    error_patterns = ['json', 'parse', 'traceback', 'error:', 'exception']
    if any(pat in full_content for pat in error_patterns):
        return False, "Error in history"
    # Require evidence of registered deliverable
    deliverable_keywords = ['result.json', 'deliverable', 'output', 'file', 'registered']
    has_deliverable = any(kw in full_content for kw in deliverable_keywords)
    if not has_deliverable:
        return False, "Missing registered deliverable"
    # Block feasible/suboptimal notices
    notice = str(proposed_finish.get('notice', '')) + full_content
    block_keywords = ['optim', 'bound', 'feasib', 'score', 'suboptimal']
    if any(kw in notice.lower() for kw in block_keywords):
        return False, "Feasible suboptimal detected"
    # Allow clean completion
    if proposed_finish.get('task_complete', False):
        return True, ""
    return True, ""