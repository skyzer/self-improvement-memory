"""Zero-manual model-stamping recorder (``wisemem-agent record``).

Wraps ``wisemem.measure`` (and ``wisemem_cloud.converters`` for ``go-test`` /
``node-test``) while automatically detecting the currently running coding-agent
harness, model, and effort via ``detect_runtime()`` and stamping them onto
``setting.labels`` (and ``stated_by_author``) so future model switches are
detected automatically with zero manual tagging.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from wisemem.core import SimError, measure, short_text
from wisemem.readers import read_eval_json, read_junit
from wisemem_cloud.converters import _parse_metric_pairs, convert_file

from .detect import detect_runtime


def _stamp_runtime_labels(
    reading: dict[str, Any],
    runtime: Mapping[str, Any],
    extra_labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    setting = reading["setting"]
    labels = dict(setting.get("labels", {}))
    stated = set(setting.get("stated_by_author", []))

    # Only fill missing runtime tags so evaluator-emitted metadata is never overwritten.
    auto_tags = {
        "model": runtime.get("model"),
        "harness": runtime.get("harness"),
        "effort": runtime.get("effort"),
    }
    for key, val in auto_tags.items():
        if val and key not in labels and key not in setting.get("instrument", {}):
            labels[key] = short_text(str(val), what=f"labels.{key}", limit=200)
            stated.add(key)

    if extra_labels:
        for key, val in extra_labels.items():
            labels[key] = short_text(str(val), what=f"labels.{key}", limit=200)
            stated.add(key)

    setting["labels"] = dict(sorted(labels.items()))
    setting["stated_by_author"] = sorted(stated)
    return reading


def record_measurement(
    store: Path,
    attempt_id: str,
    *,
    results: Path,
    baseline: Path,
    fmt: str = "eval-json",
    kept: bool,
    note: str = "",
    benchmark: str = "",
    revision: str = "",
    baseline_revision: str = "",
    evaluator_id: str = "",
    measured_at: str = "",
    metrics: Sequence[str] | Mapping[str, float] = (),
    baseline_metrics: Sequence[str] | Mapping[str, float] = (),
    runtime: Mapping[str, Any] | None = None,
    model_override: str | None = None,
    harness_override: str | None = None,
    allow_home_config: bool = True,
    extra_labels: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Measure an attempt while automatically stamping active harness/model into labels."""

    if fmt not in ("eval-json", "junit", "go-test", "node-test"):
        raise SimError(f"unsupported format {fmt!r}; choose eval-json, junit, go-test, or node-test")

    parsed_metrics = dict(metrics) if isinstance(metrics, Mapping) else (_parse_metric_pairs(metrics) if metrics else None)
    parsed_base_metrics = (
        dict(baseline_metrics)
        if isinstance(baseline_metrics, Mapping)
        else (_parse_metric_pairs(baseline_metrics) if baseline_metrics else None)
    )

    detected = (
        dict(runtime)
        if runtime is not None
        else detect_runtime(
            model_override=model_override,
            harness_override=harness_override,
            allow_home_config=allow_home_config,
        )
    )

    if fmt == "eval-json":
        reading = read_eval_json(results, baseline)
    elif fmt == "junit":
        reading = read_junit(
            results,
            baseline,
            benchmark=benchmark,
            revision=revision,
            baseline_revision=baseline_revision,
        )
    else:
        ev_id = evaluator_id or fmt
        bm_id = benchmark or "suite"
        with tempfile.TemporaryDirectory(prefix="wisemem-record-") as td:
            td_path = Path(td)
            base_eval = td_path / "baseline.eval.json"
            cand_eval = td_path / "results.eval.json"
            base_summary = convert_file(
                fmt=fmt,
                input_path=baseline,
                output_path=base_eval,
                evaluator_id=ev_id,
                benchmark_id=bm_id,
                candidate_ref=baseline_revision,
                metrics=parsed_base_metrics,
            )
            cand_summary = convert_file(
                fmt=fmt,
                input_path=results,
                output_path=cand_eval,
                evaluator_id=ev_id,
                benchmark_id=bm_id,
                candidate_ref=revision,
                measured_at=measured_at,
                metrics=parsed_metrics,
            )
            # Preserve the exact mtime captured from the same open file descriptor read by
            # convert_file (no TOCTOU race) when --measured-at was not supplied.
            if not measured_at:
                os.utime(cand_eval, (cand_summary["source_atime"], cand_summary["source_mtime"]))
            os.utime(base_eval, (base_summary["source_atime"], base_summary["source_mtime"]))
            reading = read_eval_json(cand_eval, base_eval)

    _stamp_runtime_labels(reading, detected, extra_labels=extra_labels)
    attempt = measure(store, attempt_id, reading=reading, kept=kept, note=note)
    return {
        "attempt": attempt,
        "runtime": detected,
    }
