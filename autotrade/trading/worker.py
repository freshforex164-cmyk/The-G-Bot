"""One asyncio task per active user, each with its own broker connection. All errors are handled
inside ``run()``; nothing a worker raises can reach another user's worker."""
from __future__ import annotations

import asyncio
import logging
import copy
import uuid
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Awaitable, Callable

from ..clock import Clock, utc_day_start
from ..errors import (BrokerError, Disconnected, ModeMismatch, RateLimited, SessionExpired, VaultError)
from ..market.feed import SharedMarketFeed
from ..notify import (NullNotifier, Notifier, asset_switched_text, daily_summary_text, failed_text,
                      low_balance_text, opened_text, settled_text, skipped_text)
from ..storage.transient import is_transient
from ..storage.repo import BalanceRow, BotState, Repository, summarize
from ..vault.service import TokenVault
from .broker import BrokerClient, TradeOutcome, account_is_demo, map_exception
from .models import DEMO, LIVE, Decision, MartingaleSequenceRecord, MartingaleStatus, TradeRecord, TradingSettings
from .experiment import ExperimentConfig, ExperimentState, SUPPORTED_EXPIRIES, DEFAULT_EXPIRY
from .shadow import create_shadow_record, evaluate_shadow_outcome
from ..errors import SettingsError
from .risk import RiskManager, RiskState
from .router import display_asset_name, route
from .rotation import scan_and_select_best_asset, select_open_asset
from .strategy import STRATEGIES, MultiAssetStrategy, Strategy
from .mrvc import MRVCDecision, validate_recovery_thesis
from strategy.trade_suitability import TradeSuitabilityEngine, TSEDecision
from strategy.martingale_suitability import MSADecision
from .reselection import evaluate_assets, ready_history, SWITCH_COOLDOWN_SECONDS
from .preparation import CandidateMarketBuffer
from data.candles import Candle, CandleBuilder

log = logging.getLogger("autotrade.worker")

MAX_RECONNECTS = 8
MAX_UNEXPECTED = 3
MAX_PENDING_SIGNALS = 20
SEEN_SIGNAL_IDS = 500
# Every auto-trade (Demo and Real, GBot signal or engine) is placed with this expiry: the 1-minute signal timeframe.
TRADE_EXPIRY_SECONDS = 60
# Pre-order balance read: a slow broker answer must not let the signal expire (the last reading is used instead).
PRE_ORDER_BALANCE_TIMEOUT = 2.5
RECOVERY_MAX_GRACE_SECONDS = 180.0


def _normalize_asset(symbol: str) -> str:
    if not symbol:
        return ""
    s = symbol.strip().upper().replace("/", "").replace("-", "")
    if s.endswith("_OTC"):
        s = s[:-4] + "_otc"
    return s

BALANCE_CACHE_MAX_AGE_SECONDS = 30.0
BALANCE_REFRESH_INTERVAL_SECONDS = 15.0
INACTIVITY_SECONDS = 300
# Periodic reconciliation for unresolved Martingale settlements (bounded backoff)
SETTLEMENT_RECONCILE_BASE_SECONDS = 5.0
SETTLEMENT_RECONCILE_MAX_SECONDS = 60.0
ROTATION_COOLDOWN_SECONDS = 900   # a rotated-away asset is skipped for 15 minutes
ROTATION_NOTIFICATION_THROTTLE_SECONDS = 1800  # max 1 rotation alert per 30 minutes under unchanged conditions
PAYOUT_CHECK_SECONDS = 15
PAYOUT_FLOOR = 80
# Skips that are normal while following every GBot signal: counted in /at_status, no Telegram message (otherwise
# each skipped signal would reach the chat as a buy/sell text, which Auto-Trade mode must not send).
QUIET_SKIPS = frozenset({"payout_below_minimum", "max_concurrent", "cooldown", "duplicate_asset", "duplicate",
                         "signal_expired", "no_verified_setup", "stale_prices"})
# Statuses in which a GBot signal is queued: a reconnect or start-up must not lose the signals that arrive meanwhile.
ACCEPTING = ("starting", "running", "paused_daily_limit", "reconnecting")


class StakeTracker:
    """Stateful stake ladder for one user (in memory; a restart starts again at the base stake).

    fixed: always ``stake``. martingale: after a loss move one step up (stake x multiplier); after a win, or
    a loss on the last step, back to the base stake. A draw keeps the step. An unknown result (timeout) never
    escalates: it resets to the base stake, the lowest exposure. Settings changes and a new UTC day reset it."""

    def __init__(self) -> None:
        self.step = 0
        self.win_streak = 0
        self.loss_streak = 0
        self.asset_losses: dict[str, int] = {}
        self._key: tuple | None = None

    def sync(self, s: TradingSettings, day: object = None) -> None:
        key = (s.stake_mode, s.effective_base_stake, s.martingale_multiplier, s.martingale_max_steps, s.stake, day)
        if key != self._key:
            self._key, self.step = key, 0

    def stake_for(self, s: TradingSettings) -> float:
        return s.ladder_stake(self.step)

    def reset_asset_losses(self, asset: str | None = None) -> None:
        if asset is None:
            self.asset_losses.clear()
        else:
            self.asset_losses.pop(asset, None)

    def record(self, s: TradingSettings, outcome: str | None, asset: str | None = None) -> bool:
        """Record trade outcome. Returns True when a loss-sequence asset switch should trigger."""
        if outcome == "win":
            self.win_streak, self.loss_streak, self.step = self.win_streak + 1, 0, 0
            if asset:
                self.asset_losses[asset] = 0
            return False
        if outcome == "loss":
            self.win_streak, self.loss_streak = 0, self.loss_streak + 1
            if s.stake_mode == "martingale":
                if self.step >= 2:
                    self.step = 0
                    if asset:
                        self.asset_losses[asset] = 0
                    return True
                self.step += 1
                return False
            self.step = 0
            if asset:
                count = self.asset_losses.get(asset, 0) + 1
                self.asset_losses[asset] = count
                if count >= 3:
                    return True
            return False
        if outcome == "draw":
            if s.stake_mode != "martingale":
                self.step = 0
            return False
        if outcome == "unknown":
            # Bounded reconciliation / unknown outcome: preserve current step without resetting or escalating
            return False
        self.step = 0
        return False


class WorkerStatus(str, Enum):
    STARTING = "starting"
    RUNNING = "running"
    PAUSED = "paused_daily_limit"
    RECONNECTING = "reconnecting"
    DRAINING = "draining"
    STOPPED = "stopped"
    REAUTH_REQUIRED = "reauth_required"
    ERROR = "error"


def compute_profit(outcome: TradeOutcome, stake: float, payout: int | None) -> float | None:
    if outcome.result == "loss":
        return round(-stake, 2)
    if outcome.result == "draw":
        return 0.0
    if outcome.result == "win":
        if outcome.profit is not None and outcome.profit > 0:
            return round(outcome.profit, 2)
        return round(stake * (payout or 0) / 100, 2)
    return None


