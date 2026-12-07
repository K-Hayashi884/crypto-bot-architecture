"""Live Mainnet Perp DEX Arbitrage Adapters for Paradex, Aster DEX (V3), and dYdX v4 (standby).

Zero new third-party SDK dependencies required:
  - Paradex: Pure-Python Starknet SNIP-12 Rev0 Pedersen signing via `fast_stark_crypto` + `eth_utils`.
  - Aster DEX V3: Official EIP-712 `AsterSignTransaction` (chainId=1666) via `eth_account`.
  - dYdX v4: Read-only Indexer balance/position monitor (auto-reports `$0.00` until funded & key confirmed).

All live execution methods enforce:
  - Per-coin exchange-max leverage unlock (matching Hyperliquid & Extended)
  - Exact post-order fill quantity & average price verification (NEVER assumes requested qty filled!)
  - `reduce_only` flat guard so unwinds/exits can NEVER open a reverse naked leg
  - Orphan position enumeration for the 15-second zero-naked-position watchdog
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import os
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any

import requests
from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import keccak

logger = logging.getLogger(__name__)


def _first_pos_float(*vals: Any) -> float:
    """Return the first strictly positive float value (immune to truthy '0' / '0.00' strings)."""
    for v in vals:
        if v is None or v == "":
            continue
        try:
            fv = float(v)
            if math.isfinite(fv) and fv > 0.0:
                return fv
        except Exception:
            continue
    return 0.0


def _quantize_str(val: float | Decimal, step: float | Decimal, *, round_up: bool = False) -> str:
    d_step = step if isinstance(step, Decimal) else Decimal(str(step))
    d_val = val if isinstance(val, Decimal) else Decimal(str(val))
    if d_step <= 0:
        return format(d_val.normalize(), "f")
    rounding = ROUND_UP if round_up else ROUND_DOWN
    q = (d_val / d_step).to_integral_value(rounding=rounding) * d_step
    s = format(q.normalize(), "f")
    return "0" if s in ("-0", "-0.0") else s


# ======================================================================
# 1) PARADEX MAINNET CLIENT (Starknet SNIP-12 Rev0 via fast_stark_crypto)
# ======================================================================
def _starknet_keccak(text: str) -> int:
    return int.from_bytes(keccak(text=text), "big") & ((1 << 250) - 1)


def _short_str_felt(s: str) -> int:
    return int.from_bytes(s.encode("ascii"), "big")


def _pedersen_hash_many(fsc: Any, elements: list[int]) -> int:
    h = 0
    for e in elements:
        h = fsc.pedersen_hash(h, int(e))
    return fsc.pedersen_hash(h, len(elements))


def paradex_domain_hash(fsc: Any, chain_id_str: str) -> int:
    type_hash = _starknet_keccak("StarkNetDomain(name:felt,chainId:felt,version:felt)")
    return _pedersen_hash_many(
        fsc,
        [type_hash, _short_str_felt("Paradex"), _short_str_felt(chain_id_str), 1],
    )


def paradex_sign_auth(
    fsc: Any,
    priv_int: int,
    account_int: int,
    chain_id_str: str,
    timestamp: int,
    expiration: int,
) -> str:
    dom_h = paradex_domain_hash(fsc, chain_id_str)
    req_type_hash = _starknet_keccak(
        "Request(method:felt,path:felt,body:felt,timestamp:felt,expiration:felt)"
    )
    req_h = _pedersen_hash_many(
        fsc,
        [
            req_type_hash,
            _short_str_felt("POST"),
            _short_str_felt("/v1/auth"),
            _short_str_felt(""),
            int(timestamp),
            int(expiration),
        ],
    )
    msg_hash = _pedersen_hash_many(
        fsc,
        [_short_str_felt("StarkNet Message"), dom_h, account_int, req_h],
    )
    r_sig, s_sig = fsc.sign(priv_int, msg_hash)
    return json.dumps([str(r_sig), str(s_sig)])


def paradex_sign_order(
    fsc: Any,
    priv_int: int,
    account_int: int,
    chain_id_str: str,
    sig_ts_ms: int,
    market: str,
    is_buy: bool,
    order_type: str,
    size_str: str,
    price_str: str,
) -> str:
    """Sign a Paradex SNIP-12 Rev0 `Order` message (bit-exact to `paradex_py/message/order.py`)."""
    dom_h = paradex_domain_hash(fsc, chain_id_str)
    ord_type_hash = _starknet_keccak(
        "Order(timestamp:felt,market:felt,side:felt,orderType:felt,size:felt,price:felt)"
    )
    chain_side = 1 if is_buy else 2
    chain_size = int((Decimal(size_str) * Decimal("100000000")).to_integral_value(rounding=ROUND_DOWN))
    chain_price = (
        0
        if order_type.upper() == "MARKET"
        else int((Decimal(price_str) * Decimal("100000000")).to_integral_value(rounding=ROUND_DOWN))
    )
    ord_h = _pedersen_hash_many(
        fsc,
        [
            ord_type_hash,
            int(sig_ts_ms),
            _short_str_felt(market),
            chain_side,
            _short_str_felt(order_type.upper()),
            chain_size,
            chain_price,
        ],
    )
    msg_hash = _pedersen_hash_many(
        fsc,
        [_short_str_felt("StarkNet Message"), dom_h, account_int, ord_h],
    )
    r_sig, s_sig = fsc.sign(priv_int, msg_hash)
    return json.dumps([str(r_sig), str(s_sig)])


class ParadexArbClient:
    """Live Paradex Mainnet REST client for 250ms arbitrage execution."""

    BASE_URL = "https://api.prod.paradex.trade/v1"

    def __init__(self, l2_address: str, l2_public_key: str, l2_private_key: str) -> None:
        self.l2_address = l2_address.strip()
        self.l2_public_key = l2_public_key.strip()
        self.l2_private_key = l2_private_key.strip()
        self._account_int = int(self.l2_address, 16) if self.l2_address else 0
        self._priv_int = int(self.l2_private_key, 16) if self.l2_private_key else 0
        self.chain_id_str = "PRIVATE_SN_PARACLEAR_MAINNET"
        self.markets: dict[str, dict[str, Any]] = {}
        self._jwt: str = ""
        self._jwt_exp_mono: float = 0.0
        self._auth_lock = threading.Lock()
        self._session = requests.Session()
        self._session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    @property
    def configured(self) -> bool:
        return bool(self.l2_address and self.l2_public_key and self.l2_private_key)

    def _ensure_jwt(self, force: bool = False) -> str:
        with self._auth_lock:
            now = time.monotonic()
            if not force and self._jwt and now < self._jwt_exp_mono:
                return self._jwt
            import fast_stark_crypto as fsc

            ts = int(time.time())
            exp = ts + 240
            sig = paradex_sign_auth(fsc, self._priv_int, self._account_int, self.chain_id_str, ts, exp)
            headers = {
                "Accept": "application/json",
                "PARADEX-STARKNET-ACCOUNT": self.l2_address,
                "PARADEX-STARKNET-SIGNATURE": sig,
                "PARADEX-TIMESTAMP": str(ts),
                "PARADEX-SIGNATURE-EXPIRATION": str(exp),
            }
            r = self._session.post(
                f"{self.BASE_URL}/auth/{self.l2_public_key}",
                params={"token_usage": "interactive"},
                headers=headers,
                timeout=10,
            )
            if r.status_code != 200:
                raise RuntimeError(f"Paradex auth HTTP {r.status_code}: {r.text[:160]}")
            jwt = str(r.json().get("jwt_token") or "")
            if not jwt:
                raise RuntimeError("Paradex auth returned empty jwt_token")
            self._jwt = jwt
            # Refresh proactively every 180s (tokens last 300s)
            self._jwt_exp_mono = now + 180.0
            return self._jwt

    def _req(self, method: str, path: str, *, params: dict[str, Any] | None = None, json_body: dict[str, Any] | None = None) -> requests.Response:
        for attempt in range(2):
            jwt = self._ensure_jwt(force=(attempt > 0))
            hdr = {"Authorization": f"Bearer {jwt}", "Accept": "application/json", "Content-Type": "application/json"}
            r = self._session.request(method, f"{self.BASE_URL}{path}", headers=hdr, params=params, json=json_body, timeout=10)
            if r.status_code == 401 and attempt == 0:
                continue
            return r
        return r  # pragma: no cover

    def initialize_sync(self, coins: tuple[str, ...], max_leverage: float, live: bool) -> None:
        if not self.configured:
            return
        try:
            cfg = self._session.get(f"{self.BASE_URL}/system/config", timeout=10).json()
            if cfg.get("starknet_chain_id"):
                self.chain_id_str = str(cfg["starknet_chain_id"])
        except Exception as exc:
            logger.warning("Paradex system/config err (using default mainnet chain): %s", exc)

        mkts = self._session.get(f"{self.BASE_URL}/markets", timeout=10).json().get("results") or []
        want = {f"{c.upper()}-USD-PERP": c.upper() for c in coins}
        for m in mkts:
            sym = str(m.get("symbol") or "")
            if sym not in want:
                continue
            coin = want[sym]
            imf = float((m.get("delta1_cross_margin_params") or {}).get("imf_base") or 0.05)
            ex_max = max(1, int(round(1.0 / imf))) if imf > 0 else 10
            self.markets[coin] = {
                "symbol": sym,
                "step": float(m.get("order_size_increment") or 0.01),
                "tick": float(m.get("price_tick_size") or 0.01),
                "min_notional": max(10.5, float(m.get("min_notional") or 10.0) * 1.05),
                "maxLeverage": ex_max,
            }

        # Verify auth & unlock cross leverage up to min(max_leverage, ex_max) when live
        self._ensure_jwt(force=True)
        if live and self.markets:
            try:
                cur_cfg: dict[str, int] = {}
                rm = self._req("GET", "/account/margin")
                if rm.status_code == 200:
                    for item in (rm.json().get("configs") or []):
                        cur_cfg[str(item.get("market") or "")] = int(item.get("leverage") or 0)
                for coin, m in self.markets.items():
                    sym = m["symbol"]
                    tgt_lv = max(1, min(int(max_leverage), int(m["maxLeverage"])))
                    if cur_cfg.get(sym, 0) < tgt_lv:
                        r_set = self._req("POST", f"/account/margin/{sym}", json_body={"leverage": tgt_lv, "margin_type": "CROSS"})
                        if r_set.status_code not in (200, 201):
                            logger.warning("Paradex set margin(%s, %sx) HTTP %d: %s", sym, tgt_lv, r_set.status_code, r_set.text[:120])
            except Exception as exc:
                logger.warning("Paradex margin init err: %s", exc)

    def fetch_balance_usd_sync(self) -> float:
        if not self.configured:
            return 0.0
        r = self._req("GET", "/account")
        if r.status_code != 200:
            raise RuntimeError(f"Paradex /account HTTP {r.status_code}: {r.text[:120]}")
        d = r.json() or {}
        return round(float(d.get("account_value") or d.get("total_collateral") or 0.0), 4)

    def fetch_open_positions_sync(self) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        r = self._req("GET", "/positions")
        if r.status_code != 200:
            raise RuntimeError(f"Paradex /positions HTTP {r.status_code}: {r.text[:120]}")
        out: list[dict[str, Any]] = []
        for p in (r.json().get("results") or []):
            if str(p.get("status") or "").upper() != "OPEN":
                continue
            sz = abs(float(p.get("size") or 0.0))
            if sz <= 1e-12:
                continue
            mkt = str(p.get("market") or "")
            coin = mkt.replace("-USD-PERP", "").upper()
            side = 1 if str(p.get("side") or "").upper() == "LONG" else -1
            mpx = float(p.get("average_entry_price") or p.get("last_updated_at_price") or 0.0)
            out.append({"coin": coin, "side": side, "size": sz, "mark_price": mpx})
        return out

    def cancel_all_open_orders_sync(self) -> int:
        if not self.configured:
            return 0
        try:
            ro = self._req("GET", "/orders")
            if ro.status_code == 200:
                open_list = (ro.json() or {}).get("results") or []
                if not open_list:
                    return 0
                r = self._req("DELETE", "/orders")
                return len(open_list) if r.status_code in (200, 204) else 0
        except Exception:
            pass
        r = self._req("DELETE", "/orders")
        return 0 if r.status_code not in (200, 204) else 0

    def place_ioc_order_sync(
        self,
        coin: str,
        side: int,  # +1 BUY, -1 SELL
        qty: float,
        lim_px: float,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        c = coin.upper()
        m = self.markets.get(c)
        if not m:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"PX_NO_MKT:{c}"}
        is_buy = side == 1
        q_str = _quantize_str(qty, m["step"], round_up=False)
        p_str = _quantize_str(lim_px, m["tick"], round_up=is_buy)
        if float(q_str) <= 0.0 or float(p_str) <= 0.0:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": "PX_ZERO_LOT"}

        import fast_stark_crypto as fsc

        sig_ts_ms = int(time.time() * 1000)
        sig = paradex_sign_order(
            fsc,
            self._priv_int,
            self._account_int,
            self.chain_id_str,
            sig_ts_ms,
            m["symbol"],
            is_buy,
            "LIMIT",
            q_str,
            p_str,
        )
        payload: dict[str, Any] = {
            "market": m["symbol"],
            "side": "BUY" if is_buy else "SELL",
            "type": "LIMIT",
            "size": q_str,
            "price": p_str,
            "instruction": "IOC",
            "client_id": f"arb_{c.lower()}_{uuid.uuid4().hex[:12]}",
            "signature": sig,
            "signature_timestamp": sig_ts_ms,
            "recv_window": 5000,
        }
        if reduce_only:
            payload["flags"] = ["REDUCE_ONLY"]

        r = self._req("POST", "/orders", json_body=payload)
        if r.status_code not in (200, 201):
            err_txt = r.text[:160]
            if reduce_only and ("REDUCE_ONLY" in err_txt.upper() or "NO_POSITION" in err_txt.upper() or "ZERO" in err_txt.upper()):
                return {"ok": True, "filled_qty": 0.0, "avg_px": float(p_str), "err": "PX_ALREADY_FLAT"}
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"PX_HTTP_{r.status_code}:{err_txt}"}

        odata = r.json() or {}
        oid = str(odata.get("id") or "")
        # Poll exact fill status (interactive retail IOC includes 300ms speed bump -> wait up to ~2.0s)
        for wait_s in (0.35, 0.40, 0.55, 0.75):
            if wait_s > 0.0:
                time.sleep(wait_s)
                if oid:
                    rc = self._req("GET", f"/orders/{oid}")
                    if rc.status_code == 200:
                        odata = rc.json() or odata
            st = str(odata.get("status") or "").upper()
            orig_sz = _first_pos_float(odata.get("size"), q_str)
            raw_rem = odata.get("remaining_size")
            rem_sz = float(raw_rem) if raw_rem not in (None, "") else orig_sz
            filled_q = max(0.0, orig_sz - rem_sz)
            avg_p = _first_pos_float(odata.get("avg_fill_price"), odata.get("price"), p_str)
            if filled_q > 1e-12 and st in ("CLOSED", "FILLED", "CANCELED"):
                return {"ok": True, "filled_qty": filled_q, "avg_px": avg_p, "err": ""}
            if st in ("CLOSED", "CANCELED") and filled_q <= 1e-12:
                return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"PX_IOC_UNFILLED(status={st})"}

        # Final check after polling window
        orig_sz = _first_pos_float(odata.get("size"), q_str)
        raw_rem = odata.get("remaining_size")
        rem_sz = float(raw_rem) if raw_rem not in (None, "") else orig_sz
        filled_q = max(0.0, orig_sz - rem_sz)
        avg_p = _first_pos_float(odata.get("avg_fill_price"), odata.get("price"), p_str)
        if filled_q > 1e-12:
            return {"ok": True, "filled_qty": filled_q, "avg_px": avg_p, "err": ""}
        return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"PX_IOC_TIMEOUT(status={odata.get('status', '?')})"}


# ======================================================================
# 2) ASTER DEX V3 MAINNET CLIENT (Official EIP-712 AsterSignTransaction)
# ======================================================================
def aster_v3_sign_params(
    params_in: dict[str, Any],
    user_addr: str,
    signer_addr: str,
    private_key: str,
    nonce: int,
    chain_id: int = 1666,
) -> tuple[str, str, dict[str, Any]]:
    """Build Aster V3 signed query string & EIP-712 signature (`AsterSignTransaction`, chainId=1666)."""
    p: dict[str, Any] = dict(params_in)
    p["asterChain"] = "Mainnet"
    p["user"] = user_addr
    p["signer"] = signer_addr
    p["nonce"] = int(nonce)
    url_param = "&".join(f"{k}={v}" for k, v in p.items())
    typed_data = {
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Message": [{"name": "msg", "type": "string"}],
        },
        "primaryType": "Message",
        "domain": {
            "name": "AsterSignTransaction",
            "version": "1",
            "chainId": int(chain_id),
            "verifyingContract": "0x0000000000000000000000000000000000000000",
        },
        "message": {"msg": url_param},
    }
    signed = Account.sign_message(encode_typed_data(full_message=typed_data), private_key=private_key)
    raw_hex = signed.signature.hex()
    if raw_hex.startswith(("0x", "0X")):
        raw_hex = raw_hex[2:]
    sig = "0x" + raw_hex.zfill(130)
    return url_param, sig, p


class AsterArbClient:
    """Live Aster DEX Futures V3 REST client for 250ms arbitrage execution."""

    BASE_URL = "https://fapi.asterdex.com"

    def __init__(self, user_address: str, signer_address: str, private_key: str) -> None:
        self.user_address = user_address.strip()
        self.private_key = private_key.strip()
        self.signer_address = (
            signer_address.strip()
            if signer_address.strip()
            else (Account.from_key(self.private_key).address if self.private_key else "")
        )
        self.markets: dict[str, dict[str, Any]] = {}
        self._nonce_lock = threading.Lock()
        self._last_nonce = 0
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "CryptoBotAsterV3/1.0",
            }
        )

    @property
    def configured(self) -> bool:
        return bool(self.user_address and self.signer_address and self.private_key)

    def _next_nonce(self) -> int:
        with self._nonce_lock:
            n = math.trunc(time.time() * 1_000_000)
            if n <= self._last_nonce:
                n = self._last_nonce + 1
            self._last_nonce = n
            return n

    def _req(self, method: str, endpoint: str, params_in: dict[str, Any] | None = None) -> requests.Response:
        nonce = self._next_nonce()
        url_param, sig, p = aster_v3_sign_params(
            params_in or {}, self.user_address, self.signer_address, self.private_key, nonce
        )
        url = f"{self.BASE_URL}{endpoint}?{url_param}&signature={sig}"
        m = method.upper()
        if m == "GET":
            return self._session.get(url, timeout=10)
        if m == "POST":
            return self._session.post(url, data=p, timeout=10)
        if m == "DELETE":
            return self._session.delete(url, data=p, timeout=10)
        raise ValueError(f"Unsupported method: {method}")

    def initialize_sync(self, coins: tuple[str, ...], max_leverage: float, live: bool) -> None:
        if not self.configured:
            return
        exinfo = self._session.get(f"{self.BASE_URL}/fapi/v1/exchangeInfo", timeout=10).json()
        want = {f"{c.upper()}USDT": c.upper() for c in coins}
        for s in (exinfo.get("symbols") or []):
            sym = str(s.get("symbol") or "")
            if sym not in want:
                continue
            coin = want[sym]
            flt = {f.get("filterType"): f for f in (s.get("filters") or [])}
            lot = flt.get("LOT_SIZE") or {}
            pf = flt.get("PRICE_FILTER") or {}
            mn = flt.get("MIN_NOTIONAL") or {}
            self.markets[coin] = {
                "symbol": sym,
                "step": float(lot.get("stepSize") or 0.01),
                "min_qty": float(lot.get("minQty") or lot.get("stepSize") or 0.01),
                "tick": float(pf.get("tickSize") or 0.01),
                "min_notional": max(10.5, float(mn.get("notional") or 5.0) * 1.05),
                "maxLeverage": 20,
            }

        # Fetch exact per-coin max leverage brackets
        try:
            rb = self._req("GET", "/fapi/v3/leverageBrackets")
            if rb.status_code == 200 and isinstance(rb.json(), list):
                for item in rb.json():
                    sym = str(item.get("symbol") or "")
                    if sym in want:
                        coin = want[sym]
                        brackets = item.get("brackets") or []
                        if brackets:
                            ex_max = int(float(brackets[0].get("initialLeverage") or 20))
                            if coin in self.markets:
                                self.markets[coin]["maxLeverage"] = max(1, ex_max)
        except Exception as exc:
            logger.warning("Aster leverageBrackets fetch err: %s", exc)

        # Unlock every ARB coin to min(cfg.max_leverage, exchange_max_lev) when live
        if live and self.markets:
            for coin, m in self.markets.items():
                tgt_lv = max(1, min(int(max_leverage), int(m["maxLeverage"])))
                try:
                    rl = self._req("POST", "/fapi/v3/leverage", {"symbol": m["symbol"], "leverage": tgt_lv})
                    if rl.status_code != 200:
                        logger.warning("Aster set leverage(%s, %sx) HTTP %d: %s", m["symbol"], tgt_lv, rl.status_code, rl.text[:120])
                except Exception as exc:
                    logger.warning("Aster set leverage(%s) err: %s", m["symbol"], exc)

    def fetch_balance_usd_sync(self) -> float:
        if not self.configured:
            return 0.0
        r = self._req("GET", "/fapi/v3/account")
        if r.status_code != 200:
            raise RuntimeError(f"Aster /fapi/v3/account HTTP {r.status_code}: {r.text[:140]}")
        d = r.json() or {}
        # Multi-assets cross margin holds USDC/USDT/USDF/USD1 inside `assets[]`; sum stablecoin marginBalances!
        stable_assets = {"USDC", "USDT", "USDF", "USD1"}
        asset_sum = 0.0
        for a in (d.get("assets") or []):
            if str(a.get("asset") or "").upper() in stable_assets:
                asset_sum += float(a.get("marginBalance") or a.get("walletBalance") or 0.0)
        if asset_sum > 0.0:
            return round(asset_sum, 4)
        tot_mb = float(d.get("totalMarginBalance") or 0.0)
        if tot_mb > 0.0:
            return round(tot_mb, 4)
        return round(float(d.get("availableBalance") or 0.0), 4)

    def fetch_open_positions_sync(self) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        r = self._req("GET", "/fapi/v3/positionRisk")
        if r.status_code != 200:
            raise RuntimeError(f"Aster /fapi/v3/positionRisk HTTP {r.status_code}: {r.text[:140]}")
        out: list[dict[str, Any]] = []
        for p in (r.json() or []):
            amt = float(p.get("positionAmt") or 0.0)
            if abs(amt) <= 1e-12:
                continue
            sym = str(p.get("symbol") or "")
            coin = sym.replace("USDT", "").upper()
            mpx = float(p.get("markPrice") or p.get("entryPrice") or 0.0)
            out.append({"coin": coin, "side": 1 if amt > 0 else -1, "size": abs(amt), "mark_price": mpx})
        return out

    def cancel_all_open_orders_sync(self, coins: tuple[str, ...]) -> int:
        if not self.configured:
            return 0
        cnt = 0
        r = self._req("GET", "/fapi/v3/openOrders")
        if r.status_code != 200:
            return 0
        open_syms = {str(o.get("symbol") or "") for o in (r.json() or []) if o.get("symbol")}
        for sym in open_syms:
            rc = self._req("DELETE", "/fapi/v3/allOpenOrders", {"symbol": sym})
            if rc.status_code == 200:
                cnt += 1
        return cnt

    def place_ioc_order_sync(
        self,
        coin: str,
        side: int,  # +1 BUY, -1 SELL
        qty: float,
        lim_px: float,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        c = coin.upper()
        m = self.markets.get(c)
        if not m:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"ASTER_NO_MKT:{c}"}
        is_buy = side == 1
        q_str = _quantize_str(qty, m["step"], round_up=False)
        p_str = _quantize_str(lim_px, m["tick"], round_up=is_buy)
        if float(q_str) <= 0.0 or float(p_str) <= 0.0:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": "ASTER_ZERO_LOT"}

        coid = f"arb_{c.lower()}_{uuid.uuid4().hex[:10]}"
        params: dict[str, Any] = {
            "symbol": m["symbol"],
            "side": "BUY" if is_buy else "SELL",
            "type": "LIMIT",
            "timeInForce": "IOC",
            "quantity": q_str,
            "price": p_str,
            "newClientOrderId": coid,
        }
        if reduce_only:
            params["reduceOnly"] = "true"

        r = self._req("POST", "/fapi/v3/order", params)
        if r.status_code != 200:
            txt = r.text[:160]
            if reduce_only and ("-2022" in txt or "ReduceOnly" in txt):
                return {"ok": True, "filled_qty": 0.0, "avg_px": float(p_str), "err": "ASTER_ALREADY_FLAT"}
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"ASTER_HTTP_{r.status_code}:{txt}"}

        odata = r.json() or {}
        oid = odata.get("orderId")
        for wait_s in (0.0, 0.25, 0.45):
            if wait_s > 0.0 and oid is not None:
                time.sleep(wait_s)
                rc = self._req("GET", "/fapi/v3/order", {"symbol": m["symbol"], "orderId": oid})
                if rc.status_code == 200:
                    odata = rc.json() or odata
            st = str(odata.get("status") or "").upper()
            fq = float(odata.get("executedQty") or 0.0)
            apx = float(odata.get("avgPrice") or 0.0)
            if apx <= 0.0:
                cum_q = float(odata.get("cumQuote") or 0.0)
                apx = (cum_q / fq) if (fq > 1e-12 and cum_q > 0.0) else float(p_str)
            if fq > 1e-12 and st in ("FILLED", "EXPIRED", "CANCELED", "PARTIALLY_FILLED"):
                return {"ok": True, "filled_qty": fq, "avg_px": apx, "err": ""}
            if st in ("EXPIRED", "CANCELED", "REJECTED") and fq <= 1e-12:
                return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"ASTER_IOC_UNFILLED(status={st})"}

        fq = float(odata.get("executedQty") or 0.0)
        cum_q = float(odata.get("cumQuote") or 0.0)
        apx = _first_pos_float(odata.get("avgPrice"), (cum_q / fq) if (fq > 1e-12 and cum_q > 0.0) else 0.0, p_str)
        if fq > 1e-12:
            return {"ok": True, "filled_qty": fq, "avg_px": apx, "err": ""}
        return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"ASTER_IOC_TIMEOUT(status={odata.get('status', '?')})"}


# ======================================================================
# 3) DYDX V4 MAINNET CLIENT (Pure-Python Cosmos Protobuf + secp256k1)
# ======================================================================
_SECP256K1_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
_BECH32_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _pb_varint(val: int) -> bytes:
    if val < 0:
        val &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_tag(field_no: int, wire_type: int) -> bytes:
    return _pb_varint((field_no << 3) | wire_type)


def _pb_uint(field_no: int, val: int) -> bytes:
    if val == 0:
        return b""
    return _pb_tag(field_no, 0) + _pb_varint(val)


def _pb_fixed32(field_no: int, val: int) -> bytes:
    if val == 0:
        return b""
    return _pb_tag(field_no, 5) + struct.pack("<I", val & 0xFFFFFFFF)


def _pb_bytes(field_no: int, data: bytes) -> bytes:
    if not data:
        return b""
    return _pb_tag(field_no, 2) + _pb_varint(len(data)) + data


def _pb_str(field_no: int, text: str) -> bytes:
    return _pb_bytes(field_no, text.encode("utf-8")) if text else b""


def _pb_any(type_url: str, value: bytes) -> bytes:
    return _pb_str(1, type_url) + _pb_bytes(2, value)


def _derive_dydx_pubkey_and_addr(private_key_hex: str) -> tuple[bytes, str]:
    """Return `(33-byte compressed secp256k1 pubkey, bech32 dydx1... address)`."""
    from eth_keys import keys

    pk_bytes = bytes.fromhex(private_key_hex.strip().removeprefix("0x"))
    pub_unc = keys.PrivateKey(pk_bytes).public_key.to_bytes()
    pub_comp = bytes([2 + (pub_unc[63] & 1)]) + pub_unc[:32]
    ripe = hashlib.new("ripemd160", hashlib.sha256(pub_comp).digest()).digest()

    def _polymod(values: list[int]) -> int:
        gen = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
        chk = 1
        for v in values:
            b = chk >> 25
            chk = ((chk & 0x1FFFFFF) << 5) ^ v
            for i in range(5):
                if (b >> i) & 1:
                    chk ^= gen[i]
        return chk

    def _hrp_exp(hrp: str) -> list[int]:
        return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]

    acc, bits, data5 = 0, 0, []
    for byte in ripe:
        acc = (acc << 8) | byte
        bits += 8
        while bits >= 5:
            bits -= 5
            data5.append((acc >> bits) & 31)
    if bits:
        data5.append((acc << (5 - bits)) & 31)
    pm = _polymod(_hrp_exp("dydx") + data5 + [0, 0, 0, 0, 0, 0]) ^ 1
    cs = [(pm >> (5 * (5 - i))) & 31 for i in range(6)]
    addr = "dydx1" + "".join(_BECH32_CHARSET[d] for d in data5 + cs)
    return pub_comp, addr


def dydx_build_signed_ioc_tx(
    *,
    owner_address: str,
    private_key_hex: str,
    clob_pair_id: int,
    is_buy: bool,
    quantums: int,
    subticks: int,
    good_til_block: int,
    client_id: int,
    account_number: int,
    reduce_only: bool = False,
    subaccount_number: int = 0,
    authenticator_id: int | None = None,
    chain_id: str = "dydx-mainnet-1",
) -> bytes:
    """Build & sign a Cosmos `TxRaw` for a dYdX v4 short-term IOC `MsgPlaceOrder` (zero gas, seq=0)."""
    from eth_keys import keys

    pk_bytes = bytes.fromhex(private_key_hex.strip().removeprefix("0x"))
    pk_obj = keys.PrivateKey(pk_bytes)
    pub_comp, _ = _derive_dydx_pubkey_and_addr(private_key_hex)

    # 1) SubaccountId -> OrderId -> Order -> MsgPlaceOrder
    sub_pb = _pb_str(1, owner_address) + _pb_uint(2, subaccount_number)
    oid_pb = (
        _pb_bytes(1, sub_pb)
        + _pb_fixed32(2, client_id)
        + _pb_uint(3, 0)  # order_flags=0 (SHORT_TERM)
        + _pb_uint(4, clob_pair_id)
    )
    order_pb = (
        _pb_bytes(1, oid_pb)
        + _pb_uint(2, 1 if is_buy else 2)  # 1=SIDE_BUY, 2=SIDE_SELL
        + _pb_uint(3, quantums)
        + _pb_uint(4, subticks)
        + _pb_uint(5, good_til_block)
        + _pb_uint(7, 1)  # 1=TIME_IN_FORCE_IOC
        + (_pb_uint(8, 1) if reduce_only else b"")
    )
    msg_place_pb = _pb_bytes(1, order_pb)
    msg_any = _pb_any("/dydxprotocol.clob.MsgPlaceOrder", msg_place_pb)

    body_pb = _pb_bytes(1, msg_any)
    if authenticator_id is not None and authenticator_id >= 0:
        # dydxprotocol.accountplus.TxExtension { repeated uint64 selected_authenticators = 1; }
        tx_ext_pb = _pb_bytes(1, _pb_varint(int(authenticator_id)))
        ext_any = _pb_any("/dydxprotocol.accountplus.TxExtension", tx_ext_pb)
        # Cosmos TxBody.non_critical_extension_options = field 2047
        body_pb += _pb_bytes(2047, ext_any)

    # 2) AuthInfo (SignerInfo: secp256k1 pubkey + SIGN_MODE_DIRECT=1 + seq=0; Fee: empty/gas=0)
    pub_any = _pb_any("/cosmos.crypto.secp256k1.PubKey", _pb_bytes(1, pub_comp))
    mode_info_pb = _pb_bytes(1, _pb_uint(1, 1))  # Single { mode = SIGN_MODE_DIRECT (1) }
    signer_info_pb = _pb_bytes(1, pub_any) + _pb_bytes(2, mode_info_pb)
    auth_info_pb = _pb_bytes(1, signer_info_pb) + _pb_bytes(2, b"")

    # 3) SignDoc -> SHA-256 -> canonical low-S secp256k1 ECDSA (64 bytes r||s)
    sign_doc_pb = (
        _pb_bytes(1, body_pb)
        + _pb_bytes(2, auth_info_pb)
        + _pb_str(3, chain_id)
        + _pb_uint(4, account_number)
    )
    digest = hashlib.sha256(sign_doc_pb).digest()
    sig_obj = pk_obj.sign_msg_hash(digest)
    r_val, s_val = int(sig_obj.r), int(sig_obj.s)
    if s_val > (_SECP256K1_N // 2):
        s_val = _SECP256K1_N - s_val
    sig64 = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")

    # 4) TxRaw
    return _pb_bytes(1, body_pb) + _pb_bytes(2, auth_info_pb) + _pb_bytes(3, sig64)


class DydxArbClient:
    """Live dYdX v4 Mainnet client (pure-Python Cosmos protobuf short-term IOC + Indexer fill verify)."""

    INDEXER_URL = "https://indexer.dydx.trade/v4"
    RPC_URLS = (
        "https://dydx-rpc.publicnode.com",
        "https://dydx-dao-rpc.polkachu.com",
    )
    LCD_URLS = (
        "https://dydx-rest.publicnode.com",
        "https://dydx-dao-api.polkachu.com",
    )

    def __init__(
        self,
        dydx_address: str,
        private_key_hex: str = "",
        authenticator_id: int | None = None,
    ) -> None:
        self.dydx_address = dydx_address.strip()
        self.private_key_hex = private_key_hex.strip()
        self.authenticator_id: int | None = authenticator_id
        self.account_number: int = -1
        self.key_matches_owner: bool = False
        self.derived_address: str = ""
        self.derived_pubkey: bytes = b""
        self.markets: dict[str, dict[str, Any]] = {}
        self.chain_id: str = "dydx-mainnet-1"
        self._cid_lock = threading.Lock()
        self._cid_seq = (int(time.time()) % 500_000_000) + 100_000
        self._session = requests.Session()
        if self.private_key_hex:
            try:
                self.derived_pubkey, self.derived_address = _derive_dydx_pubkey_and_addr(self.private_key_hex)
                self.key_matches_owner = bool(self.dydx_address and self.derived_address == self.dydx_address)
            except Exception as exc:
                logger.warning("dYdX private key parse err: %s", exc)

    @property
    def configured(self) -> bool:
        return bool(self.dydx_address)

    @property
    def can_trade(self) -> bool:
        """True only when private key is configured, account exists on-chain, AND key/authenticator is authorized."""
        if not (self.dydx_address and self.private_key_hex and self.account_number >= 0):
            return False
        return self.key_matches_owner or (self.authenticator_id is not None and self.authenticator_id >= 0)

    def _fetch_account_number_sync(self) -> int:
        for lcd in self.LCD_URLS:
            try:
                r = self._session.get(f"{lcd}/cosmos/auth/v1beta1/accounts/{self.dydx_address}", timeout=6)
                if r.status_code == 200:
                    acc = (r.json() or {}).get("account") or {}
                    num = acc.get("account_number")
                    if num is not None:
                        return int(num)
            except Exception:
                continue
        return -1

    def _discover_authenticator_id_sync(self) -> int | None:
        """Query ABCI GetAuthenticators to locate matching API Trading Key authenticator ID if registered."""
        if not self.derived_pubkey:
            return None
        ab = self.dydx_address.encode("ascii")
        req_pb = _pb_bytes(1, ab)
        for rpc in self.RPC_URLS:
            try:
                r = self._session.get(
                    f"{rpc}/abci_query",
                    params={
                        "path": '"/dydxprotocol.accountplus.Query/GetAuthenticators"',
                        "data": "0x" + req_pb.hex(),
                    },
                    timeout=6,
                )
                resp = ((r.json() or {}).get("result") or {}).get("response") or {}
                raw_b64 = resp.get("value") or ""
                if not raw_b64:
                    return None
                raw = base64.b64decode(raw_b64)
                # Scan returned protobuf bytes for our 33-byte compressed pubkey (or base64 encoding inside config)
                if self.derived_pubkey in raw or base64.b64encode(self.derived_pubkey) in raw:
                    # Parse repeated field 1 (AccountAuthenticator { uint64 id=1; string type=2; bytes config=3; })
                    idx = 0
                    while idx < len(raw):
                        tag = raw[idx]
                        idx += 1
                        if tag == 0x0A:
                            # read varint length
                            ln, shift = 0, 0
                            while idx < len(raw):
                                b = raw[idx]
                                idx += 1
                                ln |= (b & 0x7F) << shift
                                if not (b & 0x80):
                                    break
                                shift += 7
                            elem = raw[idx : idx + ln]
                            idx += ln
                            if self.derived_pubkey in elem or base64.b64encode(self.derived_pubkey) in elem:
                                # field 1 inside AccountAuthenticator is uint64 id (tag 0x08)
                                if elem and elem[0] == 0x08:
                                    aid, sh = 0, 0
                                    for b in elem[1:]:
                                        aid |= (b & 0x7F) << sh
                                        if not (b & 0x80):
                                            break
                                        sh += 7
                                    return aid
                        else:
                            break
                return None
            except Exception:
                continue
        return None

    def initialize_sync(self, coins: tuple[str, ...], max_leverage: float, live: bool) -> None:
        if not self.configured:
            return
        try:
            mkts = (self._session.get(f"{self.INDEXER_URL}/perpetualMarkets", timeout=10).json() or {}).get("markets") or {}
            for c in coins:
                cu = c.upper()
                m = mkts.get(f"{cu}-USD")
                if not m:
                    continue
                imf = float(m.get("initialMarginFraction") or 0.10)
                ex_max = max(1, int(round(1.0 / imf))) if imf > 0 else 10
                self.markets[cu] = {
                    "symbol": f"{cu}-USD",
                    "clob_pair_id": int(m["clobPairId"]),
                    "step": float(m["stepSize"]),
                    "tick": float(m["tickSize"]),
                    "step_base_quantums": int(m["stepBaseQuantums"]),
                    "subticks_per_tick": int(m["subticksPerTick"]),
                    "min_notional": 10.5,
                    "maxLeverage": ex_max,
                }
        except Exception as exc:
            logger.warning("dYdX markets init err: %s", exc)

        self.refresh_account_auth_sync()

    def refresh_account_auth_sync(self) -> None:
        """Refresh on-chain account_number and authenticator_id (supports auto-activation once funded!)."""
        if not self.configured:
            return
        if self.account_number < 0:
            self.account_number = self._fetch_account_number_sync()
        if not self.key_matches_owner and self.authenticator_id is None and self.account_number >= 0:
            env_aid = os.environ.get("DYDX_AUTHENTICATOR_ID", "").strip()
            if env_aid.isdigit():
                self.authenticator_id = int(env_aid)
            else:
                self.authenticator_id = self._discover_authenticator_id_sync()

    def _latest_block_height_sync(self) -> int:
        for rpc in self.RPC_URLS:
            try:
                r = self._session.get(f"{rpc}/status", timeout=5)
                if r.status_code == 200:
                    h = int((((r.json() or {}).get("result") or {}).get("sync_info") or {}).get("latest_block_height") or 0)
                    if h > 0:
                        return h
            except Exception:
                continue
        raise RuntimeError("DYDX_RPC_UNREACHABLE")

    def fetch_balance_usd_sync(self) -> float:
        if not self.configured:
            return 0.0
        r = self._session.get(f"{self.INDEXER_URL}/addresses/{self.dydx_address}", timeout=8)
        if r.status_code == 404:
            return 0.0
        if r.status_code != 200:
            raise RuntimeError(f"dYdX indexer HTTP {r.status_code}")
        subs = (r.json() or {}).get("subaccounts") or []
        return round(sum(float(s.get("equity") or 0.0) for s in subs), 4)

    def fetch_open_positions_sync(self) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        r = self._session.get(f"{self.INDEXER_URL}/addresses/{self.dydx_address}/subaccountNumber/0", timeout=8)
        if r.status_code == 404:
            return []
        if r.status_code != 200:
            raise RuntimeError(f"dYdX subaccount HTTP {r.status_code}")
        pos_map = ((r.json() or {}).get("subaccount") or {}).get("openPerpetualPositions") or {}
        out: list[dict[str, Any]] = []
        for mkt, p in pos_map.items():
            if str(p.get("status") or "").upper() != "OPEN":
                continue
            sz_signed = float(p.get("size") or 0.0)
            if abs(sz_signed) <= 1e-12:
                continue
            coin = str(mkt).replace("-USD", "").upper()
            side = 1 if sz_signed > 0 else -1
            mpx = float(p.get("entryPrice") or 0.0)
            out.append({"coin": coin, "side": side, "size": abs(sz_signed), "mark_price": mpx})
        return out

    def place_ioc_order_sync(
        self,
        coin: str,
        side: int,  # +1 BUY, -1 SELL
        qty: float,
        lim_px: float,
        reduce_only: bool = False,
    ) -> dict[str, Any]:
        c = coin.upper()
        if not self.can_trade:
            self.refresh_account_auth_sync()
        if not self.can_trade:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": "DYDX_UNAUTH_OR_UNFUNDED"}
        m = self.markets.get(c)
        if not m:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"DYDX_NO_MKT:{c}"}

        is_buy = side == 1
        step_d = Decimal(str(m["step"]))
        tick_d = Decimal(str(m["tick"]))
        n_steps = int((Decimal(str(qty)) / step_d).to_integral_value(rounding=ROUND_DOWN))
        n_ticks = int((Decimal(str(lim_px)) / tick_d).to_integral_value(rounding=(ROUND_UP if is_buy else ROUND_DOWN)))
        if n_steps <= 0 or n_ticks <= 0:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": "DYDX_ZERO_LOT"}

        quantums = n_steps * int(m["step_base_quantums"])
        subticks = n_ticks * int(m["subticks_per_tick"])
        qty_exec = float(Decimal(n_steps) * step_d)
        px_exec = float(Decimal(n_ticks) * tick_d)

        # Snapshot pre-order signed position for exact fill verification (fail-closed!)
        pre_signed = 0.0
        try:
            for p in self.fetch_open_positions_sync():
                if p["coin"] == c:
                    pre_signed = float(p["side"]) * float(p["size"])
                    break
        except Exception as exc_pre:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"DYDX_PREPOS_ERR:{exc_pre}"}
        if reduce_only and (abs(pre_signed) <= 1e-12 or side * pre_signed >= 0.0):
            return {"ok": True, "filled_qty": 0.0, "avg_px": px_exec, "err": "DYDX_ALREADY_FLAT"}

        height = self._latest_block_height_sync()
        with self._cid_lock:
            self._cid_seq += 1
            cid = self._cid_seq

        order_start_iso = (datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat()
        tx_raw = dydx_build_signed_ioc_tx(
            owner_address=self.dydx_address,
            private_key_hex=self.private_key_hex,
            clob_pair_id=int(m["clob_pair_id"]),
            is_buy=is_buy,
            quantums=quantums,
            subticks=subticks,
            good_til_block=height + 6,
            client_id=cid,
            account_number=self.account_number,
            reduce_only=reduce_only,
            authenticator_id=None if self.key_matches_owner else self.authenticator_id,
            chain_id=self.chain_id,
        )
        tx_b64 = base64.b64encode(tx_raw).decode("ascii")

        broadcast_ok = False
        last_err = ""
        for rpc in self.RPC_URLS:
            try:
                rb = self._session.post(
                    rpc,
                    json={"jsonrpc": "2.0", "id": 1, "method": "broadcast_tx_sync", "params": {"tx": tx_b64}},
                    timeout=8,
                )
                j = rb.json() or {}
                if not isinstance(j, dict) or "error" in j or not isinstance(j.get("result"), dict):
                    last_err = f"rpc_err:{str(j.get('error') or j)[:120]}"
                    continue
                res = j["result"]
                if "code" not in res:
                    last_err = f"rpc_no_code:{str(res)[:120]}"
                    continue
                code = int(res.get("code"))
                if code == 0:
                    broadcast_ok = True
                    break
                last_err = f"code={code}:{str(res.get('log') or '')[:120]}"
                break
            except Exception as exc:
                last_err = str(exc)
                continue
        if not broadcast_ok:
            return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": f"DYDX_TX_ERR:{last_err}"}

        # Verify actual fill delta on dYdX Indexer (blocks are ~0.5-1.0s)
        want_side = "BUY" if is_buy else "SELL"
        for wait_s in (0.6, 0.8, 1.0, 1.2):
            time.sleep(wait_s)
            try:
                post_signed = 0.0
                for p in self.fetch_open_positions_sync():
                    if p["coin"] == c:
                        post_signed = float(p["side"]) * float(p["size"])
                        break
                delta_dir = (post_signed - pre_signed) * float(side)
                if delta_dir > 1e-8:
                    actual_q = min(qty_exec, delta_dir)
                    avg_p = px_exec
                    try:
                        rf = self._session.get(
                            f"{self.INDEXER_URL}/fills",
                            params={"address": self.dydx_address, "subaccountNumber": 0, "market": m["symbol"], "limit": 10},
                            timeout=6,
                        )
                        fills = (rf.json() or {}).get("fills") or []
                        rem_q = actual_q
                        tot_usd = 0.0
                        tot_q = 0.0
                        for fl in fills:
                            if str(fl.get("side") or "").upper() != want_side:
                                continue
                            ct = str(fl.get("createdAt") or "")
                            if ct and ct < order_start_iso:
                                continue
                            fpx = _first_pos_float(fl.get("price"))
                            fsz = _first_pos_float(fl.get("size"))
                            if fpx > 0.0 and fsz > 0.0:
                                take = min(rem_q, fsz)
                                tot_usd += take * fpx
                                tot_q += take
                                rem_q -= take
                                if rem_q <= 1e-9:
                                    break
                        if tot_q > 0.0:
                            avg_p = tot_usd / tot_q
                    except Exception:
                        pass
                    return {"ok": True, "filled_qty": actual_q, "avg_px": avg_p, "err": ""}
            except Exception:
                continue
        return {"ok": False, "filled_qty": 0.0, "avg_px": 0.0, "err": "DYDX_IOC_UNFILLED"}


# Backward-compatible alias
DydxReadOnlyMonitor = DydxArbClient
