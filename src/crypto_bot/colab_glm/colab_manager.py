"""Colab G4 Lifecycle Manager, Dual-Gate Billing Guardrails, and Auto-Stop Wrapper.

Wraps `google-colab-cli` (`colab`) and vendored `tools/colab-g4-glm53/` scripts so
Colab G4 (`RTX PRO 6000 Blackwell 96 GB`, ~10.05 CU/hr) is started only when
dual-gate opt-in + Compute Unit (CU) caps pass, and is GUARANTEED to be stopped
on completion or error via `ColabG4Session`.
"""
from __future__ import annotations

import concurrent.futures
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import requests

from crypto_bot.colab_glm.config import current_month_key, load_config, load_usage, record_cu_usage

_SUBPROC_TIMEOUT_SEC = 15


def _hidden_subprocess_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def _to_posix_path(path: Path | str) -> str:
    """Convert a Windows path (`C:\\Users\\...`) to a Git Bash POSIX path (`/c/Users/...`)."""
    raw = str(path).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)$", raw)
    if m:
        return f"/{m.group(1).lower()}/{m.group(2)}"
    return raw


def find_colab_cli() -> str | None:
    """Locate `colab` / `colab.exe` executable from `COLAB_BIN`, `~/.local/bin`, or `PATH`."""
    candidates: list[str] = []
    env_bin = os.environ.get("COLAB_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    home = Path.home()
    candidates.append(str(home / ".local" / "bin" / "colab.exe"))
    candidates.append(str(home / ".local" / "bin" / "colab"))
    which_bin = shutil.which("colab")
    if which_bin:
        candidates.append(which_bin)
    for c in candidates:
        p = Path(c)
        if p.is_file():
            return str(p)
    return None


def find_git_bash() -> str | None:
    """Locate Git Bash on Windows (skipping WindowsApps WSL stub when unusable)."""
    candidates = [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ]
    for c in candidates:
        if Path(c).is_file():
            return c
    which_bash = shutil.which("bash")
    if which_bash and "WindowsApps" not in which_bash:
        return which_bash
    return None


def _default_ssh_key_path() -> Path:
    env_key = os.environ.get("COLAB_SSH_KEY", "").strip()
    if env_key:
        return Path(env_key).expanduser()
    return Path.home() / ".ssh" / "id_ed25519_colab"


_AUTH_CACHE_LOCK = threading.Lock()
_AUTH_CACHE: dict[str, tuple[float, bool]] = {}
_AUTH_CACHE_TTL_SEC = 300.0


def check_colab_auth_nonblocking(colab_bin: str | None, *, bypass_cache: bool = False) -> bool:
    """Check whether `google-colab-cli` already holds an OAuth token without blocking on stdin."""
    legacy_tok = Path.home() / ".config" / "colab-cli" / "token.json"
    if legacy_tok.is_file():
        return True
    if not colab_bin:
        return False
    cache_key = str(colab_bin)
    now = time.monotonic()
    if not bypass_cache:
        with _AUTH_CACHE_LOCK:
            cached = _AUTH_CACHE.get(cache_key)
            if cached is not None and (now - cached[0]) < _AUTH_CACHE_TTL_SEC:
                return bool(cached[1])
    colab_path = Path(colab_bin)
    py_exe = colab_path.parent / "python.exe"
    if not py_exe.is_file():
        # In uv tool installations, python.exe sits in the tool venv Scripts dir
        uv_py = Path.home() / "AppData" / "Roaming" / "uv" / "tools" / "google-colab-cli" / "Scripts" / "python.exe"
        if uv_py.is_file():
            py_exe = uv_py
        else:
            py_exe = colab_path.parent / "python"
    if not py_exe.is_file():
        return False
    try:
        proc = subprocess.run(
            [
                str(py_exe),
                "-c",
                "import keyring; print('1' if keyring.get_password('google-colab-cli', 'oauth_token') else '0')",
            ],
            timeout=6,
            **_hidden_subprocess_kwargs(),
        )
        ok = proc.returncode == 0 and proc.stdout.strip().endswith("1")
        with _AUTH_CACHE_LOCK:
            _AUTH_CACHE[cache_key] = (now, ok)
        return ok
    except Exception:
        return False


def probe_glm_endpoint(base_url: str, api_key: str = "sk-local", timeout: float = 2.5) -> dict[str, Any]:
    """Probe `<base_url>/models` for a live GLM-5.3-Flash server."""
    url = f"{str(base_url).rstrip('/')}/models"
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return {
                "alive": False,
                "models": [],
                "error": f"HTTP {resp.status_code}",
                "probe_fail_reason": "http_status",
                "http_status": resp.status_code,
            }
        body = resp.json() if resp.content else {}
        models = [str(m.get("id")) for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id")]
        return {
            "alive": True,
            "models": models,
            "error": "",
            "probe_fail_reason": "none",
            "http_status": 200,
        }
    except requests.Timeout as exc:
        return {
            "alive": False,
            "models": [],
            "error": f"{type(exc).__name__}: {exc}",
            "probe_fail_reason": "timeout",
            "http_status": None,
        }
    except requests.ConnectionError as exc:
        return {
            "alive": False,
            "models": [],
            "error": f"{type(exc).__name__}: {exc}",
            "probe_fail_reason": "connection_error",
            "http_status": None,
        }
    except Exception as exc:
        return {
            "alive": False,
            "models": [],
            "error": f"{type(exc).__name__}: {exc}",
            "probe_fail_reason": "exception",
            "http_status": None,
        }


def parse_colab_usage_output(text: str) -> dict[str, Any]:
    """Parse `colab usage` stdout (`Current balance`, `Usage rate`, `Active assignments`)."""
    bal_m = re.search(r"Current\s+balance:\s*([0-9]+(?:\.[0-9]+)?)", text, flags=re.I)
    rate_m = re.search(r"Usage\s+rate:\s*([0-9]+(?:\.[0-9]+)?)/hr", text, flags=re.I)
    asg_m = re.search(r"Active\s+assignments:\s*([0-9]+)", text, flags=re.I)
    return {
        "available_cu": float(bal_m.group(1)) if bal_m else None,
        "remote_rate_per_hr": float(rate_m.group(1)) if rate_m else None,
        "active_assignments": int(asg_m.group(1)) if asg_m else None,
    }


def parse_colab_sessions_output(text: str) -> list[dict[str, str]]:
    """Parse `colab sessions` stdout lines `[name] endpoint | Hardware: ... | Status: ...`."""
    sessions: list[dict[str, str]] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        m = re.match(r"^\[([^\]]+)\]\s+(\S+)(.*)$", line)
        if not m:
            continue
        name, endpoint, rest = m.group(1), m.group(2), m.group(3)
        hw_m = re.search(r"Hardware:\s*([^|]+)", rest)
        st_m = re.search(r"Status:\s*([^|]+)", rest)
        sessions.append(
            {
                "name": name.strip(),
                "endpoint": endpoint.strip(),
                "hardware": hw_m.group(1).strip() if hw_m else "-",
                "status": st_m.group(1).strip() if st_m else "ACTIVE",
            }
        )
    return sessions


def _run_colab_cmd(colab_bin: str, args: list[str], timeout_sec: int = _SUBPROC_TIMEOUT_SEC) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            [colab_bin, *args],
            timeout=timeout_sec,
            **_hidden_subprocess_kwargs(),
        )
        return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"


def inspect_environment(root_dir: Path, cfg: dict[str, Any] | None = None, *, query_colab: bool = True) -> dict[str, Any]:
    """Collect full read-only readiness, endpoint health, CU budget, and session state."""
    conf = cfg if cfg is not None else load_config(root_dir)
    colab_bin = find_colab_cli()
    git_bash = find_git_bash()
    ssh_key = _default_ssh_key_path()
    start_sh = root_dir / "tools" / "colab-g4-glm53" / "start.sh"
    stop_sh = root_dir / "tools" / "colab-g4-glm53" / "stop.sh"

    base_url = str(conf.get("base_url") or "http://127.0.0.1:18100/v1")
    api_key = str(conf.get("api_key") or "sk-local")

    authenticated = check_colab_auth_nonblocking(colab_bin) if query_colab else False
    usage_info: dict[str, Any] = {"available_cu": None, "remote_rate_per_hr": None, "active_assignments": None}
    active_sessions: list[dict[str, str]] = []
    colab_error = ""

    if query_colab and colab_bin and authenticated:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            f_ep = pool.submit(probe_glm_endpoint, base_url, api_key=api_key)
            f_u = pool.submit(_run_colab_cmd, colab_bin, ["usage"], 10)
            f_s = pool.submit(_run_colab_cmd, colab_bin, ["sessions"], 10)
            endpoint = f_ep.result()
            rc_u, out_u, err_u = f_u.result()
            rc_s, out_s, err_s = f_s.result()
        if rc_u == 0 and out_u:
            usage_info = parse_colab_usage_output(out_u)
        else:
            colab_error = err_u[:200]
        if rc_s == 0 and out_s:
            active_sessions = parse_colab_sessions_output(out_s)
        elif err_s and not colab_error:
            colab_error = err_s[:200]
    else:
        endpoint = probe_glm_endpoint(base_url, api_key=api_key)

    local_usage = load_usage(root_dir)
    mk = current_month_key()
    month_cu_spent = float((local_usage.get("spent_by_month_cu") or {}).get(mk, 0.0))
    monthly_cu_cap = float(conf.get("monthly_cu_cap") or 150.0)
    month_cu_remaining = max(0.0, round(monthly_cu_cap - month_cu_spent, 3))

    session_name = str(conf.get("session_name") or "glm53")
    glm53_active = any(s.get("name") == session_name for s in active_sessions)

    return {
        "colab_cli": colab_bin or "",
        "colab_cli_ok": bool(colab_bin),
        "git_bash": git_bash or "",
        "git_bash_ok": bool(git_bash),
        "ssh_key_path": str(ssh_key),
        "ssh_key_ok": ssh_key.is_file(),
        "vendor_scripts_ok": start_sh.is_file() and stop_sh.is_file(),
        "authenticated": bool(authenticated),
        "available_cu": usage_info.get("available_cu"),
        "remote_rate_per_hr": usage_info.get("remote_rate_per_hr"),
        "active_assignments": usage_info.get("active_assignments"),
        "active_sessions": active_sessions,
        "glm53_active": glm53_active,
        "colab_error": colab_error,
        "endpoint": endpoint,
        "current_month": mk,
        "month_cu_spent": round(month_cu_spent, 3),
        "monthly_cu_cap": monthly_cu_cap,
        "month_cu_remaining": month_cu_remaining,
        "total_cu_spent": float(local_usage.get("total_cu_spent") or 0.0),
        "env_billing_flag": os.environ.get("ALLOW_COLAB_G4_BILLING", "").strip() == "1",
        "scheduled_billing_enabled": bool(conf.get("allow_scheduled_billing", False)),
    }


def check_billing_guardrails(
    root_dir: Path,
    cfg: dict[str, Any],
    env_status: dict[str, Any],
    *,
    live_colab_flag: bool,
) -> tuple[bool, str]:
    """Strict dual-gate + CU budget check before provisioning a billable Colab G4 VM."""
    if not live_colab_flag:
        return False, "DRY_RUN_MODE: --live-colab 未指定のため課金停止（ゼロCU）"

    env_gate = os.environ.get("ALLOW_COLAB_G4_BILLING", "").strip() == "1"
    cfg_gate = bool(cfg.get("allow_scheduled_billing", False))
    if not (env_gate or cfg_gate):
        return (
            False,
            "BILLING_GATE_LOCKED: ALLOW_COLAB_G4_BILLING=1 または設定の定期自動課金許可が必要です",
        )

    if not env_status.get("colab_cli_ok"):
        return False, "MISSING_COLAB_CLI: google-colab-cli が見つかりません"
    if not env_status.get("git_bash_ok"):
        return False, "MISSING_GIT_BASH: Git Bash (bash.exe) が見つかりません"
    if not env_status.get("vendor_scripts_ok"):
        return False, "MISSING_VENDOR_SCRIPTS: tools/colab-g4-glm53/start.sh が見つかりません"
    if not env_status.get("authenticated"):
        return False, "NOT_AUTHENTICATED: colab CLI の Google OAuth 認証が未完了です"

    spent = float(env_status.get("month_cu_spent") or 0.0)
    cap = float(cfg.get("monthly_cu_cap") or 0.0)
    if spent >= cap:
        return False, f"MONTHLY_CU_CAP_REACHED: 今月使用量 {spent:.2f} CU >= 上限 {cap:.2f} CU"

    avail_cu = env_status.get("available_cu")
    reserve = float(cfg.get("min_remaining_cu_reserve") or 15.0)
    if avail_cu is not None and float(avail_cu) <= reserve:
        return (
            False,
            f"COLAB_CU_RESERVE_LOW: 残CU {float(avail_cu):.2f} <= 最低予備残高 {reserve:.2f} CU",
        )

    return True, "GUARDRAILS_OK"


def query_live_cu_balance(colab_bin: str | None = None) -> dict[str, Any]:
    """Query live Colab account CU balance and rate without touching other checks."""
    bin_path = colab_bin or find_colab_cli()
    if not bin_path or not check_colab_auth_nonblocking(bin_path):
        return {"available_cu": None, "remote_rate_per_hr": None, "active_assignments": None}
    rc, out, _ = _run_colab_cmd(bin_path, ["usage"])
    if rc == 0 and out:
        return parse_colab_usage_output(out)
    return {"available_cu": None, "remote_rate_per_hr": None, "active_assignments": None}


def _git_bash_env(colab_bin: str, ssh_key_path: Path) -> dict[str, str]:
    env = os.environ.copy()
    # Native Windows colab.exe requires Windows-style paths (C:/...), which Git Bash also accepts!
    env["COLAB_BIN"] = str(colab_bin).replace("\\", "/")
    env["COLAB_SSH_KEY"] = str(ssh_key_path).replace("\\", "/")
    env["NO_COLOR"] = "1"
    env["COLAB_MAX_ATTEMPTS"] = str(env.get("COLAB_MAX_ATTEMPTS") or "10")
    # Ensure Git Bash's own OpenSSH (`ssh`) accepts forward-slash key paths cleanly
    git_usr_bin = Path(r"C:\Program Files\Git\usr\bin")
    if git_usr_bin.is_dir():
        env["PATH"] = f"{git_usr_bin};{env.get('PATH', '')}"
        if (git_usr_bin / "ssh.exe").is_file():
            env["SSH_BIN"] = "/usr/bin/ssh"
    return env


def reconnect_tunnel(
    root_dir: Path,
    cfg: dict[str, Any],
    *,
    wait_timeout_sec: int = 90,
) -> dict[str, Any]:
    """Re-establish the SSH port-forward tunnel to an already-running Colab G4 session."""
    colab_bin = find_colab_cli()
    git_bash = find_git_bash()
    tunnel_sh = root_dir / "tools" / "colab-g4-glm53" / "tunnel.sh"
    if not colab_bin or not git_bash or not tunnel_sh.is_file():
        return {"ok": False, "error": "Missing colab CLI, Git Bash, or tunnel.sh"}

    port = int(cfg.get("local_port") or 18100)
    session = str(cfg.get("session_name") or "glm53")
    base_url = str(cfg.get("base_url") or f"http://127.0.0.1:{port}/v1")
    api_key = str(cfg.get("api_key") or "sk-local")

    posix_tunnel = _to_posix_path(tunnel_sh)
    env = _git_bash_env(colab_bin, _default_ssh_key_path())
    try:
        proc = subprocess.run(
            [git_bash, "-lc", f'"{posix_tunnel}" "{session}" {port} --bg'],
            cwd=str(root_dir),
            env=env,
            timeout=wait_timeout_sec,
            **_hidden_subprocess_kwargs(),
        )
    except Exception as exc:
        return {"ok": False, "error": f"tunnel.sh exception: {exc}"}

    probe = probe_glm_endpoint(base_url, api_key=api_key, timeout=4.0)
    if probe.get("alive"):
        return {"ok": True, "models": probe.get("models") or []}
    err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or ""))[-300:]
    return {"ok": False, "error": str(probe.get("error") or err_tail or "tunnel failed")}


