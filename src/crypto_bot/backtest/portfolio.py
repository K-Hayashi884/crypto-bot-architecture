"""Multi-Asset Shared-Capital Portfolio Backtester + Dual-Timeframe (4H + 1H) Combiner."""

from __future__ import annotations

from dataclasses import dataclass, field
import numpy as np
import pandas as pd

from crypto_bot.backtest.metrics import TradeRecord, compute_performance_metrics
from crypto_bot.config import BacktestConfig


@dataclass
class PortfolioTradeRecord(TradeRecord):
    symbol: str = "BTCUSDT"


@dataclass
class PortfolioBacktestResult:
    name: str
    equity_curve: pd.Series
    drawdown_curve: pd.Series
    trades: list[PortfolioTradeRecord]
    metrics: dict[str, float]
    per_symbol_pnl: dict[str, float] = field(default_factory=dict)


@dataclass
class PortfolioRiskConfig:
    max_open_positions: int = 4
    max_weight_per_coin: float = 0.25
    max_gross_exposure: float = 1.00
    max_net_exposure: float = 0.75


def _rolling_panel_percentile(
    panel: pd.DataFrame,
    prob_series: pd.Series,
    window: int = 400,
) -> np.ndarray:
    """Causal rolling percentile rank of meta probabilities across the universe timeline."""
    vals = prob_series.to_numpy(dtype=np.float64)
    ranks = np.full(len(vals), np.nan, dtype=np.float64)
    hist: list[float] = []
    # Process chronologically by timestamp groups so same-timestamp coins share the same past distribution
    for _, grp_idx in panel.groupby("open_time", sort=True).groups.items():
        idx_arr = np.asarray(grp_idx, dtype=np.int64)
        arr = np.asarray(hist[-window:], dtype=np.float64) if len(hist) >= 40 else None
        batch_valid: list[float] = []
        for i in idx_arr:
            v = vals[i]
            if not np.isfinite(v):
                continue
            ranks[i] = float(np.mean(arr <= v)) if arr is not None else 0.5
            batch_valid.append(float(v))
        hist.extend(batch_valid)
    return ranks


