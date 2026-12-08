"""Cross-process locking and atomic file persistence for SIM stores.

Invariants:
- Uses one dedicated, persistent `.lock` file per store directory (NEVER unlinked
  or replaced, preventing split-inode races across concurrent agents).
- Bounded lock acquisition with exponential backoff; raises LockTimeoutError
  instead of hanging hooks indefinitely.
- Locks are held ONLY for fast read-validate-modify-write transactions, NEVER
  across LLM or evaluator executions.
- Writes use temp file + flush + fsync + os.replace + parent-dir fsync.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Iterator


class LockTimeoutError(TimeoutError):
    """Raised when the SIM store lock cannot be acquired within timeout_seconds."""


@contextlib.contextmanager
def store_lock(store_dir: Path, *, timeout_seconds: float = 10.0) -> Iterator[None]:
    """Acquire an exclusive advisory lock on `<store_dir>/.lock` with bounded wait."""
    store_dir.mkdir(parents=True, exist_ok=True)
    lock_path = store_dir / ".lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + max(0.05, timeout_seconds)
    delay = 0.005
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LockTimeoutError(
                        f"Timed out after {timeout_seconds:.2f}s waiting for SIM store lock {lock_path}"
                    ) from exc
                time.sleep(min(delay, remaining))
                delay = min(delay * 1.5, 0.1)
        yield
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync so atomic rename is durable across power loss."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_json(path: Path, data: Any, *, mode: int = 0o644) -> None:
    """Atomically write canonical UTF-8 JSON with fsync + replace + dir fsync."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    raw = payload.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        _fsync_directory(path.parent)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def read_json_if_exists(path: Path) -> Any | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))
