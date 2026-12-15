"""Strategy Laboratory & Experiment Manager models and runtime state."""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..errors import SettingsError

SUPPORTED_EXPIRIES = (5, 15, 30, 60, 120, 180, 300)
DEFAULT_EXPIRY = 60
EXPERIMENT_MODES = ("normal", "reverse")
EXPERIMENT_TYPES = ("fixed", "martingale")
EXPERIMENT_STATUSES = ("draft", "running", "paused", "stopped")


def validate_expiry(expiry: int) -> int:
    if not isinstance(expiry, int) or expiry not in SUPPORTED_EXPIRIES:
        raise SettingsError(
            f"Unsupported expiry {expiry}s. Pocket Option verified supported values: {SUPPORTED_EXPIRIES}"
        )
    return expiry


@dataclass(frozen=True)
class ExperimentConfig:
    id: str
    name: str
    mode: str = "normal"                         # normal | reverse
    shadow_enabled: bool = False                 # track opposite hypothetical trades without broker orders
    trading_type: str = "fixed"                  # fixed | martingale
    expiry_seconds: int = DEFAULT_EXPIRY         # 5, 15, 30, 60, 120, 180, 300
    stake: float = 1.0                           # fixed stake or base stake
    max_trades: int | None = None                # maximum actual executed trades
    max_demo_loss: float | None = None           # maximum cumulative Demo loss in $
    max_consecutive_losses: int | None = None    # stop after N losses in a row
    max_duration_seconds: int | None = None      # maximum runtime in seconds
    max_concurrent: int = 1                      # maximum concurrent open positions
    status: str = "draft"                        # draft | running | paused | stopped
    started_at: float | None = None              # monotonic timestamp of activation
    stopped_at: float | None = None              # monotonic timestamp when stopped
    stats_baseline_at: float | None = None       # epoch seconds for stats baseline reset
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise SettingsError("Experiment ID must be a non-empty string.")
        if not self.name or not isinstance(self.name, str):
            raise SettingsError("Experiment name must be a non-empty string.")
        if self.mode not in EXPERIMENT_MODES:
            raise SettingsError(f"Experiment mode must be one of {EXPERIMENT_MODES}, got {self.mode}")
        if self.trading_type not in EXPERIMENT_TYPES:
            raise SettingsError(f"Experiment trading type must be one of {EXPERIMENT_TYPES}, got {self.trading_type}")
        validate_expiry(self.expiry_seconds)
        if not (isinstance(self.stake, (int, float)) and self.stake >= 1.0):
            raise SettingsError("Stake must be at least 1.0.")
        if not (isinstance(self.max_concurrent, int) and 1 <= self.max_concurrent <= 5):
            raise SettingsError("max_concurrent must be between 1 and 5.")
        for name in ("max_trades", "max_consecutive_losses", "max_duration_seconds"):
            val = getattr(self, name)
            if val is not None and not (isinstance(val, int) and val > 0):
                raise SettingsError(f"{name} must be a positive integer or None.")
        if self.max_demo_loss is not None and not (isinstance(self.max_demo_loss, (int, float)) and self.max_demo_loss > 0):
            raise SettingsError("max_demo_loss must be a positive number or None.")
        if self.status not in EXPERIMENT_STATUSES:
            raise SettingsError(f"status must be one of {EXPERIMENT_STATUSES}")

    def config_hash(self) -> str:
        payload = {
            "id": self.id,
            "mode": self.mode,
            "shadow_enabled": self.shadow_enabled,
            "trading_type": self.trading_type,
            "expiry_seconds": self.expiry_seconds,
            "stake": float(self.stake),
            "max_trades": self.max_trades,
            "max_demo_loss": float(self.max_demo_loss) if self.max_demo_loss is not None else None,
            "max_consecutive_losses": self.max_consecutive_losses,
            "max_duration_seconds": self.max_duration_seconds,
            "max_concurrent": self.max_concurrent,
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def to_snapshot(self) -> dict[str, Any]:
        data = asdict(self)
        data["config_hash"] = self.config_hash()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExperimentConfig":
        known = {
            "id", "name", "mode", "shadow_enabled", "trading_type", "expiry_seconds",
            "stake", "max_trades", "max_demo_loss", "max_consecutive_losses",
            "max_duration_seconds", "max_concurrent", "status", "started_at",
            "stopped_at", "stats_baseline_at", "meta"
        }
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**filtered)


class ExperimentState:
    """Thread/task-safe runtime state tracking limits for an active experiment."""

    def __init__(self, config: ExperimentConfig) -> None:
        self.config = config
        self.trades_count: int = 0
        self.wins: int = 0
        self.losses: int = 0
        self.draws: int = 0
        self.consecutive_losses: int = 0
        self.consecutive_wins: int = 0
        self.cumulative_loss: float = 0.0
        self.net_pnl: float = 0.0
        self.status: str = config.status
        self.stop_reason: str | None = None
        self._lock = asyncio.Lock()

    async def check_and_reserve(self, now_mono: float, stake: float) -> tuple[bool, str | None]:
        async with self._lock:
            if self.status != "running":
                return False, f"experiment_{self.status}"

            # 1. Max duration check
            if self.config.max_duration_seconds is not None and self.config.started_at is not None:
                elapsed = now_mono - self.config.started_at
                if elapsed >= self.config.max_duration_seconds:
                    self.status = "stopped"
                    self.stop_reason = f"max_duration_reached ({int(elapsed)}s >= {self.config.max_duration_seconds}s)"
                    return False, self.stop_reason

            # 2. Max trades check
            if self.config.max_trades is not None and self.trades_count >= self.config.max_trades:
                self.status = "stopped"
                self.stop_reason = f"max_trades_reached ({self.trades_count} >= {self.config.max_trades})"
                return False, self.stop_reason

            # 3. Max consecutive losses check
            if self.config.max_consecutive_losses is not None and self.consecutive_losses >= self.config.max_consecutive_losses:
                self.status = "paused"
                self.stop_reason = f"max_consecutive_losses_reached ({self.consecutive_losses} >= {self.config.max_consecutive_losses})"
                return False, self.stop_reason

            # 4. Max demo loss check
            if self.config.max_demo_loss is not None and self.cumulative_loss >= self.config.max_demo_loss:
                self.status = "stopped"
                self.stop_reason = f"max_demo_loss_reached (${self.cumulative_loss:.2f} >= ${self.config.max_demo_loss:.2f})"
                return False, self.stop_reason

            # All checks pass: atomically increment trade count
            self.trades_count += 1
            return True, None

    async def rollback_reservation(self) -> None:
        async with self._lock:
            if self.trades_count > 0:
                self.trades_count -= 1

    async def record_outcome(self, outcome: str, profit: float | None, stake: float) -> None:
        async with self._lock:
            if outcome == "win":
                self.wins += 1
                self.consecutive_wins += 1
                self.consecutive_losses = 0
                self.net_pnl += (profit or 0.0)
            elif outcome == "loss":
                self.losses += 1
                self.consecutive_losses += 1
                self.consecutive_wins = 0
                loss_amt = abs(profit) if profit is not None else float(stake)
                self.cumulative_loss += loss_amt
                self.net_pnl += (profit if profit is not None else -float(stake))
            elif outcome == "draw":
                self.draws += 1
                self.consecutive_losses = 0
                self.consecutive_wins = 0