def start_g4_session(
    root_dir: Path,
    cfg: dict[str, Any],
    *,
    wait_timeout_sec: int = 1500,
) -> dict[str, Any]:
    """Provision Colab G4 + GLM-5.3-Flash via `tools/colab-g4-glm53/start.sh --bg`."""
    colab_bin = find_colab_cli()
    git_bash = find_git_bash()
    if not colab_bin or not git_bash:
        return {"ok": False, "error": "colab CLI or Git Bash not found"}

    start_sh = root_dir / "tools" / "colab-g4-glm53" / "start.sh"
    if not start_sh.is_file():
        return {"ok": False, "error": f"Missing script: {start_sh}"}

    tier = str(cfg.get("quant_tier") or "2.51")
    ctx = int(cfg.get("context_length") or 131072)
    port = int(cfg.get("local_port") or 18100)
    session = str(cfg.get("session_name") or "glm53")
    base_url = str(cfg.get("base_url") or f"http://127.0.0.1:{port}/v1")
    api_key = str(cfg.get("api_key") or "sk-local")

    posix_start = _to_posix_path(start_sh)
    cmd_str = f'"{posix_start}" {tier} --ctx {ctx} --port {port} --session "{session}" --bg'
    env = _git_bash_env(colab_bin, _default_ssh_key_path())

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [git_bash, "-lc", cmd_str],
            cwd=str(root_dir),
            env=env,
            timeout=wait_timeout_sec,
            **_hidden_subprocess_kwargs(),
        )
    except Exception as exc:
        stop_g4_session(root_dir, cfg, started_ts=t0, reason=f"start_exception:{type(exc).__name__}")
        return {"ok": False, "error": f"start.sh failed: {exc}", "elapsed_sec": round(time.monotonic() - t0, 1)}

    if proc.returncode != 0:
        err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or ""))[-600:]
        stop_g4_session(root_dir, cfg, started_ts=t0, reason=f"start_rc_{proc.returncode}")
        return {
            "ok": False,
            "error": f"start.sh exited rc={proc.returncode}: {err_tail.strip()}",
            "elapsed_sec": round(time.monotonic() - t0, 1),
        }

    # Verify tunnel endpoint is responding 200 OK
    probe_deadline = time.monotonic() + 90.0
    last_probe: dict[str, Any] = {"alive": False, "models": [], "error": "not probed"}
    while time.monotonic() < probe_deadline:
        last_probe = probe_glm_endpoint(base_url, api_key=api_key, timeout=3.0)
        if last_probe.get("alive"):
            return {
                "ok": True,
                "models": last_probe.get("models") or [],
                "elapsed_sec": round(time.monotonic() - t0, 1),
            }
        time.sleep(3.0)

    stop_g4_session(root_dir, cfg, started_ts=t0, reason="endpoint_probe_timeout")
    return {
        "ok": False,
        "error": f"Endpoint {base_url} did not return 200 OK: {last_probe.get('error')}",
        "elapsed_sec": round(time.monotonic() - t0, 1),
    }


