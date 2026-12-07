"""Airdrop Automation Research Catalog, State Persistence & Deterministic Scoring.

Strictly isolated from live trading capital ledgers (`data/lighter_*`).
Stores airdrop/points monetization strategies researched jointly with Claude Opus & Antigravity,
and persists user status, priority, and notes to `data/airdrop_state.json`.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))

CATALOG_FILE = "airdrop_catalog.json"
STATE_FILE = "airdrop_state.json"

VALID_STATUSES: tuple[str, ...] = (
    "RESEARCH",
    "SHORTLIST",
    "DRY_RUN",
    "PILOT_LIVE",
    "SCALING",
    "PAUSED",
    "REJECTED",
)

STATUS_LABELS_JA: dict[str, str] = {
    "RESEARCH": "調査済",
    "SHORTLIST": "有力候補",
    "DRY_RUN": "ドライラン検証",
    "PILOT_LIVE": "少額実運用",
    "SCALING": "拡大中",
    "PAUSED": "一時停止",
    "REJECTED": "見送り",
}

INFRA_REUSE_VALUES: tuple[str, ...] = (
    "既存6社DEX即活用",
    "一部流用可",
    "新規構築",
)

_IO_LOCK = threading.RLock()


def now_jst_str() -> str:
    """Return current JST timestamp string."""
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _atomic_write_json(path: Path, data: Any) -> None:
    with _IO_LOCK:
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
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def compute_airdrop_score(idea: dict[str, Any]) -> float:
    """Compute a deterministic 0-100 viability score for an airdrop automation strategy."""
    auto_pct = max(0.0, min(100.0, float(idea.get("automation_pct") or 50.0)))
    min_cap = max(0.0, float(idea.get("min_capital_usd") or 1000.0))
    diff = max(1.0, min(5.0, float(idea.get("difficulty_1to5") or 3.0)))
    apy = max(0.0, float(idea.get("expected_apy_pct_est") or 0.0))
    risk = str(idea.get("risk_level") or "MEDIUM").upper()
    infra = str(idea.get("infra_reuse") or "新規構築")

    # Sub-scores (100 max): automation 24 + infra 20 + risk 18 + capital 14 + difficulty 12 + return 12
    s_auto = (auto_pct / 100.0) * 24.0
    infra_map = {
        "既存6社DEX即活用": 20.0,
        "一部流用可": 13.0,
        "新規構築": 6.0,
    }
    s_infra = infra_map.get(infra, 6.0)

    risk_map = {"LOW": 18.0, "MEDIUM": 11.0, "HIGH": 3.0}
    s_risk = risk_map.get(risk, 8.0)

    # Lower capital requirement scores higher (<= $300 -> 14, >= $3000 -> 4)
    s_cap = max(4.0, 14.0 - max(0.0, min_cap - 300.0) / 2700.0 * 10.0)
    # Lower implementation difficulty scores higher (1 -> 12, 5 -> 2)
    s_diff = max(2.0, 12.0 - (diff - 1.0) * 2.5)
    # Expected yield or non-capital defensive/SaaS value
    if apy > 0.0:
        s_ret = min(12.0, (apy / 30.0) * 12.0)
    else:
        s_ret = 10.0 if risk == "LOW" else 6.0

    total = s_auto + s_infra + s_risk + s_cap + s_diff + s_ret
    return round(max(0.0, min(100.0, total)), 1)


def load_airdrop_catalog(root_dir: Path) -> dict[str, Any]:
    """Load the static/curated airdrop strategy catalog JSON."""
    p = root_dir / "data" / CATALOG_FILE
    data = _read_json(p, {})
    if not isinstance(data, dict):
        return {"meta": {}, "ideas": [], "guardrails": []}
    return data


def save_airdrop_catalog(root_dir: Path, catalog: dict[str, Any]) -> None:
    """Atomically persist the airdrop strategy catalog JSON."""
    p = root_dir / "data" / CATALOG_FILE
    with _IO_LOCK:
        _atomic_write_json(p, catalog)


def load_airdrop_state(root_dir: Path) -> dict[str, dict[str, Any]]:
    """Load user-saved per-idea status, priority, and notes."""
    p = root_dir / "data" / STATE_FILE
    data = _read_json(p, {})
    return data if isinstance(data, dict) else {}


def update_airdrop_state(
    root_dir: Path,
    idea_id: str,
    *,
    status: str | None = None,
    priority: int | None = None,
    notes: str | None = None,
) -> dict[str, Any]:
    """Validate and atomically update user workflow state for a single airdrop idea."""
    aid = str(idea_id or "").strip()
    if not aid:
        raise ValueError("idea_id is required")

    p = root_dir / "data" / STATE_FILE
    with _IO_LOCK:
        st = _read_json(p, {})
        if not isinstance(st, dict):
            st = {}
        rec = dict(st.get(aid) or {})
        if status is not None:
            s_up = str(status).strip().upper()
            if s_up not in VALID_STATUSES:
                raise ValueError(f"Invalid status: {status}")
            rec["status"] = s_up
        if priority is not None:
            rec["priority"] = max(1, min(5, int(priority)))
        if notes is not None:
            rec["notes"] = str(notes).strip()[:500]
        rec["updated_at_jst"] = now_jst_str()
        st[aid] = rec
        _atomic_write_json(p, st)
        return rec


def load_merged_airdrops(root_dir: Path) -> dict[str, Any]:
    """Merge catalog ideas with persisted user state, compute scores, and summarize KPIs."""
    cat = load_airdrop_catalog(root_dir)
    st = load_airdrop_state(root_dir)
    raw_ideas = list(cat.get("ideas") or [])

    merged: list[dict[str, Any]] = []
    cat_counts: dict[str, int] = {}
    for item in raw_ideas:
        if not isinstance(item, dict):
            continue
        aid = str(item.get("id") or "").strip()
        if not aid:
            continue
        row = dict(item)
        u = st.get(aid) or {}
        row["status"] = str(u.get("status") or row.get("default_status") or "RESEARCH").upper()
        if row["status"] not in VALID_STATUSES:
            row["status"] = "RESEARCH"
        row["priority"] = int(u.get("priority") or row.get("default_priority") or 3)
        row["notes"] = str(u.get("notes") or "")
        row["updated_at_jst"] = str(u.get("updated_at_jst") or "")
        row["composite_score"] = compute_airdrop_score(row)
        merged.append(row)

        cname = str(row.get("category") or "その他")
        cat_counts[cname] = cat_counts.get(cname, 0) + 1

    merged.sort(key=lambda x: (-float(x["composite_score"]), -int(x["priority"]), str(x["id"])))

    categories = list(cat_counts.items())
    n_ideas = len(merged)
    avg_auto = round(sum(float(x.get("automation_pct") or 0.0) for x in merged) / n_ideas, 1) if n_ideas else 0.0
    top_score = float(merged[0]["composite_score"]) if merged else 0.0
    reuse_6dex = sum(1 for x in merged if x.get("infra_reuse") == "既存6社DEX即活用")
    partial_reuse = sum(1 for x in merged if x.get("infra_reuse") == "一部流用可")
    active_cnt = sum(1 for x in merged if x.get("status") in ("SHORTLIST", "DRY_RUN", "PILOT_LIVE", "SCALING"))
    low_risk_cnt = sum(1 for x in merged if str(x.get("risk_level") or "").upper() == "LOW")

    return {
        "meta": cat.get("meta") or {},
        "opus_overview": str(cat.get("opus_overview") or ""),
        "antigravity_overview": str(cat.get("antigravity_overview") or ""),
        "guardrails": list(cat.get("guardrails") or []),
        "categories": categories,
        "ideas": merged,
        "kpis": {
            "total_ideas": n_ideas,
            "category_count": len(categories),
            "top_score": top_score,
            "avg_automation_pct": avg_auto,
            "reuse_6dex_count": reuse_6dex,
            "partial_reuse_count": partial_reuse,
            "shortlist_or_active_count": active_cnt,
            "low_risk_count": low_risk_cnt,
        },
    }
