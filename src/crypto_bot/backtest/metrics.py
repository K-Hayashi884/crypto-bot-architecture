"""Quantitative trading performance, monthly return, and risk metrics (multi-timeframe aware)."""

from __future__ import annotations

from dataclasses import dataclass
import numpy as np
import pandas as pd


@dataclass
class TradeRecord:
    entry_time: pd.Timestamp
    exit_time: pd.Timestamp
    side: int  # 1 = long, -1 = short
    entry_price: float
    exit_price: float
    size_fraction: float
    gross_return: float
    net_pnl: float
    fees_paid: float
    bars_held: int
    exit_reason: str


def compute_performance_metrics(
    equity_curve: pd.Series,
    trades: list[TradeRecord],
    initial_capital: float,
    bars_per_hour: int = 1,
    orders_placed: int = 0,
) -> dict[str, float]:
    """Compute return, monthly return, risk-adjusted, fill-rate, and trade stats."""
    eq = equity_curve.dropna()
    if len(eq) < 2:
        return {}

    bars_per_year = 24 * 365 * max(1, bars_per_hour)
    total_return = float(eq.iloc[-1] / initial_capital - 1.0)
    n_bars = max(1, len(eq) - 1)
    years = n_bars / bars_per_year
    months = years * 12.0

    cagr = (
        float((eq.iloc[-1] / initial_capital) ** (1.0 / max(years, 1e-6)) - 1.0)
        if eq.iloc[-1] > 0
        else -1.0
    )
    geo_monthly = (
        float((eq.iloc[-1] / initial_capital) ** (1.0 / max(months, 1e-6)) - 1.0)
        if eq.iloc[-1] > 0
        else -1.0
    )

    rets = eq.pct_change().dropna()
    mean_r = float(rets.mean())
    std_r = float(rets.std(ddof=0))
    ann_vol = float(std_r * np.sqrt(bars_per_year))
    sharpe = float((mean_r / std_r) * np.sqrt(bars_per_year)) if std_r > 1e-12 else 0.0

    downside = rets[rets < 0]
    down_std = float(np.sqrt(np.mean(downside ** 2))) if len(downside) > 0 else 0.0
    sortino = float((mean_r / down_std) * np.sqrt(bars_per_year)) if down_std > 1e-12 else 0.0

    running_max = eq.cummax()
    drawdown = eq / running_max - 1.0
    max_dd = float(drawdown.min())
    calmar = float(cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0

    # Monthly series stats
    monthly_eq = eq.resample("ME").last()
    m_rets = pd.concat([pd.Series([initial_capital]), monthly_eq]).pct_change().dropna()
    pos_month_pct = float((m_rets > 0).mean() * 100.0) if len(m_rets) > 0 else 0.0
    best_month_pct = float(m_rets.max() * 100.0) if len(m_rets) > 0 else 0.0
    worst_month_pct = float(m_rets.min() * 100.0) if len(m_rets) > 0 else 0.0

    n_trades = len(trades)
    if n_trades > 0:
        pnls = np.array([t.net_pnl for t in trades], dtype=np.float64)
        wins = pnls[pnls > 0]
        losses = pnls[pnls <= 0]
        win_rate = float(len(wins) / n_trades)
        gross_profit = float(wins.sum()) if len(wins) > 0 else 0.0
        gross_loss = float(abs(losses.sum())) if len(losses) > 0 else 0.0
        profit_factor = (
            float(gross_profit / gross_loss)
            if gross_loss > 1e-12
            else (99.0 if gross_profit > 0 else 0.0)
        )
        avg_hold_hours = float(np.mean([t.bars_held for t in trades]) / max(1, bars_per_hour))
        expectancy = float(np.mean(pnls))
        total_fees = float(sum(t.fees_paid for t in trades))
        long_trades = sum(1 for t in trades if t.side == 1)
        short_trades = sum(1 for t in trades if t.side == -1)
    else:
        win_rate = 0.0
        profit_factor = 0.0
        avg_hold_hours = 0.0
        expectancy = 0.0
        total_fees = 0.0
        long_trades = 0
        short_trades = 0

    fill_rate = (n_trades / orders_placed * 100.0) if orders_placed > 0 else (100.0 if n_trades > 0 else 0.0)

    return {
        "final_equity": float(eq.iloc[-1]),
        "total_return_pct": total_return * 100.0,
        "geo_monthly_pct": geo_monthly * 100.0,
        "cagr_pct": cagr * 100.0,
        "ann_vol_pct": ann_vol * 100.0,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown_pct": max_dd * 100.0,
        "calmar": calmar,
        "pos_month_pct": pos_month_pct,
        "best_month_pct": best_month_pct,
        "worst_month_pct": worst_month_pct,
        "n_trades": float(n_trades),
        "long_trades": float(long_trades),
        "short_trades": float(short_trades),
        "fill_rate_pct": float(fill_rate),
        "win_rate_pct": win_rate * 100.0,
        "profit_factor": min(profit_factor, 99.0),
        "avg_hold_hours": avg_hold_hours,
        "expectancy_usd": expectancy,
        "total_fees_usd": total_fees,
    }
