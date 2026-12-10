"""Bidirectional additive sync client for Wise Memory (``sim.sync.v1``).

Replicates author-supplied attempt records between a local ``--store`` and a
``wisemem-server`` instance:
- Requires HTTPS for remote URLs; permits HTTP only for loopback hosts unless
  ``--allow-insecure-http`` is explicitly passed.
- Disables HTTP redirects so bearer tokens cannot leak across origins or
  downgrade from HTTPS to HTTP.
- Uses ``sim_memory.import_attempt`` locally and conditional ``ETag`` /
  ``If-Match`` / ``If-None-Match`` PUTs remotely.
- Upgrades unmeasured -> measured ONLY when every prediction field matches
  identically; never overwrites divergent amendments or measured attempts.
- Sync is additive and does NOT propagate withdrawals/deletions.
"""

from __future__ import annotations

import json
import math
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

from sim_memory import __version__
from sim_memory.core import (
    ConflictError,
    MAX_ATTEMPT_BYTES,
    SimError,
    attempt_sha256,
    import_attempt,
    load_attempts,
    validate_attempt,
)

SYNC_SCHEMA = "sim.sync.v1"
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
_MAX_LIST_BYTES = 8 * 1024 * 1024
_MAX_ITEM_BYTES = MAX_ATTEMPT_BYTES + 65536
_PAGE_LIMIT = 200
_MAX_SNAPSHOT_RETRIES = 3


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


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise SimError(f"remote server attempted HTTP redirect ({code}); redirects are disabled to protect credentials")


def _validate_remote_url(remote: str, *, allow_insecure_http: bool) -> str:
    parsed = urllib.parse.urlsplit(remote)
    if parsed.scheme not in ("https", "http"):
        raise SimError(f"remote URL must use https:// (or http:// on loopback); got {parsed.scheme!r}")
    if parsed.username is not None or parsed.password is not None:
        raise SimError("remote URL must not contain userinfo (pass credentials via --token-env)")
    if parsed.fragment:
        raise SimError("remote URL must not contain a fragment")
    host = (parsed.hostname or "").lower()
    if not host:
        raise SimError("remote URL is missing a hostname")
    if parsed.scheme == "http" and host not in _LOOPBACK_HOSTS and not allow_insecure_http:
        raise SimError(f"refusing plain http:// to non-loopback host {host!r}; use https:// (or --allow-insecure-http)")
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
    return base


def _redact(text: str, token: str) -> str:
    return text.replace(token, "[REDACTED]") if token else text


def _build_opener(*, use_env_proxy: bool) -> urllib.request.OpenerDirector:
    handlers: list[Any] = [_NoRedirectHandler()]
    if not use_env_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    return urllib.request.build_opener(*handlers)


