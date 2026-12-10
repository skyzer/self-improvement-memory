# Self-Hosting Wise Memory (`wisemem-server`)

`wisemem-server` is a zero-dependency, self-hostable team sync server, query API, GitHub webhook receiver and read-only Web Timeline UI backed directly by a Wise Memory store directory (`./sim-log`).

## Security model

- **Put a TLS reverse proxy in front for non-loopback deployments.** `wisemem-server` speaks plain HTTP; terminate HTTPS at Caddy, Nginx, Traefik or your VPC load balancer and pass `--allowed-host <your-public-hostname>`.
- **Separate read and write tokens.** Generate high-entropy secrets (>= 32 characters):
  ```bash
  export WISEMEM_WRITE_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
  export WISEMEM_READ_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(36))')"
  ```
- **Sync replicates author-supplied records.** The server validates `sim.attempt.v1` schema and enforces immutable measured records and conditional `ETag`/`If-Match` updates, but it does not re-run your tests or cryptographically prove measurements. Restrict write tokens to trusted engineers and CI runners.
- **Single-host filesystem locking.** Concurrency safety relies on POSIX `fcntl.flock` on the store directory file descriptor. Mount `/data/sim-log` on a local POSIX filesystem (ext4/XFS/APFS), not an unlocked NFS share, and run a single server replica per store directory.

## Running with Docker

Ensure the host mount directory is owned by UID/GID `10001` (the non-root `wisemem` user inside the container):

```bash
mkdir -p ./wisemem-data/sim-log
chown -R 10001:10001 ./wisemem-data

docker build -t wisemem-server:0.4.0 .
docker run -d --name wisemem-server \
  -p 127.0.0.1:8765:8765 \
  -v "$(pwd)/wisemem-data:/data" \
  -e WISEMEM_WRITE_TOKEN \
  -e WISEMEM_READ_TOKEN \
  wisemem-server:0.4.0 \
  --store /data/sim-log --host 0.0.0.0 --port 8765 --allowed-host wisemem.internal.example
```

Verify health (unauthenticated liveness endpoint; leaks zero store data):

```bash
curl -fsS http://127.0.0.1:8765/healthz
```

Graceful shutdown responds to `SIGTERM` (`docker stop wisemem-server`).

## Example Caddy TLS reverse proxy

```caddyfile
wisemem.internal.example {
    reverse_proxy 127.0.0.1:8765 {
        header_up Host {host}
    }
}
```

## Syncing teammates and CI

```bash
export WISEMEM_TOKEN="$WISEMEM_WRITE_TOKEN"
wisemem-agent --store ./sim-log sync --remote https://wisemem.internal.example --direction both
```

- Sync is **additive**: new attempts are pushed/pulled and unmeasured attempts upgrade to measured only when every prediction field matches identically. Divergent amendments or conflicting measurements are never overwritten and return exit `1` with details.
- Withdrawals/deletions are not propagated by sync.

## Consistent backup & restore

Because `wisemem-agent sync --direction pull` is additive and uses snapshot-verified keyset pagination (`store_etag` + `after` cursor), **exclusively create a brand-new empty directory** (via `mktemp -d`) for every backup and abort before auditing if creation or sync fails (reusing an existing directory can leave withdrawn remote records behind):

```bash
set -euo pipefail
mkdir -p ./backups
BACKUP_DIR="$(mktemp -d "./backups/sim-log-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")"

if ! WISEMEM_TOKEN="$WISEMEM_READ_TOKEN" \
  wisemem-agent --store "$BACKUP_DIR" sync --remote https://wisemem.internal.example --direction pull; then
  rm -rf "$BACKUP_DIR"
  echo "Backup pull failed; discarded incomplete directory." >&2
  exit 1
fi

# Verify every attempt file in the new backup snapshot before relying on it.
wisemem --store "$BACKUP_DIR" audit
```

If writes land on the server mid-listing, the client detects the changed `store_etag` and retries from page 1 (up to 3 attempts); on very write-heavy servers, pause writes or snapshot the underlying volume for guaranteed single-instant backups. To restore, stop the server, replace `/data/sim-log` with the verified backup owned by `10001:10001`, and restart.

## GitHub webhook setup

Set `WISEMEM_WEBHOOK_SECRET` (>= 32 chars) and optionally `--webhook-repo-allowlist owner/repo`. Point a GitHub webhook at `POST https://wisemem.internal.example/v1/webhook/github` for `ping` and `pull_request` events.

- Requests are authenticated strictly with HMAC-SHA256 `X-Hub-Signature-256` over the exact raw request bytes, and require a non-empty `X-GitHub-Delivery` header.
- The server keeps a bounded in-memory set of recent `X-GitHub-Delivery` IDs for **best-effort duplicate-delivery detection** only — it is **not** a cryptographic replay defense (GitHub does not sign `X-GitHub-Delivery`, `X-GitHub-Event`, or a timestamp), and the handler performs acknowledgement only with no state-mutating side effects.
- Because standard GitHub `pull_request` webhooks do not contain the list of changed files, the webhook acknowledges the delivery cleanly. For per-PR changed-file lookups from CI, POST `{"files": [...]}` to `POST /v1/pr-files-why` with your read bearer token, or use the included read-only GitHub Action (`action.yml`).
