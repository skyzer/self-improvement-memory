"""Self-hostable Wise Memory Team Sync, Query API, Webhook & Read-Only Web Timeline UI (``wisemem-server``).

Security & operational guarantees:
- Zero third-party runtime dependencies (Python 3.11+ stdlib ``ThreadingHTTPServer``).
- Requires POSIX ``flock``; refuses to start without high-entropy (>=32 char)
  authentication tokens unless ``--allow-unauthenticated-localhost`` is passed on
  a loopback bind host.
- Supports separate read-only and read-write bearer tokens (constant-time
  ``hmac.compare_digest``).  Deploy behind a TLS reverse proxy for non-loopback
  traffic.
- Strict ``Host`` header allowlist (blocks DNS rebinding), strict body/header/
  query limits, bounded worker concurrency semaphore, per-socket timeouts,
  strict security headers (``CSP``, ``X-Frame-Options: DENY``, ``nosniff``,
  ``no-store``), and zero CORS.
- Sync replicates author-supplied attempt records via ``sim_memory.import_attempt``
  with conditional ``ETag`` / ``If-Match`` / ``If-None-Match`` headers; never
  places server temp or lock files inside the attempt store.
- ``POST /v1/webhook/github`` authenticates strictly via HMAC-SHA256
  ``X-Hub-Signature-256`` over exact raw bytes before parsing, requires a
  non-empty ``X-GitHub-Delivery`` header for best-effort in-memory duplicate
  detection (not a cryptographic replay guarantee, as GitHub does not sign
  webhook headers or timestamps), and honestly acknowledges ``ping`` /
  ``pull_request`` events with no state-mutating side effects.
"""

from __future__ import annotations

import argparse
import collections
import dataclasses
import hashlib
import hmac
import html
import json
import math
import os
import re
import signal
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

from sim_memory import __version__
from sim_memory.analysis import audit, check_attempt, format_why_markdown, tldr, why
from sim_memory.core import ConflictError, ID_RE, MAX_ATTEMPT_BYTES, SimError, attempt_sha256, import_attempt, load_attempts

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_WILDCARD_HOSTS = {"0.0.0.0", "::"}
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MIN_TOKEN_LEN = 32
MAX_ATTEMPT_BODY_BYTES = MAX_ATTEMPT_BYTES
MAX_POST_BODY_BYTES = 1024 * 1024
MAX_QUERY_BYTES = 4096
MAX_HEADERS = 64
MAX_PAGE_LIMIT = 500
DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_BYTES = 4 * 1024 * 1024
SOCKET_TIMEOUT_SECONDS = 10.0


def _strict_json_loads(raw: str) -> Any:
    def no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key: {key!r}")
            out[key] = value
        return out

    def no_const(token: str) -> Any:
        raise ValueError(f"non-standard JSON constant: {token}")

    def finite_float(token: str) -> float:
        val = float(token)
        if not math.isfinite(val):
            raise ValueError(f"non-finite JSON number: {token}")
        return val

    return json.loads(raw, object_pairs_hook=no_dupes, parse_constant=no_const, parse_float=finite_float)


