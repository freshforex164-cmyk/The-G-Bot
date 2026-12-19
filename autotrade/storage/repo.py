"""Repository interface + in-memory implementation (tests and local dev)."""
from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

from ..trading.models import MartingaleSequenceRecord, MartingaleStatus, TradeRecord, TradingSettings
from ..trading.shadow import ShadowRecord
from ..trading.experiment import ExperimentConfig
from lab_diagnostics import traced


@dataclass
class CredentialRow:
    user_id: str
    kind: str                      # demo | real
    ciphertext: bytes
    key_version: int
    status: str = "active"         # active | expired
    captured_at: datetime | None = None
    last_checked_at: datetime | None = None
    last_error: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)  # non-secret refresh metadata


@dataclass
class BotState:
    user_id: str
    desired_running: bool = False
    status: str = "stopped"
    last_error: str | None = None
    updated_at: datetime | None = None


@dataclass
class BalanceRow:
    user_id: str
    kind: str                      # demo | real
    balance: float
    updated_at: datetime | None = None


class Repository(Protocol):
    async def upsert_credential(self, row: CredentialRow) -> None: ...
    async def get_credential(self, user_id: str, kind: str) -> CredentialRow | None: ...
    async def list_credentials(self, user_id: str) -> list[CredentialRow]: ...
    async def mark_credential(self, user_id: str, kind: str, status: str, error: str | None, now: datetime) -> None: ...
    async def delete_credentials(self, user_id: str) -> None: ...
    async def delete_credential(self, user_id: str, kind: str) -> None: ...
    async def list_credentials_to_recheck(self, older_than: datetime, limit: int) -> list[CredentialRow]: ...
    async def get_settings(self, user_id: str) -> TradingSettings: ...
    async def save_settings(self, user_id: str, settings: TradingSettings) -> None: ...
    async def insert_trade(self, trade: TradeRecord) -> None: ...
    async def get_trade(self, user_id: str, client_ref: str) -> TradeRecord | None: ...
    async def update_trade(self, user_id: str, client_ref: str, **changes: Any) -> None: ...
    async def record_notification_event(self, user_id: str, client_ref: str, event_type: str) -> bool: ...
    async def open_trades(self, user_id: str) -> list[TradeRecord]: ...
    async def realized_pnl_since(self, user_id: str, since: datetime, mode: str) -> float: ...
    async def recent_trades(self, user_id: str, limit: int, mode: str | None = None) -> list[TradeRecord]: ...
    async def trade_stats(self, user_id: str, since: datetime | None, mode: str | None = None) -> dict[str, Any]: ...
    async def set_bot_state(self, state: BotState) -> None: ...
    async def get_bot_state(self, user_id: str) -> BotState | None: ...
    async def list_desired_running(self) -> list[str]: ...
    async def save_balance(self, row: BalanceRow) -> None: ...
    async def get_balances(self, user_id: str) -> dict[str, BalanceRow]: ...
    async def audit(self, user_id: str | None, event: str, detail: dict[str, Any]) -> None: ...
    async def get_lab_baseline(self, user_id: str, experiment_id: str | None = None) -> float | None: ...
    async def save_lab_baseline(self, user_id: str, experiment_id: str | None, timestamp: float) -> None: ...
    # Martingale sequence persistence
    async def save_martingale_sequence(self, seq: MartingaleSequenceRecord) -> None: ...
    async def get_martingale_sequence(self, sequence_id: str) -> MartingaleSequenceRecord | None: ...
    async def get_active_martingale_sequence(self, user_id: str, mode: str | None = None) -> MartingaleSequenceRecord | None: ...
    async def update_martingale_sequence(self, sequence_id: str, **changes: Any) -> None: ...
    # Strategy Lab & Shadow records
    async def insert_shadow_trade(self, record: ShadowRecord) -> None: ...
    async def update_shadow_trade(self, record_id: str, **changes: Any) -> None: ...
    async def list_shadow_trades(self, user_id: str, experiment_id: str | None = None, since: datetime | None = None) -> list[ShadowRecord]: ...
    async def save_experiment(self, exp: ExperimentConfig) -> None: ...
    async def get_experiment(self, experiment_id: str) -> ExperimentConfig | None: ...
    async def list_experiments(self) -> list[ExperimentConfig]: ...
    async def get_all_trades_for_stats(self, user_id: str, since: datetime | None = None, experiment_id: str | None = None) -> list[TradeRecord]: ...


