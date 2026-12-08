import json
import re
from typing import Any

def _extract_json(text: str) -> str | None:
    text = text.strip()
    if not text:
        return None
    # First try to find JSON inside ```json ... ``` or ``` ... ```
    fence_match = re.search(r'```(?:json)?\s*(.*?)\s*```', text, re.DOTALL)
    if fence_match:
        candidate = fence_match.group(1).strip()
        if candidate:
            return candidate
    # Find the first top-level balanced JSON object
    for match in re.finditer(r'(\{[^{}]*\})', text):
        candidate = match.group(1)
        try:
            json.loads(candidate)
            return candidate
        except json.JSONDecodeError:
            continue
    # Fallback: try the whole stripped text
    return text

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    candidate = _extract_json(raw_text)
    if not candidate:
        raise json.JSONDecodeError("No JSON found", raw_text, 0)
    return json.loads(candidate)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Split on newlines, preserving the newline as a separate ENTER token when present
    lines = payload.splitlines(keepends=True)
    chunks = []
    for line in lines:
        if not line:
            continue
        if len(line) > max_chunk:
            for i in range(0, len(line), max_chunk):
                chunk = line[i:i + max_chunk]
                chunks.append(chunk)
        else:
            chunks.append(line)
    # Normalize final ENTER if the original ended with newline
    if payload.endswith(('\n', '\r', '\r\n')) and (not chunks or chunks[-1] != 'ENTER'):
        if chunks and chunks[-1].endswith(('\n', '\r', '\r\n')):
            chunks[-1] = chunks[-1].rstrip()  # remove trailing newline from last payload
            chunks.append('ENTER')
    return chunks

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Blocks on parse errors, zero commands, or tracebacks."""
    if not turn_history:
        return True, ""
    last = turn_history[-1]
    # Block if last turn indicates a parse error or traceback
    if isinstance(last.get("output"), str) and (
        "JSONDecodeError" in last["output"] or
        "Traceback" in last["output"] or
        last["output"].strip().startswith("ERROR")
    ):
        return False, "Blocked due to parse error or traceback"
    # Block zero-command finishes
    if proposed_finish.get("commands") == 0:
        return False, "Blocked zero commands"
    return True, ""