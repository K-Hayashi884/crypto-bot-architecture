"""Standalone Hardened Remote GLM-5.3-Flash & Project Control Console for GCP Failover VM.

Runs on the Tokyo GCP `e2-small` failover VM (`127.0.0.1:8790`, exposed exclusively through
`cloudflared tunnel --protocol http2`) so the user can:
  1. Access project resources (`docs/wiki/`, `src/`, `data/*.json` state files, logs) even when
     the home Windows desktop is powered off or unreachable.
  2. Remotely start/stop Google Colab G4 (`GLM-5.3-Flash`) on demand with CU safety guardrails.
  3. Chat and operate on the project through GLM-5.3-Flash with built-in safe tool calling
     (`list_files`, `read_file`, `search_text`, `run_safe_cmd`, `write_file_safe`).
  4. Receive an automatic tap-to-open smartphone notification (`ntfy.sh`) whenever the VM boots
     or its Cloudflare HTTPS Quick Tunnel URL changes.

Security:
  - Basic Auth (`DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD` from `.env.remote`)
  - Brute-force IP lockout (5 failures -> 15 min)
  - Cloudflare `CF-IPCountry` geo-fence (`ALLOWED_CF_COUNTRIES`, default `JP`)
  - CSRF token verification on all POST endpoints
  - 2nd-factor PIN (`CHAT_UNLOCK_PIN`) for Colab launch, GLM chat, and command execution
  - Secret redaction and strict write-protection for live trading/ledger/env paths
"""
from __future__ import annotations

import argparse
import base64
import fnmatch
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

import requests

JST = timezone(timedelta(hours=9))
_URL_RE = re.compile(r"https://[a-zA-Z0-9\-]+\.trycloudflare\.com")

_REDACT_PATTERNS = [
    (re.compile(r"0x[0-9a-fA-F]{64,128}"), "[REDACTED_HEX]"),
    (
        re.compile(
            r"(?i)([A-Z0-9_]*(?:PRIVATE_KEY|API_KEY|API_SECRET|SECRET|PASSWORD|TOKEN|PIN|MNEMONIC|WEBHOOK)[A-Z0-9_]*)\s*=\s*\S+"
        ),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"Basic\s+[A-Za-z0-9+/=]{12,}"), "Basic [REDACTED]"),
]

_SECRET_PATH_TOKENS = (
    ".env",
    "secret",
    "private",
    "token",
    "credential",
    "password",
    "id_ed25519",
    "id_rsa",
    ".pem",
    ".key",
    "keyring",
)

_PROTECTED_WRITE_PREFIXES = (
    "src/crypto_bot/execution/",
    "src/crypto_bot/portfolio/",
)

_BLOCKED_CMD_PATTERNS = (
    re.compile(r"(?i)--mainnet\b"),
    re.compile(r"(?i)--live\b"),
    re.compile(r"(?i)\bALLOW_[A-Z0-9_]+\s*="),
    re.compile(r"(?i)\brm\s+-rf\b"),
    re.compile(r"(?i)\bsudo\b"),
    re.compile(r"(?i)\.env"),
    re.compile(r"(?i)/etc/shadow"),
    re.compile(r"(?i)python_keyring"),
    re.compile(r"(?i)id_ed25519"),
    re.compile(r"(?i)git\s+push\b"),
)

_ALLOWED_CMD_HEADS = {
    "pytest",
    "python3",
    "python",
    "git",
    "ls",
    "find",
    "wc",
    "head",
    "tail",
    "rg",
    "grep",
    "colab",
    "df",
    "free",
    "uptime",
}

_SYSTEM_PROMPT = """あなたは crypto-bot プロジェクト専用の GCP 緊急リモート操作エージェント（GLM-5.3-Flash）です。
厳守ルール:
1. 日本語で簡潔に回答し、絵文字は一切使わないこと。
2. 金融・統計・システム専門用語には短い平易な日本語の括弧書き説明を添えること。
3. プロジェクトの情報が必要なときは推測せず、必ずツール（list_files / read_file / search_text / run_safe_cmd）で実ファイルを確認すること。最初に docs/wiki/README.md を読むのを推奨。
4. 本番資金保護領域（src/crypto_bot/execution/, src/crypto_bot/portfolio/, data/*capital_ledger*, scripts/*.ps1, .env*）は絶対に書き換えないこと。
5. 計測していない数値は推測せず「未計測」と明記し、指摘には相対パスと行番号を添えること。
"""

_GLM_TOOLS_SPEC: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files inside the project directory (/opt/crypto-bot).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative directory path (default '.')"},
                    "pattern": {"type": "string", "description": "Optional glob pattern (e.g. '*.md', '*.py')"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a line range from a non-secret file inside the project.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path from project root"},
                    "start_line": {"type": "integer", "description": "1-based start line (default 1)"},
                    "end_line": {"type": "integer", "description": "1-based end line inclusive (default 160)"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_text",
            "description": "Search text across project files (case-insensitive substring).",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search text"},
                    "path": {"type": "string", "description": "Optional relative subdirectory (default '.')"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_safe_cmd",
            "description": "Run a safe read-only/test command inside the project root (pytest, python3, git status/diff/log, colab status/usage/sessions).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file_safe",
            "description": "Write or update a file outside protected trading/env paths.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path from project root"},
                    "content": {"type": "string", "description": "Full UTF-8 text content"},
                },
                "required": ["path", "content"],
            },
        },
    },
]


def _now_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def redact_text(text: str) -> str:
    out = str(text or "")
    for pat, repl in _REDACT_PATTERNS:
        out = pat.sub(repl, out)
    return out


def load_remote_env(root_dir: Path) -> dict[str, str]:
    """Load non-trading remote console auth/ntfy env vars from `.env.remote` (or `.env` fallback)."""
    env_map: dict[str, str] = {}
    for fname in (".env.remote", ".env"):
        p = root_dir / fname
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k not in env_map:
                env_map[k] = v
    for k in (
        "DASHBOARD_USERNAME",
        "DASHBOARD_PASSWORD",
        "CHAT_UNLOCK_PIN",
        "ALLOWED_CF_COUNTRIES",
        "SECURITY_ALERT_NTFY_TOPIC",
        "SECURITY_ALERT_NTFY_ENABLED",
        "COLAB_BIN",
        "COLAB_SSH_KEY",
    ):
        if os.environ.get(k):
            env_map[k] = os.environ[k]
    return env_map


