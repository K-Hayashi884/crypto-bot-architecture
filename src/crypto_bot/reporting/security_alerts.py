"""Security Audit Trail, Anomaly Detection & Multi-Channel Real-Time Alerting for Remote Dashboard.

Defends the externally exposed Cloudflare HTTPS Dashboard + `/chat` bridge by:
  1. Recording every security-relevant event to `logs/security_events.jsonl`
  2. Detecting & alerting on:
       - Repeated login failures / IP lockouts (`AUTH_FAILURE_BURST`, `IP_LOCKED`)
       - Distributed brute-force across IPs (`GLOBAL_BRUTE_FORCE_LOCKOUT` -> auto-locks `/chat`)
       - Unexpected foreign country access via Cloudflare `CF-IPCountry` (`GEO_BLOCKED`)
       - CSRF token forgery attempts (`CSRF_VIOLATION`)
       - Chat 2nd-factor PIN failures / remote prompt executions (`CHAT_PIN_FAILURE`, `CHAT_EXECUTED`)
       - Emergency Kill Switch executions (`EMERGENCY_KILL_SWITCH`)
       - First login from a previously unseen external IP (`NEW_IP_LOGIN`)
  3. Delivering alerts across up to 4 non-blocking channels (with cooldown deduplication):
       - Local JSONL security log + Mobile Dashboard `/security` console
       - Windows native desktop toast / balloon notification (best-effort)
       - Discord / Slack / Generic Webhook (`SECURITY_ALERT_WEBHOOK_URL`)
       - Telegram Bot API (`SECURITY_ALERT_TELEGRAM_TOKEN` + `SECURITY_ALERT_TELEGRAM_CHAT_ID`)
       - Zero-account smartphone push via `ntfy.sh` (`SECURITY_ALERT_NTFY_TOPIC`)
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

_REDACT_PATTERNS = [
    (re.compile(r"0x[0-9a-fA-F]{64,128}"), "[REDACTED_HEX_KEY]"),
    (
        re.compile(
            r"(?i)([A-Z0-9_]*(?:PRIVATE_KEY|API_KEY|API_SECRET|SECRET|PASSWORD|TOKEN|PIN|MNEMONIC|WEBHOOK)[A-Z0-9_]*)\s*=\s*\S+"
        ),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\b[0-9a-fA-F]{64,96}\b"), "[REDACTED_HEX_SECRET]"),
    (re.compile(r"https://discord(?:app)?\.com/api/webhooks/\S+"), "[REDACTED_DISCORD_WEBHOOK]"),
    (re.compile(r"https://hooks\.slack\.com/services/\S+"), "[REDACTED_SLACK_WEBHOOK]"),
    (re.compile(r"Basic\s+[A-Za-z0-9+/=]{12,}"), "Basic [REDACTED]"),
]

_SENSITIVE_ENV_RE = re.compile(
    r"(?i)(PRIVATE_KEY|API_KEY|API_SECRET|SECRET|PASSWORD|TOKEN|PIN|MNEMONIC|WEBHOOK|NTFY_TOPIC)"
)

SENSITIVE_ENV_KEYS = (
    "HYPERLIQUID_TESTNET_PRIVATE_KEY",
    "HYPERLIQUID_PRIVATE_KEY",
    "HYPERLIQUID_MAINNET_API_PRIVATE_KEY",
    "LIGHTER_API_PRIVATE_KEY",
    "LIGHTER_MAINNET_API_PRIVATE_KEY",
    "LIGHTER_SUB_SPRINT_API_PRIVATE_KEY",
    "EXTENDED_API_KEY",
    "EXTENDED_STARK_PRIVATE_KEY",
    "PARADEX_L2_PRIVATE_KEY",
    "ASTER_PRIVATE_KEY",
    "DYDX_PRIVATE_KEY",
    "DASHBOARD_PASSWORD",
    "CHAT_UNLOCK_PIN",
    "SECURITY_ALERT_WEBHOOK_URL",
    "SECURITY_ALERT_TELEGRAM_TOKEN",
    "SECURITY_ALERT_NTFY_TOPIC",
)


def is_sensitive_env_key(key: str) -> bool:
    """Return True if an environment variable name holds a secret/credential."""
    return key in SENSITIVE_ENV_KEYS or bool(_SENSITIVE_ENV_RE.search(key))


def redact_secrets(text: str) -> str:
    """Scrub private keys, passwords, and webhook URLs before rendering transcripts."""
    out = text
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def ensure_security_env_defaults(root_dir: Path) -> dict[str, str]:
    """Ensure `.env` has `CHAT_UNLOCK_PIN`, `ALLOWED_CF_COUNTRIES`, and a private `SECURITY_ALERT_NTFY_TOPIC`."""
    env_path = root_dir / ".env"
    lines: list[str] = env_path.read_text(encoding="utf-8").splitlines() if env_path.exists() else []
    existing: dict[str, str] = {}
    for ln in lines:
        s = ln.strip()
        if "=" in s and not s.startswith("#"):
            k, v = s.split("=", 1)
            existing[k.strip()] = v.strip()

    to_append: list[str] = []

    pin = os.environ.get("CHAT_UNLOCK_PIN", "").strip() or existing.get("CHAT_UNLOCK_PIN", "").strip()
    if not pin:
        # 8-char human-typable high-entropy PIN (no confusing O/0/I/1)
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        pin = "".join(secrets.choice(alphabet) for _ in range(8))
        to_append.append(f"CHAT_UNLOCK_PIN={pin}")
    os.environ["CHAT_UNLOCK_PIN"] = pin

    countries = os.environ.get("ALLOWED_CF_COUNTRIES", "").strip() or existing.get("ALLOWED_CF_COUNTRIES", "").strip()
    if not countries:
        countries = "JP"
        to_append.append(f"ALLOWED_CF_COUNTRIES={countries}")
    os.environ["ALLOWED_CF_COUNTRIES"] = countries

    ntfy_topic = os.environ.get("SECURITY_ALERT_NTFY_TOPIC", "").strip() or existing.get("SECURITY_ALERT_NTFY_TOPIC", "").strip()
    if not ntfy_topic:
        ntfy_topic = f"cbot-sec-{secrets.token_hex(12)}"
        to_append.append(f"SECURITY_ALERT_NTFY_TOPIC={ntfy_topic}")
    os.environ["SECURITY_ALERT_NTFY_TOPIC"] = ntfy_topic

    ntfy_enabled = os.environ.get("SECURITY_ALERT_NTFY_ENABLED", "").strip() or existing.get("SECURITY_ALERT_NTFY_ENABLED", "").strip()
    if not ntfy_enabled:
        ntfy_enabled = "1"
        to_append.append("SECURITY_ALERT_NTFY_ENABLED=1")
    os.environ["SECURITY_ALERT_NTFY_ENABLED"] = ntfy_enabled

    if to_append:
        with env_path.open("a", encoding="utf-8") as fh:
            fh.write("\n# Remote Dashboard Security & Alert Settings\n")
            for ln in to_append:
                fh.write(ln + "\n")

    return {
        "chat_pin": pin,
        "allowed_cf_countries": countries,
        "ntfy_topic": ntfy_topic,
        "ntfy_enabled": ntfy_enabled,
        "webhook_url": os.environ.get("SECURITY_ALERT_WEBHOOK_URL", "").strip() or existing.get("SECURITY_ALERT_WEBHOOK_URL", "").strip(),
        "tg_token": os.environ.get("SECURITY_ALERT_TELEGRAM_TOKEN", "").strip() or existing.get("SECURITY_ALERT_TELEGRAM_TOKEN", "").strip(),
        "tg_chat_id": os.environ.get("SECURITY_ALERT_TELEGRAM_CHAT_ID", "").strip() or existing.get("SECURITY_ALERT_TELEGRAM_CHAT_ID", "").strip(),
    }


class SecurityAlertManager:
    """Thread-safe security event recorder, rate-limited push alerter, and known-IP tracker."""

    def __init__(self, root_dir: Path, config: dict[str, str] | None = None, allow_external_push: bool = True) -> None:
        self.root_dir = root_dir
        self.config = config if config is not None else ensure_security_env_defaults(root_dir)
        self.allow_external_push = allow_external_push
        self.log_path = root_dir / "logs" / "security_events.jsonl"
        self.known_ips_path = root_dir / "data" / "security_known_ips.json"
        self._lock = threading.Lock()
        self._last_alert_ts: dict[str, float] = {}
        self._known_ips: set[str] = self._load_known_ips()

    def _load_known_ips(self) -> set[str]:
        if not self.known_ips_path.exists():
            return set()
        try:
            data = json.loads(self.known_ips_path.read_text(encoding="utf-8"))
            return set(str(x) for x in data.get("ips", []))
        except Exception:
            return set()

    def _save_known_ips(self) -> None:
        try:
            self.known_ips_path.parent.mkdir(parents=True, exist_ok=True)
            self.known_ips_path.write_text(
                json.dumps({"ips": sorted(self._known_ips)}, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def check_new_ip_login(self, ip: str, country: str, path: str, user_agent: str) -> bool:
        if ip in ("127.0.0.1", "::1") or ip.startswith("192.168.") or ip.startswith("10."):
            return False
        with self._lock:
            if ip in self._known_ips:
                return False
            self._known_ips.add(ip)
            self._save_known_ips()
        self.emit(
            event_type="NEW_IP_LOGIN",
            severity="WARN",
            ip=ip,
            country=country,
            path=path,
            detail=f"初回確認IPからの認証成功 (UA: {user_agent[:80]})",
        )
        return True

    def emit(
        self,
        event_type: str,
        severity: str,
        ip: str,
        country: str = "-",
        path: str = "",
        detail: str = "",
        cooldown_sec: float = 30.0,
    ) -> dict[str, Any]:
        now = time.time()
        now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
        ev = {
            "ts_jst": now_jst,
            "ts_unix": round(now, 2),
            "event_type": event_type,
            "severity": severity,
            "ip": ip,
            "country": country or "-",
            "path": path,
            "detail": redact_secrets(detail)[:500],
        }
        try:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.warning("Failed writing security event log: %s", exc)

        logger.warning("[SEC:%s] %s ip=%s country=%s path=%s | %s", severity, event_type, ip, country, path, ev["detail"])

        dedup_key = f"{event_type}:{ip}"
        should_push = False
        with self._lock:
            prev = self._last_alert_ts.get(dedup_key, 0.0)
            if (now - prev) >= cooldown_sec or severity == "CRITICAL":
                self._last_alert_ts[dedup_key] = now
                should_push = True

        if should_push and self.allow_external_push:
            threading.Thread(target=self._dispatch_all_channels, args=(ev,), daemon=True).start()
        return ev

    def _dispatch_all_channels(self, ev: dict[str, Any]) -> None:
        title = f"[CryptoBot Security:{ev['severity']}] {ev['event_type']}"
        body = (
            f"時刻: {ev['ts_jst']}\n"
            f"種別: {ev['event_type']} ({ev['severity']})\n"
            f"送信元IP: {ev['ip']} (国: {ev['country']})\n"
            f"経路: {ev['path']}\n"
            f"詳細: {ev['detail']}"
        )

        # 1) ntfy.sh zero-account mobile push (if enabled & topic configured)
        ntfy_topic = self.config.get("ntfy_topic", "").strip()
        if ntfy_topic and self.config.get("ntfy_enabled", "1") == "1":
            prio = "urgent" if ev["severity"] == "CRITICAL" else "high" if ev["severity"] == "HIGH" else "default"
            try:
                req = urllib.request.Request(
                    f"https://ntfy.sh/{ntfy_topic}",
                    data=body.encode("utf-8"),
                    headers={
                        "Title": title,
                        "Priority": prio,
                        "Content-Type": "text/plain; charset=utf-8",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6):
                    pass
            except Exception as exc:
                logger.debug("ntfy push failed: %s", exc)

        # 2) Discord / Slack / Generic Webhook
        wh = self.config.get("webhook_url", "").strip()
        if wh:
            try:
                is_discord = "discord.com/api/webhooks" in wh or "discordapp.com/api/webhooks" in wh
                payload = {"content": f"**{title}**\n{body}"} if is_discord else {"text": f"*{title}*\n{body}"}
                req = urllib.request.Request(
                    wh,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json", "User-Agent": "CryptoBot-Security/1.0"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6):
                    pass
            except Exception as exc:
                logger.debug("Webhook push failed: %s", exc)

        # 3) Telegram Bot API
        tg_tok = self.config.get("tg_token", "").strip()
        tg_cid = self.config.get("tg_chat_id", "").strip()
        if tg_tok and tg_cid:
            try:
                url = f"https://api.telegram.org/bot{tg_tok}/sendMessage"
                payload = {"chat_id": tg_cid, "text": f"{title}\n\n{body}"}
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=6):
                    pass
            except Exception as exc:
                logger.debug("Telegram push failed: %s", exc)

        # 4) Windows Desktop Balloon Notification (pass text via env vars — zero PowerShell quote injection!)
        if os.name == "nt" and ev["severity"] in ("HIGH", "CRITICAL"):
            try:
                safe_t = re.sub(r"[\r\n\x00-\x1f]", " ", title)[:80]
                safe_b = re.sub(r"[\r\n\x00-\x1f]", " ", f"{ev['ip']} ({ev['country']}) {ev['detail']}")[:180]
                ps = (
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "$n = New-Object System.Windows.Forms.NotifyIcon; "
                    "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
                    "$n.Visible = $true; "
                    "$n.ShowBalloonTip(7000, $env:CB_ALERT_TITLE, $env:CB_ALERT_BODY, [System.Windows.Forms.ToolTipIcon]::Warning); "
                    "Start-Sleep -Seconds 2; $n.Dispose()"
                )
                child_env = {k: v for k, v in os.environ.items() if not is_sensitive_env_key(k)}
                child_env["CB_ALERT_TITLE"] = safe_t
                child_env["CB_ALERT_BODY"] = safe_b
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 0  # SW_HIDE
                subprocess.Popen(
                    ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    env=child_env,
                    startupinfo=si,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                )
            except Exception:
                pass

    def recent_events(self, limit: int = 40) -> list[dict[str, Any]]:
        if not self.log_path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            for line in self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
                if line.strip():
                    rows.append(json.loads(line))
        except Exception:
            return []
        rows.reverse()
        return rows

    def channel_status_summary(self) -> dict[str, Any]:
        return {
            "jsonl_log": str(self.log_path),
            "ntfy_enabled": bool(self.config.get("ntfy_topic") and self.config.get("ntfy_enabled", "1") == "1"),
            "ntfy_topic": self.config.get("ntfy_topic", ""),
            "webhook_configured": bool(self.config.get("webhook_url")),
            "telegram_configured": bool(self.config.get("tg_token") and self.config.get("tg_chat_id")),
            "allowed_cf_countries": self.config.get("allowed_cf_countries", "JP"),
        }


def check_bot_heartbeats(
    root_dir: Path,
    alert_mgr: SecurityAlertManager | None = None,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Dead-Man's-Switch watchdog: detect stale bot audit logs and emit HIGH alert (Fix H-2)."""
    now = now_ts if now_ts is not None else time.time()
    specs = [
        # Live Mainnet production bots (highest priority)
        ("Lighter_Mainnet_1H", root_dir / "data" / "lighter_mainnet_audit.jsonl", 2.5 * 3600.0),
        ("Lighter_Mainnet_4H", root_dir / "data" / "lighter_mainnet_4h_audit.jsonl", 5.0 * 3600.0),
        ("Mainnet_Sleeve_Neutral_4H", root_dir / "data" / "mainnet_sleeve_neutral_audit.jsonl", 5.0 * 3600.0),
        ("Lighter_Mainnet_Wick_1H", root_dir / "data" / "lighter_mainnet_wick_audit.jsonl", 2.5 * 3600.0),
        ("Lighter_Sub_Sprint_1H", root_dir / "data" / "lighter_sub_sprint_audit.jsonl", 2.5 * 3600.0),
        ("TriDex_Arb_Live", root_dir / "data" / "tri_dex_arb_live_state.json", 0.5 * 3600.0),
        # Testnet / Paper monitors (Lighter Testnet 1H disabled 2026-11-29 after upstream testnet reset)
        ("HL_4H_Bot", root_dir / "data" / "hl_testnet_audit.jsonl", 5.0 * 3600.0),
        ("HL_WickCatcher_1H", root_dir / "data" / "hl_wick_catcher_audit.jsonl", 2.5 * 3600.0),
        ("Paper_Sleeve_Neutral_4H", root_dir / "data" / "paper_sleeve_neutral_audit.jsonl", 5.0 * 3600.0),
    ]
    stale: list[dict[str, Any]] = []
    for name, path, max_age_s in specs:
        if not path.exists():
            continue
        age_s = max(0.0, now - path.stat().st_mtime)
        if age_s > max_age_s:
            age_h = round(age_s / 3600.0, 2)
            stale.append({"bot": name, "age_hours": age_h, "max_hours": round(max_age_s / 3600.0, 1)})
            if alert_mgr is not None:
                alert_mgr.emit(
                    event_type=f"BOT_HEARTBEAT_STALE_{name}",
                    severity="HIGH",
                    ip="local-watchdog",
                    country="JP",
                    path=f"/ops/{name}",
                    detail=f"{name} の最終更新から {age_h:.1f} 時間経過（閾値 {max_age_s/3600.0:.1f}h）。PC停止・タスク失敗を確認してください。",
                    cooldown_sec=3600.0,
                )
    return stale


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Emit operational or security alert via SecurityAlertManager")
    ap.add_argument("--event", required=True)
    ap.add_argument("--severity", default="HIGH", choices=("LOW", "INFO", "MEDIUM", "WARN", "HIGH", "CRITICAL"))
    ap.add_argument("--source", default="scheduler")
    ap.add_argument("--detail", required=True)
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parents[3]
    mgr = SecurityAlertManager(repo_root, allow_external_push=True)
    mgr.emit(
        event_type=args.event,
        severity=args.severity,
        ip="local-scheduler",
        country="JP",
        path=f"/ops/{args.source}",
        detail=args.detail,
        cooldown_sec=0.0,
    )
    # Allow background HTTP push thread to complete before CLI exits
    time.sleep(2.5)
