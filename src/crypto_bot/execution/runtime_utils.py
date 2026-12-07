"""Shared runtime utilities for environment loading and exclusive process locking."""
from __future__ import annotations

import logging
import os
import random
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)


def _load_dotenv_if_present(root_dir: Path) -> None:
    """Load key=value pairs from `<root_dir>/.env` into `os.environ` (only if not already set)."""
    env_path = root_dir / ".env"
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k and k not in os.environ:
            os.environ[k] = v


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return True


@contextmanager
def exclusive_cycle_lock(
    lock_path: Path,
    stale_seconds: float = 300.0,
    wait_seconds: float = 45.0,
) -> Iterator[None]:
    """Acquire an exclusive lockfile with bounded jittered wait, PID-alive check & owner-token unlink safety."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    eff_stale = max(300.0, float(stale_seconds))
    deadline = time.monotonic() + max(0.0, float(wait_seconds))
    owner_token = f"{os.getpid()}:{uuid.uuid4().hex[:10]}"
    fd: int | None = None

    while True:
        same_pid = False
        if lock_path.exists():
            try:
                st = lock_path.stat()
                age = time.time() - st.st_mtime
                dead_pid = False
                try:
                    txt = lock_path.read_text(encoding="utf-8", errors="ignore")
                    for tok in txt.split():
                        if tok.startswith("pid="):
                            holder_pid = int(tok.split("=", 1)[1])
                            if holder_pid == os.getpid():
                                same_pid = True
                            elif not _is_pid_alive(holder_pid):
                                dead_pid = True
                            break
                except Exception:
                    pass
                if dead_pid or age > eff_stale:
                    logger.warning("Reclaiming stale/dead lockfile %s (age=%.0fs, dead_pid=%s).", lock_path, age, dead_pid)
                    lock_path.unlink(missing_ok=True)
            except OSError:
                pass

        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError as exc:
            if same_pid or time.monotonic() >= deadline:
                raise RuntimeError(f"Another cycle is already running (lock: {lock_path}).") from exc
            time.sleep(0.35 + random.uniform(0.0, 0.35))

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"pid={os.getpid()} token={owner_token} started_utc={datetime.now(timezone.utc).isoformat()}\n")
        yield
    finally:
        try:
            if lock_path.exists():
                cur_txt = lock_path.read_text(encoding="utf-8", errors="ignore")
                if f"token={owner_token}" in cur_txt:
                    lock_path.unlink(missing_ok=True)
        except OSError:
            pass