def _store_snapshot_etag(attempts: Sequence[Mapping[str, Any]]) -> str:
    pairs = [[att["id"], attempt_sha256(att)] for att in sorted(attempts, key=lambda item: item["id"])]
    canonical = json.dumps(pairs, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclasses.dataclass(frozen=True)
class ServerConfig:
    store: Path
    host: str = "127.0.0.1"
    port: int = 8765
    write_token: str = ""
    read_token: str = ""
    webhook_secret: str = ""
    webhook_repos: tuple[str, ...] = ()
    allow_unauthenticated_localhost: bool = False
    allowed_hosts: tuple[str, ...] = ()
    max_workers: int = 16
    max_attempts: int = 10000


def _validate_config(cfg: ServerConfig) -> None:
    if fcntl is None:
        raise SimError("wisemem-server requires POSIX fcntl.flock for safe concurrent store access")
    if cfg.max_workers < 1 or cfg.max_workers > 256:
        raise SimError("--max-workers must be between 1 and 256")
    if cfg.max_attempts < 1:
        raise SimError("--max-attempts must be >= 1")
    is_loopback = cfg.host.lower() in _LOOPBACK_HOSTS
    if cfg.allow_unauthenticated_localhost:
        if not is_loopback:
            raise SimError("--allow-unauthenticated-localhost is permitted only on loopback hosts (127.0.0.1, ::1, localhost)")
    else:
        if not cfg.write_token and not cfg.read_token:
            raise SimError(
                "configure a bearer token (>= 32 chars) via --write-token-env / --read-token-env, "
                "or pass --allow-unauthenticated-localhost on loopback"
            )
    for label, secret in (("write token", cfg.write_token), ("read token", cfg.read_token)):
        if secret and len(secret) < MIN_TOKEN_LEN:
            raise SimError(f"{label} must be at least {MIN_TOKEN_LEN} characters (use a high-entropy generated secret)")
    if cfg.write_token and cfg.read_token and hmac.compare_digest(cfg.write_token, cfg.read_token):
        raise SimError("read token and write token must be distinct")
    if cfg.webhook_secret and len(cfg.webhook_secret) < MIN_TOKEN_LEN:
        raise SimError(f"webhook secret must be at least {MIN_TOKEN_LEN} characters")
    for h in cfg.allowed_hosts:
        if not h.strip():
            raise SimError("--allowed-host entries must be non-empty")


def _attempt_cases(attempt: Mapping[str, Any]) -> set[str]:
    cases = set(attempt["predicted"])
    meas = attempt["measured"]
    if meas is not None:
        for key in ("fixed", "missed", "regressed", "also_improved"):
            cases.update(row["id"] for row in meas[key])
        cases.update(meas["already_passing"])
    return cases


def _render_timeline_html(store: Path, *, problem: str, decision: str, file_q: str, case_q: str) -> str:
    if decision not in ("", "kept", "dropped", "unmeasured"):
        raise SimError("decision must be kept, dropped or unmeasured")
    attempts = load_attempts(store)
    kept_n = sum(1 for a in attempts if a["decided"] and a["decided"]["kept"])
    dropped_n = sum(1 for a in attempts if a["decided"] and not a["decided"]["kept"])
    unm_n = sum(1 for a in attempts if a["decided"] is None)

    filtered = attempts
    if problem:
        filtered = [a for a in filtered if a["problem"] == problem]
    if decision == "kept":
        filtered = [a for a in filtered if a["decided"] and a["decided"]["kept"]]
    elif decision == "dropped":
        filtered = [a for a in filtered if a["decided"] and not a["decided"]["kept"]]
    elif decision == "unmeasured":
        filtered = [a for a in filtered if a["decided"] is None]
    if file_q:
        filtered = [a for a in filtered if file_q in a["files"]]
    if case_q:
        filtered = [a for a in filtered if case_q in _attempt_cases(a)]

    e = lambda s: html.escape(str(s), quote=True)
    rows_html: list[str] = []
    for att in reversed(filtered[-200:]):
        dec = att["decided"]
        meas = att["measured"]
        if dec is None:
            badge = '<span class="badge unm">unmeasured</span>'
            note = ""
            metrics = f"predicted {len(att['predicted'])}"
        elif dec["kept"]:
            badge = '<span class="badge kept">kept by author</span>'
            note = f"<div class='note'>{e(dec['note'])}</div>" if dec["note"] else ""
            metrics = (
                f"fixed {len(meas['fixed'])}/{len(att['predicted'])} · "
                f"missed {len(meas['missed'])} · regressed {len(meas['regressed'])}"
            )
        else:
            badge = '<span class="badge dropped">dropped by author</span>'
            note = f"<div class='note'>{e(dec['note'])}</div>" if dec["note"] else ""
            metrics = (
                f"fixed {len(meas['fixed'])}/{len(att['predicted'])} · "
                f"missed {len(meas['missed'])} · regressed {len(meas['regressed'])}"
            )
        files_html = ", ".join(f"<code>{e(f)}</code>" for f in att["files"]) or "<em>none</em>"
        rows_html.append(
            f"<article class='card'>"
            f"<div class='row'><strong><code>{e(att['id'])}</code></strong> "
            f"<span class='slug'>{e(att['problem'])}</span> {badge}</div>"
            f"<div class='what'>{e(att['what'])}</div>"
            f"<div class='meta'>Files: {files_html} · {e(metrics)} · predicted_at <code>{e(att['predicted_at'])}</code></div>"
            f"{note}</article>"
        )

    body = "\n".join(rows_html) if rows_html else "<p class='empty'>No matching attempts in this store.</p>"
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<title>Wise Memory Timeline</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,sans-serif;max-width:920px;margin:2rem auto;padding:0 1rem;color:#111;background:#fafafa}"
        "header{border-bottom:1px solid #ddd;padding-bottom:1rem;margin-bottom:1.5rem}"
        ".stats{display:flex;gap:1.25rem;flex-wrap:wrap;font-size:.95rem;color:#333}"
        ".card{background:#fff;border:1px solid #e2e2e2;border-radius:8px;padding:1rem;margin-bottom:.75rem}"
        ".row{display:flex;gap:.5rem;align-items:center;flex-wrap:wrap}"
        ".slug{background:#eef2ff;color:#312e81;padding:.15rem .45rem;border-radius:4px;font-size:.85rem}"
        ".badge{padding:.15rem .45rem;border-radius:4px;font-size:.8rem;font-weight:600}"
        ".kept{background:#dcfce7;color:#166534}.dropped{background:#fee2e2;color:#991b1b}.unm{background:#fef3c7;color:#92400e}"
        ".what{margin:.45rem 0;font-size:1rem}.meta{font-size:.85rem;color:#555}.note{margin-top:.35rem;font-size:.9rem;color:#333;font-style:italic}"
        ".empty{color:#666}"
        "</style></head><body><header><h1>Wise Memory — Timeline</h1>"
        f"<div class='stats'><span>Total: <strong>{len(attempts)}</strong></span>"
        f"<span>Kept by author: <strong>{kept_n}</strong></span>"
        f"<span>Dropped by author: <strong>{dropped_n}</strong></span>"
        f"<span>Unmeasured: <strong>{unm_n}</strong></span></div>"
        "<p class='meta'>Read-only view of author-supplied experiment records. Sits beside Mem0, Honcho, MEMORY.md and any other memory solution.</p>"
        "</header><main>" + body + "</main></body></html>"
    )


class WiseMemHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], config: ServerConfig) -> None:
        self.config = config
        self._semaphore = threading.BoundedSemaphore(config.max_workers)
        self._delivery_lock = threading.Lock()
        self._deliveries: collections.deque[str] = collections.deque(maxlen=1024)
        self._delivery_set: set[str] = set()
        super().__init__(server_address, handler_cls)
        actual_port = self.server_address[1]
        allowed = {h.strip().lower() for h in config.allowed_hosts if h.strip()}
        host_l = config.host.lower()
        if host_l in _LOOPBACK_HOSTS or host_l in _WILDCARD_HOSTS:
            for h in ("127.0.0.1", "localhost", "[::1]"):
                allowed.add(h)
                allowed.add(f"{h}:{actual_port}")
        if host_l not in _LOOPBACK_HOSTS:
            allowed.add(host_l)
            allowed.add(f"{host_l}:{actual_port}")
        self.allowed_hosts = frozenset(allowed)

    def record_delivery(self, delivery_id: str) -> bool:
        """Record a GitHub delivery ID; return True if already seen."""

        with self._delivery_lock:
            if delivery_id in self._delivery_set:
                return True
            if len(self._deliveries) == self._deliveries.maxlen:
                oldest = self._deliveries.popleft()
                self._delivery_set.discard(oldest)
            self._deliveries.append(delivery_id)
            self._delivery_set.add(delivery_id)
            return False

    def process_request(self, request, client_address) -> None:  # type: ignore[override]
        if not self._semaphore.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._semaphore.release()
            raise

    def process_request_thread(self, request, client_address) -> None:  # type: ignore[override]
        try:
            request.settimeout(SOCKET_TIMEOUT_SECONDS)
            super().process_request_thread(request, client_address)
        finally:
            self._semaphore.release()


