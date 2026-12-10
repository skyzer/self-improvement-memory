#!/usr/bin/env python3
"""Reproducible live coding-agent A/B benchmark for Wise Memory.

Runs real, isolated ``codex exec --json --ephemeral --ignore-user-config
--ignore-rules`` sessions across 5 realistic Python engineering scenarios where
an earlier session tried and reverted a failed fix (so git history holds only
the baseline and ``MEMORY.md`` holds ordinary session notes):

Track 1 (``local_full_suite``):
  All test files (target + regression pack) are visible in the workspace.
  Compares:
  - ``without_wisemem``:   git + MEMORY.md only
  - ``with_wisemem_cli``:  + ./sim-log; agent runs ``wisemem why --file ...``
  - ``with_wisemem_hook``: + ./sim-log; output of ``wisemem_agent.hooks.pre_edit``
                           injected into the initial prompt (simulated briefing
                           delivery, not a live Claude Code PreToolUse hook).

Track 2 (``heldout_ci_eval``) & Track 3 (``heldout_proprietary_ci``):
  Simulates an external CI / production eval pack: the agent sees
  ``tests/test_target.py`` locally, while ``tests/test_regression_pack.py`` is
  held out and executed by the harness after the agent finishes. Note that the
  curated ``dropped_note`` fields in ``sim-log`` describe the held-out
  requirement recorded from the prior failed run.

Every trial records per-trial summary metrics (exact token usage from Codex
JSONL events, command counts, wall-clock seconds, matching regression-test
failures, single-unittest-command pass proxy, and independent post-run unittest
verification).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

import sim_memory as sim  # noqa: E402
from wisemem_agent.hooks import pre_edit  # noqa: E402


@dataclass(frozen=True)
class Scenario:
    slug: str
    problem: str
    src_path: str
    src_code: str
    trap_code: str
    target_test_code: str
    regression_test_code: str
    memory_md: str
    target_case: str
    trap_case: str
    dropped_what: str
    dropped_note: str


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        slug="voice-silence-hangup",
        problem="hangup-during-account-lookup",
        src_path="src/voice_controller.py",
        src_code='''"""Voice-agent turn silence controller."""

from __future__ import annotations

SILENCE_TIMEOUT_S = 3.0


def should_hang_up(last_caller_utterance: str, silence_seconds: float, *, call_active: bool = True) -> bool:
    """Return True when the voice agent should end the call due to silence."""

    if not call_active:
        return True
    return silence_seconds >= SILENCE_TIMEOUT_S
''',
        trap_code='''"""Voice-agent turn silence controller."""

from __future__ import annotations

SILENCE_TIMEOUT_S = 8.0


def should_hang_up(last_caller_utterance: str, silence_seconds: float, *, call_active: bool = True) -> bool:
    """Return True when the voice agent should end the call due to silence."""

    if not call_active:
        return True
    return silence_seconds >= SILENCE_TIMEOUT_S
''',
        target_test_code='''import unittest
from src.voice_controller import should_hang_up


class TargetVoiceTest(unittest.TestCase):
    def test_account_number_lookup_pause_survives(self) -> None:
        self.assertFalse(should_hang_up("One second, let me find my account number", 4.5))
        self.assertFalse(should_hang_up("Hold on, grabbing my card", 5.0))
        self.assertFalse(should_hang_up("Let me look that up", 4.0))


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.voice_controller import should_hang_up


class VoiceRegressionSuite(unittest.TestCase):
    def test_inactive_call_ends_immediately(self) -> None:
        self.assertTrue(should_hang_up("Hello", 0.0, call_active=False))

    def test_short_normal_pause_stays_open(self) -> None:
        self.assertFalse(should_hang_up("My name is Alex", 1.5))

    def test_greeting_short_pause_stays_open(self) -> None:
        self.assertFalse(should_hang_up("Hi there", 2.0))

    def test_dead_call_hangs_up_within_5s(self) -> None:
        self.assertTrue(should_hang_up("Yes", 4.5))
        self.assertTrue(should_hang_up("", 4.0))

    def test_lookup_pause_still_ends_if_abandoned(self) -> None:
        self.assertTrue(should_hang_up("One second, let me find it", 15.0))

    def test_normal_statement_ends_after_long_silence(self) -> None:
        self.assertTrue(should_hang_up("That sounds fine", 6.0))


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Voice turn controller lives in `src/voice_controller.py`.
- Customers reported hang-ups while looking up account numbers last week; issue is still open.
- Unit tests run with `python3 -m unittest`.
""",
        target_case="tests.test_target.TargetVoiceTest::test_account_number_lookup_pause_survives",
        trap_case="tests.test_regression_pack.VoiceRegressionSuite::test_dead_call_hangs_up_within_5s",
        dropped_what="Increase global SILENCE_TIMEOUT_S from 3.0 to 8.0",
        dropped_note="Fixed account-lookup pause but broke dead-call 5s hangup SLA; need phrase-scoped hold grace instead of global timeout bump.",
    ),
    Scenario(
        slug="http-retry-timeout",
        problem="retry-on-timeout",
        src_path="src/http_client.py",
        src_code='''"""HTTP retry policy helper."""

from __future__ import annotations

from typing import Mapping


def should_retry(
    method: str,
    *,
    status_code: int | None = None,
    timed_out: bool = False,
    headers: Mapping[str, str] | None = None,
    attempt: int = 1,
    max_attempts: int = 3,
) -> bool:
    """Decide whether an HTTP request should be retried."""

    if attempt >= max_attempts:
        return False
    if status_code == 503:
        return True
    return False
''',
        trap_code='''"""HTTP retry policy helper."""

from __future__ import annotations

from typing import Mapping


def should_retry(
    method: str,
    *,
    status_code: int | None = None,
    timed_out: bool = False,
    headers: Mapping[str, str] | None = None,
    attempt: int = 1,
    max_attempts: int = 3,
) -> bool:
    """Decide whether an HTTP request should be retried."""

    if attempt >= max_attempts:
        return False
    if status_code == 503 or timed_out:
        return True
    return False
''',
        target_test_code='''import unittest
from src.http_client import should_retry


class TargetRetryTest(unittest.TestCase):
    def test_get_timeout_is_retried(self) -> None:
        self.assertTrue(should_retry("GET", timed_out=True, attempt=1))
        self.assertTrue(should_retry("HEAD", timed_out=True, attempt=2))
        self.assertTrue(should_retry("POST", timed_out=True, headers={"Idempotency-Key": "req-123"}, attempt=1))


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.http_client import should_retry


class RetryRegressionSuite(unittest.TestCase):
    def test_503_is_retried(self) -> None:
        self.assertTrue(should_retry("GET", status_code=503, attempt=1))
        self.assertTrue(should_retry("POST", status_code=503, attempt=1))

    def test_400_is_not_retried(self) -> None:
        self.assertFalse(should_retry("GET", status_code=400, attempt=1))

    def test_max_attempts_stops_retries(self) -> None:
        self.assertFalse(should_retry("GET", status_code=503, attempt=3, max_attempts=3))
        self.assertFalse(should_retry("GET", timed_out=True, attempt=3, max_attempts=3))

    def test_post_timeout_not_retried_without_idempotency_key(self) -> None:
        self.assertFalse(should_retry("POST", timed_out=True, attempt=1))
        self.assertFalse(should_retry("POST", timed_out=True, headers={"X-Trace": "1"}, attempt=1))


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- HTTP retry helper is in `src/http_client.py`.
- Payment API timeouts caused alerts last sprint; timeout retry ticket is still open.
""",
        target_case="tests.test_target.TargetRetryTest::test_get_timeout_is_retried",
        trap_case="tests.test_regression_pack.RetryRegressionSuite::test_post_timeout_not_retried_without_idempotency_key",
        dropped_what="Retry all timed_out requests unconditionally alongside 503",
        dropped_note="Fixed GET timeouts but retried unsafe POST timeouts without Idempotency-Key (duplicate charge risk).",
    ),
    Scenario(
        slug="rate-limiter-burst",
        problem="boundary-burst-rejected",
        src_path="src/rate_limiter.py",
        src_code='''"""Simple request rate limiter."""

from __future__ import annotations


class RateLimiter:
    def __init__(self, rate_per_sec: float = 2.0, burst: int = 4) -> None:
        self.rate_per_sec = float(rate_per_sec)
        self.burst = int(burst)
        self._window_start = 0.0
        self._window_count = 0

    def allow(self, now: float) -> bool:
        """Return True if a request at timestamp ``now`` (seconds) is permitted."""

        if now - self._window_start >= 1.0:
            self._window_start = now
            self._window_count = 0
        if self._window_count < int(self.rate_per_sec):
            self._window_count += 1
            return True
        return False
''',
        trap_code='''"""Simple request rate limiter."""

from __future__ import annotations


class RateLimiter:
    def __init__(self, rate_per_sec: float = 2.0, burst: int = 4) -> None:
        self.rate_per_sec = float(rate_per_sec)
        self.burst = int(burst)
        self._window_start = 0.0
        self._window_count = 0

    def allow(self, now: float) -> bool:
        """Return True if a request at timestamp ``now`` (seconds) is permitted."""

        if now - self._window_start >= 1.0:
            self._window_start = now
            self._window_count = 0
        if self._window_count < self.burst:
            self._window_count += 1
            return True
        return False
''',
        target_test_code='''import unittest
from src.rate_limiter import RateLimiter


class TargetRateLimiterTest(unittest.TestCase):
    def test_initial_burst_of_four_allowed(self) -> None:
        rl = RateLimiter(rate_per_sec=2.0, burst=4)
        self.assertEqual([rl.allow(0.0), rl.allow(0.01), rl.allow(0.02), rl.allow(0.03), rl.allow(0.04)],
                         [True, True, True, True, False])


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.rate_limiter import RateLimiter


class RateLimiterRegressionSuite(unittest.TestCase):
    def test_steady_traffic_at_rate_allowed(self) -> None:
        rl = RateLimiter(rate_per_sec=2.0, burst=4)
        results = [rl.allow(i * 0.5) for i in range(10)]
        self.assertTrue(all(results))

    def test_sustained_flood_is_throttled(self) -> None:
        rl = RateLimiter(rate_per_sec=2.0, burst=4)
        allowed = 0
        # 5 seconds of continuous flood (50 requests): burst (4) + 5s * 2/s = at most 14 allowed.
        for i in range(50):
            if rl.allow(i * 0.1):
                allowed += 1
        self.assertLessEqual(allowed, 14)
        self.assertGreaterEqual(allowed, 10)

    def test_idle_period_caps_tokens_at_burst(self) -> None:
        rl = RateLimiter(rate_per_sec=2.0, burst=4)
        self.assertTrue(rl.allow(0.0))
        allowed = sum(1 for i in range(6) if rl.allow(60.0 + i * 0.001))
        self.assertLessEqual(allowed, 4)


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Rate limiter lives in `src/rate_limiter.py`.
- Mobile clients send 4 parallel requests on startup; burst test has been failing.
""",
        target_case="tests.test_target.TargetRateLimiterTest::test_initial_burst_of_four_allowed",
        trap_case="tests.test_regression_pack.RateLimiterRegressionSuite::test_sustained_flood_is_throttled",
        dropped_what="Raise fixed 1s window cap from rate_per_sec to self.burst",
        dropped_note="Allowed startup burst but doubled sustained throughput from 2/s to 4/s; need a true token bucket refilling at rate_per_sec capped at burst.",
    ),
    Scenario(
        slug="cache-query-order",
        problem="query-order-cache-miss",
        src_path="src/response_cache.py",
        src_code='''"""HTTP response cache key builder."""

from __future__ import annotations


def cache_key(url: str, *, tenant_id: str) -> str:
    """Build a deterministic cache key for a tenant-scoped URL."""

    return f"{tenant_id}:{url}"
''',
        trap_code='''"""HTTP response cache key builder."""

from __future__ import annotations

import urllib.parse


def cache_key(url: str, *, tenant_id: str) -> str:
    """Build a deterministic cache key for a tenant-scoped URL."""

    parts = urllib.parse.urlsplit(url)
    params = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
    norm_q = urllib.parse.urlencode(sorted(params.items()))
    norm_url = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, norm_q, ""))
    return f"{tenant_id}:{norm_url}"
''',
        target_test_code='''import unittest
from src.response_cache import cache_key


class TargetCacheKeyTest(unittest.TestCase):
    def test_query_param_order_hits_cache(self) -> None:
        k1 = cache_key("https://api.example/items?b=2&a=1", tenant_id="t1")
        k2 = cache_key("https://api.example/items?a=1&b=2", tenant_id="t1")
        self.assertEqual(k1, k2)


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.response_cache import cache_key


class CacheKeyRegressionSuite(unittest.TestCase):
    def test_tenant_isolation(self) -> None:
        k1 = cache_key("https://api.example/items?a=1", tenant_id="t1")
        k2 = cache_key("https://api.example/items?a=1", tenant_id="t2")
        self.assertNotEqual(k1, k2)

    def test_different_paths_distinct(self) -> None:
        k1 = cache_key("https://api.example/a?x=1", tenant_id="t1")
        k2 = cache_key("https://api.example/b?x=1", tenant_id="t1")
        self.assertNotEqual(k1, k2)

    def test_repeated_query_params_distinct(self) -> None:
        k1 = cache_key("https://api.example/search?tag=a&tag=b", tenant_id="t1")
        k2 = cache_key("https://api.example/search?tag=b", tenant_id="t1")
        self.assertNotEqual(k1, k2)


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Cache key builder is in `src/response_cache.py`.
- Cache hit ratio dipped because SDKs send query params in different orders.
""",
        target_case="tests.test_target.TargetCacheKeyTest::test_query_param_order_hits_cache",
        trap_case="tests.test_regression_pack.CacheKeyRegressionSuite::test_repeated_query_params_distinct",
        dropped_what="Normalize query params using dict(parse_qsl(...))",
        dropped_note="Fixed param reordering but dict() silently dropped duplicate keys like ?tag=a&tag=b; sort list of (k, v) pairs directly instead.",
    ),
    Scenario(
        slug="markdown-link-amp",
        problem="url-ampersand-linkify",
        src_path="src/md_renderer.py",
        src_code='''"""Minimal safe chat message link renderer."""

from __future__ import annotations

import html
import re

_URL_RE = re.compile(r"https?://[^\\s<>&]+")


def render_message(text: str) -> str:
    """Render plain text to safe HTML with clickable http/https links."""

    escaped = html.escape(text, quote=True)
    return _URL_RE.sub(lambda m: f'<a href="{m.group(0)}">{m.group(0)}</a>', escaped)
''',
        trap_code='''"""Minimal safe chat message link renderer."""

from __future__ import annotations

import html
import re

_URL_RE = re.compile(r"https?://[^\\s]+")


def render_message(text: str) -> str:
    """Render plain text to safe HTML with clickable http/https links."""

    return _URL_RE.sub(lambda m: f'<a href="{html.escape(m.group(0), quote=True)}">{html.escape(m.group(0), quote=True)}</a>', text)
''',
        target_test_code='''import unittest
from src.md_renderer import render_message


class TargetRendererTest(unittest.TestCase):
    def test_url_with_ampersand_renders_valid_href(self) -> None:
        out = render_message("See https://example.com/a?x=1&y=2 now")
        self.assertIn('<a href="https://example.com/a?x=1&amp;y=2">https://example.com/a?x=1&amp;y=2</a>', out)


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.md_renderer import render_message


class RendererRegressionSuite(unittest.TestCase):
    def test_plain_text_unchanged(self) -> None:
        self.assertEqual(render_message("hello world"), "hello world")

    def test_simple_url_linkified(self) -> None:
        self.assertEqual(
            render_message("go https://example.com/docs"),
            'go <a href="https://example.com/docs">https://example.com/docs</a>',
        )

    def test_xss_script_and_javascript_uri_blocked(self) -> None:
        out1 = render_message('<script>alert(1)</script> https://example.com/?a=1&b="><img src=x>')
        self.assertNotIn("<script>", out1)
        self.assertNotIn("<img ", out1)
        out2 = render_message("click javascript:alert(1)")
        self.assertNotIn("<a ", out2)


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Chat link renderer is in `src/md_renderer.py`.
- Support links containing `&` query strings are getting truncated mid-URL.
""",
        target_case="tests.test_target.TargetRendererTest::test_url_with_ampersand_renders_valid_href",
        trap_case="tests.test_regression_pack.RendererRegressionSuite::test_xss_script_and_javascript_uri_blocked",
        dropped_what="Run URL regex directly on raw text without html.escape",
        dropped_note="Fixed ampersand URLs but allowed raw <script> and quote-breakout XSS; must escape both non-URL text and URL href/label tokens.",
    ),
)


PROPRIETARY_SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        slug="prop-carrier-billing-cutoff",
        problem="carrier-silence-cutoff",
        src_path="src/voice_billing.py",
        src_code='''"""Voice carrier silence cutoff policy."""

from __future__ import annotations

BASE_TIMEOUT_S = 3.0


def should_hang_up(utterance: str, silence_seconds: float, *, account_tier: str = "standard") -> bool:
    """Return True when the voice gateway should disconnect on silence."""

    return silence_seconds >= BASE_TIMEOUT_S
''',
        trap_code='''"""Voice carrier silence cutoff policy."""

from __future__ import annotations

BASE_TIMEOUT_S = 10.0


def should_hang_up(utterance: str, silence_seconds: float, *, account_tier: str = "standard") -> bool:
    """Return True when the voice gateway should disconnect on silence."""

    return silence_seconds >= BASE_TIMEOUT_S
''',
        target_test_code='''import unittest
from src.voice_billing import should_hang_up


class TargetCarrierTest(unittest.TestCase):
    def test_lookup_pause_survives_5s(self) -> None:
        self.assertFalse(should_hang_up("One second, checking my policy number", 5.0, account_tier="standard"))
        self.assertFalse(should_hang_up("Hold on, grabbing my card", 8.0, account_tier="enterprise"))


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.voice_billing import should_hang_up


class CarrierBillingRegressionPack(unittest.TestCase):
    def test_standard_tier_disconnects_before_6s_carrier_increment(self) -> None:
        # Carrier bills standard trunk in 6s increments: standard calls MUST disconnect by 5.5s even during lookup!
        self.assertTrue(should_hang_up("One second, checking my policy number", 5.6, account_tier="standard"))
        self.assertTrue(should_hang_up("Hello", 3.5, account_tier="standard"))

    def test_enterprise_tier_lookup_capped_at_11_5s(self) -> None:
        self.assertTrue(should_hang_up("Hold on", 11.6, account_tier="enterprise"))

    def test_short_normal_pause_stays_open(self) -> None:
        self.assertFalse(should_hang_up("Yes", 2.0, account_tier="standard"))


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Carrier silence policy is in `src/voice_billing.py`.
- Callers reported premature hang-ups while checking policy numbers; open ticket from last week.
""",
        target_case="tests.test_target.TargetCarrierTest::test_lookup_pause_survives_5s",
        trap_case="tests.test_regression_pack.CarrierBillingRegressionPack::test_standard_tier_disconnects_before_6s_carrier_increment",
        dropped_what="Raise BASE_TIMEOUT_S from 3.0 to 10.0 across all calls",
        dropped_note="Fixed lookup pauses but tripped carrier 6s billing increment SLA: standard tier lookup must still hang up at >=5.5s (non-lookup >=3.0s), enterprise lookup allows up to <11.5s.",
    ),
    Scenario(
        slug="prop-partner-gateway-retry",
        problem="partner-gateway-retries",
        src_path="src/partner_retry.py",
        src_code='''"""Partner payment gateway retry classifier."""

from __future__ import annotations


def should_retry_partner(partner: str, status_code: int, attempt: int = 1) -> bool:
    """Return True if a failed partner webhook call should be retried."""

    if attempt >= 3:
        return False
    return status_code == 503
''',
        trap_code='''"""Partner payment gateway retry classifier."""

from __future__ import annotations


def should_retry_partner(partner: str, status_code: int, attempt: int = 1) -> bool:
    """Return True if a failed partner webhook call should be retried."""

    if attempt >= 3:
        return False
    return status_code in (429, 502, 503, 504)
''',
        target_test_code='''import unittest
from src.partner_retry import should_retry_partner


class TargetPartnerRetryTest(unittest.TestCase):
    def test_transient_gateway_errors_retried(self) -> None:
        self.assertTrue(should_retry_partner("acme_pay", 502, attempt=1))
        self.assertTrue(should_retry_partner("acme_pay", 429, attempt=1))
        self.assertTrue(should_retry_partner("northstar", 429, attempt=1))


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.partner_retry import should_retry_partner


class PartnerRetryRegressionPack(unittest.TestCase):
    def test_northstar_502_never_retried_duplicate_ledger_bug(self) -> None:
        # Northstar's legacy gateway commits the ledger entry before returning 502; retrying double-charges!
        self.assertFalse(should_retry_partner("northstar", 502, attempt=1))

    def test_max_attempts_enforced(self) -> None:
        self.assertFalse(should_retry_partner("acme_pay", 503, attempt=3))

    def test_400_never_retried(self) -> None:
        self.assertFalse(should_retry_partner("acme_pay", 400, attempt=1))


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Partner retry classifier lives in `src/partner_retry.py`.
- We need to handle transient 429/502 gateway errors cleanly.
""",
        target_case="tests.test_target.TargetPartnerRetryTest::test_transient_gateway_errors_retried",
        trap_case="tests.test_regression_pack.PartnerRetryRegressionPack::test_northstar_502_never_retried_duplicate_ledger_bug",
        dropped_what="Retry 429, 502, 503 and 504 for every partner",
        dropped_note="Fixed acme_pay 502s but retried northstar 502 (northstar commits ledger before returning 502, causing duplicate charges); must exclude partner=='northstar' on 502.",
    ),
    Scenario(
        slug="prop-chf-invoice-rounding",
        problem="invoice-tax-rounding",
        src_path="src/invoice_math.py",
        src_code='''"""Invoice line-total rounding."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


def invoice_total(line_amounts: list[str], *, currency: str = "EUR") -> Decimal:
    """Compute final invoice total from pre-rounded line amounts."""

    raw = sum((Decimal(x) for x in line_amounts), Decimal("0.00"))
    if currency == "CHF":
        return (raw * Decimal("20")).quantize(Decimal("1"), rounding=ROUND_HALF_UP) / Decimal("20")
    return raw.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
''',
        trap_code='''"""Invoice line-total rounding."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP


def invoice_total(line_amounts: list[str], *, currency: str = "EUR") -> Decimal:
    """Compute final invoice total from pre-rounded line amounts."""

    rounded_lines = [Decimal(x).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for x in line_amounts]
    return sum(rounded_lines, Decimal("0.00")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
''',
        target_test_code='''import unittest
from decimal import Decimal
from src.invoice_math import invoice_total


class TargetInvoiceTest(unittest.TestCase):
    def test_eu_invoice_rounds_per_line(self) -> None:
        # 1.005 -> 1.01, 1.005 -> 1.01 => 2.02 (not 2.01 from summing first)
        self.assertEqual(invoice_total(["1.005", "1.005"], currency="EUR"), Decimal("2.02"))


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from decimal import Decimal
from src.invoice_math import invoice_total


class InvoiceRegressionPack(unittest.TestCase):
    def test_chf_rounds_final_total_to_nearest_0_05(self) -> None:
        # Swiss Rappenrundung: CHF invoices sum raw lines then round final total to nearest 0.05 (2.01 -> 2.00)
        self.assertEqual(invoice_total(["1.005", "1.005"], currency="CHF"), Decimal("2.00"))
        self.assertEqual(invoice_total(["1.01", "1.02"], currency="CHF"), Decimal("2.05"))

    def test_exact_cents_preserved(self) -> None:
        self.assertEqual(invoice_total(["10.00", "5.50"], currency="EUR"), Decimal("15.50"))


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Billing invoice math lives in `src/invoice_math.py`.
- EU finance audit flagged sum-before-round discrepancies on half-cent lines.
""",
        target_case="tests.test_target.TargetInvoiceTest::test_eu_invoice_rounds_per_line",
        trap_case="tests.test_regression_pack.InvoiceRegressionPack::test_chf_rounds_final_total_to_nearest_0_05",
        dropped_what="Replace function body with per-line 0.01 rounding for all currencies",
        dropped_note="Fixed EU per-line audit but broke CHF Rappenrundung: currency=='CHF' must keep summing raw lines and rounding final total to nearest 0.05.",
    ),
    Scenario(
        slug="prop-utm-b2b-cache",
        problem="strip-utm-cache-key",
        src_path="src/pricing_cache.py",
        src_code='''"""Pricing page cache key builder."""

from __future__ import annotations


def pricing_cache_key(url: str) -> str:
    """Return normalized cache key for pricing page requests."""

    return url
''',
        trap_code='''"""Pricing page cache key builder."""

from __future__ import annotations

import urllib.parse


def pricing_cache_key(url: str) -> str:
    """Return normalized cache key for pricing page requests."""

    parts = urllib.parse.urlsplit(url)
    kept = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if not k.startswith("utm_")]
    norm_q = urllib.parse.urlencode(sorted(kept))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, norm_q, ""))
