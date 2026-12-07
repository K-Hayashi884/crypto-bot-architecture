"""Configuration, CU Usage Ledger, and Proposal Persistence for Colab G4 + GLM-5.3-Flash.

All state files reside under `data/` and are isolated from live trading capital ledgers.
"""
from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))

CONFIG_FILE = "colab_glm_config.json"
USAGE_FILE = "colab_glm_usage.json"
RUNS_FILE = "colab_glm_runs.jsonl"
IMPROVEMENTS_FILE = "colab_glm_improvements.json"
MARGIN_PROPOSALS_FILE = "colab_glm_margin_proposals.json"
LIVE_STATUS_FILE = "colab_glm_live_status.json"
STOP_REQUEST_FILE = "colab_glm_stop_request.json"
GATE_STREAKS_FILE = "colab_glm_gate_streaks.json"

VALID_QUANT_TIERS: tuple[str, ...] = ("2.51", "3.05", "4.05")
VALID_CONTEXT_LENGTHS: tuple[int, ...] = (131072, 262144)
VALID_IMPROVEMENT_STATUSES: tuple[str, ...] = (
    "PROPOSED",
    "VERIFIED_PATCH",
    "APPLIED",
    "DEFERRED",
    "REJECTED",
)

IMPROVEMENT_STATUS_LABELS_JA: dict[str, str] = {
    "PROPOSED": "提案中",
    "VERIFIED_PATCH": "隔離検証済",
    "APPLIED": "適用済",
    "DEFERRED": "保留",
    "REJECTED": "却下",
}

DEFAULT_FOCUS_ROTATION: list[str] = [
    "自社マイクロSaaS・自動課金Webツール（個人完結）",
    "デジタル商品・OSS/MCP/自動化テンプレート販売（BOOTH/Gumroad等）",
    "ローカルGPU・Colab計算資源を活用した自己完結ストック型コンテンツ生成",
    "規約順守Perp DEXポイント・構造的利回り（個人運用・非Sybil）",
    "公開データ・API活用の自動ニッチ情報サービス/監視ツール（個人運営）",
    "開発者向けChrome拡張・CLI・自動化スクリプトの買い切り/サブスク販売",
    "日本語技術ナレッジ・AI自動生成素材のストック型デジタル販売",
    "価格差・公開データ自動監視による自己完結型リサーチ・比較ツール",
]

DEFAULT_CONFIG: dict[str, Any] = {
    "session_name": "glm53",
    "local_port": 18100,
    "base_url": "http://127.0.0.1:18100/v1",
    "api_key": "sk-local",
    "quant_tier": "2.51",
    "context_length": 131072,
    "cu_burn_rate_per_hour": 10.05,
    "monthly_cu_cap": 300.0,
    "min_remaining_cu_reserve": 700.0,
    "max_session_minutes": 45,
    "cycle_pause_seconds": 15,
    "continuous_mode": True,
    "parallel_tracks": True,
    "allow_scheduled_billing": False,
    "auto_stop_after_burst": True,
    "reuse_existing_endpoint": True,
    "tracks": {
        "crypto_alpha": {
            "enabled": True,
            "strategies_per_burst": 1,
            "timeframes": ["15m", "30m", "1h", "4h"],
            "escalate_to_gemini": True,
        },
        "margin_research": {
            "enabled": True,
            "ideas_per_burst": 4,
            "auto_merge_ventures": True,
            "min_merge_score": 78.0,
            "run_every_n_cycles": 1,
            "max_auto_merged_ventures": 40,
            "focus_index": 0,
            "focus_rotation": list(DEFAULT_FOCUS_ROTATION),
        },
        "self_improvement": {
            "enabled": True,
            "proposals_per_burst": 3,
            "sandbox_worktree_verify": True,
            "max_files_per_audit": 6,
            "run_every_n_cycles": 1,
            "module_rotation_index": 0,
        },
    },
    "updated_at_jst": "",
}

_IO_LOCK = threading.Lock()


def now_jst_str() -> str:
    """Return current JST timestamp formatted as `YYYY-MM-DD HH:MM:SS JST`."""
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def current_month_key() -> str:
    """Return current JST year-month key (`YYYY-MM`)."""
    return datetime.now(JST).strftime("%Y-%m")


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return copy.deepcopy(default)
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return copy.deepcopy(default)


