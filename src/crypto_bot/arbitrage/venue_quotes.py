"""Public REST Market Data & Funding Quote Adapters across DEX and CEX Perp Venues."""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import requests

from crypto_bot.execution.lighter_pool import LIGHTER_MAINNET_URL

ARB_COINS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "DOGE", "SUI", "AVAX", "LINK", "BNB", "ADA")
_MEM_CACHE: dict[str, tuple[float, Any]] = {}
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "crypto-bot-public-feed/1.0"})


def _cached_mem(key: str, ttl_sec: float, fn: Any) -> Any:
    now = time.monotonic()
    hit = _MEM_CACHE.get(key)
    if hit is not None and (now - hit[0]) < ttl_sec:
        return hit[1]
    val = fn()
    _MEM_CACHE[key] = (now, val)
    return val


def _http_get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 6.0) -> Any:
    r = _SESSION.get(url, params=params, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _http_post_json(url: str, payload: dict[str, Any], timeout: float = 6.0) -> Any:
    r = _SESSION.post(url, json=payload, timeout=timeout)
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# 11 Venue Public Fetchers (All returning {coin: {bid, ask, funding_ann_pct}})
# ---------------------------------------------------------------------------

def fetch_binance_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}USDT": c for c in coins}
    books = _http_get_json("https://fapi.binance.com/fapi/v1/ticker/bookTicker")
    fr_map = _cached_mem(
        "binance_fr",
        60.0,
        lambda: {
            want[str(row.get("symbol") or "")]: float(row.get("lastFundingRate") or 0.0) * 3.0 * 365.0 * 100.0
            for row in _http_get_json("https://fapi.binance.com/fapi/v1/premiumIndex")
            if str(row.get("symbol") or "") in want
        },
    )
    for row in books:
        sym = str(row.get("symbol") or "")
        if sym in want:
            c = want[sym]
            bid = float(row.get("bidPrice") or 0.0)
            ask = float(row.get("askPrice") or 0.0)
            if bid > 0 and ask >= bid:
                out[c] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
    return out


def fetch_bybit_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}USDT": c for c in coins}
    data = _http_get_json("https://api.bybit.com/v5/market/tickers", params={"category": "linear"})
    for row in (data.get("result") or {}).get("list") or []:
        sym = str(row.get("symbol") or "")
        if sym in want:
            c = want[sym]
            bid = float(row.get("bid1Price") or 0.0)
            ask = float(row.get("ask1Price") or 0.0)
            fr = float(row.get("fundingRate") or 0.0)
            iv_h = float(row.get("fundingIntervalHour") or 8.0)
            fr_ann = fr * (24.0 / max(iv_h, 1.0)) * 365.0 * 100.0
            if bid > 0 and ask >= bid:
                out[c] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_ann}
    return out


def fetch_okx_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}-USDT-SWAP": c for c in coins}
    data = _http_get_json("https://www.okx.com/api/v5/market/tickers", params={"instType": "SWAP"})

    def _fetch_okx_fr() -> dict[str, float]:
        res: dict[str, float] = {}
        for c in coins:
            try:
                fd = _http_get_json(
                    "https://www.okx.com/api/v5/public/funding-rate",
                    params={"instId": f"{c}-USDT-SWAP"},
                    timeout=3.5,
                )
                arr = fd.get("data") or []
                if arr:
                    res[c] = float(arr[0].get("fundingRate") or 0.0) * 3.0 * 365.0 * 100.0
            except Exception:
                pass
        return res

    fr_map = _cached_mem("okx_fr", 90.0, _fetch_okx_fr)
    for row in data.get("data") or []:
        inst = str(row.get("instId") or "")
        if inst in want:
            c = want[inst]
            bid = float(row.get("bidPx") or 0.0)
            ask = float(row.get("askPx") or 0.0)
            if bid > 0 and ask >= bid:
                out[c] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
    return out


def fetch_hyperliquid_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = set(coins)
    data = _http_post_json("https://api.hyperliquid.xyz/info", {"type": "metaAndAssetCtxs"})
    if not isinstance(data, list) or len(data) < 2:
        return out
    universe = (data[0] or {}).get("universe") or []
    ctxs = data[1] or []
    for meta, ctx in zip(universe, ctxs):
        name = str(meta.get("name") or "").upper()
        if name not in want:
            continue
        imp = ctx.get("impactPxs") or []
        mark = float(ctx.get("markPx") or ctx.get("midPx") or 0.0)
        bid = float(imp[0]) if len(imp) >= 2 and imp[0] else mark * 0.9999
        ask = float(imp[1]) if len(imp) >= 2 and imp[1] else mark * 1.0001
        if ask < bid:
            bid, ask = ask, bid
        fr_1h = float(ctx.get("funding") or 0.0)
        if bid > 0 and ask >= bid:
            out[name] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_1h * 24.0 * 365.0 * 100.0}
    return out


