"""Process-Isolated Local Signer Service & Zero-Key Intent Client (`intent/v1`).

Implements the core security boundary inspired by `@project_bbb`'s restricted custody model
adapted for Perp DEX execution:
  - The AI / strategy requester process (`IsolatedSignerClient`) holds ZERO trading private keys.
  - Only the separate signer process (`IsolatedSignerHTTPServer`, bound strictly to `127.0.0.1`)
    holds signing credentials and enforces hard policy invariants BEFORE signing:
      1. Fixed typed action enum (`OPEN_LONG`, `OPEN_SHORT`, `CLOSE_REDUCE_ONLY`, `CANCEL_ORDER`,
         `SET_SL_TP`) — NO withdrawal, NO arbitrary transfer, NO arbitrary raw-tx signing API.
      2. Strict symbol allowlist, per-order notional cap, daily cumulative notional cap,
         max slippage bps cap, unknown-property rejection, and short TTL expiry (`<= 120s`).
      3. Emergency Kill Switch awareness (`data/emergency_stop.json` blocks opens while still
         permitting `CLOSE_REDUCE_ONLY` and `CANCEL_ORDER`).
      4. Atomic `(requester_id, request_id)` idempotency + `execution_id` binding:
         identical body hash replays cleanly (`200`), conflicting body hash rejects (`409`).
      5. HMAC-SHA256 request authentication with 30-second timestamp replay window.

Default backend is `DryRunOrderSigner` (never sends live Mainnet transactions).
Live exchange cutover requires separate OS-user ACL isolation and explicit human approval.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol

JST = timezone(timedelta(hours=9))

INTENT_SCHEMA_VERSION = "intent/v1"
MAX_INTENT_BODY_BYTES = 16 * 1024
MAX_INTENT_TTL_SEC = 120
HMAC_CLOCK_SKEW_SEC = 30

ALLOWED_INTENT_ACTIONS: frozenset[str] = frozenset({
    "OPEN_LONG",
    "OPEN_SHORT",
    "CLOSE_REDUCE_ONLY",
    "CANCEL_ORDER",
    "SET_SL_TP",
})

DEFAULT_ALLOWED_SYMBOLS: frozenset[str] = frozenset({
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "BNBUSDT",
    "ADAUSDT", "AVAXUSDT", "LINKUSDT", "LTCUSDT", "NEARUSDT", "SUIUSDT", "UNIUSDT",
})

ALLOWED_INTENT_FIELDS: frozenset[str] = frozenset({
    "schema_version",
    "request_id",
    "requester_id",
    "sleeve",
    "venue",
    "action",
    "symbol",
    "notional_usd",
    "qty",
    "limit_price",
    "max_slippage_bps",
    "reduce_only",
    "client_order_id",
    "created_at_epoch",
    "expires_at_epoch",
})


class PolicyViolationError(ValueError):
    """Raised when an OrderIntent violates hard signer-side policy invariants."""

    def __init__(self, reason_code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.reason_code = reason_code
        self.status_code = status_code


def _reject_non_finite_json(constant: str) -> Any:
    raise PolicyViolationError("NON_FINITE_JSON_CONSTANT", f"Non-finite JSON constant '{constant}' is forbidden.")


def _parse_finite_float(raw_val: Any, field_name: str) -> float:
    if isinstance(raw_val, bool):
        raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' must be a finite number, not bool.")
    try:
        val = float(raw_val)
    except (TypeError, ValueError) as exc:
        raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' parse error: {exc}") from exc
    if not math.isfinite(val):
        raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' must be finite (got {raw_val}).")
    return val


def _parse_strict_int(raw_val: Any, field_name: str) -> int:
    if isinstance(raw_val, bool):
        raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' must be an integer, not bool.")
    if isinstance(raw_val, float):
        if not math.isfinite(raw_val) or not raw_val.is_integer():
            raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' must be an exact integer.")
        return int(raw_val)
    try:
        return int(raw_val)
    except (TypeError, ValueError) as exc:
        raise PolicyViolationError("INVALID_NUMERIC", f"Field '{field_name}' int parse error: {exc}") from exc


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def build_canonical_intent_hash(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hash over canonicalized intent JSON."""
    raw = f"crypto-bot:{INTENT_SCHEMA_VERSION}\n{_canonical_json(payload)}".encode("utf-8")
    return "0x" + hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class IntentPolicyConfig:
    allowed_venues: frozenset[str] = frozenset({"lighter"})
    allowed_symbols: frozenset[str] = DEFAULT_ALLOWED_SYMBOLS
    allowed_sleeves: frozenset[str] = frozenset({
        "sleeve_neutral", "sleeve_swing", "sleeve_intraday", "sleeve_maker", "sleeve_arb",
    })
    max_notional_per_call_usd: float = 500.0
    max_daily_notional_usd: float = 4000.0
    max_slippage_bps: float = 35.0
    max_ttl_sec: int = MAX_INTENT_TTL_SEC
    emergency_stop_path: Path | None = None


