"""GCP Tokyo Failover VM (`e2-small`) Lifecycle, Weekday Schedule, and Project Sync Manager.

Manages the standby Google Cloud Compute Engine VM (`crypto-bot-remote-glm`, `asia-northeast1-b`,
Standard Network Tier, weekday daytime JST schedule `09:00-19:00`) that hosts the project mirror
and remote Colab G4 + GLM-5.3-Flash control console when this Windows desktop is offline.

Security guarantees:
  - Never syncs exchange private keys or full `.env` files to the VM.
  - Never logs or prints secrets, OAuth tokens, or passwords.
  - All state persisted atomically under `data/gcp_remote_config.json`.
"""
from __future__ import annotations

import copy
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from crypto_bot.reporting.security_alerts import redact_secrets

JST = timezone(timedelta(hours=9))
GCP_CONFIG_FILE = "gcp_remote_config.json"

DEFAULT_GCP_CONFIG: dict[str, Any] = {
    "account": "",
    "project_id": "",
    "region": "asia-northeast1",
    "zone": "asia-northeast1-b",
    "instance_name": "crypto-bot-remote-glm",
    "machine_type": "e2-small",
    "schedule_policy": "weekday-daytime-jst",
    "schedule_label_ja": "平日日中（月〜金 09:00〜19:00 JST）",
    "weekday_schedule_enabled": True,
    "failover_on_shutdown": True,
    "remote_root": "/opt/crypto-bot",
    "remote_port": 8790,
    "remote_tunnel_url": "",
    "last_sync_jst": "",
    "last_sync_files": 0,
    "last_sync_bytes": 0,
    "last_action": "",
    "last_action_jst": "",
    "updated_at_jst": "",
}

_IO_LOCK = threading.Lock()
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STATUS_CACHE_TTL_SEC = 30.0

_SYNC_TOP_DIRS: tuple[str, ...] = ("src", "docs", "scripts", "tools", "tests")
_SYNC_TOP_FILES: tuple[str, ...] = ("AGENTS.md", "pyproject.toml", "README.md")
_SECRET_NAME_TOKENS: tuple[str, ...] = (
    ".env",
    "secret",
    "private",
    "token",
    "credential",
    "password",
    "apikey",
    "api_key",
    "id_ed25519",
    "id_rsa",
    ".pem",
    ".key",
    ".p12",
    "client_secret",
)
_EXCLUDED_DIR_NAMES: set[str] = {
    "__pycache__",
    ".pytest_cache",
    ".git",
    ".venv",
    "node_modules",
    "ventures_samples",
    "voicevox_core",
    "api_cache",
    "tls",
    "scratch",
    "logs",
}
_MAX_DATA_FILE_BYTES = 8 * 1024 * 1024  # 8 MB per synced state file


def _now_jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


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
        si.wShowWindow = 0
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return kwargs


def find_gcloud_bin() -> str | None:
    """Locate `gcloud` CLI executable (`gcloud.cmd` / `gcloud` on Windows/Linux)."""
    for name in ("gcloud.cmd", "gcloud"):
        found = shutil.which(name)
        if found:
            return found
    win_default = Path(r"C:\Program Files (x86)\Google\Cloud SDK\google-cloud-sdk\bin\gcloud.cmd")
    if win_default.is_file():
        return str(win_default)
    return None


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def load_gcp_config(root_dir: Path) -> dict[str, Any]:
    p = root_dir / "data" / GCP_CONFIG_FILE
    base = copy.deepcopy(DEFAULT_GCP_CONFIG)
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                base.update(raw)
        except Exception:
            pass
    return base


