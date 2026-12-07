"""Dedicated Colab G4 + GLM-5.3-Flash Autonomous Lab Dashboard Page (`/glm-lab`).

Uniform 1140px dark monochrome UI matching `/`, `/airdrops`, and `/ventures` (ZERO emojis),
displaying:
  - 4 KPI cards (Colab G4 Endpoint & Session, Monthly CU Budget, 3-Track Output Totals, Billing Guardrails)
  - Windows / google-colab-cli / Git Bash / SSH Key / OAuth Readiness Checklist
  - CSRF-protected Config Form, Zero-CU Dry-Run Launcher, and Emergency Stop Colab G4 Button
  - Track A (Crypto Perp 9-Gate GLM Explorations), Track B (Margin / Ventures Discoveries),
    Track C (Self-Improvement Proposals + Worktree Verification Status + Inline Status/Memo Form)
  - Recent Burst Execution Log & Plain-Japanese Technical Glossary
"""
from __future__ import annotations

import html
import json
import threading
import time
from pathlib import Path
from typing import Any

from crypto_bot.colab_glm.colab_manager import inspect_environment
from crypto_bot.colab_glm.gcp_remote_manager import get_gcp_vm_status
from crypto_bot.colab_glm.config import (
    IMPROVEMENT_STATUS_LABELS_JA,
    VALID_CONTEXT_LENGTHS,
    VALID_IMPROVEMENT_STATUSES,
    VALID_QUANT_TIERS,
    load_config,
    load_improvements,
    load_live_status,
    load_margin_proposals,
    load_recent_runs,
)

_ENV_CACHE_LOCK = threading.Lock()
_ENV_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ENV_REFRESHING: set[str] = set()
_ENV_CACHE_TTL_SEC = 60.0


def _disk_env_cache_path(root_dir: Path) -> Path:
    return root_dir / "data" / "api_cache" / "glm_lab_env_cache.json"


