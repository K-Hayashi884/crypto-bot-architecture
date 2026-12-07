"""Silent Windows Failover Pre-Shutdown & Periodic Project Sync Hook for Tokyo GCP VM.

Invoked via `.venv\\Scripts\\pythonw.exe` (zero console popup):
  - `--pre-shutdown`: Triggered on Windows Event ID 1074 (System/User32 shutdown/restart).
    If `failover_on_shutdown` is enabled in `data/gcp_remote_config.json`, immediately fires
    `gcloud compute instances start ... --async` before Windows powers off.
  - `--sync-if-running`: Periodic (30-min) silent check; if the GCP VM is already `RUNNING`
    (weekday daytime schedule or manually started), syncs fresh code, Wiki, and non-secret
    state JSONs to `/opt/crypto-bot` without ever waking a stopped VM.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT_DIR / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from crypto_bot.colab_glm.gcp_remote_manager import (  # noqa: E402
    get_gcp_vm_status,
    load_gcp_config,
    start_gcp_vm,
    sync_project_to_gcp_vm,
)

JST = timezone(timedelta(hours=9))


def _log(msg: str) -> None:
    log_path = ROOT_DIR / "logs" / "gcp_failover.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {msg}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="GCP Failover Pre-Shutdown & Sync Hook")
    parser.add_argument("--pre-shutdown", action="store_true", help="Boot GCP VM async before Windows shutdown")
    parser.add_argument("--sync-if-running", action="store_true", help="Sync project bundle only if GCP VM is RUNNING")
    args = parser.parse_args()

    cfg = load_gcp_config(ROOT_DIR)
    if args.pre_shutdown:
        if not bool(cfg.get("failover_on_shutdown", True)):
            _log("PRE_SHUTDOWN skipped (failover_on_shutdown=False)")
            return 0
        res = start_gcp_vm(ROOT_DIR, async_mode=True, reason="WINDOWS_SHUTDOWN_1074")
        _log(f"PRE_SHUTDOWN start_gcp_vm(async=True) -> ok={res.get('ok')} detail={res.get('detail')}")
        return 0 if res.get("ok") else 1

    if args.sync_if_running:
        st = get_gcp_vm_status(ROOT_DIR, force_refresh=True, query_cloud=True)
        if not st.get("running"):
            _log(f"SYNC_SKIPPED vm_status={st.get('status')}")
            return 0
        res = sync_project_to_gcp_vm(ROOT_DIR, restart_console=False)
        _log(
            f"SYNC_DONE ok={res.get('ok')} files={res.get('file_count', 0)} "
            f"url={res.get('remote_tunnel_url', '')} err={res.get('error', '')}"
        )
        return 0 if res.get("ok") else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