def stop_g4_session(
    root_dir: Path,
    cfg: dict[str, Any],
    *,
    started_ts: float | None = None,
    reason: str = "burst_complete",
) -> dict[str, Any]:
    """Stop tunnel and terminate billable Colab G4 session with redundant safety fallback."""
    colab_bin = find_colab_cli()
    git_bash = find_git_bash()
    stop_sh = root_dir / "tools" / "colab-g4-glm53" / "stop.sh"
    session = str(cfg.get("session_name") or "glm53")
    port = int(cfg.get("local_port") or 18100)

    stop_errors: list[str] = []
    if git_bash and stop_sh.is_file() and colab_bin:
        try:
            env = _git_bash_env(colab_bin, _default_ssh_key_path())
            posix_stop = _to_posix_path(stop_sh)
            proc = subprocess.run(
                [git_bash, "-lc", f'"{posix_stop}" "{session}" {port}'],
                cwd=str(root_dir),
                env=env,
                timeout=45,
                **_hidden_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                stop_errors.append(f"stop.sh rc={proc.returncode}")
        except Exception as exc:
            stop_errors.append(f"stop.sh exc={exc}")

    # Direct colab stop fallback safety net (works even if Git Bash failed)
    direct_ok = False
    if colab_bin:
        rc, out, err = _run_colab_cmd(colab_bin, ["stop", "-s", session], timeout_sec=30)
        direct_ok = rc == 0 or ("not found" in (out + err).lower())
        if not direct_ok and err:
            stop_errors.append(f"colab stop: {err[:150]}")

    # Clean up any lingering local Windows ssh.exe tunnel bound to 127.0.0.1:<port>
    if os.name == "nt":
        try:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"Get-CimInstance Win32_Process -Filter \"Name='ssh.exe'\" -ErrorAction SilentlyContinue | Where-Object {{ $_.CommandLine -match '127\\.0\\.0\\.1:{port}:' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}",
                ],
                timeout=10,
                **_hidden_subprocess_kwargs(),
            )
        except Exception:
            pass

    still_active = False
    if colab_bin and check_colab_auth_nonblocking(colab_bin):
        rc_s, out_s, _ = _run_colab_cmd(colab_bin, ["sessions"], timeout_sec=15)
        if rc_s == 0:
            still_active = any(s.get("name") == session for s in parse_colab_sessions_output(out_s))

    cu_recorded = 0.0
    if started_ts is not None:
        mins = max(0.0, (time.monotonic() - started_ts) / 60.0)
        rate = float(cfg.get("cu_burn_rate_per_hour") or 10.05)
        cu_recorded = round((mins / 60.0) * rate, 3)
        record_cu_usage(root_dir, mins, rate, session, reason=reason)

    return {
        "stopped": not still_active,
        "still_active": still_active,
        "direct_ok": direct_ok,
        "cu_recorded": cu_recorded,
        "errors": stop_errors,
    }