@dataclass(frozen=True)
class OrderIntent:
    schema_version: str
    request_id: str
    requester_id: str
    sleeve: str
    venue: str
    action: str
    symbol: str
    notional_usd: float
    qty: float
    limit_price: float | None
    max_slippage_bps: float
    reduce_only: bool
    client_order_id: str
    created_at_epoch: int
    expires_at_epoch: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "request_id": self.request_id,
            "requester_id": self.requester_id,
            "sleeve": self.sleeve,
            "venue": self.venue,
            "action": self.action,
            "symbol": self.symbol,
            "notional_usd": self.notional_usd,
            "qty": self.qty,
            "limit_price": self.limit_price,
            "max_slippage_bps": self.max_slippage_bps,
            "reduce_only": self.reduce_only,
            "client_order_id": self.client_order_id,
            "created_at_epoch": self.created_at_epoch,
            "expires_at_epoch": self.expires_at_epoch,
        }

    @classmethod
    def from_raw_dict(cls, raw: dict[str, Any]) -> "OrderIntent":
        if not isinstance(raw, dict):
            raise PolicyViolationError("INVALID_PAYLOAD", "Intent body must be a JSON object.")
        unknown = set(raw.keys()) - ALLOWED_INTENT_FIELDS
        if unknown:
            raise PolicyViolationError(
                "UNKNOWN_FIELDS",
                f"Rejected unknown intent properties: {sorted(unknown)}",
            )
        sv = str(raw.get("schema_version") or "").strip()
        if sv != INTENT_SCHEMA_VERSION:
            raise PolicyViolationError("INVALID_SCHEMA", f"Expected schema_version={INTENT_SCHEMA_VERSION}.")
        req_id = str(raw.get("request_id") or "").strip()
        req_by = str(raw.get("requester_id") or "").strip()
        if not req_id or len(req_id) > 128 or not req_by or len(req_by) > 64:
            raise PolicyViolationError("INVALID_IDENTITY", "request_id and requester_id are required.")

        action = str(raw.get("action") or "").strip().upper()
        if action not in ALLOWED_INTENT_ACTIONS:
            raise PolicyViolationError(
                "FORBIDDEN_ACTION",
                f"Action '{action}' is not in fixed allowed enum {sorted(ALLOWED_INTENT_ACTIONS)}.",
                status_code=403,
            )

        sleeve = str(raw.get("sleeve") or "").strip()
        venue = str(raw.get("venue") or "").strip().lower()
        symbol = str(raw.get("symbol") or "").strip().upper()
        coid = str(raw.get("client_order_id") or "").strip()
        if not coid or len(coid) > 64:
            raise PolicyViolationError("INVALID_CLIENT_ORDER_ID", "client_order_id must be 1..64 chars.")

        notional_usd = _parse_finite_float(raw.get("notional_usd", 0.0), "notional_usd")
        qty = _parse_finite_float(raw.get("qty", 0.0), "qty")
        max_slip = _parse_finite_float(raw.get("max_slippage_bps", 0.0), "max_slippage_bps")
        lim_raw = raw.get("limit_price")
        limit_price = None if lim_raw is None else _parse_finite_float(lim_raw, "limit_price")
        created_at = _parse_strict_int(raw.get("created_at_epoch", 0), "created_at_epoch")
        expires_at = _parse_strict_int(raw.get("expires_at_epoch", 0), "expires_at_epoch")
        raw_ro = raw.get("reduce_only", False)
        if not isinstance(raw_ro, bool):
            raise PolicyViolationError("INVALID_BOOLEAN", "Field 'reduce_only' must be a boolean.")
        reduce_only = raw_ro
        return cls(
            schema_version=sv,
            request_id=req_id,
            requester_id=req_by,
            sleeve=sleeve,
            venue=venue,
            action=action,
            symbol=symbol,
            notional_usd=notional_usd,
            qty=qty,
            limit_price=limit_price,
            max_slippage_bps=max_slip,
            reduce_only=reduce_only,
            client_order_id=coid,
            created_at_epoch=created_at,
            expires_at_epoch=expires_at,
        )