class _Handler(BaseHTTPRequestHandler):
    server: WiseMemHTTPServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Never log Authorization headers or secrets; emit concise method/status to stderr.
        sys.stderr.write(f"wisemem-server: {self.address_string()} - {format % args}\n")

    def _send_headers(self, status: int, content_type: str, length: int, extra: Mapping[str, str] | None = None) -> None:
        # Close each connection after one request so unread bodies on early 4xx/5xx rejections
        # cannot desync HTTP/1.1 framing and idle keep-alive sockets cannot pin worker slots.
        self.close_connection = True
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()

    def _send_json(self, status: int, payload: Mapping[str, Any], *, extra: Mapping[str, str] | None = None) -> None:
        raw = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_headers(status, "application/json; charset=utf-8", len(raw), extra=extra)
        self.wfile.write(raw)

    def _send_html(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self._send_headers(status, "text/html; charset=utf-8", len(raw))
        self.wfile.write(raw)

    def _preflight_limits(self) -> urllib.parse.SplitResult | None:
        if len(self.headers) > MAX_HEADERS:
            self._send_json(HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE, {"error": "too many headers"})
            return None
        parsed = urllib.parse.urlsplit(self.path)
        if len(parsed.query.encode("utf-8", errors="replace")) > MAX_QUERY_BYTES:
            self._send_json(HTTPStatus.REQUEST_URI_TOO_LONG, {"error": "query string too long"})
            return None
        host = (self.headers.get("Host") or "").strip().lower()
        if not host or host not in self.server.allowed_hosts:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "disallowed Host header"})
            return None
        return parsed

    def _require_auth(self, *, write: bool) -> bool:
        cfg = self.server.config
        if cfg.allow_unauthenticated_localhost:
            return True
        auth = self.headers.get("Authorization") or ""
        if not auth.startswith("Bearer "):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "missing Bearer token"}, extra={"WWW-Authenticate": "Bearer"})
            return False
        presented = auth[7:].strip()
        if not presented:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "empty Bearer token"}, extra={"WWW-Authenticate": "Bearer"})
            return False
        is_write = bool(cfg.write_token) and hmac.compare_digest(presented, cfg.write_token)
        is_read = bool(cfg.read_token) and hmac.compare_digest(presented, cfg.read_token)
        if write:
            if is_write:
                return True
            if is_read:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "write token required"})
                return False
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid Bearer token"}, extra={"WWW-Authenticate": "Bearer"})
            return False
        if is_write or is_read:
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid Bearer token"}, extra={"WWW-Authenticate": "Bearer"})
        return False

    def _read_bounded_body(self, *, max_bytes: int) -> bytes | None:
        if "transfer-encoding" in {k.lower() for k in self.headers.keys()}:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "Transfer-Encoding not supported; send Content-Length"})
            return None
        cl_values = self.headers.get_all("Content-Length") or []
        if not cl_values:
            self._send_json(HTTPStatus.LENGTH_REQUIRED, {"error": "Content-Length header is required"})
            return None
        if len(cl_values) > 1:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "multiple Content-Length headers are not allowed"})
            return None
        cl = cl_values[0]
        try:
            length = int(cl)
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid Content-Length"})
            return None
        if length < 0 or length > max_bytes:
            self._send_json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"request body must be 0..{max_bytes} bytes"})
            return None
        raw = self.rfile.read(length)
        if len(raw) != length:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "incomplete request body"})
            return None
        return raw

    def do_GET(self) -> None:  # noqa: N802
        parsed = self._preflight_limits()
        if parsed is None:
            return
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        # Unauthenticated liveness check leaks zero store metadata.
        if path == "/healthz":
            self._send_json(HTTPStatus.OK, {"status": "ok", "version": __version__})
            return

        if not self._require_auth(write=False):
            return

        store = self.server.config.store
        try:
            if path == "/":
                problem = qs.get("problem", [""])[0]
                decision = qs.get("decision", [""])[0]
                file_q = qs.get("file", [""])[0]
                case_q = qs.get("case", [""])[0]
                self._send_html(HTTPStatus.OK, _render_timeline_html(store, problem=problem, decision=decision, file_q=file_q, case_q=case_q))
                return

            if path == "/v1/attempts":
                after_cursor = qs.get("after", [None])[0]
                has_offset = "offset" in qs
                if after_cursor is not None and has_offset:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "cannot combine 'after' cursor and 'offset'"})
                    return
                if after_cursor is not None and not ID_RE.fullmatch(after_cursor):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid 'after' attempt id cursor"})
                    return
                try:
                    limit = int(qs.get("limit", [str(DEFAULT_PAGE_LIMIT)])[0])
                    offset = int(qs.get("offset", ["0"])[0]) if has_offset else 0
                except ValueError:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "limit and offset must be integers"})
                    return
                if limit < 1 or limit > MAX_PAGE_LIMIT or offset < 0:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"limit must be 1..{MAX_PAGE_LIMIT} and offset >= 0"})
                    return
                all_attempts = load_attempts(store)
                store_etag = _store_snapshot_etag(all_attempts)
                expected_snapshot = qs.get("snapshot", [None])[0]
                if expected_snapshot is not None and expected_snapshot != store_etag:
                    self._send_json(
                        HTTPStatus.CONFLICT,
                        {"error": "store snapshot changed during pagination; restart from first page", "store_etag": store_etag},
                    )
                    return
                attempts = sorted(all_attempts, key=lambda item: item["id"])
                problem_f = qs.get("problem", [None])[0]
                decision_f = qs.get("decision", [None])[0]
                if problem_f is not None:
                    attempts = [a for a in attempts if a["problem"] == problem_f]
                if decision_f is not None:
                    if decision_f == "kept":
                        attempts = [a for a in attempts if a["decided"] and a["decided"]["kept"]]
                    elif decision_f == "dropped":
                        attempts = [a for a in attempts if a["decided"] and not a["decided"]["kept"]]
                    elif decision_f == "unmeasured":
                        attempts = [a for a in attempts if a["decided"] is None]
                    else:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "decision must be kept, dropped or unmeasured"})
                        return
                total = len(attempts)
                remaining = [a for a in attempts if a["id"] > after_cursor] if after_cursor is not None else attempts[offset:]
                page_rows: list[dict[str, Any]] = []
                used_bytes = 0
                for item in remaining[:limit]:
                    entry = {"attempt": item, "etag": attempt_sha256(item)}
                    item_bytes = len((json.dumps(item, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8"))
                    if item_bytes > MAX_ATTEMPT_BYTES:
                        self._send_json(
                            HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                            {
                                "error": (
                                    f"legacy attempt {item['id']} ({item_bytes} bytes) exceeds sync transfer limit "
                                    f"({MAX_ATTEMPT_BYTES} bytes); move or archive it outside the synced store before syncing"
                                )
                            },
                        )
                        return
                    entry_size = len(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode("utf-8")) + 2
                    if page_rows and (used_bytes + entry_size) > MAX_PAGE_BYTES:
                        break
                    page_rows.append(entry)
                    used_bytes += entry_size
                has_more = len(page_rows) < len(remaining)
                next_cursor = page_rows[-1]["attempt"]["id"] if (has_more and page_rows) else None
                next_offset = (offset + len(page_rows)) if (has_more and after_cursor is None) else None
                self._send_json(HTTPStatus.OK, {
                    "attempts": page_rows,
                    "total": total,
                    "limit": limit,
                    "offset": offset if after_cursor is None else None,
                    "has_more": has_more,
                    "next_offset": next_offset,
                    "next_cursor": next_cursor,
                    "store_etag": store_etag,
                })
                return

            if path.startswith("/v1/attempts/"):
                aid = urllib.parse.unquote(path[len("/v1/attempts/"):])
                if not ID_RE.fullmatch(aid):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid attempt id"})
                    return
                found = next((a for a in load_attempts(store) if a["id"] == aid), None)
                if found is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"no attempt {aid}"})
                    return
                etag = attempt_sha256(found)
                self._send_json(HTTPStatus.OK, {"attempt": found, "etag": etag}, extra={"ETag": f'"{etag}"'})
                return

            if path == "/v1/why":
                files = qs.get("file", [])
                cases = qs.get("case", [])
                problem = qs["problem"][0] if "problem" in qs else None
                report = why(store, files=files, cases=cases, problem=problem)
                self._send_json(HTTPStatus.OK, report)
                return

            if path.startswith("/v1/check/"):
                aid = urllib.parse.unquote(path[len("/v1/check/"):])
                if not ID_RE.fullmatch(aid):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid attempt id"})
                    return
                report = check_attempt(store, aid)
                self._send_json(HTTPStatus.OK, report)
                return

            if path == "/v1/audit":
                ref = qs["reference"][0] if "reference" in qs else None
                ev = qs["evaluator"][0] if "evaluator" in qs else None
                report = audit(store, reference_id=ref, evaluator=ev)
                self._send_json(HTTPStatus.OK, report)
                return

            if path == "/v1/tldr":
                files = qs.get("file", [])
                cases = qs.get("case", [])
                problem = qs["problem"][0] if "problem" in qs else None
                ev = qs["evaluator"][0] if "evaluator" in qs else None
                report = tldr(store, files=files, cases=cases, problem=problem, evaluator=ev)
                self._send_json(HTTPStatus.OK, report)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except SimError as exc:
            status = HTTPStatus.NOT_FOUND if str(exc).startswith("no attempt ") else HTTPStatus.BAD_REQUEST
            self._send_json(status, {"error": str(exc)})
        except OSError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_PUT(self) -> None:  # noqa: N802
        parsed = self._preflight_limits()
        if parsed is None:
            return
        if not parsed.path.startswith("/v1/attempts/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not self._require_auth(write=True):
            return

        aid = urllib.parse.unquote(parsed.path[len("/v1/attempts/"):])
        if not ID_RE.fullmatch(aid):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid attempt id"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Content-Type must be application/json"})
            return
        raw = self._read_bounded_body(max_bytes=MAX_ATTEMPT_BODY_BYTES)
        if raw is None:
            return
        try:
            body = _strict_json_loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
            return
        if not isinstance(body, dict) or body.get("id") != aid:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "attempt JSON 'id' must match URL path id"})
            return

        raw_inm = self.headers.get("If-None-Match")
        raw_im = self.headers.get("If-Match")
        if raw_inm is not None and raw_im is not None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "cannot combine If-Match and If-None-Match"})
            return
        expected_sha: str | None = None
        allow_create = True
        precondition_used = False
        if raw_inm is not None:
            if raw_inm.strip() != "*":
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "only If-None-Match: * is supported"})
                return
            expected_sha = ""
            precondition_used = True
        elif raw_im is not None:
            candidate_im = raw_im.strip()
            if candidate_im.startswith("W/"):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "weak ETags are not supported in If-Match"})
                return
            stripped_im = candidate_im[1:-1] if len(candidate_im) >= 2 and candidate_im[0] == '"' and candidate_im[-1] == '"' else candidate_im
            if not _SHA256_RE.fullmatch(stripped_im):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "If-Match must contain a 64-hex-character SHA-256 ETag"})
                return
            expected_sha = stripped_im
            allow_create = False
            precondition_used = True

        try:
            result = import_attempt(
                self.server.config.store,
                body,
                expected_sha256=expected_sha,
                allow_create=allow_create,
                max_attempts=self.server.config.max_attempts,
            )
            status = HTTPStatus.CREATED if result["status"] == "created" else HTTPStatus.OK
            self._send_json(status, result, extra={"ETag": f'"{result["etag"]}"'})
        except ConflictError as exc:
            code = HTTPStatus.PRECONDITION_FAILED if (precondition_used and "precondition failed" in str(exc)) else HTTPStatus.CONFLICT
            self._send_json(code, {"error": str(exc)})
        except SimError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except OSError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = self._preflight_limits()
        if parsed is None:
            return

        if parsed.path == "/v1/webhook/github":
            self._handle_github_webhook()
            return

        if parsed.path == "/v1/pr-files-why":
            if not self._require_auth(write=False):
                return
            ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Content-Type must be application/json"})
                return
            raw = self._read_bounded_body(max_bytes=MAX_POST_BODY_BYTES)
            if raw is None:
                return
            try:
                body = _strict_json_loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise SimError("request body must be a JSON object")
                files = body.get("files", [])
                cases = body.get("cases", [])
                problem = body.get("problem")
                if not isinstance(files, list) or not all(type(x) is str for x in files):
                    raise SimError("'files' must be a list of strings")
                if not isinstance(cases, list) or not all(type(x) is str for x in cases):
                    raise SimError("'cases' must be a list of strings")
                if problem is not None and type(problem) is not str:
                    raise SimError("'problem' must be a string or null")
                report = why(self.server.config.store, files=files, cases=cases, problem=problem)
                self._send_json(HTTPStatus.OK, {"why": report, "markdown": format_why_markdown(report)})
            except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {exc}"})
            except SimError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def _handle_github_webhook(self) -> None:
        secret = self.server.config.webhook_secret
        if not secret:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "GitHub webhook secret is not configured"})
            return
        raw = self._read_bounded_body(max_bytes=MAX_POST_BODY_BYTES)
        if raw is None:
            return
        sig = (self.headers.get("X-Hub-Signature-256") or "").strip()
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, expected):
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "invalid X-Hub-Signature-256 signature"})
            return
        event = (self.headers.get("X-GitHub-Event") or "").strip()
        delivery = (self.headers.get("X-GitHub-Delivery") or "").strip()
        if event not in ("ping", "pull_request"):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"unsupported X-GitHub-Event {event!r}; expected ping or pull_request"})
            return
        if not delivery:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "missing required X-GitHub-Delivery header"})
            return
        try:
            payload = _strict_json_loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON payload: {exc}"})
            return
        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "webhook payload must be a JSON object"})
            return
        repo_name = ""
        repo_obj = payload.get("repository")
        if isinstance(repo_obj, dict) and isinstance(repo_obj.get("full_name"), str):
            repo_name = repo_obj["full_name"]
        if self.server.config.webhook_repos and repo_name not in self.server.config.webhook_repos:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"repository {repo_name!r} is not in --webhook-repo-allowlist"})
            return
        # Best-effort in-memory duplicate delivery detection (GitHub does not sign X-GitHub-Delivery or timestamps).
        duplicate = self.server.record_delivery(delivery)
        if event == "ping":
            self._send_json(HTTPStatus.OK, {
                "status": "ok",
                "event": "ping",
                "repository": repo_name or None,
                "delivery_id": delivery,
                "duplicate_delivery": duplicate,
            })
            return
        pr = payload.get("pull_request") if isinstance(payload.get("pull_request"), dict) else {}
        self._send_json(HTTPStatus.ACCEPTED, {
            "status": "acknowledged",
            "event": "pull_request",
            "action": payload.get("action") if isinstance(payload.get("action"), str) else None,
            "repository": repo_name or None,
            "pull_number": pr.get("number") if type(pr.get("number")) is int else None,
            "delivery_id": delivery,
            "duplicate_delivery": duplicate,
            "note": (
                "Standard GitHub pull_request webhooks do not include the changed-file list; "
                "run the Wise Memory GitHub Action (action.yml) or POST changed files to /v1/pr-files-why. "
                "duplicate_delivery is best-effort in-memory detection only (unsigned header)."
            ),
        })


