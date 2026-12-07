"""Leak-free Meta-Labeling backtester supporting Maker (Post-Only limit) & Taker execution + Trailing Stop."""

from __future__ import annotations

from dataclasses import dataclass
import numpy as np
import pandas as pd

from crypto_bot.backtest.metrics import TradeRecord, compute_performance_metrics
from crypto_bot.config import BacktestConfig


@dataclass
class BacktestResult:
    name: str
    equity_curve: pd.Series
    drawdown_curve: pd.Series
    trades: list[TradeRecord]
    metrics: dict[str, float]


def _rolling_causal_percentile(values: np.ndarray, window: int = 300) -> np.ndarray:
    """For each valid non-NaN value, return its causal percentile rank within past `window` valid values."""
    n = len(values)
    ranks = np.full(n, np.nan, dtype=np.float64)
    hist: list[float] = []
    for i in range(n):
        v = values[i]
        if not np.isfinite(v):
            continue
        if len(hist) >= 20:
            arr = np.asarray(hist[-window:], dtype=np.float64)
            ranks[i] = float(np.mean(arr <= v))
        else:
            ranks[i] = 0.5
        hist.append(float(v))
    return ranks


def run_meta_backtest(
    df: pd.DataFrame,
    meta_prob: np.ndarray,
    cfg: BacktestConfig,
    name: str = "strategy",
    bypass_meta_filter: bool = False,
) -> BacktestResult:
    """Simulate Meta-Labeling strategy with realistic Maker/Taker fills and ATR trailing stops.

    Zero-lookahead rules:
      - Primary signal + meta probability observed at bar `i - 1` close.
      - In `taker` mode: fills immediately at bar `i` open with taker fee + slippage.
      - In `maker` mode: places Post-Only limit order slightly favorable to `open[i]`
        (`open[i] - offset*ATR` for Long, `open[i] + offset*ATR` for Short).
        Order ONLY fills if price actually trades through limit within `limit_ttl_bars`.
      - Active trade checks SL -> TP -> trailing stop update -> vertical time barrier.
        Conservative tie-breaker: SL always wins if both SL and TP touched in the same bar.
      - Position size uses causal volatility targeting × fractional Kelly edge scaling.
    """
    n = len(df)
    bph = max(1, cfg.bars_per_hour)
    bars_per_year = 24 * 365 * bph
    max_hold_bars = max(4, int(cfg.max_holding_hours * bph))
    cooldown_bars = max(1, int(cfg.cooldown_hours * bph))

    times = pd.to_datetime(df["open_time"]).reset_index(drop=True)
    opens = df["open"].to_numpy(dtype=np.float64)
    highs = df["high"].to_numpy(dtype=np.float64)
    lows = df["low"].to_numpy(dtype=np.float64)
    closes = df["close"].to_numpy(dtype=np.float64)
    atrs = df["atr_14"].to_numpy(dtype=np.float64)
    sides = df["primary_side"].to_numpy(dtype=np.int8)
    rvols = (
        df["realized_vol_24h"].to_numpy(dtype=np.float64)
        if "realized_vol_24h" in df.columns
        else np.full(n, 0.005, dtype=np.float64)
    )

    pct_ranks = _rolling_causal_percentile(meta_prob, window=250)

    cash = cfg.initial_capital
    position = 0
    entry_price = 0.0
    entry_time = times.iloc[0]
    notional = 0.0
    size_frac = 0.0
    entry_fee = 0.0
    tp_price = 0.0
    sl_price = 0.0
    entry_atr = 0.0
    watermark = 0.0
    bars_held = 0
    cooldown = 0

    # Pending Maker limit order state
    pending_side = 0
    pending_limit = 0.0
    pending_atr = 0.0
    pending_size = 0.0
    pending_ttl = 0
    orders_placed = 0

    equity_arr = np.empty(n, dtype=np.float64)
    trades: list[TradeRecord] = []

    for i in range(n):
        if cooldown > 0:
            cooldown -= 1

        # 1. Check if a pending Maker limit order fills on bar i
        filled_this_bar = False
        if position == 0 and pending_side != 0:
            can_fill = (
                (pending_side == 1 and lows[i] <= pending_limit)
                or (pending_side == -1 and highs[i] >= pending_limit)
            )
            if can_fill and cash > 0:
                # Maker fill price cannot be worse than limit (if bar opened better, fill at open)
                if pending_side == 1:
                    fill_p = min(opens[i], pending_limit) * (1.0 + cfg.slippage_rate)
                    tp_price = fill_p + cfg.tp_atr_mult * pending_atr
                    sl_price = fill_p - cfg.sl_atr_mult * pending_atr
                else:
                    fill_p = max(opens[i], pending_limit) * (1.0 - cfg.slippage_rate)
                    tp_price = fill_p - cfg.tp_atr_mult * pending_atr
                    sl_price = fill_p + cfg.sl_atr_mult * pending_atr

                size_frac = pending_size
                notional = cash * size_frac
                entry_fee = notional * cfg.fee_rate
                cash -= entry_fee
                position = pending_side
                entry_price = fill_p
                entry_time = times.iloc[i]
                entry_atr = pending_atr
                watermark = fill_p
                bars_held = 0
                pending_side = 0
                filled_this_bar = True
            else:
                pending_ttl -= 1
                if pending_ttl <= 0:
                    pending_side = 0

        # 2. Evaluate previous bar's closing signal to place new order
        if position == 0 and pending_side == 0 and cooldown == 0 and i > 0:
            sig_side = int(sides[i - 1])
            p_win = meta_prob[i - 1]
            p_rank = pct_ranks[i - 1]
            atr_prev = atrs[i - 1]
            vol_prev = rvols[i - 1]

            if sig_side != 0 and np.isfinite(atr_prev) and atr_prev > 0:
                approved = bypass_meta_filter or (
                    np.isfinite(p_win)
                    and p_win >= cfg.min_meta_prob
                    and (not np.isfinite(p_rank) or p_rank >= cfg.rolling_rank_pct)
                )
                if approved and cash > 0:
                    ann_vol = (
                        max(vol_prev * np.sqrt(bars_per_year), 0.15)
                        if np.isfinite(vol_prev)
                        else 0.50
                    )
                    vol_scalar = cfg.target_vol_annual / ann_vol
                    if bypass_meta_filter:
                        kelly_scalar = 0.70
                    else:
                        # Fractional Kelly scaling based on meta confidence
                        edge = max(0.0, float(p_win) - cfg.min_meta_prob)
                        kelly_scalar = float(np.clip(0.55 + edge * 3.0, 0.45, 1.25))
                    cand_size = float(np.clip(vol_scalar * kelly_scalar, cfg.min_position_size, cfg.max_leverage))

                    orders_placed += 1
                    if cfg.execution_mode == "maker":
                        offset = cfg.limit_offset_atr * atr_prev
                        lim_p = opens[i] - offset if sig_side == 1 else opens[i] + offset
                        # Check immediate fill during bar i
                        can_fill = (
                            (sig_side == 1 and lows[i] <= lim_p)
                            or (sig_side == -1 and highs[i] >= lim_p)
                        )
                        if can_fill:
                            fill_p = (
                                min(opens[i], lim_p) * (1.0 + cfg.slippage_rate)
                                if sig_side == 1
                                else max(opens[i], lim_p) * (1.0 - cfg.slippage_rate)
                            )
                            size_frac = cand_size
                            notional = cash * size_frac
                            entry_fee = notional * cfg.fee_rate
                            cash -= entry_fee
                            position = sig_side
                            entry_price = fill_p
                            entry_time = times.iloc[i]
                            entry_atr = atr_prev
                            watermark = fill_p
                            tp_price = (
                                fill_p + cfg.tp_atr_mult * atr_prev
                                if sig_side == 1
                                else fill_p - cfg.tp_atr_mult * atr_prev
                            )
                            sl_price = (
                                fill_p - cfg.sl_atr_mult * atr_prev
                                if sig_side == 1
                                else fill_p + cfg.sl_atr_mult * atr_prev
                            )
                            bars_held = 0
                            filled_this_bar = True
                        elif cfg.limit_ttl_bars > 1:
                            pending_side = sig_side
                            pending_limit = lim_p
                            pending_atr = atr_prev
                            pending_size = cand_size
                            pending_ttl = cfg.limit_ttl_bars - 1
                    else:
                        # Taker immediate open fill
                        fill_p = (
                            opens[i] * (1.0 + cfg.slippage_rate)
                            if sig_side == 1
                            else opens[i] * (1.0 - cfg.slippage_rate)
                        )
                        size_frac = cand_size
                        notional = cash * size_frac
                        entry_fee = notional * cfg.fee_rate
                        cash -= entry_fee
                        position = sig_side
                        entry_price = fill_p
                        entry_time = times.iloc[i]
                        entry_atr = atr_prev
                        watermark = fill_p
                        tp_price = (
                            fill_p + cfg.tp_atr_mult * atr_prev
                            if sig_side == 1
                            else fill_p - cfg.tp_atr_mult * atr_prev
                        )
                        sl_price = (
                            fill_p - cfg.sl_atr_mult * atr_prev
                            if sig_side == 1
                            else fill_p + cfg.sl_atr_mult * atr_prev
                        )
                        bars_held = 0
                        filled_this_bar = True

        # 3. Manage active position (SL -> TP -> Trailing update -> Time exit)
        if position != 0:
            bars_held += 1
            exit_price = None
            exit_reason = ""
            # Exit fee: TP can be Maker; SL/TIME are conservative Taker (or cfg.fee_rate for maker TP)
            exit_fee_rate = cfg.fee_rate
            rt_buf = 2.0 * (cfg.fee_rate + cfg.slippage_rate)

            if position == 1:
                hit_sl = lows[i] <= sl_price
                hit_tp = highs[i] >= tp_price
                if hit_sl:
                    # Stop orders cross the spread (use slightly higher slip/taker cost if maker mode)
                    stop_slip = max(cfg.slippage_rate, 0.00015)
                    exit_price = sl_price * (1.0 - stop_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0004) if cfg.execution_mode == "maker" else cfg.fee_rate
                    exit_reason = "TRAIL_SL" if sl_price >= entry_price else "SL"
                elif hit_tp and not filled_this_bar:
                    exit_price = tp_price * (1.0 - cfg.slippage_rate)
                    exit_reason = "TP"
                elif bars_held >= max_hold_bars or i == n - 1:
                    exit_price = closes[i] * (1.0 - cfg.slippage_rate)
                    exit_reason = "TIME"
                else:
                    if highs[i] > watermark:
                        watermark = highs[i]
                        if (watermark - entry_price) >= cfg.trailing_trigger_atr * entry_atr:
                            sl_price = max(
                                sl_price,
                                entry_price * (1.0 + rt_buf),
                                watermark - cfg.trailing_dist_atr * entry_atr,
                            )
            else:
                hit_sl = highs[i] >= sl_price
                hit_tp = lows[i] <= tp_price
                if hit_sl:
                    stop_slip = max(cfg.slippage_rate, 0.00015)
                    exit_price = sl_price * (1.0 + stop_slip)
                    exit_fee_rate = max(cfg.fee_rate, 0.0004) if cfg.execution_mode == "maker" else cfg.fee_rate
                    exit_reason = "TRAIL_SL" if sl_price <= entry_price else "SL"
                elif hit_tp and not filled_this_bar:
                    exit_price = tp_price * (1.0 + cfg.slippage_rate)
                    exit_reason = "TP"
                elif bars_held >= max_hold_bars or i == n - 1:
                    exit_price = closes[i] * (1.0 + cfg.slippage_rate)
                    exit_reason = "TIME"
                else:
                    if lows[i] < watermark:
                        watermark = lows[i]
                        if (entry_price - watermark) >= cfg.trailing_trigger_atr * entry_atr:
                            sl_price = min(
                                sl_price,
                                entry_price * (1.0 - rt_buf),
                                watermark + cfg.trailing_dist_atr * entry_atr,
                            )

            if exit_price is not None:
                gross_ret = (
                    (exit_price - entry_price) / entry_price
                    if position == 1
                    else (entry_price - exit_price) / entry_price
                )
                gross_pnl = notional * gross_ret
                exit_notional = max(0.0, notional + gross_pnl)
                exit_fee = exit_notional * exit_fee_rate
                cash += gross_pnl - exit_fee
                net_pnl = gross_pnl - entry_fee - exit_fee

                trades.append(
                    TradeRecord(
                        entry_time=entry_time,
                        exit_time=times.iloc[i],
                        side=position,
                        entry_price=entry_price,
                        exit_price=exit_price,
                        size_fraction=size_frac,
                        gross_return=gross_ret,
                        net_pnl=net_pnl,
                        fees_paid=entry_fee + exit_fee,
                        bars_held=bars_held,
                        exit_reason=exit_reason,
                    )
                )
                position = 0
                notional = 0.0
                cooldown = cooldown_bars

        # 4. Mark-to-market equity
        if position == 1:
            equity_arr[i] = cash + notional * (closes[i] - entry_price) / entry_price
        elif position == -1:
            equity_arr[i] = cash + notional * (entry_price - closes[i]) / entry_price
        else:
            equity_arr[i] = cash

    equity_curve = pd.Series(equity_arr, index=times, name=name)
    drawdown_curve = equity_curve / equity_curve.cummax() - 1.0
    metrics = compute_performance_metrics(
        equity_curve,
        trades,
        cfg.initial_capital,
        bars_per_hour=bph,
        orders_placed=orders_placed,
    )
    return BacktestResult(
        name=name,
        equity_curve=equity_curve,
        drawdown_curve=drawdown_curve,
        trades=trades,
        metrics=metrics,
    )


