import json
import re
from typing import Any, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy content
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE)
    # Extract first JSON object (improved to handle inner braces/quotes better)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Fix trailing commas (common LLM error)
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Better handling of unescaped quotes inside cmd strings (targeted heuristic)
    json_str = re.sub(r'("cmd"\s*:\s*"[^"]*?)(?<!\\)"([^"]*?"\s*,)', r'\1\\"\2', json_str)
    json_str = re.sub(r'("cmd"\s*:\s*"[^"]*?)(?<!\\)"([^"]*?"\s*\})', r'\1\\"\2', json_str)
    # Use lenient decoder
    decoder = json.JSONDecoder(strict=False)
    try:
        return decoder.decode(json_str)
    except json.JSONDecodeError:
        # Final fallback: try to find and parse any valid object with relaxed inner quotes
        match = re.search(r'(\{.*\})', json_str, re.DOTALL)
        if match:
            cleaned = match.group(1)
            cleaned = re.sub(r':\s*"(.*?)"(?=\s*[,}])', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', cleaned)
            try:
                return json.loads(cleaned)
            except json.JSONDecodeError:
                pass
        raise

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c|CTRL-C|ctrl-c', 'CTRL+C', payload, flags=re.IGNORECASE)
    payload = payload.replace('\r\n', '\n').replace('\r', '\n')
    if '\n' in payload:
        lines = payload.splitlines(keepends=False)
        chunks = []
        for line in lines:
            if line.strip() == 'CTRL+C':
                chunks.append('CTRL+C')
                chunks.append('ENTER')
                continue
            if line.strip():
                chunks.append(line)
            chunks.append('ENTER')
        if not payload.endswith('\n') and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> Tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal scores, missing deliverables, or voice protocol violations."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    last_str = str(last).lower()
    if (last.get('type') == 'error' or 'parse' in last_str or 
        (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', ''))):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    has_valid_cmd = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '') or entry.get('command', '') or entry.get('cmd_line', '')
            if isinstance(cmd, str) and cmd.strip():
                has_valid_cmd = True
            if entry.get('commands') == 0:
                return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not has_valid_cmd:
        return False, "No valid commands issued"
    # Parse score from last output if present
    score = proposed_finish.get('score')
    if score is None:
        for entry in reversed(turn_history):
            out = entry.get('output', '')
            if isinstance(out, str):
                m = re.search(r'score[:\s]*(\d+)', out, re.IGNORECASE)
                if m:
                    score = int(m.group(1))
                    break
    task_complete = proposed_finish.get('task_complete', False) or proposed_finish.get('done', False)
    target_bound = proposed_finish.get('target_bound', 100)
    consecutive_rejections = proposed_finish.get('consecutive_rejections', 0)
    if task_complete and score is not None and score < target_bound and consecutive_rejections < 3:
        return False, "Suboptimal solution notice"
    # Require registered deliverable (explicit required_files or keywords)
    required = proposed_finish.get('required_files', [])
    if task_complete and required:
        written = set()
        for entry in turn_history:
            if isinstance(entry, dict) and 'written_files' in entry:
                written.update(entry.get('written_files', []))
        for req in required:
            if req not in written:
                return False, "Missing registered deliverable"
    # Voice/call protocol: block while caller speaking
    notice_text = str(proposed_finish).lower() + ' ' + ' '.join(str(e).lower() for e in turn_history[-3:])
    voice_keywords = ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    if any(kw in notice_text for kw in voice_keywords):
        return False, "Voice block while caller speaking"
    return True, ""