class UserWorker:
    def __init__(self, user_id: str, *, repo: Repository, vault: TokenVault, feed: SharedMarketFeed,
                 broker_factory: Callable[[str], BrokerClient], risk: RiskManager, clock: Clock,
                 is_halted: Callable[[], bool] = lambda: False,
                 strategies: dict[str, Callable[[], Strategy]] | None = None,
                 reconnect_base: float = 2.0, notifier: Notifier | None = None,
                 on_session_expired: Callable[[str, str, str], Awaitable[None]] | None = None,
                 adopt: Callable[[str], Awaitable[BrokerClient | None]] | None = None, token_service: Any | None = None):
        self.user_id = user_id
        self._repo, self._vault, self._feed = repo, vault, feed
        self._factory, self._risk, self._clock = broker_factory, risk, clock
        self._is_halted = is_halted
        self._strategies = strategies or STRATEGIES
        self._reconnect_base = reconnect_base
        self._notifier = notifier or NullNotifier()
        self._on_session_expired = on_session_expired
        self._adopt = adopt          # first session reuses the pooled connection from the start-up check
        if token_service is not None:
            self._token_service = token_service
        else:
            token_repo = getattr(self._repo, "token_repo", None)
            if token_repo is None:
                from tokens.repository import InMemoryTokenRepository
                token_repo = InMemoryTokenRepository()
            from tokens.service import TokenService
            self._token_service = TokenService(token_repo)
        self._execution_lock = asyncio.Lock()
        self._martingale_active = False
        self._sequence: dict | None = None
        self._recovery_pending: tuple[Decision, dict] | None = None
        self._recovery_retry_at = 0.0
        self._last_reselection_switch = float("-inf")
        self._selection_idle = False
        self._selection_after = None
        self._warm_history: dict = {}
        self._market_buffer = CandidateMarketBuffer()
        self._tse = TradeSuitabilityEngine()
        self._intelligence_task: asyncio.Task | None = None
        self._intelligence_lock = asyncio.Lock()
        self.last_intelligence: dict = {}
        self._broker: BrokerClient | None = None
        self.settings = TradingSettings()
        self.status = WorkerStatus.STARTING
        self.last_error: str | None = None
        self.last_reject: str | None = None
        self.desired = True
        self.experiment: ExperimentConfig | None = None
        self.experiment_state: ExperimentState | None = None
        self._stop = asyncio.Event()
        self._drain_on_stop = True
        self._last_trade_at: float | None = None
        self._trackers: dict[str, asyncio.Task] = {}
        self._client_is_demo = True
        self._pending: deque[Decision] = deque(maxlen=MAX_PENDING_SIGNALS)
        self._seen: deque[str] = deque(maxlen=SEEN_SIGNAL_IDS)
        self._wake: asyncio.Event | None = None
        self.balance: float | None = None
        self.balance_kind: str | None = None
        self.balance_at: datetime | None = None
        self.balance_at_monotonic: float | None = None
        self._max_balance_cache_age: float = BALANCE_CACHE_MAX_AGE_SECONDS
        self._balance_refresh_interval: float = BALANCE_REFRESH_INTERVAL_SECONDS
        self._last_balance_error: str | None = None
        self._balance_lock = asyncio.Lock()
        self._balance_refresh_task: asyncio.Task | None = None
        self._settled_refs: set[str] = set()
        self._notified_events: set[tuple[str, str, str]] = set()
        self.signals_received = 0
        self.stakes = StakeTracker()
        self.last_route: dict | None = None
        self._summary_day: datetime | None = None     # UTC day of the last settled trade
        self._summaries_sent: set[tuple] = set()
        self._open_stakes: dict[str, float] = {}
        self._open_until: dict[str, float] = {}       # ref -> monotonic time its expiry passes
        self.skipped: dict[str, int] = {}             # reason -> signals skipped since start
        self._selected_asset: str | None = None
        self._rotation_pending: tuple[str, str, str] | None = None
        self._rotation_retry_at = 0.0
        self.rotation: dict | None = None
        self._idle_since = self._clock.monotonic()
        self._cooldown: dict[str, float] = {}         # symbol -> monotonic time it may be traded again
        self._last_rotation_alert_time: float = float("-inf")
        self._last_rotation_alert_asset: str | None = None
        self._last_rotation_alert_reason: str | None = None
        self._payout_checked_at = self._clock.monotonic()
        self._low_payout_count: int = 0
        self._low_payout_since: float | None = None
        self._alerted_reason: str | None = None       # actionable skip already told to the user
        self.last_execution_attempt: str | None = None
        self.last_broker_response: str | None = None
        self.last_execution_asset: str | None = None
        self._settlement_reconcile_lock = asyncio.Lock()
        self._settlement_reconcile_base: float = SETTLEMENT_RECONCILE_BASE_SECONDS
        self._settlement_reconcile_max: float = SETTLEMENT_RECONCILE_MAX_SECONDS
        self._settlement_reconcile_next_at: float = 0.0
        self._settlement_reconcile_attempts: dict[str, int] = {}

    # -- control ------------------------------------------------------------------------------

    @property
    def token_service(self) -> Any:
        return self._token_service

    async def reconcile_pending_reservations(self) -> None:
        """Reconcile any pending reservations after a worker restart or network interruption."""
        try:
            pending = await self._token_service.list_pending_reservations(self.user_id)
            if not pending:
                return
            trades = await self._repo.get_all_trades_for_stats(self.user_id)
            seq_to_trade = {
                t.meta.get("sequence_id"): t
                for t in trades
                if t.meta and t.meta.get("sequence_id")
            }
            for res in pending:
                trade = seq_to_trade.get(res.sequence_id)
                if trade:
                    if trade.status in ("open", "settled"):
                        log.info("Reconciling accepted trade %s for sequence %s -> finalizing reservation", trade.client_ref, res.sequence_id)
                        await self._token_service.finalize_reservation(
                            res.sequence_id,
                            meta={"reconciled_at_startup": True, "broker_trade_id": trade.broker_trade_id, "ref": trade.client_ref}
                        )
                    elif trade.status == "failed":
                        log.info("Reconciling failed trade %s for sequence %s -> releasing reservation", trade.client_ref, res.sequence_id)
                        await self._token_service.release_reservation(
                            res.sequence_id,
                            reason="reconciled_failed_trade",
                            meta={"reconciled_at_startup": True, "ref": trade.client_ref}
                        )
        except Exception as exc:
            log.warning("Failed to reconcile pending reservations for user %s: %s", self.user_id, exc)

    def get_cached_balance(
        self,
        expected_mode: str | None = None,
        max_age: float | None = None,
    ) -> float | None:
        """Return cached balance if valid, fresh, and matching expected account mode.

        Returns None if missing, negative, mismatched account kind, or stale.
        """
        if max_age is None:
            max_age = self._max_balance_cache_age
        if self.balance is None or self.balance < 0:
            return None
        if self.balance_at_monotonic is None:
            return None
        expected_kind = "demo" if (expected_mode == "demo" if expected_mode else self._client_is_demo) else "real"
        if self.balance_kind != expected_kind:
            log.warning("user %s: balance cache account kind mismatch (cached=%s, expected=%s)",
                        self.user_id, self.balance_kind, expected_kind)
            return None
        age = self._clock.monotonic() - self.balance_at_monotonic
        if age > max_age:
            log.warning("user %s: balance cache expired (age=%.1fs > max=%.1fs)",
                        self.user_id, age, max_age)
            return None
        return self.balance

    def invalidate_balance_cache(self) -> None:
        """Invalidate the balance cache on account switch, reconnect, or session expiration."""
        self.balance = None
        self.balance_kind = None
        self.balance_at = None
        self.balance_at_monotonic = None

    def _spawn_balance_refresh(self, broker: BrokerClient | None = None) -> None:
        """Schedule a background balance refresh outside the critical order path."""
        target_broker = broker or self._broker
        if target_broker is None or self._stop.is_set():
            return
        if self._balance_refresh_task is not None and not self._balance_refresh_task.done():
            return
        self._balance_refresh_task = asyncio.create_task(
            self._refresh_balance(target_broker),
            name=f"balance-refresh-{self.user_id}"
        )

    @property
    def sequence_protected(self) -> bool:
        if self._sequence is not None:
            status = getattr(self._sequence, "status", None) or (self._sequence.get("status") if isinstance(self._sequence, dict) else None)
            terminal_statuses = (
                MartingaleStatus.COMPLETED_SUCCESS,
                MartingaleStatus.COMPLETED_LOSS,
                MartingaleStatus.IDLE,
                "completed_success",
                "entire_sequence_lost",
                "expired",
                "mrvc_invalidated",
            )
            if status in terminal_statuses:
                return False
            return True
        return (
            self._martingale_active
            or self.stakes.step > 0
            or (self._recovery_pending is not None)
        )

    @property
    def is_rotation_locked(self) -> bool:
        """Check whether an open broker trade, active Martingale sequence, pending recovery,
        unresolved settlement, or sequence asset lock forbids an asset switch."""
        if self.sequence_protected:
            return True
        if bool(self._trackers) or bool(self._open_stakes) or (self._recovery_pending is not None):
            return True
        if self._sequence is not None:
            status = getattr(self._sequence, "status", None)
            terminal_statuses = (
                MartingaleStatus.COMPLETED_SUCCESS,
                MartingaleStatus.COMPLETED_LOSS,
                "completed_success",
                "entire_sequence_lost",
                "expired",
                "mrvc_invalidated",
            )
            if status not in terminal_statuses:
                return True
        return False

    def assert_configuration_change(self, s: TradingSettings) -> None:
        if self.sequence_protected and s != self.settings:
            seq = self._sequence
            asset = (getattr(seq, "asset", None) or (seq.get("asset") if isinstance(seq, dict) else None)) if seq else (self._selected_asset or "active asset")
            step = (getattr(seq, "current_step", None) or (seq.get("step") if isinstance(seq, dict) else None)) if seq else self.stakes.step
            status = (getattr(seq, "status", None) or (seq.get("status") if isinstance(seq, dict) else None)) if seq else "active"
            raise SettingsError(
                f"Cannot modify configuration: Martingale sequence is active on {asset} (step {step}, status {status}). "
                "Wait for the sequence to complete or stop trading before changing settings."
            )
        if self._execution_lock.locked() and s != self.settings:
            raise SettingsError("An execution or asset decision is in progress; retry the setting change shortly.")
        if self.experiment and s.mode != DEMO:
            raise SettingsError("Stop the Demo experiment before changing account mode.")

    def set_experiment(self, exp: ExperimentConfig | None) -> None:
        if self.sequence_protected and exp != self.experiment:
            raise SettingsError("An unresolved Martingale sequence owns its experiment; stop trading before changing experiments.")
        if exp is not None:
            if self.settings.mode != DEMO or (self._client_is_demo is False):
                raise SettingsError("Experimental trading requires a verified Demo account.")
            self.experiment = exp
            self.experiment_state = ExperimentState(exp)
        else:
            self.experiment = None
            self.experiment_state = None

    def get_experiment(self) -> ExperimentConfig | None:
        return self.experiment

    def get_experiment_state(self) -> ExperimentState | None:
        return self.experiment_state

    def request_stop(self, drain: bool = True) -> None:
        self.desired = False
        self._drain_on_stop = drain
        self._stop.set()
        if self._sequence and isinstance(self._sequence, MartingaleSequenceRecord):
            if self._sequence.status != MartingaleStatus.SETTLEMENT_UNKNOWN:
                self._sequence.status = MartingaleStatus.PAUSED
                self._sequence.recovery_pending = True
                try:
                    asyncio.create_task(self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=MartingaleStatus.PAUSED,
                        recovery_pending=True,
                        updated_at=self._clock.utcnow(),
                    ))
                except Exception:
                    pass

    def apply_settings(self, s: TradingSettings) -> None:
        self.assert_configuration_change(s)
        previous = self.settings
        if previous.mode != s.mode:
            self.invalidate_balance_cache()
        if s.stake_mode != "martingale" and previous.stake_mode == "martingale":
            if self._sequence and isinstance(self._sequence, MartingaleSequenceRecord):
                terminal_statuses = (MartingaleStatus.COMPLETED_SUCCESS, MartingaleStatus.COMPLETED_LOSS, "expired", "mrvc_invalidated")
                if self._sequence.status not in terminal_statuses:
                    self._sequence.status = MartingaleStatus.PAUSED
                    self._sequence.recovery_pending = True
                    try:
                        asyncio.create_task(self._repo.update_martingale_sequence(
                            self._sequence.sequence_id,
                            status=MartingaleStatus.PAUSED,
                            recovery_pending=True,
                            updated_at=self._clock.utcnow(),
                        ))
                    except Exception:
                        pass
            self._sequence = None
            self._martingale_active = False
            self.stakes.step = 0
            self._recovery_pending = None
        if (previous.symbol_otc, previous.mode, previous.stake_mode, previous.effective_base_stake) != (
                s.symbol_otc, s.mode, s.stake_mode, s.effective_base_stake):
            self._rotation_pending = self.rotation = None
            self._selected_asset = s.symbol_otc if previous.symbol_otc != s.symbol_otc else self._selected_asset
            self.stakes.step = 0
            self.stakes.reset_asset_losses()
            self._pending.clear()
            self._idle_since = self._clock.monotonic()
            self._low_payout_count = 0
            self._low_payout_since = None
        self.settings = s
        if previous.symbol_otc != s.symbol_otc:
            self._selection_idle = False
            self._selection_after = self._clock.utcnow()
        if self._wake is not None:
            self._wake.set()

    def acknowledge_rotation(self, asset: str) -> bool:
        change = self.rotation
        if change is None or change['asset'] != asset or self.settings.symbol_otc != asset:
            return False
        self.rotation = None
        self._idle_since = self._clock.monotonic()
        if not change.get('alerted'):
            text = asset_switched_text(old_asset=change['old_name'], new_asset=display_asset_name(asset),
                                       payout=change['payout'])
            if change['reason'] != 'loss':
                text = text.replace('Loss limit reached', {'win': 'Martingale cycle completed',
                                                           'payout': 'Payout dropped below 80%'}.get(
                                        change['reason'], '5-minute inactivity limit reached'))
            self._alert(text)
        if self._wake is not None:
            self._wake.set()
        return True

    @property
    def open_count(self) -> int:
        return len(self._trackers)

    def live_open_count(self, now: float | None = None) -> int:
        """Open trades whose expiry has not passed yet (the rest only wait for the broker's result)."""
        t = self._clock.monotonic() if now is None else now
        return sum(1 for ref in self._trackers if self._open_until.get(ref, float("inf")) > t)

    def _is_asset_authorized(self, asset: str, authorized_asset: str | None) -> bool:
        if not authorized_asset:
            return True
        return _normalize_asset(asset) == _normalize_asset(authorized_asset)

    async def _record_notification_event(self, client_ref: str, event_type: str) -> bool:
        if not client_ref:
            return True
        key = (self.user_id, client_ref, event_type)
        if key in self._notified_events:
            return False
        try:
            recorded = await self._repo.record_notification_event(self.user_id, client_ref, event_type)
            if not recorded:
                self._notified_events.add(key)
                return False
        except Exception:
            pass
        self._notified_events.add(key)
        return True

    def snapshot(self) -> dict:
        return {"status": self.status.value, "last_error": self.last_error, "last_skip_reason": self.last_reject,
                "open_trades": self.open_count, "follow_signals": self.settings.follow_signals,
                "signals_received": self.signals_received,
                "balance": self.balance, "balance_account": self.balance_kind,
                "balance_at": self.balance_at.isoformat() if self.balance_at else None,
                "last_route": self.last_route, "stake_step": self.stakes.step,
                "win_streak": self.stakes.win_streak, "skipped": dict(self.skipped),
                "sequence": dict(self._sequence) if self._sequence else None,
                "intelligence": dict(self.last_intelligence),
                "last_execution_attempt": self.last_execution_attempt,
                "last_broker_response": self.last_broker_response,
                "last_execution_asset": self.last_execution_asset,
                "execution_connected": bool(self._broker is not None and self.status == WorkerStatus.RUNNING),
                "market_data_connected": bool(self._feed is not None and self._feed.status().get("market_data_ready", False)),
                "unresolved_trade": {
                    "sequence_id": self._sequence.sequence_id,
                    "step": self._sequence.current_step,
                    "status": self._sequence.status.value if hasattr(self._sequence.status, "value") else str(self._sequence.status),
                    "asset": self._sequence.asset,
                } if (self._sequence and getattr(self._sequence, "status", None) == MartingaleStatus.SETTLEMENT_UNKNOWN) else None}

    @property
    def follows_signals(self) -> bool:
        """On GBot's "who is auto-trading" list: running (or about to) and placing GBot signals."""
        return self.desired and self.settings.follow_signals and self.status in (
            WorkerStatus.STARTING, WorkerStatus.RUNNING, WorkerStatus.PAUSED, WorkerStatus.RECONNECTING)

    async def refresh_balance_now(self) -> float | None:
        """Fresh balance from the live connection (None when not connected right now)."""
        broker = self._broker
        if broker is None:
            return None
        return await self._refresh_balance(broker)

    def submit_signal(self, d: Decision) -> str:
        """Queue a GBot signal for this user. Returns 'queued' or why it was ignored."""
        if not self.desired or self.status.value not in ACCEPTING:
            return "not_running"
        if not self.settings.follow_signals:
            return "follow_signals_off"
        if d.signal_id and d.signal_id in self._seen:
            return "duplicate"
        if self._expired(d):
            return "expired"

        # Strict user-specific asset authorization at ingestion
        recovery = d.meta.get("martingale_recovery") is True
        if recovery and self._sequence:
            rec_asset = getattr(self._sequence, "asset", None) or (self._sequence.get("asset") if isinstance(self._sequence, dict) else None)
            if rec_asset and not self._is_asset_authorized(d.asset, rec_asset):
                self._note("asset_mismatch")
                return "rejected_asset_mismatch"
        elif self._selected_asset is not None and not recovery:
            authorized = {self._selected_asset}
            if self.settings.symbol_otc:
                authorized.add(self.settings.symbol_otc)
            if not any(self._is_asset_authorized(d.asset, a) for a in authorized if a):
                self._note("asset_mismatch")
                return "rejected_asset_mismatch"

        if d.signal_id:
            self._seen.append(d.signal_id)
        if "signal_received_mono" not in d.meta:
            d.meta["signal_received_mono"] = self._clock.monotonic()
        if "decision_done_mono" not in d.meta:
            d.meta["decision_done_mono"] = self._clock.monotonic()
        self.signals_received += 1
        active_target = self._selected_asset or self.settings.symbol_otc
        if self._is_asset_authorized(d.asset, active_target):
            self._idle_since = self._clock.monotonic()
        self._pending.append(d)
        if self._wake is not None:
            self._wake.set()
        return "queued"

    def _expired(self, d: Decision) -> bool:
        if d.valid_until is None:
            return False
        until = d.valid_until if d.valid_until.tzinfo else d.valid_until.replace(tzinfo=timezone.utc)
        return self._clock.utcnow() >= until

    # -- main loop ----------------------------------------------------------------------------
    async def run(self) -> None:
        reconnects = unexpected = 0
        try:
            while not self._stop.is_set():
                try:
                    self.settings = await self._repo.get_settings(self.user_id)
                except Exception as exc:
                    if not is_transient(exc):
                        raise
                    self.last_error = type(exc).__name__
                    log.warning("settings read interrupted for user %s (%s)", self.user_id, self.last_error)
                    await self._sleep(self._reconnect_base)
                    continue
                s = self.settings
                kind = "demo" if s.mode == DEMO else "real"
                factory = self._strategies[s.strategy]
                strategy = (MultiAssetStrategy(factory) if not s.follow_signals and s.route_assets
                            else factory())
                broker: BrokerClient | None = None
                try:
                    self.status = WorkerStatus.STARTING
                    ssid = await self._vault.get(self.user_id, kind)
                    if ssid is None:
                        raise SessionExpired("no active token")
                    adopt, self._adopt = self._adopt, None
                    if adopt is not None:
                        try:
                            broker = await adopt(kind)
                        except Exception:
                            broker = None
                    if broker is None:
                        broker = self._factory(ssid)
                        await broker.connect()
                    self._client_is_demo = await account_is_demo(broker, ssid)
                    if self._client_is_demo != (s.mode == DEMO):
                        raise ModeMismatch("connected account type does not match the selected mode")
                    reconnects = unexpected = 0
                    self.status = WorkerStatus.RUNNING
                    await self._persist()
                    await self._session(broker, strategy, s)
                except SessionExpired as exc:
                    await self._session_expired_now(kind, str(exc))
                    await self._finish(WorkerStatus.REAUTH_REQUIRED, str(exc))
                    return
                except VaultError:
                    await self._session_expired_now(kind, "token cannot be decrypted")
                    await self._finish(WorkerStatus.REAUTH_REQUIRED, "token cannot be decrypted")
                    return
                except ModeMismatch as exc:
                    await self._finish(WorkerStatus.ERROR, str(exc))
                    return
                except (RateLimited, Disconnected, BrokerError) as exc:
                    reconnects += 1
                    self.last_error = type(exc).__name__
                    if reconnects > MAX_RECONNECTS:
                        await self._finish(WorkerStatus.ERROR, f"gave up after {MAX_RECONNECTS} reconnects")
                        return
                    self.status = WorkerStatus.RECONNECTING
                    await self._persist()
                    wait = max(getattr(exc, "retry_after", 0.0), min(self._reconnect_base * 2 ** (reconnects - 1), 60.0))
                    await self._sleep(wait)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    unexpected += 1
                    self.last_error = type(exc).__name__
                    log.exception("unexpected worker error for user %s", self.user_id)
                    if unexpected >= MAX_UNEXPECTED:
                        await self._finish(WorkerStatus.ERROR, f"unexpected error: {type(exc).__name__}")
                        return
                    await self._sleep(self._reconnect_base)
                finally:
                    if self._intelligence_task is not None:
                        self._intelligence_task.cancel()
                        await asyncio.gather(self._intelligence_task, return_exceptions=True)
                        self._intelligence_task = None
                    for t in list(self._trackers.values()):
                        t.cancel()
                    await asyncio.gather(*self._trackers.values(), return_exceptions=True)
                    self._trackers.clear()
                    if broker is not None:
                        await asyncio.shield(broker.close())
            self.status = WorkerStatus.STOPPED
            await self._persist()
            await self._daily_summary(utc_day_start(self._clock.utcnow()), self.settings.mode, "stop")
        except asyncio.CancelledError:
            self.status = WorkerStatus.STOPPED
            await self._persist()
            raise

    async def _session_expired_now(self, kind: str, reason: str) -> None:
        """Mark the session expired and prompt /at_login (the manager de-duplicates the prompt)."""
        if self._on_session_expired is not None:
            try:
                await self._on_session_expired(self.user_id, kind, reason)
                return
            except Exception:
                log.info("re-login prompt failed for user %s", self.user_id)
        self.invalidate_balance_cache()
        await self._vault.mark_expired(self.user_id, kind, reason)

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass

    async def _finish(self, status: WorkerStatus, error: str) -> None:
        self.status, self.last_error, self.desired = status, error, False
        await self._persist()

    async def _persist(self) -> None:
        try:
            await self._repo.set_bot_state(BotState(
                self.user_id, self.desired, self.status.value, self.last_error, self._clock.utcnow()))
        except Exception:
            log.warning("could not persist bot state for user %s", self.user_id)

    # -- one connected session ----------------------------------------------------------------
    async def _session(self, broker: BrokerClient, strategy: Strategy, s0: TradingSettings) -> None:
        follow = s0.follow_signals
        cur_active = self._selected_asset or s0.symbol_otc
        req_syms = [cur_active]
        if not follow:
            for sym in strategy.required_symbols(s0):
                if sym not in req_syms:
                    req_syms.append(sym)
        symbols = tuple(req_syms)
        self._broker = broker
        await self._adopt_open_trades(broker, s0.mode)
        await self._restore_martingale_sequence(broker, s0.mode)
        await self._refresh_balance(broker)
        await self.reconcile_pending_reservations()
        if symbols:
            await self._feed.acquire(symbols)
            ev = self._feed.register()
        else:
            ev = asyncio.Event()      # woken by submit_signal()
        self._wake = ev
        if self._pending:
            ev.set()
        try:
            while not self._stop.is_set():
                s = self.settings
                if self._recovery_pending and not self._trackers and self._clock.monotonic() >= self._recovery_retry_at:
                    await self._process_recovery(broker)
                if (
                    not self._trackers
                    and not self._recovery_pending
                    and self._clock.monotonic() >= self._settlement_reconcile_next_at
                ):
                    await self._reconcile_settlement_unknown(broker)
                if self._recovery_pending and not self._trackers and self._clock.monotonic() >= self._recovery_retry_at:
                    await self._process_recovery(broker)
                if self.is_rotation_locked:
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                elif not self._is_halted() and self.status == WorkerStatus.RUNNING:
                    if not self._rotation_pending and self._clock.monotonic() - self._idle_since >= INACTIVITY_SECONDS:
                        old = self._selected_asset or s.symbol_otc
                        self._rotation_pending = (old, display_asset_name(old), 'idle')
                    if not self._rotation_pending:
                        await self._check_payout_floor(broker, s)
                    if self._rotation_pending and self._clock.monotonic() >= self._rotation_retry_at:
                        await self._rotate_asset(broker, *self._rotation_pending)
                        s = self.settings
                if self._rotation_pending:
                    # Yield while a switch is pending; a bare continue starves the event loop.
                    await asyncio.sleep(0.05)   # keep queued signals; just let other tasks run
                    continue
                if (
                    self.balance_at_monotonic is None
                    or self._clock.monotonic() - self.balance_at_monotonic >= self._max_balance_cache_age
                ):
                    await self._refresh_balance(broker)
                elif self._clock.monotonic() - self.balance_at_monotonic >= self._balance_refresh_interval:
                    self._spawn_balance_refresh(broker)
                if s.mode != s0.mode or s.strategy != s0.strategy or s.follow_signals != follow:
                    await self._drain(broker)
                    return  # only account/strategy changes reconnect
                cur_active = self._selected_asset or s.symbol_otc
                wanted_syms = [cur_active]
                if not follow:
                    for sym in strategy.required_symbols(s):
                        if sym not in wanted_syms:
                            wanted_syms.append(sym)
                new_symbols = tuple(wanted_syms)
                if new_symbols != symbols:
                    if not follow:
                        factory = self._strategies[s.strategy]
                        strategy = MultiAssetStrategy(factory) if s.route_assets else factory()
                        seed = getattr(strategy, "seed_history", None)
                        if callable(seed) and s.symbol_otc in self._warm_history:
                            seed(s.symbol_otc, self._warm_history.pop(s.symbol_otc))
                    await self._feed.acquire(new_symbols)
                    await self._feed.release(symbols)
                    symbols = new_symbols
                    if not follow and self.rotation:
                        self.acknowledge_rotation(self.rotation['asset'])
                try:
                    wake = getattr(strategy, "next_wake_seconds", None)
                    timeout = 1.0 if follow or not callable(wake) else min(1.0, wake())
                    if self._sequence and getattr(self._sequence, "status", None) == MartingaleStatus.SETTLEMENT_UNKNOWN:
                        rem = max(0.05, self._settlement_reconcile_next_at - self._clock.monotonic())
                        timeout = min(timeout, rem)
                    await asyncio.wait_for(ev.wait(), timeout=timeout)
                except asyncio.TimeoutError:
                    pass
                ev.clear()
                s = self.settings
                if s.mode != s0.mode or s.strategy != s0.strategy or s.follow_signals != follow or \
                        (not follow and strategy.required_symbols(s) != symbols):
                    continue  # apply a mode change through the existing drain/reconnect path
                try:
                    if not await broker.is_alive():
                        raise Disconnected("connection is not receiving data")
                    if self._rotation_pending and self._clock.monotonic() >= self._rotation_retry_at:
                        await self._rotate_asset(broker, *self._rotation_pending)
                        s = self.settings
                    if self._rotation_pending:
                        await asyncio.sleep(0.05)
                        continue
                    if follow:
                        batch: list[Decision] = []
                        while self._pending and not self._stop.is_set():
                            d = self._pending.popleft()
                            if self._expired(d):
                                self._note("signal_expired")
                                self._alert_skip(d, "signal_expired")
                                continue
                            batch.append(d)
                        if batch:
                            if (
                                self.balance_at_monotonic is None
                                or self._clock.monotonic() - self.balance_at_monotonic >= self._max_balance_cache_age
                            ):
                                await self._refresh_balance(broker)
                            await self._route_and_trade(broker, batch, s, pushed=True)
                        continue
                    ticks = {sym: self._feed.latest(sym) for sym in symbols}
                    active_sym = self._selected_asset or s.symbol_otc
                    active_tick = ticks.get(active_sym)
                    if active_tick is None or self._feed.age(active_sym) > 15.0:
                        self._note("feed_waiting_ticks")
                        continue
                    many = getattr(strategy, "on_tick_all", None)
                    if callable(many):
                        found = many(ticks, s)
                        if found:
                            await self._route_and_trade(broker, found, s)
                        continue
                    decision = strategy.on_tick(ticks, s)
                    if decision is not None:
                        await self._try_trade(broker, decision, s, symbols)
                except Exception as exc:
                    if isinstance(exc, (BrokerError, Disconnected, RateLimited, SessionExpired)) or not is_transient(exc):
                        raise
                    self.last_error = type(exc).__name__
                    log.warning("tick interrupted for user %s (%s); next tick will retry reads", self.user_id, self.last_error)
                    await self._sleep(self._reconnect_base)
            if self._drain_on_stop:
                await self._drain(broker)
        finally:
            self.invalidate_balance_cache()
            self._wake = None
            self._broker = None
            if symbols:
                self._feed.unregister(ev)
                await self._feed.release(symbols)

    async def _refresh_balance(self, broker: BrokerClient) -> float | None:
        """Best effort: updates balance cache and persists. Failures fail safely without updating timestamps."""
        fn = getattr(broker, "balance", None)
        if not callable(fn):
            return self.balance
        async with self._balance_lock:
            try:
                value = await asyncio.wait_for(fn(), timeout=5.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_balance_error = type(exc).__name__
                return None
            if value is None or float(value) < 0:      # the library reports -1 when unknown
                return None
            self.balance = round(float(value), 2)
            self.balance_kind = "demo" if self._client_is_demo else "real"
            self.balance_at = self._clock.utcnow()
            self.balance_at_monotonic = self._clock.monotonic()
            self._last_balance_error = None
            try:
                await self._repo.save_balance(BalanceRow(self.user_id, self.balance_kind, self.balance, self.balance_at))
            except Exception:
                log.warning("could not persist balance for user %s", self.user_id)
            return self.balance

    # -- alerts (best effort) -----------------------------------------------------------------
    @staticmethod
    def _asset_name(d: Decision) -> str:
        return str(d.meta.get("asset_name") or d.asset)

    def _alert(self, text: str, *, key: str | None = None, reply_to: str | None = None) -> None:
        """Queue a Telegram alert (never waits). ``key`` names the message so a later one can reply to it:
        the settlement is threaded under its TRADE OPENED message."""
        try:
            if key is None and reply_to is None:
                self._notifier.send(self.user_id, text)
            else:
                try:
                    self._notifier.send(self.user_id, text, key=key, reply_to=reply_to)
                except TypeError:          # a notifier without threading support
                    self._notifier.send(self.user_id, text)
        except Exception:
            log.info("trade alert failed for user %s", self.user_id)

    def _alert_rotation(self, text: str, *, asset: str, reason: str) -> bool:
        """Send a rotation alert subject to 30-minute de-spamming under unchanged market conditions.
        Returns True if sent, False if throttled."""
        now = self._clock.monotonic()
        is_same_condition = (
            asset == self._last_rotation_alert_asset
            and reason == self._last_rotation_alert_reason
        )
        if is_same_condition and (now - self._last_rotation_alert_time < ROTATION_NOTIFICATION_THROTTLE_SECONDS):
            log.info(
                "Suppressed repeated rotation notification for user %s (asset=%s, reason=%s, elapsed=%.1fs < %ss)",
                self.user_id, asset, reason, now - self._last_rotation_alert_time, ROTATION_NOTIFICATION_THROTTLE_SECONDS
            )
            return False

        self._last_rotation_alert_time = now
        self._last_rotation_alert_asset = asset
        self._last_rotation_alert_reason = reason
        self._alert(text)
        return True

    def _alert_skip(self, d: Decision, reason: str, *, payout: int | None = None,
                    routed: tuple[Decision, int] | None = None) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1
        if reason in QUIET_SKIPS:
            return
        if reason == self._alerted_reason:     # told once; again only after a trade was placed
            return
        self._alerted_reason = reason
        if d.signal_id:          # only GBot signals: the user would otherwise hear nothing about them
            self._alert(skipped_text(asset=self._asset_name(d), direction=d.direction, reason=reason,
                                     setup=d.reason or "", payout=payout,
                                     routed_to=self._asset_name(routed[0]) if routed else None,
                                     routed_payout=routed[1] if routed else None))

    # -- payout routing -----------------------------------------------------------------------
    async def _payouts(self, broker: BrokerClient, assets: list[str]) -> dict[str, int | None]:
        """Live payouts: the shared feed first (cached, no new socket), then this user's own connection."""
        wanted = list(dict.fromkeys(assets))
        got: dict[str, int | None] = {}
        reader = getattr(self._feed, "payouts", None)
        if callable(reader):
            try:
                got.update(await reader(wanted))
            except Exception:
                pass
        missing = [a for a in wanted if got.get(a) is None]
        batch = getattr(broker, "payouts", None)
        if missing and callable(batch) and len(missing) > 1:
            try:
                got.update(await asyncio.wait_for(batch(missing), timeout=6.0))
            except (BrokerError, asyncio.TimeoutError):
                pass
            missing = [a for a in wanted if got.get(a) is None]
        for a in missing:
            try:
                got[a] = await broker.payout(a)
            except BrokerError:
                got[a] = None
        return got

    async def _route_and_trade(self, broker: BrokerClient, decisions: list[Decision], s: TradingSettings,
                               *, pushed: bool = False) -> None:
        """Evaluate every candidate that has its own setup, drop those under the minimum payout and place
        the best ones first. A low-payout setup is never moved onto another asset."""
        payouts = await self._payouts(broker, [d.asset for d in decisions])
        res = route(decisions, payouts, s.min_payout)
        best = res.best
        self.last_route = {
            "candidates": [{"asset": d.asset, "payout": payouts.get(d.asset)} for d in decisions][:10],
            "chosen": best[0].asset if best else None, "payout": best[1] if best else None,
            "min_payout": s.min_payout}
        for d, reason, p in res.rejected:
            self._note(reason)
            self._alert_skip(d, reason, payout=p, routed=best if reason == "payout_below_minimum" else None)
        for d, p in res.ranked:
            if self._stop.is_set():
                break
            await self._try_trade(broker, d, s, (d.asset,) if not pushed else (), pushed=pushed, payout=p)

    async def _drain(self, broker: BrokerClient) -> None:
        """Let open trades settle so their results are logged before the connection closes."""
        if not self._trackers:
            return
        self.status = WorkerStatus.DRAINING
        await self._persist()
        longest = max((self.settings.expiry_seconds, 60)) + 60
        await asyncio.wait(list(self._trackers.values()), timeout=longest)

    def _note(self, reason: str) -> None:
        if reason != self.last_reject:
            log.info("user %s: order skipped (%s)", self.user_id, reason)
        self.last_reject = reason

    async def _try_trade(self, broker: BrokerClient, d: Decision, s: TradingSettings, symbols: tuple[str, ...],
                         *, pushed: bool = False, payout: int | None = None) -> None:
        async with self._execution_lock:
            if self.status == WorkerStatus.PAUSED:
                now = self._clock.utcnow()
                day = utc_day_start(now)
                paused_day = getattr(self, "_paused_day", None)
                if paused_day is not None and day > paused_day:
                    self._paused_day = None
                    self.status = WorkerStatus.RUNNING
                else:
                    self._note("execution_paused")
                    return
            if self._rotation_pending or s != self.settings:
                self._note('asset_rotation_pending')
                return
            recovery = d.meta.get("martingale_recovery") is True
            if recovery and self._sequence:
                rec_asset = getattr(self._sequence, "asset", None) or (self._sequence.get("asset") if isinstance(self._sequence, dict) else None)
                if rec_asset and not self._is_asset_authorized(d.asset, rec_asset):
                    self._note('asset_not_active')
                    return
            elif self._selected_asset is not None and not recovery:
                authorized = {self._selected_asset}
                if s.symbol_otc:
                    authorized.add(s.symbol_otc)
                if not any(self._is_asset_authorized(d.asset, a) for a in authorized if a):
                    self._note('asset_not_active')
                    return
            if self._selection_idle:
                self._note("no_ready_eligible_asset")
                return
            if not recovery and self._selection_after is not None:
                context = d.meta.get("original_context") or {}
                generated = d.valid_until.timestamp() - 15 if d.valid_until else context.get("candle_time", 0) + 60
                if generated <= self._selection_after.timestamp():
                    self._note("pre_switch_signal")
                    return
            if not recovery and self.sequence_protected:
                if self._sequence and getattr(self._sequence, "status", None) == MartingaleStatus.SETTLEMENT_UNKNOWN:
                    self._note("settlement_unknown")
                else:
                    self._note("martingale_in_progress")
                return
            if recovery and self._sequence:
                if d.meta.get("sequence_id") != self._sequence["id"] or d.asset != self._sequence["asset"]:
                    self._note("sequence_identity_mismatch")
                    return
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    if self._sequence.status not in (MartingaleStatus.RECOVERY_PENDING, MartingaleStatus.PAUSED) or not self._sequence.recovery_pending:
                        self._note("recovery_not_pending")
                        return
                approved_at = d.meta.get("mrvc_approved_at") or d.meta.get("msa_approved_at")
                if approved_at is None or self._clock.utcnow().timestamp() - approved_at >= 120:
                    self._note("mrvc_approval_stale")
                    return
            effective_stake_mode = self.experiment.trading_type if self.experiment else s.stake_mode
            if effective_stake_mode == "martingale" and (self._martingale_active or self._trackers) and not recovery:
                self._note("martingale_in_progress")
                return
            if not recovery:
                # Trade Suitability Engine (TSE) evaluation for initial trades
                tse_dict = d.meta.get("tse") or (d.meta.get("original_context") or {}).get("tse")
                if tse_dict:
                    decision_val = tse_dict.get("decision")
                    if decision_val == "REJECTED":
                        self._note("tse_rejected")
                        self._alert_skip(d, f"tse_rejected: {tse_dict.get('explanation', '')}")
                        return
                    elif decision_val == "CAUTION":
                        self._note("tse_caution")
                        self._alert_skip(d, f"tse_caution: {tse_dict.get('explanation', '')}")
                        return
                elif callable(getattr(broker, "candle_history", None)):
                    try:
                        raw = await asyncio.wait_for(broker.candle_history(d.asset, 60, 60 * 35), timeout=2.5)
                        readiness = ready_history(raw, self._clock.utcnow().timestamp())
                        if readiness.ready:
                            tse_res = self._tse.evaluate(readiness.candles, d.direction, asset=d.asset, now=self._clock.utcnow().timestamp())
                            self.last_intelligence["tse"] = tse_res.to_dict()
                            if tse_res.is_rejected:
                                self._note("tse_rejected")
                                self._alert_skip(d, f"tse_rejected: {tse_res.explanation}")
                                return
                            elif tse_res.is_caution:
                                self._note("tse_caution")
                                self._alert_skip(d, f"tse_caution: {tse_res.explanation}")
                                return
                    except Exception:
                        pass
                self.stakes.step = 0

            # Experiment limit and mode verification
            if self.experiment and self.experiment.status == "running":
                if self.settings.mode != DEMO or (self._client_is_demo is False):
                    self._note("experiment_requires_demo")
                    return
                stake = self.stakes.stake_for(s) if not self.experiment else (
                    self.stakes.stake_for(s) if self.experiment.trading_type == "martingale" else float(self.experiment.stake)
                )
                can_trade, reason = await self.experiment_state.check_and_reserve(self._clock.monotonic(), stake)
                if not can_trade:
                    self._note(f"experiment_limit_{reason}")
                    self.status = WorkerStatus.PAUSED
                    return

            self._idle_since = self._clock.monotonic()
            before = len(self._trackers)
            try:
                await self._execute_trade(broker, d, s, symbols, pushed=pushed, payout=payout)
            except Exception:
                if self.experiment and self.experiment_state and not recovery:
                    await self.experiment_state.rollback_reservation()
                raise
            if self.experiment and self.experiment_state and len(self._trackers) == before:
                await self.experiment_state.rollback_reservation()

    def _effective_settings(self, s: TradingSettings) -> TradingSettings:
        if self.experiment is None:
            return s
        return replace(s, stake_mode=self.experiment.trading_type,
                       stake=self.experiment.stake, base_stake=self.experiment.stake)

    async def _execute_trade(self, broker: BrokerClient, d: Decision, s: TradingSettings, symbols: tuple[str, ...],
                         *, pushed: bool = False, payout: int | None = None) -> None:
        # Account Mode & Token Entitlement Evaluation
        is_demo = (s.mode == DEMO) or (self._client_is_demo is True)
        is_real = (s.mode == LIVE) and (self._client_is_demo is False)
        recovery = d.meta.get("martingale_recovery") is True

        if s.mode == LIVE and self._client_is_demo is None:
            self._note("unverified_account_mode")
            return
        if self._client_is_demo is not None and self._client_is_demo != (s.mode == DEMO):
            self._note("mode_mismatch")
            return

        effective = self._effective_settings(s)
        from tokens.admin import is_admin_telegram_id
        is_admin = is_admin_telegram_id(self.user_id)
        needs_token = is_real and not recovery and not is_admin
        sequence_id = d.meta.get("sequence_id") or uuid.uuid4().hex
        d.meta["sequence_id"] = sequence_id

        reservation = None
        if needs_token:
            from tokens.models import InsufficientTokensError
            try:
                reservation = await self._token_service.reserve_tokens(
                    self.user_id,
                    sequence_id,
                    stake_mode=effective.stake_mode,
                    meta={"asset": d.asset, "direction": d.direction, "reason": d.reason or ""},
                )
            except InsufficientTokensError:
                self._note("insufficient_tokens")
                self._alert(
                    "Insufficient tokens to start a new Real Auto-Trade sequence. "
                    "Your current token balance is insufficient for this sequence. "
                    "Open Tokens & Packages to view your balance and available options."
                )
                self.skipped["insufficient_tokens"] = self.skipped.get("insufficient_tokens", 0) + 1
                return
            except Exception as exc:
                self._note(f"token_reservation_error: {type(exc).__name__}")
                log.error("Token reservation failed for user %s: %s", self.user_id, exc)
                return

        now = self._clock.monotonic()
        day = utc_day_start(self._clock.utcnow())
        pnl = await self._repo.realized_pnl_since(self.user_id, day, s.mode)
        if not d.meta.get("martingale_recovery"):
            self.stakes.sync(effective, day)
        if self.experiment:
            if self.experiment.trading_type == "martingale":
                stake = self.stakes.stake_for(effective)
            else:
                stake = float(self.experiment.stake)
        else:
            stake = self.stakes.stake_for(s)
        # A pushed GBot signal was produced from a fresh closed candle; its freshness is its valid_until.
        ages = [0.0] if pushed else [self._feed.age(sym) for sym in symbols]
        # GBot signals: each is a distinct confirmed setup (duplicates are already refused by id), so the
        # engine's anti-retry cooldown does not apply, and a trade whose 1-minute expiry has passed (only
        # waiting for the broker's result) no longer blocks the next minute's signal. Stop-loss exposure
        # still counts every unsettled stake.
        state = RiskState(now=now, last_trade_at=None if pushed else self._last_trade_at,
                          open_count=self.live_open_count(now) if pushed else self.open_count, daily_pnl=pnl,
                          tick_ages=ages, client_is_demo=self._client_is_demo,
                          halted=self._is_halted(), stake=stake,
                          open_exposure=sum(self._open_stakes.values()) if self._open_stakes else
                          float(s.stake) * self.open_count)
        verdict = self._risk.check(effective, d, state)
        if not verdict.ok:
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason=verdict.reason)
            self._note(verdict.reason)
            self._alert_skip(d, verdict.reason)
            self.status = WorkerStatus.PAUSED if verdict.halt else WorkerStatus.RUNNING
            if verdict.halt:
                self._paused_day = day
                await self._daily_summary(day, s.mode, verdict.reason)
            return
        self.status = WorkerStatus.RUNNING
        if payout is None:            # the router already read it for routed candidates
            try:
                payout = await broker.payout(d.asset)
            except BrokerError:
                payout = None
        pv = self._risk.check_payout(s, payout)
        if not pv.ok:
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason=pv.reason)
            self._note(pv.reason)
            self._alert_skip(d, pv.reason, payout=payout)
            return
        t_receipt = d.meta.get("signal_received_mono", self._clock.monotonic())
        t_decision = d.meta.get("decision_done_mono", t_receipt)
        t_risk_start = self._clock.monotonic()

        # Asynchronous balance cache: use valid in-memory cached balance without blocking network request.
        if getattr(self._refresh_balance, "__func__", None) is not UserWorker._refresh_balance:
            try:
                balance = await self._refresh_balance(broker)
            except Exception:
                balance = None
        else:
            balance = self.get_cached_balance(expected_mode=s.mode)
        sb = self._risk.check_balance(s, balance)
        if not sb.ok:
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason=sb.reason)
            self._note(sb.reason)
            self.status = WorkerStatus.PAUSED
            if self._alerted_reason != sb.reason:
                self._alerted_reason = sb.reason
                self._alert_skip(d, sb.reason)
            return
        if balance is None or balance < stake:
            reason = "balance_unavailable" if balance is None else "insufficient_balance"
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason=reason)
            self._note(reason)
            if balance is None:
                self._alert_skip(d, reason)
                self._spawn_balance_refresh(broker)
            else:
                self.skipped[reason] = self.skipped.get(reason, 0) + 1
                if self._alerted_reason != reason:
                    self._alerted_reason = reason
                    self._alert(low_balance_text(mode=s.mode, asset=self._asset_name(d), direction=d.direction,
                                                 stake=stake, balance=balance, setup=d.reason or ""))
            return
        t_risk_done = self._clock.monotonic()
        if pushed and self._expired(d):      # the checks took too long: never place a stale signal
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason="signal_expired")
            self._note("signal_expired")
            self._alert_skip(d, "signal_expired")
            return
        self.last_reject = None
        self._alerted_reason = None
        self._last_trade_at = now          # cooldown starts before the order, so a failure cannot cause rapid retries
        ref = uuid.uuid4().hex
        recovery = d.meta.get("martingale_recovery") is True
        original_direction = d.meta.get("original_direction", d.direction)
        if recovery:
            executed_direction = d.direction
            exec_mode = "reverse" if (self.experiment and self.experiment.mode == "reverse") else "normal"
        elif self.experiment and self.experiment.mode == "reverse":
            executed_direction = "PUT" if d.direction == "CALL" else "CALL"
            exec_mode = "reverse"
        else:
            executed_direction = d.direction
            exec_mode = "normal"

        if self.experiment:
            expiry = self.experiment.expiry_seconds
        else:
            expiry = s.expiry_seconds if s.expiry_seconds in SUPPORTED_EXPIRIES else TRADE_EXPIRY_SECONDS

        meta = {
            **d.meta,
            **({"signal_id": d.signal_id, "source": "gbot_signal"} if d.signal_id else {}),
            "stake_mode": self.experiment.trading_type if self.experiment else s.stake_mode,
            "stake_step": self.stakes.step,
            "original_direction": original_direction,
            "executed_direction": executed_direction,
            "execution_mode": exec_mode,
        }
        meta["sequence_id"] = sequence_id
        if effective.stake_mode == "martingale":
            meta["sequence_status"] = "active"
            meta["sequence_settings"] = s.to_dict()
            if not recovery:
                seq = MartingaleSequenceRecord(
                    sequence_id=sequence_id,
                    user_id=self.user_id,
                    mode=s.mode,
                    asset=d.asset,
                    base_stake=s.effective_base_stake,
                    current_step=0,
                    current_stake=stake,
                    status=MartingaleStatus.INITIAL_TRADE_OPEN,
                    initial_client_ref=ref,
                    direction=executed_direction,
                    meta={"initial_reason": d.reason or ""},
                    created_at=self._clock.utcnow(),
                    updated_at=self._clock.utcnow(),
                )
                await self._repo.save_martingale_sequence(seq)
                self._sequence = seq
                self._martingale_active = True
            elif self._sequence is not None:
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.current_step = self.stakes.step
                    self._sequence.current_stake = stake
                    self._sequence.status = MartingaleStatus.RECOVERY_TRADE_OPEN
                    self._sequence.recovery_pending = False
                    if ref not in self._sequence.recovery_client_refs:
                        self._sequence.recovery_client_refs.append(ref)
                    self._sequence.updated_at = self._clock.utcnow()
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=self._sequence.status,
                        current_step=self._sequence.current_step,
                        current_stake=self._sequence.current_stake,
                        recovery_pending=False,
                        recovery_client_refs=self._sequence.recovery_client_refs,
                        updated_at=self._sequence.updated_at,
                    )
        if self.experiment:
            meta["experiment_id"] = self.experiment.id
            meta["config_hash"] = self.experiment.config_hash()
            meta["config_snapshot"] = self.experiment.to_snapshot()

        name = self._asset_name(d)
        rec = TradeRecord(self.user_id, ref, s.mode, d.asset, executed_direction, stake, expiry,
                          payout=payout, reason=d.reason, meta=meta, opened_at=self._clock.utcnow())
        await self._repo.insert_trade(rec)

        shadow_id = None
        hypo_dir = None
        entry_px = None
        if self.experiment and self.experiment.shadow_enabled:
            hypo_dir = "PUT" if executed_direction == "CALL" else "CALL"
            entry_px = d.meta.get("entry_price") or (getattr(self._feed, "price", lambda a: None)(d.asset) if self._feed else None)
            shadow_rec = create_shadow_record(
                experiment_id=self.experiment.id,
                user_id=self.user_id,
                asset=d.asset,
                original_direction=original_direction,
                hypothetical_direction=hypo_dir,
                entry_timestamp=self._clock.utcnow(),
                expiry_seconds=expiry,
                entry_price=entry_px,
                reason=d.reason,
                meta={"parent_ref": ref},
            )
            await self._repo.insert_shadow_trade(shadow_rec)
            shadow_id = shadow_rec.id

        t_order_submit = self._clock.monotonic()
        self.last_execution_attempt = self._clock.utcnow().isoformat()
        self.last_execution_asset = d.asset
        try:
            trade_id = await broker.place(d.asset, executed_direction, stake, expiry)
            self.last_broker_response = f"Order accepted (ID: {trade_id[:16]})"
            if self._sequence and isinstance(self._sequence, MartingaleSequenceRecord):
                if self.stakes.step == 0:
                    self._sequence.initial_broker_trade_id = trade_id
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        initial_broker_trade_id=trade_id,
                        updated_at=self._clock.utcnow(),
                    )
                else:
                    if trade_id not in self._sequence.recovery_broker_trade_ids:
                        self._sequence.recovery_broker_trade_ids.append(trade_id)
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        recovery_broker_trade_ids=self._sequence.recovery_broker_trade_ids,
                        updated_at=self._clock.utcnow(),
                    )
        except BrokerError as exc:
            self._note("broker_order_rejected")
            self.last_broker_response = f"Broker rejected: {str(exc)[:64]}"
            await self._repo.update_trade(self.user_id, ref, status="failed", error=str(exc)[:200])
            self._alert(failed_text(asset=name, direction=d.direction, setup=d.reason or ""))
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason=f"broker_rejected: {exc}")
            return
        except (Disconnected, RateLimited) as exc:
            self._note("broker_not_connected")
            self.last_broker_response = f"Connection error: {type(exc).__name__}"
            # The broker may have accepted the order: never retry, flag for review.
            await self._repo.update_trade(self.user_id, ref, status="unknown", error=type(exc).__name__)
            if reservation and reservation.status == "pending":
                await self._token_service.reconcile_submission(sequence_id, outcome="uncertain", reason=type(exc).__name__)
            raise
        except SessionExpired as exc:
            self.last_broker_response = "Session expired"
            await self._repo.update_trade(self.user_id, ref, status="failed", error="session rejected")
            if reservation and reservation.status == "pending":
                await self._token_service.release_reservation(sequence_id, reason="session_expired")
            raise
        t_broker_ack = self._clock.monotonic()
        if reservation and reservation.status == "pending":
            await self._token_service.finalize_reservation(
                sequence_id,
                meta={"broker_trade_id": trade_id, "client_ref": ref, "asset": d.asset, "stake": stake}
            )
        timing = {
            "signal_receipt_mono": t_receipt,
            "decision_mono": t_decision,
            "risk_done_mono": t_risk_done,
            "order_submit_mono": t_order_submit,
            "broker_ack_mono": t_broker_ack,
            "risk_latency_ms": round((t_risk_done - t_risk_start) * 1000.0, 3),
            "order_latency_ms": round((t_broker_ack - t_order_submit) * 1000.0, 3),
            "total_execution_ms": round((t_broker_ack - t_receipt) * 1000.0, 3),
        }
        meta["timing"] = timing
        self._note("execution_submitted")
        self._spawn_balance_refresh(broker)
        setup = d.reason if d.reason and d.reason != "gbot_signal" else ""
        # Alert first (queued, never waits) so the chat hears about the trade the moment the broker accepts it.
        self._alert(opened_text(mode=s.mode, asset=name, direction=d.direction, setup=setup, stake=stake,
                                payout=payout, expiry_seconds=expiry,
                                step=meta["stake_step"] if s.stake_mode == "martingale" else None), key=ref)
        self._martingale_active = effective.stake_mode == "martingale"
        if self._martingale_active and (self._sequence is None or not isinstance(self._sequence, MartingaleSequenceRecord)):
            self._sequence = MartingaleSequenceRecord(
                sequence_id=meta["sequence_id"],
                user_id=self.user_id,
                mode=s.mode,
                asset=d.asset,
                base_stake=s.effective_base_stake,
                current_step=self.stakes.step,
                current_stake=stake,
                status=MartingaleStatus.RECOVERY_TRADE_OPEN if recovery else MartingaleStatus.INITIAL_TRADE_OPEN,
                initial_client_ref=ref if not recovery else None,
                direction=executed_direction,
                created_at=self._clock.utcnow(),
                updated_at=self._clock.utcnow(),
            )
        self._spawn_tracker(broker, ref, trade_id, stake, payout, expiry + 45,
                            info={"mode": s.mode, "asset": name, "direction": executed_direction, "setup": setup,
                                  "asset_id": d.asset, "reason": d.reason, "meta": dict(meta),
                                  "settings": s, "effective_settings": effective, "stake_step": self.stakes.step, "expiry_seconds": expiry,
                                  "shadow_id": shadow_id, "shadow_hypo_dir": hypo_dir,
                                  "shadow_entry_price": entry_px, "original_direction": original_direction})
        await self._repo.update_trade(self.user_id, ref, status="open", broker_trade_id=trade_id)


    async def _reconcile_trade_outcome(self, broker: BrokerClient, trade_id: str, max_retries: int = 3, initial_timeout: float = 5.0) -> TradeOutcome | None:
        """Bounded reconciliation for an uncertain trade settlement. Never guesses."""
        for attempt in range(max_retries):
            try:
                await asyncio.sleep(0.5 * (attempt + 1))
                out = await broker.outcome(trade_id, timeout=initial_timeout + (attempt * 2.0))
                if out and out.result in ("win", "loss", "draw"):
                    return out
            except Exception as exc:
                log.debug("Reconciliation attempt %d for trade %s: %s", attempt + 1, trade_id, exc)
        return None

    async def _apply_reconciled_settlement(
        self,
        broker: BrokerClient,
        seq: MartingaleSequenceRecord,
        last_trade: TradeRecord | None,
        last_ref: str,
        out: TradeOutcome,
        profit_val: float | None,
    ) -> None:
        """Apply a confirmed settlement outcome (win, loss, draw) to trade and sequence idempotently.
        Guarantees that a confirmed result cannot advance the sequence twice."""
        current_seq = await self._repo.get_martingale_sequence(seq.sequence_id)
        if not current_seq:
            return
        if current_seq.status not in (
            MartingaleStatus.SETTLEMENT_UNKNOWN,
            MartingaleStatus.INITIAL_TRADE_OPEN,
            MartingaleStatus.RECOVERY_TRADE_OPEN,
            MartingaleStatus.PAUSED,
            MartingaleStatus.RECOVERY_PENDING,
            "active",
        ):
            log.info(
                "Sequence %s already in status %s; skipping duplicate settlement application for %s",
                current_seq.sequence_id,
                current_seq.status,
                out.result,
            )
            if current_seq.status in (MartingaleStatus.COMPLETED_SUCCESS, MartingaleStatus.COMPLETED_LOSS):
                self._sequence = None
                self._martingale_active = False
                self.stakes.step = 0
            return

        # Prevent duplicate sequence advancement if this step was already reconciled
        if (
            current_seq.status == MartingaleStatus.RECOVERY_PENDING
            and current_seq.recovery_pending
            and current_seq.last_confirmed_outcome == out.result
            and last_ref in self._settled_refs
        ):
            log.info(
                "Sequence %s already processed settlement outcome %s for %s; skipping duplicate advance",
                current_seq.sequence_id,
                out.result,
                last_ref,
            )
            return

        settled_at = self._clock.utcnow()
        if last_ref:
            self._settled_refs.add(last_ref)
            await self._repo.update_trade(
                self.user_id,
                last_ref,
                status="settled",
                outcome=out.result,
                profit=profit_val,
                settled_at=settled_at,
            )

        if last_trade:
            meta = last_trade.meta or {}
            shadow_id = meta.get("shadow_id")
            if shadow_id:
                settle_px = getattr(out, "settlement_price", None) or (
                    getattr(self._feed, "price", lambda a: None)(current_seq.asset) if self._feed else None
                )
                hypo_outcome, s_status, s_quality = evaluate_shadow_outcome(
                    meta.get("shadow_hypo_dir", "PUT"),
                    meta.get("shadow_entry_price"),
                    settle_px,
                )
                asyncio.create_task(
                    self._repo.update_shadow_trade(
                        shadow_id,
                        settlement_price=settle_px,
                        hypothetical_outcome=hypo_outcome,
                        status=s_status,
                        data_quality=s_quality,
                        settled_at=settled_at,
                    )
                )

        stake = (last_trade.stake if last_trade else None) or current_seq.current_stake
        if self.experiment_state and profit_val is not None:
            await self.experiment_state.record_outcome(out.result, profit_val, stake)

        balance = await self._refresh_balance(broker)
        if last_ref:
            setup = (last_trade.reason if last_trade else "") or ""
            if await self._record_notification_event(last_ref, f"settled_{out.result}"):
                self._alert(
                    settled_text(
                        mode=current_seq.mode,
                        asset=current_seq.asset,
                        direction=current_seq.direction,
                        stake=stake,
                        outcome=out.result,
                        profit=profit_val,
                        balance=balance,
                        setup=setup,
                        win_streak=self.stakes.win_streak,
                        step=current_seq.current_step,
                        martingale=True,
                    ),
                    reply_to=last_ref,
                )
            else:
                log.info("Duplicate settlement notification suppressed for %s (%s)", last_ref, out.result)
        await self._on_settled(current_seq.mode)

        if out.result == "win":
            current_seq.status = MartingaleStatus.COMPLETED_SUCCESS
            current_seq.accumulated_pnl = round(current_seq.accumulated_pnl + (profit_val or 0.0), 2)
            current_seq.last_confirmed_outcome = "win"
            current_seq.recovery_pending = False
            await self._repo.update_martingale_sequence(
                current_seq.sequence_id,
                status=current_seq.status,
                accumulated_pnl=current_seq.accumulated_pnl,
                last_confirmed_outcome="win",
                recovery_pending=False,
                updated_at=settled_at,
            )
            self.stakes.step = 0
            self._sequence = None
            self._martingale_active = False
            self._recovery_pending = None
            self._settlement_reconcile_attempts.pop(current_seq.sequence_id, None)

        elif out.result == "loss":
            current_seq.accumulated_pnl = round(current_seq.accumulated_pnl + (profit_val or 0.0), 2)
            current_seq.last_confirmed_outcome = "loss"
            if current_seq.current_step < 2:
                current_seq.current_step += 1
                self.stakes.step = current_seq.current_step
                current_seq.current_stake = self.settings.ladder_stake(current_seq.current_step)
                current_seq.status = (
                    MartingaleStatus.PAUSED if self._stop.is_set() else MartingaleStatus.RECOVERY_PENDING
                )
                current_seq.recovery_pending = True
                await self._repo.update_martingale_sequence(
                    current_seq.sequence_id,
                    status=current_seq.status,
                    current_step=current_seq.current_step,
                    current_stake=current_seq.current_stake,
                    accumulated_pnl=current_seq.accumulated_pnl,
                    last_confirmed_outcome="loss",
                    recovery_pending=True,
                    updated_at=settled_at,
                )
                self._sequence = current_seq
                if not self._stop.is_set():
                    meta = copy.deepcopy(last_trade.meta or {}) if last_trade else {}
                    rec_meta = {k: v for k, v in meta.items() if k not in ("signal_id", "source")}
                    rec_meta["martingale_recovery"] = True
                    rec_meta["sequence_id"] = current_seq.sequence_id
                    rec_meta["original_direction"] = meta.get("original_direction", current_seq.direction)
                    expiry = (last_trade.expiry_seconds if last_trade else None) or (
                        self.experiment.expiry_seconds if self.experiment else TRADE_EXPIRY_SECONDS
                    )
                    rec_dec = Decision(
                        current_seq.asset,
                        current_seq.direction,
                        expiry,
                        (last_trade.reason or "") if last_trade else "martingale_recovery_reconciled",
                        rec_meta,
                    )
                    self._recovery_pending = (
                        rec_dec,
                        {
                            "asset_id": current_seq.asset,
                            "asset": current_seq.asset,
                            "direction": current_seq.direction,
                            "mode": current_seq.mode,
                            "stake_step": current_seq.current_step,
                            "ref": last_ref or "",
                            "settled_at_ts": settled_at.timestamp(),
                            "settings": self.settings,
                            "effective_settings": self._effective_settings(self.settings),
                            "meta": meta,
                        },
                    )
            else:
                current_seq.status = MartingaleStatus.COMPLETED_LOSS
                current_seq.recovery_pending = False
                await self._repo.update_martingale_sequence(
                    current_seq.sequence_id,
                    status=current_seq.status,
                    accumulated_pnl=current_seq.accumulated_pnl,
                    last_confirmed_outcome="loss",
                    recovery_pending=False,
                    updated_at=settled_at,
                )
                self.stakes.step = 0
                self._sequence = None
                self._martingale_active = False
                self._recovery_pending = None
            self._settlement_reconcile_attempts.pop(current_seq.sequence_id, None)

        elif out.result == "draw":
            current_seq.accumulated_pnl = round(current_seq.accumulated_pnl + (profit_val or 0.0), 2)
            current_seq.last_confirmed_outcome = "draw"
            if current_seq.current_step == 0:
                current_seq.status = MartingaleStatus.COMPLETED_SUCCESS
                current_seq.recovery_pending = False
                await self._repo.update_martingale_sequence(
                    current_seq.sequence_id,
                    status=current_seq.status,
                    accumulated_pnl=current_seq.accumulated_pnl,
                    last_confirmed_outcome="draw",
                    recovery_pending=False,
                    updated_at=settled_at,
                )
                self.stakes.step = 0
                self._sequence = None
                self._martingale_active = False
                self._recovery_pending = None
            else:
                current_seq.status = (
                    MartingaleStatus.PAUSED if self._stop.is_set() else MartingaleStatus.RECOVERY_PENDING
                )
                current_seq.recovery_pending = True
                current_seq.current_stake = self.settings.ladder_stake(current_seq.current_step)
                self.stakes.step = current_seq.current_step
                await self._repo.update_martingale_sequence(
                    current_seq.sequence_id,
                    status=current_seq.status,
                    current_step=current_seq.current_step,
                    current_stake=current_seq.current_stake,
                    accumulated_pnl=current_seq.accumulated_pnl,
                    last_confirmed_outcome="draw",
                    recovery_pending=True,
                    updated_at=settled_at,
                )
                self._sequence = current_seq
                if not self._stop.is_set():
                    meta = copy.deepcopy(last_trade.meta or {}) if last_trade else {}
                    rec_meta = {k: v for k, v in meta.items() if k not in ("signal_id", "source")}
                    rec_meta["martingale_recovery"] = True
                    rec_meta["sequence_id"] = current_seq.sequence_id
                    rec_meta["original_direction"] = meta.get("original_direction", current_seq.direction)
                    expiry = (last_trade.expiry_seconds if last_trade else None) or (
                        self.experiment.expiry_seconds if self.experiment else TRADE_EXPIRY_SECONDS
                    )
                    rec_dec = Decision(
                        current_seq.asset,
                        current_seq.direction,
                        expiry,
                        (last_trade.reason or "") if last_trade else "martingale_recovery_draw",
                        rec_meta,
                    )
                    self._recovery_pending = (
                        rec_dec,
                        {
                            "asset_id": current_seq.asset,
                            "asset": current_seq.asset,
                            "direction": current_seq.direction,
                            "mode": current_seq.mode,
                            "stake_step": current_seq.current_step,
                            "ref": last_ref or "",
                            "settled_at_ts": settled_at.timestamp(),
                            "settings": self.settings,
                            "effective_settings": self._effective_settings(self.settings),
                            "meta": meta,
                        },
                    )
            self._settlement_reconcile_attempts.pop(current_seq.sequence_id, None)

    async def _resolve_unaccepted_submission(
        self,
        seq: MartingaleSequenceRecord,
        last_trade: TradeRecord | None,
        last_ref: str | None,
    ) -> None:
        """Safely resolve an order that was never accepted by the broker without inventing a loss."""
        now = self._clock.utcnow()
        if last_ref:
            await self._repo.update_trade(
                self.user_id,
                last_ref,
                status="failed",
                error="order_not_accepted",
                settled_at=now,
            )
        if seq.current_step == 0:
            seq.status = MartingaleStatus.INITIAL_TRADE_OPEN
            seq.recovery_pending = False
            await self._repo.update_martingale_sequence(
                seq.sequence_id,
                status=seq.status,
                recovery_pending=False,
                updated_at=now,
            )
            self._sequence = None
            self._martingale_active = False
            self.stakes.step = 0
            self._recovery_pending = None
        else:
            seq.status = MartingaleStatus.RECOVERY_PENDING
            seq.recovery_pending = True
            await self._repo.update_martingale_sequence(
                seq.sequence_id,
                status=seq.status,
                recovery_pending=True,
                updated_at=now,
            )
            self._sequence = seq
            self.stakes.step = seq.current_step
        self._settlement_reconcile_attempts.pop(seq.sequence_id, None)
        log.info(
            "Safely resolved unaccepted submission for sequence %s (step %d) without inventing a loss",
            seq.sequence_id,
            seq.current_step,
        )

    async def _reconcile_settlement_unknown(self, broker: BrokerClient) -> None:
        """Periodically revisit unresolved Martingale settlements while the worker is running.
        Idempotent, bounded, with backoff. Never guesses."""
        if self._settlement_reconcile_lock.locked():
            return
        async with self._settlement_reconcile_lock:
            if self._effective_settings(self.settings).stake_mode != "martingale":
                return
            seq = self._sequence
            if seq is None or not isinstance(seq, MartingaleSequenceRecord):
                seq = await self._repo.get_active_martingale_sequence(self.user_id, self.settings.mode)
                if seq and seq.status == MartingaleStatus.SETTLEMENT_UNKNOWN:
                    self._sequence = seq
                    self.stakes.step = seq.current_step
                    self._martingale_active = True
                    self._selected_asset = seq.asset
                else:
                    self._settlement_reconcile_next_at = self._clock.monotonic() + self._settlement_reconcile_base
                    return
            if seq.status != MartingaleStatus.SETTLEMENT_UNKNOWN:
                self._settlement_reconcile_next_at = self._clock.monotonic() + self._settlement_reconcile_base
                return

            last_ref = seq.recovery_client_refs[-1] if seq.recovery_client_refs else seq.initial_client_ref
            last_trade_id = (
                seq.recovery_broker_trade_ids[-1] if seq.recovery_broker_trade_ids else seq.initial_broker_trade_id
            )
            if not last_ref and not last_trade_id:
                return

            last_trade = None
            if last_ref:
                recent = await self._repo.recent_trades(self.user_id, 50, mode=self.settings.mode)
                last_trade = next((t for t in recent if t.client_ref == last_ref), None)

            trade_id = (last_trade.broker_trade_id if last_trade else None) or last_trade_id
            if (last_trade and last_trade.status == "failed") or not trade_id:
                await self._resolve_unaccepted_submission(seq, last_trade, last_ref)
                return

            # If trade was already marked settled in DB, apply outcome idempotently
            if last_trade and last_trade.status == "settled" and last_trade.outcome in ("win", "loss", "draw"):
                out = TradeOutcome(last_trade.outcome, None)
                await self._apply_reconciled_settlement(broker, seq, last_trade, last_ref or "", out, last_trade.profit)
                return

            # Query broker with bounded retries
            try:
                out = await self._reconcile_trade_outcome(broker, trade_id, max_retries=2, initial_timeout=5.0)
            except Exception as exc:
                log.debug("Settlement reconciliation attempt for trade %s raised: %s", trade_id, exc)
                out = None

            if out and out.result in ("win", "loss", "draw"):
                stake = (last_trade.stake if last_trade else None) or seq.current_stake
                payout = last_trade.payout if last_trade else None
                profit = compute_profit(out, stake, payout)
                await self._apply_reconciled_settlement(broker, seq, last_trade, last_ref or "", out, profit)
            else:
                attempts = self._settlement_reconcile_attempts.get(seq.sequence_id, 0) + 1
                self._settlement_reconcile_attempts[seq.sequence_id] = attempts
                backoff = min(
                    self._settlement_reconcile_base * (1.5 ** min(attempts - 1, 6)),
                    self._settlement_reconcile_max,
                )
                self._settlement_reconcile_next_at = self._clock.monotonic() + backoff
                log.debug(
                    "Settlement for trade %s (seq %s) remains unresolved; retrying in %.1fs (attempt %d)",
                    trade_id,
                    seq.sequence_id,
                    backoff,
                    attempts,
                )

    async def _restore_martingale_sequence(self, broker: BrokerClient, mode: str) -> None:
        """On worker startup/reconnect, restore active Martingale sequence and reconcile any uncertain trades."""
        if self._effective_settings(self.settings).stake_mode != "martingale":
            log.info(
                "Skipping Martingale sequence restoration for user %s: current stake mode is %s",
                self.user_id,
                self.settings.stake_mode,
            )
            return
        seq = await self._repo.get_active_martingale_sequence(self.user_id, mode)
        if not seq:
            return
        log.info(
            "Restoring Martingale sequence %s for user %s at step %d (status=%s, asset=%s)",
            seq.sequence_id,
            self.user_id,
            seq.current_step,
            seq.status,
            seq.asset,
        )
        self._sequence = seq
        self.stakes.step = seq.current_step
        self._martingale_active = True
        self._selected_asset = seq.asset  # lock asset to the recovery asset

        # Check if any open trade belongs to this sequence
        open_trades = await self._repo.open_trades(self.user_id)
        seq_open_trades = [t for t in open_trades if (t.meta or {}).get("sequence_id") == seq.sequence_id]
        now_dt = self._clock.utcnow()
        genuinely_open = None
        for t in seq_open_trades:
            opened = t.opened_at or t.created_at or now_dt
            age_s = (now_dt - opened).total_seconds()
            if age_s < (t.expiry_seconds or 60) + 30 and t.broker_trade_id:
                genuinely_open = t
                if t.client_ref not in self._trackers:
                    self._spawn_tracker(
                        broker,
                        t.client_ref,
                        t.broker_trade_id,
                        t.stake,
                        t.payout,
                        max(10.0, float((t.expiry_seconds or 60) + 45 - age_s)),
                        info={
                            "mode": t.mode,
                            "asset": str((t.meta or {}).get("asset_name") or t.asset),
                            "asset_id": t.asset,
                            "direction": t.direction,
                            "setup": t.reason or "",
                            "stake_step": (t.meta or {}).get("stake_step", seq.current_step),
                            "original_direction": (t.meta or {}).get("original_direction", t.direction),
                            "sequence_id": seq.sequence_id,
                            "meta": t.meta or {},
                            "settings": self.settings,
                        },
                    )
                break

        if genuinely_open:
            return

        # No open trade currently running. Check the last trade in the sequence
        last_ref = seq.recovery_client_refs[-1] if seq.recovery_client_refs else seq.initial_client_ref
        last_trade_id = (
            seq.recovery_broker_trade_ids[-1] if seq.recovery_broker_trade_ids else seq.initial_broker_trade_id
        )
        last_trade = None
        if last_ref:
            recent = await self._repo.recent_trades(self.user_id, 50, mode=mode)
            last_trade = next((t for t in recent if t.client_ref == last_ref), None)

        trade_id = (last_trade.broker_trade_id if last_trade else None) or last_trade_id

        outcome_res = None
        profit_val = None

        if last_trade:
            if last_trade.status == "settled" and last_trade.outcome in ("win", "loss", "draw"):
                if seq.status in (
                    MartingaleStatus.SETTLEMENT_UNKNOWN,
                    MartingaleStatus.INITIAL_TRADE_OPEN,
                    MartingaleStatus.RECOVERY_TRADE_OPEN,
                    MartingaleStatus.PAUSED,
                    MartingaleStatus.RECOVERY_PENDING,
                    "active",
                ):
                    out = TradeOutcome(last_trade.outcome, None)
                    await self._apply_reconciled_settlement(broker, seq, last_trade, last_ref or "", out, last_trade.profit)
                    return
            elif last_trade.status in ("pending", "open", "unknown") and trade_id:
                out = await self._reconcile_trade_outcome(broker, trade_id, max_retries=2, initial_timeout=5.0)
                if out and out.result in ("win", "loss", "draw"):
                    stake = last_trade.stake or seq.current_stake
                    payout = last_trade.payout
                    profit_val = compute_profit(out, stake, payout)
                    await self._apply_reconciled_settlement(broker, seq, last_trade, last_ref or "", out, profit_val)
                    return
                elif out and out.result == "unknown":
                    outcome_res = None
            elif (last_trade.status in ("pending", "open", "unknown") and not trade_id) or last_trade.status == "failed":
                await self._resolve_unaccepted_submission(seq, last_trade, last_ref)
                return

        if seq.status == MartingaleStatus.SETTLEMENT_UNKNOWN or (last_trade and (outcome_res is None or outcome_res == "unknown")):
            # Broker could not establish outcome: preserve SETTLEMENT_UNKNOWN and schedule periodic reconciliation
            seq.status = MartingaleStatus.SETTLEMENT_UNKNOWN
            seq.recovery_pending = False
            await self._repo.update_martingale_sequence(
                seq.sequence_id, status=seq.status, recovery_pending=False, updated_at=self._clock.utcnow()
            )
            self._settlement_reconcile_next_at = self._clock.monotonic() + self._settlement_reconcile_base
            self._note("settlement_unknown")
            return

        if (
            seq.status in (MartingaleStatus.RECOVERY_PENDING, MartingaleStatus.PAUSED)
            and seq.recovery_pending
            and not self._stop.is_set()
        ):
            seq.status = MartingaleStatus.RECOVERY_PENDING
            await self._repo.update_martingale_sequence(
                seq.sequence_id, status=seq.status, updated_at=self._clock.utcnow()
            )
            rec_dec = Decision(
                seq.asset,
                seq.direction,
                TRADE_EXPIRY_SECONDS,
                "martingale_recovery_restart",
                {"martingale_recovery": True, "sequence_id": seq.sequence_id, "original_direction": seq.direction},
            )
            self._recovery_pending = (
                rec_dec,
                {
                    "asset_id": seq.asset,
                    "asset": seq.asset,
                    "direction": seq.direction,
                    "mode": seq.mode,
                    "stake_step": seq.current_step,
                    "ref": last_ref or "",
                    "settled_at_ts": self._clock.utcnow().timestamp(),
                    "settings": self.settings,
                    "effective_settings": self._effective_settings(self.settings),
                },
            )

    # -- results ------------------------------------------------------------------------------
    def _spawn_tracker(self, broker: BrokerClient, ref: str, trade_id: str, stake: float,
                       payout: int | None, timeout: float, info: dict | None = None) -> None:
        self._open_stakes[ref] = float(stake)
        self._open_until[ref] = self._clock.monotonic() + max(0.0, float(timeout) - 45.0)
        self._trackers[ref] = asyncio.create_task(
            self._track(broker, ref, trade_id, stake, payout, timeout, info or {}))

    async def _track(self, broker, ref, trade_id, stake, payout, timeout, info) -> None:
        recover: Decision | None = None
        completed = False
        asset_id = info.get("asset_id")
        out: TradeOutcome | None = None
        profit: float | None = None

        # Double-settlement check: avoid double counting if already settled
        existing_trades = await self._repo.recent_trades(self.user_id, 10, mode=info.get("mode"))
        existing_target = next((t for t in existing_trades if t.client_ref == ref), None)
        if existing_target and existing_target.status == "settled":
            log.warning("Trade %s is already settled (%s); skipping duplicate settlement", ref, existing_target.outcome)
            return

        try:
            try:
                out = await broker.outcome(trade_id, timeout)
            except Exception as exc:
                log.warning("Initial outcome check for trade %s (%s) raised %s; attempting bounded reconciliation", trade_id, ref, exc)
                out = await self._reconcile_trade_outcome(broker, trade_id)

            if out is None or out.result == "unknown":
                if out and out.result == "unknown":
                    reconciled = await self._reconcile_trade_outcome(broker, trade_id, max_retries=2, initial_timeout=5.0)
                    if reconciled and reconciled.result in ("win", "loss", "draw"):
                        out = reconciled

            if out and out.result in ("win", "loss", "draw"):
                profit = compute_profit(out, stake, payout)
            else:
                out = TradeOutcome("unknown", None)
                profit = None

            original = info.get("effective_settings", info.get("settings", self.settings))
            self.stakes.step = info.get("stake_step", 0)
            asset_id = info.get("asset_id")

            if out.result in ("win", "loss", "draw"):
                should_rotate = self.stakes.record(original, out.result, asset=asset_id)
            else:
                # Unknown outcome: do NOT call record("unknown"), which would reset step!
                should_rotate = False

            if should_rotate and asset_id and info.get("settings", self.settings) == self.settings:
                if callable(getattr(broker, "candle_history", None)):
                    should_rotate = False
            if should_rotate and asset_id and info.get("settings", self.settings) == self.settings:
                reader = getattr(broker, 'rotation_market', None)
                if callable(reader):
                    self._rotation_pending = (asset_id, info.get('asset') or asset_id, 'loss')
                    self._pending.clear()
                    self._rotation_retry_at = 0.0
                    if self._wake is not None:
                        self._wake.set()
            self._idle_since = self._clock.monotonic()

            if out.result in ("win", "loss", "draw") and profit is not None:
                if self.experiment_state:
                    await self.experiment_state.record_outcome(out.result, profit, stake)

                if info.get("shadow_id"):
                    settle_px = getattr(out, "settlement_price", None) or (getattr(self._feed, "price", lambda a: None)(info["asset_id"]) if self._feed else None)
                    hypo_outcome, s_status, s_quality = evaluate_shadow_outcome(
                        info["shadow_hypo_dir"],
                        info.get("shadow_entry_price"),
                        settle_px,
                    )
                    asyncio.create_task(self._repo.update_shadow_trade(
                        info["shadow_id"],
                        settlement_price=settle_px,
                        hypothetical_outcome=hypo_outcome,
                        status=s_status,
                        data_quality=s_quality,
                        settled_at=self._clock.utcnow(),
                    ))

                await self._repo.update_trade(self.user_id, ref, status="settled", outcome=out.result,
                                              profit=profit, settled_at=self._clock.utcnow())
                balance = await self._refresh_balance(broker)
                if info:
                    s = self.settings
                    if await self._record_notification_event(ref, f"settled_{out.result}"):
                        self._alert(settled_text(mode=info["mode"], asset=info["asset"], direction=info["direction"],
                                                 stake=stake, outcome=out.result, profit=profit, balance=balance,
                                                 setup=info.get("setup", ""), win_streak=self.stakes.win_streak,
                                                 step=self.stakes.step, martingale=s.stake_mode == "martingale"),
                                    reply_to=ref)
                    else:
                        log.info("Duplicate settlement notification suppressed for %s (%s)", ref, out.result)
                await self._on_settled(info.get("mode") or self.settings.mode)
                if not self._rotation_pending and info.get("settings", self.settings) == self.settings:
                    recover = self._recovery_decision(out.result, info)
                completed = recover is None and out.result in ("win", "loss", "draw")
            else:
                # Bounded reconciliation failed / settlement is unknown
                await self._repo.update_trade(self.user_id, ref, status="unknown", error="settlement_unresolved")
                self._alert(f"⚠️ Trade on {info.get('asset', 'asset')} settlement verification timed out. Progression step {self.stakes.step} is preserved safely; recovery is paused until settled.")
                recover = None
                completed = False

        except asyncio.CancelledError:
            raise  # left 'open'; the next session adopts it
        except Exception as exc:
            log.warning("Tracking interrupted for trade %s on user %s: %s", ref, self.user_id, exc)
            try:
                await self._repo.update_trade(self.user_id, ref, status="unknown", error=type(map_exception(exc)).__name__)
            except Exception:
                pass
        finally:
            self._trackers.pop(ref, None)
            self._open_stakes.pop(ref, None)
            self._open_until.pop(ref, None)

        if self._sequence:
            seq_id = self._sequence.get("id") or (self._sequence.sequence_id if hasattr(self._sequence, "sequence_id") else None)
            if recover is not None:
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.current_step = self.stakes.step
                    self._sequence.current_stake = self.settings.ladder_stake(self.stakes.step)
                    self._sequence.status = MartingaleStatus.PAUSED if self._stop.is_set() else MartingaleStatus.RECOVERY_PENDING
                    self._sequence.recovery_pending = True
                    self._sequence.accumulated_pnl = round(self._sequence.accumulated_pnl + (profit or 0.0), 2)
                    self._sequence.last_confirmed_outcome = out.result if out else "loss"
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        current_step=self._sequence.current_step,
                        current_stake=self._sequence.current_stake,
                        status=self._sequence.status,
                        recovery_pending=True,
                        accumulated_pnl=self._sequence.accumulated_pnl,
                        last_confirmed_outcome="loss",
                        updated_at=self._clock.utcnow(),
                    )
                if not self._stop.is_set():
                    self._recovery_pending = (recover, {**info, "ref": ref})
                    await self._process_recovery(broker)
            elif completed:
                status = MartingaleStatus.COMPLETED_SUCCESS if (out and out.result in ("win", "draw")) else MartingaleStatus.COMPLETED_LOSS
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.status = status
                    self._sequence.accumulated_pnl = round(self._sequence.accumulated_pnl + (profit or 0.0), 2)
                    self._sequence.last_confirmed_outcome = out.result if out else None
                    self._sequence.recovery_pending = False
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=status,
                        accumulated_pnl=self._sequence.accumulated_pnl,
                        last_confirmed_outcome=self._sequence.last_confirmed_outcome,
                        recovery_pending=False,
                        updated_at=self._clock.utcnow(),
                    )
                else:
                    self._sequence["status"] = "completed_success" if (out and out.result == "win") else "entire_sequence_lost"
                await self._record_sequence(info, ref)
                self._sequence = None
                self._martingale_active = False
                self.stakes.step = 0

            else:
                # Settlement is unknown or unresolved
                status = MartingaleStatus.SETTLEMENT_UNKNOWN
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.status = status
                    self._sequence.recovery_pending = False
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=status,
                        recovery_pending=False,
                        updated_at=self._clock.utcnow(),
                    )
                else:
                    self._sequence["status"] = status
                    self._sequence["step"] = info.get("stake_step", 0)
                self.stakes.step = info.get("stake_step", 0)
                await self._record_sequence(info, ref)
                self._settlement_reconcile_next_at = self._clock.monotonic() + self._settlement_reconcile_base
                if self._wake is not None:
                    self._wake.set()

        if not self._trackers and not self.sequence_protected:
            self.stakes.step = 0
            if completed and asset_id:
                self._schedule_reassessment(broker, asset_id)

    async def _check_payout_floor(self, broker: BrokerClient, s: TradingSettings) -> None:
        """Rotate away when the active asset's live payout drops below 80%."""
        now = self._clock.monotonic()
        if now - self._payout_checked_at < PAYOUT_CHECK_SECONDS or self.is_rotation_locked:
            return
        self._payout_checked_at = now
        reader = getattr(broker, 'rotation_market', None)
        if not callable(reader):
            return
        asset = self._selected_asset or s.symbol_otc
        try:
            payout = await asyncio.wait_for(broker.payout(asset), timeout=5)
        except asyncio.CancelledError:
            raise
        except Exception:
            self._low_payout_count = 0
            self._low_payout_since = None
            return                      # unknown payout never forces a switch
        if isinstance(payout, (int, float)) and not isinstance(payout, bool) and 0 <= payout < PAYOUT_FLOOR:
            self._low_payout_count += 1
            if self._low_payout_since is None:
                self._low_payout_since = now
            if self._low_payout_count >= 2 or (now - self._low_payout_since >= 15.0):
                self._rotation_pending = (asset, display_asset_name(asset), 'payout')
                self._low_payout_count = 0
                self._low_payout_since = None
        else:
            self._low_payout_count = 0
            self._low_payout_since = None

    async def _rotate_asset(self, broker: BrokerClient, old_symbol: str, old_name: str, reason: str = 'loss') -> str | None:
        """Read once, persist once, then announce success."""
        async with self._execution_lock:
            if self._stop.is_set() or self.is_rotation_locked:
                self._rotation_pending = None
                return None
            self._rotation_retry_at = self._clock.monotonic() + 10
            original = self.settings
            reader = getattr(broker, 'rotation_market', None)
            if not callable(reader):
                self._note('rotation_market_unavailable')
                self._rotation_pending = None
                self._idle_since = self._clock.monotonic()
                return None
            try:
                rows, payouts = await asyncio.wait_for(reader(), timeout=12)
                now = self._clock.monotonic()
                self._cooldown = {k: v for k, v in self._cooldown.items() if v > now}
                active_cooling = set(self._cooldown)
                if reason == 'idle':
                    active_cooling.discard(old_symbol)
                else:
                    self._cooldown[old_symbol] = now + (ROTATION_COOLDOWN_SECONDS if reason == 'loss' else 120)
                    active_cooling.add(old_symbol)

                picked = await scan_and_select_best_asset(
                    broker, rows, payouts, old_symbol, original.min_payout, active_cooling,
                    buffer=self._market_buffer, allow_payout_fallback=True,
                    allow_current=(reason == 'idle'))
                if picked is not None and picked[0] == old_symbol:
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                    if self._wake is not None:
                        self._wake.set()
                    return old_symbol
                if picked is None:
                    self._note('no_eligible_rotation_asset')
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                    return None
                if self.settings != original or self._stop.is_set() or self.is_rotation_locked:
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                    return None
                symbol, payout, _score = picked
                self._cooldown[old_symbol] = now + ROTATION_COOLDOWN_SECONDS

                # Verify candidate feed and payout availability before locking onto it
                try:
                    check_payout = await asyncio.wait_for(broker.payout(symbol), timeout=3.0)
                    if (isinstance(check_payout, bool) or not isinstance(check_payout, (int, float))
                            or not max(PAYOUT_FLOOR, original.min_payout) <= check_payout <= 100):
                        self._note('candidate_payout_unavailable')
                        self._cooldown[symbol] = now + 120
                        self._rotation_pending = None
                        self._idle_since = self._clock.monotonic()
                        return None
                except Exception:
                    self._note('candidate_feed_unavailable')
                    self._cooldown[symbol] = now + 120
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                    return None

                updated = replace(original, symbol_otc=symbol, route_assets=())
                await self._repo.save_settings(self.user_id, updated)
                if self.settings != original or self._stop.is_set() or self.is_rotation_locked:
                    self._rotation_pending = None
                    self._idle_since = self._clock.monotonic()
                    return None
                self.settings = updated
                self._selected_asset = symbol
                self.stakes.step = 0
                self.stakes.reset_asset_losses()
                self._pending.clear()
                self._rotation_pending = None
                self.rotation = {
                    'old_asset': old_symbol,
                    'old_name': old_name,
                    'asset': symbol,
                    'payout': payout,
                    'reason': reason,
                    'alerted': True,
                }
                self._idle_since = self._clock.monotonic()
                self._low_payout_count = 0
                self._low_payout_since = None
                text = asset_switched_text(old_asset=old_name, new_asset=display_asset_name(symbol), payout=payout)
                if reason != 'loss':
                    text = text.replace('Loss limit reached', {'win': 'Martingale cycle completed',
                                                               'payout': 'Payout dropped below 80%'}.get(
                                            reason, '5-minute inactivity limit reached'))
                self._alert_rotation(text, asset=symbol, reason=reason)
                if self._wake is not None:
                    self._wake.set()
                return symbol
            except asyncio.CancelledError:
                self._rotation_pending = None
                raise
            except Exception as exc:
                self._note('asset_rotation_unavailable')
                self._rotation_pending = None
                self._idle_since = self._clock.monotonic()
                log.warning('asset rotation deferred for user %s (%s)', self.user_id, type(exc).__name__)
                return None

    def _recovery_decision(self, result: str | None, info: dict) -> Decision | None:
        """Martingale: after a loss that moved the ladder up (step 1 = x2, step 2 = x4), re-enter at once on
        the same asset and direction. A win, or a loss on the last step, resets to base and waits for a signal."""
        s = self.settings
        stake_mode = self.experiment.trading_type if self.experiment else s.stake_mode
        if result not in ("loss", "draw") or stake_mode != "martingale" or self.stakes.step == 0 or not info.get("asset_id"):
            return None
        meta = {k: v for k, v in (info.get("meta") or {}).items() if k not in ("signal_id", "source")}
        meta["martingale_recovery"] = True
        meta["original_direction"] = info.get("original_direction", meta.get("original_direction", info["direction"]))
        expiry = info.get("expiry_seconds") or (self.experiment.expiry_seconds if self.experiment else TRADE_EXPIRY_SECONDS)
        return Decision(info["asset_id"], info["direction"], expiry, info.get("reason") or "", meta)

    # -- daily summary ------------------------------------------------------------------------
    async def _on_settled(self, mode: str) -> None:
        """After a settlement: on the first result of a new UTC day, summarize the previous day once."""
        today = utc_day_start(self._clock.utcnow())
        prev, self._summary_day = self._summary_day, today
        if prev is not None and prev != today:
            await self._daily_summary(prev, mode, "day_end")

    async def _daily_summary(self, day: datetime, mode: str, reason: str) -> None:
        """Total trades, win rate and realized P/L for one UTC day and account. Sent at most once per day
        and trigger (day end, daily limit, bot stopped); never raises and never blocks trading for long."""
        key = (day.date().isoformat(), mode, reason)
        if key in self._summaries_sent:
            return
        try:
            end = day + timedelta(days=1)
            rows = [t for t in await self._repo.recent_trades(self.user_id, 500)
                    if t.mode == mode and t.opened_at is not None and day <= t.opened_at < end]
            stats = summarize(rows)
            if not stats["settled"]:
                return
            if len(self._summaries_sent) >= 16:
                self._summaries_sent.clear()
            self._summaries_sent.add(key)
            self._alert(daily_summary_text(mode=mode, day=key[0], trades=stats["settled"], wins=stats["wins"],
                                           losses=stats["losses"], draws=stats["draws"],
                                           win_rate=stats["win_rate"], pnl=stats["net_profit"]))
        except Exception:
            log.info("daily summary failed for user %s", self.user_id)

    async def _adopt_open_trades(self, broker: BrokerClient, mode: str) -> None:
        for t in await self._repo.open_trades(self.user_id):
            if t.mode != mode or t.client_ref in self._trackers:
                continue
            if not t.broker_trade_id:   # crashed before the broker acknowledged it
                await self._repo.update_trade(self.user_id, t.client_ref, status="unknown", error="no broker acknowledgement")
                continue
            meta = t.meta or {}
            self._spawn_tracker(broker, t.client_ref, t.broker_trade_id, t.stake, t.payout, 90,
                                info={"mode": t.mode, "asset": str(meta.get("asset_name") or t.asset),
                                      "asset_id": t.asset,
                                      "direction": t.direction, "setup": t.reason or "",
                                      "stake_step": meta.get("stake_step", 0),
                                      "original_direction": meta.get("original_direction", t.direction),
                                      "sequence_id": meta.get("sequence_id"),
                                      "meta": meta,
                                      "settings": self.settings,
                                      "effective_settings": self._effective_settings(self.settings),
                                      "expiry_seconds": t.expiry_seconds})

    async def _record_sequence(self, info: dict, ref: str) -> None:
        if not self._sequence or not ref:
            return
        try:
            trades = await self._repo.recent_trades(self.user_id, 10)
            target = next((t for t in trades if t.client_ref == ref), None)
            if target:
                meta = dict(target.meta or {})
                meta["sequence_id"] = self._sequence.get("id")
                meta["sequence_status"] = self._sequence.get("status")
                meta["sequence_step"] = self._sequence.get("step")
                await self._repo.update_trade(self.user_id, ref, meta=meta)
        except Exception:
            log.warning("failed to record sequence for trade %s", ref)

    async def _process_recovery(self, broker: BrokerClient) -> None:
        if not self._recovery_pending or self._trackers or self._stop.is_set():
            return
        if self._sequence and isinstance(self._sequence, MartingaleSequenceRecord):
            if self._sequence.status not in (MartingaleStatus.RECOVERY_PENDING, MartingaleStatus.PAUSED) or not self._sequence.recovery_pending:
                log.info("Recovery aborted for sequence %s: status is %s (recovery_pending=%s)",
                         self._sequence.sequence_id, self._sequence.status, self._sequence.recovery_pending)
                self._recovery_pending = None
                return
        recover, info = self._recovery_pending
        ref = info.get("ref", "")
        now = self._clock.utcnow().timestamp()

        settled_at_ts = info.get("settled_at_ts", now)
        if now - settled_at_ts > RECOVERY_MAX_GRACE_SECONDS:
            seq_id = getattr(self._sequence, "sequence_id", None) or (self._sequence.get("id") if isinstance(self._sequence, dict) else "")
            log.info("recovery expired for sequence %s (grace window %ss exceeded)", seq_id, RECOVERY_MAX_GRACE_SECONDS)
            if self._sequence:
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.status = MartingaleStatus.EXPIRED
                    self._sequence.recovery_pending = False
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=MartingaleStatus.EXPIRED,
                        recovery_pending=False,
                        updated_at=self._clock.utcnow(),
                    )
                elif isinstance(self._sequence, dict):
                    self._sequence["status"] = "expired"
                    await self._record_sequence(info, ref)
                self._sequence = None
            self._recovery_pending = None
            self._martingale_active = False
            self.stakes.step = 0
            return

        reader = getattr(broker, "candle_history", None)
        if not callable(reader):
            retries = info.get("recovery_retries", 0) + 1
            info["recovery_retries"] = retries
            backoff = min(15.0, 3.0 + 1.5 * retries)
            self._recovery_retry_at = self._clock.monotonic() + backoff
            log.info("Broker candle history reader unavailable for %s; retrying in %.1fs", recover.asset, backoff)
            return

        candles = ()
        try:
            raw = await asyncio.wait_for(reader(recover.asset, 60, 60 * 35), timeout=5)
            readiness = ready_history(raw, now)
            candles = readiness.candles if readiness.ready else ()
        except Exception:
            candles = ()

        orig_context = (
            recover.meta.get("original_context")
            or info.get("meta", {}).get("original_context")
            or {}
        )
        mrvc_result = validate_recovery_thesis(candles, orig_context, now)
        self.last_intelligence["mrvc"] = {
            "decision": mrvc_result.decision.value,
            "reason": mrvc_result.reason,
            "asset": recover.asset,
            "at": now,
        }
        if getattr(mrvc_result, "msa", None) is not None:
            self.last_intelligence["msa"] = mrvc_result.msa.to_dict()

        if mrvc_result.decision == MRVCDecision.INVALIDATED:
            log.info("MRVC invalidated recovery for user %s on %s: %s", self.user_id, recover.asset, mrvc_result.reason)
            self._alert(
                f"⚠️ Martingale Recovery Aborted: Market structure invalidated setup thesis ({mrvc_result.reason}). Resetting sequence."
            )
            if self._sequence:
                if isinstance(self._sequence, MartingaleSequenceRecord):
                    self._sequence.status = MartingaleStatus.MRVC_INVALIDATED
                    self._sequence.recovery_pending = False
                    await self._repo.update_martingale_sequence(
                        self._sequence.sequence_id,
                        status=MartingaleStatus.MRVC_INVALIDATED,
                        recovery_pending=False,
                        updated_at=self._clock.utcnow(),
                    )
                elif isinstance(self._sequence, dict):
                    self._sequence["status"] = "mrvc_invalidated"
                    await self._record_sequence(info, ref)
                self._sequence = None
            self._recovery_pending = None
            self._martingale_active = False
            self.stakes.step = 0
            self._schedule_reassessment(broker, recover.asset)
            return

        if mrvc_result.decision in (MRVCDecision.DATA_UNAVAILABLE, MRVCDecision.UNCERTAIN):
            retries = info.get("recovery_retries", 0) + 1
            info["recovery_retries"] = retries
            backoff = min(15.0, 3.0 + 1.5 * retries)
            self._recovery_retry_at = self._clock.monotonic() + backoff
            log.info(
                "Recovery thesis check for user %s returned %s (%s); retrying in %.1fs (retry #%s, elapsed %.1fs/%.1fs)",
                self.user_id, mrvc_result.decision.value, mrvc_result.reason, backoff, retries, now - settled_at_ts, RECOVERY_MAX_GRACE_SECONDS
            )
            return

        recover.meta["mrvc_approved_at"] = now
        recover.meta["msa_approved_at"] = now
        if self._sequence:
            seq_id = getattr(self._sequence, "sequence_id", None) or (self._sequence.get("id") if isinstance(self._sequence, dict) else None)
            if seq_id:
                recover.meta["sequence_id"] = seq_id
        self._recovery_pending = None
        try:
            await self._try_trade(broker, recover, self.settings, (), pushed=True)
        except Exception as exc:
            log.warning("martingale recovery trade failed for user %s (%s)", self.user_id, type(exc).__name__)
            self._recovery_pending = (recover, info)
            self._recovery_retry_at = self._clock.monotonic() + 5.0

    def _schedule_reassessment(self, broker: BrokerClient, asset_id: str) -> None:
        if self.is_rotation_locked or self._rotation_pending:
            return
        if self._intelligence_task and not self._intelligence_task.done():
            return
        self._intelligence_task = asyncio.create_task(
            self._run_reselection(broker, asset_id),
            name=f"reselection-{self.user_id}"
        )

    async def _run_reselection(self, broker: BrokerClient, current_asset: str) -> None:
        async with self._intelligence_lock:
            try:
                reader = getattr(broker, "candle_history", None)
                if not callable(reader):
                    return
                if self.is_rotation_locked or self._stop.is_set():
                    return
                now = self._clock.utcnow().timestamp()
                try:
                    payouts = await broker.payouts()
                except Exception as exc:
                    log.warning("Broker payouts query failed during reselection (%s)", exc)
                    payouts = {}
                if not payouts:
                    log.info("No live payouts available for reselection; skipping cycle")
                    return
                rows = []
                assets_fn = getattr(broker, "assets", None)
                if callable(assets_fn):
                    rows = await assets_fn()
                if not rows:
                    rows = [{"symbol": s, "is_active": True} for s in payouts.keys()]

                cooling = frozenset([current_asset]) if (now - self._last_reselection_switch < SWITCH_COOLDOWN_SECONDS) else frozenset()

                eval_res = await evaluate_assets(
                    broker, rows, payouts, current_asset,
                    minimum=self.settings.min_payout, now=now, cooling=cooling,
                    buffer=self._market_buffer
                )
                self.last_intelligence["reselection"] = {
                    "chosen": eval_res.chosen,
                    "reason": eval_res.reason,
                    "ranking": eval_res.ranking[:5],
                    "at": now,
                }
                if eval_res.chosen is None:
                    self._selection_idle = True
                    log.info("No ready eligible asset found during reselection; setting worker idle")
                    return

                self._selection_idle = False
                if eval_res.chosen != current_asset:
                    if now - self._last_reselection_switch < SWITCH_COOLDOWN_SECONDS:
                        return
                    async with self._execution_lock:
                        if self.is_rotation_locked or self._stop.is_set():
                            return
                        old_symbol = self.settings.symbol_otc
                        new_symbol = eval_res.chosen
                        self._last_reselection_switch = now
                        self._selection_after = self._clock.utcnow()
                        updated = replace(self.settings, symbol_otc=new_symbol)
                        await self._repo.save_settings(self.user_id, updated)
                        self.settings = updated
                        if eval_res.chosen in eval_res.histories:
                            self._warm_history[new_symbol] = eval_res.histories[new_symbol]
                        self._selected_asset = new_symbol
                        self._alert_rotation(
                            f"🔄 Asset Rotated: Switched active asset to {new_symbol} (Payout: {eval_res.payout}%, Score leader).",
                            asset=new_symbol,
                            reason="reselection",
                        )
                        if self._wake:
                            self._wake.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("error in reselection task for %s: %s", self.user_id, exc)