def is_secret_relpath(rel_path: str) -> bool:
    low = str(rel_path or "").replace("\\", "/").lower()
    return any(tok in low for tok in _SECRET_PATH_TOKENS)


def is_protected_write_relpath(rel_path: str) -> bool:
    norm = str(rel_path or "").replace("\\", "/").lstrip("./")
    low = norm.lower()
    if is_secret_relpath(norm):
        return True
    if any(low.startswith(pref) for pref in _PROTECTED_WRITE_PREFIXES):
        return True
    if "capital_ledger" in low:
        return True
    if low.startswith("scripts/") and low.endswith(".ps1"):
        return True
    return False


def resolve_safe_path(root_dir: Path, rel_path: str) -> Path:
    """Resolve `rel_path` strictly inside `root_dir`, rejecting traversal and secret files."""
    if not rel_path or str(rel_path).strip() in (".", "./"):
        return root_dir.resolve()
    clean = str(rel_path).replace("\\", "/").lstrip("/")
    if is_secret_relpath(clean):
        raise PermissionError(f"Secret path access denied: {clean}")
    root_res = root_dir.resolve()
    target = (root_res / clean).resolve()
    try:
        target.relative_to(root_res)
    except ValueError as exc:
        raise PermissionError(f"Path traversal denied: {rel_path}") from exc
    return target


def tool_list_files(root_dir: Path, rel_path: str = ".", pattern: str = "", limit: int = 120) -> dict[str, Any]:
    target = resolve_safe_path(root_dir, rel_path or ".")
    if not target.exists():
        return {"ok": False, "error": f"Path not found: {rel_path}"}
    root_res = root_dir.resolve()
    items: list[str] = []
    if target.is_file():
        items.append(target.relative_to(root_res).as_posix())
    else:
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(
                d for d in dirnames if d not in ("__pycache__", ".git", ".venv", ".pytest_cache") and not d.startswith(".")
            )
            for fn in sorted(filenames):
                fp = Path(dirpath) / fn
                rel = fp.relative_to(root_res).as_posix()
                if is_secret_relpath(rel):
                    continue
                if pattern and not (fnmatch.fnmatch(fn, pattern) or fnmatch.fnmatch(rel, pattern)):
                    continue
                items.append(rel)
                if len(items) >= limit:
                    return {"ok": True, "files": items, "truncated": True}
    return {"ok": True, "files": items, "truncated": False}


def tool_read_file(root_dir: Path, rel_path: str, start_line: int = 1, end_line: int = 160) -> dict[str, Any]:
    target = resolve_safe_path(root_dir, rel_path)
    if not target.is_file():
        return {"ok": False, "error": f"File not found: {rel_path}"}
    s_ln = max(1, int(start_line or 1))
    e_ln = max(s_ln, min(s_ln + 250, int(end_line or (s_ln + 159))))
    lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    total = len(lines)
    chunk = [f"{idx}: {redact_text(lines[idx - 1])}" for idx in range(s_ln, min(e_ln, total) + 1)]
    return {
        "ok": True,
        "path": target.relative_to(root_dir.resolve()).as_posix(),
        "total_lines": total,
        "start_line": s_ln,
        "end_line": min(e_ln, total),
        "content": "\n".join(chunk)[:24000],
    }


def tool_search_text(root_dir: Path, query: str, rel_path: str = ".", limit: int = 60) -> dict[str, Any]:
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "error": "Empty query"}
    target = resolve_safe_path(root_dir, rel_path or ".")
    root_res = root_dir.resolve()
    ql = q.lower()
    matches: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(
            d for d in dirnames if d not in ("__pycache__", ".git", ".venv", ".pytest_cache") and not d.startswith(".")
        )
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            rel = fp.relative_to(root_res).as_posix()
            if is_secret_relpath(rel):
                continue
            if fp.suffix.lower() not in (".py", ".md", ".json", ".jsonl", ".sh", ".txt", ".toml", ".yaml", ".yml"):
                continue
            try:
                if fp.stat().st_size > 2_000_000:
                    continue
                for idx, line in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if ql in line.lower():
                        matches.append({"path": rel, "line": idx, "text": redact_text(line.strip())[:200]})
                        if len(matches) >= limit:
                            return {"ok": True, "matches": matches, "truncated": True}
            except OSError:
                continue
    return {"ok": True, "matches": matches, "truncated": False}


