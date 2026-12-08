"""Non-destructive, manifest-backed migration from legacy memory stores.

Routes legacy inputs strictly by epistemology:
  - Standing operational constraints/preferences/facts -> directives.json
  - Unverified harness traps / skill-curator edits / claude-mem episodes ->
    quarantine.json (NEVER into verified ledger.json!).

Every source file is hashed (SHA-256) and recorded in `migration_manifest.json`
with its exact disposition (`imported_directive`, `quarantined_legacy`,
`archived_snapshot`, `skipped`) so cutover coverage can be audited and rolled back.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .core import SIMError, SIMStore
from .locking import atomic_write_json
from .privacy import sanitize_prose_for_quarantine

_RESERVED_STORE_FILES = frozenset({
    "ledger.json",
    "proposals.json",
    "quarantine.json",
    "directives.json",
    ".lock",
})


def _validate_manifest_out(manifest_out: str | Path, *, source_path: Path, store: SIMStore) -> Path:
    """Refuse overwriting untouched migration sources or reserved SIM store artifacts."""
    out = Path(manifest_out).expanduser().resolve()
    src = source_path.expanduser().resolve()
    if out.is_dir():
        raise SIMError(f"manifest_out must be a file path, not a directory: {out}")
    if out == src:
        raise SIMError(f"manifest_out must not overwrite migration source: {out}")
    if src.is_dir() and out.is_relative_to(src):
        raise SIMError(f"manifest_out must not live inside migration source directory {src}: {out}")
    store_root = store.store_dir.expanduser().resolve()
    for fname in _RESERVED_STORE_FILES:
        if out == (store_root / fname).resolve():
            raise SIMError(f"manifest_out must not overwrite reserved SIM store file: {out}")
    return out

_HARNESS_KEYWORDS = (
    "harness", "replay", "review", "prompt", "gate", "ci", "sigterm", "compaction",
    "browser", "worktree", "skill", "curator", "hook", "guard", "interlock", "judge",
    "regression", "test", "parser", "loop", "handoff", "watcher",
)
_DECOY_KEYWORDS = ("decoy", "defaultdb", "stale", "read-only archive", "never use")
_CONSTRAINT_KEYWORDS = ("founder", "rule", "never ", "must ", "no tests on", "no outbound", "bars ", "always ")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _extract_markdown_summary(text: str, filename: str) -> str:
    """Extract a concise one-line summary from a markdown memory note."""
    # Strip YAML frontmatter if present.
    body = text
    if body.startswith("---"):
        parts = body.split("---", 2)
        if len(parts) == 3:
            fm = parts[1]
            m_desc = re.search(r"^description:\s*(.+)$", fm, re.M)
            m_name = re.search(r"^name:\s*(.+)$", fm, re.M)
            if m_name and m_desc:
                return sanitize_prose_for_quarantine(f"{m_name.group(1).strip()}: {m_desc.group(1).strip()}", max_len=320)
            body = parts[2]
    lines = [ln.strip().lstrip("#*- ").strip() for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("```")]
    if not lines:
        return f"Legacy note: {filename}"
    joined = " — ".join(lines[:2])
    return sanitize_prose_for_quarantine(joined, max_len=320)


def _classify_note(filename: str, text: str) -> tuple[str, str]:
    """Return (disposition, category_or_kind) for a markdown memory file."""
    lower = f"{filename} {text[:800]}".lower()
    if any(k in lower for k in _DECOY_KEYWORDS):
        return "directive", "decoy"
    if any(k in lower for k in ("founder rule", "founder (", "founder ", "standing rule")):
        return "directive", "constraint"
    if any(k in lower for k in _HARNESS_KEYWORDS):
        return "quarantine", "legacy_harness_note"
    if any(k in lower for k in _CONSTRAINT_KEYWORDS):
        return "directive", "constraint"
    if filename.lower().startswith(("release-", "sch-", "sky-")) or "outcome" in filename.lower():
        return "archive", "historical_snapshot"
    return "quarantine", "legacy_memory_note"


def migrate_claude_memory_dir(
    memory_dir: str | Path,
    store: SIMStore,
    *,
    scope: str,
    manifest_out: str | Path,
    max_directives: int = 60,
) -> dict[str, Any]:
    """Inventory and migrate a Claude Code project memory directory non-destructively.

    Original files are NEVER modified or deleted. High-priority standing
    constraints/decoys are distilled into `directives.json` (up to `max_directives`);
    harness/process notes go into `quarantine.json` as `legacy_harness_note`;
    historical snapshots are indexed in the manifest as `archived_snapshot`.
    """
    src_dir = Path(memory_dir).expanduser().resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"memory directory not found: {src_dir}")
    out_path = _validate_manifest_out(manifest_out, source_path=src_dir, store=store)

    store.init()
    files = sorted(p for p in src_dir.glob("*.md") if p.is_file())
    entries: list[dict[str, Any]] = []
    counts = {"imported_directive": 0, "quarantined_legacy": 0, "archived_snapshot": 0, "skipped": 0}
    directives_added = 0

    # Prioritize MEMORY.md index links first so active standing rules get directive slots first.
    index_order: list[str] = []
    mem_index = src_dir / "MEMORY.md"
    if mem_index.is_file():
        for match in re.finditer(r"\]\(([^)]+\.md)\)", mem_index.read_text(encoding="utf-8", errors="replace")):
            index_order.append(match.group(1))
    order_rank = {name: i for i, name in enumerate(index_order)}
    files.sort(key=lambda p: (order_rank.get(p.name, 10_000_000), p.name))

    for fpath in files:
        fhash = _sha256_file(fpath)
        if fpath.name in ("MEMORY.md", "MEMORY-archive.md", "MEMORY-traps.md"):
            entries.append({
                "file": fpath.name,
                "sha256": fhash,
                "disposition": "archived_snapshot",
                "reason": "legacy_index_file",
            })
            counts["archived_snapshot"] += 1
            continue

        text = fpath.read_text(encoding="utf-8", errors="replace")
        summary = _extract_markdown_summary(text, fpath.name)
        target, kind = _classify_note(fpath.name, text)
        in_active_index = fpath.name in order_rank

        if target == "directive" and in_active_index and directives_added < max_directives:
            try:
                d = store.upsert_directive(
                    scope=scope,
                    category=kind,
                    summary=summary,
                    source=f"legacy_memory:{fpath.name}",
                    source_sha256=fhash,
                )
                directives_added += 1
                counts["imported_directive"] += 1
                entries.append({
                    "file": fpath.name,
                    "sha256": fhash,
                    "disposition": "imported_directive",
                    "target_id": d["id"],
                    "category": kind,
                })
                continue
            except Exception:
                # Fall through to quarantine if public prose check rejects or budget is full.
                pass

        if target == "archive" and not in_active_index:
            counts["archived_snapshot"] += 1
            entries.append({
                "file": fpath.name,
                "sha256": fhash,
                "disposition": "archived_snapshot",
                "reason": kind,
            })
            continue

        q = store.add_quarantine_item(
            kind=kind,
            summary=summary,
            source=f"legacy_memory:{fpath.name}",
            source_sha256=fhash,
            problem_hint=fpath.stem.replace("-", " "),
            provenance={"scope": scope, "in_active_index": in_active_index},
        )
        counts["quarantined_legacy"] += 1
        entries.append({
            "file": fpath.name,
            "sha256": fhash,
            "disposition": "quarantined_legacy",
            "target_id": q["quarantine_id"],
            "kind": kind,
        })

    manifest = {
        "schema": "sim.migration_manifest.v1",
        "migrated_at": _utc_now(),
        "source_dir": str(src_dir),
        "store_dir": str(store.store_dir),
        "scope": scope,
        "total_files": len(files),
        "counts": counts,
        "entries": entries,
    }
    atomic_write_json(out_path, manifest)
    return manifest


def migrate_hermes_curator_ledger(
    curator_jsonl: str | Path,
    store: SIMStore,
    *,
    manifest_out: str | Path,
) -> dict[str, Any]:
    """Import Hermes `.curator_ledger.jsonl` skill mutations into quarantine.json as baseline provenance."""
    src = Path(curator_jsonl).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"curator ledger not found: {src}")
    out_path = _validate_manifest_out(manifest_out, source_path=src, store=store)
    store.init()
    entries: list[dict[str, Any]] = []
    imported = 0
    for idx, line in enumerate(src.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        row_hash = hashlib.sha256(line.encode("utf-8")).hexdigest()
        skill = str(row.get("skill") or "unknown")
        action = str(row.get("action") or "mutate")
        actor = str(row.get("actor") or "curator")
        ts = str(row.get("ts") or "")
        summary = f"Hermes {actor} {action} on skill '{skill}' at {ts}"
        q = store.add_quarantine_item(
            kind="legacy_hermes_curator",
            summary=summary,
            source=f"hermes_curator:{row.get('id', idx)}",
            source_sha256=row_hash,
            problem_hint=f"skill:{skill}",
            provenance={"actor": actor, "action": action, "skill": skill, "ts": ts},
        )
        imported += 1
        entries.append({"line": idx, "id": row.get("id"), "sha256": row_hash, "quarantine_id": q["quarantine_id"]})

    manifest = {
        "schema": "sim.migration_manifest.v1",
        "migrated_at": _utc_now(),
        "source_file": str(src),
        "store_dir": str(store.store_dir),
        "imported_curator_events": imported,
        "entries": entries,
    }
    atomic_write_json(out_path, manifest)
    return manifest
