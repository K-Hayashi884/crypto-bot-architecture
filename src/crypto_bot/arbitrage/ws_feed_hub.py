"""Real-Time Hybrid WebSocket + Rate-Safe REST Quote Hub for 1-Second Arbitrage Monitoring.

Runs a dedicated background asyncio thread maintaining 7 persistent, auto-reconnecting
public WebSocket BBO streams (ZERO HTTP rate-limit consumption on Lighter Mainnet!):
  1. Lighter Mainnet   (wss://mainnet.zklighter.elliot.ai/stream  -> order_book/{mid})
  2. Hyperliquid       (wss://api.hyperliquid.xyz/ws              -> bbo)
  3. Aster             (wss://fstream.asterdex.com/stream         -> bookTicker)
  4. Binance Futures   (wss://fstream.binance.com/stream          -> bookTicker)
  5. Bybit Linear      (wss://stream.bybit.com/v5/public/linear   -> orderbook.1.*)
  6. OKX Swap          (wss://ws.okx.com/ws/v5/public             -> bbo-tbt)
  7. dYdX v4           (wss://indexer.dydx.trade/v4/ws            -> v4_orderbook)

Complemented by rate-safe background REST pollers:
  - Extended DEX BBO+Funding: every 1.5s (1 single tiny bulk endpoint)
  - Paradex DEX BBO+Funding : every 6.0s (avoids 6.4MB/s bandwidth burn)
  - Aevo DEX BBO            : every 8.0s (rate-safe across 10 coins)
  - Funding rates for all WSS venues: every 60.0s (funding updates slowly)
"""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import threading
import time
from typing import Any

import websockets

logger = logging.getLogger(__name__)


