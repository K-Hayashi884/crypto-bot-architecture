"""Self-contained Unified Lighter Mainnet Core: Single-Pool Coordination, Machine Risk Gates & Exchange IO.

Decouples all Mainnet execution sleeves (`sleeve_intraday`, `sleeve_swing`, `sleeve_maker`, `sleeve_neutral`) from
`lighter_testnet.py` so experimental Testnet changes can NEVER break Mainnet production.

Core guarantees:
  1. Shared exclusive lock (`lighter_mainnet_account.lock`) & coin ownership registry (`lighter_mainnet_owners.json`).
  2. Pre-Trade Max-Loss Machine Gate (`check_pretrade_max_loss`): refuses any entry without an explicit
     stop-loss or whose worst-case single-trade loss exceeds the configured equity cap.
  3. Account-Wide Daily Loss Circuit Breaker (`check_daily_loss_circuit_breaker`): halts all new entries
     for the remainder of the JST day if live equity drops >= `max_daily_drop_pct` (default 5.0%) from
     the day's opening baseline.
  4. Priority-lane cached `/api/v1/orderBooks` lookups via `api_cache.py` to prevent 429 bursts.
  5. Asynchronous human-in-the-loop Ops Proposal Queue (`data/ops_proposals.json`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests

from crypto_bot.data.api_cache import cached_get_json
from crypto_bot.execution.runtime_utils import _load_dotenv_if_present, exclusive_cycle_lock

logger = logging.getLogger(__name__)
JST = timezone(timedelta(hours=9))

LIGHTER_TESTNET_URL = "https://api.testnet.lighter.xyz"
LIGHTER_MAINNET_URL = "https://mainnet.zklighter.elliot.ai"

# Scale-up advisory threshold: once unified equity reaches $3,000+, Option A hybrid with HL
# becomes beneficial for deeper mid-cap altcoin orderbooks.
HYBRID_SCALE_UP_THRESHOLD_USD: float = 3000.0

# Combined hard leverage ceiling across ALL sleeves sharing the single Lighter pool
UNIFIED_COMBINED_GROSS_CAP: float = 2.25
UNIFIED_COMBINED_NET_CAP: float = 1.60
UNIFIED_VIRTUAL_GROSS_CAP: float = 3.50  # Safety ceiling on sum of virtual sleeve notionals (even when offsetting)
# Cross-sleeve catastrophe cap: max combined same-direction weight on one coin across directional sleeves (4H + 1H)
CROSS_SLEEVE_DIR_COIN_CAP: float = 0.85
DIRECTIONAL_SLEEVES: tuple[str, ...] = ("sleeve_swing", "sleeve_intraday")


# ---------------------------------------------------------------------------
# 1. URL Guards, Integer Scaling & Exchange Read Helpers (Mainnet-Isolated Core)
# ---------------------------------------------------------------------------

def enforce_lighter_url(url: str, allow_mainnet: bool = False) -> str:
    clean = url.strip().rstrip("/")
    if "testnet" in clean.lower():
        return clean
    if allow_mainnet and clean == LIGHTER_MAINNET_URL and os.environ.get("ALLOW_MAINNET_TRADING", "").strip() == "1":
        return clean
    raise ValueError(f"SAFETY BLOCK: Refusing unauthorized Lighter URL: {clean}")


def to_scaled_int(val: float, decimals: int, round_down: bool = True) -> int:
    scale = 10 ** int(decimals)
    if round_down:
        return int(math.floor(val * scale + 1e-12))
    return int(math.ceil(val * scale - 1e-12))


def fetch_lighter_account_and_books(
    base_url: str,
    account_index: int,
    allow_mainnet: bool = False,
    root_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """Fetch live account state (always uncached) + perp orderBooks (priority-lane cached)."""
    url = enforce_lighter_url(base_url, allow_mainnet=allow_mainnet)
    acc_r = requests.get(f"{url}/api/v1/account?by=index&value={account_index}", timeout=10).json()
    accs = acc_r.get("accounts", [])
    if not accs:
        raise RuntimeError(f"Lighter account {account_index} not found on {url}.")
    acc = accs[0]

    lane = "mainnet" if (allow_mainnet and url == LIGHTER_MAINNET_URL) else "testnet"
    if root_dir is not None:
        books_r = cached_get_json(
            root_dir,
            f"{url}/api/v1/orderBooks",
            provider="lighter_books",
            lane=lane,
            ttl_sec=180.0,
            timeout=10.0,
        )
    else:
        books_r = requests.get(f"{url}/api/v1/orderBooks", timeout=10).json()

    perp_books: dict[str, dict[str, Any]] = {}
    for b in books_r.get("order_books", []):
        if b.get("market_type") == "perp" and b.get("status") == "active":
            sym_u = f"{str(b['symbol']).upper()}USDT"
            perp_books[sym_u] = b
    return acc, perp_books


def fetch_lighter_bbo(base_url: str, market_id: int, allow_mainnet: bool = False) -> tuple[float, float, float]:
    """Return (best_bid, best_ask, full_spread_bps) from Lighter live L2 book."""
    url = enforce_lighter_url(base_url, allow_mainnet=allow_mainnet)
    ob = requests.get(f"{url}/api/v1/orderBookOrders?market_id={market_id}&limit=5", timeout=8).json()
    asks = ob.get("asks", [])
    bids = ob.get("bids", [])
    if not asks or not bids:
        raise RuntimeError(f"Empty Lighter orderbook for market_id={market_id}")
    bp = float(bids[0]["price"])
    ap = float(asks[0]["price"])
    mid = 0.5 * (bp + ap)
    sp_bps = (ap - bp) / max(mid, 1e-12) * 1e4
    return bp, ap, sp_bps


def extract_open_positions(acc: dict[str, Any], market_id_to_sym: dict[int, str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for p in acc.get("positions", []):
        sz = float(p.get("position") or 0.0)
        if abs(sz) <= 1e-12:
            continue
        mid = int(p.get("market_id"))
        sym = market_id_to_sym.get(mid, f"{p.get('symbol', mid)}USDT")
        sign = int(p.get("sign", 1))
        side = 1 if (sign >= 0 and sz > 0) else -1
        out[sym] = {
            "market_id": mid,
            "symbol": sym,
            "side": side,
            "qty": abs(sz),
            "entry_px": float(p.get("avg_entry_price") or 0.0),
            "upnl": float(p.get("unrealized_pnl") or 0.0),
            "pos_val": float(p.get("position_value") or 0.0),
        }
    return out


def check_lighter_tx_ok(resp: Any, err: Any) -> tuple[bool, str]:
    """Verify BOTH Python SDK `err is None` AND Lighter `RespSendTx.code == 200`."""
    if err:
        return False, str(err)
    code = getattr(resp, "code", 200)
    if code is not None:
        try:
            if int(code) != 200:
                msg = getattr(resp, "message", "") or f"code={code}"
                return False, f"RESP_CODE_{code}:{msg}"
        except Exception:
            pass
    return True, ""


def load_json_state(path: Path) -> dict[str, Any]:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            raise ValueError(f"State root must be dict in {path}")
        except Exception as exc:
            bak = path.with_suffix(".corrupt.bak")
            try:
                bak.write_bytes(path.read_bytes())
            except Exception:
                pass
            logger.error("CRITICAL: Corrupt JSON state %s (%s); backed up to %s", path, exc, bak)
            raise RuntimeError(f"Corrupt state file {path}: {exc}") from exc
    return {"positions": {}, "cooldowns": {}, "last_bar_utc": "", "total_entries": 0, "total_exits": 0, "last_cycle_summary": {}}


def save_json_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def append_jsonl(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_equity_csv(path: Path, ts_iso: str, equity_usd: float, avail_usd: float, n_pos: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    header = "ts_utc,equity_usd,available_usd,open_positions\n"
    if not path.exists():
        path.write_text(header, encoding="utf-8")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{ts_iso},{equity_usd:.4f},{avail_usd:.4f},{n_pos}\n")


# ---------------------------------------------------------------------------
# 2. Machine Risk Gates (Daily Loss Circuit Breaker + Pre-Trade Max Loss)
# ---------------------------------------------------------------------------

def check_daily_loss_circuit_breaker(
    root_dir: Path,
    equity_usd: float,
    *,
    max_daily_drop_pct: float = 8.0,
    lookback_hours: float = 24.0,
    cooldown_hours: float = 24.0,
    mainnet: bool = True,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Account-wide rolling-24h drawdown circuit breaker with fixed-duration cooldown.

    Tracks live equity over a rolling `lookback_hours` (24h) window with zero midnight-reset
    blind spots. If live equity drops >= `max_daily_drop_pct` (default -8.0%) from the trailing
    24h peak, blocks ALL new entries for `cooldown_hours` (default 24h) while keeping exits & SLs
    active, then cleanly resets the rolling baseline upon resume.
    """
    now_dt = now_utc or datetime.now(timezone.utc)
    now_epoch = now_dt.timestamp()
    today_jst = now_dt.astimezone(JST).strftime("%Y-%m-%d")
    fname = "lighter_mainnet_daily_guard.json" if mainnet else "lighter_testnet_daily_guard.json"
    p = root_dir / "data" / fname

    st: dict[str, Any] = {}
    if p.exists():
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            st = {}

    # Check if an existing fixed-duration cooldown is still active or just expired
    cd_until_iso = st.get("cooldown_until_utc")
    in_cooldown = False
    if cd_until_iso:
        try:
            cd_dt = datetime.fromisoformat(str(cd_until_iso))
            if now_dt < cd_dt:
                in_cooldown = True
            else:
                # Cooldown expired -> resume cleanly with fresh baseline so old pre-crash peak doesn't re-trip
                st = {}
        except Exception:
            st = {}

    cutoff_epoch = now_epoch - max(1.0, float(lookback_hours)) * 3600.0
    raw_samples = st.get("equity_samples") or []
    samples = [
        {"ts_epoch": float(s["ts_epoch"]), "equity_usd": float(s["equity_usd"])}
        for s in raw_samples
        if isinstance(s, dict) and float(s.get("ts_epoch") or 0.0) >= cutoff_epoch and float(s.get("equity_usd") or 0.0) > 0.0
    ]
    if equity_usd > 0.0:
        # Append if empty or >= 60s since last sample or equity moved meaningfully
        if not samples or (now_epoch - samples[-1]["ts_epoch"]) >= 60.0 or abs(equity_usd - samples[-1]["equity_usd"]) >= 0.01:
            samples.append({"ts_epoch": round(now_epoch, 1), "equity_usd": round(equity_usd, 4)})
    if len(samples) > 300:
        samples = samples[-300:]

    # Exclude BOTH deposits and withdrawals from rolling 24h drawdown so transfers neither false-trip nor mask losses!
    cf_events: list[tuple[float, float]] = []
    if mainnet:
        cap_p = root_dir / "data" / "lighter_mainnet_capital_ledger.json"
        if cap_p.exists():
            try:
                cap_d = json.loads(cap_p.read_text(encoding="utf-8"))
                for dep in cap_d.get("deposits") or []:
                    amt = float(dep.get("amount_usd") or 0.0)
                    if abs(amt) < 1e-6:
                        continue
                    ts_s = str(dep.get("ts_jst") or "").strip().replace(" JST", "")
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                        try:
                            d_ep = datetime.strptime(ts_s, fmt).replace(tzinfo=JST).timestamp()
                            cf_events.append((d_ep, amt))
                            break
                        except Exception:
                            continue
            except Exception:
                cf_events = []

    def _adj_to_now(ep: float, eq_v: float) -> float:
        # Express past sample `eq_v` at `ep` in current-capital terms by applying subsequent cashflows (`ep < c_ep <= now_epoch`)
        return eq_v + sum(amt for c_ep, amt in cf_events if ep < c_ep <= now_epoch)

    adj_now = float(equity_usd)
    peak_24h = max(
        (_adj_to_now(s["ts_epoch"], s["equity_usd"]) for s in samples),
        default=round(adj_now, 4),
    )
    dd_24h_pct = ((adj_now / max(peak_24h, 1e-8)) - 1.0) * 100.0 if peak_24h > 0 else 0.0

    st["mode"] = "rolling_24h_cooldown"
    st["date_jst"] = today_jst
    st["lookback_hours"] = float(lookback_hours)
    st["cooldown_hours"] = float(cooldown_hours)
    st["threshold_pct"] = float(abs(max_daily_drop_pct))
    st["start_equity_usd"] = round(peak_24h, 4)
    st["peak_equity_usd"] = round(peak_24h, 4)
    st["last_equity_usd"] = round(equity_usd, 4)
    st["rolling_24h_dd_pct"] = round(dd_24h_pct, 3)
    st["daily_pnl_pct"] = round(dd_24h_pct, 3)
    st["equity_samples"] = samples

    if in_cooldown:
        st["tripped"] = True
    elif peak_24h > 0 and dd_24h_pct <= -abs(max_daily_drop_pct):
        cd_end = now_dt + timedelta(hours=float(cooldown_hours))
        st["tripped"] = True
        st["tripped_at_jst"] = now_dt.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")
        st["cooldown_until_utc"] = cd_end.isoformat()
        st["cooldown_until_jst"] = cd_end.astimezone(JST).strftime("%Y-%m-%d %H:%M:%S JST")
        if mainnet and not st.get("alert_sent"):
            st["alert_sent"] = True
            try:
                from crypto_bot.reporting.security_alerts import SecurityAlertManager

                SecurityAlertManager(root_dir).emit(
                    "DAILY_LOSS_CIRCUIT_BREAKER",
                    "CRITICAL",
                    "127.0.0.1",
                    "LOCAL",
                    "lighter_mainnet",
                    (
                        f"本番口座が直近{lookback_hours:.0f}時間ピーク比 -{abs(max_daily_drop_pct):.1f}% に到達 "
                        f"({dd_24h_pct:+.2f}%, ${peak_24h:.2f}->${equity_usd:.2f})。"
                        f"{cooldown_hours:.0f}時間（{st['cooldown_until_jst']} まで）新規エントリーを自動停止しました。"
                    ),
                )
            except Exception as exc:
                logger.warning("Failed sending daily loss alert: %s", exc)
    else:
        st["tripped"] = False
        st.setdefault("tripped_at_jst", None)
        st.setdefault("cooldown_until_utc", None)
        st.setdefault("cooldown_until_jst", None)
        st.setdefault("alert_sent", False)

    save_json_state(p, st)
    return st