def run_buy_and_hold(df: pd.DataFrame, cfg: BacktestConfig) -> BacktestResult:
    """Buy-and-Hold benchmark over exact evaluation window."""
    times = pd.to_datetime(df["open_time"]).reset_index(drop=True)
    closes = df["close"].to_numpy(dtype=np.float64)
    entry = df["open"].iloc[0] * (1.0 + cfg.slippage_rate)
    eq_vals = (cfg.initial_capital * (1.0 - cfg.fee_rate)) * (closes / entry)
    eq_vals[-1] *= (1.0 - cfg.fee_rate)
    equity_curve = pd.Series(eq_vals, index=times, name="buy_and_hold")
    drawdown_curve = equity_curve / equity_curve.cummax() - 1.0
    metrics = compute_performance_metrics(
        equity_curve, [], cfg.initial_capital, bars_per_hour=cfg.bars_per_hour
    )
    return BacktestResult(
        name="buy_and_hold",
        equity_curve=equity_curve,
        drawdown_curve=drawdown_curve,
        trades=[],
        metrics=metrics,
    )


def tune_meta_gate_causally(
    calib_df: pd.DataFrame,
    meta_prob: np.ndarray,
    base_cfg: BacktestConfig,
) -> tuple[float, float]:
    """Tune (min_meta_prob, rolling_rank_pct) strictly on pre-test Fold 1 OOF."""
    best_score = -1e9
    best_params = (base_cfg.min_meta_prob, base_cfg.rolling_rank_pct)

    for min_p in (0.46, 0.50, 0.53, 0.56):
        for rank_pct in (0.45, 0.60, 0.72):
            cand = BacktestConfig(**{**base_cfg.__dict__, "min_meta_prob": min_p, "rolling_rank_pct": rank_pct})
            res = run_meta_backtest(calib_df, meta_prob, cand, name="calib")
            n_tr = res.metrics.get("n_trades", 0)
            if n_tr < 5:
                continue
            score = res.metrics["sharpe"] - 0.5 * abs(min(0.0, res.metrics["max_drawdown_pct"])) / 100.0
            if score > best_score:
                best_score = score
                best_params = (min_p, rank_pct)
    return best_params
