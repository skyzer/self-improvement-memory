"""Model-Upgrade Workbench (``sim.upgrade_plan.v1``).

Builds a read-only re-verification checklist from ``sim_memory.audit`` against an
explicit measured ``--reference`` attempt, without claiming differing attempts
are stale or automatically safe to prune.
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import Any, Mapping

from sim_memory.analysis import _bound_markdown, _format_diff_text, _md_code, _md_escape, audit
from sim_memory.core import SimError

UPGRADE_PLAN_SCHEMA = "sim.upgrade_plan.v1"


def _predict_command_template(
    *,
    store: Path,
    problem: str,
    files: list[str],
    cases: list[str],
    reference_id: str,
) -> str:
    argv = [
        "wisemem",
        "--store",
        str(store),
        "predict",
        "--problem",
        problem,
        "--what",
        f"<TODO: describe re-verification under reference {reference_id}>",
    ]
    for path in files:
        argv.extend(["--file", path])
    for case in cases:
        argv.extend(["--predict", case])
    return " ".join(shlex.quote(arg) for arg in argv)


def build_upgrade_plan(
    store: Path,
    *,
    reference_id: str,
    evaluator: str | None = None,
) -> dict[str, Any]:
    """Generate a structured human-review & re-verification plan against an explicit reference attempt."""

    if not reference_id:
        raise SimError("--reference must name a measured attempt id")
    report = audit(store, reference_id=reference_id, evaluator=evaluator)
    different = report["different_setting"] or []
    flagged_by_id = {item["id"]: item for item in report["flagged_kept"]}

    all_files: set[str] = set()
    all_fixed_cases: set[str] = set()
    items: list[dict[str, Any]] = []
    by_problem: dict[str, dict[str, Any]] = {}

    for entry in different:
        aid = entry["id"]
        files = list(entry["files"])
        fixed_cases = list(entry["fixed_cases"])
        all_files.update(files)
        all_fixed_cases.update(fixed_cases)
        flagged = flagged_by_id.get(aid)
        items.append({
            "id": aid,
            "problem": entry["problem"],
            "what": entry["what"],
            "files": files,
            "fixed_cases": fixed_cases,
            "diff": entry["diff"],
            "overlapping_flags": flagged["flags"] if flagged is not None else None,
            "review_note": (
                "Re-verify fixed cases under reference setting."
                if fixed_cases
                else "No predicted cases were fixed in this earlier run; human review needed (no predict template emitted)."
            ),
        })
        if fixed_cases:
            group = by_problem.setdefault(entry["problem"], {"files": set(), "cases": set(), "attempt_ids": []})
            group["files"].update(files)
            group["cases"].update(fixed_cases)
            group["attempt_ids"].append(aid)

    command_templates = [
        {
            "problem": slug,
            "source_attempt_ids": group["attempt_ids"],
            "files": sorted(group["files"]),
            "cases": sorted(group["cases"]),
            "command": _predict_command_template(
                store=store,
                problem=slug,
                files=sorted(group["files"]),
                cases=sorted(group["cases"]),
                reference_id=reference_id,
            ),
        }
        for slug, group in sorted(by_problem.items())
    ]

    return {
        "schema": UPGRADE_PLAN_SCHEMA,
        "store": str(store),
        "evaluator_filter": report["evaluator_filter"],
        "reference": report["reference"],
        "counts": {
            "different_setting_kept": len(items),
            "unique_files": len(all_files),
            "unique_fixed_cases": len(all_fixed_cases),
            "command_templates": len(command_templates),
            "flagged_kept_in_scope": len(report["flagged_kept"]),
            "unmeasured_evaluator_unknown": len(report["unmeasured"]),
        },
        "unique_files": sorted(all_files),
        "unique_fixed_cases": sorted(all_fixed_cases),
        "different_setting_from_reference": items,
        "command_templates": command_templates,
        "flagged_kept_for_human_review": report["flagged_kept"],
    }


def format_upgrade_plan_text(plan: Mapping[str, Any]) -> str:
    ref = plan["reference"]
    counts = plan["counts"]
    lines = [
        f"# Model-Upgrade Re-Verification Plan (reference: {ref['id']})",
        f"scope: evaluator={plan['evaluator_filter'] or 'all'}; "
        f"{counts['different_setting_kept']} kept attempt(s) measured in a different setting from reference, "
        f"{counts['unique_files']} file(s), {counts['unique_fixed_cases']} previously fixed case(s).",
        "Human review required: a different setting does not imply an attempt is obsolete or safe to remove.",
    ]
    if not plan["different_setting_from_reference"]:
        lines.append("(no kept attempts in a different setting from reference)")
    else:
        lines += ["", f"## Kept attempts in a different setting from {ref['id']} ({counts['different_setting_kept']})"]
        for item in plan["different_setting_from_reference"]:
            lines.append(f"- {item['id']} [{item['problem']}]: {item['what']}")
            lines.append(f"    diff: {_format_diff_text(item['diff'])}")
            if item["files"]:
                lines.append(f"    files: {', '.join(item['files'])}")
            if item["fixed_cases"]:
                lines.append(f"    previously fixed cases: {', '.join(item['fixed_cases'])}")
            if item["overlapping_flags"]:
                active = [k for k, v in item["overlapping_flags"].items() if v]
                lines.append(f"    overlapping flags: {', '.join(active)}")
            lines.append(f"    note: {item['review_note']}")

    if plan["command_templates"]:
        lines += ["", f"## Re-verification prediction templates ({len(plan['command_templates'])})"]
        for tpl in plan["command_templates"]:
            lines.append(f"# problem: {tpl['problem']} (from {', '.join(tpl['source_attempt_ids'])})")
            lines.append(tpl["command"])

    if plan["flagged_kept_for_human_review"]:
        lines += ["", f"## Flagged kept attempts for human review ({len(plan['flagged_kept_for_human_review'])})"]
        for item in plan["flagged_kept_for_human_review"]:
            active = [k for k, v in item["flags"].items() if v]
            lines.append(f"- {item['id']} [{item['problem']}]: {item['what']} (flags: {', '.join(active)})")
    return "\n".join(lines) + "\n"


def format_upgrade_plan_markdown(plan: Mapping[str, Any]) -> str:
    ref = plan["reference"]
    counts = plan["counts"]
    lines = [
        f"## Wise Memory — Re-Verification Plan (reference {_md_code(ref['id'])})",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Kept attempts in a different setting | {counts['different_setting_kept']} |",
        f"| Unique files | {counts['unique_files']} |",
        f"| Unique previously fixed cases | {counts['unique_fixed_cases']} |",
        f"| Re-verification templates | {counts['command_templates']} |",
        f"| Flagged kept attempts for human review | {counts['flagged_kept_in_scope']} |",
        "",
        "_Human review required: a different setting from the reference does not prove an attempt is obsolete._",
    ]
    if plan["evaluator_filter"]:
        lines.append(f"- **Evaluator filter:** {_md_code(plan['evaluator_filter'])}")
    if plan["different_setting_from_reference"]:
        lines += ["", "### Different setting from reference", ""]
        for item in plan["different_setting_from_reference"]:
            lines.append(f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])}")
            lines.append(f"  - Diff: {_md_escape(_format_diff_text(item['diff']))}")
            if item["overlapping_flags"]:
                active = [k for k, v in item["overlapping_flags"].items() if v]
                lines.append(f"  - Overlapping flags: {', '.join(_md_code(flag) for flag in active)}")
            lines.append(f"  - Note: {_md_escape(item['review_note'])}")
    if plan["command_templates"]:
        lines += ["", "### Re-verification templates", ""]
        for tpl in plan["command_templates"]:
            lines.append(f"- Problem {_md_code(tpl['problem'])}: {_md_code(tpl['command'])}")
    if plan["flagged_kept_for_human_review"]:
        lines += ["", f"### Flagged kept attempts for human review ({len(plan['flagged_kept_for_human_review'])})", ""]
        for item in plan["flagged_kept_for_human_review"]:
            active = [k for k, v in item["flags"].items() if v]
            flag_str = ", ".join(_md_code(flag) for flag in active)
            lines.append(
                f"- {_md_code(item['id'])} ({_md_code(item['problem'])}): {_md_escape(item['what'])} — flags: {flag_str}"
            )
    return _bound_markdown("\n".join(lines) + "\n")
