"""Central configuration for multi-timeframe data, meta-labeling, rolling models, and Maker/Taker backtesting."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class DataConfig:
    symbol: str = "BTCUSDT"
    aux_symbols: tuple[str, ...] = ("ETHUSDT", "SOLUSDT")
    interval: str = "60"  # "60" (1h) or "15" (15m)
    lookback_days: int = 730
    local_csv_files: tuple[str, ...] = (
        "btc_1h_202506.csv",
        "btc_1h_last_month.csv",
    )
    data_dir: Path = Path("data")
    artifacts_dir: Path = Path("artifacts")
    reports_dir: Path = Path("reports")

    @property
    def bars_per_hour(self) -> int:
        mapping = {"60": 1, "15": 4, "30": 2, "5": 12}
        return mapping.get(self.interval, 1)

    @property
    def timeframe_label(self) -> str:
        mapping = {"60": "1h", "15": "15m", "30": "30m", "5": "5m"}
        return mapping.get(self.interval, f"{self.interval}m")


@dataclass
class LabelingConfig:
    atr_window: int = 14
    tp_atr_mult: float = 3.5  # Take-profit barrier
    sl_atr_mult: float = 2.0  # Stop-loss barrier
    max_holding_hours: int = 48  # Vertical barrier in wall-clock hours
    trailing_trigger_atr: float = 1.6  # Move SL to breakeven + trail once profit >= 1.6 ATR
    trailing_dist_atr: float = 1.8  # Trailing stop distance from favorable watermark
    label_cost_bps: float = 3.0  # Round-trip cost baked into meta-label profitability (0.03% Maker)


@dataclass
class ModelConfig:
    n_splits: int = 12  # Monthly rolling walk-forward folds
    rolling_train_days: int = 365  # Rolling 12-month window to adapt to regime shifts
    half_life_days: float = 120.0  # Exponential sample decay half-life
    seq_len: int = 24  # Sequence bars for PyTorch CNN-GRU
    seq_epochs: int = 10
    seq_batch_size: int = 256
    seq_lr: float = 1.5e-3
    n_regimes: int = 3
    random_state: int = 42


@dataclass
class BacktestConfig:
    initial_capital: float = 100_000.0
    execution_mode: str = "maker"  # "maker" (Post-Only limit) or "taker" (market)
    fee_rate: float = 0.0001  # Maker: 0.01%/side; Taker: 0.06%/side
    slippage_rate: float = 0.00005  # Maker residual slip: 0.005%; Taker: 0.02%
    limit_offset_atr: float = 0.08  # Post-Only limit price improvement (0.08 * ATR inside bar)
    limit_ttl_bars: int = 2  # Cancel unfilled limit order after N bars
    min_meta_prob: float = 0.50  # Minimum meta-model P(win) threshold
    rolling_rank_pct: float = 0.55  # Rolling percentile gate to prevent calibration drift
    cooldown_hours: int = 2  # Post-exit cooldown in wall-clock hours
    target_vol_annual: float = 0.35  # Volatility targeting
    max_leverage: float = 1.0
    min_position_size: float = 0.20
    tp_atr_mult: float = 3.5
    sl_atr_mult: float = 2.0
    trailing_trigger_atr: float = 1.6
    trailing_dist_atr: float = 1.8
    max_holding_hours: int = 48
    bars_per_hour: int = 1


@dataclass
class PipelineConfig:
    data: DataConfig = field(default_factory=DataConfig)
    labeling: LabelingConfig = field(default_factory=LabelingConfig)
    model: ModelConfig = field(default_factory=ModelConfig)
    backtest: BacktestConfig = field(default_factory=BacktestConfig)

    def sync_timeframe(self) -> None:
        bph = self.data.bars_per_hour
        self.backtest.bars_per_hour = bph
        self.backtest.tp_atr_mult = self.labeling.tp_atr_mult
        self.backtest.sl_atr_mult = self.labeling.sl_atr_mult
        self.backtest.trailing_trigger_atr = self.labeling.trailing_trigger_atr
        self.backtest.trailing_dist_atr = self.labeling.trailing_dist_atr
        self.backtest.max_holding_hours = self.labeling.max_holding_hours
        if bph >= 4:
            # 15m mode: shorter swing horizon & more bars per sequence
            self.labeling.max_holding_hours = 16
            self.backtest.max_holding_hours = 16
            self.backtest.cooldown_hours = 1
            self.backtest.limit_ttl_bars = 4
            self.model.seq_len = 32
