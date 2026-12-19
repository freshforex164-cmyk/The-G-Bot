from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from ..auth.health import SessionHealth
from ..clock import Clock, utc_day_start
from ..config import Config
from ..errors import AutotradeError, ReauthRequired, SettingsError
from ..market.feed import SharedMarketFeed
from ..storage.repo import Repository
from ..vault.service import TokenVault
from .broker import BrokerClient
from .balance_pool import BalancePool
from .models import DEMO, LIVE, MARTINGALE, MARTINGALE_MIN_BALANCE, OPTIONAL_LIMITS, Decision, TradingSettings
from .risk import RiskManager
from .strategy import STRATEGIES
from .worker import UserWorker, WorkerStatus
from .experiment import ExperimentConfig, ExperimentState
from lab_diagnostics import traced
from .statistics import calculate_actual_statistics, calculate_shadow_statistics
from datetime import datetime, timezone
from dataclasses import replace

log = logging.getLogger("autotrade.manager")


class TradingHalted(AutotradeError):
    pass


class CapacityError(AutotradeError):
    pass


class LiveDisabled(AutotradeError):
    pass


class ServiceUnavailable(AutotradeError):
    pass


_TERMINAL = {WorkerStatus.STOPPED, WorkerStatus.ERROR, WorkerStatus.REAUTH_REQUIRED}


