"""Unit tests for GCP Tokyo Failover VM Manager, Remote GLM Console Server, and `/glm-lab` GCP Panel."""
from __future__ import annotations

import base64
import json
import tarfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from crypto_bot.colab_glm.gcp_remote_manager import (
    build_safe_project_bundle,
    load_gcp_config,
    update_gcp_config,
)
from crypto_bot.colab_glm.remote_console_server import (
    RemoteConsoleState,
    is_protected_write_relpath,
    make_handler,
    resolve_safe_path,
    tool_list_files,
    tool_read_file,
    tool_search_text,
    tool_write_file_safe,
    validate_safe_command,
)
from crypto_bot.reporting.colab_glm_dashboard import render_colab_glm_dashboard_html


def test_gcp_config_roundtrip(tmp_path: Path) -> None:
    cfg0 = load_gcp_config(tmp_path)
    assert cfg0["account"] == ""
    assert cfg0["project_id"] == ""
    assert cfg0["instance_name"] == "crypto-bot-remote-glm"
    assert cfg0["zone"] == "asia-northeast1-b"
    assert cfg0["weekday_schedule_enabled"] is True
    assert cfg0["failover_on_shutdown"] is True

    updated = update_gcp_config(
        tmp_path,
        {
            "failover_on_shutdown": False,
            "remote_tunnel_url": "https://demo-gcp.trycloudflare.com",
            "unknown_key_ignored": "nope",
        },
    )
    assert updated["failover_on_shutdown"] is False
    assert updated["remote_tunnel_url"] == "https://demo-gcp.trycloudflare.com"
    assert "unknown_key_ignored" not in updated

    reloaded = load_gcp_config(tmp_path)
    assert reloaded["failover_on_shutdown"] is False
    assert reloaded["remote_tunnel_url"] == "https://demo-gcp.trycloudflare.com"


