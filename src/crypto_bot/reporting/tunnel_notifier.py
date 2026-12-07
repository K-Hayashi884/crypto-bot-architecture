"""Multi-Channel Dashboard Tunnel URL Notifier (Smartphone ntfy + Windows Desktop Toast/Balloon).

Called automatically by `scripts/ensure_dashboard_and_tunnel.ps1` on PC reboot or tunnel reconnect.
Deduplicates against `logs/last_notified_tunnel_url.txt` so it only fires when the public HTTPS
Quick Tunnel URL actually changes (unless `--force` is specified).
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from crypto_bot.execution.runtime_utils import _load_dotenv_if_present
from crypto_bot.reporting.security_alerts import ensure_security_env_defaults

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))
_URL_RE = re.compile(r"^https://[a-zA-Z0-9\-\.]+\.[a-zA-Z]{2,}(?::\d+)?/?$")


def _send_ntfy_url(topic: str, url: str, reason: str, ts_jst: str) -> tuple[bool, str]:
    body = (
        f"ダッシュボードURLが更新されました ({reason})\n"
        f"時刻: {ts_jst}\n"
        f"スマホ・外部アクセス: {url}\n"
        f"ローカル: https://127.0.0.1:8787\n"
        f"※この通知をタップすると新しいダッシュボードを開けます。"
    )
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        headers={
            "Title": f"CryptoBot Dashboard URL ({reason})",
            "Priority": "high",
            "Click": url,
            "Actions": f"view, Open Dashboard, {url}",
            "Content-Type": "text/plain; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return (200 <= int(getattr(resp, "status", 200)) < 300), f"HTTP {getattr(resp, 'status', 200)}"
    except Exception as exc:
        return False, str(exc)


def _send_windows_desktop_notification(url: str, reason: str, ts_jst: str) -> tuple[bool, str]:
    if os.name != "nt":
        return False, "NON_WINDOWS"
    safe_url = url.replace("'", "").replace('"', "").strip()
    safe_reason = reason.replace("'", " ").replace('"', " ")[:40]
    safe_ts = ts_jst.replace("'", " ")[:24]
    # Try Windows 10/11 Action Center Toast first, then fall back cleanly to NotifyIcon Balloon!
    ps = f"""
$title = 'CryptoBot ダッシュボード起動 ({safe_reason})'
$line1 = '新URL: {safe_url}'
$line2 = '時刻: {safe_ts} (logs/remote_tunnel_url.txt に保存済)'
$sent = $false
try {{
    [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
    [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
    $xml = New-Object Windows.Data.Xml.Dom.XmlDocument
    $xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$title</text><text>$line1</text><text>$line2</text></binding></visual></toast>")
    $toast = New-Object Windows.UI.Notifications.ToastNotification $xml
    $appId = '{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe'
    [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($appId).Show($toast)
    $sent = $true
}} catch {{
    $sent = $false
}}
if (-not $sent) {{
    Add-Type -AssemblyName System.Windows.Forms
    $n = New-Object System.Windows.Forms.NotifyIcon
    $n.Icon = [System.Drawing.SystemIcons]::Information
    $n.Visible = $true
    $n.ShowBalloonTip(10000, $title, "$line1`n$line2", [System.Windows.Forms.ToolTipIcon]::Info)
    Start-Sleep -Seconds 3
    $n.Dispose()
}}
"""
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
            startupinfo=si,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        )
        return proc.returncode == 0, (proc.stderr.strip()[:120] if proc.returncode != 0 else "OK")
    except Exception as exc:
        return False, str(exc)


def notify_tunnel_url_if_changed(
    root_dir: Path,
    url: str | None = None,
    *,
    reason: str = "BOOT_OR_RECONNECT",
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Notify smartphone (`ntfy.sh` + optional webhook/Telegram) and Windows desktop when tunnel URL changes."""
    _load_dotenv_if_present(root_dir)
    sec_cfg = ensure_security_env_defaults(root_dir)
    logs_dir = root_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)

    url_file = logs_dir / "remote_tunnel_url.txt"
    last_file = logs_dir / "last_notified_tunnel_url.txt"

    cur_url = (url or (url_file.read_text(encoding="utf-8").strip() if url_file.exists() else "")).strip()
    if not cur_url or not _URL_RE.match(cur_url):
        return {"notified": False, "skipped_reason": "INVALID_OR_EMPTY_URL", "url": cur_url}

    prev_url = last_file.read_text(encoding="utf-8").strip() if last_file.exists() else ""
    if (not force) and prev_url == cur_url:
        return {"notified": False, "skipped_reason": "UNCHANGED", "url": cur_url}

    ts_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    channels: dict[str, Any] = {}

    if dry_run:
        channels["ntfy"] = {"ok": True, "detail": "DRY_RUN"}
        channels["desktop"] = {"ok": True, "detail": "DRY_RUN"}
    else:
        ntfy_topic = sec_cfg.get("ntfy_topic", "").strip()
        if ntfy_topic and sec_cfg.get("ntfy_enabled", "1") == "1":
            ok_n, det_n = _send_ntfy_url(ntfy_topic, cur_url, reason, ts_jst)
            channels["ntfy"] = {"ok": ok_n, "detail": det_n}
        else:
            channels["ntfy"] = {"ok": False, "detail": "DISABLED_OR_NO_TOPIC"}

        ok_d, det_d = _send_windows_desktop_notification(cur_url, reason, ts_jst)
        channels["desktop"] = {"ok": ok_d, "detail": det_d}

        # Optional Discord/Slack webhook if user configured it
        wh = sec_cfg.get("webhook_url", "").strip()
        if wh:
            try:
                is_discord = "discord.com/api/webhooks" in wh or "discordapp.com/api/webhooks" in wh
                msg = f"CryptoBot Dashboard URL ({reason}) [{ts_jst}]\n{cur_url}"
                payload = {"content": msg} if is_discord else {"text": msg}
                req = urllib.request.Request(
                    wh,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "CryptoBot-Tunnel/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6):
                    pass
                channels["webhook"] = {"ok": True, "detail": "OK"}
            except Exception as exc:
                channels["webhook"] = {"ok": False, "detail": str(exc)}

    last_file.write_text(cur_url, encoding="utf-8")
    return {
        "notified": True,
        "ts_jst": ts_jst,
        "reason": reason,
        "url": cur_url,
        "prev_url": prev_url,
        "channels": channels,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description="Notify Smartphone & Windows Desktop on new Dashboard Tunnel URL")
    ap.add_argument("--url", type=str, default="", help="Explicit tunnel URL (defaults to logs/remote_tunnel_url.txt)")
    ap.add_argument("--reason", type=str, default="BOOT_OR_RECONNECT", help="Notification reason tag")
    ap.add_argument("--force", action="store_true", help="Send notification even if URL has not changed")
    ap.add_argument("--dry-run", action="store_true", help="Do not send external notifications")
    args = ap.parse_args()

    root = Path(__file__).resolve().parents[3]
    res = notify_tunnel_url_if_changed(root, url=args.url or None, reason=args.reason, force=args.force, dry_run=args.dry_run)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