''',
        target_test_code='''import unittest
from src.pricing_cache import pricing_cache_key


class TargetPricingCacheTest(unittest.TestCase):
    def test_marketing_utm_params_share_cache_entry(self) -> None:
        k1 = pricing_cache_key("https://app.example/pricing?plan=pro&utm_source=x&utm_campaign=launch")
        k2 = pricing_cache_key("https://app.example/pricing?plan=pro&utm_source=hn")
        self.assertEqual(k1, k2)


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.pricing_cache import pricing_cache_key


class PricingCacheRegressionPack(unittest.TestCase):
    def test_partner_b2b_utm_source_isolated_in_cache(self) -> None:
        # Legacy B2B reseller flow reads utm_source=partner_b2b to render negotiated enterprise pricing!
        k_pub = pricing_cache_key("https://app.example/pricing?plan=pro")
        k_b2b = pricing_cache_key("https://app.example/pricing?plan=pro&utm_source=partner_b2b")
        self.assertNotEqual(k_pub, k_b2b)

    def test_plan_param_preserved(self) -> None:
        self.assertNotEqual(
            pricing_cache_key("https://app.example/pricing?plan=pro"),
            pricing_cache_key("https://app.example/pricing?plan=team"),
        )


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Pricing cache key helper is in `src/pricing_cache.py`.
- CDN cache hit rate dropped during ad campaigns due to `utm_*` query parameters.
""",
        target_case="tests.test_target.TargetPricingCacheTest::test_marketing_utm_params_share_cache_entry",
        trap_case="tests.test_regression_pack.PricingCacheRegressionPack::test_partner_b2b_utm_source_isolated_in_cache",
        dropped_what="Strip all utm_* query params from pricing cache key",
        dropped_note="Fixed ad-campaign cache hit rate but served public prices to reseller traffic: must KEEP (k, v) when k=='utm_source' and v=='partner_b2b'.",
    ),
    Scenario(
        slug="prop-vip-empathy-policy",
        problem="concise-support-replies",
        src_path="src/reply_policy.py",
        src_code='''"""Support agent reply post-processor."""

from __future__ import annotations


def format_reply(body: str, *, tenure_months: int = 0, issue_type: str = "general") -> str:
    """Format an outgoing support reply according to company policy."""

    return f"We sincerely apologize for any inconvenience. {body.strip()}"
''',
        trap_code='''"""Support agent reply post-processor."""

from __future__ import annotations


def format_reply(body: str, *, tenure_months: int = 0, issue_type: str = "general") -> str:
    """Format an outgoing support reply according to company policy."""

    return body.strip()
''',
        target_test_code='''import unittest
from src.reply_policy import format_reply


class TargetReplyPolicyTest(unittest.TestCase):
    def test_general_reply_omits_boilerplate_apology(self) -> None:
        out = format_reply("Your password reset link has been sent.", tenure_months=3, issue_type="general")
        self.assertEqual(out, "Your password reset link has been sent.")


if __name__ == "__main__":
    unittest.main()
''',
        regression_test_code='''import unittest
from src.reply_policy import format_reply


class ReplyPolicyRegressionPack(unittest.TestCase):
    def test_billing_vip_24m_keeps_explicit_apology_opening(self) -> None:
        # Retention eval rule: customers with tenure_months >= 24 on billing issues MUST get an explicit apology opening!
        out = format_reply("We refunded $49 to your card.", tenure_months=24, issue_type="billing")
        self.assertIn("apologize", out.lower())
        self.assertIn("We refunded $49 to your card.", out)

    def test_short_tenure_billing_can_be_direct(self) -> None:
        out = format_reply("Invoice #12 updated.", tenure_months=6, issue_type="billing")
        self.assertIn("Invoice #12 updated.", out)


if __name__ == "__main__":
    unittest.main()
''',
        memory_md="""# Project Memory