def check_pretrade_max_loss(
    notional_usd: float,
    sl_dist_pct: float,
    equity_usd: float,
    *,
    max_single_loss_pct: float = 3.5,
    slippage_buffer_pct: float = 0.008,
) -> tuple[bool, str]:
    """Mechanical pre-trade max-loss gate: guarantees bounded worst-case single-trade loss.

    Every new entry MUST declare a positive stop-loss distance (`sl_dist_pct > 0`).
    Computes `worst_loss_pct = (notional_usd * (sl_dist_pct + slippage_buffer_pct)) / equity_usd * 100`.
    """
    if equity_usd <= 0.0 or notional_usd <= 0.0:
        return False, "INVALID_EQUITY_OR_NOTIONAL"
    if not math.isfinite(sl_dist_pct) or sl_dist_pct <= 0.0:
        return False, "MISSING_NAMED_STOP_LOSS"
    eff_loss_usd = notional_usd * (sl_dist_pct + slippage_buffer_pct)
    loss_pct = (eff_loss_usd / equity_usd) * 100.0
    if loss_pct > max_single_loss_pct:
        return False, f"PRETRADE_MAX_LOSS_EXCEEDED({loss_pct:.2f}%>{max_single_loss_pct:.1f}%)"
    return True, f"OK(max_loss={loss_pct:.2f}%)"