class ColabG4Session:
    """Context manager guaranteeing Colab G4 teardown whenever this burst started the VM."""

    def __init__(
        self,
        root_dir: Path,
        cfg: dict[str, Any],
        *,
        live_colab: bool = False,
        reuse_only: bool = False,
    ) -> None:
        self.root_dir = root_dir
        self.cfg = cfg
        self.live_colab = live_colab
        self.reuse_only = reuse_only
        self.we_started = False
        self.started_ts: float | None = None
        self.status: dict[str, Any] = {}

    def __enter__(self) -> dict[str, Any]:
        base_url = str(self.cfg.get("base_url") or "http://127.0.0.1:18100/v1")
        api_key = str(self.cfg.get("api_key") or "sk-local")

        if self.cfg.get("reuse_existing_endpoint", True) or self.reuse_only:
            probe = probe_glm_endpoint(base_url, api_key=api_key, timeout=2.5)
            if probe.get("alive"):
                self.we_started = False
                self.status = {
                    "ready": True,
                    "mode": "REUSED_ENDPOINT",
                    "we_started": False,
                    "models": probe.get("models") or [],
                    "reason": "既存のローカルGLMエンドポイントに接続しました",
                }
                return self.status

        if self.reuse_only:
            self.status = {
                "ready": False,
                "mode": "ENDPOINT_UNAVAILABLE",
                "we_started": False,
                "models": [],
                "reason": "reuse-only 指定ですが 127.0.0.1:18100 が応答しません",
            }
            return self.status

        env_status = inspect_environment(self.root_dir, self.cfg)
        ok_guard, guard_msg = check_billing_guardrails(
            self.root_dir,
            self.cfg,
            env_status,
            live_colab_flag=self.live_colab,
        )
        if not ok_guard:
            self.status = {
                "ready": False,
                "mode": "GUARDRAIL_BLOCKED",
                "we_started": False,
                "models": [],
                "reason": guard_msg,
                "env_status": env_status,
            }
            return self.status

        self.started_ts = time.monotonic()
        res = start_g4_session(self.root_dir, self.cfg)
        if not res.get("ok"):
            self.we_started = False
            self.status = {
                "ready": False,
                "mode": "START_FAILED",
                "we_started": False,
                "models": [],
                "reason": str(res.get("error") or "start_g4_session failed"),
            }
            return self.status

        self.we_started = True
        self.status = {
            "ready": True,
            "mode": "COLAB_G4_STARTED",
            "we_started": True,
            "models": res.get("models") or [],
            "reason": f"Colab G4 セッションを起動しました ({res.get('elapsed_sec', 0)}s)",
        }
        return self.status

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self.we_started and self.cfg.get("auto_stop_after_burst", True):
            reason = f"exception:{exc_type.__name__}" if exc_type else "burst_complete"
            try:
                stop_info = stop_g4_session(
                    self.root_dir,
                    self.cfg,
                    started_ts=self.started_ts,
                    reason=reason,
                )
                self.status["stop_info"] = stop_info
            except Exception:
                pass
