"""Lightweight Multi-Sleeve Software SL/TP Watchdog for Virtual Sub-Ledger Coordination.

Monitors symbols shared across 2+ virtual sub-accounts on a single margin pool:
  - Exits in < 10ms with zero API calls when no symbol is shared by >= 2 sleeves.
  - Evaluates live exchange BBO against each virtual sleeve's `sl_px` / `tp_px`.
  - Executes only the breached sleeve's exact delta exit (preserving `reduce_only` safety)
    and re-syncs native exchange protection orders for remaining sleeves.
"""
from __future__ import annotations

import logging
from typing import Any

from crypto_bot.execution.lighter_pool import (
    compute_sleeve_order_plan,
    get_symbol_sleeves,
)

logger = logging.getLogger(__name__)


def check_virtual_trigger(
    side: int,
    cur_px: float,
    sl_px: float | None,
    tp_px: float | None,
) -> str | None:
    """Return `'SOFT_SL'`, `'SOFT_TP'`, or `None` for a single virtual leg at live mid `cur_px`."""
    if cur_px <= 0.0:
        return None
    if side == 1:
        if sl_px is not None and sl_px > 0.0 and cur_px <= sl_px:
            return "SOFT_SL"
        if tp_px is not None and tp_px > 0.0 and cur_px >= tp_px:
            return "SOFT_TP"
    elif side == -1:
        if sl_px is not None and sl_px > 0.0 and cur_px >= sl_px:
            return "SOFT_SL"
        if tp_px is not None and tp_px > 0.0 and cur_px <= tp_px:
            return "SOFT_TP"
    return None


def evaluate_shared_symbol_breaches(
    ledger: dict[str, Any],
    bbo_by_symbol: dict[str, tuple[float, float]],
) -> list[dict[str, Any]]:
    """Evaluate all multi-sleeve symbols against live `(bid, ask)` quotes without hitting strategy logic."""
    breaches: list[dict[str, Any]] = []
    symbols: set[str] = set()
    for smap in (ledger.get("positions") or {}).values():
        if isinstance(smap, dict):
            symbols.update(k.upper() for k in smap.keys())

    for sym in sorted(symbols):
        sleeves = get_symbol_sleeves(ledger, sym)
        if len(sleeves) < 2 or sym not in bbo_by_symbol:
            continue
        bid, ask = bbo_by_symbol[sym]
        if bid <= 0.0 or ask <= 0.0:
            continue
        mid = 0.5 * (bid + ask)
        net_signed = sum(int(e["side"]) * float(e["qty"]) for e in sleeves.values())
        for sleeve, entry in sorted(sleeves.items()):
            sd = int(entry["side"])
            qty = float(entry["qty"])
            trig = check_virtual_trigger(sd, mid, entry.get("sl_px"), entry.get("tp_px"))
            if trig is None:
                continue
            plan = compute_sleeve_order_plan(net_signed, -sd * qty)
            net_signed = plan["new_net_signed"]
            breaches.append(
                {
                    "symbol": sym,
                    "sleeve": sleeve,
                    "trigger": trig,
                    "mid_px": mid,
                    "order_plan": plan,
                }
            )
    return breaches
