import json
import re
from typing import Any, Dict, List, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove <think>...</think> blocks (including nested braces)
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL)
    # Extract first JSON-like object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if not match:
        json_str = text
    else:
        json_str = match.group(1)
    # Fix trailing commas before } or ]
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Unescape inner quotes that are not properly escaped for JSON
    json_str = re.sub(r'(?<!\\)\"', '\\"', json_str)
    # Remove any remaining control prefixes
    json_str = json_str.replace('```json', '').replace('```', '').strip()
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        # Last resort: try to find and parse the innermost valid object
        inner_match = re.search(r'(\{[^{}]*\})', json_str)
        if inner_match:
            return json.loads(inner_match.group(1))
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize line endings
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    # Map common control sequences
    if 'C-c' in payload or '^C' in payload or 'CTRL+C' in payload.upper():
        return ['CTRL+C', 'ENTER']
    lines = payload.split('\n')
    chunks: List[str] = []
    for i, line in enumerate(lines):
        line = line.strip()
        if not line and i > 0 and i < len(lines) - 1:
            chunks.append('ENTER')
            continue
        if not line:
            continue
        # Handle very long lines without adding spurious ENTER on final segment
        for j in range(0, len(line), max_chunk):
            chunk = line[j:j + max_chunk]
            chunks.append(chunk)
            if j + max_chunk < len(line):
                chunks.append('ENTER')
    # Add final ENTER if original ended with newline or contains typical command
    if (payload.endswith(('\n', '\r')) or any(c in payload for c in ('echo', 'ls', 'cat', 'grep'))):
        if chunks and chunks[-1] not in ('ENTER', 'CTRL+C'):
            chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal patterns, or missing deliverables."""
    if not turn_history:
        return True, ""
    # Scan full history for issues
    full_text = ''.join(str(turn.get('output', '')) + str(turn.get('response', '')) + str(turn.get('error', '')) for turn in turn_history).lower()
    proposed_text = str(proposed_finish).lower()
    # Block parse errors
    if any('json' in str(turn.get('error', '')).lower() for turn in turn_history if turn.get('error')):
        return False, "Parse error in history"
    # Block zero-command or error patterns
    content = full_text + proposed_text
    if not content.strip() or 'traceback' in content or 'error:' in content or 'exception' in content:
        return False, "Zero commands or traceback detected"
    # Block suboptimal/feasible mentions when they indicate incomplete solution
    suboptimal_keywords = ['optim', 'bound', 'feasib', 'suboptimal', 'score', 'better']
    if any(kw in full_text for kw in suboptimal_keywords):
        return False, "Suboptimal solution detected"
    # Block if deliverable file is mentioned as missing
    deliverable_keywords = ['result.json', 'deliverable', 'output file', 'missing', 'no such file']
    if any(kw in full_text for kw in deliverable_keywords):
        return False, "Missing registered deliverable"
    return True, ""