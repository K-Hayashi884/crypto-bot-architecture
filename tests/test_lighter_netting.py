"""Unit tests for Option B Virtual Sub-Ledger Netting Engine & Deposit-Triggered Neutral-Sleeve Rebalance."""
from __future__ import annotations

from pathlib import Path

import pytest

from crypto_bot.execution.lighter_pool import (
    bootstrap_ledger_if_needed,
    compute_sleeve_order_plan,
    get_symbol_sleeves,
    ledger_net_signed_qty,
    owners_summary_from_ledger,
    projected_pool_exposure,
    reconcile_ledger_with_exchange,
    remove_ledger_position,
    save_lighter_ledger,
    set_ledger_position,
)


def test_same_side_stacking_and_opposite_side_netting_order_plans() -> None:
    # 1) Same-side stacking: 1H holds SHORT -0.264 SOL, 4H adds SHORT -0.250 SOL
    p_stack = compute_sleeve_order_plan(old_net_signed=-0.264, delta_signed=-0.250)
    assert p_stack["is_ask"] is True
    assert p_stack["qty"] == pytest.approx(0.250)
    assert p_stack["reduce_only"] is False
    assert p_stack["new_net_signed"] == pytest.approx(-0.514)

    # 2) Pure partial close on same-side stacked position: 1H closes its -0.264 (+0.264 BUY)
    p_part = compute_sleeve_order_plan(old_net_signed=-0.514, delta_signed=+0.264)
    assert p_part["is_ask"] is False
    assert p_part["qty"] == pytest.approx(0.264)
    assert p_part["reduce_only"] is True
    assert p_part["new_net_signed"] == pytest.approx(-0.250)

    # 3) Opposite-side crossing zero: Neutral-Sleeve holds LONG +1.75 AVAX, 1H opens SHORT -3.00 AVAX -> net -1.25
    p_cross = compute_sleeve_order_plan(old_net_signed=+1.75, delta_signed=-3.00)
    assert p_cross["is_ask"] is True
    assert p_cross["qty"] == pytest.approx(3.00)
    assert p_cross["reduce_only"] is False  # MUST be False because net crosses zero!
    assert p_cross["new_net_signed"] == pytest.approx(-1.25)

    # 4) Closing 1H's SHORT -3.00 when net is -1.25 restores Neutral-Sleeve's LONG +1.75 -> MUST be reduce_only=False!
    p_restore = compute_sleeve_order_plan(old_net_signed=-1.25, delta_signed=+3.00)
    assert p_restore["is_ask"] is False
    assert p_restore["qty"] == pytest.approx(3.00)
    assert p_restore["reduce_only"] is False
    assert p_restore["new_net_signed"] == pytest.approx(+1.75)

    # 5) Exact opposite offset to flat: Neutral-Sleeve holds +1.75, 1H shorts -1.75 -> net 0 (pure reduction!)
    p_flat = compute_sleeve_order_plan(old_net_signed=+1.75, delta_signed=-1.75)
    assert p_flat["is_ask"] is True
    assert p_flat["reduce_only"] is True
    assert p_flat["new_net_signed"] == pytest.approx(0.0)


def test_reconcile_preserves_net_zero_hedged_pair_and_detects_single_close() -> None:
    ledger = {"version": 2, "positions": {}}
    # Perfectly hedged AVAX: Neutral-Sleeve +2.0, 1H -2.0 -> net 0, so AVAX is NOT in live_pos!
    set_ledger_position(ledger, "sleeve_neutral", "AVAXUSDT", 1, 2.0, 7.0, sl_px=5.25)
    set_ledger_position(ledger, "sleeve_intraday", "AVAXUSDT", -1, 2.0, 7.0, sl_px=7.5, tp_px=6.0)
    # Single-sleeve SOL closed on exchange
    set_ledger_position(ledger, "sleeve_intraday", "SOLUSDT", -1, 0.3, 72.0, sl_px=75.0, tp_px=65.0)
    # Stacked BTC where 4H exited on exchange (live net matches only 1H)
    set_ledger_position(ledger, "sleeve_intraday", "BTCUSDT", -1, 0.0002, 61000.0)
    set_ledger_position(ledger, "sleeve_swing", "BTCUSDT", -1, 0.0003, 61000.0)

    live_pos = {
        "BTCUSDT": {"side": -1, "qty": 0.0002, "entry_px": 61000.0, "pos_val": 12.2},
    }
    closed = reconcile_ledger_with_exchange(ledger, live_pos)
    # Perfectly hedged AVAX MUST remain intact for BOTH sleeves!
    avax_holders = get_symbol_sleeves(ledger, "AVAXUSDT")
    assert set(avax_holders.keys()) == {"sleeve_neutral", "sleeve_intraday"}
    assert ledger_net_signed_qty(ledger, "AVAXUSDT") == pytest.approx(0.0)
    # Single-sleeve SOL closed cleanly
    assert "SOLUSDT" in closed.get("sleeve_intraday", [])
    assert get_symbol_sleeves(ledger, "SOLUSDT") == {}
    # Partial BTC matched 4H's -0.0003 leg and preserved 1H's -0.0002 leg
    assert "BTCUSDT" in closed.get("sleeve_swing", [])
    assert set(get_symbol_sleeves(ledger, "BTCUSDT").keys()) == {"sleeve_intraday"}


def test_projected_exposure_rewards_offsetting_and_owners_summary_format(tmp_path: Path) -> None:
    live_pos = {
        "AVAXUSDT": {"side": 1, "qty": 10.0, "entry_px": 10.0, "pos_val": 100.0},
    }
    owners = {"AVAXUSDT": "sleeve_neutral"}
    ledger = bootstrap_ledger_if_needed(tmp_path, live_pos, owners, mainnet=True)
    # Offset with 1H SHORT 10.0 AVAX @ $10 on $100 equity -> exchange gross drops 1.0x -> 0.0x!
    ex_g, ex_n, virt_g = projected_pool_exposure(ledger, live_pos, 100.0, "AVAXUSDT", -10.0, 10.0)
    assert ex_g == pytest.approx(0.0)
    assert ex_n == pytest.approx(0.0)
    assert virt_g == pytest.approx(2.0)

    set_ledger_position(ledger, "sleeve_intraday", "AVAXUSDT", -1, 10.0, 10.0)
    save_lighter_ledger(tmp_path, ledger, mainnet=True)
    summary = owners_summary_from_ledger(ledger, {})
    assert summary["AVAXUSDT"] == "sleeve_intraday+sleeve_neutral"

    remove_ledger_position(ledger, "sleeve_intraday", "AVAXUSDT")
    assert owners_summary_from_ledger(ledger, live_pos)["AVAXUSDT"] == "sleeve_neutral"