def _deep_merge_defaults(defaults: dict[str, Any], raw: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(defaults)
    for key, val in raw.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_defaults(merged[key], val)
        else:
            merged[key] = val
    return merged


def _normalize_config(cfg: dict[str, Any]) -> dict[str, Any]:
    tier = str(cfg.get("quant_tier") or "2.51").strip()
    if tier not in VALID_QUANT_TIERS:
        tier = "2.51"
    cfg["quant_tier"] = tier

    try:
        ctx = int(cfg.get("context_length") or 131072)
    except (TypeError, ValueError):
        ctx = 131072
    if ctx not in VALID_CONTEXT_LENGTHS:
        ctx = 131072
    cfg["context_length"] = ctx

    try:
        port = int(cfg.get("local_port") or 18100)
    except (TypeError, ValueError):
        port = 18100
    port = max(1024, min(65535, port))
    cfg["local_port"] = port

    if not str(cfg.get("base_url") or "").strip():
        cfg["base_url"] = f"http://127.0.0.1:{port}/v1"

    cfg["session_name"] = str(cfg.get("session_name") or "glm53").strip() or "glm53"
    cfg["api_key"] = str(cfg.get("api_key") or "sk-local").strip() or "sk-local"
    cfg["cu_burn_rate_per_hour"] = max(0.1, float(cfg.get("cu_burn_rate_per_hour") or 10.05))
    cfg["monthly_cu_cap"] = max(0.0, float(cfg.get("monthly_cu_cap") if cfg.get("monthly_cu_cap") is not None else 300.0))
    cfg["min_remaining_cu_reserve"] = max(
        0.0, float(cfg.get("min_remaining_cu_reserve") if cfg.get("min_remaining_cu_reserve") is not None else 700.0)
    )
    cfg["max_session_minutes"] = max(5, min(240, int(cfg.get("max_session_minutes") or 45)))
    cfg["cycle_pause_seconds"] = max(2, min(600, int(cfg.get("cycle_pause_seconds") or 15)))
    cfg["continuous_mode"] = bool(cfg.get("continuous_mode", True))
    cfg["parallel_tracks"] = bool(cfg.get("parallel_tracks", True))
    cfg["allow_scheduled_billing"] = bool(cfg.get("allow_scheduled_billing", False))
    cfg["auto_stop_after_burst"] = bool(cfg.get("auto_stop_after_burst", True))
    cfg["reuse_existing_endpoint"] = bool(cfg.get("reuse_existing_endpoint", True))

    tracks = cfg.setdefault("tracks", {})
    ca = tracks.setdefault("crypto_alpha", {})
    ca["enabled"] = bool(ca.get("enabled", True))
    ca["strategies_per_burst"] = max(1, min(8, int(ca.get("strategies_per_burst") or 1)))
    tfs = [str(x).strip().lower() for x in (ca.get("timeframes") or ["15m", "30m", "1h", "4h"]) if str(x).strip()]
    ca["timeframes"] = tfs or ["15m", "30m", "1h", "4h"]
    ca["escalate_to_gemini"] = bool(ca.get("escalate_to_gemini", True))

    mr = tracks.setdefault("margin_research", {})
    mr["enabled"] = bool(mr.get("enabled", True))
    mr["ideas_per_burst"] = max(1, min(10, int(mr.get("ideas_per_burst") or 4)))
    mr["auto_merge_ventures"] = bool(mr.get("auto_merge_ventures", True))
    mr["min_merge_score"] = max(0.0, min(100.0, float(mr.get("min_merge_score") or 78.0)))
    mr["run_every_n_cycles"] = max(1, min(20, int(mr.get("run_every_n_cycles") or 1)))
    mr["max_auto_merged_ventures"] = max(0, min(200, int(mr.get("max_auto_merged_ventures") if mr.get("max_auto_merged_ventures") is not None else 40)))
    mr["focus_index"] = max(0, int(mr.get("focus_index") or 0))
    rot = [str(x).strip() for x in (mr.get("focus_rotation") or DEFAULT_FOCUS_ROTATION) if str(x).strip()]
    mr["focus_rotation"] = rot or list(DEFAULT_FOCUS_ROTATION)

    si = tracks.setdefault("self_improvement", {})
    si["enabled"] = bool(si.get("enabled", True))
    si["proposals_per_burst"] = max(1, min(8, int(si.get("proposals_per_burst") or 3)))
    si["sandbox_worktree_verify"] = bool(si.get("sandbox_worktree_verify", True))
    si["max_files_per_audit"] = max(1, min(12, int(si.get("max_files_per_audit") or 6)))
    si["run_every_n_cycles"] = max(1, min(20, int(si.get("run_every_n_cycles") or 1)))
    si["module_rotation_index"] = max(0, int(si.get("module_rotation_index") or 0))
    return cfg


def load_config(root_dir: Path) -> dict[str, Any]:
    """Load `data/colab_glm_config.json` merged with defaults."""
    p = root_dir / "data" / CONFIG_FILE
    raw = _read_json(p, DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        raw = {}
    return _normalize_config(_deep_merge_defaults(DEFAULT_CONFIG, raw))


def save_config(root_dir: Path, cfg: dict[str, Any]) -> dict[str, Any]:
    """Normalize and atomically persist `data/colab_glm_config.json`."""
    normalized = _normalize_config(_deep_merge_defaults(DEFAULT_CONFIG, cfg))
    normalized["updated_at_jst"] = now_jst_str()
    with _IO_LOCK:
        _atomic_write_json(root_dir / "data" / CONFIG_FILE, normalized)
    return normalized


def update_config(root_dir: Path, updates: dict[str, Any]) -> dict[str, Any]:
    """Patch selected top-level or `tracks` fields and persist."""
    current = load_config(root_dir)
    merged = _deep_merge_defaults(current, updates)
    return save_config(root_dir, merged)


def load_usage(root_dir: Path) -> dict[str, Any]:
    """Load CU usage ledger from `data/colab_glm_usage.json`."""
    p = root_dir / "data" / USAGE_FILE
    default = {
        "spent_by_month_cu": {},
        "sessions": [],
        "total_cu_spent": 0.0,
        "updated_at_jst": "",
    }
    raw = _read_json(p, default)
    if not isinstance(raw, dict):
        raw = copy.deepcopy(default)
    raw.setdefault("spent_by_month_cu", {})
    raw.setdefault("sessions", [])
    raw.setdefault("total_cu_spent", 0.0)
    raw.setdefault("updated_at_jst", "")
    return raw


def record_cu_usage(
    root_dir: Path,
    minutes_elapsed: float,
    burn_rate_per_hour: float,
    session_name: str,
    reason: str = "burst_complete",
) -> dict[str, Any]:
    """Record Compute Unit consumption for a Colab G4 session."""
    mins = max(0.0, float(minutes_elapsed))
    rate = max(0.0, float(burn_rate_per_hour))
    cu_delta = round((mins / 60.0) * rate, 3)
    month_key = current_month_key()
    with _IO_LOCK:
        usage = load_usage(root_dir)
        by_m = dict(usage.get("spent_by_month_cu") or {})
        by_m[month_key] = round(float(by_m.get(month_key) or 0.0) + cu_delta, 3)
        usage["spent_by_month_cu"] = by_m
        usage["total_cu_spent"] = round(float(usage.get("total_cu_spent") or 0.0) + cu_delta, 3)
        sessions = list(usage.get("sessions") or [])
        sessions.append(
            {
                "ts_jst": now_jst_str(),
                "month": month_key,
                "session_name": str(session_name),
                "minutes_elapsed": round(mins, 2),
                "burn_rate_per_hour": rate,
                "cu_estimated": cu_delta,
                "reason": str(reason),
            }
        )
        usage["sessions"] = sessions[-100:]
        usage["updated_at_jst"] = now_jst_str()
        _atomic_write_json(root_dir / "data" / USAGE_FILE, usage)
    return usage


def append_run(root_dir: Path, rec: dict[str, Any]) -> None:
    """Append one burst execution summary to `data/colab_glm_runs.jsonl`."""
    p = root_dir / "data" / RUNS_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    with _IO_LOCK:
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_recent_runs(root_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    """Load most recent burst runs (newest first)."""
    p = root_dir / "data" / RUNS_FILE
    if not p.exists():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue
    except Exception:
        return []
    return list(reversed(rows[-limit:]))


def load_improvements(root_dir: Path) -> list[dict[str, Any]]:
    """Load self-improvement proposals from `data/colab_glm_improvements.json`."""
    p = root_dir / "data" / IMPROVEMENTS_FILE
    raw = _read_json(p, {"proposals": []})
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        items = raw.get("proposals")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


def save_improvements(root_dir: Path, items: list[dict[str, Any]]) -> None:
    """Atomically persist self-improvement proposals."""
    payload = {"updated_at_jst": now_jst_str(), "proposals": items[:200]}
    with _IO_LOCK:
        _atomic_write_json(root_dir / "data" / IMPROVEMENTS_FILE, payload)


def update_improvement_status(
    root_dir: Path,
    prop_id: str,
    status: str | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Update status/notes for one self-improvement proposal."""
    pid = str(prop_id or "").strip()
    if not pid:
        raise ValueError("proposal_id is required")
    items = load_improvements(root_dir)
    target: dict[str, Any] | None = None
    for row in items:
        if str(row.get("proposal_id") or "") == pid:
            target = row
            break
    if target is None:
        raise ValueError(f"Unknown proposal_id: {pid}")
    if status is not None:
        st = str(status).strip().upper()
        if st not in VALID_IMPROVEMENT_STATUSES:
            raise ValueError(f"Invalid status: {st}")
        target["status"] = st
    if notes is not None:
        target["user_notes"] = str(notes)[:1500]
    target["updated_at_jst"] = now_jst_str()
    save_improvements(root_dir, items)
    return target


def load_margin_proposals(root_dir: Path) -> list[dict[str, Any]]:
    """Load non-crypto/airdrop margin proposals discovered by GLM."""
    p = root_dir / "data" / MARGIN_PROPOSALS_FILE
    raw = _read_json(p, {"proposals": []})
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, dict)]
    if isinstance(raw, dict):
        items = raw.get("proposals")
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


def save_margin_proposals(root_dir: Path, items: list[dict[str, Any]]) -> None:
    """Atomically persist GLM margin discoveries."""
    payload = {"updated_at_jst": now_jst_str(), "proposals": items[:300]}
    with _IO_LOCK:
        _atomic_write_json(root_dir / "data" / MARGIN_PROPOSALS_FILE, payload)


def load_live_status(root_dir: Path) -> dict[str, Any]:
    """Load current continuous-loop live status from `data/colab_glm_live_status.json`."""
    raw = _read_json(root_dir / "data" / LIVE_STATUS_FILE, {})
    return raw if isinstance(raw, dict) else {}


def save_live_status(root_dir: Path, status_data: dict[str, Any]) -> None:
    """Atomically persist continuous-loop live status."""
    payload = dict(status_data)
    payload["updated_at_jst"] = now_jst_str()
    with _IO_LOCK:
        _atomic_write_json(root_dir / "data" / LIVE_STATUS_FILE, payload)


def request_stop_flag(root_dir: Path, reason: str = "manual") -> None:
    """Write stop request flag so any running continuous loop exits cleanly."""
    with _IO_LOCK:
        _atomic_write_json(
            root_dir / "data" / STOP_REQUEST_FILE,
            {"stop": True, "reason": str(reason), "requested_at_jst": now_jst_str()},
        )


def clear_stop_flag(root_dir: Path) -> None:
    """Remove any prior stop request flag before starting a new continuous loop."""
    p = root_dir / "data" / STOP_REQUEST_FILE
    with _IO_LOCK:
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def is_stop_requested(root_dir: Path) -> bool:
    """Return True when a stop flag file exists with `stop=True`."""
    p = root_dir / "data" / STOP_REQUEST_FILE
    if not p.is_file():
        return False
    raw = _read_json(p, {})
    return bool(isinstance(raw, dict) and raw.get("stop"))


_OPS_PROPOSAL_LOCK = threading.Lock()


def safe_upsert_ops_proposal(
    root_dir: Path,
    *,
    prop_id: str,
    title: str,
    detail: str,
    category: str = "SCALE_UP",
) -> None:
    """Thread-safe wrapper around `upsert_ops_proposal` for parallel track execution."""
    from crypto_bot.execution.lighter_pool import upsert_ops_proposal

    with _OPS_PROPOSAL_LOCK:
        upsert_ops_proposal(
            root_dir,
            prop_id=prop_id,
            title=title,
            detail=detail,
            category=category,
        )


def record_gate_failure_streaks(root_dir: Path, gate_failures: dict[str, int]) -> dict[str, Any]:
    """Update and atomically persist consecutive gate failure streaks to `data/colab_glm_gate_streaks.json`."""
    p = root_dir / "data" / GATE_STREAKS_FILE
    with _IO_LOCK:
        existing = _read_json(p, {})
        payload: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
        prev_raw = payload.get("streaks")
        prev_streaks: dict[str, int] = {}
        if isinstance(prev_raw, dict):
            for k, v in prev_raw.items():
                try:
                    prev_streaks[str(k)] = max(0, int(v))
                except (TypeError, ValueError):
                    prev_streaks[str(k)] = 0

        normalized_failures: dict[str, int] = {}
        for k, v in (gate_failures or {}).items():
            try:
                normalized_failures[str(k)] = max(0, int(v))
            except (TypeError, ValueError):
                normalized_failures[str(k)] = 0

        all_gates = set(prev_streaks.keys()) | set(normalized_failures.keys())
        new_streaks: dict[str, int] = {}
        for gate in sorted(all_gates):
            if normalized_failures.get(gate, 0) > 0:
                new_streaks[gate] = prev_streaks.get(gate, 0) + 1
            else:
                new_streaks[gate] = 0

        payload["streaks"] = new_streaks
        payload["last_failures"] = normalized_failures
        payload["snapshot_jst"] = now_jst_str()
        _atomic_write_json(p, payload)
    return payload


