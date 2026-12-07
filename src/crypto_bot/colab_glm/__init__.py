"""Colab G4 + GLM-5.3-Flash Autonomous Research & Self-Improvement Package.

Strictly isolated from live Mainnet execution (`src/crypto_bot/execution/` and
`src/crypto_bot/portfolio/`). Enforces dual-gate billing protection, hard
Compute Unit (CU) caps, guaranteed Colab VM teardown, and worktree-isolated
patch verification.
"""
from __future__ import annotations

from crypto_bot.colab_glm.config import (
    DEFAULT_CONFIG,
    append_run,
    clear_stop_flag,
    is_stop_requested,
    load_config,
    load_improvements,
    load_live_status,
    load_margin_proposals,
    load_recent_runs,
    load_usage,
    record_cu_usage,
    request_stop_flag,
    safe_upsert_ops_proposal,
    save_config,
    save_improvements,
    save_live_status,
    save_margin_proposals,
    update_config,
    update_improvement_status,
)
from crypto_bot.colab_glm.glm_client import GlmClient, invoke_glm_model, strip_thinking_tags

__all__ = [
    "DEFAULT_CONFIG",
    "GlmClient",
    "append_run",
    "clear_stop_flag",
    "invoke_glm_model",
    "is_stop_requested",
    "load_config",
    "load_improvements",
    "load_live_status",
    "load_margin_proposals",
    "load_recent_runs",
    "load_usage",
    "record_cu_usage",
    "request_stop_flag",
    "safe_upsert_ops_proposal",
    "save_config",
    "save_improvements",
    "save_live_status",
    "save_margin_proposals",
    "strip_thinking_tags",
    "update_config",
    "update_improvement_status",
]