def tool_write_file_safe(root_dir: Path, rel_path: str, content: str) -> dict[str, Any]:
    if is_protected_write_relpath(rel_path):
        return {
            "ok": False,
            "error": f"Write denied for protected path: {rel_path}",
        }
    target = resolve_safe_path(root_dir, rel_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8")
    return {
        "ok": True,
        "path": target.relative_to(root_dir.resolve()).as_posix(),
        "bytes_written": len(str(content).encode("utf-8")),
    }


def validate_safe_command(command: str) -> tuple[bool, str]:
    cmd = str(command or "").strip()
    if not cmd:
        return False, "Empty command"
    if any(ch in cmd for ch in (";", "&&", "||", "`", "$(", ">", "<", "\n", "\r")):
        return False, "Shell metacharacters (;, &&, ||, redirections, subshells) are blocked"
    for pat in _BLOCKED_CMD_PATTERNS:
        if pat.search(cmd):
            return False, f"Blocked by security rule: {pat.pattern}"
    parts = cmd.split()
    head = Path(parts[0]).name.lower()
    if head not in _ALLOWED_CMD_HEADS:
        return False, f"Command '{head}' is not in safe allowlist: {sorted(_ALLOWED_CMD_HEADS)}"
    if head == "git" and len(parts) >= 2 and parts[1].lower() not in ("status", "diff", "log", "branch", "show"):
        return False, f"git subcommand '{parts[1]}' is not allowed"
    if head == "colab" and len(parts) >= 2 and parts[1].lower() not in ("status", "sessions", "usage", "version"):
        return False, f"colab subcommand '{parts[1]}' is not allowed via shell; use the Start/Stop buttons"
    return True, "OK"


def tool_run_safe_cmd(root_dir: Path, command: str, timeout: int = 30) -> dict[str, Any]:
    ok_v, reason = validate_safe_command(command)
    if not ok_v:
        return {"ok": False, "error": reason}
    import shlex

    try:
        argv = shlex.split(command)
    except ValueError as exc:
        return {"ok": False, "error": f"Command parse error: {exc}"}
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root_dir / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    try:
        proc = subprocess.run(
            argv,
            cwd=str(root_dir),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": redact_text(proc.stdout or "")[-8000:],
            "stderr": redact_text(proc.stderr or "")[-4000:],
        }
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"Command timed out after {timeout}s"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _dispatch_tool(root_dir: Path, name: str, args: dict[str, Any]) -> dict[str, Any]:
    try:
        if name == "list_files":
            return tool_list_files(root_dir, str(args.get("path") or "."), str(args.get("pattern") or ""))
        if name == "read_file":
            return tool_read_file(
                root_dir,
                str(args.get("path") or ""),
                int(args.get("start_line") or 1),
                int(args.get("end_line") or 160),
            )
        if name == "search_text":
            return tool_search_text(root_dir, str(args.get("query") or ""), str(args.get("path") or "."))
        if name == "run_safe_cmd":
            return tool_run_safe_cmd(root_dir, str(args.get("command") or ""))
        if name == "write_file_safe":
            return tool_write_file_safe(root_dir, str(args.get("path") or ""), str(args.get("content") or ""))
        return {"ok": False, "error": f"Unknown tool: {name}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def probe_local_glm(base_url: str = "http://127.0.0.1:18100/v1", api_key: str = "sk-local") -> dict[str, Any]:
    try:
        r = requests.get(f"{base_url.rstrip('/')}/models", headers={"Authorization": f"Bearer {api_key}"}, timeout=2.5)
        if r.status_code != 200:
            return {"alive": False, "models": [], "error": f"HTTP {r.status_code}"}
        body = r.json() if r.content else {}
        models = [str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id")]
        return {"alive": True, "models": models, "error": ""}
    except Exception as exc:
        return {"alive": False, "models": [], "error": str(exc)[:160]}


def _find_colab_bin() -> str | None:
    for c in (
        os.environ.get("COLAB_BIN", "").strip(),
        str(Path.home() / ".local" / "bin" / "colab"),
        shutil.which("colab") or "",
    ):
        if c and Path(c).is_file():
            return c
    return None


def query_colab_status_brief() -> dict[str, Any]:
    colab = _find_colab_bin()
    if not colab:
        return {"colab_installed": False, "sessions_text": "", "usage_text": "", "available_cu": None}
    env = dict(os.environ)
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    sess_txt = ""
    usage_txt = ""
    avail_cu = None
    try:
        p1 = subprocess.run([colab, "sessions"], capture_output=True, text=True, timeout=12, env=env, stdin=subprocess.DEVNULL)
        sess_txt = (p1.stdout or p1.stderr or "").strip()[:1000]
    except Exception as exc:
        sess_txt = f"error: {exc}"
    try:
        p2 = subprocess.run([colab, "usage"], capture_output=True, text=True, timeout=12, env=env, stdin=subprocess.DEVNULL)
        usage_txt = (p2.stdout or p2.stderr or "").strip()[:600]
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:compute\s+units?|CU)", usage_txt, re.I)
        if m:
            avail_cu = float(m.group(1))
    except Exception as exc:
        usage_txt = f"error: {exc}"
    return {
        "colab_installed": True,
        "sessions_text": redact_text(sess_txt),
        "usage_text": redact_text(usage_txt),
        "available_cu": avail_cu,
    }


class RemoteConsoleState:
    def __init__(self, root_dir: Path, *, query_colab: bool = True) -> None:
        self.root_dir = root_dir.resolve()
        self.env = load_remote_env(self.root_dir)
        self.csrf_token = secrets.token_urlsafe(24)
        self.lock = threading.Lock()
        self.fail_counts: dict[str, list[float]] = {}
        self.locked_until: dict[str, float] = {}
        self.boot_proc_running = False
        self.boot_log_path = self.root_dir / "logs" / "gcp_colab_boot.log"
        self.chat_history_path = self.root_dir / "data" / "gcp_remote_chat_history.json"
        self.glm_base_url = "http://127.0.0.1:18100/v1"
        self.glm_api_key = "sk-local"
        self.query_colab = bool(query_colab)
        self._colab_cache: dict[str, Any] = {
            "colab_installed": bool(_find_colab_bin()),
            "sessions_text": "",
            "usage_text": "",
            "available_cu": None,
        }
        self._colab_cache_ts = 0.0
        self._colab_refreshing = False

    def get_colab_status_cached(self, *, force_refresh: bool = False) -> dict[str, Any]:
        if not self.query_colab:
            return dict(self._colab_cache)
        now = time.monotonic()
        if (not force_refresh) and (now - self._colab_cache_ts) < 60.0 and self._colab_cache_ts > 0:
            return dict(self._colab_cache)
        if not self._colab_refreshing:
            self._colab_refreshing = True

            def _bg() -> None:
                try:
                    res = query_colab_status_brief()
                    with self.lock:
                        self._colab_cache = res
                        self._colab_cache_ts = time.monotonic()
                finally:
                    self._colab_refreshing = False

            threading.Thread(target=_bg, daemon=True, name="gcp-colab-status-swr").start()
        return dict(self._colab_cache)

    def load_chat_history(self) -> list[dict[str, Any]]:
        if not self.chat_history_path.is_file():
            return []
        try:
            obj = json.loads(self.chat_history_path.read_text(encoding="utf-8"))
            if isinstance(obj, list):
                return obj[-40:]
        except Exception:
            pass
        return []

    def append_chat_history(self, entry: dict[str, Any]) -> None:
        with self.lock:
            hist = self.load_chat_history()
            hist.append(entry)
            hist = hist[-60:]
            self.chat_history_path.parent.mkdir(parents=True, exist_ok=True)
            self.chat_history_path.write_text(json.dumps(hist, ensure_ascii=False, indent=2), encoding="utf-8")

    def start_colab_glm_async(self, quant_tier: str = "2.51", session: str = "glm53", port: int = 18100) -> tuple[bool, str]:
        if quant_tier not in ("2.51", "3.05", "4.05"):
            quant_tier = "2.51"
        if not re.match(r"^[a-zA-Z0-9_\-]{1,24}$", session):
            session = "glm53"
        start_sh = self.root_dir / "tools" / "colab-g4-glm53" / "start.sh"
        if not start_sh.is_file():
            return False, f"start.sh not found: {start_sh}"
        colab_st = query_colab_status_brief()
        avail = colab_st.get("available_cu")
        if avail is not None and avail < 50.0:
            return False, f"CU残高不足のため起動ブロック ({avail:.2f} CU < 50.0 CU)"
        with self.lock:
            if self.boot_proc_running:
                return True, "すでに Colab G4 起動処理が進行中です。下の起動ログを確認してください。"
            self.boot_proc_running = True

        self.boot_log_path.parent.mkdir(parents=True, exist_ok=True)
        self.boot_log_path.write_text(f"[{_now_jst()}] Starting Colab G4 ({quant_tier}bpw, session={session}, port={port})...\n", encoding="utf-8")

        def _worker() -> None:
            env = dict(os.environ)
            env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
            env["NO_COLOR"] = "1"
            try:
                with self.boot_log_path.open("a", encoding="utf-8") as logf:
                    proc = subprocess.Popen(
                        ["bash", str(start_sh), quant_tier, "--ctx", "131072", "--port", str(port), "--session", session, "--bg"],
                        cwd=str(self.root_dir),
                        stdout=logf,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL,
                        env=env,
                    )
                    rc = proc.wait(timeout=900)
                    logf.write(f"\n[{_now_jst()}] start.sh exited with code {rc}\n")
            except Exception as exc:
                with self.boot_log_path.open("a", encoding="utf-8") as logf:
                    logf.write(f"\n[{_now_jst()}] start.sh error: {exc}\n")
            finally:
                with self.lock:
                    self.boot_proc_running = False

        threading.Thread(target=_worker, daemon=True, name="gcp-colab-boot").start()
        return True, f"Colab G4 ({quant_tier}bpw) のバックグラウンド起動を開始しました（通常3〜6分で接続完了）。"

    def stop_colab_glm(self, session: str = "glm53") -> tuple[bool, str]:
        if not re.match(r"^[a-zA-Z0-9_\-]{1,24}$", session):
            session = "glm53"
        stop_sh = self.root_dir / "tools" / "colab-g4-glm53" / "stop.sh"
        env = dict(os.environ)
        env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
        env["NO_COLOR"] = "1"
        if stop_sh.is_file():
            try:
                proc = subprocess.run(
                    ["bash", str(stop_sh), "--session", session],
                    cwd=str(self.root_dir),
                    capture_output=True,
                    text=True,
                    timeout=45,
                    env=env,
                    stdin=subprocess.DEVNULL,
                )
                return proc.returncode == 0, redact_text((proc.stdout or proc.stderr or "STOPPED").strip())[:300]
            except Exception as exc:
                return False, str(exc)
        colab = _find_colab_bin()
        if colab:
            try:
                proc = subprocess.run([colab, "stop", session], capture_output=True, text=True, timeout=30, env=env, stdin=subprocess.DEVNULL)
                return proc.returncode == 0, redact_text((proc.stdout or proc.stderr or "STOPPED").strip())[:300]
            except Exception as exc:
                return False, str(exc)
        return False, "stop.sh and colab CLI not found"

    def run_glm_agent_turn(self, user_prompt: str) -> dict[str, Any]:
        ep = probe_local_glm(self.glm_base_url, self.glm_api_key)
        if not ep.get("alive"):
            return {
                "ok": False,
                "error": "Colab G4 の GLM-5.3-Flash が未起動です。先に「Colab G4 起動」を押して接続してください。",
                "tool_events": [],
            }
        model_id = (ep.get("models") or ["glm-5.3-flash"])[0]
        messages: list[dict[str, Any]] = [{"role": "system", "content": _SYSTEM_PROMPT}]
        for prev in self.load_chat_history()[-8:]:
            if prev.get("user"):
                messages.append({"role": "user", "content": str(prev["user"])[:4000]})
            if prev.get("assistant"):
                messages.append({"role": "assistant", "content": str(prev["assistant"])[:4000]})
        messages.append({"role": "user", "content": user_prompt})

        tool_events: list[dict[str, Any]] = []
        final_text = ""
        for _step in range(6):
            payload = {
                "model": model_id,
                "messages": messages,
                "tools": _GLM_TOOLS_SPEC,
                "tool_choice": "auto",
                "temperature": 0.2,
                "max_tokens": 2048,
            }
            try:
                resp = requests.post(
                    f"{self.glm_base_url}/chat/completions",
                    headers={"Authorization": f"Bearer {self.glm_api_key}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=180,
                )
                if resp.status_code != 200:
                    return {"ok": False, "error": f"GLM HTTP {resp.status_code}: {resp.text[:300]}", "tool_events": tool_events}
                data = resp.json()
            except Exception as exc:
                return {"ok": False, "error": f"GLM request error: {exc}", "tool_events": tool_events}

            choice = (data.get("choices") or [{}])[0]
            msg = choice.get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            content = str(msg.get("content") or "").strip()

            if tool_calls:
                messages.append(msg)
                for tc in tool_calls[:4]:
                    fn = (tc.get("function") or {})
                    tname = str(fn.get("name") or "")
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    except Exception:
                        parsed_args = {}
                    result = _dispatch_tool(self.root_dir, tname, parsed_args)
                    tool_events.append({"tool": tname, "args": parsed_args, "ok": bool(result.get("ok"))})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": str(tc.get("id") or f"call_{_step}"),
                            "name": tname,
                            "content": json.dumps(result, ensure_ascii=False)[:14000],
                        }
                    )
                continue

            final_text = redact_text(content)
            break

        if not final_text:
            final_text = "（ツール実行は完了しましたが、最終応答テキストが空でした。再試行してください。）"

        self.append_chat_history(
            {
                "ts_jst": _now_jst(),
                "model": model_id,
                "user": user_prompt,
                "assistant": final_text,
                "tool_events": tool_events,
            }
        )
        return {"ok": True, "reply": final_text, "model": model_id, "tool_events": tool_events}


def _send_ntfy_gcp_url(env: dict[str, str], url: str, reason: str) -> bool:
    topic = str(env.get("SECURITY_ALERT_NTFY_TOPIC") or "").strip()
    enabled = str(env.get("SECURITY_ALERT_NTFY_ENABLED", "1")).strip()
    if not topic or enabled != "1":
        return False
    ts = _now_jst()
    body = (
        f"GCP 緊急リモートGLMサーバー（東京 e2-small）が起動しました ({reason})\n"
        f"時刻: {ts}\n"
        f"スマホ・ブラウザ接続URL: {url}\n"
        f"※デスクトップ停止時でもこのURLからプロジェクト確認・Colab GLM操作が可能です。"
    )
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        headers={
            "Title": f"CryptoBot GCP Remote GLM ({reason})",
            "Priority": "high",
            "Click": url,
            "Actions": f"view, Open GCP Remote GLM, {url}",
            "Content-Type": "text/plain; charset=utf-8",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except Exception:
        return False


def _detect_named_tunnel_config() -> tuple[Path | None, str]:
    """Return `(config_yml_path, fixed_https_url)` if a locally-managed Named Tunnel config exists."""
    yml = Path.home() / ".cloudflared" / "cryptobot-glm.yml"
    if not yml.is_file():
        return None, ""
    txt = yml.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"hostname:\s*([a-zA-Z0-9\-\.]+\.[a-zA-Z]{2,})", txt)
    if m:
        return yml, f"https://{m.group(1).strip()}"
    return yml, ""


def run_tunnel_watchdog(root_dir: Path, local_port: int = 8790) -> None:
    """Supervise `cloudflared tunnel --protocol http2` (Named Tunnel if configured, else Quick Tunnel) + ntfy."""
    env = load_remote_env(root_dir)
    logs_dir = root_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    url_file = logs_dir / "gcp_remote_tunnel_url.txt"
    cf_log = logs_dir / "gcp_cloudflared.log"
    cf_bin = shutil.which("cloudflared") or "/usr/local/bin/cloudflared"

    notified_this_boot = False
    while True:
        named_yml, fixed_url = _detect_named_tunnel_config()
        if named_yml is not None and fixed_url:
            cmd = [
                cf_bin,
                "tunnel",
                "--config",
                str(named_yml),
                "--protocol",
                "http2",
                "--no-autoupdate",
                "run",
            ]
            url_file.write_text(fixed_url + "\n", encoding="utf-8")
            if not notified_this_boot:
                _send_ntfy_gcp_url(env, fixed_url, "GCP_VM_BOOT_FIXED_URL")
                notified_this_boot = True
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            assert proc.stdout is not None
            with cf_log.open("a", encoding="utf-8") as lf:
                lf.write(f"\n[{_now_jst()}] Launching Named Tunnel ({fixed_url}) via {named_yml}\n")
                lf.flush()
                for line in proc.stdout:
                    lf.write(line)
                    lf.flush()
            proc.wait()
            time.sleep(5)
            continue

        last_url = url_file.read_text(encoding="utf-8").strip() if url_file.is_file() else ""
        proc = subprocess.Popen(
            [
                cf_bin,
                "tunnel",
                "--protocol",
                "http2",
                "--url",
                f"http://127.0.0.1:{local_port}",
                "--no-autoupdate",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        assert proc.stdout is not None
        with cf_log.open("a", encoding="utf-8") as lf:
            lf.write(f"\n[{_now_jst()}] Launching cloudflared -> http://127.0.0.1:{local_port}\n")
            lf.flush()
            for line in proc.stdout:
                lf.write(line)
                lf.flush()
                m = _URL_RE.search(line)
                if m:
                    new_url = m.group(0)
                    if new_url != last_url:
                        url_file.write_text(new_url + "\n", encoding="utf-8")
                        last_url = new_url
                        _send_ntfy_gcp_url(env, new_url, "GCP_VM_BOOT_OR_RECONNECT")
        proc.wait()
        time.sleep(5)


def query_agy_daemon_status() -> dict[str, Any]:
    """Check local Antigravity CLI (`agy remote-control status`) on the GCP VM."""
    agy_bin = shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy")
    if not Path(agy_bin).is_file():
        return {"installed": False, "running": False, "detail": "未導入"}
    env = dict(os.environ)
    env["PATH"] = str(Path.home() / ".local" / "bin") + os.pathsep + env.get("PATH", "")
    try:
        p = subprocess.run([agy_bin, "remote-control", "status"], capture_output=True, text=True, timeout=8, env=env, stdin=subprocess.DEVNULL)
        txt = redact_text((p.stdout or p.stderr or "").strip())
        low = txt.lower()
        running = (
            ("daemon status: active" in low)
            or ("active (running)" in low)
            or ("status: running" in low)
            or ("running" in low and "not running" not in low)
        )
        return {"installed": True, "running": running, "detail": txt[:240] or "unknown"}
    except Exception as exc:
        return {"installed": True, "running": False, "detail": str(exc)[:180]}


def load_synced_desktop_chats(root_dir: Path) -> list[dict[str, Any]]:
    idx_path = root_dir / "data" / "synced_chats" / "index.json"
    if not idx_path.is_file():
        return []
    try:
        obj = json.loads(idx_path.read_text(encoding="utf-8"))
        chats = obj.get("chats")
        if isinstance(chats, list):
            return chats
    except Exception:
        pass
    return []


def load_synced_desktop_chat_detail(root_dir: Path, conv_id: str) -> dict[str, Any] | None:
    safe_id = "".join(ch for ch in str(conv_id or "") if ch.isalnum() or ch in ("-", "_"))
    if not safe_id or safe_id != conv_id:
        return None
    p = root_dir / "data" / "synced_chats" / f"{safe_id}.json"
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _render_console_html(
    state: RemoteConsoleState,
    *,
    flash: str = "",
    view_path: str = "",
    view_content: str = "",
    view_chat_id: str = "",
    cmd_output: str = "",
    cmd_text: str = "",
) -> bytes:
    ep = probe_local_glm(state.glm_base_url, state.glm_api_key) if state.query_colab else {"alive": False, "models": [], "error": ""}
    colab = state.get_colab_status_cached()
    agy_st = query_agy_daemon_status() if state.query_colab else {"installed": False, "running": False, "detail": "offline"}
    synced_chats = load_synced_desktop_chats(state.root_dir)
    selected_chat = load_synced_desktop_chat_detail(state.root_dir, view_chat_id) if view_chat_id else None
    hist = state.load_chat_history()
    boot_tail = ""
    if state.boot_log_path.is_file():
        boot_tail = "\n".join(state.boot_log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-30:])
    tunnel_file = state.root_dir / "logs" / "gcp_remote_tunnel_url.txt"
    tunnel_url = tunnel_file.read_text(encoding="utf-8").strip() if tunnel_file.is_file() else ""

    csrf_in = f'<input type="hidden" name="csrf_token" value="{html.escape(state.csrf_token)}"/>'
    ep_badge = (
        '<span class="badge ok">GLM 接続中</span>'
        if ep.get("alive")
        else '<span class="badge off">GLM 停止中（0 CU）</span>'
    )
    cu_txt = f"{colab['available_cu']:.2f} CU" if colab.get("available_cu") is not None else "取得待機"
    models_txt = ", ".join(ep.get("models") or []) or "-"

    chat_blocks = []
    for item in reversed(hist[-15:]):
        tools_str = ""
        if item.get("tool_events"):
            ev_tags = " / ".join(
                f"{e.get('tool')}({'OK' if e.get('ok') else 'ERR'})" for e in item["tool_events"]
            )
            tools_str = f'<div class="meta">実行ツール: {html.escape(ev_tags)}</div>'
        chat_blocks.append(
            '<div class="msg-card">'
            f'<div class="meta">{html.escape(str(item.get("ts_jst") or ""))} / {html.escape(str(item.get("model") or ""))}</div>'
            f'<div class="q"><strong>指示:</strong> {html.escape(str(item.get("user") or ""))}</div>'
            f"{tools_str}"
            f'<pre class="ans">{html.escape(str(item.get("assistant") or ""))}</pre>'
            "</div>"
        )
    if not chat_blocks:
        chat_blocks.append('<div class="muted">まだ会話履歴はありません。先に Colab G4 を起動してから指示を送ってください。</div>')

    quick_files = [
        "docs/wiki/README.md",
        "docs/wiki/01-architecture-and-ops.md",
        "docs/wiki/02-live-strategies.md",
        "docs/wiki/03-risk-and-leverage.md",
        "docs/wiki/05-decisions-and-changelog.md",
        "AGENTS.md",
        "data/colab_glm_config.json",
        "data/lighter_mainnet_ledger.json",
    ]
    qlinks = " ".join(
        f'<a class="pill" href="/?file={quote_plus(qf)}">{html.escape(qf)}</a>' for qf in quick_files
    )

    agy_badge = (
        '<span class="badge ok">常駐中 (gcp-tokyo)</span>'
        if agy_st.get("running")
        else ('<span class="badge off">ログイン待機</span>' if agy_st.get("installed") else '<span class="badge off">未導入</span>')
    )
    synced_chat_links = []
    for ch in synced_chats[:20]:
        cid = str(ch.get("conv_id") or "")
        ttl = str(ch.get("title") or cid)[:60]
        upd = str(ch.get("updated_jst") or "")[:16]
        cnt = int(ch.get("turn_count") or 0)
        synced_chat_links.append(
            f'<div style="padding:6px 0;border-bottom:1px solid #222936;font-size:12.5px;">'
            f'<a href="/?chat={quote_plus(cid)}" style="color:#9ecbff;text-decoration:none;font-weight:600;">{html.escape(ttl)}</a> '
            f'<span class="meta">({html.escape(upd)} / {cnt}件)</span>'
            f'</div>'
        )
    if not synced_chat_links:
        synced_chat_links.append('<div class="muted">同期済みデスクトップチャットはまだありません。</div>')

    chat_viewer_box = ""
    if selected_chat:
        sc_turns = []
        for t in (selected_chat.get("turns") or [])[-30:]:
            who = "あなた" if t.get("role") == "user" else "Antigravity"
            sc_turns.append(
                f'<div class="msg-card"><div class="meta"><strong>{who}</strong> ({html.escape(str(t.get("ts") or ""))})</div>'
                f'<pre class="ans">{html.escape(str(t.get("text") or ""))}</pre></div>'
            )
        sc_cid = str(selected_chat.get("conv_id") or "")
        chat_viewer_box = (
            f'<div class="card">'
            f'<h3>デスクトップ会話アーカイブ: {html.escape(str(selected_chat.get("title") or sc_cid))}</h3>'
            f'<div class="meta">ID: <code>{html.escape(sc_cid)}</code> / 更新: {html.escape(str(selected_chat.get("updated_jst") or ""))} / '
            f'Markdownパス: <code>data/synced_chats/{html.escape(sc_cid)}.md</code>（Antigravity や GLM から参照可能）</div>'
            f'{"".join(sc_turns)}'
            f'</div>'
        )

    flash_html = (
        f'<div class="flash">{html.escape(flash)}</div>' if flash else ""
    )
    file_box = (
        f'<div class="card"><h3>ファイル閲覧: <code>{html.escape(view_path)}</code></h3>'
        f'<pre class="code">{html.escape(view_content)}</pre></div>'
        if view_path
        else ""
    )
    cmd_box = (
        f'<div class="card"><h3>コマンド出力: <code>{html.escape(cmd_text)}</code></h3>'
        f'<pre class="code">{html.escape(cmd_output)}</pre></div>'
        if cmd_output
        else ""
    )

    page = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>CryptoBot GCP 緊急リモート GLM 操作コンソール</title>
<style>
  body {{ margin:0; background:#0d1015; color:#e6edf3; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; font-size:14px; line-height:1.55; }}
  .wrap {{ max-width:980px; margin:0 auto; padding:16px; }}
  h1 {{ font-size:19px; margin:0 0 6px; }}
  h2, h3 {{ font-size:15px; margin:0 0 10px; }}
  .sub {{ color:#8b949e; font-size:12px; margin-bottom:14px; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:10px; margin-bottom:14px; }}
  .card {{ background:#151a22; border:1px solid #262e3a; border-radius:8px; padding:14px; margin-bottom:14px; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:600; }}
  .badge.ok {{ background:#133324; color:#6ee7b7; border:1px solid #246346; }}
  .badge.off {{ background:#262930; color:#c9d1d9; border:1px solid #3f4654; }}
  .flash {{ background:#14241c; border:1px solid #2b6247; color:#c9f2dc; padding:10px 12px; border-radius:6px; margin-bottom:12px; font-size:13px; }}
  input, textarea, select {{ width:100%; box-sizing:border-box; background:#0c0f14; color:#e6edf3; border:1px solid #303948; border-radius:6px; padding:8px 10px; font-size:13px; margin-bottom:8px; }}
  button {{ background:#232b38; color:#f0f6fc; border:1px solid #3d485c; border-radius:6px; padding:8px 14px; cursor:pointer; font-size:13px; font-weight:600; }}
  button.primary {{ background:#1b4332; border-color:#2d6a4f; color:#d8f3dc; }}
  button.danger {{ background:#4a1920; border-color:#7f2a35; color:#ffd6db; }}
  .row {{ display:flex; gap:8px; flex-wrap:wrap; align-items:center; }}
  .pill {{ display:inline-block; background:#1c2330; border:1px solid #2f3a4d; color:#9ecbff; text-decoration:none; padding:4px 8px; border-radius:5px; font-size:12px; margin:2px 0; }}
  pre.code, pre.ans {{ background:#0b0e13; border:1px solid #222936; border-radius:6px; padding:10px; overflow-x:auto; white-space:pre-wrap; word-break:break-word; font-size:12px; margin:6px 0 0; }}
  .msg-card {{ border-top:1px solid #242c38; padding:10px 0; }}
  .meta {{ color:#8b949e; font-size:11.5px; }}
  .muted {{ color:#8b949e; font-size:12.5px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>CryptoBot GCP 緊急リモート GLM 操作コンソール（東京 e2-small）</h1>
  <div class="sub">デスクトップ切断時のバックアップ拠点 / プロジェクトルート: <code>{html.escape(str(state.root_dir))}</code> / 現在時刻: {html.escape(_now_jst())}</div>
  {flash_html}

  <div class="grid">
    <div class="card">
      <div class="meta">GLM-5.3-Flash 接続状態</div>
      <div style="margin-top:6px;">{ep_badge}</div>
      <div class="meta" style="margin-top:6px;">モデル: <code>{html.escape(models_txt)}</code></div>
    </div>
    <div class="card">
      <div class="meta">Colab CU（計算単位）残高</div>
      <div style="font-size:18px;font-weight:700;margin-top:4px;">{html.escape(cu_txt)}</div>
      <div class="meta">G4 稼働時のみ約 10.05 CU/h 消費</div>
    </div>
    <div class="card">
      <div class="meta">公開 HTTPS トンネル</div>
      <div style="font-size:12px;word-break:break-all;margin-top:4px;"><code>{html.escape(tunnel_url or '待機中')}</code></div>
      <div class="meta">Basic認証 + PIN二段階 + 国別制限</div>
    </div>
    <div class="card">
      <div class="meta">Antigravity 常駐 (antigravity.google.com)</div>
      <div style="margin-top:6px;">{agy_badge}</div>
      <div class="meta" style="margin-top:4px;"><a href="https://antigravity.google.com" target="_blank" rel="noopener noreferrer" style="color:#9ecbff;">antigravity.google.com を開く</a></div>
    </div>
  </div>

  <div class="card">
    <h2>1. Colab G4（GLM-5.3-Flash）リモート起動・停止</h2>
    <div class="muted" style="margin-bottom:8px;">必要なときだけ起動し、使い終わったら必ず停止してください（停止中は 0 CU）。</div>
    <form method="POST" action="/api/colab/start" class="row" style="margin-bottom:8px;">
      {csrf_in}
      <input type="password" name="pin" placeholder="操作PIN（CHAT_UNLOCK_PIN）" required style="max-width:210px;margin-bottom:0;"/>
      <select name="quant_tier" style="max-width:150px;margin-bottom:0;">
        <option value="2.51" selected>2.51 bpw（最速）</option>
        <option value="3.05">3.05 bpw（均衡）</option>
        <option value="4.05">4.05 bpw（高精度）</option>
      </select>
      <button type="submit" class="primary">Colab G4 起動（GLM接続）</button>
    </form>
    <form method="POST" action="/api/colab/stop" class="row">
      {csrf_in}
      <input type="password" name="pin" placeholder="操作PIN（CHAT_UNLOCK_PIN）" required style="max-width:210px;margin-bottom:0;"/>
      <button type="submit" class="danger">Colab G4 即時停止（課金停止）</button>
      <a class="pill" href="/">状態を更新</a>
    </form>
    {f'<pre class="code">{html.escape(boot_tail)}</pre>' if boot_tail else ''}
  </div>

  <div class="card">
    <h2>2. GLM-5.3-Flash エージェント操作チャット（プロジェクトリソース接続済）</h2>
    <div class="muted" style="margin-bottom:8px;">GLM が <code>docs/wiki/</code> や <code>src/</code>・<code>data/</code> を自動参照し、テスト実行や非保護ファイルの編集まで自律実行します（本番発注・秘密鍵領域は変更禁止ロック済）。</div>
    <form method="POST" action="/api/glm/chat">
      {csrf_in}
      <input type="password" name="pin" placeholder="操作PIN（CHAT_UNLOCK_PIN）" required/>
      <textarea name="prompt" rows="3" placeholder="例: docs/wiki/01-architecture-and-ops.md を読んで現在の構成を要約して / pytest tests/test_colab_glm.py を実行して" required></textarea>
      <button type="submit" class="primary">GLM へ送信（ツール実行あり）</button>
    </form>
    <div style="margin-top:12px;">{''.join(chat_blocks)}</div>
  </div>

  <div class="card">
    <h2>3. プロジェクトリソース直接閲覧・安全コマンド（Colab未起動・0 CUで利用可）</h2>
    <div style="margin-bottom:8px;">{qlinks}</div>
    <form method="GET" action="/" class="row" style="margin-bottom:8px;">
      <input type="text" name="file" value="{html.escape(view_path)}" placeholder="相対パス（例: docs/wiki/05-decisions-and-changelog.md）" style="flex:1;margin-bottom:0;"/>
      <button type="submit">ファイル表示</button>
    </form>
    <form method="POST" action="/api/cmd" class="row">
      {csrf_in}
      <input type="password" name="pin" placeholder="操作PIN" required style="max-width:160px;margin-bottom:0;"/>
      <input type="text" name="command" value="{html.escape(cmd_text)}" placeholder="安全コマンド（例: pytest tests/test_colab_glm.py -q / colab usage / ls data）" style="flex:1;margin-bottom:0;"/>
      <button type="submit">実行</button>
    </form>
  </div>

  <div class="card">
    <h2>4. 同期済み Antigravity デスクトップチャット一覧（0 CU 閲覧可）</h2>
    <div class="muted" style="margin-bottom:8px;">自宅PCの直近会話を秘密情報自動マスク済みで定期同期しています。<code>antigravity.google.com</code> の <code>gcp-tokyo</code> や上の GLM からも <code>data/synced_chats/</code> を参照してそのまま続きを行えます。</div>
    {''.join(synced_chat_links)}
  </div>

  {chat_viewer_box}
  {file_box}
  {cmd_box}
</div>
</body>
</html>"""
    return page.encode("utf-8")


def make_handler(state: RemoteConsoleState) -> type[BaseHTTPRequestHandler]:
    class RemoteHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            return (
                self.headers.get("CF-Connecting-IP")
                or self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
                or (self.client_address[0] if self.client_address else "unknown")
            )

        def _check_security(self) -> bool:
            ip = self._client_ip()
            now = time.time()
            with state.lock:
                if state.locked_until.get(ip, 0.0) > now:
                    self.send_error(HTTPStatus.TOO_MANY_REQUESTS, "IP temporarily locked")
                    return False

            allowed_c = [
                c.strip().upper()
                for c in str(state.env.get("ALLOWED_CF_COUNTRIES") or "JP").split(",")
                if c.strip()
            ]
            cf_country = str(self.headers.get("CF-IPCountry") or "").strip().upper()
            if cf_country and allowed_c and cf_country not in allowed_c:
                self.send_error(HTTPStatus.FORBIDDEN, "Geo-blocked")
                return False

            exp_user = str(state.env.get("DASHBOARD_USERNAME") or "admin")
            exp_pass = str(state.env.get("DASHBOARD_PASSWORD") or "")
            if not exp_pass:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "Remote password not configured")
                return False

            auth_hdr = self.headers.get("Authorization") or ""
            ok_auth = False
            if auth_hdr.startswith("Basic "):
                try:
                    raw = base64.b64decode(auth_hdr[6:].strip()).decode("utf-8")
                    if ":" in raw:
                        u, p = raw.split(":", 1)
                        ok_auth = hmac.compare_digest(u, exp_user) and hmac.compare_digest(p, exp_pass)
                except Exception:
                    ok_auth = False
            if not ok_auth:
                with state.lock:
                    arr = [t for t in state.fail_counts.get(ip, []) if now - t < 600]
                    arr.append(now)
                    state.fail_counts[ip] = arr
                    if len(arr) >= 5:
                        state.locked_until[ip] = now + 900
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.send_header("WWW-Authenticate", 'Basic realm="CryptoBot GCP Remote GLM"')
                self.end_headers()
                return False
            return True

        def _verify_pin(self, pin: str) -> bool:
            exp_pin = str(state.env.get("CHAT_UNLOCK_PIN") or "").strip()
            if not exp_pin:
                return False
            return hmac.compare_digest(str(pin or "").strip(), exp_pin)

        def _send_html(self, body: bytes, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, obj: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, loc: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", loc)
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/healthz":
                self._send_json({"ok": True, "ts_jst": _now_jst()})
                return
            if not self._check_security():
                return
            qs = parse_qs(parsed.query)
            if parsed.path == "/api/status":
                self._send_json(
                    {
                        "ok": True,
                        "ts_jst": _now_jst(),
                        "glm_endpoint": probe_local_glm(state.glm_base_url, state.glm_api_key) if state.query_colab else {"alive": False, "models": []},
                        "colab": state.get_colab_status_cached(force_refresh=True),
                    }
                )
                return
            flash = (qs.get("msg") or [""])[0]
            view_path = (qs.get("file") or [""])[0].strip()
            view_chat_id = (qs.get("chat") or [""])[0].strip()
            view_content = ""
            if view_path:
                res = _dispatch_tool(state.root_dir, "read_file", {"path": view_path, "start_line": 1, "end_line": 220})
                view_content = res.get("content") if res.get("ok") else f"ERROR: {res.get('error')}"
            body = _render_console_html(
                state,
                flash=flash,
                view_path=view_path,
                view_content=view_content,
                view_chat_id=view_chat_id,
            )
            self._send_html(body)

        def do_POST(self) -> None:
            if not self._check_security():
                return
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or "0")
            if length > 262144:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Payload too large")
                return
            raw_body = self.rfile.read(length).decode("utf-8", errors="replace")
            form = {k: v[0] for k, v in parse_qs(raw_body, keep_blank_values=True).items()}
            if not hmac.compare_digest(str(form.get("csrf_token") or ""), state.csrf_token):
                self.send_error(HTTPStatus.FORBIDDEN, "Invalid CSRF token")
                return
            if not self._verify_pin(form.get("pin") or ""):
                self._redirect("/?msg=" + quote_plus("PIN が一致しません。CHAT_UNLOCK_PIN を確認してください。"))
                return

            if parsed.path == "/api/colab/start":
                ok, msg = state.start_colab_glm_async(quant_tier=str(form.get("quant_tier") or "2.51"))
                self._redirect("/?msg=" + quote_plus(f"{'起動要求OK' if ok else '起動エラー'}: {msg}"))
                return
            if parsed.path == "/api/colab/stop":
                ok, msg = state.stop_colab_glm()
                self._redirect("/?msg=" + quote_plus(f"{'停止完了' if ok else '停止エラー'}: {msg}"))
                return
            if parsed.path == "/api/glm/chat":
                prompt = str(form.get("prompt") or "").strip()
                if not prompt:
                    self._redirect("/?msg=" + quote_plus("指示文が空です。"))
                    return
                res = state.run_glm_agent_turn(prompt)
                if res.get("ok"):
                    self._redirect("/?msg=" + quote_plus(f"GLM 応答完了（ツール実行 {len(res.get('tool_events') or [])} 回）"))
                else:
                    self._redirect("/?msg=" + quote_plus(f"GLM 実行エラー: {res.get('error')}"))
                return
            if parsed.path == "/api/cmd":
                cmd_text = str(form.get("command") or "").strip()
                res = tool_run_safe_cmd(state.root_dir, cmd_text)
                out_txt = (
                    (res.get("stdout") or "")
                    + ("\n--- STDERR ---\n" + res.get("stderr") if res.get("stderr") else "")
                    if "stdout" in res
                    else f"BLOCKED/ERROR: {res.get('error')}"
                )
                body = _render_console_html(
                    state,
                    flash=f"コマンド完了 (ok={res.get('ok')})",
                    cmd_text=cmd_text,
                    cmd_output=out_txt.strip() or "(出力なし)",
                )
                self._send_html(body)
                return

            self.send_error(HTTPStatus.NOT_FOUND, "Unknown endpoint")

    return RemoteHandler


def main() -> None:
    parser = argparse.ArgumentParser(description="CryptoBot GCP Remote GLM Console Server")
    parser.add_argument("--root", default="/opt/crypto-bot", help="Project root directory")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8790, help="Bind port (default 8790)")
    parser.add_argument("--tunnel-watchdog", action="store_true", help="Run cloudflared tunnel watchdog + ntfy notifier")
    args = parser.parse_args()

    root_dir = Path(args.root).resolve()
    if args.tunnel_watchdog:
        run_tunnel_watchdog(root_dir, local_port=args.port)
        return

    state = RemoteConsoleState(root_dir)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    srv.daemon_threads = True
    print(f"[{_now_jst()}] GCP Remote GLM Console listening on http://{args.host}:{args.port} (root={root_dir})", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