def update_gcp_config(root_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    with _IO_LOCK:
        cfg = load_gcp_config(root_dir)
        for k, v in (updates or {}).items():
            if k in DEFAULT_GCP_CONFIG:
                cfg[k] = v
        cfg["updated_at_jst"] = _now_jst()
        _atomic_write_json(root_dir / "data" / GCP_CONFIG_FILE, cfg)
        return cfg


def invalidate_gcp_status_cache(root_dir: Path | None = None) -> None:
    with _STATUS_CACHE_LOCK:
        if root_dir is None:
            _STATUS_CACHE.clear()
        else:
            _STATUS_CACHE.pop(str(root_dir.resolve()), None)


def _account_args(cfg: dict[str, Any]) -> list[str]:
    acc = str(cfg.get("account") or "").strip()
    return [f"--account={acc}"] if acc else []


def _run_gcloud(args: list[str], *, timeout: int = 30) -> tuple[bool, str, str]:
    gcloud = find_gcloud_bin()
    if not gcloud:
        return False, "", "gcloud CLI not found"
    cmd = [gcloud, *args, "--quiet"]
    try:
        proc = subprocess.run(cmd, timeout=timeout, **_hidden_subprocess_kwargs())
        return proc.returncode == 0, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return False, "", f"gcloud timeout after {timeout}s"
    except Exception as exc:
        return False, "", str(exc)


def _disk_status_cache_path(root_dir: Path) -> Path:
    return root_dir / "data" / "api_cache" / "gcp_remote_vm_status.json"


def _save_disk_status(root_dir: Path, status: dict[str, Any]) -> None:
    try:
        _atomic_write_json(_disk_status_cache_path(root_dir), {"ts_wall": time.time(), "status": status})
    except Exception:
        pass


def _load_disk_status(root_dir: Path) -> tuple[float, dict[str, Any]] | None:
    p = _disk_status_cache_path(root_dir)
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        st = obj.get("status")
        if isinstance(st, dict):
            age = max(0.0, time.time() - float(obj.get("ts_wall") or 0.0))
            return time.monotonic() - age, st
    except Exception:
        pass
    return None


def get_gcp_vm_status(
    root_dir: Path,
    *,
    force_refresh: bool = False,
    query_cloud: bool = True,
) -> dict[str, Any]:
    """Return GCP failover VM status with 30s cache (non-blocking for dashboard loads)."""
    cfg = load_gcp_config(root_dir)
    key = str(root_dir.resolve())
    now = time.monotonic()

    if not query_cloud:
        disk = _load_disk_status(root_dir)
        if disk is not None:
            st = dict(disk[1])
            st["config"] = cfg
            return st
        return {
            "ok": False,
            "gcloud_available": bool(find_gcloud_bin()),
            "status": "UNKNOWN",
            "running": False,
            "external_ip": "",
            "weekday_schedule_active": bool(cfg.get("weekday_schedule_enabled", True)),
            "remote_tunnel_url": str(cfg.get("remote_tunnel_url") or ""),
            "checked_jst": "",
            "error": "cached status unavailable",
            "config": cfg,
        }

    if not force_refresh:
        with _STATUS_CACHE_LOCK:
            cached = _STATUS_CACHE.get(key)
        if cached is not None and (now - cached[0]) < _STATUS_CACHE_TTL_SEC:
            out = dict(cached[1])
            out["config"] = cfg
            return out

    ok, stdout, stderr = _run_gcloud(
        [
            "compute",
            "instances",
            "describe",
            str(cfg["instance_name"]),
            f"--zone={cfg['zone']}",
            f"--project={cfg['project_id']}",
            *_account_args(cfg),
            "--format=json",
        ],
        timeout=18,
    )
    checked_jst = _now_jst()
    if not ok:
        res = {
            "ok": False,
            "gcloud_available": bool(find_gcloud_bin()),
            "status": "ERROR",
            "running": False,
            "external_ip": "",
            "machine_type": str(cfg.get("machine_type") or "e2-small"),
            "network_tier": "STANDARD",
            "weekday_schedule_active": bool(cfg.get("weekday_schedule_enabled", True)),
            "remote_tunnel_url": str(cfg.get("remote_tunnel_url") or ""),
            "checked_jst": checked_jst,
            "error": (stderr or stdout or "describe failed")[:240],
            "config": cfg,
        }
    else:
        try:
            obj = json.loads(stdout)
        except Exception:
            obj = {}
        vm_status = str(obj.get("status") or "UNKNOWN").upper()
        nat_ip = ""
        net_tier = ""
        for nic in obj.get("networkInterfaces") or []:
            for ac in nic.get("accessConfigs") or []:
                if ac.get("natIP"):
                    nat_ip = str(ac["natIP"])
                if ac.get("networkTier"):
                    net_tier = str(ac["networkTier"])
        policies = [str(p) for p in (obj.get("resourcePolicies") or [])]
        sched_name = str(cfg.get("schedule_policy") or "weekday-daytime-jst")
        sched_active = any(p.endswith(f"/{sched_name}") or p == sched_name for p in policies)
        mt_raw = str(obj.get("machineType") or cfg.get("machine_type") or "e2-small")
        mt_short = mt_raw.rsplit("/", 1)[-1]
        res = {
            "ok": True,
            "gcloud_available": True,
            "status": vm_status,
            "running": vm_status == "RUNNING",
            "external_ip": nat_ip,
            "machine_type": mt_short,
            "network_tier": net_tier or "STANDARD",
            "resource_policies": policies,
            "weekday_schedule_active": sched_active,
            "remote_tunnel_url": str(cfg.get("remote_tunnel_url") or ""),
            "checked_jst": checked_jst,
            "error": "",
            "config": cfg,
        }
        if sched_active != bool(cfg.get("weekday_schedule_enabled")):
            update_gcp_config(root_dir, {"weekday_schedule_enabled": sched_active})

    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE[key] = (now, dict(res))
    _save_disk_status(root_dir, res)
    return res


def start_gcp_vm(
    root_dir: Path,
    *,
    async_mode: bool = False,
    reason: str = "MANUAL",
) -> dict[str, Any]:
    """Start the Tokyo GCP failover VM (supports `--async` for fast pre-shutdown trigger)."""
    cfg = load_gcp_config(root_dir)
    args = [
        "compute",
        "instances",
        "start",
        str(cfg["instance_name"]),
        f"--zone={cfg['zone']}",
        f"--project={cfg['project_id']}",
        *_account_args(cfg),
    ]
    if async_mode:
        args.append("--async")
    ok, stdout, stderr = _run_gcloud(args, timeout=15 if async_mode else 90)
    update_gcp_config(
        root_dir,
        {
            "last_action": f"START({reason}, async={async_mode}, ok={ok})",
            "last_action_jst": _now_jst(),
        },
    )
    invalidate_gcp_status_cache(root_dir)
    return {
        "ok": ok,
        "action": "start",
        "async": async_mode,
        "reason": reason,
        "detail": (stdout or stderr or "OK")[:300],
    }


def stop_gcp_vm(root_dir: Path, *, async_mode: bool = False, reason: str = "MANUAL") -> dict[str, Any]:
    """Stop the Tokyo GCP failover VM to pause compute and IPv4 billing."""
    cfg = load_gcp_config(root_dir)
    args = [
        "compute",
        "instances",
        "stop",
        str(cfg["instance_name"]),
        f"--zone={cfg['zone']}",
        f"--project={cfg['project_id']}",
        *_account_args(cfg),
    ]
    if async_mode:
        args.append("--async")
    ok, stdout, stderr = _run_gcloud(args, timeout=15 if async_mode else 90)
    update_gcp_config(
        root_dir,
        {
            "last_action": f"STOP({reason}, async={async_mode}, ok={ok})",
            "last_action_jst": _now_jst(),
        },
    )
    invalidate_gcp_status_cache(root_dir)
    return {
        "ok": ok,
        "action": "stop",
        "async": async_mode,
        "reason": reason,
        "detail": (stdout or stderr or "OK")[:300],
    }


def set_gcp_weekday_schedule(root_dir: Path, enabled: bool) -> dict[str, Any]:
    """Attach or detach the GCP Instance Schedule (`Mon-Fri 09:00-19:00 JST`) on the VM."""
    cfg = load_gcp_config(root_dir)
    subcmd = "add-resource-policies" if enabled else "remove-resource-policies"
    ok, stdout, stderr = _run_gcloud(
        [
            "compute",
            "instances",
            subcmd,
            str(cfg["instance_name"]),
            f"--zone={cfg['zone']}",
            f"--project={cfg['project_id']}",
            *_account_args(cfg),
            f"--resource-policies={cfg['schedule_policy']}",
        ],
        timeout=45,
    )
    # Treat idempotent "already attached" / "not attached" as success
    msg_low = f"{stdout} {stderr}".lower()
    if (not ok) and (
        ("already" in msg_low and enabled)
        or ("not attached" in msg_low and not enabled)
        or ("does not have" in msg_low and not enabled)
    ):
        ok = True
    if ok:
        update_gcp_config(
            root_dir,
            {
                "weekday_schedule_enabled": bool(enabled),
                "last_action": f"SCHEDULE_{'ON' if enabled else 'OFF'}",
                "last_action_jst": _now_jst(),
            },
        )
    invalidate_gcp_status_cache(root_dir)
    return {
        "ok": ok,
        "weekday_schedule_enabled": bool(enabled),
        "detail": (stdout or stderr or "OK")[:300],
    }


def _is_secret_filename(name: str) -> bool:
    low = name.lower()
    return any(tok in low for tok in _SECRET_NAME_TOKENS)


def _extract_desktop_chat_turns(transcript_path: Path, max_turns: int = 80) -> list[dict[str, str]]:
    """Extract redacted user/assistant turns from an Antigravity `transcript.jsonl`."""
    turns: list[dict[str, str]] = []
    try:
        raw_lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    for raw in raw_lines:
        if '"USER_INPUT"' not in raw and '"PLANNER_RESPONSE"' not in raw:
            continue
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        stype = str(obj.get("type") or "")
        src = str(obj.get("source") or "")
        content = str(obj.get("content") or "").strip()
        if not content:
            continue
        if stype == "USER_INPUT" and src == "USER_EXPLICIT":
            if content.startswith("<SYSTEM_MESSAGE>"):
                continue
            role = "user"
        elif stype == "PLANNER_RESPONSE":
            role = "assistant"
        else:
            continue
        turns.append(
            {
                "role": role,
                "ts": str(obj.get("created_at") or ""),
                "text": redact_secrets(content)[:6000],
            }
        )
    return turns[-max_turns:]


def collect_redacted_desktop_chats(
    brain_dir: Path | None = None,
    *,
    max_chats: int = 25,
    max_turns_per_chat: int = 60,
) -> list[dict[str, Any]]:
    """Collect recent desktop Antigravity chats (100% secret-redacted) for GCP mirror sync."""
    bdir = brain_dir or (Path.home() / ".gemini" / "antigravity" / "brain")
    if not bdir.is_dir():
        return []
    candidates: list[tuple[float, Path, Path]] = []
    for sub in bdir.iterdir():
        if not sub.is_dir():
            continue
        tr = sub / ".system_generated" / "logs" / "transcript.jsonl"
        if tr.is_file():
            try:
                candidates.append((tr.stat().st_mtime, sub, tr))
            except OSError:
                continue
    candidates.sort(key=lambda x: x[0], reverse=True)

    exported: list[dict[str, Any]] = []
    for mtime, sub, tr in candidates:
        if len(exported) >= max_chats:
            break
        turns = _extract_desktop_chat_turns(tr, max_turns=max_turns_per_chat)
        if not turns:
            continue
        first_user = next((t["text"] for t in turns if t["role"] == "user"), "")
        title = re.sub(r"\s+", " ", first_user).strip()[:90] or sub.name
        updated_jst = datetime.fromtimestamp(mtime, tz=JST).strftime("%Y-%m-%d %H:%M:%S JST")
        exported.append(
            {
                "conv_id": sub.name,
                "title": title,
                "updated_jst": updated_jst,
                "turn_count": len(turns),
                "turns": turns,
            }
        )
    return exported


def _add_bytes_to_tar(tf: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = int(time.time())
    info.mode = 0o644
    tf.addfile(info, io.BytesIO(data))


def build_safe_project_bundle(
    root_dir: Path,
    out_tar_gz: Path,
    *,
    include_desktop_chats: bool = True,
    brain_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a compact, secret-free `.tar.gz` of project code, docs, tools, non-secret state JSONs, and redacted desktop chats."""
    file_count = 0
    total_bytes = 0
    synced_chat_count = 0
    with tarfile.open(out_tar_gz, "w:gz") as tf:
        for rel_file in _SYNC_TOP_FILES:
            p = root_dir / rel_file
            if p.is_file() and not _is_secret_filename(p.name):
                tf.add(p, arcname=rel_file)
                file_count += 1
                total_bytes += p.stat().st_size

        for rel_dir in _SYNC_TOP_DIRS:
            base = root_dir / rel_dir
            if not base.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(base):
                dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_DIR_NAMES and not d.startswith(".")]
                for fn in filenames:
                    if _is_secret_filename(fn):
                        continue
                    fp = Path(dirpath) / fn
                    rel = fp.relative_to(root_dir).as_posix()
                    try:
                        sz = fp.stat().st_size
                    except OSError:
                        continue
                    if sz > _MAX_DATA_FILE_BYTES:
                        continue
                    tf.add(fp, arcname=rel)
                    file_count += 1
                    total_bytes += sz

        # Top-level non-secret state JSON/JSONL/MD files under data/
        data_dir = root_dir / "data"
        if data_dir.is_dir():
            for fp in sorted(data_dir.iterdir()):
                if not fp.is_file():
                    continue
                if _is_secret_filename(fp.name):
                    continue
                if fp.suffix.lower() not in (".json", ".jsonl", ".md", ".txt", ".csv"):
                    continue
                try:
                    sz = fp.stat().st_size
                except OSError:
                    continue
                if sz > _MAX_DATA_FILE_BYTES:
                    continue
                rel = fp.relative_to(root_dir).as_posix()
                tf.add(fp, arcname=rel)
                file_count += 1
                total_bytes += sz

        # Redacted desktop Antigravity chat archives under data/synced_chats/
        if include_desktop_chats:
            chats = collect_redacted_desktop_chats(brain_dir=brain_dir, max_chats=25, max_turns_per_chat=60)
            index_rows: list[dict[str, Any]] = []
            for ch in chats:
                cid = ch["conv_id"]
                md_lines = [
                    f"# Desktop Antigravity Chat: {ch['title']}",
                    f"- Conversation ID: `{cid}`",
                    f"- Last Updated: {ch['updated_jst']}",
                    f"- Turns: {ch['turn_count']}",
                    "",
                ]
                for t in ch["turns"]:
                    who = "USER" if t["role"] == "user" else "ASSISTANT"
                    md_lines.append(f"## {who} ({t['ts']})")
                    md_lines.append(t["text"])
                    md_lines.append("")
                md_bytes = "\n".join(md_lines).encode("utf-8")
                json_bytes = json.dumps(ch, ensure_ascii=False, indent=2).encode("utf-8")
                _add_bytes_to_tar(tf, f"data/synced_chats/{cid}.md", md_bytes)
                _add_bytes_to_tar(tf, f"data/synced_chats/{cid}.json", json_bytes)
                file_count += 2
                total_bytes += len(md_bytes) + len(json_bytes)
                synced_chat_count += 1
                index_rows.append(
                    {
                        "conv_id": cid,
                        "title": ch["title"],
                        "updated_jst": ch["updated_jst"],
                        "turn_count": ch["turn_count"],
                        "md_path": f"data/synced_chats/{cid}.md",
                    }
                )
            if index_rows:
                idx_bytes = json.dumps(
                    {"synced_jst": _now_jst(), "chats": index_rows},
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                _add_bytes_to_tar(tf, "data/synced_chats/index.json", idx_bytes)
                file_count += 1
                total_bytes += len(idx_bytes)

    return {
        "bundle_path": str(out_tar_gz),
        "file_count": file_count,
        "synced_chats": synced_chat_count,
        "raw_bytes": total_bytes,
        "archive_bytes": out_tar_gz.stat().st_size if out_tar_gz.is_file() else 0,
    }


def _ssh_extra_flags(is_scp: bool = False) -> list[str]:
    # Windows gcloud uses PuTTY (plink/pscp), which does not accept OpenSSH `-o ConnectTimeout=...`.
    if os.name == "nt":
        return []
    flag = "--scp-flag" if is_scp else "--ssh-flag"
    return [f"{flag}=-o ConnectTimeout=12"]


def _is_valid_https_url(s: str) -> bool:
    return bool(s.startswith("https://") and "." in s[8:] and " " not in s)


def fetch_remote_tunnel_url(root_dir: Path) -> str:
    """Read the live Cloudflare HTTPS URL (Named Tunnel or Quick Tunnel) from the running GCP VM."""
    cfg = load_gcp_config(root_dir)
    remote_root = str(cfg.get("remote_root") or "/opt/crypto-bot")
    ok, stdout, _ = _run_gcloud(
        [
            "compute",
            "ssh",
            str(cfg["instance_name"]),
            f"--zone={cfg['zone']}",
            f"--project={cfg['project_id']}",
            *_account_args(cfg),
            *_ssh_extra_flags(is_scp=False),
            "--command",
            f"cat {remote_root}/logs/gcp_remote_tunnel_url.txt 2>/dev/null || true",
        ],
        timeout=25,
    )
    if ok:
        for line in stdout.splitlines():
            s = line.strip()
            if _is_valid_https_url(s):
                update_gcp_config(root_dir, {"remote_tunnel_url": s})
                return s
    return str(cfg.get("remote_tunnel_url") or "")


def sync_project_to_gcp_vm(
    root_dir: Path,
    *,
    restart_console: bool = False,
) -> dict[str, Any]:
    """Sync secret-free project code, Wiki, tools, and state JSONs to the running GCP VM."""
    cfg = load_gcp_config(root_dir)
    st = get_gcp_vm_status(root_dir, force_refresh=True, query_cloud=True)
    if not st.get("running"):
        return {
            "ok": False,
            "error": f"VM is not running (status={st.get('status')})",
            "status": st.get("status"),
        }

    remote_root = str(cfg.get("remote_root") or "/opt/crypto-bot")
    with tempfile.TemporaryDirectory(prefix="gcp_sync_") as tmpdir:
        bundle_path = Path(tmpdir) / "crypto_bot_sync.tar.gz"
        stats = build_safe_project_bundle(root_dir, bundle_path)

        ok_scp, out_scp, err_scp = _run_gcloud(
            [
                "compute",
                "scp",
                str(bundle_path),
                f"{cfg['instance_name']}:/tmp/crypto_bot_sync.tar.gz",
                f"--zone={cfg['zone']}",
                f"--project={cfg['project_id']}",
                *_account_args(cfg),
                *_ssh_extra_flags(is_scp=True),
            ],
            timeout=90,
        )
        if not ok_scp:
            return {
                "ok": False,
                "error": f"scp failed: {(err_scp or out_scp)[:240]}",
                **stats,
            }

    restart_cmd = "sudo systemctl restart crypto-bot-remote-console.service || true;" if restart_console else ""
    remote_cmd = (
        f"sudo mkdir -p {remote_root} && "
        f"sudo chown -R $(whoami):$(whoami) {remote_root} && "
        f"tar -xzf /tmp/crypto_bot_sync.tar.gz -C {remote_root} && "
        f"rm -f /tmp/crypto_bot_sync.tar.gz && "
        f"sed -i 's/\\r$//' {remote_root}/tools/colab-g4-glm53/*.sh {remote_root}/scripts/*.sh 2>/dev/null || true && "
        f"chmod +x {remote_root}/tools/colab-g4-glm53/*.sh {remote_root}/scripts/*.sh 2>/dev/null || true; "
        f"{restart_cmd} "
        f"cat {remote_root}/logs/gcp_remote_tunnel_url.txt 2>/dev/null || true"
    )
    ok_ssh, out_ssh, err_ssh = _run_gcloud(
        [
            "compute",
            "ssh",
            str(cfg["instance_name"]),
            f"--zone={cfg['zone']}",
            f"--project={cfg['project_id']}",
            *_account_args(cfg),
            *_ssh_extra_flags(is_scp=False),
            "--command",
            remote_cmd,
        ],
        timeout=90,
    )
    if not ok_ssh:
        return {
            "ok": False,
            "error": f"remote extract failed: {(err_ssh or out_ssh)[:240]}",
            **stats,
        }

    tunnel_url = str(cfg.get("remote_tunnel_url") or "")
    for line in out_ssh.splitlines():
        s = line.strip()
        if _is_valid_https_url(s):
            tunnel_url = s
            break

    now_s = _now_jst()
    update_gcp_config(
        root_dir,
        {
            "remote_tunnel_url": tunnel_url,
            "last_sync_jst": now_s,
            "last_sync_files": int(stats["file_count"]),
            "last_sync_bytes": int(stats["archive_bytes"]),
            "last_action": "SYNC_OK",
            "last_action_jst": now_s,
        },
    )
    return {
        "ok": True,
        "synced_jst": now_s,
        "remote_tunnel_url": tunnel_url,
        **stats,
    }