class OrderSignerBackend(Protocol):
    """Signing backend interface held strictly inside the isolated signer process."""

    def sign_and_submit(self, intent: OrderIntent, execution_id: str) -> dict[str, Any]:
        ...


class DryRunOrderSigner:
    """Default zero-risk dry-run backend (computes deterministic synthetic receipt, never broadcasts)."""

    def sign_and_submit(self, intent: OrderIntent, execution_id: str) -> dict[str, Any]:
        intent_hash = build_canonical_intent_hash(intent.to_dict())
        return {
            "mode": "DRY_RUN",
            "execution_id": execution_id,
            "intent_hash": intent_hash,
            "venue": intent.venue,
            "symbol": intent.symbol,
            "action": intent.action,
            "client_order_id": intent.client_order_id,
            "status": "DRY_RUN_ACCEPTED",
            "signed_at_jst": datetime.now(timezone.utc).astimezone(JST).isoformat(timespec="seconds"),
        }


class IdempotencyStore:
    """Atomic file-backed store tracking `(requester_id, request_id)` -> receipt & daily notional."""

    def __init__(self, state_path: Path) -> None:
        self._path = Path(state_path)
        self._lock = threading.Lock()

    def _load_unlocked(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"requests": {}, "daily_notional_usd": {}}
        try:
            obj = json.loads(self._path.read_text(encoding="utf-8"), parse_constant=_reject_non_finite_json)
        except Exception as exc:
            raise PolicyViolationError(
                "IDEMPOTENCY_STORE_CORRUPT",
                f"Fail-closed: idempotency state file is unreadable or corrupt ({exc}).",
                status_code=503,
            ) from exc
        if not isinstance(obj, dict) or not isinstance(obj.get("requests", {}), dict) or not isinstance(obj.get("daily_notional_usd", {}), dict):
            raise PolicyViolationError(
                "IDEMPOTENCY_STORE_CORRUPT",
                "Fail-closed: idempotency state file has invalid schema.",
                status_code=503,
            )
        obj.setdefault("requests", {})
        obj.setdefault("daily_notional_usd", {})
        return obj

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_name(f"{self._path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._path)

    def get_existing(self, requester_id: str, request_id: str, body_hash: str) -> dict[str, Any] | None:
        key = f"{requester_id}:{request_id}"
        with self._lock:
            st = self._load_unlocked()
            rec = st["requests"].get(key)
            if rec is None:
                return None
            if rec.get("body_hash") != body_hash:
                raise PolicyViolationError(
                    "IDEMPOTENCY_CONFLICT",
                    f"request_id '{request_id}' reused with modified payload.",
                    status_code=409,
                )
            return dict(rec["receipt"])

    def get_daily_spent(self, jst_date: str) -> float:
        with self._lock:
            st = self._load_unlocked()
            return float((st.get("daily_notional_usd") or {}).get(jst_date, 0.0))

    def record_execution(
        self,
        requester_id: str,
        request_id: str,
        body_hash: str,
        receipt: dict[str, Any],
        *,
        notional_usd: float,
        jst_date: str,
    ) -> None:
        key = f"{requester_id}:{request_id}"
        with self._lock:
            st = self._load_unlocked()
            st["requests"][key] = {
                "body_hash": body_hash,
                "execution_id": receipt.get("execution_id"),
                "recorded_at_jst": datetime.now(timezone.utc).astimezone(JST).isoformat(timespec="seconds"),
                "receipt": receipt,
            }
            daily = st.setdefault("daily_notional_usd", {})
            daily[jst_date] = round(float(daily.get(jst_date, 0.0)) + max(0.0, float(notional_usd)), 4)
            self._save_unlocked(st)


class IntentPolicyEngine:
    """Enforces signer-side hard caps, allowlists, expiry, emergency stop, and idempotency."""

    def __init__(
        self,
        config: IntentPolicyConfig,
        store: IdempotencyStore,
        backend: OrderSignerBackend | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.backend: OrderSignerBackend = backend or DryRunOrderSigner()
        self._exec_lock = threading.Lock()

    def _is_emergency_stopped(self) -> bool:
        p = self.config.emergency_stop_path
        if p is None or not p.exists():
            return False
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            return bool(obj.get("stopped") or obj.get("halted") or obj.get("active"))
        except Exception:
            return True  # Fail closed if emergency stop file is corrupted

    def validate_policy(self, intent: OrderIntent, *, now_epoch: int | None = None) -> None:
        now_ts = int(time.time()) if now_epoch is None else int(now_epoch)
        if intent.venue not in self.config.allowed_venues:
            raise PolicyViolationError("FORBIDDEN_VENUE", f"Venue '{intent.venue}' is not allowed.", status_code=403)
        if intent.symbol not in self.config.allowed_symbols:
            raise PolicyViolationError("FORBIDDEN_SYMBOL", f"Symbol '{intent.symbol}' is not allowed.", status_code=403)
        if intent.sleeve not in self.config.allowed_sleeves:
            raise PolicyViolationError("FORBIDDEN_SLEEVE", f"Sleeve '{intent.sleeve}' is not allowed.", status_code=403)

        if intent.expires_at_epoch <= now_ts:
            raise PolicyViolationError("INTENT_EXPIRED", "OrderIntent deadline already passed.", status_code=410)
        ttl = intent.expires_at_epoch - intent.created_at_epoch
        if ttl <= 0 or ttl > self.config.max_ttl_sec:
            raise PolicyViolationError(
                "INVALID_TTL",
                f"Intent TTL {ttl}s must be within 1..{self.config.max_ttl_sec}s.",
            )
        if intent.created_at_epoch > now_ts + HMAC_CLOCK_SKEW_SEC:
            raise PolicyViolationError("FUTURE_TIMESTAMP", "Intent created_at_epoch is too far in the future.")

        is_opening = intent.action in ("OPEN_LONG", "OPEN_SHORT")
        if is_opening and self._is_emergency_stopped():
            raise PolicyViolationError(
                "EMERGENCY_STOP_ACTIVE",
                "Emergency stop active: new openings rejected (close/cancel still allowed).",
                status_code=403,
            )
        if intent.action == "CLOSE_REDUCE_ONLY" and not intent.reduce_only:
            raise PolicyViolationError("REDUCE_ONLY_REQUIRED", "CLOSE_REDUCE_ONLY requires reduce_only=True.")

        if intent.action != "CANCEL_ORDER":
            if intent.notional_usd <= 0.0 or intent.qty <= 0.0:
                raise PolicyViolationError("NON_POSITIVE_SIZE", "notional_usd and qty must be strictly positive.")
            if intent.notional_usd > self.config.max_notional_per_call_usd:
                raise PolicyViolationError(
                    "PER_CALL_CAP_EXCEEDED",
                    f"notional_usd={intent.notional_usd} exceeds max_notional_per_call_usd={self.config.max_notional_per_call_usd}.",
                    status_code=403,
                )
            if intent.max_slippage_bps < 0.0 or intent.max_slippage_bps > self.config.max_slippage_bps:
                raise PolicyViolationError(
                    "SLIPPAGE_CAP_EXCEEDED",
                    f"max_slippage_bps={intent.max_slippage_bps} exceeds cap {self.config.max_slippage_bps}.",
                    status_code=403,
                )
            if intent.limit_price is not None and intent.limit_price <= 0.0:
                raise PolicyViolationError("INVALID_LIMIT_PRICE", "limit_price must be > 0 when set.")

    def process_raw_intent(self, raw_payload: dict[str, Any], *, now_epoch: int | None = None) -> tuple[int, dict[str, Any]]:
        """Validate, check idempotency & daily cap, and execute under lock."""
        intent = OrderIntent.from_raw_dict(raw_payload)
        body_hash = build_canonical_intent_hash(intent.to_dict())
        jst_date = datetime.now(timezone.utc).astimezone(JST).strftime("%Y-%m-%d")

        with self._exec_lock:
            existing = self.store.get_existing(intent.requester_id, intent.request_id, body_hash)
            if existing is not None:
                existing["idempotent_replay"] = True
                return 200, existing

            self.validate_policy(intent, now_epoch=now_epoch)

            count_notional = intent.notional_usd if intent.action in ("OPEN_LONG", "OPEN_SHORT") else 0.0
            if count_notional > 0.0:
                spent = self.store.get_daily_spent(jst_date)
                if spent + count_notional > self.config.max_daily_notional_usd:
                    raise PolicyViolationError(
                        "DAILY_CAP_EXCEEDED",
                        f"Daily notional {spent + count_notional:.2f} exceeds cap {self.config.max_daily_notional_usd:.2f}.",
                        status_code=403,
                    )

            execution_id = f"exec_{uuid.uuid4().hex[:16]}"
            receipt = self.backend.sign_and_submit(intent, execution_id)
            receipt["idempotent_replay"] = False
            self.store.record_execution(
                intent.requester_id,
                intent.request_id,
                body_hash,
                receipt,
                notional_usd=count_notional,
                jst_date=jst_date,
            )
            return 201, receipt


def compute_hmac_signature(shared_secret: str, timestamp_str: str, body_bytes: bytes) -> str:
    msg = timestamp_str.encode("utf-8") + b"." + body_bytes
    return hmac.new(shared_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


class IsolatedSignerHTTPServer:
    """Loopback-only (`127.0.0.1`) HTTP Signer daemon isolating signing keys from AI/strategy processes."""

    def __init__(
        self,
        engine: IntentPolicyEngine,
        *,
        shared_secret: str,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        if host != "127.0.0.1":
            raise ValueError("SECURITY BLOCK: IsolatedSignerHTTPServer MUST bind strictly to 127.0.0.1.")
        if not shared_secret or len(shared_secret) < 16:
            raise ValueError("shared_secret must be at least 16 characters.")
        self.engine = engine
        self._secret = shared_secret
        self._httpd = ThreadingHTTPServer((host, int(port)), self._make_handler())
        self.host, self.port = self._httpd.server_address
        self._thread: threading.Thread | None = None

    def _make_handler(self):
        engine = self.engine
        secret = self._secret

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return  # Silent; never log raw bodies or credentials to stderr

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == "/v1/health":
                    self._send_json(200, {"ok": True, "schema": INTENT_SCHEMA_VERSION, "mode": "ISOLATED_SIGNER"})
                    return
                self._send_json(404, {"ok": False, "reason_code": "NOT_FOUND"})

            def do_POST(self) -> None:
                if self.path != "/v1/intents":
                    self._send_json(404, {"ok": False, "reason_code": "ENDPOINT_NOT_ALLOWED"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self._send_json(400, {"ok": False, "reason_code": "INVALID_LENGTH"})
                    return
                if length <= 0 or length > MAX_INTENT_BODY_BYTES:
                    self._send_json(413, {"ok": False, "reason_code": "BODY_SIZE_REJECTED"})
                    return
                body = self.rfile.read(length)
                ts_hdr = str(self.headers.get("X-Signer-Timestamp") or "").strip()
                sig_hdr = str(self.headers.get("X-Signer-Signature") or "").strip()
                try:
                    ts_val = int(ts_hdr)
                except ValueError:
                    self._send_json(401, {"ok": False, "reason_code": "MISSING_OR_BAD_TIMESTAMP"})
                    return
                if abs(int(time.time()) - ts_val) > HMAC_CLOCK_SKEW_SEC:
                    self._send_json(401, {"ok": False, "reason_code": "TIMESTAMP_SKEW"})
                    return
                expected = compute_hmac_signature(secret, ts_hdr, body)
                if not hmac.compare_digest(expected, sig_hdr):
                    self._send_json(401, {"ok": False, "reason_code": "INVALID_HMAC"})
                    return
                try:
                    payload = json.loads(body.decode("utf-8"), parse_constant=_reject_non_finite_json)
                    code, receipt = engine.process_raw_intent(payload)
                    self._send_json(code, {"ok": True, "receipt": receipt})
                except PolicyViolationError as exc:
                    self._send_json(exc.status_code, {"ok": False, "reason_code": exc.reason_code, "message": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "reason_code": "BAD_REQUEST", "message": str(exc)[:200]})

        return _Handler

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class IsolatedSignerClient:
    """Zero-key requester client used by strategy/AI processes to submit typed `intent/v1` requests."""

    def __init__(self, base_url: str, *, shared_secret: str, requester_id: str, timeout_sec: float = 5.0) -> None:
        clean = base_url.strip().rstrip("/")
        if not (clean.startswith("http://127.0.0.1:") or clean.startswith("http://localhost:")):
            raise ValueError("IsolatedSignerClient only connects to local loopback signer endpoints.")
        self.base_url = clean
        self._secret = shared_secret
        self.requester_id = requester_id
        self.timeout_sec = float(timeout_sec)

    def submit_intent(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        body_dict = dict(payload)
        body_dict.setdefault("schema_version", INTENT_SCHEMA_VERSION)
        body_dict.setdefault("requester_id", self.requester_id)
        body_bytes = _canonical_json(body_dict).encode("utf-8")
        ts_str = str(int(time.time()))
        sig = compute_hmac_signature(self._secret, ts_str, body_bytes)

        req = urllib.request.Request(
            f"{self.base_url}/v1/intents",
            data=body_bytes,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Signer-Timestamp": ts_str,
                "X-Signer-Signature": sig,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return int(exc.code), json.loads(raw)
            except Exception:
                return int(exc.code), {"ok": False, "reason_code": "HTTP_ERROR", "message": raw[:200]}
