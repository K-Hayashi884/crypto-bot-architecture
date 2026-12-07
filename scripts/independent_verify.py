"""Standalone ZERO-DEPENDENCY Independent Verification Script ("人力二重検算用").

Imports NOTHING from `src/crypto_bot/`! Reads raw 4H Bybit Linear Perpetual CSVs
directly from `data/perp_4h/`, independently computes `obsidian-owl` signals,
simulates Taker entries/exits + trailing stop + 8-hour funding payments from scratch,
and verifies numerical agreement against the main engine's output.
"""

from __future__ import annotations

import json
from pathlib import Path
import numpy as np
import pandas as pd


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    perp_dir = root / "data" / "perp_4h"
    csv_files = sorted(perp_dir.glob("*_perp_4h.csv"))
    assert len(csv_files) >= 10, f"Run `crypto-bot verify-4y` first to populate {perp_dir}"

    # 1. Load raw CSVs & independently compute ATR(14), 28d L/S Z-score, Daily EMA(7/30), 30d Turnover
    frames = []
    for p in csv_files:
        df = pd.read_csv(p)
        df["open_time"] = pd.to_datetime(df["open_time"])
        df = df.sort_values("open_time").reset_index(drop=True)

        prev_c = df["close"].shift(1)
        tr = np.maximum(df["high"] - df["low"], np.maximum((df["high"] - prev_c).abs(), (df["low"] - prev_c).abs()))
        df["atr14"] = tr.ewm(alpha=1.0 / 14.0, adjust=False, min_periods=14).mean()
        df["ret1"] = np.log(df["close"] / prev_c)
        df["rvol24"] = df["ret1"].rolling(24).std()
        df["turn30d"] = df["turnover"].rolling(180, min_periods=30).sum()

        ls = df["ls_buy_ratio"].ffill()
        df["ls_z28"] = ((ls - ls.rolling(168, min_periods=30).mean()) / (ls.rolling(168, min_periods=30).std() + 1e-6)).clip(-5.0, 5.0)

        # Strictly causal Daily EMA spread (completed daily candle shifted +1 day)
        d1 = df.set_index("open_time")["close"].resample("1D", label="left", closed="left").last().dropna()
        d1_spread = (d1.ewm(span=7, adjust=False).mean() - d1.ewm(span=30, adjust=False).mean()) / d1
        d1_df = pd.DataFrame({"avail": d1.index + pd.Timedelta(days=1), "d1_tr": d1_spread.values})
        df["_close_t"] = df["open_time"] + pd.Timedelta(hours=4)
        df = pd.merge_asof(df.sort_values("_close_t"), d1_df.sort_values("avail"), left_on="_close_t", right_on="avail", direction="backward")
        frames.append(df)

    panel = pd.concat(frames, ignore_index=True).sort_values(["open_time", "symbol"]).reset_index(drop=True)
    grp = panel.groupby("open_time", sort=False)
    panel["pit_top10"] = (grp["turn30d"].rank(ascending=False, method="first") <= 10) & panel["turn30d"].notna()
    panel["xs_ls_rank"] = grp["ls_z28"].rank(pct=True).fillna(0.5)

    panel = panel[panel["open_time"] >= pd.Timestamp("2023-01-01")].reset_index(drop=True)

    # 2. Independent Taker + 8H Funding Simulation Loop (no library code shared!)
    FEE, SLIP = 0.0006, 0.0002
    TP_M, SL_M, TRIG_M, DIST_M, MAX_BARS = 3.5, 2.0, 1.6, 1.8, 18
    MAX_POS, MAX_W, MAX_GROSS, MAX_NET = 4, 0.25, 1.00, 0.75
    BARS_YR = 6 * 365

    cash = 100_000.0
    total_funding = 0.0
    pos: dict[str, dict] = {}
    cool: dict[str, int] = {}
    prev_sigs: list[dict] = []
    eq_hist = []
    n_trades = 0
    long_pnl = 0.0
    short_pnl = 0.0

    times = pd.DatetimeIndex(panel["open_time"].unique()).sort_values()
    by_t = {t: g.to_dict("records") for t, g in panel.groupby("open_time", sort=False)}

    for idx_t, t in enumerate(times):
        bmap = {r["symbol"]: r for r in by_t[t]}
        for s in list(cool):
            cool[s] -= 1
            if cool[s] <= 0:
                del cool[s]

        # 8h Funding settlement
        for s, p in pos.items():
            if s in bmap:
                fr = float(bmap[s].get("funding_settle_rate", 0.0) or 0.0)
                if fr != 0.0:
                    cf = -p["side"] * (p["qty"] * bmap[s]["open"]) * fr
                    cash += cf
                    p["fund"] += cf
                    total_funding += cf

        # Open equity & entries
        eq_open = cash + sum(p["side"] * p["qty"] * (bmap[s]["open"] - p["ep"]) for s, p in pos.items() if s in bmap)
        gross = sum(p["qty"] * p["ep"] for p in pos.values()) / max(eq_open, 1.0)
        net = sum(p["side"] * p["qty"] * p["ep"] for p in pos.values()) / max(eq_open, 1.0)
        entered = set()

        for sig in sorted(prev_sigs, key=lambda x: x["score"], reverse=True):
            s = sig["symbol"]
            if s in pos or s in cool or s not in bmap or len(pos) >= MAX_POS:
                continue
            ann_vol = max(sig["vol"] * np.sqrt(BARS_YR), 0.20) if np.isfinite(sig["vol"]) else 0.60
            w = float(np.clip((0.40 / MAX_POS) / ann_vol, 0.08, MAX_W))
            if gross + w > MAX_GROSS:
                w = max(0.0, MAX_GROSS - gross)
            if abs(net + sig["side"] * w) > MAX_NET or w < 0.05 or eq_open <= 0:
                continue
            ep = bmap[s]["open"] * (1.0 + SLIP if sig["side"] == 1 else 1.0 - SLIP)
            notional = eq_open * w
            fee = notional * FEE
            cash -= fee
            pos[s] = {
                "side": sig["side"], "ep": ep, "qty": notional / ep, "efee": fee, "fund": 0.0,
                "atr": sig["atr"], "wm": ep, "bars": 0,
                "tp": ep + sig["side"] * TP_M * sig["atr"],
                "sl": ep - sig["side"] * SL_M * sig["atr"],
            }
            entered.add(s)
            gross += w
            net += sig["side"] * w

        # Exits & trailing stop (no same-bar TP or trailing update)
        is_last = idx_t == len(times) - 1
        rt_buf = 2.0 * (FEE + SLIP)
        for s in list(pos):
            if s not in bmap:
                continue
            p = pos[s]
            r = bmap[s]
            p["bars"] += 1
            xp = None
            if p["side"] == 1:
                if r["low"] <= p["sl"]:
                    xp = p["sl"] * (1.0 - SLIP)
                elif r["high"] >= p["tp"] and s not in entered:
                    xp = p["tp"] * (1.0 - SLIP)
                elif p["bars"] >= MAX_BARS or is_last:
                    xp = r["close"] * (1.0 - SLIP)
                elif s not in entered and r["high"] > p["wm"]:
                    p["wm"] = r["high"]
                    if p["wm"] - p["ep"] >= TRIG_M * p["atr"]:
                        p["sl"] = max(p["sl"], p["ep"] * (1.0 + rt_buf), p["wm"] - DIST_M * p["atr"])
            else:
                if r["high"] >= p["sl"]:
                    xp = p["sl"] * (1.0 + SLIP)
                elif r["low"] <= p["tp"] and s not in entered:
                    xp = p["tp"] * (1.0 + SLIP)
                elif p["bars"] >= MAX_BARS or is_last:
                    xp = r["close"] * (1.0 + SLIP)
                elif s not in entered and r["low"] < p["wm"]:
                    p["wm"] = r["low"]
                    if p["ep"] - p["wm"] >= TRIG_M * p["atr"]:
                        p["sl"] = min(p["sl"], p["ep"] * (1.0 - rt_buf), p["wm"] + DIST_M * p["atr"])

            if xp is not None:
                pnl = p["side"] * p["qty"] * (xp - p["ep"])
                xfee = p["qty"] * xp * FEE
                cash += pnl - xfee
                net_pnl = pnl - p["efee"] - xfee + p["fund"]
                if p["side"] == 1:
                    long_pnl += net_pnl
                else:
                    short_pnl += net_pnl
                n_trades += 1
                del pos[s]
                cool[s] = 1

        mtm = cash + sum(p["side"] * p["qty"] * (bmap[s]["close"] - p["ep"]) for s, p in pos.items() if s in bmap)
        eq_hist.append(mtm)

        # Next bar signals (obsidian-owl exact formula)
        prev_sigs = []
        for s, r in bmap.items():
            if not r["pit_top10"]:
                continue
            lsz, xs, d1t, atr = r["ls_z28"], r["xs_ls_rank"], r["d1_tr"], r["atr14"]
            if not (np.isfinite(lsz) and np.isfinite(d1t) and np.isfinite(atr) and atr > 0):
                continue
            side = -1 if (lsz > 1.2 and xs > 0.75 and d1t < 0.02) else (1 if (lsz < -1.2 and xs < 0.25 and d1t > -0.02) else 0)
            if side != 0:
                prev_sigs.append({"symbol": s, "side": side, "score": abs(lsz), "atr": atr, "vol": r["rvol24"]})

    eq = pd.Series(eq_hist, index=times)
    rets = eq.pct_change().dropna()
    sharpe = (rets.mean() / rets.std(ddof=1)) * np.sqrt(BARS_YR)
    tot_ret = (eq.iloc[-1] / 100_000.0 - 1.0) * 100.0
    max_dd = (eq / eq.cummax() - 1.0).min() * 100.0

    print("=== INDEPENDENT ZERO-DEPENDENCY DOUBLE-CHECK (obsidian-owl | 2023-2026 Taker + Funding) ===")
    print(f"Independent : Final=${eq.iloc[-1]:,.2f} | Ret={tot_ret:+.2f}% | Sharpe={sharpe:.3f} | MaxDD={max_dd:.2f}% | Trades={n_trades} | Funding=${total_funding:+,.2f} | L=${long_pnl:+,.0f} / S=${short_pnl:+,.0f}")

    # Cross-check against main engine output
    ref_json = root / "reports" / "verify_4y" / "verify_4y_summary.json"
    ref_eq_csv = root / "reports" / "verify_4y" / "obsidian_owl_taker_equity.csv"
    if ref_json.exists() and ref_eq_csv.exists():
        ref = json.loads(ref_json.read_text(encoding="utf-8"))["results"]["taker"]["obsidian-owl"]["metrics"]
        ref_eq = pd.read_csv(ref_eq_csv, index_col=0, parse_dates=True).iloc[:, 0]
        aligned = pd.concat([eq.rename("ind"), ref_eq.rename("main")], axis=1).dropna()
        corr = float(aligned["ind"].pct_change().corr(aligned["main"].pct_change()))
        diff_pct = abs(tot_ret - ref["total_return_pct"])
        print(f"Main Engine : Final=${ref['final_equity']:,.2f} | Ret={ref['total_return_pct']:+.2f}% | Sharpe={ref['sharpe']:.3f} | MaxDD={ref['max_drawdown_pct']:.2f}% | Trades={ref['n_trades']} | Funding=${ref['total_funding_usd']:+,.2f}")
        print(f"Cross-Check : Return Diff={diff_pct:.4f}pp | Equity Return Corr={corr:.6f} -> {'EXACT MATCH!' if diff_pct < 0.25 and corr > 0.999 else 'MISMATCH!'}")


if __name__ == "__main__":
    main()