def _http_json(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    *,
    token: str,
    timeout: float,
    max_bytes: int,
    body: Mapping[str, Any] | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    headers = {"Accept": "application/json", "User-Agent": f"wisemem-sync/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data: bytes | None = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise SimError(f"remote response from {url} exceeded {max_bytes} bytes")
            parsed = _strict_json_loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(parsed, dict):
                raise SimError(f"remote response from {url} was not a JSON object")
            return int(resp.status), parsed
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(min(max_bytes, 65536))
            parsed = _strict_json_loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(parsed, dict):
                parsed = {"error": raw.decode("utf-8", errors="replace")}
        except Exception:
            parsed = {"error": str(exc.reason)}
        if exc.code in (409, 412):
            return exc.code, parsed
        msg = parsed.get("error") or str(exc.reason)
        raise SimError(_redact(f"remote HTTP {exc.code} on {method} {url}: {msg}", token)) from exc
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, RecursionError) as exc:
        raise SimError(_redact(f"sync transport error on {method} {url}: {exc}", token)) from exc


def _list_remote_attempts(
    opener: urllib.request.OpenerDirector,
    base_url: str,
    *,
    token: str,
    timeout: float,
) -> dict[str, tuple[dict[str, Any], str]]:
    for _attempt in range(_MAX_SNAPSHOT_RETRIES):
        remote: dict[str, tuple[dict[str, Any], str]] = {}
        after_cursor: str | None = None
        snapshot: str | None = None
        snapshot_changed = False
        while True:
            params = [f"limit={_PAGE_LIMIT}"]
            if after_cursor is not None:
                params.append(f"after={urllib.parse.quote(after_cursor, safe='')}")
            if snapshot is not None:
                params.append(f"snapshot={urllib.parse.quote(snapshot, safe='')}")
            url = f"{base_url}/v1/attempts?{'&'.join(params)}"
            status, payload = _http_json(opener, "GET", url, token=token, timeout=timeout, max_bytes=_MAX_LIST_BYTES)
            if status == 409:
                snapshot_changed = True
                break
            page_etag = payload.get("store_etag")
            if type(page_etag) is not str or not page_etag:
                raise SimError("remote /v1/attempts response missing 'store_etag'")
            if snapshot is None:
                snapshot = page_etag
            elif page_etag != snapshot:
                snapshot_changed = True
                break
            items = payload.get("attempts")
            if not isinstance(items, list):
                raise SimError("remote /v1/attempts response missing 'attempts' list")
            for row in items:
                if not isinstance(row, dict) or not isinstance(row.get("attempt"), dict) or type(row.get("etag")) is not str:
                    raise SimError("remote /v1/attempts returned malformed entry")
                att = validate_attempt(row["attempt"])
                aid = att["id"]
                if aid in remote:
                    raise SimError(f"remote pagination returned duplicate attempt id {aid}")
                computed = attempt_sha256(att)
                if row["etag"] != computed:
                    raise SimError(f"remote etag mismatch for attempt {aid}")
                remote[aid] = (att, computed)
            if not payload.get("has_more"):
                return remote
            next_cursor = payload.get("next_cursor")
            if type(next_cursor) is not str or not next_cursor or (after_cursor is not None and next_cursor <= after_cursor):
                raise SimError("remote pagination returned invalid next_cursor")
            after_cursor = next_cursor
        if not snapshot_changed:
            return remote
    raise SimError("remote store snapshot changed repeatedly during pagination; retry sync")


def _prediction_identity(attempt: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        attempt["schema"],
        attempt["id"],
        attempt["problem"],
        attempt["what"],
        tuple(attempt["files"]),
        tuple(attempt["predicted"]),
        attempt["predicted_at"],
    )


def sync_store(
    store: Path,
    *,
    remote: str,
    token_env: str = "WISEMEM_TOKEN",
    direction: str = "both",
    dry_run: bool = False,
    allow_insecure_http: bool = False,
    use_env_proxy: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Synchronize ``store`` with a ``wisemem-server`` remote using conditional CAS updates."""

    if direction not in ("both", "push", "pull"):
        raise SimError("direction must be 'both', 'push' or 'pull'")
    if timeout <= 0:
        raise SimError("--timeout must be positive")
    base_url = _validate_remote_url(remote, allow_insecure_http=allow_insecure_http)
    token = os.environ.get(token_env, "").strip() if token_env else ""
    opener = _build_opener(use_env_proxy=use_env_proxy)

    local_list = load_attempts(store)
    local_map: dict[str, tuple[dict[str, Any], str]] = {att["id"]: (att, attempt_sha256(att)) for att in local_list}
    remote_map = _list_remote_attempts(opener, base_url, token=token, timeout=timeout)

    pushed: list[str] = []
    pulled: list[str] = []
    upgraded_remote: list[str] = []
    upgraded_local: list[str] = []
    unchanged: list[str] = []
    conflicts: list[dict[str, Any]] = []

    all_ids = sorted(set(local_map) | set(remote_map))
    for aid in all_ids:
        in_local = aid in local_map
        in_remote = aid in remote_map

        if in_local and not in_remote:
            if direction in ("both", "push"):
                local_att, _ = local_map[aid]
                validate_attempt(local_att)
                if dry_run:
                    pushed.append(aid)
                else:
                    status, resp = _http_json(
                        opener,
                        "PUT",
                        f"{base_url}/v1/attempts/{urllib.parse.quote(aid, safe='')}",
                        token=token,
                        timeout=timeout,
                        max_bytes=_MAX_ITEM_BYTES,
                        body=local_att,
                        extra_headers={"If-None-Match": "*"},
                    )
                    if status in (200, 201):
                        pushed.append(aid)
                    else:
                        conflicts.append({"id": aid, "side": "remote", "reason": resp.get("error", f"HTTP {status}")})
            continue

        if in_remote and not in_local:
            if direction in ("both", "pull"):
                remote_att, _ = remote_map[aid]
                if dry_run:
                    # Validate candidate without writing during dry-run.
                    pulled.append(aid)
                else:
                    try:
                        import_attempt(store, remote_att, expected_sha256="", allow_create=True)
                        pulled.append(aid)
                    except ConflictError as exc:
                        conflicts.append({"id": aid, "side": "local", "reason": str(exc)})
            continue

        # Present on both sides.
        local_att, local_etag = local_map[aid]
        remote_att, remote_etag = remote_map[aid]
        if local_etag == remote_etag:
            unchanged.append(aid)
            continue

        same_pred = _prediction_identity(local_att) == _prediction_identity(remote_att)
        if same_pred and local_att["measured"] is not None and remote_att["measured"] is None:
            if direction in ("both", "push"):
                validate_attempt(local_att)
                if dry_run:
                    upgraded_remote.append(aid)
                else:
                    status, resp = _http_json(
                        opener,
                        "PUT",
                        f"{base_url}/v1/attempts/{urllib.parse.quote(aid, safe='')}",
                        token=token,
                        timeout=timeout,
                        max_bytes=_MAX_ITEM_BYTES,
                        body=local_att,
                        extra_headers={"If-Match": f'"{remote_etag}"'},
                    )
                    if status in (200, 201):
                        upgraded_remote.append(aid)
                    else:
                        conflicts.append({"id": aid, "side": "remote", "reason": resp.get("error", f"HTTP {status}")})
            continue

        if same_pred and local_att["measured"] is None and remote_att["measured"] is not None:
            if direction in ("both", "pull"):
                if dry_run:
                    upgraded_local.append(aid)
                else:
                    try:
                        import_attempt(store, remote_att, expected_sha256=local_etag, allow_create=False)
                        upgraded_local.append(aid)
                    except ConflictError as exc:
                        conflicts.append({"id": aid, "side": "local", "reason": str(exc)})
            continue

        conflicts.append({
            "id": aid,
            "side": "both",
            "local_etag": local_etag,
            "remote_etag": remote_etag,
            "reason": (
                "prediction fields differ between local and remote (e.g. amended on one side)"
                if not same_pred
                else "both sides have divergent measurements"
            ),
        })

    return {
        "schema": SYNC_SCHEMA,
        "remote": base_url,
        "direction": direction,
        "dry_run": bool(dry_run),
        "note": "Additive replication of author-supplied records; withdrawals/deletions are not propagated.",
        "pushed": pushed,
        "pulled": pulled,
        "upgraded_remote": upgraded_remote,
        "upgraded_local": upgraded_local,
        "unchanged": unchanged,
        "conflicts": conflicts,
        "ok": len(conflicts) == 0,
    }
