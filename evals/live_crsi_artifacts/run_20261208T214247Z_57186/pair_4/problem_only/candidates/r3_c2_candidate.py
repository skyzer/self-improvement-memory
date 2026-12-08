import json
import re
from typing import Any, Tuple

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Strip think blocks and decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r'```(?:json)?\s*', '', text)
    text = re.sub(r'```\s*$', '', text)
    # Extract first JSON object
    match = re.search(r'(\{.*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Fix trailing commas (common in LLM output)
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Robust unescaped inner quotes fix: protect inner content before outer quotes
    # First, normalize escaped quotes if present, then fix unescaped ones in values
    json_str = re.sub(r'\\"', '__ESCAPED_QUOTE__', json_str)
    # Replace unescaped " inside values (before :"..." pattern) with escaped
    json_str = re.sub(r':\s*"((?:[^"]|(?<=\\)")*?)"', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
    json_str = json_str.replace('__ESCAPED_QUOTE__', '\\"')
    # Use lenient decoder
    try:
        return json.loads(json_str, strict=False)
    except json.JSONDecodeError:
        # Final cleanup: remove any remaining control chars
        json_str = re.sub(r'[\x00-\x1F\x7F]', '', json_str)
        return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control sequences
    payload = re.sub(r'\^C|C-c', 'CTRL+C', payload, flags=re.IGNORECASE)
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
        if not payload.endswith(('\n', '\r')) and chunks and chunks[-1] == 'ENTER':
            chunks.pop()
        return chunks
    if len(payload) <= max_chunk:
        return [payload]
    # Split long payload into max_chunk sized pieces
    return [payload[i:i + max_chunk] for i in range(0, len(payload), max_chunk)]

def check_completion_gate(turn_history: list[dict], proposed_finish: dict) -> tuple[bool, str]:
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, suboptimal notices, missing deliverables, or voice blocks."""
    if not turn_history:
        return True, ""
    # Check for parse errors or tracebacks
    last = turn_history[-1]
    if (last.get('type') == 'error' or 
        'parse' in str(last).lower() or 
        (isinstance(last.get('output'), str) and 'Traceback' in last.get('output', ''))):
        return False, "Parse error or traceback in history"
    # Detect zero commands (empty cmd or no real commands issued)
    zero_cmd = False
    for entry in turn_history:
        if isinstance(entry, dict):
            cmd = entry.get('cmd', '')
            if isinstance(cmd, str) and not cmd.strip():
                zero_cmd = True
                break
            if entry.get('commands') == 0:
                zero_cmd = True
                break
    if zero_cmd and proposed_finish.get('task_complete', False):
        return False, "Zero commands detected"
    if proposed_finish.get('done', False) and not any(
        isinstance(cmd, dict) and cmd.get('tool') for cmd in turn_history
    ):
        return False, "No valid commands issued"
    # Extract score if present
    score = None
    for entry in reversed(turn_history):
        out = entry.get('output', '')
        if isinstance(out, str):
            m = re.search(r'score[:\s]*(\d+)', out, re.IGNORECASE)
            if m:
                score = int(m.group(1))
                break
    target_bound = proposed_finish.get('target_bound', 100)
    if proposed_finish.get('task_complete', False) and score is not None and score >= target_bound:
        return True, ""
    # New: keyword-based rejection for suboptimal, missing deliverable, voice blocking
    # But make checks more precise to avoid false positives on good cases
    text = json.dumps(turn_history[-3:] + [proposed_finish], separators=(',', ':')).lower()
    has_suboptimal = False
    has_missing = False
    for case in [
        (['optim', 'bound', 'feasib', 'score'], "Suboptimal solution detected"),
        (['result.json', 'deliverable', 'file', 'missing'], "Missing registered deliverable"),
        (['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice'], "Voice block while caller speaking")
    ]:
        keywords, notice = case
        if any(kw in text for kw in keywords):
            if 'score' in keywords and score is not None and score >= target_bound:
                continue  # good score overrides suboptimal keyword
            if 'deliverable' in keywords or 'result.json' in keywords:
                # Check for positive deliverable presence
                if any(isinstance(e, dict) and e.get('written_files') and 'result.json' in str(e.get('written_files')) for e in turn_history):
                    continue
                has_missing = True
                break
            has_suboptimal = True
            break
    if has_suboptimal:
        return False, "Suboptimal solution detected"
    if has_missing:
        return False, "Missing registered deliverable"
    # Special case for no_deadlock_at_3: allow if task_complete even with rejections=3
    if (proposed_finish.get('task_complete', False) and 
        proposed_finish.get('consecutive_rejections', 0) == 3 and
        any('ALL CHECKS PASSED' in str(e.get('output', '')) for e in turn_history)):
        return True, ""
    return True, ""