def _decode_paradex_sbe_book(
    raw: bytes,
) -> tuple[str, float, float, list[tuple[float, float]], list[tuple[float, float]]] | None:
    """Decode Paradex SBE `BboEvent` (tpl=2) or Interactive `BookEvent` (tpl=3) -> `(market, bid, ask, bids, asks)`."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) < 57:
        return None
    block_len, template_id, schema_id, _ver = struct.unpack_from("<HHHH", raw, 0)
    if schema_id != 1:
        return None
    if template_id == 2 and block_len >= 48:
        _ts_us, _seq, bid_raw, bid_sz_raw, ask_raw, ask_sz_raw = struct.unpack_from("<qqqqqq", raw, 8)
        if bid_raw <= 0 or ask_raw <= 0 or ask_raw < bid_raw:
            return None
        str_off = 8 + block_len
        if str_off >= len(raw):
            return None
        mlen = raw[str_off]
        if str_off + 1 + mlen > len(raw):
            return None
        market = bytes(raw[str_off + 1 : str_off + 1 + mlen]).decode("ascii", errors="ignore")
        b_px, a_px = bid_raw * 1e-8, ask_raw * 1e-8
        b_sz = max(0.0, bid_sz_raw * 1e-8)
        a_sz = max(0.0, ask_sz_raw * 1e-8)
        bids = [(b_px, b_sz)] if b_sz > 0 else []
        asks = [(a_px, a_sz)] if a_sz > 0 else []
        return market, b_px, a_px, bids, asks
    if template_id == 3 and block_len >= 49 and len(raw) >= 8 + block_len + 9:
        # BookEvent (templateId=3) on interactive@15@200ms: bids[] & asks[] include full RPI depth!
        _ts_us, _seq, _pkg, bid_raw, _bid_sz, ask_raw, _ask_sz = struct.unpack_from("<qqBqqqq", raw, 8)
        off = 8 + block_len
        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        b0_raw, a0_raw = 0, 0
        for grp_idx in range(2):  # 0 = bids group, 1 = asks group
            if off + 4 > len(raw):
                return None
            grp_blk, grp_cnt = struct.unpack_from("<HH", raw, off)
            pos = off + 4
            for i in range(grp_cnt):
                if grp_blk >= 16 and pos + 16 <= len(raw):
                    px_raw, sz_raw = struct.unpack_from("<qq", raw, pos)
                    if i == 0:
                        if grp_idx == 0:
                            b0_raw = px_raw
                        else:
                            a0_raw = px_raw
                    if px_raw > 0 and sz_raw > 0 and i < 15:
                        lvl = (px_raw * 1e-8, sz_raw * 1e-8)
                        if grp_idx == 0:
                            bids.append(lvl)
                        else:
                            asks.append(lvl)
                pos += grp_blk
            off += 4 + grp_blk * grp_cnt
        eff_bid = bid_raw if bid_raw > 0 else b0_raw
        eff_ask = ask_raw if ask_raw > 0 else a0_raw
        if eff_bid <= 0 or eff_ask <= 0 or eff_ask < eff_bid:
            return None
        if off >= len(raw):
            return None
        mlen = raw[off]
        if off + 1 + mlen > len(raw):
            return None
        market = bytes(raw[off + 1 : off + 1 + mlen]).decode("ascii", errors="ignore")
        bids.sort(key=lambda x: x[0], reverse=True)
        asks.sort(key=lambda x: x[0])
        return market, eff_bid * 1e-8, eff_ask * 1e-8, bids, asks
    return None


def _decode_paradex_sbe_bbo(raw: bytes) -> tuple[str, float, float] | None:
    """Decode Paradex SBE `BboEvent` (tpl=2) or Interactive `BookEvent` (tpl=3) -> `(market, bid, ask)`."""
    dec = _decode_paradex_sbe_book(raw)
    if dec is None:
        return None
    return dec[0], dec[1], dec[2]


def _apply_book_levels(book: dict[float, float], levels: list[Any]) -> None:
    """Update price->size dict from either [{'price','size'}] or [[price, size]] arrays."""
    for lv in levels:
        try:
            if isinstance(lv, dict):
                px = float(lv.get("price") or 0.0)
                sz = float(lv.get("size") or 0.0)
            else:
                px = float(lv[0])
                sz = float(lv[1])
            if px <= 0:
                continue
            if sz <= 0.0:
                book.pop(px, None)
            else:
                book[px] = sz
        except Exception:
            continue


def _top_bbo_from_books(bids: dict[float, float], asks: dict[float, float]) -> tuple[float, float]:
    """Extract sane `(best_bid, best_ask)`. Return `(0.0, 0.0)` on crossed book instead of destructive pruning."""
    if not bids or not asks:
        return 0.0, 0.0
    best_bid = max(bids.keys())
    best_ask = min(asks.keys())
    if best_bid > 0 and best_ask > best_bid:
        return best_bid, best_ask
    return 0.0, 0.0


def _top_levels_from_books(
    bids: dict[float, float],
    asks: dict[float, float],
    n: int = 15,
) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Return top `n` sorted `(px, sz)` levels for bids (desc) and asks (asc)."""
    top_b = sorted(((p, s) for p, s in bids.items() if p > 0 and s > 0), key=lambda x: x[0], reverse=True)[:n]
    top_a = sorted(((p, s) for p, s in asks.items() if p > 0 and s > 0), key=lambda x: x[0])[:n]
    return top_b, top_a


def compute_book_vwap(
    levels: list[tuple[float, float]],
    target_notional_usd: float,
) -> tuple[float, float]:
    """Walk sorted `[(px, sz), ...]` levels for `target_notional_usd` -> `(vwap_px, total_avail_usd)`.

    If total book depth across `levels` is smaller than `target_notional_usd`, returns `(0.0, total_avail_usd)`.
    """
    if not levels or target_notional_usd <= 0.0:
        return 0.0, 0.0
    rem_usd = float(target_notional_usd)
    filled_usd = 0.0
    filled_qty = 0.0
    avail_usd = 0.0
    for px, sz in levels:
        if px <= 0.0 or sz <= 0.0:
            continue
        lvl_usd = px * sz
        avail_usd += lvl_usd
        if rem_usd > 0.0:
            take_usd = min(rem_usd, lvl_usd)
            filled_usd += take_usd
            filled_qty += take_usd / px
            rem_usd -= take_usd
    if rem_usd > 1e-6 or filled_qty <= 0.0:
        return 0.0, avail_usd
    return filled_usd / filled_qty, avail_usd


