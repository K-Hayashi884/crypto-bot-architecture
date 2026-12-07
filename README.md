# crypto-bot-architecture

**Live Architecture & Design Portfolio:** [https://portfolio.edgefoundry.win](https://portfolio.edgefoundry.win)

Public engineering and architecture showcase extracted from a production algorithmic research and execution platform. To protect proprietary alpha, **core trading signals, strategy parameters, leverage allocators, and autonomous strategy accumulation loops are intentionally excluded**. All surrounding systems infrastructure—cryptographic exchange adapters, process-isolated signing, virtual sub-ledger accounting, WebSocket/SBE market feeds, causal backtest engine, security alerting, cloud failover orchestration, and the portfolio site—is included.

---

## Scope & Exclusion Policy

| Included (Public Engineering Infrastructure) | Excluded (Proprietary Alpha & Secrets) |
| :--- | :--- |
| Multi-DEX cryptographic signing (`execution/dex_arb_clients.py`: Starknet SNIP-12 Rev0, EIP-712, dYdX v4 adapter) | Live alpha formulas, signal thresholds, and strategy runners |
| Process-isolated HMAC-SHA256 `intent/v1` signer service (`security/isolated_signer.py`) | Autonomous strategy research & accumulation loops (`research_loop/`, `arena/`) |
| Virtual Sub-Ledger netting, PID file locking & risk gates (`execution/lighter_pool.py`) | Dynamic leverage allocators & ML feature/meta-label weights |
| Multi-sleeve virtual SL/TP watchdog (`execution/lighter_net_watchdog.py`) | Live credentials (`.env`), wallet addresses, account IDs, capital ledgers |
| Low-latency 7-venue WebSocket hub & Paradex SBE binary decoder (`arbitrage/ws_feed_hub.py`) | Non-portfolio side ventures |
| Causal Maker/Taker backtest simulation engine & metrics (`backtest/`) | |
| Security audit trail, secret redaction & tunnel notifier (`reporting/`) | |
| GCP failover VM sync, silent Windows watchdog scripts & portfolio site (`colab_glm/`, `scripts/`, `docs/portfolio/`) | |

---

## Architecture Overview

1. **Cryptographic & Exchange Execution Layer (`src/crypto_bot/execution/`)**
   - `dex_arb_clients.py`: Pure-Python signing and execution adapters (Starknet SNIP-12 Rev0 Pedersen signing, EIP-712 `AsterSignTransaction`, `reduce_only` flat guards, post-order fill verification, and orphan position enumeration).
   - `lighter_pool.py`: Single-pool coordination (`VirtualSubLedger`) allowing multiple independent sleeves to share one margin pool with signed net aggregation, `ClientOrderID` namespacing, exclusive PID-checked file locking (`runtime_utils.py`), pre-trade max-loss gate, and daily loss circuit breaker.
   - `lighter_net_watchdog.py`: Shared-symbol virtual SL/TP breach evaluation preserving `reduce_only` invariants.
2. **Process-Isolated Signing Boundary (`src/crypto_bot/security/`)**
   - `isolated_signer.py`: Separates exchange private keys into a local `127.0.0.1` HTTP signer process authenticated via HMAC-SHA256 with 30-second anti-replay, strict action allowlisting (no withdrawal actions), notional caps, emergency-stop fail-closed checks, and `(requester_id, request_id)` idempotency. See [docs/wiki/07-isolated-signer-architecture.md](docs/wiki/07-isolated-signer-architecture.md).
3. **Real-Time Market Data & Causal Backtest Framework (`src/crypto_bot/arbitrage/`, `data/`, `backtest/`)**
   - `ws_feed_hub.py` & `venue_quotes.py`: Concurrent WebSocket BBO streams (including Paradex SBE `templateId=2/3` binary orderbook parsing) and rate-safe REST quote polling.
   - `backtest/engine.py` & `portfolio.py`: Zero-lookahead Maker (Post-Only limit fill simulation) and Taker backtesting engine with causal ATR trailing-stop rules and performance metrics.
4. **Security Monitoring, Cloud Failover & Portfolio (`src/crypto_bot/reporting/`, `colab_glm/`, `scripts/`, `docs/portfolio/`)**
   - `reporting/security_alerts.py` & `tunnel_notifier.py`: Multi-channel security anomaly alerting, brute-force lockout, and secret redaction across logs/UI.
   - `colab_glm/gcp_remote_manager.py` & `scripts/gcp_failover_hook.py`: Pre-shutdown Windows Event ID 1074 failover trigger and secret-scrubbed bundle sync to a standby GCP VM.
   - `docs/portfolio/index.html`: Static portfolio site deployed on Cloudflare Workers ([https://portfolio.edgefoundry.win](https://portfolio.edgefoundry.win)).

---

## Verification (Unit & Integration Smoke Tests)

```bash
pytest -q
```

All tests run offline using temporary directories and synthetic market/orderbook fixtures without touching any exchange credentials or live endpoints.