def test_safe_project_bundle_excludes_secrets(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("# rules", encoding="utf-8")
    (tmp_path / ".env").write_text("LIGHTER_MAINNET_API_PRIVATE_KEY=0xdeadbeef", encoding="utf-8")
    (tmp_path / "src" / "crypto_bot").mkdir(parents=True)
    (tmp_path / "src" / "crypto_bot" / "demo.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "docs" / "wiki").mkdir(parents=True)
    (tmp_path / "docs" / "wiki" / "README.md").write_text("# wiki", encoding="utf-8")
    (tmp_path / "data").mkdir(parents=True)
    (tmp_path / "data" / "colab_glm_config.json").write_text('{"ok": true}', encoding="utf-8")
    (tmp_path / "data" / "my_secret_token.json").write_text('{"token": "leak"}', encoding="utf-8")
    (tmp_path / "data" / "ventures_samples").mkdir(parents=True)
    (tmp_path / "data" / "ventures_samples" / "big.mp4").write_bytes(b"video")

    out_tar = tmp_path / "bundle.tar.gz"
    stats = build_safe_project_bundle(tmp_path, out_tar, include_desktop_chats=False)
    assert stats["file_count"] == 4

    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
    assert "AGENTS.md" in names
    assert "src/crypto_bot/demo.py" in names
    assert "docs/wiki/README.md" in names
    assert "data/colab_glm_config.json" in names
    assert ".env" not in names
    assert "data/my_secret_token.json" not in names
    assert not any("ventures_samples" in n for n in names)


def test_desktop_chat_export_redacts_secrets_and_bundles(tmp_path: Path) -> None:
    brain = tmp_path / "brain"
    conv = brain / "abc-123" / ".system_generated" / "logs"
    conv.mkdir(parents=True)
    tr = conv / "transcript.jsonl"
    tr.write_text(
        "\n".join(
            [
                json.dumps({"type": "USER_INPUT", "source": "USER_EXPLICIT", "created_at": "2026-11-30T10:00:00Z", "content": "テスト質問 API_KEY=mysecret123"}),
                json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-11-30T10:00:05Z", "content": "回答 0x" + "a" * 64}),
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "AGENTS.md").write_text("# rules", encoding="utf-8")
    out_tar = tmp_path / "with_chats.tar.gz"
    stats = build_safe_project_bundle(tmp_path, out_tar, include_desktop_chats=True, brain_dir=brain)
    assert stats["synced_chats"] == 1
    with tarfile.open(out_tar, "r:gz") as tf:
        names = set(tf.getnames())
        assert "data/synced_chats/index.json" in names
        assert "data/synced_chats/abc-123.md" in names
        md_txt = tf.extractfile("data/synced_chats/abc-123.md").read().decode("utf-8")
    assert "mysecret123" not in md_txt
    assert ("a" * 64) not in md_txt
    assert "[REDACTED]" in md_txt
    assert "[REDACTED_HEX_KEY]" in md_txt


def test_remote_console_path_and_command_guardrails(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text("alpha\nbeta\nAPI_KEY=supersecret\n", encoding="utf-8")
    (tmp_path / ".env.remote").write_text("DASHBOARD_PASSWORD=secret", encoding="utf-8")

    # Secret and traversal blocking
    with pytest.raises(PermissionError):
        resolve_safe_path(tmp_path, ".env.remote")
    with pytest.raises(PermissionError):
        resolve_safe_path(tmp_path, "../outside.txt")

    # Read file redacts inline secrets
    rd = tool_read_file(tmp_path, "docs/notes.md", 1, 10)
    assert rd["ok"] is True
    assert "supersecret" not in rd["content"]
    assert "[REDACTED]" in rd["content"]

    # Protected trading paths cannot be written
    assert is_protected_write_relpath("src/crypto_bot/execution/lighter_pool.py") is True
    assert is_protected_write_relpath("src/crypto_bot/portfolio/allocator.py") is True
    assert is_protected_write_relpath("data/lighter_mainnet_capital_ledger.json") is True
    assert is_protected_write_relpath("scripts/run_lighter_mainnet_4h.ps1") is True
    assert is_protected_write_relpath("docs/wiki/05-decisions-and-changelog.md") is False

    wr_blocked = tool_write_file_safe(tmp_path, "src/crypto_bot/execution/evil.py", "pass")
    assert wr_blocked["ok"] is False
    wr_ok = tool_write_file_safe(tmp_path, "docs/new_note.md", "hello")
    assert wr_ok["ok"] is True

    # Search and list skip secret files
    lf = tool_list_files(tmp_path, ".")
    assert lf["ok"] is True
    assert not any(".env" in f for f in lf["files"])
    sr = tool_search_text(tmp_path, "beta", ".")
    assert sr["ok"] is True and len(sr["matches"]) == 1

    # Command allowlist & safety checks
    assert validate_safe_command("pytest tests/test_colab_glm.py -q")[0] is True
    assert validate_safe_command("git status")[0] is True
    assert validate_safe_command("colab usage")[0] is True
    assert validate_safe_command("python3 script.py --mainnet")[0] is False
    assert validate_safe_command("python3 script.py --live")[0] is False
    assert validate_safe_command("ALLOW_LIVE=1 python3 script.py")[0] is False
    assert validate_safe_command("git push origin master")[0] is False
    assert validate_safe_command("ls; rm -rf /")[0] is False
    assert validate_safe_command("colab start")[0] is False


def test_remote_console_http_auth_and_healthz(tmp_path: Path) -> None:
    (tmp_path / ".env.remote").write_text(
        "DASHBOARD_USERNAME=admin\nDASHBOARD_PASSWORD=testpass123\nCHAT_UNLOCK_PIN=9999\nALLOWED_CF_COUNTRIES=JP\n",
        encoding="utf-8",
    )
    state = RemoteConsoleState(tmp_path, query_colab=False)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # 1. /healthz works without auth
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            body = json.loads(r.read().decode("utf-8"))
            assert r.status == 200 and body["ok"] is True

        # 2. / requires Basic Auth
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5)
        assert exc_info.value.code == 401

        # 3. Valid Basic Auth returns 200 HTML
        token = base64.b64encode(b"admin:testpass123").decode("ascii")
        req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Authorization": f"Basic {token}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            html_txt = r.read().decode("utf-8")
            assert r.status == 200
            assert "CryptoBot GCP 緊急リモート GLM 操作コンソール" in html_txt
            assert "/api/colab/start" in html_txt
            assert "/api/glm/chat" in html_txt
    finally:
        srv.shutdown()
        srv.server_close()


def test_glm_lab_dashboard_renders_gcp_panel(tmp_path: Path) -> None:
    update_gcp_config(
        tmp_path,
        {
            "remote_tunnel_url": "https://gcp-test.trycloudflare.com",
            "weekday_schedule_enabled": True,
            "failover_on_shutdown": True,
        },
    )
    html_bytes = render_colab_glm_dashboard_html(
        tmp_path,
        nav_html="<nav></nav>",
        csrf_token="tok123",
        query_colab=False,
    )
    html_str = html_bytes.decode("utf-8")
    assert "GCP 緊急リモート GLM サーバー" in html_str
    assert "/api/glm-lab/gcp_vm/start" in html_str
    assert "/api/glm-lab/gcp_vm/stop" in html_str
    assert "/api/glm-lab/gcp_vm/schedule" in html_str
    assert "/api/glm-lab/gcp_vm/failover" in html_str
    assert "/api/glm-lab/gcp_vm/sync" in html_str
    assert "https://gcp-test.trycloudflare.com" in html_str
