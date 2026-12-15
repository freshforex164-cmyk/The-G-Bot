"""Advanced Statistics & Strategy Laboratory analysis engine."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from .models import TradeRecord
from .shadow import ShadowRecord


@dataclass
class TimingSummary:
    avg_total_execution_ms: float = 0.0
    avg_risk_latency_ms: float = 0.0
    avg_order_latency_ms: float = 0.0
    count: int = 0


@dataclass
class BreakdownBucket:
    key: str
    trades: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    net_profit: float = 0.0

    @property
    def decided(self) -> int:
        return self.wins + self.losses

    @property
    def win_rate(self) -> float | None:
        return round((self.wins / self.decided) * 100.0, 1) if self.decided > 0 else None


@dataclass
class ActualStatistics:
    total_trades: int = 0
    settled_trades: int = 0
    open_trades: int = 0
    failed_trades: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    win_rate: float | None = None
    net_pnl: float = 0.0
    max_drawdown: float = 0.0
    longest_win_streak: int = 0
    longest_loss_streak: int = 0
    current_win_streak: int = 0
    current_loss_streak: int = 0
    avg_execution_latency_ms: float = 0.0
    timing: TimingSummary = field(default_factory=TimingSummary)
    by_experiment: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_mode: dict[str, BreakdownBucket] = field(default_factory=dict)          # normal vs reverse
    by_trading_type: dict[str, BreakdownBucket] = field(default_factory=dict)  # fixed vs martingale
    by_asset: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_setup: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_original_direction: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_executed_direction: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_expiry: dict[int, BreakdownBucket] = field(default_factory=dict)
    by_payout_band: dict[str, BreakdownBucket] = field(default_factory=dict)
    by_martingale_step: dict[int, BreakdownBucket] = field(default_factory=dict)
    diagnostics: dict[str, Any] = field(default_factory=dict)


@dataclass
class ShadowStatistics:
    total_records: int = 0
    settled_records: int = 0
    wins: int = 0
    losses: int = 0
    draws: int = 0
    incomplete: int = 0
    hypothetical_win_rate: float | None = None
    by_experiment: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_asset: dict[str, dict[str, Any]] = field(default_factory=dict)


def payout_to_band(payout: int | float | None) -> str:
    if payout is None:
        return "unknown"
    p = float(payout)
    if p < 80.0:
        return "<80%"
    elif p < 85.0:
        return "80-84%"
    elif p < 90.0:
        return "85-89%"
    else:
        return "90%+"


def calculate_actual_statistics(
    trades: Iterable[TradeRecord],
    *,
    baseline_time: datetime | None = None,
    experiment_id: str | None = None,
    mode_filter: str | None = None,
) -> ActualStatistics:
    stats = ActualStatistics()

    # Sort chronological by opened_at for drawdown and streak calculations
    filtered_trades = []
    for t in trades:
        if baseline_time is not None and t.opened_at is not None and t.opened_at < baseline_time:
            continue
        exp_id = t.meta.get("experiment_id")
        if experiment_id is not None and exp_id != experiment_id:
            continue
        exec_mode = t.meta.get("execution_mode", "normal")
        if mode_filter is not None and exec_mode != mode_filter:
            continue
        filtered_trades.append(t)

    filtered_trades.sort(key=lambda x: x.opened_at or datetime.min)

    stats.total_trades = len(filtered_trades)

    cur_win = 0
    cur_loss = 0
    peak_pnl = 0.0
    running_pnl = 0.0
    max_dd = 0.0
    total_exec_latency = 0.0
    total_risk_latency = 0.0
    total_order_latency = 0.0
    timing_samples = 0

    def add_to_bucket(buckets: dict, key: Any, outcome: str | None, profit: float | None):
        if key not in buckets:
            buckets[key] = BreakdownBucket(key=str(key))
        b = buckets[key]
        b.trades += 1
        if outcome == "win":
            b.wins += 1
        elif outcome == "loss":
            b.losses += 1
        elif outcome == "draw":
            b.draws += 1
        if profit is not None:
            b.net_profit = round(b.net_profit + profit, 2)

    for t in filtered_trades:
        if t.status == "open" or t.status == "pending":
            stats.open_trades += 1
        elif t.status == "failed":
            stats.failed_trades += 1
        elif t.status == "settled":
            stats.settled_trades += 1

        # Check outcome
        outcome = t.outcome
        profit = t.profit if t.profit is not None else 0.0

        if outcome == "win":
            stats.wins += 1
            cur_win += 1
            cur_loss = 0
            stats.longest_win_streak = max(stats.longest_win_streak, cur_win)
        elif outcome == "loss":
            stats.losses += 1
            cur_loss += 1
            cur_win = 0
            stats.longest_loss_streak = max(stats.longest_loss_streak, cur_loss)
        elif outcome == "draw":
            stats.draws += 1
            cur_win = 0
            cur_loss = 0

        if t.status == "settled":
            running_pnl += profit
            peak_pnl = max(peak_pnl, running_pnl)
            dd = peak_pnl - running_pnl
            max_dd = max(max_dd, dd)

        # Timing extraction
        timing_data = t.meta.get("timing")
        if timing_data and isinstance(timing_data, dict):
            tot = timing_data.get("total_execution_ms")
            risk = timing_data.get("risk_latency_ms")
            order = timing_data.get("order_latency_ms")
            if tot is not None:
                total_exec_latency += tot
                timing_samples += 1
            if risk is not None:
                total_risk_latency += risk
            if order is not None:
                total_order_latency += order

        # Breakdowns
        exp_id = t.meta.get("experiment_id", "default")
        add_to_bucket(stats.by_experiment, exp_id, outcome, profit)

        exec_mode = t.meta.get("execution_mode", "normal")
        add_to_bucket(stats.by_mode, exec_mode, outcome, profit)

        stake_mode = t.meta.get("stake_mode", "fixed")
        add_to_bucket(stats.by_trading_type, stake_mode, outcome, profit)

        add_to_bucket(stats.by_asset, t.asset, outcome, profit)
        setup = t.reason or "unknown"
        add_to_bucket(stats.by_setup, setup, outcome, profit)

        orig_dir = t.meta.get("original_direction", t.direction)
        add_to_bucket(stats.by_original_direction, orig_dir, outcome, profit)
        add_to_bucket(stats.by_executed_direction, t.direction, outcome, profit)

        add_to_bucket(stats.by_expiry, t.expiry_seconds, outcome, profit)
        payout_band = payout_to_band(t.payout)
        add_to_bucket(stats.by_payout_band, payout_band, outcome, profit)

        step = t.meta.get("stake_step", 0)
        add_to_bucket(stats.by_martingale_step, step, outcome, profit)

    stats.current_win_streak = cur_win
    stats.current_loss_streak = cur_loss
    stats.net_pnl = round(running_pnl, 2)
    stats.max_drawdown = round(max_dd, 2)

    decided = stats.wins + stats.losses
    stats.win_rate = round((stats.wins / decided) * 100.0, 1) if decided > 0 else None

    if timing_samples > 0:
        stats.avg_execution_latency_ms = round(total_exec_latency / timing_samples, 2)
        stats.timing = TimingSummary(
            avg_total_execution_ms=round(total_exec_latency / timing_samples, 2),
            avg_risk_latency_ms=round(total_risk_latency / timing_samples, 2),
            avg_order_latency_ms=round(total_order_latency / timing_samples, 2),
            count=timing_samples,
        )

    return stats


def calculate_shadow_statistics(
    shadow_records: Iterable[ShadowRecord],
    *,
    baseline_time: datetime | None = None,
    experiment_id: str | None = None,
) -> ShadowStatistics:
    stats = ShadowStatistics()

    for r in shadow_records:
        if baseline_time is not None and r.entry_timestamp < baseline_time:
            continue
        if experiment_id is not None and r.experiment_id != experiment_id:
            continue

        stats.total_records += 1
        if r.status == "incomplete" or r.hypothetical_outcome == "incomplete":
            stats.incomplete += 1
        elif r.status == "settled":
            stats.settled_records += 1
            if r.hypothetical_outcome == "win":
                stats.wins += 1
            elif r.hypothetical_outcome == "loss":
                stats.losses += 1
            elif r.hypothetical_outcome == "draw":
                stats.draws += 1

    decided = stats.wins + stats.losses
    stats.hypothetical_win_rate = round((stats.wins / decided) * 100.0, 1) if decided > 0 else None
    return stats
