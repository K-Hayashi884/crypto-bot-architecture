"""Generate visual reports for Meta-Labeling multi-timeframe backtests."""

from __future__ import annotations

from pathlib import Path
import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from crypto_bot.backtest.engine import BacktestResult


def plot_equity_and_drawdown(
    results: dict[str, BacktestResult],
    out_path: Path,
    title_suffix: str = "",
) -> None:
    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(13, 8), sharex=True, gridspec_kw={"height_ratios": [2.2, 1.0]}
    )

    styles = {
        "dynamic_ensemble": {"color": "#0b5fff", "lw": 2.4, "zorder": 6},
        "hier_blend": {"color": "#00a878", "lw": 1.9, "ls": "--", "zorder": 5},
        "primary_only": {"color": "#d97706", "lw": 1.5, "ls": "-.", "zorder": 4},
        "buy_and_hold": {"color": "#444444", "lw": 1.5, "ls": ":", "zorder": 3},
    }

    for name, res in results.items():
        st = styles.get(name, {"lw": 1.0, "alpha": 0.55})
        ret_pct = res.metrics.get("total_return_pct", 0.0)
        geo_m = res.metrics.get("geo_monthly_pct", 0.0)
        sharpe = res.metrics.get("sharpe", 0.0)
        label = f"{name} ({ret_pct:+.1f}%, {geo_m:+.2f}%/m, SR={sharpe:.2f})"
        ax1.plot(res.equity_curve.index, res.equity_curve.values, label=label, **st)
        if name in ("dynamic_ensemble", "hier_blend", "primary_only", "buy_and_hold"):
            ax2.plot(res.drawdown_curve.index, res.drawdown_curve.values * 100.0, label=name, **st)

    ax1.set_title(f"Out-of-Sample Meta-Labeling Walk-Forward Equity Curves {title_suffix}")
    ax1.set_ylabel("Portfolio Equity (USD)")
    ax1.grid(True, alpha=0.3)
    ax1.legend(loc="upper left", fontsize=8.0, ncol=2)

    ax2.set_ylabel("Drawdown (%)")
    ax2.set_xlabel("UTC Time")
    ax2.grid(True, alpha=0.3)
    ax2.legend(loc="lower left", fontsize=8.5)

    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_model_comparison(
    clf_metrics: dict[str, dict[str, float]],
    bt_results: dict[str, BacktestResult],
    out_path: Path,
) -> None:
    models = list(clf_metrics.keys())
    aucs = [clf_metrics[m]["meta_auc"] for m in models]
    geo_m = [bt_results[m].metrics.get("geo_monthly_pct", 0.0) for m in models]
    sharpes = [bt_results[m].metrics.get("sharpe", 0.0) for m in models]
    max_dds = [bt_results[m].metrics.get("max_drawdown_pct", 0.0) for m in models]

    fig, axes = plt.subplots(2, 2, figsize=(12, 7))
    x = np.arange(len(models))
    colors = ["#7c8ea6"] * max(0, len(models) - 2) + ["#00a878", "#0b5fff"]

    axes[0, 0].bar(x, aucs, color=colors)
    axes[0, 0].axhline(0.5, color="red", linestyle="--", linewidth=1, alpha=0.6)
    axes[0, 0].set_title("OOS Meta-Label ROC-AUC")
    axes[0, 0].set_ylim(max(0.45, min(aucs) - 0.02), max(aucs) + 0.02)

    axes[0, 1].bar(x, geo_m, color=colors)
    axes[0, 1].axhline(0.0, color="black", linewidth=0.8)
    axes[0, 1].set_title("OOS Geometric Monthly Return (%)")

    axes[1, 0].bar(x, sharpes, color=colors)
    axes[1, 0].axhline(0.0, color="black", linewidth=0.8)
    axes[1, 0].set_title("OOS Annualized Sharpe Ratio")

    axes[1, 1].bar(x, max_dds, color=colors)
    axes[1, 1].set_title("OOS Max Drawdown (%)")

    for ax in axes.flat:
        ax.set_xticks(x)
        ax.set_xticklabels(models, rotation=25, ha="right", fontsize=9)
        ax.grid(True, axis="y", alpha=0.3)

    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def plot_feature_importance(feat_imp: pd.Series, out_path: Path, top_n: int = 20) -> None:
    top = feat_imp.head(top_n).iloc[::-1]
    fig, ax = plt.subplots(figsize=(9, 6.5))
    ax.barh(top.index, top.values, color="#1f6feb")
    ax.set_title(f"Top {top_n} Meta-Labeling Features (Avg Rolling LightGBM Importance)")
    ax.set_xlabel("Importance")
    ax.grid(True, axis="x", alpha=0.3)
    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
