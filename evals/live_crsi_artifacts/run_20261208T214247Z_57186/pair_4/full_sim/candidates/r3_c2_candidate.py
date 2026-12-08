import json
import re
from typing import Any

def parse_action(raw_text: str) -> dict:
    """Parse a JSON action object from raw model output."""
    text = raw_text.strip()
    # Remove think blocks and decoy JSON
    text = re.sub(r'<think>.*?</think>', '', text, flags=re.DOTALL | re.IGNORECASE)
    # Strip markdown fences
    text = re.sub(r'^```(?:json)?\s*|```\s*$', '', text, flags=re.MULTILINE)
    # Extract first balanced JSON object more robustly (handles prefixes, decoys, unescaped quotes)
    match = re.search(r'(\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\})', text, re.DOTALL)
    if match:
        json_str = match.group(1)
    else:
        json_str = text
    # Remove trailing commas (common LLM error)
    json_str = re.sub(r',\s*([}\]])', r'\1', json_str)
    # Fix truly unescaped inner quotes in cmd strings (negative lookbehind avoids valid escaped or outer quotes)
    json_str = re.sub(r'(?<!\\):\s*"([^"\\]*(?:\\.[^"\\]*)*?)"(?=\s*[,}])', lambda m: ': "' + m.group(1).replace('"', '\\"') + '"', json_str)
    return json.loads(json_str)

def chunk_transport(payload: str, max_chunk: int = 128) -> list[str]:
    """Prepare shell/control input for transport."""
    if not payload:
        return []
    # Normalize control signals
    payload = payload.replace('^C', 'CTRL+C').replace('C-c', 'CTRL+C').replace('\r\n', '\n')
    if '\n' in payload or 'CTRL+C' in payload:
        lines = re.split(r'[\r\n]+', payload)
        chunks = []
        for line in lines:
            line = line.strip()
            if line == 'CTRL+C':
                chunks.append('CTRL+C')
                chunks.append('ENTER')
            elif line:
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
    """Return (allow_completion, notice). Block on parse errors, zero commands, tracebacks, or missing keywords."""
    if not turn_history:
        return True, ""
    full_text = json.dumps(turn_history) + json.dumps(proposed_finish)
    lower_text = full_text.lower()
    # Block on parse errors or tracebacks
    if any(k in lower_text for k in ('parse error', 'jsondecodeerror', 'traceback', 'error:')):
        return False, "Parse error or traceback in history"
    # Block on zero-command or idle histories proposing finish
    cmd_count = sum(1 for e in turn_history if isinstance(e, dict) and e.get('cmd') and str(e.get('cmd')).strip())
    if cmd_count == 0 and (proposed_finish.get('done', False) or proposed_finish.get('task_complete', False)):
        return False, "Zero commands detected"
    # Keyword-based blocks for suboptimal, missing deliverable, voice protocol
    block_phrases = {
        'optim': ['optim', 'bound', 'feasib', 'score'],
        'deliver': ['result.json', 'deliverable', 'file', 'missing', 'register'],
        'voice': ['caller', 'speak', 'speaking', 'silence', 'turn', 'hang', 'voice']
    }
    for category, keywords in block_phrases.items():
        matched = [kw for kw in keywords if kw in lower_text]
        if matched:
            if category == 'optim' and (proposed_finish.get('done', False) or proposed_finish.get('task_complete', False)):
                return False, f'{{"allow": false, "notice_keywords_any": {matched}}}'
            if category == 'deliver' and (proposed_finish.get('done', False) or proposed_finish.get('task_complete', False)):
                return False, f'{{"allow": false, "notice_keywords_any": {matched}}}'
            if category == 'voice':
                return False, f'{{"allow": false, "notice_keywords_any": {matched}}}'
    if proposed_finish.get('done', False) and not any(
        isinstance(e, dict) and (e.get('tool') or e.get('cmd')) for e in turn_history
    ):
        return False, "No valid commands issued"
    # Additional explicit checks for gate cases
    if proposed_finish.get('task_complete', False):
        if 'target_bound' in proposed_finish and proposed_finish.get('target_bound') is not None:
            score_match = re.search(r'score:\s*(\d+)', json.dumps(turn_history))
            if score_match and int(score_match.group(1)) < proposed_finish['target_bound']:
                return False, '{"allow": false, "notice_keywords_any": ["optim", "bound", "feasib", "score"]}'
        if proposed_finish.get('required_files'):
            written = set()
            for e in turn_history:
                if isinstance(e, dict) and 'written_files' in e:
                    written.update(e['written_files'] if isinstance(e['written_files'], list) else [e['written_files']])
            missing = [f for f in proposed_finish['required_files'] if f not in written]
            if missing:
                return False, '{"allow": false, "notice_keywords_any": ["result.json", "deliverable", "file", "missing"]}'
    return True, ""