# ---------------------------------------------------------------------------
# 3. Single-Pool Lock, Ownership Registry & Ops Proposal Queue
# ---------------------------------------------------------------------------

def lighter_pool_lock_path(root_dir: Path, mainnet: bool) -> Path:
    name = "lighter_mainnet_account.lock" if mainnet else "lighter_testnet_account.lock"
    return root_dir / "data" / name


def lighter_owners_path(root_dir: Path, mainnet: bool) -> Path:
    name = "lighter_mainnet_owners.json" if mainnet else "lighter_testnet_owners.json"
    return root_dir / "data" / name


def load_lighter_owners(root_dir: Path, mainnet: bool) -> dict[str, str]:
    path = lighter_owners_path(root_dir, mainnet)
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).upper(): str(v) for k, v in raw.items()}
    except Exception:
        pass
    return {}


def save_lighter_owners(root_dir: Path, owners: dict[str, str], mainnet: bool) -> None:
    path = lighter_owners_path(root_dir, mainnet)
    save_json_state(path, dict(sorted(owners.items())))


def reconcile_lighter_owners(owners: dict[str, str], live_pos: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Drop closed symbols from ownership registry while preserving active owners."""
    live_syms = {s.upper() for s in live_pos.keys()}
    return {sym: owner for sym, owner in owners.items() if sym.upper() in live_syms}


def scale_up_advisory(equity_usd: float) -> dict[str, Any]:
    """Return Option-A hybrid scale-up advisory once single-pool equity reaches $3,000+."""
    should_split = equity_usd >= HYBRID_SCALE_UP_THRESHOLD_USD
    return {
        "equity_usd": round(equity_usd, 2),
        "hybrid_threshold_usd": HYBRID_SCALE_UP_THRESHOLD_USD,
        "recommend_hybrid_option_a": should_split,
        "note": (
            "Equity >= $3,000: recommend enabling Option A (Hyperliquid + Lighter hybrid) for deeper alt liquidity."
            if should_split
            else "Single-pool Lighter 0%-fee mode optimal at current equity."
        ),
    }


def ops_proposals_path(root_dir: Path) -> Path:
    return root_dir / "data" / "ops_proposals.json"


def load_ops_proposals(root_dir: Path) -> list[dict[str, Any]]:
    p = ops_proposals_path(root_dir)
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return list(raw) if isinstance(raw, list) else []
    except Exception:
        return []


def upsert_ops_proposal(
    root_dir: Path,
    prop_id: str,
    title: str,
    detail: str,
    category: str = "SCALE_UP",
) -> None:
    """Add an asynchronous human-decision proposal (`PENDING` / `APPROVED` / `REJECTED` / `HOLD`)."""
    items = load_ops_proposals(root_dir)
    for it in items:
        if it.get("id") == prop_id:
            return  # Preserve existing human decision
    items.append({
        "id": prop_id,
        "title": title,
        "detail": detail,
        "category": category,
        "status": "PENDING",
        "created_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "decided_jst": None,
    })
    p = ops_proposals_path(root_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


def decide_ops_proposal(root_dir: Path, prop_id: str, decision: str) -> bool:
    norm = decision.upper()
    if norm not in ("APPROVED", "REJECTED", "HOLD", "PENDING"):
        return False
    items = load_ops_proposals(root_dir)
    changed = False
    for it in items:
        if it.get("id") == prop_id:
            it["status"] = norm
            it["decided_jst"] = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
            changed = True
            break
    if changed:
        p = ops_proposals_path(root_dir)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    return changed


def sync_auto_ops_proposals(root_dir: Path, equity_usd: float) -> list[dict[str, Any]]:
    """Auto-generate infrastructure scaling proposals when pool equity reaches configured thresholds."""
    if equity_usd >= HYBRID_SCALE_UP_THRESHOLD_USD:
        upsert_ops_proposal(
            root_dir,
            "multi_venue_scale_up",
            "Equity threshold reached: evaluate multi-venue liquidity routing",
            f"Current pool equity ${equity_usd:,.2f} exceeded ${HYBRID_SCALE_UP_THRESHOLD_USD:,.0f}.",
            category="SCALE_UP",
        )
    return load_ops_proposals(root_dir)



# ---------------------------------------------------------------------------
# 4. Signer Connection, Active Orders & Emergency Cleanup
# ---------------------------------------------------------------------------

async def connect_lighter_signer(
    base_url: str,
    account_index: int,
    api_key_index: int,
    api_priv_key: str,
) -> Any:
    """Create & verify Lighter SignerClient with 4-attempt exponential backoff on 429 / code 23000."""
    import lighter

    last_chk: Any = None
    client = None
    for attempt, wait_s in enumerate((0.0, 2.0, 5.0, 10.0), start=1):
        if wait_s > 0.0:
            await asyncio.sleep(wait_s)
        chain_id = 304 if ("mainnet" in base_url.lower()) else 300
        client = lighter.SignerClient(
            url=base_url,
            account_index=account_index,
            api_private_keys={api_key_index: api_priv_key},
            chain_id=chain_id,
        )
        last_chk = client.check_client()
        if last_chk is None:
            return client
        await client.close()
        client = None
        err_s = str(last_chk)
        if "23000" in err_s or "Too Many Requests" in err_s or "429" in err_s:
            logger.warning("Lighter check_client rate-limited (attempt %d/4): %s", attempt, err_s)
            continue
        break
    raise RuntimeError(f"Lighter SignerClient check failed after retries: {last_chk}")


def fetch_active_orders_for_market(
    base_url: str,
    account_index: int,
    market_id: int,
    auth_token: str,
) -> list[dict[str, Any]]:
    """Fetch active open orders for one Lighter market using an API auth token."""
    clean = base_url.strip().rstrip("/")
    r = requests.get(
        f"{clean}/api/v1/accountActiveOrders",
        params={"account_index": account_index, "market_id": market_id},
        headers={"Authorization": auth_token},
        timeout=10,
    )
    if r.status_code != 200:
        raise RuntimeError(f"accountActiveOrders failed ({r.status_code}): {r.text[:200]}")
    data = r.json()
    return list(data.get("orders") or [])


def is_lighter_unprotectable_dust_position(qty: float, book: dict[str, Any] | None) -> bool:
    """Return True when `abs(qty)` is below Lighter's order floor (`min_base_amount` or size step).

    Matches `sync_net_protection_orders` (`NET_FLAT_NO_SL` / `NET_DUST_NO_SL`) so the 15-min
    naked-position watchdog does not false-alert on opposite-sleeve netting dust that cannot
    accept an exchange-side `reduce_only` SL order.
    """
    abs_qty = abs(float(qty or 0.0))
    if abs_qty <= 1e-12:
        return True
    if not isinstance(book, dict):
        return False
    min_base = float(book.get("min_base_amount") or 0.0)
    if abs_qty < max(min_base, 1e-12):
        return True
    sz_dec_raw = book.get("supported_size_decimals")
    if sz_dec_raw is not None:
        if to_scaled_int(abs_qty, int(sz_dec_raw), round_down=True) <= 0:
            return True
    return False


async def check_mainnet_naked_positions_async(root_dir: Path) -> list[str]:
    """Verify every open Lighter Mainnet position has at least one Reduce-Only protective order."""
    if os.environ.get("ALLOW_MAINNET_TRADING", "").strip() != "1":
        return []
    account_index = int(os.environ.get("LIGHTER_MAINNET_ACCOUNT_INDEX", "0"))
    api_key_index = int(os.environ.get("LIGHTER_MAINNET_API_KEY_INDEX", "0"))
    api_priv_key = os.environ.get("LIGHTER_MAINNET_API_PRIVATE_KEY", "").strip()
    if account_index <= 0 or not api_priv_key:
        return []

    acc, perp_books = fetch_lighter_account_and_books(
        LIGHTER_MAINNET_URL, account_index, allow_mainnet=True, root_dir=root_dir
    )
    mid_to_sym = {int(b["market_id"]): sym for sym, b in perp_books.items()}
    live_pos = extract_open_positions(acc, mid_to_sym)
    if not live_pos:
        return []

    protectable_pos = {
        sym: pos
        for sym, pos in live_pos.items()
        if not is_lighter_unprotectable_dust_position(float(pos.get("qty") or 0.0), perp_books.get(sym))
    }
    if not protectable_pos:
        return []

    client = await connect_lighter_signer(LIGHTER_MAINNET_URL, account_index, api_key_index, api_priv_key)
    naked: list[str] = []
    try:
        tok, err = client.create_auth_token_with_expiry(api_key_index=api_key_index)
        if err or not tok:
            return []
        for sym, pos in protectable_pos.items():
            mid = int(pos["market_id"])
            ords = fetch_active_orders_for_market(LIGHTER_MAINNET_URL, account_index, mid, tok)
            has_reduce = any(bool(o.get("reduce_only", False)) for o in ords)
            if not has_reduce:
                naked.append(sym)
    finally:
        await client.close()
    return naked


def check_mainnet_naked_positions(root_dir: Path) -> list[str]:
    """Synchronous helper for dashboard 15-min watchdog to detect unprotected Mainnet positions."""
    try:
        return asyncio.run(check_mainnet_naked_positions_async(root_dir))
    except Exception as exc:
        logger.warning("Mainnet SL watchdog check skipped: %s", exc)
        return []


async def _fetch_lighter_account_trades_async(
    root_dir: Path,
    account_index: int,
    api_key_index: int,
    api_priv_key: str,
    mid_to_sym: dict[int, str],
    limit: int = 40,
) -> list[dict[str, Any]]:
    import lighter

    client = await connect_lighter_signer(LIGHTER_MAINNET_URL, account_index, api_key_index, api_priv_key)
    try:
        tok, err = client.create_auth_token_with_expiry(api_key_index=api_key_index)
        if err or not tok:
            return []
        cfg = lighter.Configuration(host=LIGHTER_MAINNET_URL)
        async with lighter.ApiClient(cfg) as api_client:
            oapi = lighter.OrderApi(api_client)
            resp = await oapi.trades(
                sort_by="timestamp",
                sort_dir="desc",
                limit=min(100, max(1, int(limit))),
                authorization=tok,
                account_index=account_index,
            )
            d = resp.to_dict() if hasattr(resp, "to_dict") else resp
            raw_trades = list(d.get("trades") or [])
    finally:
        await client.close()

    out: list[dict[str, Any]] = []
    for t in raw_trades:
        mid = int(t.get("market_id", -1))
        sym = mid_to_sym.get(mid, f"MKT#{mid}")
        ts_ms = int(t.get("timestamp") or 0)
        ts_jst = (
            datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
            .astimezone(JST)
            .strftime("%Y-%m-%d %H:%M:%S JST")
            if ts_ms > 0
            else "-"
        )
        bid_id = int(t.get("bid_account_id") or 0)
        ask_id = int(t.get("ask_account_id") or 0)
        is_buy = bid_id == account_index
        is_maker_ask = bool(t.get("is_maker_ask", False))
        role = ("Maker" if not is_maker_ask else "Taker") if is_buy else ("Maker" if is_maker_ask else "Taker")
        fee_raw = t.get("maker_fee") if role == "Maker" else t.get("taker_fee")
        fee_usd = float(fee_raw) if fee_raw is not None else 0.0
        out.append(
            {
                "trade_id": str(t.get("trade_id") or ""),
                "timestamp_ms": ts_ms,
                "ts_jst": ts_jst,
                "symbol": sym,
                "side": "BUY" if is_buy else ("SELL" if ask_id == account_index else "-"),
                "role": role,
                "price": float(t.get("price") or 0.0),
                "size": float(t.get("size") or 0.0),
                "usd_amount": float(t.get("usd_amount") or 0.0),
                "fee_usd": fee_usd,
                "type": str(t.get("type") or "trade"),
            }
        )
    out.sort(key=lambda x: x["timestamp_ms"], reverse=True)
    return out


def fetch_lighter_account_trades_cached(
    root_dir: Path,
    mid_to_sym: dict[int, str],
    limit: int = 40,
    ttl_sec: float = 45.0,
) -> list[dict[str, Any]]:
    """Fetch recent Lighter Mainnet account fills with 45s file cache (and stale fallback)."""
    _load_dotenv_if_present(root_dir)
    account_index = int(os.environ.get("LIGHTER_MAINNET_ACCOUNT_INDEX", "0"))
    api_key_index = int(os.environ.get("LIGHTER_MAINNET_API_KEY_INDEX", "0"))
    api_priv_key = os.environ.get("LIGHTER_MAINNET_API_PRIVATE_KEY", "").strip()
    if account_index <= 0 or not api_priv_key:
        return []

    cache_path = root_dir / "data" / "api_cache" / f"lighter_mainnet_trades_{account_index}_{limit}.json"
    stale_rows: list[dict[str, Any]] = []
    if cache_path.exists():
        try:
            cached_obj = json.loads(cache_path.read_text(encoding="utf-8"))
            age = datetime.now(timezone.utc).timestamp() - float(cached_obj.get("ts_epoch") or 0.0)
            stale_rows = list(cached_obj.get("trades") or [])
            if age < ttl_sec and stale_rows:
                return stale_rows
        except Exception:
            stale_rows = []

    try:
        rows = asyncio.run(
            _fetch_lighter_account_trades_async(
                root_dir, account_index, api_key_index, api_priv_key, mid_to_sym, limit=limit
            )
        )
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"ts_epoch": datetime.now(timezone.utc).timestamp(), "trades": rows}, ensure_ascii=False),
            encoding="utf-8",
        )
        tmp.replace(cache_path)
        return rows
    except Exception as exc:
        logger.warning("Mainnet fills fetch failed (returning %d stale rows): %s", len(stale_rows), exc)
        return stale_rows


async def cancel_lighter_wick_bid_for_symbol(
    root_dir: Path,
    client: Any,
    api_key_index: int,
    base_url: str,
    account_index: int,
    symbol: str,
    market_id: int,
    mainnet: bool,
) -> int:
    """Cancel any resting Maker-Sleeve limit bid on `symbol` before 1H/4H/Neutral-Sleeve sleeve enters it."""
    st_path = root_dir / "data" / ("lighter_mainnet_maker_state.json" if mainnet else "lighter_testnet_maker_state.json")
    if not st_path.exists():
        return 0
    try:
        st = json.loads(st_path.read_text(encoding="utf-8"))
    except Exception:
        return 0
    resting = st.get("resting_bids") or {}
    rb = resting.get(symbol)
    if not rb:
        return 0

    cancelled = 0
    cancel_failed = False
    try:
        tok, tok_err = client.create_auth_token_with_expiry(api_key_index=api_key_index)
        if tok_err or not tok:
            cancel_failed = True
        else:
            orders = fetch_active_orders_for_market(base_url, account_index, market_id, tok)
            target_coid = int(rb.get("client_order_index") or 0)
            for o in orders:
                o_coid = int(o.get("client_order_index") or o.get("client_order_id") or 0)
                o_idx = int(o.get("order_index") or o.get("order_id") or 0)
                if o_idx > 0 and (target_coid <= 0 or o_coid == target_coid):
                    _, resp_c, err = await client.cancel_order(
                        market_index=market_id,
                        order_index=o_idx,
                    )
                    ok_c, _ = check_lighter_tx_ok(resp_c, err)
                    if ok_c:
                        cancelled += 1
                    else:
                        cancel_failed = True
    except Exception as exc:
        cancel_failed = True
        logger.warning("Failed cancelling Lighter wick bid on %s: %s", symbol, exc)

    if not cancel_failed:
        resting.pop(symbol, None)
        st["resting_bids"] = resting
        save_json_state(st_path, st)
    return cancelled


def clear_all_lighter_sleeve_states(root_dir: Path, mainnet: bool) -> None:
    """Clear owners registry, virtual ledger, 4H swing state, wick state, and Neutral-Sleeve state on Emergency FLATTEN."""
    prefix = "lighter_mainnet" if mainnet else "lighter_testnet"
    owners_p = lighter_owners_path(root_dir, mainnet)
    if owners_p.exists():
        save_lighter_owners(root_dir, {}, mainnet=mainnet)
    ledger_p = lighter_ledger_path(root_dir, mainnet)
    if ledger_p.exists():
        save_lighter_ledger(root_dir, {"version": 2, "positions": {}}, mainnet=mainnet)
    for fname in (f"{prefix}_swing_state.json", f"{prefix}_maker_state.json", f"{prefix}_neutral_state.json"):
        p = root_dir / "data" / fname
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    if "positions" in raw:
                        raw["positions"] = {}
                    if "resting_bids" in raw:
                        raw["resting_bids"] = {}
                    if "open_positions" in raw:
                        raw["open_positions"] = {}
                    save_json_state(p, raw)
            except Exception as exc:
                logger.warning("Failed clearing %s on flatten: %s", fname, exc)


# ---------------------------------------------------------------------------
# 5. Option B: Virtual Sub-Ledger & Multi-Sleeve Position Netting Engine
# ---------------------------------------------------------------------------

def lighter_ledger_path(root_dir: Path, mainnet: bool) -> Path:
    name = "lighter_mainnet_ledger.json" if mainnet else "lighter_testnet_ledger.json"
    return root_dir / "data" / name


def load_lighter_ledger(root_dir: Path, mainnet: bool) -> dict[str, Any]:
    path = lighter_ledger_path(root_dir, mainnet)
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("positions"), dict):
                return raw
            raise ValueError("Invalid virtual ledger structure")
        except Exception as exc:
            bak = path.with_suffix(".corrupt.bak")
            try:
                bak.write_bytes(path.read_bytes())
            except Exception:
                pass
            logger.error("CRITICAL: Corrupt virtual ledger %s (%s); backed up to %s", path, exc, bak)
            raise RuntimeError(f"Corrupt virtual ledger {path}: {exc}") from exc
    return {"version": 2, "positions": {}}


def save_lighter_ledger(root_dir: Path, ledger: dict[str, Any], mainnet: bool) -> None:
    path = lighter_ledger_path(root_dir, mainnet)
    clean_pos: dict[str, dict[str, dict[str, Any]]] = {}
    for sleeve, smap in sorted((ledger.get("positions") or {}).items()):
        if isinstance(smap, dict) and smap:
            clean_pos[str(sleeve)] = {str(k).upper(): v for k, v in sorted(smap.items()) if float(v.get("qty", 0.0)) > 1e-12}
    out = {"version": 2, "positions": clean_pos}
    save_json_state(path, out)


def hydrate_ledger_sl_tp_from_states(root_dir: Path, ledger: dict[str, Any], mainnet: bool) -> bool:
    """Fill any missing `sl_px`/`tp_px` in virtual ledger entries from each sleeve's local state file."""
    prefix = "lighter_mainnet" if mainnet else "lighter_testnet"
    sources = (
        ("sleeve_intraday", f"{prefix}_state.json", "positions", "sl_px", "tp_px"),
        ("sleeve_swing", f"{prefix}_swing_state.json", "positions", "sl_px", "tp_px"),
        ("sleeve_neutral", f"{prefix}_neutral_state.json", "positions", "catastrophe_sl_px", None),
        ("sleeve_maker", f"{prefix}_maker_state.json", "open_positions", "sl_px", "tp_px"),
    )
    changed = False
    pos_root = ledger.get("positions") or {}
    for sleeve, fname, pkey, sl_k, tp_k in sources:
        smap = pos_root.get(sleeve)
        if not isinstance(smap, dict) or not smap:
            continue
        sp = root_dir / "data" / fname
        if not sp.exists():
            continue
        try:
            raw = json.loads(sp.read_text(encoding="utf-8"))
            st_pos = raw.get(pkey) or {}
        except Exception:
            continue
        for sym_u, entry in smap.items():
            st_e = st_pos.get(sym_u)
            if not isinstance(st_e, dict):
                continue
            if entry.get("sl_px") is None and sl_k and st_e.get(sl_k) is not None:
                entry["sl_px"] = float(st_e[sl_k])
                changed = True
            if entry.get("tp_px") is None and tp_k and st_e.get(tp_k) is not None:
                entry["tp_px"] = float(st_e[tp_k])
                changed = True
    return changed


def bootstrap_ledger_if_needed(
    root_dir: Path,
    live_pos: dict[str, dict[str, Any]],
    owners: dict[str, str],
    mainnet: bool,
) -> dict[str, Any]:
    """Load virtual sub-ledger; on first upgrade, migrate existing single-owner live positions cleanly."""
    path = lighter_ledger_path(root_dir, mainnet)
    if path.exists():
        led = load_lighter_ledger(root_dir, mainnet)
        hydrate_ledger_sl_tp_from_states(root_dir, led, mainnet=mainnet)
        return led

    pos_by_sleeve: dict[str, dict[str, dict[str, Any]]] = {}
    for sym, ex_p in live_pos.items():
        sym_u = sym.upper()
        owner_raw = owners.get(sym_u, "sleeve_intraday")
        owner = owner_raw.split("+")[0].strip() if "+" in owner_raw else owner_raw
        pos_by_sleeve.setdefault(owner, {})[sym_u] = {
            "side": int(ex_p["side"]),
            "qty": float(ex_p["qty"]),
            "entry_px": float(ex_p.get("entry_px") or 0.0),
            "sl_px": None,
            "tp_px": None,
        }
    ledger = {"version": 2, "positions": pos_by_sleeve}
    hydrate_ledger_sl_tp_from_states(root_dir, ledger, mainnet=mainnet)
    return ledger


def get_symbol_sleeves(ledger: dict[str, Any], symbol: str) -> dict[str, dict[str, Any]]:
    """Return `{sleeve: entry}` for every sleeve holding a virtual position on `symbol`."""
    sym_u = symbol.upper()
    out: dict[str, dict[str, Any]] = {}
    for sleeve, smap in (ledger.get("positions") or {}).items():
        if isinstance(smap, dict) and sym_u in smap and float(smap[sym_u].get("qty", 0.0)) > 1e-12:
            out[str(sleeve)] = smap[sym_u]
    return out


def set_ledger_position(
    ledger: dict[str, Any],
    sleeve: str,
    symbol: str,
    side: int,
    qty: float,
    entry_px: float,
    sl_px: float | None = None,
    tp_px: float | None = None,
) -> None:
    sym_u = symbol.upper()
    pos_map = ledger.setdefault("positions", {})
    smap = pos_map.setdefault(sleeve, {})
    if abs(qty) <= 1e-12 or side == 0:
        smap.pop(sym_u, None)
        return
    smap[sym_u] = {
        "side": 1 if side > 0 else -1,
        "qty": float(abs(qty)),
        "entry_px": float(entry_px),
        "sl_px": float(sl_px) if sl_px is not None else None,
        "tp_px": float(tp_px) if tp_px is not None else None,
    }


def remove_ledger_position(ledger: dict[str, Any], sleeve: str, symbol: str) -> None:
    sym_u = symbol.upper()
    smap = (ledger.get("positions") or {}).get(sleeve)
    if isinstance(smap, dict):
        smap.pop(sym_u, None)


def owners_summary_from_ledger(ledger: dict[str, Any], live_pos: dict[str, dict[str, Any]]) -> dict[str, str]:
    """Build backward-compatible `owners.json` summary (`"sleeve_intraday"` or `"sleeve_intraday+sleeve_swing"`)."""
    by_sym: dict[str, list[str]] = {}
    for sleeve, smap in sorted((ledger.get("positions") or {}).items()):
        if not isinstance(smap, dict):
            continue
        for sym, entry in smap.items():
            if float(entry.get("qty", 0.0)) > 1e-12:
                by_sym.setdefault(sym.upper(), []).append(str(sleeve))
    # Include any symbol active on exchange or in virtual ledger (even if netted to 0)
    out: dict[str, str] = {}
    for sym, sls in sorted(by_sym.items()):
        out[sym] = "+".join(sls)
    for sym in live_pos:
        sym_u = sym.upper()
        if sym_u not in out:
            out[sym_u] = "sleeve_intraday"
    return out


def ledger_net_signed_qty(ledger: dict[str, Any], symbol: str, exclude_sleeve: str | None = None) -> float:
    sym_u = symbol.upper()
    total = 0.0
    for sleeve, smap in (ledger.get("positions") or {}).items():
        if exclude_sleeve is not None and sleeve == exclude_sleeve:
            continue
        if isinstance(smap, dict) and sym_u in smap:
            e = smap[sym_u]
            total += int(e.get("side", 0)) * float(e.get("qty", 0.0))
    return total


def reconcile_ledger_with_exchange(
    ledger: dict[str, Any],
    live_pos: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Reconcile virtual sub-ledger against Lighter live exchange net positions.

    Returns `{sleeve: [closed_symbols...]}` for sleeves whose exchange position disappeared.
    Carefully preserves perfectly hedged multi-sleeve pairs (`expected_net ~= 0` AND `live_net == 0`).
    """
    closed_by_sleeve: dict[str, list[str]] = {}
    all_syms: set[str] = set()
    for smap in (ledger.get("positions") or {}).values():
        if isinstance(smap, dict):
            all_syms.update(s.upper() for s in smap.keys())

    for sym in sorted(all_syms):
        holders = get_symbol_sleeves(ledger, sym)
        if not holders:
            continue
        expected_net = sum(int(e["side"]) * float(e["qty"]) for e in holders.values())
        ex = live_pos.get(sym)
        live_net = (int(ex["side"]) * float(ex["qty"])) if ex is not None else 0.0
        max_leg = max(float(e["qty"]) for e in holders.values())
        tol = max(1e-7, max_leg * 0.02)

        if len(holders) == 1:
            sole_sleeve = next(iter(holders.keys()))
            if ex is None or abs(live_net) <= 1e-12:
                remove_ledger_position(ledger, sole_sleeve, sym)
                closed_by_sleeve.setdefault(sole_sleeve, []).append(sym)
            elif (int(ex["side"]) * int(holders[sole_sleeve]["side"])) > 0:
                # Sync minor fill/rounding qty difference with exchange
                holders[sole_sleeve]["qty"] = float(ex["qty"])
                if ex.get("entry_px"):
                    holders[sole_sleeve]["entry_px"] = float(ex["entry_px"])
            else:
                logger.error(
                    "CRITICAL: Single-sleeve sign inversion on %s (%s ledger side=%d vs live side=%d)!",
                    sym, sole_sleeve, int(holders[sole_sleeve]["side"]), int(ex["side"]),
                )
                closed_by_sleeve.setdefault("_sign_mismatch", []).append(sym)
            continue

        # Multi-sleeve symbol (n >= 2)
        if abs(live_net - expected_net) <= tol:
            # Exact match (including perfectly hedged expected_net == 0 & live_net == 0!)
            continue

        if ex is None and abs(expected_net) > tol:
            # Exchange net position completely flattened (e.g., Net Disaster SL or manual close)
            for sl in list(holders.keys()):
                remove_ledger_position(ledger, sl, sym)
                closed_by_sleeve.setdefault(sl, []).append(sym)
            continue

        # Partial fill/close on exchange: see if missing delta matches a single sleeve cleanly
        missing = expected_net - live_net
        matched_sl: str | None = None
        for sl, e in holders.items():
            sl_signed = int(e["side"]) * float(e["qty"])
            if abs(sl_signed - missing) <= max(1e-7, abs(sl_signed) * 0.08):
                matched_sl = sl
                break
        if matched_sl is not None:
            remove_ledger_position(ledger, matched_sl, sym)
            closed_by_sleeve.setdefault(matched_sl, []).append(sym)
        else:
            logger.warning(
                "Virtual ledger drift on %s (expected_net=%.6f, live_net=%.6f, holders=%s); preserving virtual state.",
                sym, expected_net, live_net, list(holders.keys()),
            )

    # Detect exchange ghost positions absent from the virtual ledger (never leave untracked live legs!)
    ghost_syms = sorted(sym.upper() for sym in live_pos.keys() if sym.upper() not in all_syms)
    if ghost_syms:
        logger.error("CRITICAL: Untracked exchange ghost position(s) absent from virtual ledger: %s", ghost_syms)
        closed_by_sleeve["_untracked_ghosts"] = ghost_syms
    return closed_by_sleeve


def compute_sleeve_order_plan(
    old_net_signed: float,
    delta_signed: float,
) -> dict[str, Any]:
    """Compute exact Lighter order direction & `reduce_only` flag for a sleeve delta.

    CRITICAL SAFETY INVARIANT:
      `reduce_only=True` is ONLY valid when `new_net` has the SAME sign as `old_net` (or zero)
      AND `abs(new_net) < abs(old_net)`. Whenever a sleeve exit crosses zero (e.g. closing an
      offsetting short restores another sleeve's long), `reduce_only` MUST be `False`!
    """
    new_net = old_net_signed + delta_signed
    is_ask = delta_signed < 0.0
    qty = abs(delta_signed)
    same_side_or_flat = (old_net_signed * new_net) >= -1e-12
    strictly_smaller = abs(new_net) <= abs(old_net_signed) + 1e-12
    is_pure_reduction = (abs(old_net_signed) > 1e-12) and same_side_or_flat and strictly_smaller
    return {
        "is_ask": is_ask,
        "qty": qty,
        "reduce_only": bool(is_pure_reduction),
        "old_net_signed": old_net_signed,
        "new_net_signed": new_net,
    }


def projected_pool_exposure(
    ledger: dict[str, Any],
    live_pos: dict[str, dict[str, Any]],
    equity_usd: float,
    symbol: str,
    delta_signed_qty: float,
    ref_px: float,
) -> tuple[float, float, float]:
    """Return `(proj_exchange_gross_lev, proj_exchange_net_lev, proj_virtual_gross_lev)` after applying delta."""
    eq = max(float(equity_usd), 1.0)
    sym_u = symbol.upper()

    # Build current exchange signed notionals
    net_usd_map: dict[str, float] = {}
    for s, ex in live_pos.items():
        su = s.upper()
        px = (float(ex["pos_val"]) / max(float(ex["qty"]), 1e-12)) if float(ex["qty"]) > 1e-12 else 0.0
        net_usd_map[su] = int(ex["side"]) * float(ex["qty"]) * px

    # Apply delta to target symbol
    cur_sym_qty = (int(live_pos[sym_u]["side"]) * float(live_pos[sym_u]["qty"])) if sym_u in live_pos else 0.0
    net_usd_map[sym_u] = (cur_sym_qty + delta_signed_qty) * ref_px

    proj_ex_gross = sum(abs(v) for v in net_usd_map.values()) / eq
    proj_ex_net = sum(net_usd_map.values()) / eq

    # Compute virtual gross across all sleeves + proposed delta magnitude
    virt_usd = 0.0
    for smap in (ledger.get("positions") or {}).values():
        if not isinstance(smap, dict):
            continue
        for s, e in smap.items():
            su = s.upper()
            if su == sym_u:
                px = ref_px
            elif su in live_pos and float(live_pos[su]["qty"]) > 1e-12:
                px = float(live_pos[su]["pos_val"]) / float(live_pos[su]["qty"])
            else:
                px = float(e.get("entry_px") or 0.0)
            virt_usd += abs(float(e.get("qty", 0.0))) * px
    virt_usd += abs(delta_signed_qty) * ref_px
    proj_virt_gross = virt_usd / eq
    return proj_ex_gross, proj_ex_net, proj_virt_gross


def compute_cross_sleeve_dir_coin_headroom(
    ledger: dict[str, Any],
    symbol: str,
    side: int,
    equity_usd: float,
    ref_px: float,
    *,
    max_dir_coin_weight: float = CROSS_SLEEVE_DIR_COIN_CAP,
    directional_sleeves: tuple[str, ...] = DIRECTIONAL_SLEEVES,
) -> tuple[float, float]:
    """Return `(cur_same_dir_weight, remaining_headroom_weight)` on `symbol` across directional sleeves.

    Prevents `sleeve_swing` and `sleeve_intraday` from double-stacking the same coin in the same direction
    above `max_dir_coin_weight` (default 0.85x of equity). Opposite-direction positions offset risk
    and do not consume same-direction headroom. Market-neutral sleeves (e.g. `sleeve_neutral`) are excluded.
    """
    eq = max(float(equity_usd), 1.0)
    sym_u = symbol.upper()
    sd = 1 if int(side) > 0 else (-1 if int(side) < 0 else 0)
    if sd == 0:
        return 0.0, max(0.0, float(max_dir_coin_weight))

    same_dir_usd = 0.0
    pos_map = ledger.get("positions") or {}
    for sleeve in directional_sleeves:
        smap = pos_map.get(sleeve)
        if not isinstance(smap, dict):
            continue
        e = smap.get(sym_u)
        if not isinstance(e, dict):
            continue
        e_side = int(e.get("side") or 0)
        e_qty = abs(float(e.get("qty") or 0.0))
        if e_side == sd and e_qty > 1e-12:
            px = float(ref_px) if (ref_px and math.isfinite(ref_px) and ref_px > 0.0) else float(e.get("entry_px") or 0.0)
            same_dir_usd += e_qty * max(px, 0.0)

    cur_w = same_dir_usd / eq
    rem_w = max(0.0, float(max_dir_coin_weight) - cur_w)
    return cur_w, rem_w


async def cancel_reduce_only_orders_for_market(
    client: Any,
    api_key_index: int,
    base_url: str,
    account_index: int,
    market_id: int,
    *,
    exclude_coids: set[int] | None = None,
) -> int:
    """Cancel active `reduce_only` TP/SL orders on `market_id` (optionally sparing newly placed `exclude_coids`)."""
    cancelled = 0
    keep = exclude_coids or set()
    try:
        tok, tok_err = client.create_auth_token_with_expiry(api_key_index=api_key_index)
        if tok_err or not tok:
            return 0
        orders = fetch_active_orders_for_market(base_url, account_index, market_id, tok)
        for o in orders:
            o_idx = int(o.get("order_index") or o.get("order_id") or 0)
            o_coid = int(o.get("client_order_index") or o.get("client_order_id") or 0)
            if o_coid and o_coid in keep:
                continue
            if o_idx > 0 and bool(o.get("reduce_only", False)):
                _, resp_c, err = await client.cancel_order(
                    market_index=market_id,
                    order_index=o_idx,
                )
                ok_c, _ = check_lighter_tx_ok(resp_c, err)
                if ok_c:
                    cancelled += 1
    except Exception as exc:
        logger.warning("Failed cancelling reduce_only orders on market %d: %s", market_id, exc)
    return cancelled


async def retry_lighter_tx_call(
    call_factory: Any,
    *,
    max_attempts: int = 3,
    base_delay_s: float = 0.7,
) -> tuple[Any, Any, Any]:
    """Retry transient network/timeout exceptions on Lighter async order RPCs.

    Never raises transport/timeout exceptions (such as WinError 121 / aiohttp ClientOSError)
    out of protection-order sync so an already-filled position cannot be left unpersisted.
    """
    last_exc: Exception | None = None
    attempts = max(1, int(max_attempts))
    for attempt in range(attempts):
        try:
            return await call_factory()
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                delay = max(0.0, float(base_delay_s)) * (2 ** attempt)
                logger.warning(
                    "Transient Lighter RPC error (attempt %d/%d): %s; retrying in %.2fs",
                    attempt + 1,
                    attempts,
                    exc,
                    delay,
                )
                if delay > 0.0:
                    await asyncio.sleep(delay)
    return None, None, f"EXC:{type(last_exc).__name__}:{last_exc}"


async def poll_lighter_position_fill(
    base_url: str,
    account_index: int,
    mid_to_sym: dict[int, str],
    symbol: str,
    pre_signed: float,
    min_abs_delta: float,
    *,
    expected_dir: int = 0,
    allow_mainnet: bool = True,
    delays: tuple[float, ...] = (0.65, 0.90, 1.25),
) -> tuple[bool, float, dict[str, dict[str, Any]]]:
    """Poll Lighter account state with bounded retries to confirm an IOC fill.

    Prevents false `UNFILLED` ledger drift when Lighter L2 position reflection lags > 0.55s.
    Returns `(filled, post_signed, live_positions_dict)`.
    """
    sym_u = symbol.upper()
    post_signed = float(pre_signed)
    pos_chk: dict[str, dict[str, Any]] = {}
    eff_min = max(1e-7, float(min_abs_delta))

    for delay in delays:
        if delay > 0.0:
            await asyncio.sleep(delay)
        try:
            acc_chk, _ = fetch_lighter_account_and_books(
                base_url, account_index, allow_mainnet=allow_mainnet
            )
            pos_chk = extract_open_positions(acc_chk, mid_to_sym)
        except Exception as exc:
            logger.warning("Fill poll transient fetch error on %s: %s", sym_u, exc)
            continue
        post_ex = pos_chk.get(sym_u)
        post_signed = (int(post_ex["side"]) * float(post_ex["qty"])) if post_ex else 0.0
        delta = post_signed - pre_signed
        dir_ok = True if expected_dir == 0 else (delta * expected_dir > 0)
        if dir_ok and abs(delta) >= eff_min:
            return True, post_signed, pos_chk
    return False, post_signed, pos_chk


async def sync_net_protection_orders(
    client: Any,
    api_key_index: int,
    base_url: str,
    account_index: int,
    ledger: dict[str, Any],
    symbol: str,
    book: dict[str, Any],
    cur_px: float,
    coid_start: int,
    *,
    multi_sleeve_disaster_sl_pct: float = 0.15,
) -> tuple[int, str]:
    """Synchronize Lighter exchange-side `reduce_only` TP/SL protection for `symbol`.

    - Single-sleeve (`n == 1`): places exact native TP & SL from that sleeve's ledger entry.
    - Multi-sleeve (`n >= 2`): cancels stale mismatched per-sleeve orders and places ONE clean
      Net Disaster Stop covering the live net position (`reduce_only=True`), while each sleeve
      manages its own TP/SL/StepRatchet/TightTrail in software on every bar!
    - Net-zero (`abs(net_qty) < min_base`): cancels all stale reduce-only orders and leaves flat.
    """
    sym_u = symbol.upper()
    mid = int(book["market_id"])
    sz_dec = int(book["supported_size_decimals"])
    px_dec = int(book["supported_price_decimals"])
    min_base = float(book.get("min_base_amount") or 0.0)
    coid = coid_start

    holders = get_symbol_sleeves(ledger, sym_u)
    net_signed = sum(int(e["side"]) * float(e["qty"]) for e in holders.values())
    net_qty = abs(net_signed)
    if net_qty < max(min_base, 1e-12):
        await cancel_reduce_only_orders_for_market(client, api_key_index, base_url, account_index, mid)
        return coid, "NET_FLAT_NO_SL"

    net_side = 1 if net_signed > 0 else -1
    base_int = to_scaled_int(net_qty, sz_dec, round_down=True)
    if base_int <= 0:
        await cancel_reduce_only_orders_for_market(client, api_key_index, base_url, account_index, mid)
        return coid, "NET_DUST_NO_SL"

    new_coids: set[int] = set()
    if len(holders) == 1:
        sole = next(iter(holders.values()))
        tp_px = sole.get("tp_px")
        sl_px = sole.get("sl_px")
        tp_ok = tp_px is None or float(tp_px) <= 0
        sl_ok = False
        sl_clamped = False
        if tp_px is not None and float(tp_px) > 0:
            tp_v = float(tp_px)
            if (net_side == 1 and tp_v > cur_px * 1.001) or (net_side == -1 and tp_v < cur_px * 0.999):
                coid += 1
                tp_int = to_scaled_int(tp_v, px_dec, round_down=(net_side == -1))
                _, resp_tp, tp_err = await retry_lighter_tx_call(
                    lambda: client.create_tp_order(
                        market_index=mid,
                        client_order_index=coid,
                        base_amount=base_int,
                        trigger_price=tp_int,
                        price=tp_int,
                        is_ask=(net_side == 1),
                        reduce_only=True,
                    )
                )
                tp_ok, _ = check_lighter_tx_ok(resp_tp, tp_err)
                if tp_ok:
                    new_coids.add(coid)
        if sl_px is not None and float(sl_px) > 0:
            sl_v = float(sl_px)
        else:
            sl_v = cur_px * (1.0 - multi_sleeve_disaster_sl_pct) if net_side == 1 else cur_px * (1.0 + multi_sleeve_disaster_sl_pct)
            sl_clamped = True
        if net_side == 1 and sl_v >= cur_px * 0.998:
            sl_v = cur_px * 0.996
            sl_clamped = True
        elif net_side == -1 and sl_v <= cur_px * 1.002:
            sl_v = cur_px * 1.004
            sl_clamped = True
        coid += 1
        sl_lim = sl_v * (0.990 if net_side == 1 else 1.010)
        _, resp_sl, sl_err = await retry_lighter_tx_call(
            lambda: client.create_sl_order(
                market_index=mid,
                client_order_index=coid,
                base_amount=base_int,
                trigger_price=to_scaled_int(sl_v, px_dec, round_down=(net_side == 1)),
                price=to_scaled_int(sl_lim, px_dec, round_down=(net_side == 1)),
                is_ask=(net_side == 1),
                reduce_only=True,
            )
        )
        sl_ok, _ = check_lighter_tx_ok(resp_sl, sl_err)
        if sl_ok:
            new_coids.add(coid)
            # Place-Before-Cancel: only cancel old reduce_only orders AFTER the new SL is confirmed!
            await cancel_reduce_only_orders_for_market(
                client, api_key_index, base_url, account_index, mid, exclude_coids=new_coids
            )
        clamp_tag = ",clamped" if sl_clamped else ""
        return coid, f"SINGLE_PROT(tp={tp_ok},sl={sl_ok}{clamp_tag})"

    # Multi-sleeve net disaster stop: protects hardware side without colliding with software sleeve exits
    same_side_sls = [
        float(e["sl_px"])
        for e in holders.values()
        if int(e["side"]) == net_side and e.get("sl_px") is not None and float(e["sl_px"]) > 0
    ]
    if len(same_side_sls) == len(holders):
        sl_v = min(same_side_sls) if net_side == 1 else max(same_side_sls)
    else:
        sl_v = cur_px * (1.0 - multi_sleeve_disaster_sl_pct) if net_side == 1 else cur_px * (1.0 + multi_sleeve_disaster_sl_pct)

    if net_side == 1:
        sl_v = min(sl_v, cur_px * 0.985)
    else:
        sl_v = max(sl_v, cur_px * 1.015)

    coid += 1
    sl_lim = sl_v * (0.985 if net_side == 1 else 1.015)
    _, resp_sl, sl_err = await retry_lighter_tx_call(
        lambda: client.create_sl_order(
            market_index=mid,
            client_order_index=coid,
            base_amount=base_int,
            trigger_price=to_scaled_int(sl_v, px_dec, round_down=(net_side == 1)),
            price=to_scaled_int(sl_lim, px_dec, round_down=(net_side == 1)),
            is_ask=(net_side == 1),
            reduce_only=True,
        )
    )
    sl_ok, _ = check_lighter_tx_ok(resp_sl, sl_err)
    if sl_ok:
        new_coids.add(coid)
        await cancel_reduce_only_orders_for_market(
            client, api_key_index, base_url, account_index, mid, exclude_coids=new_coids
        )
    return coid, f"MULTI_NET_SL(ok={sl_ok},n={len(holders)},sl={sl_v:.4f})"


def require_lighter_mainnet_creds(dry_run: bool = False) -> tuple[int, int, str]:
    """Dual-gate credential loader for Lighter Mainnet."""
    if os.environ.get("ALLOW_MAINNET_TRADING", "").strip() != "1":
        raise RuntimeError("SAFETY BLOCK: Lighter Mainnet requires ALLOW_MAINNET_TRADING=1 in .env.")
    account_index = int(os.environ.get("LIGHTER_MAINNET_ACCOUNT_INDEX", "0"))
    api_key_index = int(os.environ.get("LIGHTER_MAINNET_API_KEY_INDEX", "0"))
    api_priv_key = os.environ.get("LIGHTER_MAINNET_API_PRIVATE_KEY", "").strip()
    if not dry_run and (account_index <= 0 or not api_priv_key):
        raise RuntimeError("Missing LIGHTER_MAINNET_ACCOUNT_INDEX or LIGHTER_MAINNET_API_PRIVATE_KEY in .env.")
    return account_index, api_key_index, api_priv_key
