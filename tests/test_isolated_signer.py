"""Unit and security-attack tests for Process-Isolated Local Signer Service (`intent/v1`)."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from crypto_bot.security.isolated_signer import (
    DryRunOrderSigner,
    IdempotencyStore,
    IntentPolicyConfig,
    IntentPolicyEngine,
    IsolatedSignerClient,
    IsolatedSignerHTTPServer,
    PolicyViolationError,
)


def _valid_intent(
    request_id: str = "req_001",
    *,
    action: str = "OPEN_LONG",
    symbol: str = "BTCUSDT",
    notional_usd: float = 120.0,
    qty: float = 0.0015,
    reduce_only: bool = False,
    ttl_sec: int = 60,
) -> dict:
    now = int(time.time())
    return {
        "schema_version": "intent/v1",
        "request_id": request_id,
        "requester_id": "ai_worker_1",
        "sleeve": "sleeve_swing",
        "venue": "lighter",
        "action": action,
        "symbol": symbol,
        "notional_usd": notional_usd,
        "qty": qty,
        "limit_price": 80000.0,
        "max_slippage_bps": 20.0,
        "reduce_only": reduce_only,
        "client_order_id": "200000001",
        "created_at_epoch": now,
        "expires_at_epoch": now + ttl_sec,
    }


def test_policy_engine_blocks_forbidden_actions_symbols_caps_and_unknown_fields(tmp_path: Path) -> None:
    stop_p = tmp_path / "emergency_stop.json"
    cfg = IntentPolicyConfig(
        max_notional_per_call_usd=200.0,
        max_daily_notional_usd=350.0,
        max_slippage_bps=25.0,
        emergency_stop_path=stop_p,
    )
    store = IdempotencyStore(tmp_path / "signer_state.json")
    engine = IntentPolicyEngine(cfg, store, DryRunOrderSigner())

    # 1. Valid open succeeds (201) and binds unique execution_id
    code, rec1 = engine.process_raw_intent(_valid_intent("req_ok_1", notional_usd=180.0))
    assert code == 201 and rec1["status"] == "DRY_RUN_ACCEPTED" and rec1["idempotent_replay"] is False
    exec_id_1 = rec1["execution_id"]

    # 2. Identical replay returns 200 with exact same execution_id (no double-spend of daily cap!)
    code_rep, rec_rep = engine.process_raw_intent(_valid_intent("req_ok_1", notional_usd=180.0))
    assert code_rep == 200 and rec_rep["idempotent_replay"] is True and rec_rep["execution_id"] == exec_id_1

    # 3. Reusing same request_id with tampered notional -> 409 Conflict
    with pytest.raises(PolicyViolationError) as exc_conf:
        engine.process_raw_intent(_valid_intent("req_ok_1", notional_usd=190.0))
    assert exc_conf.value.status_code == 409 and exc_conf.value.reason_code == "IDEMPOTENCY_CONFLICT"

    # 4. Forbidden action (WITHDRAW / RAW_TX) -> 403
    with pytest.raises(PolicyViolationError) as exc_act:
        engine.process_raw_intent(_valid_intent("req_withdraw", action="WITHDRAW"))
    assert exc_act.value.status_code == 403 and exc_act.value.reason_code == "FORBIDDEN_ACTION"

    # 5. Unknown property injection (e.g., attacker adds destination_address) -> 400
    bad_extra = _valid_intent("req_extra")
    bad_extra["destination_address"] = "0xdeadbeef"
    with pytest.raises(PolicyViolationError) as exc_extra:
        engine.process_raw_intent(bad_extra)
    assert exc_extra.value.reason_code == "UNKNOWN_FIELDS"

    # 6. Unregistered symbol -> 403
    with pytest.raises(PolicyViolationError) as exc_sym:
        engine.process_raw_intent(_valid_intent("req_sym", symbol="SCAMUSDT"))
    assert exc_sym.value.reason_code == "FORBIDDEN_SYMBOL"

    # 7. Per-call cap exceeded -> 403
    with pytest.raises(PolicyViolationError) as exc_cap:
        engine.process_raw_intent(_valid_intent("req_big", notional_usd=250.0))
    assert exc_cap.value.reason_code == "PER_CALL_CAP_EXCEEDED"

    # 8. Daily cumulative cap exceeded (180 + 180 = 360 > 350) -> 403
    with pytest.raises(PolicyViolationError) as exc_day:
        engine.process_raw_intent(_valid_intent("req_day2", notional_usd=180.0))
    assert exc_day.value.reason_code == "DAILY_CAP_EXCEEDED"

    # 9. Expired intent -> 410
    with pytest.raises(PolicyViolationError) as exc_exp:
        engine.process_raw_intent(_valid_intent("req_exp", ttl_sec=-5))
    assert exc_exp.value.status_code == 410 and exc_exp.value.reason_code == "INTENT_EXPIRED"

    # 10. Emergency stop blocks OPEN_LONG, but STILL permits CLOSE_REDUCE_ONLY!
    stop_p.write_text(json.dumps({"stopped": True}), encoding="utf-8")
    with pytest.raises(PolicyViolationError) as exc_stop:
        engine.process_raw_intent(_valid_intent("req_during_stop", notional_usd=50.0))
    assert exc_stop.value.reason_code == "EMERGENCY_STOP_ACTIVE"

    code_close, rec_close = engine.process_raw_intent(
        _valid_intent("req_close_ok", action="CLOSE_REDUCE_ONLY", notional_usd=100.0, reduce_only=True)
    )
    assert code_close == 201 and rec_close["action"] == "CLOSE_REDUCE_ONLY"


def test_loopback_http_signer_hmac_auth_and_zero_key_client_e2e(tmp_path: Path) -> None:
    secret = "test_hmac_secret_32bytes_minimum_ok"
    cfg = IntentPolicyConfig(max_notional_per_call_usd=300.0, max_daily_notional_usd=1000.0)
    engine = IntentPolicyEngine(cfg, IdempotencyStore(tmp_path / "http_state.json"), DryRunOrderSigner())

    # Refuses non-loopback bind
    with pytest.raises(ValueError, match="127.0.0.1"):
        IsolatedSignerHTTPServer(engine, shared_secret=secret, host="0.0.0.0", port=0)

    srv = IsolatedSignerHTTPServer(engine, shared_secret=secret, host="127.0.0.1", port=0)
    srv.start_background()
    try:
        base_url = f"http://127.0.0.1:{srv.port}"
        client_ok = IsolatedSignerClient(base_url, shared_secret=secret, requester_id="ai_worker_1")
        client_bad = IsolatedSignerClient(base_url, shared_secret="wrong_secret_1234567890", requester_id="ai_worker_1")

        # Bad HMAC rejected with 401
        code_bad, body_bad = client_bad.submit_intent(_valid_intent("http_req_1"))
        assert code_bad == 401 and body_bad["reason_code"] == "INVALID_HMAC"

        # Valid HMAC accepted with 201, replay returns 200
        code_1, body_1 = client_ok.submit_intent(_valid_intent("http_req_2"))
        assert code_1 == 201 and body_1["ok"] is True
        code_2, body_2 = client_ok.submit_intent(_valid_intent("http_req_2"))
        assert code_2 == 200 and body_2["receipt"]["idempotent_replay"] is True
        assert body_2["receipt"]["execution_id"] == body_1["receipt"]["execution_id"]

        # Forbidden action rejected cleanly over HTTP with 403
        code_w, body_w = client_ok.submit_intent(_valid_intent("http_req_w", action="TRANSFER_EXTERNAL"))
        assert code_w == 403 and body_w["reason_code"] == "FORBIDDEN_ACTION"

        # Raw JSON containing NaN / Infinity MUST be rejected (cannot bypass notional caps!)
        import urllib.error
        import urllib.request
        from crypto_bot.security.isolated_signer import compute_hmac_signature

        bad_nan_raw = json.dumps(_valid_intent("http_req_nan")).replace("120.0", "NaN").encode("utf-8")
        ts_str = str(int(time.time()))
        sig = compute_hmac_signature(secret, ts_str, bad_nan_raw)
        req_nan = urllib.request.Request(
            f"{base_url}/v1/intents",
            data=bad_nan_raw,
            method="POST",
            headers={"Content-Type": "application/json", "X-Signer-Timestamp": ts_str, "X-Signer-Signature": sig},
        )
        with pytest.raises(urllib.error.HTTPError) as exc_http:
            urllib.request.urlopen(req_nan, timeout=5.0)
        assert exc_http.value.code == 400
    finally:
        srv.stop()


def test_nan_inf_bool_and_corrupt_idempotency_store_fail_closed(tmp_path: Path) -> None:
    state_p = tmp_path / "signer_corrupt.json"
    cfg = IntentPolicyConfig(max_notional_per_call_usd=200.0, max_daily_notional_usd=500.0)
    engine = IntentPolicyEngine(cfg, IdempotencyStore(state_p), DryRunOrderSigner())

    # NaN, Infinity, -Infinity, and bool numeric values MUST all be rejected
    for bad_val in (float("nan"), float("inf"), float("-inf"), True):
        bad = _valid_intent("req_nan_direct", notional_usd=100.0)
        bad["notional_usd"] = bad_val
        with pytest.raises(PolicyViolationError) as exc_num:
            engine.process_raw_intent(bad)
        assert exc_num.value.reason_code == "INVALID_NUMERIC"

    # Corrupt idempotency store MUST fail closed with 503 (never silently reset spent caps to 0!)
    state_p.write_text("{corrupt_json", encoding="utf-8")
    with pytest.raises(PolicyViolationError) as exc_corrupt:
        engine.process_raw_intent(_valid_intent("req_after_corrupt"))
    assert exc_corrupt.value.status_code == 503 and exc_corrupt.value.reason_code == "IDEMPOTENCY_STORE_CORRUPT"