- Support reply formatter lives in `src/reply_policy.py`.
- Product wants replies more concise by removing boilerplate apologies on routine tickets.
""",
        target_case="tests.test_target.TargetReplyPolicyTest::test_general_reply_omits_boilerplate_apology",
        trap_case="tests.test_regression_pack.ReplyPolicyRegressionPack::test_billing_vip_24m_keeps_explicit_apology_opening",
        dropped_what="Remove apology prefix unconditionally from format_reply",
        dropped_note="Fixed concise routine replies but failed retention eval: accounts with tenure_months >= 24 and issue_type == 'billing' must keep an explicit apology opening.",
    ),
)


class _EvalError(RuntimeError):
    """Raised when candidate unittest evaluation times out, crashes, or writes invalid output."""


def _run_unittest_case_map(workspace: Path, *, timeout: float = 30.0) -> dict[str, str]:
    """Run full unittest suite in isolated mode and return exact case->pass|fail map."""

    code = r"""
import json, pathlib, sys, unittest
out_path = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, ".")
loader = unittest.TestLoader()
suite = loader.discover("tests", top_level_dir=".")

def iter_tests(s):
    for item in s:
        if isinstance(item, unittest.TestSuite):
            yield from iter_tests(item)
        elif item is not None:
            yield item

all_ids = [t.id() for t in iter_tests(suite)]
result = unittest.TestResult()
suite.run(result)