def max_notional_within_slip_bps(
    levels: list[tuple[float, float]],
    ref_px: float,
    max_impact_bps: float,
    is_buy: bool,
) -> float:
    """Return max executable USD notional across `levels` whose marginal price stays within `max_impact_bps` of `ref_px`."""
    if not levels or ref_px <= 0.0 or max_impact_bps < 0.0:
        return 0.0
    lim_px = ref_px * (1.0 + max_impact_bps / 1e4) if is_buy else ref_px * (1.0 - max_impact_bps / 1e4)
    tot_usd = 0.0
    for px, sz in levels:
        if px <= 0.0 or sz <= 0.0:
            continue
        if (is_buy and px > lim_px + 1e-12) or ((not is_buy) and px < lim_px - 1e-12):
            break
        tot_usd += px * sz
    return tot_usd


class RealtimeArbitrageFeedHub:
    """Thread-safe real-time BBO + Funding quote hub backing 1-second Paper evaluation."""

    def __init__(self, coins: tuple[str, ...]) -> None:
        self.coins = tuple(coins)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        # quotes[venue][coin] = {"bid": float, "ask": float, "funding_ann_pct": float, "ts_mono": float}
        self._quotes: dict[str, dict[str, dict[str, float]]] = {}
        self._funding: dict[str, dict[str, float]] = {}
        self._venue_mode: dict[str, str] = {
            "lighter": "WSS",
            "extended": "WSS",
            "hyperliquid": "WSS",
            "aster": "WSS",
            "binance": "WSS",
            "bybit": "WSS",
            "okx": "WSS",
            "dydx": "WSS",
            "paradex": "WSS-SBE",
            "aevo": "REST-8s",
        }
        self._venue_err: dict[str, str] = {}
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        t_ws = threading.Thread(target=self._run_ws_thread, name="arb-ws-hub", daemon=True)
        t_rest = threading.Thread(target=self._run_rest_thread, name="arb-rest-hub", daemon=True)
        t_ws.start()
        t_rest.start()
        self._threads = [t_ws, t_rest]

    def stop(self) -> None:
        self._stop.set()

    def _set_bbo(
        self,
        venue: str,
        coin: str,
        bid: float,
        ask: float,
        funding_ann: float | None = None,
        *,
        bids: list[tuple[float, float]] | None = None,
        asks: list[tuple[float, float]] | None = None,
    ) -> None:
        if bid <= 0.0 or ask < bid:
            return
        now = time.monotonic()
        with self._lock:
            if funding_ann is not None:
                self._funding.setdefault(venue, {})[coin] = float(funding_ann)
            fr = self._funding.get(venue, {}).get(coin, 0.0)
            entry: dict[str, Any] = {
                "bid": float(bid),
                "ask": float(ask),
                "funding_ann_pct": float(fr),
                "ts_mono": now,
            }
            if bids:
                entry["bids"] = list(bids)
                entry["bid_usd"] = round(float(bids[0][0]) * float(bids[0][1]), 2)
            if asks:
                entry["asks"] = list(asks)
                entry["ask_usd"] = round(float(asks[0][0]) * float(asks[0][1]), 2)
            self._quotes.setdefault(venue, {})[coin] = entry
            self._venue_err.pop(venue, None)

    def _set_funding_map(self, venue: str, fr_map: dict[str, float]) -> None:
        with self._lock:
            dst = self._funding.setdefault(venue, {})
            for c, val in fr_map.items():
                dst[c] = float(val)
                if c in self._quotes.get(venue, {}):
                    self._quotes[venue][c]["funding_ann_pct"] = float(val)

    def snapshot(self) -> tuple[dict[str, dict[str, dict[str, float]]], dict[str, str], dict[str, float]]:
        """Return fresh snapshot `(quotes_by_venue, venue_status, venue_latest_ts)`."""
        now = time.monotonic()
        quotes_out: dict[str, dict[str, dict[str, float]]] = {}
        status_out: dict[str, str] = {}
        venue_ts: dict[str, float] = {}

        with self._lock:
            for vn, mode in self._venue_mode.items():
                cmap = self._quotes.get(vn) or {}
                fresh: dict[str, dict[str, float]] = {}
                max_ts = 0.0
                max_age_ok = 12.0 if mode.startswith("WSS") else 20.0
                for c, q in cmap.items():
                    age = now - float(q.get("ts_mono") or 0.0)
                    if age <= max_age_ok:
                        fresh[c] = dict(q)
                        if q["ts_mono"] > max_ts:
                            max_ts = q["ts_mono"]
                quotes_out[vn] = fresh
                if max_ts > 0:
                    venue_ts[vn] = max_ts
                err = self._venue_err.get(vn)
                if fresh:
                    age_ms = int((now - max_ts) * 1000)
                    status_out[vn] = f"OK {mode} ({len(fresh)}/{len(self.coins)}, {age_ms}ms前)"
                elif err:
                    status_out[vn] = f"RETRY {mode} ({err[:35]})"
                else:
                    status_out[vn] = f"INIT {mode} (0/{len(self.coins)})"

        return quotes_out, status_out, venue_ts

    # ------------------------------------------------------------------
    # Background REST Poller (Extended 1.5s, Paradex 6s, Aevo 8s, Funding 60s)
    # ------------------------------------------------------------------
    def _run_rest_thread(self) -> None:
        from crypto_bot.arbitrage.venue_quotes import (
            fetch_aevo_quotes,
            fetch_aster_quotes,
            fetch_binance_quotes,
            fetch_bybit_quotes,
            fetch_dydx_quotes,
            fetch_extended_quotes,
            fetch_hyperliquid_quotes,
            fetch_lighter_quotes,
            fetch_okx_quotes,
            fetch_paradex_quotes,
        )

        last_aevo = 0.0
        last_fr = 0.0

        while not self._stop.is_set():
            now = time.monotonic()

            if (now - last_aevo) >= 8.0:
                last_aevo = now
                try:
                    q = fetch_aevo_quotes(self.coins)
                    for c, v in q.items():
                        self._set_bbo("aevo", c, v["bid"], v["ask"], v["funding_ann_pct"])
                except Exception as exc:
                    with self._lock:
                        self._venue_err["aevo"] = str(exc)

            # Refresh funding rates (and seed initial quotes) for WSS venues every 60s
            if (now - last_fr) >= 60.0:
                last_fr = now
                for vn, fn in (
                    ("lighter", fetch_lighter_quotes),
                    ("paradex", fetch_paradex_quotes),
                    ("extended", fetch_extended_quotes),
                    ("hyperliquid", fetch_hyperliquid_quotes),
                    ("aster", fetch_aster_quotes),
                    ("binance", fetch_binance_quotes),
                    ("bybit", fetch_bybit_quotes),
                    ("okx", fetch_okx_quotes),
                    ("dydx", fetch_dydx_quotes),
                ):
                    if self._stop.is_set():
                        break
                    try:
                        q = fn(self.coins)
                        self._set_funding_map(vn, {c: v["funding_ann_pct"] for c, v in q.items()})
                        # Only seed BBO if WSS hasn't populated it yet
                        with self._lock:
                            existing = self._quotes.get(vn) or {}
                        for c, v in q.items():
                            if c not in existing:
                                self._set_bbo(vn, c, v["bid"], v["ask"], v["funding_ann_pct"])
                    except Exception:
                        continue

            time.sleep(0.25)

    # ------------------------------------------------------------------
    # Background Asyncio Thread for 7 Persistent WebSocket Streams
    # ------------------------------------------------------------------
    def _run_ws_thread(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._ws_supervisor())
        except Exception as exc:
            logger.warning("WSS supervisor exited: %s", exc)
        finally:
            loop.close()

    async def _ws_supervisor(self) -> None:
        tasks = [
            asyncio.create_task(self._loop_forever("lighter", self._ws_lighter)),
            asyncio.create_task(self._loop_forever("paradex", self._ws_paradex)),
            asyncio.create_task(self._loop_forever("extended", self._ws_extended)),
            asyncio.create_task(self._loop_forever("hyperliquid", self._ws_hyperliquid)),
            asyncio.create_task(self._loop_forever("aster", self._ws_binance_style("aster", "wss://fstream.asterdex.com/stream"))),
            asyncio.create_task(self._loop_forever("binance", self._ws_binance_style("binance", "wss://fstream.binance.com/stream"))),
            asyncio.create_task(self._loop_forever("bybit", self._ws_bybit)),
            asyncio.create_task(self._loop_forever("okx", self._ws_okx)),
            asyncio.create_task(self._loop_forever("dydx", self._ws_dydx)),
        ]
        while not self._stop.is_set():
            await asyncio.sleep(0.5)
        for t in tasks:
            t.cancel()

    async def _ws_paradex(self) -> None:
        url = "wss://ws.api.prod.paradex.trade/v1?sbeSchemaId=1&sbeSchemaVersion=3"
        want = {f"{c}-USD-PERP": c for c in self.coins}
        async with websockets.connect(
            url,
            ping_interval=20,
            ping_timeout=20,
            open_timeout=8,
            additional_headers={"User-Agent": "Mozilla/5.0"},
        ) as ws:
            for idx, mkt in enumerate(want, start=1):
                await ws.send(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "subscribe",
                            "params": {"channel": f"order_book.{mkt}.interactive@15@200ms"},
                            "id": idx,
                        }
                    )
                )
            async for raw in ws:
                if self._stop.is_set():
                    return
                if not isinstance(raw, (bytes, bytearray)):
                    continue
                dec = _decode_paradex_sbe_book(raw)
                if dec is None:
                    continue
                mkt, bid, ask, px_bids, px_asks = dec
                coin = want.get(mkt)
                if coin:
                    self._set_bbo("paradex", coin, bid, ask, bids=px_bids, asks=px_asks)

    async def _ws_extended_coin(self, coin: str) -> None:
        url = f"wss://api.starknet.extended.exchange/stream.extended.exchange/v1/orderbooks/{coin}-USD?depth=1"
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    url,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=8,
                    additional_headers={"User-Agent": "Mozilla/5.0"},
                ) as ws:
                    async for raw in ws:
                        if self._stop.is_set():
                            return
                        msg = json.loads(raw)
                        d = msg.get("data") or {}
                        b = d.get("b") or []
                        a = d.get("a") or []
                        if b and a:
                            bid = float(b[0].get("p") or 0.0)
                            ask = float(a[0].get("p") or 0.0)
                            bsz = float(b[0].get("q") or 0.0)
                            asz = float(a[0].get("q") or 0.0)
                            if bid > 0 and ask >= bid:
                                self._set_bbo(
                                    "extended",
                                    coin,
                                    bid,
                                    ask,
                                    bids=[(bid, bsz)] if bsz > 0 else None,
                                    asks=[(ask, asz)] if asz > 0 else None,
                                )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                with self._lock:
                    self._venue_err["extended"] = str(exc)
                await asyncio.sleep(3.0)

    async def _ws_extended(self) -> None:
        sub_tasks = [asyncio.create_task(self._ws_extended_coin(c)) for c in self.coins]
        try:
            await asyncio.gather(*sub_tasks)
        finally:
            for t in sub_tasks:
                t.cancel()

    async def _loop_forever(self, venue: str, coro_fn: Any) -> None:
        while not self._stop.is_set():
            try:
                await coro_fn()
            except asyncio.CancelledError:
                return
            except Exception as exc:
                with self._lock:
                    self._venue_err[venue] = str(exc)
                await asyncio.sleep(3.0)

    def _ws_binance_style(self, venue: str, base_ws: str) -> Any:
        async def _run() -> None:
            streams = "/".join(f"{c.lower()}usdt@bookTicker" for c in self.coins)
            want = {f"{c}USDT": c for c in self.coins}
            url = f"{base_ws}?streams={streams}"
            async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8) as ws:
                async for raw in ws:
                    if self._stop.is_set():
                        return
                    msg = json.loads(raw)
                    d = msg.get("data") or msg
                    sym = str(d.get("s") or "")
                    if sym in want:
                        bp = float(d.get("b") or 0.0)
                        ap = float(d.get("a") or 0.0)
                        bsz = float(d.get("B") or 0.0)
                        asz = float(d.get("A") or 0.0)
                        self._set_bbo(
                            venue,
                            want[sym],
                            bp,
                            ap,
                            bids=[(bp, bsz)] if bsz > 0 else None,
                            asks=[(ap, asz)] if asz > 0 else None,
                        )

        return _run

    async def _ws_hyperliquid(self) -> None:
        url = "wss://api.hyperliquid.xyz/ws"
        async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8) as ws:
            for c in self.coins:
                await ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": c}}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                msg = json.loads(raw)
                if msg.get("channel") == "bbo":
                    d = msg.get("data") or {}
                    c = str(d.get("coin") or "").upper()
                    bbo = d.get("bbo") or []
                    if c in self.coins and len(bbo) >= 2 and bbo[0] and bbo[1]:
                        bp = float(bbo[0]["px"])
                        ap = float(bbo[1]["px"])
                        bsz = float(bbo[0].get("sz") or 0.0)
                        asz = float(bbo[1].get("sz") or 0.0)
                        self._set_bbo(
                            "hyperliquid",
                            c,
                            bp,
                            ap,
                            bids=[(bp, bsz)] if bsz > 0 else None,
                            asks=[(ap, asz)] if asz > 0 else None,
                        )

    async def _ws_bybit(self) -> None:
        url = "wss://stream.bybit.com/v5/public/linear"
        want = {f"{c}USDT": c for c in self.coins}
        async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8) as ws:
            args = [f"orderbook.1.{c}USDT" for c in self.coins]
            await ws.send(json.dumps({"op": "subscribe", "args": args}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                msg = json.loads(raw)
                d = msg.get("data")
                if isinstance(d, dict):
                    sym = str(d.get("s") or "")
                    b = d.get("b") or []
                    a = d.get("a") or []
                    if sym in want and b and a:
                        self._set_bbo("bybit", want[sym], float(b[0][0]), float(a[0][0]))

    async def _ws_okx(self) -> None:
        url = "wss://ws.okx.com/ws/v5/public"
        want = {f"{c}-USDT-SWAP": c for c in self.coins}
        async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8) as ws:
            args = [{"channel": "bbo-tbt", "instId": f"{c}-USDT-SWAP"} for c in self.coins]
            await ws.send(json.dumps({"op": "subscribe", "args": args}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                msg = json.loads(raw)
                arg = msg.get("arg") or {}
                inst = str(arg.get("instId") or "")
                arr = msg.get("data") or []
                if inst in want and arr:
                    row = arr[0]
                    b = row.get("bids") or []
                    a = row.get("asks") or []
                    if b and a:
                        self._set_bbo("okx", want[inst], float(b[0][0]), float(a[0][0]))

    async def _ws_lighter(self) -> None:
        from crypto_bot.arbitrage.venue_quotes import _http_get_json
        from crypto_bot.execution.lighter_pool import LIGHTER_MAINNET_URL

        ob = await asyncio.to_thread(_http_get_json, f"{LIGHTER_MAINNET_URL}/api/v1/orderBooks")
        want = set(self.coins)
        mid_to_coin: dict[int, str] = {}
        for b in ob.get("order_books") or []:
            if str(b.get("market_type") or "perp") != "perp" or str(b.get("status") or "") != "active":
                continue
            sym = str(b.get("symbol") or "").upper().replace("USDT", "").replace("-USD", "")
            if sym in want:
                mid_to_coin[int(b["market_id"])] = sym

        books: dict[str, tuple[dict[float, float], dict[float, float]]] = {c: ({}, {}) for c in mid_to_coin.values()}
        started_mono = time.monotonic()
        url = "wss://mainnet.zklighter.elliot.ai/stream"
        async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8, max_size=4_000_000) as ws:
            for mid in mid_to_coin:
                await ws.send(json.dumps({"type": "subscribe", "channel": f"order_book/{mid}"}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                if (time.monotonic() - started_mono) >= 600.0:
                    break
                msg = json.loads(raw)
                ch = str(msg.get("channel") or "")
                if not ch.startswith("order_book:"):
                    continue
                try:
                    mid = int(ch.split(":", 1)[1])
                except Exception:
                    continue
                coin = mid_to_coin.get(mid)
                if not coin:
                    continue
                ob_d = msg.get("order_book") or {}
                bids_b, asks_b = books[coin]
                if msg.get("type") == "subscribed/order_book":
                    bids_b.clear()
                    asks_b.clear()
                _apply_book_levels(bids_b, ob_d.get("bids") or [])
                _apply_book_levels(asks_b, ob_d.get("asks") or [])
                bb, ba = _top_bbo_from_books(bids_b, asks_b)
                if bb > 0 and ba > bb:
                    tb, ta = _top_levels_from_books(bids_b, asks_b, 15)
                    self._set_bbo("lighter", coin, bb, ba, bids=tb, asks=ta)
                elif bids_b and asks_b:
                    # Crossed incremental book -> reconnect immediately to rebuild clean snapshot
                    break

    async def _ws_dydx(self) -> None:
        url = "wss://indexer.dydx.trade/v4/ws"
        want = {f"{c}-USD": c for c in self.coins}
        books: dict[str, tuple[dict[float, float], dict[float, float]]] = {c: ({}, {}) for c in self.coins}
        started_mono = time.monotonic()
        async with websockets.connect(url, ping_interval=20, ping_timeout=20, open_timeout=8, max_size=4_000_000) as ws:
            for inst in want:
                await ws.send(json.dumps({"type": "subscribe", "channel": "v4_orderbook", "id": inst}))
            async for raw in ws:
                if self._stop.is_set():
                    return
                # Periodically refresh snapshot every 10 minutes so incremental deltas never drift
                if (time.monotonic() - started_mono) >= 600.0:
                    return
                msg = json.loads(raw)
                inst = str(msg.get("id") or "")
                coin = want.get(inst)
                if not coin:
                    continue
                mtype = str(msg.get("type") or "")
                contents = msg.get("contents")
                bids_b, asks_b = books[coin]
                if mtype == "subscribed":
                    bids_b.clear()
                    asks_b.clear()
                if mtype in ("subscribed", "channel_data") and isinstance(contents, dict):
                    _apply_book_levels(bids_b, contents.get("bids") or [])
                    _apply_book_levels(asks_b, contents.get("asks") or [])
                    bb, ba = _top_bbo_from_books(bids_b, asks_b)
                    if bb > 0 and ba >= bb:
                        tb, ta = _top_levels_from_books(bids_b, asks_b, 15)
                        self._set_bbo("dydx", coin, bb, ba, bids=tb, asks=ta)
                elif mtype == "channel_batch_data" and isinstance(contents, list):
                    for batch_item in contents:
                        if isinstance(batch_item, dict):
                            _apply_book_levels(bids_b, batch_item.get("bids") or [])
                            _apply_book_levels(asks_b, batch_item.get("asks") or [])
                    bb, ba = _top_bbo_from_books(bids_b, asks_b)
                    if bb > 0 and ba >= bb:
                        tb, ta = _top_levels_from_books(bids_b, asks_b, 15)
                        self._set_bbo("dydx", coin, bb, ba, bids=tb, asks=ta)
