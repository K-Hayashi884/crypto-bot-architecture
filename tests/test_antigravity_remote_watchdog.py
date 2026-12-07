"""Unit tests for scripts/ensure_antigravity_remote_daemon.ps1."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "ensure_antigravity_remote_daemon.ps1"


def test_watchdog_script_exists_and_follows_safety_policies() -> None:
    assert SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}"
    text = SCRIPT_PATH.read_text(encoding="utf-8")

    # Named mutex to prevent overlapping Logon + 5-min trigger races
    assert "Global\\CryptoBot_Antigravity_Remote_Watchdog" in text
    # Zero-popup hidden execution policy
    assert "-WindowStyle Hidden" in text
    # Handles unauthenticated CLI state cleanly without spamming logs
    assert "not signed in" in text
    assert "AUTH_REQUIRED" in text
    assert "AuthWarnCooldownMinutes" in text
    # PowerShell 5.1 compatibility (no '&&' chaining operator)
    assert " && " not in text
    # Strict isolation from trading mainnet flags and secrets
    assert "--mainnet" not in text
    assert "ALLOW_" not in text
    assert ".env" not in text


@pytest.mark.skipif(os.name != "nt", reason="PowerShell AST parser check runs on Windows")
def test_watchdog_script_powershell_ast_parses_cleanly() -> None:
    ps_cmd = (
        "$tokens = $null; $errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{SCRIPT_PATH}', [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }; "
        "Write-Output 'PARSE_OK'"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"PowerShell syntax error: {proc.stderr}\n{proc.stdout}"
    assert "PARSE_OK" in proc.stdout
