"""Wise Memory (``wisemem`` / ``sim-mem``): an experiment log for changes measured by a test (after arXiv:2611.18856)."""

from .analysis import (
    AUDIT_SCHEMA,
    CHECK_GATES,
    CHECK_SCHEMA,
    WHY_SCHEMA,
    audit,
    check_attempt,
    format_audit_markdown,
    format_audit_text,
    format_check_markdown,
    format_check_text,
    format_why_markdown,
    format_why_text,
    why,
)
from .core import SimError, amend, load_attempts, measure, predict, view, withdraw
from .readers import EVAL_SCHEMA, read_eval_json, read_junit

__version__ = "0.3.0"
__all__ = [
    "AUDIT_SCHEMA",
    "CHECK_GATES",
    "CHECK_SCHEMA",
    "EVAL_SCHEMA",
    "SimError",
    "WHY_SCHEMA",
    "amend",
    "audit",
    "check_attempt",
    "format_audit_markdown",
    "format_audit_text",
    "format_check_markdown",
    "format_check_text",
    "format_why_markdown",
    "format_why_text",
    "load_attempts",
    "measure",
    "predict",
    "read_eval_json",
    "read_junit",
    "view",
    "why",
    "withdraw",
]