class TradingManager:
    """Supervisor: owns the per-user workers, applies settings, enforces global switches."""

    def __init__(self, *, cfg: Config, repo: Repository, vault: TokenVault, health: SessionHealth,
                 feed: SharedMarketFeed, broker_factory: Callable[[str], BrokerClient],
                 risk: RiskManager | None = None, clock: Clock | None = None,
                 reconnect_base: float = 2.0, notifier: Any = None, token_service: Any = None, entitlements: Any = None):
        self._reconnect_base = reconnect_base
        self._notifier = notifier
        self.token_service = token_service
        self.entitlements = entitlements
        self.cfg, self.repo, self.vault, self.health, self.feed = cfg, repo, vault, health, feed
        self._factory = broker_factory
        self._risk = risk or RiskManager()
        self._clock = clock or Clock()
        self._balances = BalancePool(repo, vault, broker_factory, self._clock,
                                     limit=min(16, max(2, cfg.max_workers * 2)),
                                     on_expired=self._on_session_expired)
        self._expiry_notified: set[tuple[str, str]] = set()
        if hasattr(health, "attach_pool"):
            health.attach_pool(self._balances)
        self.halted = cfg.trading_halted
        self._workers: dict[str, UserWorker] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._starting: set[str] = set()

    async def _on_session_expired(self, user_id: str, kind: str, reason: str) -> None:
        """A stored session was rejected by the broker: mark it expired and prompt /at_login (once)."""
        await self.vault.mark_expired(user_id, kind, reason)
        key = (user_id, kind)
        if key in self._expiry_notified:
            return
        if len(self._expiry_notified) >= 10000:      # bounded: never grows with abandoned users
            self._expiry_notified.clear()
        self._expiry_notified.add(key)
        try:
            await self.repo.audit(user_id, "session_expired", {"kind": kind})
        except Exception:
            pass
        if self._notifier is not None:
            from ..notify import session_expired_text
            try:
                self._notifier.send(user_id, session_expired_text(kind))
            except Exception:
                log.info("could not send the re-login prompt for user %s", user_id)

    def _session_renewed(self, user_id: str, kinds) -> None:
        for kind in kinds:
            self._expiry_notified.discard((user_id, kind))

    def _lock(self, user_id: str) -> asyncio.Lock:
        return self._locks.setdefault(user_id, asyncio.Lock())

    def is_running(self, user_id: str) -> bool:
        t = self._tasks.get(user_id)
        return bool(t and not t.done())

    # -- start / stop -------------------------------------------------------------------------
    async def start(self, user_id: str) -> dict[str, Any]:
        async with self._lock(user_id):
            if self.is_running(user_id):
                w = self._workers.get(user_id)
                if w and not w._stop.is_set():
                    return w.snapshot()
                # Previous worker is stopping: wait for task to finish cleanly
                old_task = self._tasks.get(user_id)
                if old_task:
                    try:
                        await asyncio.wait_for(asyncio.shield(old_task), timeout=5.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        old_task.cancel()
                        await asyncio.gather(old_task, return_exceptions=True)
            if self.halted:
                raise TradingHalted("trading is halted by the operator")
            if sum(1 for u in self._tasks if self.is_running(u)) + len(self._starting) >= self.cfg.max_workers:
                raise CapacityError("the service is at capacity, try again later")
            # Admission is atomic in this event loop, before any external await.
            self._starting.add(user_id)
            try:
                s = await self.repo.get_settings(user_id)
                if s.mode == LIVE and not (self.cfg.allow_live and s.live_confirmed):
                    raise LiveDisabled("live trading is not enabled")
                s.validate(self.cfg)
                kind = "demo" if s.mode == DEMO else "real"
                if kind == "real" and getattr(self, "entitlements", None) is not None:
                    access = await self.entitlements.check_access(user_id, "auto_trade_real")
                    if not access.allowed:
                        raise LiveDisabled(access.reason)
                # One socket: the health check opens (or reuses) the pooled connection and the worker adopts it.
                res = await self.health.check(user_id, kind, keep=True)
                if not res.ok:
                    if res.status in ("missing", "expired"):
                        raise ReauthRequired(kind, res.status)
                    raise ServiceUnavailable(f"broker unreachable: {res.reason}")
                await self._qualify_martingale(user_id, s)
                worker = UserWorker(user_id, repo=self.repo, vault=self.vault, feed=self.feed,
                                    broker_factory=self._factory, risk=self._risk, clock=self._clock,
                                    is_halted=lambda: self.halted, reconnect_base=self._reconnect_base,
                                    notifier=self._notifier, on_session_expired=self._on_session_expired,
                                    adopt=lambda k, u=user_id: self._balances.take(u, k),
                                    token_service=self.token_service)
                worker.apply_settings(s)
                self._workers[user_id] = worker
                task = asyncio.create_task(worker.run(), name=f"worker:{user_id}")
                task.add_done_callback(lambda t, u=user_id: self._on_done(u, t))
                self._tasks[user_id] = task
                await worker._persist()
                await self.repo.audit(user_id, "bot_started", {"mode": s.mode})
                return worker.snapshot()
            finally:
                self._starting.discard(user_id)

    def _on_done(self, user_id: str, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            log.error("worker for user %s ended with %s", user_id, type(task.exception()).__name__)

    async def stop(self, user_id: str, drain: bool = True) -> dict[str, Any]:
        async with self._lock(user_id):
            worker, task = self._workers.get(user_id), self._tasks.get(user_id)
            if worker is None or task is None or task.done():
                await self._mark_stopped(user_id)
                return {"status": WorkerStatus.STOPPED.value}
            worker.request_stop(drain=drain)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=180 if drain else 10)
        except asyncio.TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.repo.audit(user_id, "bot_stopped", {})
        return worker.snapshot()

    async def _mark_stopped(self, user_id: str) -> None:
        from ..storage.repo import BotState
        await self.repo.set_bot_state(BotState(user_id, False, "stopped", None, self._clock.utcnow()))

    # -- settings -----------------------------------------------------------------------------
    async def update_settings(self, user_id: str, patch: dict[str, Any], confirm_live: bool = False) -> TradingSettings:
        async with self._lock(user_id):
            cur = await self.repo.get_settings(user_id)
            changes = {k: v for k, v in patch.items() if v is not None}
            for name in OPTIONAL_LIMITS:          # 0 turns an optional limit off
                if name in changes and changes[name] == 0:
                    changes[name] = None
            if "strategy" in changes and changes["strategy"] not in STRATEGIES:
                raise SettingsError("unknown strategy")
            if "mode" in changes and changes["mode"] != cur.mode:
                if changes["mode"] == LIVE:
                    if not self.cfg.allow_live:
                        raise LiveDisabled("live trading is not enabled on this service")
                    if not confirm_live:
                        raise SettingsError("switching to live requires confirm_live=true")
                    if (await self.vault.status(user_id))["real"]["status"] != "active":
                        raise ReauthRequired("real", "no active real-account session")
                    changes["live_confirmed"] = True
                else:
                    changes["live_confirmed"] = False
            elif "mode" in changes:
                changes.pop("mode")
            if "route_assets" in changes:
                changes["route_assets"] = tuple(str(a) for a in changes["route_assets"])
            new = cur.with_changes(**changes).validate(self.cfg)
            worker = self._workers.get(user_id)
            if worker and hasattr(worker, "assert_configuration_change"):
                worker.assert_configuration_change(new)
            if new.stake_mode == MARTINGALE and cur.stake_mode != MARTINGALE:
                await self._qualify_martingale(user_id, new)
            if worker and hasattr(worker, "_execution_lock"):
                if hasattr(worker, "assert_configuration_change"):
                    worker.assert_configuration_change(new)
                # Serialize persistence and application with order submission / rotation.
                async with worker._execution_lock:
                    if getattr(worker, "sequence_protected", False) and new != worker.settings:
                        raise SettingsError("Wait for the unresolved Martingale sequence before changing settings.")
                    await self.repo.save_settings(user_id, new)
                    worker.settings = new
                if hasattr(worker, "apply_settings"):
                    worker.apply_settings(new)
            else:
                await self.repo.save_settings(user_id, new)
            worker = self._workers.get(user_id)
            if worker and self.is_running(user_id):
                worker.apply_settings(new)
            await self.repo.audit(user_id, "settings_changed", {"fields": sorted(changes), "mode": new.mode})
            return new

    async def _qualify_martingale(self, user_id: str, settings: TradingSettings) -> None:
        if settings.stake_mode != MARTINGALE:
            return
        kind = "demo" if settings.mode == DEMO else "real"
        value, error = await self._read_balance_once(user_id, kind)
        if value is None or error:
            # A brief broker hiccup must not block start: use the last confirmed reading (<= 15 min old).
            try:
                row = (await self.repo.get_balances(user_id)).get(kind)
                age = (self._clock.utcnow() - row.at).total_seconds() if row else None
                if row is not None and age is not None and age <= 900:
                    value, error = float(row.balance), None
            except Exception:
                log.warning("could not read saved balance for user %s", user_id)
        if value is None or error:
            raise SettingsError("Cannot verify your account balance. Reconnect and try again, or choose Fixed mode.")
        if value < MARTINGALE_MIN_BALANCE:
            action = "Top up your Demo account or choose Fixed mode." if kind == "demo" else "Add funds or choose Fixed mode."
            raise SettingsError(f"Martingale requires at least $20 in your {kind.title()} account; balance is ${value:.2f}. {action}")

    async def reset_to_demo(self, user_id: str, reason: str) -> None:
        """Called after a fresh login: Live must be re-confirmed explicitly."""
        cur = await self.repo.get_settings(user_id)
        if cur.mode == LIVE or cur.live_confirmed:
            new = cur.with_changes(mode=DEMO, live_confirmed=False)
            await self.repo.save_settings(user_id, new)
            worker = self._workers.get(user_id)
            if worker and self.is_running(user_id):
                worker.apply_settings(new)
            await self.repo.audit(user_id, "reset_to_demo", {"reason": reason})

    # -- session reuse -------------------------------------------------------------------------
    async def reusable_session(self, user_id: str) -> dict[str, Any] | None:
        """The saved session for the selected mode, if it can still be used: no new browser sign-in then.
        A running bot proves its session (a second connection could kick it). Otherwise one WebSocket
        check; only an explicit broker rejection (auth_error) means a fresh browser login is needed.
        Network trouble keeps the token: launching Chromium then would only add more login traffic."""
        status = await self.vault.status(user_id)
        mode = (await self.repo.get_settings(user_id)).mode
        kind = "demo" if mode == DEMO else "real"
        if status.get(kind, {}).get("status") != "active":
            return None
        active = sorted(k for k, v in status.items() if v.get("status") == "active")
        if self.is_running(user_id):
            return {"kinds": active, "verified": True}
        res = await self.health.check(user_id, kind)
        if res.status in ("missing", "expired"):
            return None
        return {"kinds": sorted(k for k, v in (await self.vault.status(user_id)).items()
                                if v.get("status") == "active"), "verified": res.ok}

    # -- GBot signals -------------------------------------------------------------------------
    async def submit_signal(self, user_id: str, decision: Decision) -> dict[str, Any]:
        """Hand a signal the user just received in Telegram to their running bot. Never raises for
        users without a running bot: most subscribers do not auto-trade."""
        worker = self._workers.get(user_id)
        if worker is None or not self.is_running(user_id):
            return {"accepted": False, "reason": "not_running"}
        if self.halted:
            return {"accepted": False, "reason": "trading_halted"}
        reason = worker.submit_signal(decision)
        return {"accepted": reason == "queued", "reason": reason}

    def active_users(self) -> list[str]:
        """GBot's "who is auto-trading" list: users whose bot is on and places GBot signals.
        Only these users get trade hand-offs (and no raw signal cards) from GBot."""
        return sorted(u for u, w in self._workers.items() if self.is_running(u) and w.follows_signals)

    def rotations(self) -> dict[str, dict]:
        return {u: dict(w.rotation) for u, w in self._workers.items()
                if self.is_running(u) and w.rotation is not None and w.settings.follow_signals}

    def acknowledge_rotation(self, user_id: str, asset: str) -> bool:
        worker = self._workers.get(user_id)
        return bool(worker and self.is_running(user_id) and worker.acknowledge_rotation(asset))

    async def balance(self, user_id: str, fresh: bool = True) -> dict[str, Any]:
        """Always query the selected user's live account; never fall back to saved balances."""
        s = await self.repo.get_settings(user_id)
        kind = "demo" if s.mode == DEMO else "real"
        value, error = await self._read_balance_once(user_id, kind)
        return {"account": kind, "balance": value, "fresh": value is not None,
                "at": self._clock.utcnow().isoformat() if value is not None else None, "error": error}

    async def connect_new_sessions(self, user_id: str, kinds: list[str]) -> dict[str, Any]:
        """Right after a login: open a WebSocket with each newly captured session, confirm the broker
        accepts it and read that account's own balance. Never places a trade."""
        out: dict[str, Any] = {}
        self._session_renewed(user_id, kinds)
        for kind in kinds:
            value, error = await self._read_balance_once(user_id, kind)
            out[kind] = {"balance": value, "error": error}
        return out

    async def _read_balance_once(self, user_id: str, kind: str) -> tuple[float | None, str | None]:
        from ..errors import VaultError
        from ..storage.repo import BalanceRow
        worker = self._workers.get(user_id)
        if worker is not None and self.is_running(user_id):
            # A slow live worker must not cause a second socket on its account.
            if worker.balance_kind in (None, kind):
                value = await worker.refresh_balance_now()
                if worker.balance_kind != kind:
                    value = None
                return value, None if value is not None else "balance_unavailable"
        try:
            ssid = await self.vault.get(user_id, kind)
        except VaultError:
            return None, "session_unreadable"
        if ssid is None:
            return None, "no_session"
        try:
            async with self._balances.connection(user_id, kind) as broker:
                raw = await asyncio.wait_for(broker.balance(), timeout=10)
        except Exception as exc:
            from ..errors import SessionExpired
            from .broker import map_exception
            from ..errors import RateLimited
            mapped = map_exception(exc)
            if isinstance(mapped, SessionExpired):
                return None, "session_expired"     # the pool closed it, marked it expired and asked for /at_login
            if isinstance(mapped, RateLimited):
                return None, "rate_limited"        # no new socket until the broker's pause is over
            return None, "broker_unreachable"
        if raw is None or float(raw) < 0:
            return None, "balance_unavailable"
        value = round(float(raw), 2)
        try:
            await self.repo.save_balance(BalanceRow(user_id, kind, value, self._clock.utcnow()))
        except Exception:
            log.warning("could not persist balance for user %s", user_id)
        return value, None

    # -- reporting ----------------------------------------------------------------------------
    async def stats(self, user_id: str) -> dict[str, Any]:
        s = await self.repo.get_settings(user_id)
        now = self._clock.utcnow()
        day = utc_day_start(now)
        worker = self._workers.get(user_id)
        running = self.is_running(user_id)
        state = await self.repo.get_bot_state(user_id)
        bot = worker.snapshot() if worker and (running or worker.status in _TERMINAL) else \
            {"status": state.status if state else "stopped", "last_error": state.last_error if state else None,
             "open_trades": 0, "last_skip_reason": None}
        mode_kind = "demo" if s.mode == DEMO else "real"
        live = await self.balance(user_id)
        bot = {**bot, "balance": live["balance"], "balance_account": mode_kind, "balance_at": live["at"]}
        return {
            "bot": {**bot, "running": running, "halted_by_operator": self.halted},
            "mode": s.mode,
            "settings": s.to_dict(),
            "sessions": await self.vault.status(user_id),
            "routing": {"min_payout": s.min_payout, "route_assets": list(s.route_assets),
                        "last_route": bot.get("last_route")},
            "today": {**(await self.repo.trade_stats(user_id, day, s.mode)),
                      "realized_pnl": await self.repo.realized_pnl_since(user_id, day, s.mode),
                      "stop_loss": s.daily_stop_loss, "take_profit": s.daily_take_profit,
                      "stop_balance": s.stop_balance},
            "all_time": await self.repo.trade_stats(user_id, None, s.mode),
            "recent_trades": [
                {"opened_at": t.opened_at.isoformat() if t.opened_at else None, "mode": t.mode, "asset": t.asset,
                 "direction": t.direction, "stake": t.stake, "status": t.status, "outcome": t.outcome,
                 "profit": t.profit, "payout": t.payout, "reason": t.reason}
                for t in await self.repo.recent_trades(user_id, 20, s.mode)],
        }

    # -- lifecycle ----------------------------------------------------------------------------
    async def resume_all(self) -> int:
        """After a restart, resume bots that were running. Failures are per-user and isolated."""
        n = 0
        for user_id in await self.repo.list_desired_running():
            try:
                await self.start(user_id)
                n += 1
            except Exception as exc:
                log.warning("could not resume user %s: %s", user_id, type(exc).__name__)
                await self._mark_stopped(user_id)
        return n

    @traced("MANAGER")
    def set_experiment(self, user_id: str, exp: ExperimentConfig | None) -> None:
        worker = self._workers.get(user_id)
        if worker is None:
            if exp is not None and exp.status == "running":
                raise SettingsError("Experiment requires an active verified Demo account.")
            return
        if getattr(worker, "sequence_protected", False) and exp != getattr(worker, "experiment", None):
            raise SettingsError("An unresolved Martingale sequence owns its experiment; stop trading before changing experiments.")
        if hasattr(worker, "_execution_lock") and worker._execution_lock.locked() and exp != getattr(worker, "experiment", None):
            raise SettingsError("An order decision is in progress; retry the experiment change shortly.")
        if exp is not None and exp.status == "running":
            if worker.settings.mode != DEMO or worker._client_is_demo is not True or worker._broker is None or worker.status not in (WorkerStatus.RUNNING, WorkerStatus.PAUSED):
                raise SettingsError("Experiment requires an active verified Demo account.")
        states = getattr(self, "_lab_paused_states", None)
        if states is None:
            self._lab_paused_states = states = {}
        key = (user_id, exp.id) if exp is not None else None
        if exp is not None and exp.status in ("paused", "stopped"):
            if exp.status == "paused" and worker.experiment is not None and worker.experiment.id == exp.id:
                states[key] = worker.experiment_state
            elif exp.status == "stopped":
                states.pop(key, None)
            # No experimental direction/stake overrides while paused or stopped.
            worker.set_experiment(None)
        elif key in states and states[key] is not None:
            worker.experiment = exp
            worker.experiment_state = states.pop(key)
            worker.experiment_state.config = exp
            worker.experiment_state.status = exp.status
        elif exp is not None and worker.experiment is not None and worker.experiment.id == exp.id:
            worker.experiment = exp
            if worker.experiment_state is not None:
                worker.experiment_state.config = exp
                worker.experiment_state.status = exp.status
        else:
            worker.set_experiment(exp)

    def get_experiment(self, user_id: str) -> ExperimentConfig | None:
        worker = self._workers.get(user_id)
        return worker.get_experiment() if worker is not None else None

    @traced("MANAGER")
    async def lab_stats(self, user_id: str, experiment_id: str | None = None) -> dict[str, Any]:
        worker = self._workers.get(user_id)
        exp = worker.get_experiment() if worker is not None else None
        baseline = None
        stored_baseline = await self.repo.get_lab_baseline(user_id, experiment_id)
        if experiment_id is not None:
            global_baseline = await self.repo.get_lab_baseline(user_id)
            stored_baseline = max(v for v in (stored_baseline, global_baseline) if v is not None) if stored_baseline is not None or global_baseline is not None else None
            exp = await self.repo.get_experiment(experiment_id)
        if stored_baseline is None and exp and (experiment_id is None or exp.id == experiment_id):
            stored_baseline = exp.stats_baseline_at
        if stored_baseline is not None:
            baseline = datetime.fromtimestamp(stored_baseline, tz=timezone.utc)
        trades = await self.repo.get_all_trades_for_stats(user_id, since=baseline, experiment_id=experiment_id)
        shadow_trades = await self.repo.list_shadow_trades(user_id, experiment_id=experiment_id, since=baseline)
        actual_stats = calculate_actual_statistics(trades, baseline_time=baseline, experiment_id=experiment_id)
        shadow_stats = calculate_shadow_statistics(shadow_trades, baseline_time=baseline, experiment_id=experiment_id)
        return {
            "actual": actual_stats,
            "shadow": shadow_stats,
            "experiment": exp.to_snapshot() if exp else None,
        }

    @traced("MANAGER")
    async def reset_lab_stats(self, user_id: str, experiment_id: str | None = None) -> float:
        worker = self._workers.get(user_id)
        now_ts = self._clock.utcnow().timestamp()
        await self.repo.save_lab_baseline(user_id, experiment_id, now_ts)
        if worker is not None and worker.experiment and (experiment_id is None or worker.experiment.id == experiment_id):
            updated = replace(worker.experiment, stats_baseline_at=now_ts)
            await self.repo.save_experiment(updated)
            worker.experiment = updated
            if worker.experiment_state is not None:
                worker.experiment_state.config = updated
        return now_ts

    async def admin_reconcile_sequence(
        self, user_id: str, sequence_id: str | None = None, admin_uid: str | None = None
    ) -> dict[str, Any]:
        """Administrative reconciliation mechanism for exceptional cases.
        Safely reconciles against live broker trade history and evidence.
        Never allows marking an uncertain trade as a win or loss without supporting broker evidence.
        """
        async with self._lock(user_id):
            s = await self.repo.get_settings(user_id)
            seq = await self.repo.get_active_martingale_sequence(user_id, s.mode)
            if not seq or (sequence_id and seq.sequence_id != sequence_id):
                if sequence_id:
                    seq = await self.repo.get_martingale_sequence(sequence_id)
                if not seq:
                    raise AutotradeError("no_such_sequence", "No active or matching Martingale sequence found")

            last_ref = seq.recovery_client_refs[-1] if seq.recovery_client_refs else seq.initial_client_ref
            last_trade_id = (
                seq.recovery_broker_trade_ids[-1] if seq.recovery_broker_trade_ids else seq.initial_broker_trade_id
            )
            last_trade = None
            if last_ref:
                recent = await self.repo.recent_trades(user_id, 50, mode=s.mode)
                last_trade = next((t for t in recent if t.client_ref == last_ref), None)

            trade_id = (last_trade.broker_trade_id if last_trade else None) or last_trade_id

            worker = self._workers.get(user_id)
            broker = worker._broker if (worker and worker._broker) else None
            owned_broker = False
            if broker is None:
                kind = "demo" if s.mode == "demo" else "real"
                ssid = await self.vault.get(user_id, kind)
                if not ssid:
                    raise ReauthRequired(kind, "missing")
                broker = self._factory(ssid)
                await broker.connect()
                owned_broker = True

            try:
                if not trade_id or (last_trade and last_trade.status == "failed"):
                    if worker:
                        await worker._resolve_unaccepted_submission(seq, last_trade, last_ref)
                    else:
                        from autotrade.trading.worker import MartingaleStatus
                        now = self._clock.utcnow()
                        if last_ref:
                            await self.repo.update_trade(
                                user_id, last_ref, status="failed", error="order_not_accepted", settled_at=now
                            )
                        if seq.current_step == 0:
                            seq.status = MartingaleStatus.INITIAL_TRADE_OPEN
                            seq.recovery_pending = False
                        else:
                            seq.status = MartingaleStatus.RECOVERY_PENDING
                            seq.recovery_pending = True
                        await self.repo.update_martingale_sequence(
                            seq.sequence_id, status=seq.status, recovery_pending=seq.recovery_pending, updated_at=now
                        )
                    await self.repo.audit(user_id, "admin_settlement_order_rejected", {
                        "sequence_id": seq.sequence_id,
                        "admin_uid": admin_uid,
                    })
                    return {"reconciled": True, "action": "resolved_unaccepted_order", "sequence_id": seq.sequence_id}

                out = None
                fn_outcome = getattr(broker, "outcome", None)
                if callable(fn_outcome):
                    try:
                        out = await fn_outcome(trade_id, timeout=8.0)
                    except Exception as exc:
                        log.warning("Admin reconcile broker.outcome failed for %s: %s", trade_id, exc)

                if not out or out.result not in ("win", "loss", "draw"):
                    await self.repo.audit(user_id, "admin_reconcile_rejected_no_evidence", {
                        "sequence_id": seq.sequence_id,
                        "trade_id": trade_id,
                        "admin_uid": admin_uid,
                    })
                    raise AutotradeError(
                        "broker_evidence_missing",
                        f"Broker has not confirmed settlement for trade {trade_id}. Protected state retained; cannot manufacture outcome without evidence.",
                    )

                stake = (last_trade.stake if last_trade else None) or seq.current_stake
                payout = last_trade.payout if last_trade else None
                from autotrade.trading.worker import compute_profit, MartingaleStatus
                profit = compute_profit(out, stake, payout)

                if worker:
                    await worker._apply_reconciled_settlement(broker, seq, last_trade, last_ref or "", out, profit)
                else:
                    settled_at = self._clock.utcnow()
                    if last_ref:
                        await self.repo.update_trade(
                            user_id, last_ref, status="settled", outcome=out.result, profit=profit, settled_at=settled_at
                        )
                    if out.result == "win":
                        seq.status = MartingaleStatus.COMPLETED_SUCCESS
                        seq.accumulated_pnl = round(seq.accumulated_pnl + (profit or 0.0), 2)
                        seq.last_confirmed_outcome = "win"
                        seq.recovery_pending = False
                        await self.repo.update_martingale_sequence(
                            seq.sequence_id,
                            status=seq.status,
                            accumulated_pnl=seq.accumulated_pnl,
                            last_confirmed_outcome="win",
                            recovery_pending=False,
                            updated_at=settled_at,
                        )
                    elif out.result == "loss":
                        seq.accumulated_pnl = round(seq.accumulated_pnl + (profit or 0.0), 2)
                        seq.last_confirmed_outcome = "loss"
                        if seq.current_step < 2:
                            seq.current_step += 1
                            seq.status = MartingaleStatus.RECOVERY_PENDING
                            seq.recovery_pending = True
                            await self.repo.update_martingale_sequence(
                                seq.sequence_id,
                                status=seq.status,
                                current_step=seq.current_step,
                                current_stake=s.ladder_stake(seq.current_step),
                                accumulated_pnl=seq.accumulated_pnl,
                                last_confirmed_outcome="loss",
                                recovery_pending=True,
                                updated_at=settled_at,
                            )
                        else:
                            seq.status = MartingaleStatus.COMPLETED_LOSS
                            seq.recovery_pending = False
                            await self.repo.update_martingale_sequence(
                                seq.sequence_id,
                                status=seq.status,
                                accumulated_pnl=seq.accumulated_pnl,
                                last_confirmed_outcome="loss",
                                recovery_pending=False,
                                updated_at=settled_at,
                            )
                    elif out.result == "draw":
                        seq.accumulated_pnl = round(seq.accumulated_pnl + (profit or 0.0), 2)
                        seq.last_confirmed_outcome = "draw"
                        await self.repo.update_martingale_sequence(
                            seq.sequence_id,
                            status=seq.status,
                            accumulated_pnl=seq.accumulated_pnl,
                            last_confirmed_outcome="draw",
                            updated_at=settled_at,
                        )

                await self.repo.audit(user_id, "admin_settlement_reconciled", {
                    "sequence_id": seq.sequence_id,
                    "trade_id": trade_id,
                    "outcome": out.result,
                    "profit": profit,
                    "admin_uid": admin_uid,
                    "broker_verified": True,
                })
                return {
                    "reconciled": True,
                    "sequence_id": seq.sequence_id,
                    "outcome": out.result,
                    "profit": profit,
                    "status": seq.status.value if hasattr(seq.status, "value") else str(seq.status),
                }
            finally:
                if owned_broker and broker is not None:
                    try:
                        await broker.close()
                    except Exception:
                        pass

    async def shutdown(self) -> None:
        for t in self._tasks.values():
            t.cancel()
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        await self._balances.close()
        await self.feed.aclose()