def fetch_lighter_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = set(coins)

    def _load_mids() -> dict[str, int]:
        ob = _http_get_json(f"{LIGHTER_MAINNET_URL}/api/v1/orderBooks")
        mm: dict[str, int] = {}
        for b in ob.get("order_books") or []:
            if str(b.get("market_type") or "perp") != "perp" or str(b.get("status") or "") != "active":
                continue
            sym = str(b.get("symbol") or "").upper().replace("USDT", "").replace("-USD", "")
            if sym in want:
                mm[sym] = int(b["market_id"])
        return mm

    def _load_fr() -> dict[int, float]:
        res: dict[int, float] = {}
        try:
            fr_res = _http_get_json(f"{LIGHTER_MAINNET_URL}/api/v1/funding-rates")
            for row in fr_res.get("funding_rates") or []:
                if str(row.get("exchange") or "").lower() == "lighter":
                    res[int(row["market_id"])] = float(row.get("rate") or 0.0) * 3.0 * 365.0 * 100.0
        except Exception:
            pass
        return res

    mid_map = _cached_mem("lighter_mids", 300.0, _load_mids)
    fr_by_mid = _cached_mem("lighter_fr", 60.0, _load_fr)

    def _one(item: tuple[str, int]) -> tuple[str, dict[str, float]] | None:
        c, mid = item
        try:
            book = _http_get_json(
                f"{LIGHTER_MAINNET_URL}/api/v1/orderBookOrders",
                params={"market_id": mid, "limit": 5},
                timeout=4.0,
            )
            bids = book.get("bids") or []
            asks = book.get("asks") or []
            if bids and asks:
                bid = max(float(x["price"]) for x in bids)
                ask = min(float(x["price"]) for x in asks)
                if bid > 0 and ask >= bid:
                    return c, {"bid": bid, "ask": ask, "funding_ann_pct": fr_by_mid.get(mid, 0.0)}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(_one, mid_map.items()):
            if res is not None:
                out[res[0]] = res[1]
    return out


def fetch_extended_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    """Fetch Extended live L2 orderbook BBO (never stale marketStats) + 60s cached hourly funding."""
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}-USD": c for c in coins}

    def _load_fr() -> dict[str, float]:
        res: dict[str, float] = {}
        data = _http_get_json("https://api.starknet.extended.exchange/api/v1/info/markets")
        for row in data.get("data") or []:
            name = str(row.get("name") or "")
            if name in want and str(row.get("status") or "") == "ACTIVE":
                st = row.get("marketStats") or {}
                res[want[name]] = float(st.get("fundingRate") or 0.0) * 24.0 * 365.0 * 100.0
        return res

    fr_map = _cached_mem("extended_fr", 60.0, _load_fr)

    def _one(c: str) -> tuple[str, dict[str, float]] | None:
        if c not in fr_map:
            return None
        try:
            ob = _http_get_json(f"https://api.starknet.extended.exchange/api/v1/info/markets/{c}-USD/orderbook", timeout=4.0)
            d = ob.get("data") or {}
            bids = d.get("bid") or []
            asks = d.get("ask") or []
            if bids and asks:
                bid = float(bids[0]["price"])
                ask = float(asks[0]["price"])
                if bid > 0 and ask >= bid:
                    return c, {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(_one, coins):
            if res is not None:
                out[res[0]] = res[1]
    return out


def fetch_aster_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}USDT": c for c in coins}
    books = _http_get_json("https://fapi.asterdex.com/fapi/v1/ticker/bookTicker")
    fr_map = _cached_mem(
        "aster_fr",
        60.0,
        lambda: {
            want[str(row.get("symbol") or "")]: float(row.get("lastFundingRate") or 0.0) * 3.0 * 365.0 * 100.0
            for row in _http_get_json("https://fapi.asterdex.com/fapi/v1/premiumIndex")
            if str(row.get("symbol") or "") in want
        },
    )
    for row in books:
        sym = str(row.get("symbol") or "")
        if sym in want:
            c = want[sym]
            bid = float(row.get("bidPrice") or 0.0)
            ask = float(row.get("askPrice") or 0.0)
            if bid > 0 and ask >= bid:
                out[c] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
    return out


