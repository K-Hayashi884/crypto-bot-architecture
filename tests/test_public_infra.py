"""Smoke and unit tests for public execution, quoting, backtest, and security infrastructure."""
from __future__ import annotations

import struct
from pathlib import Path

import numpy as np
import pandas as pd

from crypto_bot.arbitrage.ws_feed_hub import _decode_paradex_sbe_book
from crypto_bot.backtest.engine import run_meta_backtest
from crypto_bot.config import BacktestConfig
from crypto_bot.execution.dex_arb_clients import _quantize_str
from crypto_bot.execution.lighter_net_watchdog import evaluate_shared_symbol_breaches
from crypto_bot.execution.runtime_utils import exclusive_cycle_lock
from crypto_bot.reporting.security_alerts import redact_secrets


def test_paradex_sbe_bbo_decoder() -> None:
    hdr = struct.pack("<HHHH", 48, 2, 1, 1)
    body = struct.pack("<qqqqqq", 123456, 1, int(100.0 * 1e8), int(2.0 * 1e8), int(100.5 * 1e8), int(1.5 * 1e8))
    mkt = b"BTC-USD-PERP"
    pkt = hdr + body + bytes([len(mkt)]) + mkt
    res = _decode_paradex_sbe_book(pkt)
    assert res is not None
    market, bid, ask, bids, asks = res
    assert market == "BTC-USD-PERP"
    assert bid == 100.0 and ask == 100.5
    assert bids == [(100.0, 2.0)] and asks == [(100.5, 1.5)]


def test_quantize_and_secret_redaction() -> None:
    assert _quantize_str(1.239, 0.01) == "1.23"
    assert _quantize_str(1.231, 0.01, round_up=True) == "1.24"
    scrubbed = redact_secrets("PRIVATE_KEY=0x" + "ab" * 32)
    assert "abab" not in scrubbed


def test_exclusive_cycle_lock_and_shared_watchdog(tmp_path: Path) -> None:
    lock_file = tmp_path / "cycle.lock"
    with exclusive_cycle_lock(lock_file):
        assert lock_file.exists()
    assert not lock_file.exists()

    ledger = {
        "version": 2,
        "positions": {
            "sleeve_a": {"SOLUSDT": {"side": 1, "qty": 2.0, "entry_px": 100.0, "sl_px": 95.0, "tp_px": 120.0}},
            "sleeve_b": {"SOLUSDT": {"side": -1, "qty": 1.0, "entry_px": 102.0, "sl_px": 110.0, "tp_px": 90.0}},
        },
    }
    breaches = evaluate_shared_symbol_breaches(ledger, {"SOLUSDT": (94.0, 94.2)})
    assert len(breaches) == 1
    assert breaches[0]["sleeve"] == "sleeve_a"
    assert breaches[0]["trigger"] == "SOFT_SL"


def test_causal_backtest_engine_smoke() -> None:
    n = 60
    idx = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    px = np.linspace(100.0, 115.0, n)
    df = pd.DataFrame({
        "open_time": idx,
        "open": px,
        "high": px + 1.0,
        "low": px - 1.0,
        "close": px + 0.2,
        "atr_14": np.full(n, 1.5),
        "primary_side": np.where(np.arange(n) % 10 == 0, 1, 0),
        "realized_vol_24h": np.full(n, 0.01),
    })
    res = run_meta_backtest(df, np.full(n, 0.7), BacktestConfig(execution_mode="taker"), name="smoke")
    assert len(res.equity_curve) == n
    assert "cagr_pct" in res.metrics and "total_fees_usd" in res.metrics