def create_server(config: ServerConfig) -> WiseMemHTTPServer:
    _validate_config(config)
    return WiseMemHTTPServer((config.host, config.port), _Handler, config)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="wisemem-server",
        description="Self-hostable Wise Memory team sync API, webhook receiver and read-only Web Timeline UI.",
    )
    root.add_argument("--version", action="version", version=f"wisemem-server {__version__}")
    root.add_argument("--store", type=Path, default=Path("sim-log"), help="directory of attempt files (default: ./sim-log)")
    root.add_argument("--host", default="127.0.0.1", help="bind host (default: 127.0.0.1)")
    root.add_argument("--port", type=int, default=8765, help="bind port (default: 8765)")
    root.add_argument("--write-token-env", default="WISEMEM_WRITE_TOKEN", help="env var for read+write bearer token (>=32 chars)")
    root.add_argument("--read-token-env", default="WISEMEM_READ_TOKEN", help="optional env var for read-only bearer token (>=32 chars)")
    root.add_argument("--token-env", default="WISEMEM_SERVER_TOKEN", help="fallback env var for read+write bearer token (>=32 chars)")
    root.add_argument("--webhook-secret-env", default="WISEMEM_WEBHOOK_SECRET", help="optional env var for GitHub HMAC-SHA256 secret (>=32 chars)")
    root.add_argument("--webhook-repo-allowlist", action="append", default=[], metavar="OWNER/REPO", help="allowed GitHub repository full names")
    root.add_argument("--allowed-host", action="append", default=[], help="additional allowed Host header values (for reverse proxy)")
    root.add_argument("--allow-unauthenticated-localhost", action="store_true", help="permit unauthenticated access on loopback bind host only")
    root.add_argument("--max-workers", type=int, default=16, help="maximum concurrent request threads (default: 16)")
    root.add_argument("--max-attempts", type=int, default=10000, help="maximum attempts stored via sync/PUT (default: 10000)")
    return root


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    write_tok = os.environ.get(args.write_token_env, "").strip() or os.environ.get(args.token_env, "").strip()
    read_tok = os.environ.get(args.read_token_env, "").strip()
    webhook_secret = os.environ.get(args.webhook_secret_env, "").strip()
    cfg = ServerConfig(
        store=args.store,
        host=args.host,
        port=args.port,
        write_token=write_tok,
        read_token=read_tok,
        webhook_secret=webhook_secret,
        webhook_repos=tuple(args.webhook_repo_allowlist),
        allow_unauthenticated_localhost=args.allow_unauthenticated_localhost,
        allowed_hosts=tuple(args.allowed_host),
        max_workers=args.max_workers,
        max_attempts=args.max_attempts,
    )
    try:
        server = create_server(cfg)
    except (SimError, OSError) as exc:
        print(f"wisemem-server: {exc}", file=sys.stderr)
        return 2

    def _handle_signal(_signum: int, _frame: Any) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    addr, port = server.server_address[:2]
    sys.stderr.write(f"wisemem-server {__version__}: listening on http://{addr}:{port} (store={cfg.store})\n")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
