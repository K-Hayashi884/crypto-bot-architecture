"""Unit tests for scripts/optimize_windows_network_and_services.ps1."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "optimize_windows_network_and_services.ps1"


def test_optimizer_script_safety_and_revert_support() -> None:
    assert SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}"
    # UTF-8 BOM is required so Windows PowerShell 5.1 parses Japanese NIC property labels cleanly
    assert SCRIPT_PATH.read_bytes().startswith(b"\xef\xbb\xbf")
    text = SCRIPT_PATH.read_text(encoding="utf-8-sig")

    # Requires explicit admin check and supports reversible -Revert mode
    assert "Test-IsAdmin" in text
    assert "[switch]$Revert" in text
    assert "-StartPort 10000 -NumPorts 55536" in text
    assert "-StartPort 49152 -NumPorts 16384" in text
    assert "$LASTEXITCODE -ne 0" in text
    assert "delayed-auto" in text
    assert "TcpTimedWaitDelay" in text
    assert "1.1.1.1" in text
    assert "8.8.8.8" in text
    # Avoid sudden link drop by using -NoRestart for NIC advanced properties
    assert "-NoRestart" in text
    # PowerShell 5.1 compatibility & strict isolation from trading/secrets
    assert " && " not in text
    assert "--mainnet" not in text
    assert "ALLOW_" not in text
    assert ".env" not in text
    # Executable code (excluding comment lines) must never reference CryptoBot or Antigravity
    code_only = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
    assert "CryptoBot" not in code_only
    assert "Antigravity" not in code_only


@pytest.mark.skipif(os.name != "nt", reason="PowerShell AST parser check runs on Windows")
def test_optimizer_script_powershell_ast_parses_cleanly() -> None:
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