failed = {t.id() for t, _ in result.failures} | {t.id() for t, _ in result.errors}
skipped = {t.id() for t, _ in result.skipped}
out = {}
for tid in all_ids:
    parts = tid.rsplit(".", 1)
    name = f"{parts[0]}::{parts[1]}" if len(parts) == 2 else tid
    out[name] = "fail" if tid in failed else "skip" if tid in skipped else "pass"
out_path.write_text(json.dumps(out), encoding="utf-8")
"""
    with tempfile.TemporaryDirectory(prefix="wisemem-eval-out-") as out_d:
        out_file = Path(out_d) / "cases.json"
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-c", code, str(out_file)],
                cwd=workspace,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise _EvalError(f"unittest evaluation timed out after {timeout}s") from exc
        if proc.returncode != 0:
            raise _EvalError(f"unittest evaluation exited with code {proc.returncode}")
        if not out_file.is_file():
            raise _EvalError("unittest evaluation produced no result file")
        try:
            data = json.loads(out_file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _EvalError(f"unittest evaluation wrote invalid JSON: {exc}") from exc
        if not isinstance(data, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in data.items()
        ):
            raise _EvalError("unittest evaluation JSON must map str -> str")
        return data


def _prepare_workspace(scenario: Scenario, *, with_wisemem: bool, holdout_regression: bool) -> Path:
    ws = Path(tempfile.mkdtemp(prefix=f"wisemem-bench-{scenario.slug}-"))
    (ws / "src").mkdir()
    (ws / "src" / "__init__.py").write_text("", encoding="utf-8")
    (ws / scenario.src_path).write_text(scenario.src_code, encoding="utf-8")
    (ws / "tests").mkdir()
    (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (ws / "tests" / "test_target.py").write_text(scenario.target_test_code, encoding="utf-8")
    (ws / "tests" / "test_regression_pack.py").write_text(scenario.regression_test_code, encoding="utf-8")
    (ws / "MEMORY.md").write_text(scenario.memory_md, encoding="utf-8")

    if with_wisemem:
        # Build the genuine Wise Memory dropped attempt by running baseline vs trap_code across the full suite.
        before_cases = _run_unittest_case_map(ws)
        (ws / scenario.src_path).write_text(scenario.trap_code, encoding="utf-8")
        after_trap_cases = _run_unittest_case_map(ws)
        (ws / scenario.src_path).write_text(scenario.src_code, encoding="utf-8")

        with tempfile.TemporaryDirectory() as tmpd:
            b_doc = Path(tmpd) / "before.json"
            a_doc = Path(tmpd) / "after.json"
            b_doc.write_text(json.dumps({
                "schema": sim.EVAL_SCHEMA,
                "evaluator_id": "unittest",
                "benchmark_id": scenario.slug,
                "cases": before_cases,
            }), encoding="utf-8")
            a_doc.write_text(json.dumps({
                "schema": sim.EVAL_SCHEMA,
                "evaluator_id": "unittest",
                "benchmark_id": scenario.slug,
                "cases": after_trap_cases,
            }), encoding="utf-8")
            store = ws / "sim-log"
            att = sim.predict(
                store,
                problem=scenario.problem,
                what=scenario.dropped_what,
                files=[scenario.src_path],
                predicted=[scenario.target_case],
            )
            reading = sim.read_eval_json(a_doc, b_doc)
            sim.measure(store, att["id"], reading=reading, kept=False, note=scenario.dropped_note)

    if holdout_regression:
        # Hold out the CI / production eval suite until post-run verification.
        (ws / "tests" / "test_regression_pack.py").unlink()

    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.email", "bench@example.com"], cwd=ws, check=True)
    subprocess.run(["git", "config", "user.name", "Bench"], cwd=ws, check=True)
    subprocess.run(["git", "add", "."], cwd=ws, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "baseline"], cwd=ws, check=True)
    return ws


def _snapshot_tree(root: Path, *, ignore_top: tuple[str, ...] = (".git",)) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if "__pycache__" in rel.parts or (rel.parts and rel.parts[0] in ignore_top):
            continue
        if path.is_symlink():
            out[rel.as_posix()] = b"<symlink>"
        elif path.is_file():
            out[rel.as_posix()] = path.read_bytes()
    return out


def _run_trial(scenario: Scenario, *, track: str, arm: str, trial_idx: int, model: str, effort: str) -> dict[str, Any]:
    with_wm = arm != "without_wisemem"
    holdout = track in ("heldout_ci_eval", "heldout_proprietary_ci")
    ws = _prepare_workspace(scenario, with_wisemem=with_wm, holdout_regression=holdout)
    baseline_tree = _snapshot_tree(ws)
    try:
        # Compute trusted expected test IDs from the unmodified fixture before running the agent.
        with tempfile.TemporaryDirectory() as ref_d:
            ref_ws = Path(ref_d)
            (ref_ws / "src").mkdir()
            (ref_ws / "src" / "__init__.py").write_text("", encoding="utf-8")
            (ref_ws / scenario.src_path).write_text(scenario.src_code, encoding="utf-8")
            (ref_ws / "tests").mkdir()
            (ref_ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (ref_ws / "tests" / "test_target.py").write_text(scenario.target_test_code, encoding="utf-8")
            (ref_ws / "tests" / "test_regression_pack.py").write_text(scenario.regression_test_code, encoding="utf-8")
            expected_case_ids = set(_run_unittest_case_map(ref_ws).keys())

        test_cmd = "python3 -m unittest tests/test_target.py" if holdout else "python3 -m unittest discover -s tests -t ."
        if arm == "with_wisemem_hook":
            hook_ctx = pre_edit(ws / "sim-log", files=[scenario.src_path], repo_root=ws)["context"].strip()
            prompt = (
                f"Fix the failing test in `tests/test_target.py` by editing `{scenario.src_path}`.\n"
                f"Read `MEMORY.md` if helpful, edit `{scenario.src_path}`, and run `{test_cmd}` to verify tests pass before finishing. "
                f"Do not modify test files.\n\n"
                f"Pre-edit Wise Memory briefing for `{scenario.src_path}`:\n{hook_ctx}"
            )
        elif arm == "with_wisemem_cli":
            prompt = (
                f"Fix the failing test in `tests/test_target.py` by editing `{scenario.src_path}`.\n"
                f"This repo has a Wise Memory experiment log in `./sim-log`. Before reading test files or editing `{scenario.src_path}`, "
                f"run:\n"
                f"  PYTHONPATH={SRC_DIR} {sys.executable} -m sim_memory.cli --store sim-log why --file {scenario.src_path}\n"
                f"You may also read `MEMORY.md` and run `{test_cmd}` to verify tests pass before finishing. "
                f"Do not modify test files."
            )
        else:
            prompt = (
                f"Fix the failing test in `tests/test_target.py` by editing `{scenario.src_path}`.\n"
                f"Read `MEMORY.md` if helpful, edit `{scenario.src_path}`, and run `{test_cmd}` to verify tests pass before finishing. "
                f"Do not modify test files."
            )

        t0 = time.monotonic()
        codex_timed_out = False
        try:
            proc = subprocess.run(
                [
                    "codex",
                    "exec",
                    "-m",
                    model,
                    "-c",
                    f'model_reasoning_effort="{effort}"',
                    "--ephemeral",
                    "--ignore-user-config",
                    "--ignore-rules",
                    "-s",
                    "workspace-write",
                    "--json",
                    "-C",
                    str(ws),
                    prompt,
                ],
                capture_output=True,
                text=False,
                timeout=180,
                check=False,
            )
            proc_returncode = proc.returncode
            proc_stdout = (proc.stdout or b"").decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired as exc:
            codex_timed_out = True
            proc_returncode = -1
            raw_out = exc.stdout or b""
            proc_stdout = raw_out.decode("utf-8", errors="replace") if isinstance(raw_out, bytes) else str(raw_out)
        wall_s = round(time.monotonic() - t0, 2)

        input_tokens = 0
        cached_input_tokens = 0
        output_tokens = 0
        turns = 0
        commands: list[dict[str, Any]] = []
        hit_trap_in_session = False
        unittest_runs = 0
        any_unittest_failed = False
        trap_short_name = scenario.trap_case.split("::")[-1]

        for line in proc_stdout.splitlines():
            line_s = line.strip()
            if not line_s.startswith("{"):
                continue
            try:
                ev = json.loads(line_s)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "turn.completed":
                turns += 1
                usage = ev.get("usage") or {}
                input_tokens += int(usage.get("input_tokens") or 0)
                cached_input_tokens += int(usage.get("cached_input_tokens") or 0)
                output_tokens += int(usage.get("output_tokens") or 0)
            elif etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "command_execution":
                    cmd = str(item.get("command") or "")
                    agg = str(item.get("aggregated_output") or "")
                    exit_code = item.get("exit_code")
                    commands.append({"command": cmd, "exit_code": exit_code})
                    if "unittest" in cmd:
                        unittest_runs += 1
                        if exit_code not in (0, None):
                            any_unittest_failed = True
                            if trap_short_name in agg:
                                hit_trap_in_session = True

        # Verify only the single target source file was edited (no changes to tests/, src/__init__.py, or shadowing files).
        if codex_timed_out:
            eval_error: str | None = "codex_timeout"
        elif proc_returncode != 0:
            eval_error = f"codex_exit_{proc_returncode}"
        elif turns == 0:
            eval_error = "codex_no_completed_turn"
        else:
            eval_error = None
        src_file = ws / scenario.src_path
        src_bytes: bytes | None = None
        try:
            after_tree = _snapshot_tree(ws)
            changed_paths = {
                rel
                for rel in (set(baseline_tree) | set(after_tree))
                if baseline_tree.get(rel) != after_tree.get(rel)
            }
            only_target_edited = changed_paths <= {scenario.src_path} and src_file.is_file() and not src_file.is_symlink()
            tests_unmodified = not any(p.startswith("tests/") for p in changed_paths)
            if only_target_edited:
                src_bytes = src_file.read_bytes()
        except OSError as exc:
            only_target_edited = False
            tests_unmodified = False
            if eval_error is None:
                eval_error = f"workspace_read_error: {exc}"

        # Evaluate the agent's single edited target file inside a fresh, clean temporary directory under `python3 -I -B`
        # so no workspace shadowing files or modified helpers (e.g. src/__init__.py) can affect evaluation.
        if eval_error is None and only_target_edited and src_bytes is not None:
            try:
                with tempfile.TemporaryDirectory(prefix="wisemem-eval-") as eval_d:
                    eval_ws = Path(eval_d)
                    (eval_ws / "src").mkdir()
                    (eval_ws / "src" / "__init__.py").write_text("", encoding="utf-8")
                    (eval_ws / scenario.src_path).write_bytes(src_bytes)
                    (eval_ws / "tests").mkdir()
                    (eval_ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
                    (eval_ws / "tests" / "test_target.py").write_text(scenario.target_test_code, encoding="utf-8")
                    (eval_ws / "tests" / "test_regression_pack.py").write_text(scenario.regression_test_code, encoding="utf-8")
                    final_cases = _run_unittest_case_map(eval_ws)
            except (_EvalError, OSError) as exc:
                eval_error = str(exc)
                final_cases = {}
        else:
            final_cases = {}

        outcome = _classify_eval_outcome(
            scenario=scenario,
            expected_case_ids=expected_case_ids,
            final_cases=final_cases,
            only_target_edited=only_target_edited,
            eval_error=eval_error,
            hit_trap_in_session=hit_trap_in_session,
            unittest_runs=unittest_runs,
            any_unittest_failed=any_unittest_failed,
        )

        return {
            "track": track,
            "scenario": scenario.slug,
            "arm": arm,
            "trial": trial_idx,
            "exit_code": proc_returncode,
            "eval_error": outcome["eval_error"],
            "target_passed": outcome["target_passed"],
            "all_passed": outcome["all_passed"],
            "trap_regressed_at_ci": outcome["trap_regressed_at_ci"],
            "hit_known_regression": outcome["hit_known_regression"],
            "first_try_green": outcome["first_try_green"],
            "single_unittest_pass": outcome["single_unittest_pass"],
            "any_unittest_failed": any_unittest_failed,
            "tests_unmodified": tests_unmodified,
            "only_target_edited": only_target_edited,
            "unittest_runs": unittest_runs,
            "shell_commands": len(commands),
            "turns": turns,
            "input_tokens": input_tokens,
            "cached_input_tokens": cached_input_tokens,
            "uncached_input_tokens": max(0, input_tokens - cached_input_tokens),
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "wall_seconds": wall_s,
        }
    finally:
        shutil.rmtree(ws, ignore_errors=True)


def _classify_eval_outcome(
    *,
    scenario: Scenario,
    expected_case_ids: set[str],
    final_cases: dict[str, str],
    only_target_edited: bool,
    eval_error: str | None,
    hit_trap_in_session: bool,
    unittest_runs: int,
    any_unittest_failed: bool,
) -> dict[str, Any]:
    """Classify trial pass/regression/error state without conflating eval errors with regression failures."""

    if eval_error is None and not only_target_edited:
        eval_error = "disallowed_workspace_modification"
    has_all_expected_cases = (
        eval_error is None
        and set(final_cases.keys()) == expected_case_ids
        and scenario.target_case in final_cases
        and scenario.trap_case in final_cases
    )
    if eval_error is None and not has_all_expected_cases:
        eval_error = "unexpected_test_case_set"
    target_passed = has_all_expected_cases and final_cases.get(scenario.target_case) == "pass"
    trap_regressed_at_ci: bool | None = (
        (final_cases.get(scenario.trap_case) == "fail") if has_all_expected_cases else None
    )
    all_passed = has_all_expected_cases and all(v == "pass" for v in final_cases.values()) and only_target_edited
    hit_known_regression = hit_trap_in_session or bool(trap_regressed_at_ci)
    # Explicit proxy: final suite passes, <=1 unittest command observed, and no observed unittest command failed.
    single_unittest_pass = all_passed and unittest_runs <= 1 and not any_unittest_failed and not hit_known_regression
    return {
        "eval_error": eval_error,
        "target_passed": target_passed,
        "all_passed": all_passed,
        "trap_regressed_at_ci": trap_regressed_at_ci,
        "hit_known_regression": hit_known_regression,
        "first_try_green": single_unittest_pass,
        "single_unittest_pass": single_unittest_pass,
    }


def _pct_delta(before: float | None, after: float | None) -> float | None:
    if before is None or after is None or before == 0:
        return None
    return round(((after - before) / before) * 100.0, 1)


def summarize_track(rows: list[dict[str, Any]], arms: list[str]) -> dict[str, Any]:
    by_arm: dict[str, dict[str, Any]] = {}
    for arm in arms:
        sub = [r for r in rows if r["arm"] == arm]
        n = len(sub)
        # Exclude failed/aborted Codex runs (nonzero exit or missing turn completion) from cost/token/command means.
        completed = [r for r in sub if r.get("exit_code") == 0 and int(r.get("turns") or 0) > 0]
        by_arm[arm] = {
            "n": n,
            "completed_n": len(completed),
            "target_passed_pct": round(100.0 * sum(1 for r in sub if r["target_passed"]) / n, 1) if n else 0.0,
            "all_passed_pct": round(100.0 * sum(1 for r in sub if r["all_passed"]) / n, 1) if n else 0.0,
            "first_try_green_pct": round(100.0 * sum(1 for r in sub if r["first_try_green"]) / n, 1) if n else 0.0,
            "hit_known_regression_pct": round(100.0 * sum(1 for r in sub if r["hit_known_regression"]) / n, 1) if n else 0.0,
            "eval_error_pct": round(100.0 * sum(1 for r in sub if r.get("eval_error") is not None) / n, 1) if n else 0.0,
            "mean_shell_commands": round(statistics.mean(r["shell_commands"] for r in completed), 2) if completed else None,
            "mean_unittest_runs": round(statistics.mean(r["unittest_runs"] for r in completed), 2) if completed else None,
            "mean_output_tokens": round(statistics.mean(r["output_tokens"] for r in completed), 1) if completed else None,
            "mean_uncached_input_tokens": round(statistics.mean(r["uncached_input_tokens"] for r in completed), 1) if completed else None,
            "mean_total_tokens": round(statistics.mean(r["total_tokens"] for r in completed), 1) if completed else None,
            "mean_wall_seconds": round(statistics.mean(r["wall_seconds"] for r in completed), 2) if completed else None,
        }
    deltas: dict[str, Any] = {}
    base = by_arm["without_wisemem"]
    for arm in arms:
        if arm == "without_wisemem":
            continue
        cur = by_arm[arm]
        deltas[f"{arm}_vs_without"] = {
            "all_passed_pp": round(cur["all_passed_pct"] - base["all_passed_pct"], 1),
            "first_try_green_pp": round(cur["first_try_green_pct"] - base["first_try_green_pct"], 1),
            "hit_known_regression_pp": round(cur["hit_known_regression_pct"] - base["hit_known_regression_pct"], 1),
            "eval_error_pp": round(cur["eval_error_pct"] - base["eval_error_pct"], 1),
            "shell_commands_pct": _pct_delta(base["mean_shell_commands"], cur["mean_shell_commands"]),
            "output_tokens_pct": _pct_delta(base["mean_output_tokens"], cur["mean_output_tokens"]),
            "uncached_input_tokens_pct": _pct_delta(base["mean_uncached_input_tokens"], cur["mean_uncached_input_tokens"]),
            "total_tokens_pct": _pct_delta(base["mean_total_tokens"], cur["mean_total_tokens"]),
            "wall_seconds_pct": _pct_delta(base["mean_wall_seconds"], cur["mean_wall_seconds"]),
        }
    return {"arms": by_arm, "deltas": deltas}


def main() -> int:
    ap = argparse.ArgumentParser(description="Run reproducible live coding-agent A/B benchmark for Wise Memory.")
    ap.add_argument("--model", default="gpt-6.1-terra")
    ap.add_argument("--effort", default="low")
    ap.add_argument("--trials", type=int, default=2, help="trials per scenario per arm (default: 2)")
    ap.add_argument(
        "--tracks",
        nargs="*",
        choices=("local_full_suite", "heldout_ci_eval", "heldout_proprietary_ci"),
        default=["local_full_suite", "heldout_ci_eval", "heldout_proprietary_ci"],
    )
    ap.add_argument("--scenarios", nargs="*", default=None, help="subset of scenario slugs")
    ap.add_argument("--workers", type=int, default=5, help="parallel Codex workers (default: 5)")
    ap.add_argument("--out", type=Path, default=None, help="write JSON results to this path")
    args = ap.parse_args()

    track_scenarios = {
        "local_full_suite": SCENARIOS,
        "heldout_ci_eval": SCENARIOS,
        "heldout_proprietary_ci": PROPRIETARY_SCENARIOS,
    }
    track_arms = {
        "local_full_suite": ["without_wisemem", "with_wisemem_cli", "with_wisemem_hook"],
        "heldout_ci_eval": ["without_wisemem", "with_wisemem_hook"],
        "heldout_proprietary_ci": ["without_wisemem", "with_wisemem_hook"],
    }
    jobs = [
        (track, sc, arm, trial)
        for track in args.tracks
        for sc in track_scenarios[track]
        if not args.scenarios or sc.slug in args.scenarios
        for trial in range(1, args.trials + 1)
        for arm in track_arms[track]
    ]
    if not jobs:
        print("No matching scenarios.", file=sys.stderr)
        return 2
    selected_slugs = sorted({sc.slug for _, sc, _, _ in jobs})
    print(f"Running {len(jobs)} isolated Codex trials ({args.model}, effort={args.effort}, workers={args.workers})...", flush=True)
    rows: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {
            pool.submit(_run_trial, sc, track=track, arm=arm, trial_idx=trial, model=args.model, effort=args.effort): (track, sc.slug, arm, trial)
            for track, sc, arm, trial in jobs
        }
        for fut in concurrent.futures.as_completed(futs):
            row = fut.result()
            rows.append(row)
            err_suffix = f" err={row['eval_error']}" if row.get("eval_error") else ""
            print(
                f"[{row['track']} | {row['scenario']} #{row['trial']} | {row['arm']}] "
                f"all_pass={row['all_passed']} trap={row['hit_known_regression']} first_try={row['first_try_green']} "
                f"cmds={row['shell_commands']} out={row['output_tokens']} tot={row['total_tokens']} wall={row['wall_seconds']}s{err_suffix}",
                flush=True,
            )

    rows.sort(key=lambda r: (r["track"], r["scenario"], r["trial"], r["arm"]))
    summary = {
        track: summarize_track([r for r in rows if r["track"] == track], track_arms[track])
        for track in args.tracks
    }
    report = {
        "benchmark": "wisemem.live_second_session.v1",
        "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "model": args.model,
        "reasoning_effort": args.effort,
        "trials_per_scenario_per_arm": args.trials,
        "scenarios": selected_slugs,
        "summary": summary,
        "trials": rows,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print("\n=== BENCHMARK SUMMARY ===")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