def summarize(trades: list[TradeRecord]) -> dict[str, Any]:
    settled = [t for t in trades if t.status == "settled"]
    wins = sum(1 for t in settled if t.outcome == "win")
    losses = sum(1 for t in settled if t.outcome == "loss")
    draws = sum(1 for t in settled if t.outcome == "draw")
    pnl = round(sum(t.profit or 0.0 for t in settled), 2)
    decided = wins + losses
    return {
        "trades": len(trades),
        "settled": len(settled),
        "open": sum(1 for t in trades if t.status in ("pending", "open")),
        "failed": sum(1 for t in trades if t.status in ("failed", "unknown")),
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "win_rate": round(wins / decided * 100, 1) if decided else None,
        "net_profit": pnl,
    }


class InMemoryRepository:
    def __init__(self) -> None:
        self.credentials: dict[tuple[str, str], CredentialRow] = {}
        self.settings: dict[str, TradingSettings] = {}
        self.trades: list[TradeRecord] = []
        self.states: dict[str, BotState] = {}
        self.balances: dict[tuple[str, str], BalanceRow] = {}
        self.audit_log: list[tuple[str | None, str, dict[str, Any]]] = []
        self.shadow_records: list[ShadowRecord] = []
        self.experiments: dict[str, ExperimentConfig] = {}
        self.lab_baselines: dict[tuple[str, str], float] = {}
        self.martingale_sequences: dict[str, MartingaleSequenceRecord] = {}

    async def upsert_credential(self, row: CredentialRow) -> None:
        self.credentials[(row.user_id, row.kind)] = copy.deepcopy(row)

    async def get_credential(self, user_id: str, kind: str) -> CredentialRow | None:
        return copy.deepcopy(self.credentials.get((user_id, kind)))

    async def list_credentials(self, user_id: str) -> list[CredentialRow]:
        return [copy.deepcopy(r) for (u, _), r in self.credentials.items() if u == user_id]

    async def mark_credential(self, user_id, kind, status, error, now) -> None:
        row = self.credentials.get((user_id, kind))
        if row:
            row.status, row.last_error, row.last_checked_at = status, error, now

    async def delete_credentials(self, user_id: str) -> None:
        for key in [k for k in self.credentials if k[0] == user_id]:
            del self.credentials[key]

    async def delete_credential(self, user_id: str, kind: str) -> None:
        self.credentials.pop((user_id, kind), None)

    async def list_credentials_to_recheck(self, older_than, limit):
        rows = [r for r in self.credentials.values()
                if r.status == "active" and (r.last_checked_at is None or r.last_checked_at < older_than)]
        return [copy.deepcopy(r) for r in rows[:limit]]

    async def get_settings(self, user_id: str) -> TradingSettings:
        return self.settings.get(user_id, TradingSettings())

    async def save_settings(self, user_id: str, settings: TradingSettings) -> None:
        self.settings[user_id] = settings

    async def insert_trade(self, trade: TradeRecord) -> None:
        self.trades.append(copy.deepcopy(trade))

    async def get_trade(self, user_id: str, client_ref: str) -> TradeRecord | None:
        for t in self.trades:
            if t.user_id == user_id and t.client_ref == client_ref:
                return copy.deepcopy(t)
        return None

    async def record_notification_event(self, user_id: str, client_ref: str, event_type: str) -> bool:
        if not hasattr(self, "_notification_events"):
            self._notification_events = set()
        key = (user_id, client_ref, event_type)
        if key in self._notification_events:
            return False
        self._notification_events.add(key)
        return True

    async def update_trade(self, user_id: str, client_ref: str, **changes: Any) -> None:
        for t in self.trades:
            if t.user_id == user_id and t.client_ref == client_ref:
                for k, v in changes.items():
                    setattr(t, k, v)

    async def open_trades(self, user_id: str) -> list[TradeRecord]:
        return [copy.deepcopy(t) for t in self.trades if t.user_id == user_id and t.status in ("pending", "open")]

    async def realized_pnl_since(self, user_id, since, mode) -> float:
        return round(sum(t.profit or 0.0 for t in self.trades
                         if t.user_id == user_id and t.mode == mode and t.status == "settled"
                         and t.settled_at and t.settled_at >= since), 2)

    async def recent_trades(self, user_id, limit, mode=None):
        rows = [t for t in self.trades if t.user_id == user_id and (mode is None or t.mode == mode)]
        return [copy.deepcopy(t) for t in rows[-limit:]][::-1]

    async def trade_stats(self, user_id, since, mode=None):
        rows = [t for t in self.trades if t.user_id == user_id and (mode is None or t.mode == mode) and (since is None or (t.opened_at and t.opened_at >= since))]
        return summarize(rows)

    async def set_bot_state(self, state: BotState) -> None:
        self.states[state.user_id] = copy.deepcopy(state)

    async def get_bot_state(self, user_id):
        return copy.deepcopy(self.states.get(user_id))

    async def list_desired_running(self):
        return [u for u, s in self.states.items() if s.desired_running]

    async def save_balance(self, row: BalanceRow) -> None:
        self.balances[(row.user_id, row.kind)] = copy.deepcopy(row)

    async def get_balances(self, user_id):
        return {k: copy.deepcopy(r) for (u, k), r in self.balances.items() if u == user_id}

    async def audit(self, user_id, event, detail) -> None:
        self.audit_log.append((user_id, event, detail))

    # Strategy Lab & Shadow records
    async def insert_shadow_trade(self, record: ShadowRecord) -> None:
        self.shadow_records.append(copy.deepcopy(record))

    async def update_shadow_trade(self, record_id: str, **changes: Any) -> None:
        for r in self.shadow_records:
            if r.id == record_id:
                for k, v in changes.items():
                    setattr(r, k, v)

    @traced("DATABASE")
    async def list_shadow_trades(self, user_id: str, experiment_id: str | None = None, since: datetime | None = None) -> list[ShadowRecord]:
        rows = [
            copy.deepcopy(r) for r in self.shadow_records
            if r.user_id == user_id
            and (experiment_id is None or r.experiment_id == experiment_id)
            and (since is None or r.entry_timestamp >= since)
        ]
        return rows

    @traced("DATABASE")
    async def save_experiment(self, exp: ExperimentConfig) -> None:
        self.experiments[exp.id] = copy.deepcopy(exp)

    @traced("DATABASE")
    async def get_experiment(self, experiment_id: str) -> ExperimentConfig | None:
        return copy.deepcopy(self.experiments.get(experiment_id))

    @traced("DATABASE")
    async def list_experiments(self) -> list[ExperimentConfig]:
        return [copy.deepcopy(exp) for exp in self.experiments.values()]

    @traced("DATABASE")
    async def get_all_trades_for_stats(self, user_id: str, since: datetime | None = None, experiment_id: str | None = None) -> list[TradeRecord]:
        rows = [
            copy.deepcopy(t) for t in self.trades
            if t.user_id == user_id
            and (since is None or (t.opened_at and t.opened_at >= since))
            and (experiment_id is None or t.meta.get("experiment_id") == experiment_id)
        ]
        return rows

    @traced("DATABASE")
    async def get_lab_baseline(self, user_id, experiment_id=None):
        return self.lab_baselines.get((user_id, experiment_id or ""))

    @traced("DATABASE")
    async def save_lab_baseline(self, user_id, experiment_id, timestamp):
        self.lab_baselines[(user_id, experiment_id or "")] = timestamp

    # Martingale sequence persistence
    async def save_martingale_sequence(self, seq: MartingaleSequenceRecord) -> None:
        self.martingale_sequences[seq.sequence_id] = copy.deepcopy(seq)

    async def get_martingale_sequence(self, sequence_id: str) -> MartingaleSequenceRecord | None:
        seq = self.martingale_sequences.get(sequence_id)
        return copy.deepcopy(seq) if seq else None

    async def get_active_martingale_sequence(self, user_id: str, mode: str | None = None) -> MartingaleSequenceRecord | None:
        active_statuses = {
            MartingaleStatus.INITIAL_TRADE_OPEN,
            MartingaleStatus.RECOVERY_PENDING,
            MartingaleStatus.RECOVERY_TRADE_OPEN,
            MartingaleStatus.SETTLEMENT_UNKNOWN,
            MartingaleStatus.PAUSED,
        }
        for seq in reversed(list(self.martingale_sequences.values())):
            if seq.user_id == user_id and (mode is None or seq.mode == mode) and seq.status in active_statuses:
                return copy.deepcopy(seq)
        return None

    async def update_martingale_sequence(self, sequence_id: str, **changes: Any) -> None:
        seq = self.martingale_sequences.get(sequence_id)
        if seq:
            for k, v in changes.items():
                setattr(seq, k, copy.deepcopy(v) if isinstance(v, (list, dict)) else v)
            if "updated_at" not in changes or changes["updated_at"] is None:
                seq.updated_at = datetime.now(timezone.utc)