def _save_disk_env_cache(root_dir: Path, env: dict[str, Any], ts_wall: float) -> None:
    p = _disk_env_cache_path(root_dir)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f"{p.stem}.{threading.get_ident()}.tmp")
        tmp.write_text(
            json.dumps({"ts_wall": ts_wall, "env": env}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(p)
    except Exception:
        pass


def _load_disk_env_cache(root_dir: Path) -> tuple[float, dict[str, Any]] | None:
    p = _disk_env_cache_path(root_dir)
    if not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        env = obj.get("env")
        if isinstance(env, dict):
            age = max(0.0, time.time() - float(obj.get("ts_wall") or 0.0))
            return time.monotonic() - age, env
    except Exception:
        pass
    return None


def _refresh_env_sync(root_dir: Path, cfg: dict[str, Any], root_s: str) -> dict[str, Any]:
    env = inspect_environment(root_dir, cfg, query_colab=True)
    now_m = time.monotonic()
    with _ENV_CACHE_LOCK:
        _ENV_CACHE[root_s] = (now_m, dict(env))
    _save_disk_env_cache(root_dir, env, time.time())
    return env


def _trigger_env_bg_refresh(root_dir: Path, cfg: dict[str, Any], root_s: str) -> None:
    with _ENV_CACHE_LOCK:
        if root_s in _ENV_REFRESHING:
            return
        _ENV_REFRESHING.add(root_s)

    def _worker() -> None:
        try:
            _refresh_env_sync(root_dir, cfg, root_s)
        except Exception:
            pass
        finally:
            with _ENV_CACHE_LOCK:
                _ENV_REFRESHING.discard(root_s)

    threading.Thread(target=_worker, daemon=True, name="glm-env-swr").start()


def _get_cached_env(root_dir: Path, cfg: dict[str, Any], *, force_refresh: bool = False, query_colab: bool = True) -> dict[str, Any]:
    if not query_colab:
        return inspect_environment(root_dir, cfg, query_colab=False)
    now = time.monotonic()
    root_s = str(root_dir.resolve())
    if not force_refresh:
        cached_entry: tuple[float, dict[str, Any]] | None = None
        with _ENV_CACHE_LOCK:
            cached_entry = _ENV_CACHE.get(root_s)
        if cached_entry is None:
            disk_entry = _load_disk_env_cache(root_dir)
            if disk_entry is not None:
                with _ENV_CACHE_LOCK:
                    _ENV_CACHE[root_s] = disk_entry
                cached_entry = disk_entry
        if cached_entry is not None:
            ts_m, env_data = cached_entry
            if (now - ts_m) >= _ENV_CACHE_TTL_SEC:
                _trigger_env_bg_refresh(root_dir, cfg, root_s)
            return dict(env_data)
    return _refresh_env_sync(root_dir, cfg, root_s)


def _load_glm_crypto_history(root_dir: Path, limit: int = 25) -> list[dict[str, Any]]:
    p = root_dir / "data" / "research_loop_history.jsonl"
    if not p.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                obj = json.loads(s)
                if isinstance(obj, dict) and str(obj.get("author") or "").lower() == "glm":
                    rows.append(obj)
            except Exception:
                continue
    except Exception:
        return []
    return list(reversed(rows[-limit:]))


def load_glm_lab_snapshot(
    root_dir: Path,
    *,
    force_refresh: bool = False,
    query_colab: bool = True,
) -> dict[str, Any]:
    """Return full JSON-serializable state for `/glm-lab` and `/api/glm-lab/status`."""
    cfg = load_config(root_dir)
    env = _get_cached_env(root_dir, cfg, force_refresh=force_refresh, query_colab=query_colab)
    crypto_runs = _load_glm_crypto_history(root_dir, limit=25)
    margin_props = load_margin_proposals(root_dir)
    improvements = load_improvements(root_dir)
    burst_runs = load_recent_runs(root_dir, limit=20)
    live_status = load_live_status(root_dir)
    gcp_vm = get_gcp_vm_status(root_dir, force_refresh=force_refresh, query_cloud=query_colab)
    return {
        "config": cfg,
        "env": env,
        "live_status": live_status,
        "gcp_vm": gcp_vm,
        "crypto_runs": crypto_runs,
        "margin_proposals": margin_props,
        "improvements": improvements,
        "burst_runs": burst_runs,
    }


def _bool_badge(ok: bool, yes_lbl: str = "OK", no_lbl: str = "未設定") -> str:
    if ok:
        return f'<span class="badge long">{html.escape(yes_lbl)}</span>'
    return f'<span class="badge short">{html.escape(no_lbl)}</span>'


def _imp_status_badge(status: str) -> str:
    st = str(status or "PROPOSED").upper()
    lbl = IMPROVEMENT_STATUS_LABELS_JA.get(st, st)
    cls_map = {
        "PROPOSED": "v4h",
        "VERIFIED_PATCH": "vverified",
        "APPLIED": "long",
        "DEFERRED": "vwick",
        "REJECTED": "short",
    }
    return f'<span class="badge {cls_map.get(st, "v4h")}">{html.escape(lbl)}</span>'


def _tier_badge(tier: str) -> str:
    t = str(tier or "PROTECTED_PROPOSAL_ONLY")
    if t == "SAFE_AUTO_BRANCH":
        return '<span class="badge long">隔離パッチ検証可</span>'
    return '<span class="badge vwick">保護領域（提案のみ）</span>'


def render_colab_glm_dashboard_html(
    root_dir: Path,
    nav_html: str,
    csrf_token: str,
    flash_msg: str = "",
    *,
    force_refresh: bool = False,
    query_colab: bool = True,
) -> bytes:
    """Render `/glm-lab` HTML page as UTF-8 bytes."""
    snap = load_glm_lab_snapshot(root_dir, force_refresh=force_refresh, query_colab=query_colab)
    cfg = snap["config"]
    env = snap["env"]
    live_status = snap.get("live_status") or {}
    gcp_vm = snap.get("gcp_vm") or {}
    gcp_cfg = gcp_vm.get("config") or {}
    gcp_running = bool(gcp_vm.get("running", False))
    gcp_status_str = str(gcp_vm.get("status") or "UNKNOWN")
    gcp_sched_on = bool(gcp_vm.get("weekday_schedule_active", gcp_cfg.get("weekday_schedule_enabled", True)))
    gcp_failover_on = bool(gcp_cfg.get("failover_on_shutdown", True))
    gcp_tunnel_url = str(gcp_vm.get("remote_tunnel_url") or gcp_cfg.get("remote_tunnel_url") or "")
    gcp_last_sync = str(gcp_cfg.get("last_sync_jst") or "未同期")
    gcp_sync_files = int(gcp_cfg.get("last_sync_files") or 0)
    gcp_zone = str(gcp_cfg.get("zone") or "asia-northeast1-b")
    gcp_inst = str(gcp_cfg.get("instance_name") or "crypto-bot-remote-glm")
    gcp_proj = str(gcp_cfg.get("project_id") or "your-gcp-project")
    gcp_ip = str(gcp_vm.get("external_ip") or "-")
    gcp_url_html = (
        f'<a href="{html.escape(gcp_tunnel_url)}" target="_blank" rel="noopener noreferrer" style="color:#8ef0c7;text-decoration:underline;">{html.escape(gcp_tunnel_url)}</a>'
        if gcp_tunnel_url.startswith("https://")
        else '<span style="color:#8b949e;">未取得（起動・同期後に自動表示＋スマホ通知）</span>'
    )
    gcp_status_badge = (
        '<span class="badge long">稼働中 (RUNNING)</span>'
        if gcp_running
        else f'<span class="badge v4h">{html.escape(gcp_status_str)}</span>'
    )
    gcp_sched_badge = (
        '<span class="badge long">ON（月〜金 09:00〜19:00 JST）</span>'
        if gcp_sched_on
        else '<span class="badge short">OFF（手動のみ）</span>'
    )
    gcp_failover_badge = (
        '<span class="badge long">ON（Windows終了前に自動起動）</span>'
        if gcp_failover_on
        else '<span class="badge short">OFF</span>'
    )
    crypto_runs = snap["crypto_runs"]
    margin_props = snap["margin_proposals"]
    improvements = snap["improvements"]
    burst_runs = snap["burst_runs"]

    csrf_in = f'<input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}"/>'
    flash_html = ""
    if flash_msg:
        flash_html = (
            f'<div style="margin-bottom:14px;padding:10px 14px;border-radius:6px;'
            f'background:#14211b;border:1px solid #2d5a43;color:#c9f2dc;font-size:12.5px;">'
            f'{html.escape(flash_msg)}</div>'
        )

    ep = env.get("endpoint") or {}
    ep_alive = bool(ep.get("alive"))
    ep_models = ", ".join(str(x) for x in (ep.get("models") or [])) or "-"
    glm53_active = bool(env.get("glm53_active"))
    avail_cu = env.get("available_cu")
    avail_cu_txt = f"{float(avail_cu):.2f} CU" if avail_cu is not None else "未取得（未認証）"
    month_spent = float(env.get("month_cu_spent") or 0.0)
    month_cap = float(cfg.get("monthly_cu_cap") or 300.0)
    reserve_cu = float(cfg.get("min_remaining_cu_reserve") or 700.0)
    month_rem = max(0.0, month_cap - month_spent)
    sched_bill = bool(cfg.get("allow_scheduled_billing", False))
    env_bill = bool(env.get("env_billing_flag", False))

    loop_running = bool(live_status.get("running", False))
    loop_cycle = int(live_status.get("cycles_completed") or 0)
    loop_phase = str(live_status.get("current_phase") or "-")
    active_tracks = live_status.get("active_tracks") or {}
    tracks_badges_html = ""
    if isinstance(active_tracks, dict) and active_tracks:
        track_labels = {"crypto_alpha": "Track A (暗号資産)", "margin_research": "Track B (利ザヤ)", "self_improvement": "Track C (自己改善)"}
        badge_parts = []
        for tk in ("crypto_alpha", "margin_research", "self_improvement"):
            tv = str(active_tracks.get(tk) or "-")
            cls = "long" if tv == "DONE" else ("vwick" if tv == "RUNNING" else "v4h")
            badge_parts.append(f'<span class="badge {cls}">{html.escape(track_labels[tk])}: {html.escape(tv)}</span>')
        tracks_badges_html = '<div style="margin-top:6px;display:flex;gap:6px;flex-wrap:wrap;">' + "".join(badge_parts) + "</div>"
    est_hours_left = (
        max(0.0, (float(avail_cu) - reserve_cu) / max(0.1, float(cfg.get("cu_burn_rate_per_hour") or 10.05)))
        if avail_cu is not None
        else None
    )
    est_hours_txt = f"約 {est_hours_left:.1f} 時間" if est_hours_left is not None else "未計算"
    loop_banner = ""
    if loop_running:
        loop_banner = (
            '<div style="margin-bottom:14px;padding:10px 14px;border-radius:6px;'
            'background:#122019;border:1px solid #356e51;color:#bff5d8;font-size:12.5px;">'
            f'<strong>連続自律ループ稼働中:</strong> Cycle #{loop_cycle} / フェーズ <code>{html.escape(loop_phase)}</code> / '
            f'目標残高ライン <strong>{reserve_cu:.1f} CU</strong> / 現在残高 <strong>{html.escape(avail_cu_txt)}</strong>'
            f'（残り稼働目安: <strong>{est_hours_txt}</strong>）'
            f"{tracks_badges_html}"
            "</div>"
        )
    elif live_status.get("stop_reason"):
        loop_banner = (
            '<div style="margin-bottom:14px;padding:10px 14px;border-radius:6px;'
            'background:#1a1c22;border:1px solid #353b47;color:#c9d1d9;font-size:12px;">'
            f'直近の連続ループ終了理由: <code>{html.escape(str(live_status.get("stop_reason")))}</code> '
            f'（完了サイクル {loop_cycle} / 終了時刻 {html.escape(str(live_status.get("stopped_jst") or "-"))}）'
            "</div>"
        )

    tracks_cfg = cfg.get("tracks") or {}
    ca_cfg = tracks_cfg.get("crypto_alpha") or {}
    mr_cfg = tracks_cfg.get("margin_research") or {}
    si_cfg = tracks_cfg.get("self_improvement") or {}

    verified_patches_cnt = sum(1 for x in improvements if str(x.get("status") or "").upper() == "VERIFIED_PATCH")

    tier_opts = "".join(
        f'<option value="{html.escape(t)}"{" selected" if str(cfg.get("quant_tier")) == t else ""}>{html.escape(t)} bpw</option>'
        for t in VALID_QUANT_TIERS
    )
    ctx_opts = "".join(
        f'<option value="{c}"{" selected" if int(cfg.get("context_length") or 131072) == c else ""}>{c // 1024}K ({c})</option>'
        for c in VALID_CONTEXT_LENGTHS
    )

    # Track A rows
    crypto_rows_html: list[str] = []
    for r in crypto_runs[:20]:
        ev = r.get("eval") or {}
        oos = ev.get("oos") or {}
        g_pass = int(ev.get("gates_passed_count") or 0)
        g_tot = int(ev.get("gates_total") or 9)
        crypto_rows_html.append(
            "<tr>"
            f"<td><code>{g_pass}/{g_tot}</code></td>"
            f"<td>{html.escape(str(oos.get('sr', '-')))}</td>"
            f"<td>{html.escape(str(oos.get('cagr_pct', '-')))}%</td>"
            f"<td>{html.escape(str(r.get('gemini_verdict') or r.get('status') or '-'))}</td>"
            f"<td>{html.escape(str(r.get('ts_jst') or '-')[:16])}</td>"
            f"<td>{html.escape(str(r.get('timeframe') or '-').upper())}</td>"
            f"<td><code>{html.escape(str(r.get('cand_id') or '-'))}</code></td>"
            f"<td style='white-space:normal;min-width:240px;'>{html.escape(str(r.get('name') or '-'))}</td>"
            "</tr>"
        )
    if not crypto_rows_html:
        crypto_rows_html.append(
            '<tr><td colspan="8" style="color:#8b949e;">まだ GLM による暗号資産戦略の探索履歴はありません。</td></tr>'
        )

    # Track B rows
    margin_rows_html: list[str] = []
    for m in margin_props[:25]:
        sc = float(m.get("composite_score") or 0.0)
        sc_cls = "pos" if sc >= 75.0 else ("neg" if sc < 50.0 else "")
        a_mode = str(m.get("autonomy_mode") or "NEUTRAL")
        a_lbl = str(m.get("autonomy_label_ja") or "標準")
        a_cls = "long" if a_mode == "SOLO_SELF_CONTAINED" else ("vwick" if a_mode == "THIRD_PARTY_CONTRACT" else "v4h")
        a_badge = f' <span class="badge {a_cls}">{html.escape(a_lbl)}</span>'
        margin_rows_html.append(
            "<tr>"
            f"<td>{html.escape(str(m.get('discovered_jst') or '-')[:16])}</td>"
            f"<td><code>{html.escape(str(m.get('id') or '-'))}</code></td>"
            f"<td>{html.escape(str(m.get('domain') or 'ventures'))}</td>"
            f"<td>{html.escape(str(m.get('title') or '-'))}</td>"
            f"<td class=\"{sc_cls}\"><strong>{sc:.1f}</strong>{a_badge}</td>"
            f"<td>{html.escape(str(m.get('monthly_profit_jpy_range') or '-'))}</td>"
            f"<td>{html.escape(str(m.get('focus_theme') or '-'))}</td>"
            "</tr>"
        )
    if not margin_rows_html:
        margin_rows_html.append(
            '<tr><td colspan="7" style="color:#8b949e;">まだ GLM による新規利ザヤ案はありません。</td></tr>'
        )

    # Track C rows
    imp_rows_html: list[str] = []
    for p in improvements[:25]:
        pid = str(p.get("proposal_id") or "")
        st = str(p.get("status") or "PROPOSED").upper()
        st_opts = "".join(
            f'<option value="{s}"{" selected" if s == st else ""}>{html.escape(IMPROVEMENT_STATUS_LABELS_JA.get(s, s))}</option>'
            for s in VALID_IMPROVEMENT_STATUSES
        )
        tfiles = ", ".join(str(x) for x in (p.get("target_files") or [])[:3]) or "-"
        patch_p = str(p.get("patch_path") or "")
        patch_lbl = f"<code>{html.escape(patch_p)}</code>" if patch_p else html.escape(str(p.get("verification_reason") or "-"))
        imp_rows_html.append(
            "<tr>"
            f"<td>{html.escape(str(p.get('created_jst') or '-')[:16])}</td>"
            f"<td><code>{html.escape(pid)}</code><br/><span style=\"color:#8b949e;font-size:11px;\">{html.escape(str(p.get('module_group') or '-'))}</span></td>"
            f"<td><strong>{html.escape(str(p.get('title') or '-'))}</strong><br/><span style=\"color:#9aa3af;font-size:11px;\">{html.escape(str(p.get('summary_ja') or '')[:120])}</span></td>"
            f"<td><code>{html.escape(tfiles[:60])}</code></td>"
            f"<td>{_tier_badge(str(p.get('risk_tier') or ''))}<br/>{_imp_status_badge(st)}</td>"
            f"<td>{patch_lbl}</td>"
            "<td>"
            '<form method="POST" action="/api/glm-lab/proposal_update" style="display:flex;gap:4px;align-items:center;flex-wrap:wrap;">'
            f"{csrf_in}"
            f'<input type="hidden" name="proposal_id" value="{html.escape(pid)}"/>'
            f'<select name="status" class="inp" style="padding:3px 6px;font-size:11px;">{st_opts}</select>'
            f'<input type="text" name="notes" class="inp" style="width:120px;padding:3px 6px;font-size:11px;" placeholder="メモ" value="{html.escape(str(p.get("user_notes") or ""))}"/>'
            '<button type="submit" class="pg-btn" style="padding:3px 8px;font-size:11px;">保存</button>'
            "</form>"
            "</td>"
            "</tr>"
        )
    if not imp_rows_html:
        imp_rows_html.append(
            '<tr><td colspan="7" style="color:#8b949e;">まだ GLM による自己改善提案はありません。</td></tr>'
        )

    # Burst runs log
    burst_rows_html: list[str] = []
    for br in burst_runs[:15]:
        burst_rows_html.append(
            "<tr>"
            f"<td>{html.escape(str(br.get('ts_jst') or '-')[:19])}</td>"
            f"<td><code>{html.escape(str(br.get('mode') or '-'))}</code></td>"
            f"<td>{html.escape(str(br.get('status') or '-'))}</td>"
            f"<td>{float(br.get('elapsed_sec') or 0.0):.1f}s</td>"
            f"<td>{float(br.get('cu_estimated') or 0.0):.3f} CU</td>"
            f"<td><code>{html.escape(json.dumps(br.get('tracks') or {}, ensure_ascii=False)[:140])}</code></td>"
            "</tr>"
        )
    if not burst_rows_html:
        burst_rows_html.append(
            '<tr><td colspan="6" style="color:#8b949e;">まだバースト実行履歴はありません。</td></tr>'
        )

    auth_notice = ""
    if not env.get("authenticated"):
        auth_notice = (
            '<div style="margin-top:8px;padding:9px 12px;border-radius:5px;background:#261c15;border:1px solid #6b4c2f;color:#f0c99d;font-size:12px;">'
            '<strong>Google Colab CLI 未認証:</strong> Colab G4 を自動起動するには、Windows PowerShell で '
            '<code>&amp; "$env:USERPROFILE\\.local\\bin\\colab.exe" usage</code> を1回実行して Google アカウント認証を完了してください'
            "（または <code>powershell -ExecutionPolicy Bypass -File .\\scripts\\setup_colab_glm.ps1</code>）。"
            "</div>"
        )

    out_html = f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>GLM COLAB LAB — Colab G4 + GLM-5.3-Flash 自律リサーチ・自己改善</title>
<style>
  *, *::before, *::after {{ box-sizing: border-box; }}
  body {{ font-family: "Inter", "Yu Gothic UI", "Meiryo", system-ui, sans-serif; background:#0e1013; color:#d8dce2; margin:0; padding:24px 20px; font-variant-numeric: tabular-nums; }}
  .wrap {{ width: 100%; max-width: 1140px; margin: 0 auto; }}
  h1 {{ font-size: 20px; font-weight: 600; letter-spacing: 0.02em; margin: 0 0 8px; color:#f0f2f5; display:flex; align-items:center; gap:10px; flex-wrap:wrap; }}
  .pill {{ font-size:10.5px; font-weight:700; letter-spacing:0.08em; padding:3px 8px; border-radius:4px; background:rgba(122,163,140,0.18); color:#8ef0c7; border:1px solid #2d5a43; }}
  .sub {{ color:#8b949e; font-size: 12px; margin-bottom: 14px; line-height: 1.7; }}
  .grid4 {{ width:100%; display:grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap:12px; margin-bottom:16px; }}
  .cols2 {{ width:100%; display:grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap:14px; margin-bottom:16px; }}
  .card {{ width:100%; min-width:0; background:#15181d; border:1px solid #242932; border-radius:6px; padding:14px 16px; }}
  .card.accent {{ background:#121b17; border-color:#2d5a43; }}
  .card .lbl {{ font-size:11px; color:#8b949e; letter-spacing:0.04em; margin-bottom:6px; }}
  .card .val {{ font-size:21px; font-weight:600; color:#eef0f3; line-height:1.25; }}
  .card .subval {{ font-size:11.5px; color:#9aa3af; margin-top:6px; line-height:1.45; }}
  .pos {{ color:#7aa38c !important; }}
  .neg {{ color:#b87373 !important; }}
  .panel {{ width:100%; min-width:0; background:#15181d; border:1px solid #242932; border-radius:6px; padding:16px 18px; margin-bottom:16px; }}
  .panel h2 {{ font-size:13px; font-weight:600; letter-spacing:0.04em; margin:0 0 12px; color:#b5bdc8; border-bottom:1px solid #22262e; padding-bottom:8px; display:flex; justify-content:space-between; align-items:center; gap:8px; flex-wrap:wrap; }}
  .panel h2 span.meta {{ font-size:11px; font-weight:400; color:#8b949e; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ padding:8px 9px; border-bottom:1px solid #20242c; text-align:left; vertical-align:top; }}
  th {{ color:#8b949e; font-weight:500; background:#111418; font-size:11px; letter-spacing:0.03em; white-space:nowrap; }}
  .badge {{ padding:2px 7px; border-radius:4px; font-size:10px; font-weight:600; letter-spacing:0.05em; display:inline-block; }}
  .badge.long {{ background:rgba(122,163,140,0.14); color:#8ab59d; border:1px solid #354c40; }}
  .badge.short {{ background:rgba(184,115,115,0.14); color:#c98787; border:1px solid #523434; }}
  .badge.v4h {{ background:rgba(92,115,148,0.16); color:#9fb5d6; border:1px solid #38475c; }}
  .badge.vwick {{ background:rgba(176,148,92,0.16); color:#d1b782; border:1px solid #594b30; }}
  .badge.vverified {{ background:rgba(138,118,176,0.16); color:#baa8de; border:1px solid #483c60; }}
  .tbl-fixed {{ width:100%; min-width:0; overflow-x:auto; border:1px solid #1e222a; border-radius:5px; background:#12151a; }}
  .pg-btn {{ background:#1b1f26; color:#d8dce2; border:1px solid #2d3440; border-radius:4px; padding:6px 12px; font-size:12px; cursor:pointer; font-weight:600; }}
  .pg-btn:hover {{ background:#252b35; }}
  .pg-btn.danger {{ background:#381519; color:#ff9ea6; border-color:#802b33; }}
  .pg-btn.danger:hover {{ background:#4a1b20; }}
  .inp {{ background:#101318; color:#e5e7eb; border:1px solid #2d3440; border-radius:4px; padding:5px 9px; font-size:12px; }}
  code {{ background:#1b1f26; border:1px solid #2a303a; padding:1px 6px; border-radius:4px; font-size:11px; color:#c8d1dc; }}
  .chk-row {{ display:flex; gap:12px; flex-wrap:wrap; font-size:12px; align-items:center; }}
  ul.adv {{ margin:6px 0 0; padding-left:18px; font-size:12px; color:#c5ccd6; line-height:1.65; }}
  @media (max-width: 900px) {{
    .grid4 {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
    .cols2 {{ grid-template-columns: 1fr; }}
    body {{ padding:14px 12px; }}
  }}
  @media (max-width: 560px) {{
    .grid4 {{ grid-template-columns: 1fr; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <h1><span class="pill">GLM COLAB LAB</span> Colab G4（RTX PRO 6000 96GB）× GLM-5.3-Flash 自律リサーチ・自己改善基盤</h1>
  {nav_html}
  {flash_html}
  {loop_banner}
  <div class="sub">
    構成: <code>tools/colab-g4-glm53</code>（Project Maya sm_120 + EXL3 量子化 + DFlash2 推測復号）をバースト型（処理時のみ起動・終了後即停止）で運用。<br/>
    本番資金保護: <code>execution/</code>・<code>portfolio/</code>・<code>.env</code> は自動変更禁止領域（提案のみ）とし、暗号資産戦略は9ゲート（過去検証＋未学習16銘柄＋DSR）を通過した候補のみ Gemini 審査へ送ります。
  </div>

  <!-- 4 KPI CARDS -->
  <div class="grid4">
    <div class="card accent">
      <div class="lbl">Colab G4 接続・GLM エンドポイント</div>
      <div class="val {'pos' if ep_alive else ''}">{'稼働中 (200 OK)' if ep_alive else ('VM起動中' if glm53_active else '停止中 (0 CU)')}</div>
      <div class="subval">ローカルURL: <code>{html.escape(str(cfg.get('base_url') or '-'))}</code><br/>モデル: <code>{html.escape(ep_models)}</code></div>
    </div>
    <div class="card">
      <div class="lbl">月間 CU（計算単位）予算 ・ 実残高</div>
      <div class="val">{month_spent:.2f} / {month_cap:.0f} CU</div>
      <div class="subval">今月残り予算: <strong>{month_rem:.2f} CU</strong>（約10.05 CU/h）<br/>Colab アカウント残高: <strong>{html.escape(avail_cu_txt)}</strong></div>
    </div>
    <div class="card">
      <div class="lbl">3トラック累計成果（探索・利ザヤ・改善）</div>
      <div class="val">{len(crypto_runs)} / {len(margin_props)} / {len(improvements)}</div>
      <div class="subval">Track A 暗号資産: {len(crypto_runs)}本 / Track B 利ザヤ: {len(margin_props)}案<br/>Track C 自己改善: {len(improvements)}件（隔離テスト通過 {verified_patches_cnt}件）</div>
    </div>
    <div class="card">
      <div class="lbl">課金安全ゲート ・ 定期バースト</div>
      <div class="val {'pos' if (sched_bill or env_bill) else ''}">{'自動課金許可' if (sched_bill or env_bill) else '安全ロック中'}</div>
      <div class="subval">定期タスク: <code>CryptoBot_Colab_GLM_Autopilot</code> (03:30 / 15:30 JST)<br/>最大連続稼働: {int(cfg.get('max_session_minutes') or 45)}分 / 終了時自動停止: {'ON' if cfg.get('auto_stop_after_burst', True) else 'OFF'}</div>
    </div>
  </div>

  <!-- ENVIRONMENT CHECKLIST & CONTROL PANEL -->
  <div class="cols2">
    <div class="panel" style="margin-bottom:0;">
      <h2>実行環境チェックリスト<span class="meta">Windows + uv tool + Git Bash</span></h2>
      <div class="chk-row">
        <div>colab CLI: {_bool_badge(bool(env.get('colab_cli_ok')), '導入済', '未導入')}</div>
        <div>Git Bash: {_bool_badge(bool(env.get('git_bash_ok')), '検出済', '未検出')}</div>
        <div>SSH鍵 (ed25519): {_bool_badge(bool(env.get('ssh_key_ok')), '生成済', '初回自動生成')}</div>
        <div>配置スクリプト: {_bool_badge(bool(env.get('vendor_scripts_ok')), '配置済', '未配置')}</div>
        <div>OAuth認証: {_bool_badge(bool(env.get('authenticated')), '認証済', '未認証')}</div>
      </div>
      <ul class="adv">
        <li>最低予備CUガード: 残高が <strong>{reserve_cu:.1f} CU</strong> 以下になると新規起動・連続ループを自動停止します（残り目安: <strong>{est_hours_txt}</strong>）。</li>
        <li>終了保証: バースト処理が例外終了しても <code>ColabG4Session</code> が必ず <code>stop.sh</code> と <code>colab stop</code> を二重実行します。</li>
      </ul>
      {auth_notice}
    </div>

    <div class="panel" style="margin-bottom:0;">
      <h2>設定・手動テスト操作パネル<span class="meta">CSRF保護済み</span></h2>
      <form method="POST" action="/api/glm-lab/config" style="display:flex;flex-direction:column;gap:9px;font-size:12px;">
        {csrf_in}
        <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;">
          <label>量子化: <select name="quant_tier" class="inp">{tier_opts}</select></label>
          <label>コンテキスト: <select name="context_length" class="inp">{ctx_opts}</select></label>
          <label>月間CU上限: <input type="number" step="1" min="0" name="monthly_cu_cap" value="{month_cap:.0f}" class="inp" style="width:74px;"/></label>
          <label>最低予備CU残高: <input type="number" step="1" min="0" name="min_remaining_cu_reserve" value="{reserve_cu:.0f}" class="inp" style="width:74px;"/></label>
          <label>バースト上限分: <input type="number" step="5" min="5" max="240" name="max_session_minutes" value="{int(cfg.get('max_session_minutes') or 45)}" class="inp" style="width:62px;"/></label>
        </div>
        <div class="chk-row">
          <label><input type="checkbox" name="track_crypto" value="1"{' checked' if ca_cfg.get('enabled', True) else ''}/> Track A 暗号資産9ゲート探索</label>
          <label><input type="checkbox" name="track_margin" value="1"{' checked' if mr_cfg.get('enabled', True) else ''}/> Track B 利ザヤ新規開拓</label>
          <label><input type="checkbox" name="track_improve" value="1"{' checked' if si_cfg.get('enabled', True) else ''}/> Track C 自己改善パッチ検証</label>
          <label><input type="checkbox" name="allow_scheduled_billing" value="1"{' checked' if sched_bill else ''}/> 定期G4起動の自動課金を許可</label>
        </div>
        <div>
          <button type="submit" class="pg-btn">設定を保存</button>
        </div>
      </form>
      <div style="display:flex;gap:10px;flex-wrap:wrap;margin-top:10px;padding-top:10px;border-top:1px solid #22262e;">
        <form method="POST" action="/api/glm-lab/dry_run">
          {csrf_in}
          <button type="submit" class="pg-btn">無課金ドライラン実行（0 CU）</button>
        </form>
        <form method="POST" action="/api/glm-lab/stop">
          {csrf_in}
          <button type="submit" class="pg-btn danger">緊急停止: Colab G4 &amp; トンネル即停止</button>
        </form>
      </div>
    </div>
  </div>

  <!-- GCP FAILOVER REMOTE GLM SERVER PANEL -->
  <div class="panel">
    <h2>GCP 緊急リモート GLM サーバー（東京 e2-small ・ 案B 平日日中運用）<span class="meta">{html.escape(gcp_proj)} / {html.escape(gcp_zone)} / {html.escape(gcp_inst)}</span></h2>
    <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;font-size:12px;margin-bottom:10px;">
      <div>VM状態: {gcp_status_badge}</div>
      <div>平日日中スケジュール: {gcp_sched_badge}</div>
      <div>終了前自動起動: {gcp_failover_badge}</div>
      <div>外部IP: <code>{html.escape(gcp_ip)}</code></div>
      <div>最終同期: <code>{html.escape(gcp_last_sync)}</code>（{gcp_sync_files}件）</div>
    </div>
    <div style="font-size:12px;margin-bottom:10px;color:#c5ccd6;">
      GCP リモート GLM コンソール URL（スマホ・外部操作用）: {gcp_url_html}
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
      <form method="POST" action="/api/glm-lab/gcp_vm/start">
        {csrf_in}
        <button type="submit" class="pg-btn" style="background:#163024;border-color:#2d5a43;color:#c9f2dc;">GCP サーバー起動（ON）</button>
      </form>
      <form method="POST" action="/api/glm-lab/gcp_vm/stop">
        {csrf_in}
        <button type="submit" class="pg-btn danger">GCP サーバー停止（OFF）</button>
      </form>
      <form method="POST" action="/api/glm-lab/gcp_vm/schedule">
        {csrf_in}
        <input type="hidden" name="enabled" value="{'0' if gcp_sched_on else '1'}"/>
        <button type="submit" class="pg-btn">平日日中スケジュールを {'OFF' if gcp_sched_on else 'ON'} に切替</button>
      </form>
      <form method="POST" action="/api/glm-lab/gcp_vm/failover">
        {csrf_in}
        <input type="hidden" name="enabled" value="{'0' if gcp_failover_on else '1'}"/>
        <button type="submit" class="pg-btn">終了前自動起動を {'OFF' if gcp_failover_on else 'ON'} に切替</button>
      </form>
      <form method="POST" action="/api/glm-lab/gcp_vm/sync">
        {csrf_in}
        <button type="submit" class="pg-btn">プロジェクト即時同期（コード・Wiki・状態）</button>
      </form>
    </div>
    <div style="margin-top:8px;font-size:11.5px;color:#8b949e;">
      目安費用: 平日日中のみ（月約220時間・Standard通信枠200GiB無料）で約 $9.7/月（約1,550円）。VM内へ取引所の秘密鍵（.env）は一切同期せず、プロジェクト閲覧・テスト・Colab G4（GLM-5.3-Flash）遠隔起動のみを安全に提供します。
    </div>
  </div>

  <!-- TRACK C: SELF-IMPROVEMENT PROPOSALS -->
  <div class="panel">
    <h2>Track C: 継続的自己改善提案と隔離テスト結果<span class="meta">worktree（一時隔離作業木）で構文・単体テスト検証済の差分のみ保存</span></h2>
    <div class="tbl-fixed">
      <table>
        <thead>
          <tr><th>日時</th><th>ID / 対象群</th><th>改善提案</th><th>対象ファイル</th><th>安全区分 / 状態</th><th>パッチ / 検証結果</th><th>状態更新</th></tr>
        </thead>
        <tbody>
          {''.join(imp_rows_html)}
        </tbody>
      </table>
    </div>
  </div>

  <!-- TRACK B: MARGIN PROPOSALS -->
  <div class="panel">
    <h2>Track B: 自動収益化・利ザヤリサーチ発見一覧<span class="meta">72点以上は /ventures カタログへ自動統合</span></h2>
    <div class="tbl-fixed">
      <table>
        <thead>
          <tr><th>発見日時</th><th>ID</th><th>領域</th><th>タイトル</th><th>スコア</th><th>月間想定利益</th><th>探索テーマ</th></tr>
        </thead>
        <tbody>
          {''.join(margin_rows_html)}
        </tbody>
      </table>
    </div>
  </div>

  <!-- TRACK A: CRYPTO ALPHA EXPLORATIONS -->
  <div class="panel">
    <h2>Track A: GLM-5.3-Flash 暗号資産Perp戦略探索（9ゲート審査）<span class="meta">全ゲート通過時のみ Gemini 審査へエスカレーション</span></h2>
    <div class="tbl-fixed">
      <table id="glmTrackATable">
        <thead>
          <tr><th>ゲート結果</th><th>OOS SR</th><th>OOS 年率</th><th>Gemini判定</th><th>日時</th><th>時間足</th><th>候補ID</th><th>戦略名</th></tr>
        </thead>
        <tbody>
          {''.join(crypto_rows_html)}
        </tbody>
      </table>
    </div>
  </div>

  <!-- RECENT BURST LOGS & GLOSSARY -->
  <div class="cols2">
    <div class="panel" style="margin-bottom:0;">
      <h2>直近バースト実行ログ<span class="meta">data/colab_glm_runs.jsonl</span></h2>
      <div class="tbl-fixed">
        <table>
          <thead><tr><th>日時</th><th>モード</th><th>状態</th><th>所要</th><th>推定CU</th><th>トラック要約</th></tr></thead>
          <tbody>{''.join(burst_rows_html)}</tbody>
        </table>
      </div>
    </div>
    <div class="panel" style="margin-bottom:0;">
      <h2>用語解説（平易な補足）</h2>
      <ul class="adv">
        <li><strong>CU（Compute Units / 計算単位）</strong>: Google Colab が有料GPU利用時間に応じて消費するクレジット単位。G4（RTX PRO 6000 96GB）は約 <code>10.05 CU/時間</code> です。</li>
        <li><strong>EXL3量子化（2.51 / 3.05 / 4.05 bpw）</strong>: 大規模AIモデルの重みを約2.5〜4ビットへ圧縮して96GB GPUメモリに収めつつ推論速度を高める技術です。</li>
        <li><strong>DFlash2 推測復号</strong>: 小さな補助モデルが次のトークンを先読み予測し、高速（最大約102 tok/s）に出力する高速化機構です。</li>
        <li><strong>隔離パッチ検証（git worktree）</strong>: 本番フォルダを一切汚さず一時的な別作業ディレクトリで修正パッチと <code>pytest</code> を自動実行し、合格した差分ファイルだけを保存する安全手順です。</li>
      </ul>
    </div>
  </div>
</div>
</body>
</html>"""
    return out_html.encode("utf-8")
