"""Unit tests for Dashboard Tunnel URL Notifier."""
from __future__ import annotations

from pathlib import Path

from crypto_bot.reporting.tunnel_notifier import notify_tunnel_url_if_changed


def test_tunnel_notifier_deduplicates_and_detects_url_change(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    url1 = "https://alpha-beta-gamma-one.trycloudflare.com"
    url2 = "https://delta-epsilon-zeta-two.trycloudflare.com"
    (logs / "remote_tunnel_url.txt").write_text(url1, encoding="utf-8")

    r1 = notify_tunnel_url_if_changed(tmp_path, reason="BOOT", dry_run=True)
    assert r1["notified"] is True
    assert r1["url"] == url1

    r2 = notify_tunnel_url_if_changed(tmp_path, reason="WATCHDOG", dry_run=True)
    assert r2["notified"] is False
    assert r2["skipped_reason"] == "UNCHANGED"

    (logs / "remote_tunnel_url.txt").write_text(url2, encoding="utf-8")
    r3 = notify_tunnel_url_if_changed(tmp_path, reason="PC_BOOT_OR_RESTART", dry_run=True)
    assert r3["notified"] is True
    assert r3["url"] == url2
    assert r3["prev_url"] == url1

    url3 = "https://dash.example.com"
    (logs / "remote_tunnel_url.txt").write_text(url3, encoding="utf-8")
    r4 = notify_tunnel_url_if_changed(tmp_path, reason="NAMED_TUNNEL", dry_run=True)
    assert r4["notified"] is True
    assert r4["url"] == url3

    r_bad = notify_tunnel_url_if_changed(tmp_path, url="http://dash.example.com", dry_run=True)
    assert r_bad["notified"] is False
    assert r_bad["skipped_reason"] == "INVALID_OR_EMPTY_URL"