def fetch_paradex_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    want = {f"{c}-USD-PERP": c for c in coins}
    data = _http_get_json("https://api.prod.paradex.trade/v1/markets/summary", params={"market": "ALL"}, timeout=8.0)
    for row in data.get("results") or []:
        sym = str(row.get("symbol") or "")
        if sym not in want:
            continue
        bid = float(row.get("bid") or 0.0)
        ask = float(row.get("ask") or 0.0)
        # Paradex funding_period_hours = 8 -> * 3 * 365 * 100
        fr_8h = float(row.get("funding_rate") or 0.0)
        if bid > 0 and ask >= bid:
            out[want[sym]] = {"bid": bid, "ask": ask, "funding_ann_pct": fr_8h * 3.0 * 365.0 * 100.0}
    return out


def fetch_dydx_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}

    def _load_fr() -> dict[str, float]:
        res: dict[str, float] = {}
        mkts = (_http_get_json("https://indexer.dydx.trade/v4/perpetualMarkets") or {}).get("markets") or {}
        for c in coins:
            m = mkts.get(f"{c}-USD")
            if m and str(m.get("status") or "") == "ACTIVE":
                res[c] = float(m.get("nextFundingRate") or 0.0) * 24.0 * 365.0 * 100.0
        return res

    fr_map = _cached_mem("dydx_fr", 60.0, _load_fr)

    def _one(c: str) -> tuple[str, dict[str, float]] | None:
        if c not in fr_map:
            return None
        try:
            ob = _http_get_json(f"https://indexer.dydx.trade/v4/orderbooks/perpetualMarket/{c}-USD", timeout=4.0)
            bids = ob.get("bids") or []
            asks = ob.get("asks") or []
            if bids and asks:
                bid = float(bids[0]["price"])
                ask = float(asks[0]["price"])
                if bid > 0 and ask >= bid:
                    return c, {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(_one, coins):
            if res is not None:
                out[res[0]] = res[1]
    return out


def fetch_orderly_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}

    def _load_fr() -> dict[str, float]:
        res: dict[str, float] = {}
        rows = ((_http_get_json("https://api-evm.orderly.org/v1/public/futures") or {}).get("data") or {}).get("rows") or []
        want = {f"PERP_{c}_USDC": c for c in coins}
        for row in rows:
            sym = str(row.get("symbol") or "")
            if sym in want and str(row.get("status") or "ACTIVE") == "ACTIVE":
                fr_8h = float(row.get("est_funding_rate") or row.get("last_funding_rate") or 0.0)
                res[want[sym]] = fr_8h * 3.0 * 365.0 * 100.0
        return res

    fr_map = _cached_mem("orderly_fr", 60.0, _load_fr)

    def _one(c: str) -> tuple[str, dict[str, float]] | None:
        if c not in fr_map:
            return None
        try:
            ob = _http_get_json(f"https://api-evm.orderly.org/v1/public/orderbook/PERP_{c}_USDC", params={"max_level": 1}, timeout=4.0)
            d = ob.get("data") or {}
            bids = d.get("bids") or []
            asks = d.get("asks") or []
            if bids and asks:
                bid = float(bids[0]["price"])
                ask = float(asks[0]["price"])
                if bid > 0 and ask >= bid:
                    return c, {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(_one, coins):
            if res is not None:
                out[res[0]] = res[1]
    return out


def fetch_aevo_quotes(coins: tuple[str, ...] = ARB_COINS) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}

    def _load_fr() -> dict[str, float]:
        res: dict[str, float] = {}
        for c in coins:
            try:
                f = _http_get_json("https://api.aevo.xyz/funding", params={"instrument_name": f"{c}-PERP"}, timeout=3.5)
                if "funding_rate" in f:
                    res[c] = float(f.get("funding_rate") or 0.0) * 24.0 * 365.0 * 100.0
            except Exception:
                pass
        return res

    fr_map = _cached_mem("aevo_fr", 90.0, _load_fr)

    def _one(c: str) -> tuple[str, dict[str, float]] | None:
        if c not in fr_map:
            return None
        try:
            ob = _http_get_json("https://api.aevo.xyz/orderbook", params={"instrument_name": f"{c}-PERP"}, timeout=4.0)
            bids = ob.get("bids") or []
            asks = ob.get("asks") or []
            if bids and asks:
                bid = float(bids[0][0])
                ask = float(asks[0][0])
                if bid > 0 and ask >= bid:
                    return c, {"bid": bid, "ask": ask, "funding_ann_pct": fr_map.get(c, 0.0)}
        except Exception:
            return None
        return None

    with ThreadPoolExecutor(max_workers=5) as ex:
        for res in ex.map(_one, coins):
            if res is not None:
                out[res[0]] = res[1]
    return out