def run_portfolio_backtest(
    panel: pd.DataFrame,
    meta_prob: pd.Series,
    cfg: BacktestConfig,
    risk_cfg: PortfolioRiskConfig,
    target_tf: str = "4h",
    name: str = "portfolio",
    bypass_meta_filter: bool = False,
) -> PortfolioBacktestResult:
    """Simulate a single shared-capital portfolio trading Top-N coins concurrently (zero lookahead)."""
    df = panel.sort_values(["open_time", "symbol"]).reset_index(drop=True)
    probs = meta_prob.reindex(panel.index).reset_index(drop=True)
    # Re-align probabilities after sorting panel
    order = panel.sort_values(["open_time", "symbol"]).index
    probs = meta_prob.loc[order].reset_index(drop=True)

    pct_ranks = _rolling_panel_percentile(df, probs, window=500)
    df["_prob"] = probs.to_numpy(dtype=np.float64)
    df["_rank"] = pct_ranks

    hours_per_bar = 4 if target_tf == "4h" else 1
    bars_per_year = (24 * 365) // hours_per_bar
    max_hold_bars = max(3, cfg.max_holding_hours // hours_per_bar)
    cooldown_bars = max(1, cfg.cooldown_hours // hours_per_bar)

    unique_times = pd.DatetimeIndex(df["open_time"].unique()).sort_values()
    grouped = {t: g for t, g in df.groupby("open_time", sort=False)}

    cash = cfg.initial_capital
    positions: dict[str, dict] = {}
    pending: dict[str, dict] = {}
    cooldowns: dict[str, int] = {}
    prev_signals: dict[str, dict] = {}

    trades: list[PortfolioTradeRecord] = []
    per_symbol_pnl: dict[str, float] = {}
    orders_placed = 0
    equity_vals: list[float] = []

    for t_idx, t in enumerate(unique_times):
        bar_df = grouped[t]
        bar_map = {row["symbol"]: row for row in bar_df.to_dict("records")}

        # Tick cooldowns
        for s in list(cooldowns.keys()):
            cooldowns[s] -= 1
            if cooldowns[s] <= 0:
                del cooldowns[s]

        # Current total mark-to-market equity helper
        def _current_equity() -> float:
            eq = cash
            for sym_p, pos in positions.items():
                px = bar_map[sym_p]["open"] if sym_p in bar_map else pos["last_close"]
                if pos["side"] == 1:
                    eq += pos["notional"] * (px - pos["entry_price"]) / pos["entry_price"]
                else:
                    eq += pos["notional"] * (pos["entry_price"] - px) / pos["entry_price"]
            return eq

        filled_this_bar: set[str] = set()

        # 1. Check pending Maker limit orders (re-checking exposure caps strictly)
        for sym in list(pending.keys()):
            if sym in positions or sym not in bar_map:
                continue
            pend = pending[sym]
            row = bar_map[sym]
            can_fill = (
                (pend["side"] == 1 and row["low"] <= pend["limit_price"])
                or (pend["side"] == -1 and row["high"] >= pend["limit_price"])
            )
            eq_now_p = _current_equity()
            gross_p = sum(p["notional"] for p in positions.values()) / max(eq_now_p, 1.0)
            net_p = sum(p["side"] * p["notional"] for p in positions.values()) / max(eq_now_p, 1.0)
            w_p = pend["size_frac"]
            within_risk = (
                len(positions) < risk_cfg.max_open_positions
                and (gross_p + w_p) <= risk_cfg.max_gross_exposure + 1e-9
                and abs(net_p + pend["side"] * w_p) <= risk_cfg.max_net_exposure + 1e-9
            )
            if can_fill and within_risk and eq_now_p > 0 and cash > 0:
                fill_p = (
                    min(row["open"], pend["limit_price"]) * (1.0 + cfg.slippage_rate)
                    if pend["side"] == 1
                    else max(row["open"], pend["limit_price"]) * (1.0 - cfg.slippage_rate)
                )
                notional = eq_now_p * w_p
                entry_fee = notional * cfg.fee_rate
                cash -= entry_fee
                atr_v = pend["atr"]
                positions[sym] = {
                    "side": pend["side"],
                    "entry_price": fill_p,
                    "entry_time": t,
                    "notional": notional,
                    "size_frac": w_p,
                    "entry_fee": entry_fee,
                    "entry_atr": atr_v,
                    "tp_price": fill_p + cfg.tp_atr_mult * atr_v if pend["side"] == 1 else fill_p - cfg.tp_atr_mult * atr_v,
                    "sl_price": fill_p - cfg.sl_atr_mult * atr_v if pend["side"] == 1 else fill_p + cfg.sl_atr_mult * atr_v,
                    "watermark": fill_p,
                    "bars_held": 0,
                    "last_close": row["close"],
                }
                del pending[sym]
                filled_this_bar.add(sym)
            else:
                pend["ttl"] -= 1
                if pend["ttl"] <= 0:
                    del pending[sym]

        # 2. Rank previous bar's approved signals by meta_prob (highest conviction first)
        if prev_signals and len(positions) < risk_cfg.max_open_positions:
            eq_now = _current_equity()
            gross_exp = sum(p["notional"] for p in positions.values()) / max(eq_now, 1.0)
            net_exp = sum(p["side"] * p["notional"] for p in positions.values()) / max(eq_now, 1.0)

            ranked = sorted(prev_signals.values(), key=lambda x: x["prob"], reverse=True)
            for sig in ranked:
                sym = sig["symbol"]
                if sym in positions or sym in pending or sym in cooldowns or sym not in bar_map:
                    continue
                if len(positions) + len(pending) >= risk_cfg.max_open_positions:
                    break

                row = bar_map[sym]
                side = sig["side"]
                atr_prev = sig["atr"]
                vol_prev = sig["vol"]
                ann_vol = max(vol_prev * np.sqrt(bars_per_year), 0.20) if np.isfinite(vol_prev) else 0.60
                vol_weight = (cfg.target_vol_annual / risk_cfg.max_open_positions) / ann_vol
                kelly_mult = 0.75 if bypass_meta_filter else float(np.clip(0.65 + (sig["prob"] - cfg.min_meta_prob) * 3.0, 0.5, 1.25))
                w = float(np.clip(vol_weight * kelly_mult, 0.08, risk_cfg.max_weight_per_coin))

                # Respect portfolio gross & directional net exposure caps
                if gross_exp + w > risk_cfg.max_gross_exposure:
                    w = max(0.0, risk_cfg.max_gross_exposure - gross_exp)
                if abs(net_exp + side * w) > risk_cfg.max_net_exposure:
                    continue
                if w < 0.05 or eq_now <= 0:
                    continue

                notional = eq_now * w
                orders_placed += 1

                if cfg.execution_mode == "maker":
                    offset = cfg.limit_offset_atr * atr_prev
                    lim_p = row["open"] - offset if side == 1 else row["open"] + offset
                    can_fill = (side == 1 and row["low"] <= lim_p) or (side == -1 and row["high"] >= lim_p)
                    if can_fill:
                        fill_p = (
                            min(row["open"], lim_p) * (1.0 + cfg.slippage_rate)
                            if side == 1
                            else max(row["open"], lim_p) * (1.0 - cfg.slippage_rate)
                        )
                        entry_fee = notional * cfg.fee_rate
                        cash -= entry_fee
                        positions[sym] = {
                            "side": side,
                            "entry_price": fill_p,
                            "entry_time": t,
                            "notional": notional,
                            "size_frac": w,
                            "entry_fee": entry_fee,
                            "entry_atr": atr_prev,
                            "tp_price": fill_p + cfg.tp_atr_mult * atr_prev if side == 1 else fill_p - cfg.tp_atr_mult * atr_prev,
                            "sl_price": fill_p - cfg.sl_atr_mult * atr_prev if side == 1 else fill_p + cfg.sl_atr_mult * atr_prev,
                            "watermark": fill_p,
                            "bars_held": 0,
                            "last_close": row["close"],
                        }
                        filled_this_bar.add(sym)
                        gross_exp += w
                        net_exp += side * w
                    elif cfg.limit_ttl_bars > 1:
                        pending[sym] = {
                            "side": side,
                            "limit_price": lim_p,
                            "atr": atr_prev,
                            "notional": notional,
                            "size_frac": w,
                            "ttl": cfg.limit_ttl_bars - 1,
                        }
                else:
                    fill_p = row["open"] * (1.0 + cfg.slippage_rate) if side == 1 else row["open"] * (1.0 - cfg.slippage_rate)
                    entry_fee = notional * cfg.fee_rate
                    cash -= entry_fee
                    positions[sym] = {
                        "side": side,
                        "entry_price": fill_p,
                        "entry_time": t,
                        "notional": notional,
                        "size_frac": w,
                        "entry_fee": entry_fee,
                        "entry_atr": atr_prev,
                        "tp_price": fill_p + cfg.tp_atr_mult * atr_prev if side == 1 else fill_p - cfg.tp_atr_mult * atr_prev,
                        "sl_price": fill_p - cfg.sl_atr_mult * atr_prev if side == 1 else fill_p + cfg.sl_atr_mult * atr_prev,
                        "watermark": fill_p,
                        "bars_held": 0,
                        "last_close": row["close"],
                    }
                    filled_this_bar.add(sym)
                    gross_exp += w
                    net_exp += side * w

        # 3. Manage active positions (SL -> TP -> Trailing -> Time)
        is_last = t_idx == len(unique_times) - 1
        rt_buf = 2.0 * (cfg.fee_rate + cfg.slippage_rate)
        for sym in list(positions.keys()):
            if sym not in bar_map:
                continue
            pos = positions[sym]
            row = bar_map[sym]
            pos["bars_held"] += 1
            pos["last_close"] = row["close"]

            exit_price = None
            exit_reason = ""
            exit_fee_rate = cfg.fee_rate

            if pos["side"] == 1:
                hit_sl = row["low"] <= pos["sl_price"]
                hit_tp = row["high"] >= pos["tp_price"]
                if hit_sl:
                    stop_slip = max(cfg.slippage_rate, 0.0002)
                    exit_price = pos["sl_price"] * (1.0 - stop_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0006)
                    exit_reason = "TRAIL_SL" if pos["sl_price"] >= pos["entry_price"] else "SL"
                elif hit_tp and sym not in filled_this_bar:
                    exit_price = pos["tp_price"] * (1.0 - cfg.slippage_rate)
                    exit_reason = "TP"
                elif pos["bars_held"] >= max_hold_bars or is_last:
                    time_slip = max(cfg.slippage_rate, 0.0002)
                    exit_price = row["close"] * (1.0 - time_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0006)
                    exit_reason = "TIME"
                elif sym not in filled_this_bar:
                    if row["high"] > pos["watermark"]:
                        pos["watermark"] = row["high"]
                        if (pos["watermark"] - pos["entry_price"]) >= cfg.trailing_trigger_atr * pos["entry_atr"]:
                            pos["sl_price"] = max(
                                pos["sl_price"],
                                pos["entry_price"] * (1.0 + rt_buf),
                                pos["watermark"] - cfg.trailing_dist_atr * pos["entry_atr"],
                            )
            else:
                hit_sl = row["high"] >= pos["sl_price"]
                hit_tp = row["low"] <= pos["tp_price"]
                if hit_sl:
                    stop_slip = max(cfg.slippage_rate, 0.0002)
                    exit_price = pos["sl_price"] * (1.0 + stop_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0006)
                    exit_reason = "TRAIL_SL" if pos["sl_price"] <= pos["entry_price"] else "SL"
                elif hit_tp and sym not in filled_this_bar:
                    exit_price = pos["tp_price"] * (1.0 + cfg.slippage_rate)
                    exit_reason = "TP"
                elif pos["bars_held"] >= max_hold_bars or is_last:
                    time_slip = max(cfg.slippage_rate, 0.0002)
                    exit_price = row["close"] * (1.0 + time_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0006)
                    exit_reason = "TIME"
                elif sym not in filled_this_bar:
                    if row["low"] < pos["watermark"]:
                        pos["watermark"] = row["low"]
                        if (pos["entry_price"] - pos["watermark"]) >= cfg.trailing_trigger_atr * pos["entry_atr"]:
                            pos["sl_price"] = min(
                                pos["sl_price"],
                                pos["entry_price"] * (1.0 - rt_buf),
                                pos["watermark"] + cfg.trailing_dist_atr * pos["entry_atr"],
                            )

            if exit_price is not None:
                gross_ret = (
                    (exit_price - pos["entry_price"]) / pos["entry_price"]
                    if pos["side"] == 1
                    else (pos["entry_price"] - exit_price) / pos["entry_price"]
                )
                gross_pnl = pos["notional"] * gross_ret
                exit_notional = max(0.0, pos["notional"] + gross_pnl)
                exit_fee = exit_notional * exit_fee_rate
                cash += gross_pnl - exit_fee
                net_pnl = gross_pnl - pos["entry_fee"] - exit_fee

                trades.append(
                    PortfolioTradeRecord(
                        symbol=sym,
                        entry_time=pos["entry_time"],
                        exit_time=t,
                        side=pos["side"],
                        entry_price=pos["entry_price"],
                        exit_price=exit_price,
                        size_fraction=pos["size_frac"],
                        gross_return=gross_ret,
                        net_pnl=net_pnl,
                        fees_paid=pos["entry_fee"] + exit_fee,
                        bars_held=pos["bars_held"] * hours_per_bar,
                        exit_reason=exit_reason,
                    )
                )
                per_symbol_pnl[sym] = per_symbol_pnl.get(sym, 0.0) + net_pnl
                del positions[sym]
                cooldowns[sym] = cooldown_bars

        # 4. Mark-to-market equity at bar close
        mtm_eq = cash
        for sym_p, pos in positions.items():
            px = bar_map[sym_p]["close"] if sym_p in bar_map else pos["last_close"]
            if pos["side"] == 1:
                mtm_eq += pos["notional"] * (px - pos["entry_price"]) / pos["entry_price"]
            else:
                mtm_eq += pos["notional"] * (pos["entry_price"] - px) / pos["entry_price"]
        equity_vals.append(mtm_eq)

        # 5. Collect closing signals on bar t for execution at bar t+1
        next_sigs: dict[str, dict] = {}
        for sym, row in bar_map.items():
            side = int(row.get("primary_side", 0))
            if side == 0:
                continue
            atr_v = float(row.get("atr_14", np.nan))
            if not np.isfinite(atr_v) or atr_v <= 0:
                continue
            p_win = float(row["_prob"])
            p_rank = float(row["_rank"])
            approved = bypass_meta_filter or (
                np.isfinite(p_win)
                and p_win >= cfg.min_meta_prob
                and (not np.isfinite(p_rank) or p_rank >= cfg.rolling_rank_pct)
            )
            if approved:
                next_sigs[sym] = {
                    "symbol": sym,
                    "side": side,
                    "prob": 0.55 if bypass_meta_filter else p_win,
                    "atr": atr_v,
                    "vol": float(row.get("realized_vol_24h", 0.008)),
                }
        prev_signals = next_sigs

    eq_series = pd.Series(equity_vals, index=unique_times, name=name)
    dd_series = eq_series / eq_series.cummax() - 1.0
    # Resample to 1h (or keep native) with exact annualization
    bph_metric = 1
    if target_tf == "4h":
        # Convert to hourly forward-filled equity so 4h and 1h metrics/combiner share exact hourly frequency!
        eq_hourly = eq_series.resample("1h").ffill()
        dd_hourly = eq_hourly / eq_hourly.cummax() - 1.0
    else:
        eq_hourly = eq_series
        dd_hourly = dd_series

    metrics = compute_performance_metrics(
        eq_hourly,
        trades,
        cfg.initial_capital,
        bars_per_hour=bph_metric,
        orders_placed=orders_placed,
    )
    return PortfolioBacktestResult(
        name=name,
        equity_curve=eq_hourly,
        drawdown_curve=dd_hourly,
        trades=trades,
        metrics=metrics,
        per_symbol_pnl={k: round(v, 2) for k, v in sorted(per_symbol_pnl.items(), key=lambda kv: kv[1], reverse=True)},
    )


def run_equal_weight_universe_bh(panel: pd.DataFrame, initial_capital: float = 100_000.0) -> PortfolioBacktestResult:
    """Equal-weight Buy & Hold across all Top-N coins over the exact OOS window."""
    piv = panel.pivot_table(index="open_time", columns="symbol", values="close").sort_index().ffill()
    norm = piv / piv.iloc[0]
    eq = (norm.mean(axis=1) * initial_capital).resample("1h").ffill()
    eq.name = "top10_buy_and_hold"
    dd = eq / eq.cummax() - 1.0
    metrics = compute_performance_metrics(eq, [], initial_capital, bars_per_hour=1)
    return PortfolioBacktestResult(
        name="top10_buy_and_hold",
        equity_curve=eq,
        drawdown_curve=dd,
        trades=[],
        metrics=metrics,
    )


def combine_timeframe_portfolios(
    res_4h: PortfolioBacktestResult,
    res_1h: PortfolioBacktestResult,
    w_4h: float = 0.60,
    w_1h: float = 0.40,
    initial_capital: float = 100_000.0,
    name: str = "mtf_combined_4h_1h",
) -> tuple[PortfolioBacktestResult, float]:
    """Blend OOS hourly return streams of 4H and 1H portfolios (strictly aligned, zero lookahead)."""
    idx = res_4h.equity_curve.index.intersection(res_1h.equity_curve.index)
    r4 = res_4h.equity_curve.reindex(idx).pct_change().fillna(0.0)
    r1 = res_1h.equity_curve.reindex(idx).pct_change().fillna(0.0)
    corr = float(r4.corr(r1)) if (r4.std() > 1e-12 and r1.std() > 1e-12) else 0.0

    comb_r = w_4h * r4 + w_1h * r1
    eq = initial_capital * (1.0 + comb_r).cumprod()
    eq.name = name
    dd = eq / eq.cummax() - 1.0
    all_trades = sorted(res_4h.trades + res_1h.trades, key=lambda tr: tr.entry_time)
    metrics = compute_performance_metrics(eq, all_trades, initial_capital, bars_per_hour=1)
    metrics["sleeve_corr_4h_1h"] = round(corr, 4)

    # Combine per-symbol PnL weighted by sleeve capital allocation
    merged_pnl: dict[str, float] = {}
    for sym, v in res_4h.per_symbol_pnl.items():
        merged_pnl[sym] = merged_pnl.get(sym, 0.0) + w_4h * v
    for sym, v in res_1h.per_symbol_pnl.items():
        merged_pnl[sym] = merged_pnl.get(sym, 0.0) + w_1h * v

    return (
        PortfolioBacktestResult(
            name=name,
            equity_curve=eq,
            drawdown_curve=dd,
            trades=all_trades,
            metrics=metrics,
            per_symbol_pnl={k: round(v, 2) for k, v in sorted(merged_pnl.items(), key=lambda kv: kv[1], reverse=True)},
        ),
        corr,
    )


def tune_portfolio_gate_causally(
    calib_panel: pd.DataFrame,
    calib_prob: pd.Series,
    base_cfg: BacktestConfig,
    risk_cfg: PortfolioRiskConfig,
    target_tf: str,
) -> tuple[float, float]:
    """Tune (min_meta_prob, rolling_rank_pct) strictly on pre-test Fold 1 OOF."""
    best_score = -1e9
    best_params = (base_cfg.min_meta_prob, base_cfg.rolling_rank_pct)

    for min_p in (0.48, 0.51, 0.54, 0.57):
        for rank_pct in (0.50, 0.65, 0.78):
            cand = BacktestConfig(**{**base_cfg.__dict__, "min_meta_prob": min_p, "rolling_rank_pct": rank_pct})
            res = run_portfolio_backtest(calib_panel, calib_prob, cand, risk_cfg, target_tf=target_tf, name="calib")
            n_tr = res.metrics.get("n_trades", 0)
            if n_tr < 10:
                continue
            score = res.metrics["sharpe"] - 0.5 * abs(min(0.0, res.metrics["max_drawdown_pct"])) / 100.0
            if score > best_score:
                best_score = score
                best_params = (min_p, rank_pct)
    return best_params
