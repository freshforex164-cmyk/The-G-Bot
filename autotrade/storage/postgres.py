from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any

from ..trading.models import MartingaleSequenceRecord, MartingaleStatus, TradeRecord, TradingSettings
from ..trading.shadow import ShadowRecord
from ..trading.experiment import ExperimentConfig
from lab_diagnostics import traced
from .repo import BalanceRow, BotState, CredentialRow
from .transient import is_transient

log = logging.getLogger("autotrade.postgres")

# Always applied at start-up (idempotent), even without AUTOTRADE_APPLY_SCHEMA, so tables added after the
# first deploy exist on databases that were set up earlier.
MIGRATIONS = """

create table if not exists autotrade_martingale_sequences (
  sequence_id              text          primary key,
  user_id                  text          not null,
  mode                     text          not null check (mode in ('demo','live')),
  asset                    text          not null,
  base_stake               numeric(12,2) not null,
  current_step             integer       not null default 0,
  current_stake            numeric(12,2) not null,
  status                   text          not null default 'IDLE'
                           check (status in (
                             'IDLE',
                             'INITIAL_TRADE_OPEN',
                             'RECOVERY_PENDING',
                             'RECOVERY_TRADE_OPEN',
                             'COMPLETED_SUCCESS',
                             'COMPLETED_LOSS',
                             'SETTLEMENT_UNKNOWN',
                             'PAUSED'
                           )),
  initial_client_ref       text,
  recovery_client_refs     jsonb         not null default '[]'::jsonb,
  initial_broker_trade_id  text,
  recovery_broker_trade_ids jsonb        not null default '[]'::jsonb,
  accumulated_pnl          numeric(12,2) not null default 0.00,
  last_confirmed_outcome   text          check (last_confirmed_outcome in ('win','loss','draw','unknown')),
  recovery_pending         boolean       not null default false,
  direction                text          not null check (direction in ('CALL','PUT')),
  meta                     jsonb         not null default '{}'::jsonb,
  created_at               timestamptz   not null default now(),
  updated_at               timestamptz   not null default now()
);
create index if not exists autotrade_martingale_seq_user on autotrade_martingale_sequences (user_id, status);
create index if not exists autotrade_martingale_seq_active on autotrade_martingale_sequences (user_id) where status in ('INITIAL_TRADE_OPEN','RECOVERY_PENDING','RECOVERY_TRADE_OPEN','SETTLEMENT_UNKNOWN','PAUSED');
alter table autotrade_martingale_sequences enable row level security;
create table if not exists autotrade_lab_baselines (
  user_id text not null,
  experiment_id text not null default '',
  baseline_at timestamptz not null,
  primary key (user_id, experiment_id)
);
alter table autotrade_lab_baselines enable row level security;

create table if not exists autotrade_balances (
  user_id    text          not null,
  kind       text          not null check (kind in ('demo','real')),
  balance    numeric(14,2) not null,
  updated_at timestamptz   not null default now(),
  primary key (user_id, kind)
);
alter table autotrade_balances enable row level security;

create table if not exists autotrade_notification_log (
  user_id     text not null,
  client_ref  text not null,
  event_type  text not null,
  created_at  timestamptz not null default now(),
  primary key (user_id, client_ref, event_type)
);
create index if not exists autotrade_notif_ref on autotrade_notification_log (client_ref);
alter table autotrade_notification_log enable row level security;

create table if not exists autotrade_shadow_trades (
  id                     text        primary key,
  experiment_id          text        not null,
  user_id                text        not null,
  asset                  text        not null,
  original_direction     text        not null,
  hypothetical_direction text        not null,
  entry_timestamp        timestamptz not null default now(),
  expiry_seconds         integer     not null,
  entry_price            numeric,
  settlement_price       numeric,
  hypothetical_outcome   text        check (hypothetical_outcome in ('win','loss','draw','incomplete')),
  status                 text        not null default 'pending' check (status in ('pending','settled','incomplete')),
  data_quality           text        not null default 'complete',
  reason                 text        not null default '',
  meta                   jsonb       not null default '{}'::jsonb,
  settled_at             timestamptz
);
create index if not exists autotrade_shadow_exp on autotrade_shadow_trades (experiment_id, entry_timestamp desc);
create index if not exists autotrade_shadow_user on autotrade_shadow_trades (user_id, entry_timestamp desc);
alter table autotrade_shadow_trades enable row level security;

create table if not exists autotrade_experiments (
  id         text        primary key,
  name       text        not null,
  config     jsonb       not null,
  updated_at timestamptz not null default now()
);
alter table autotrade_experiments enable row level security;

-- G BOT Monetization & Token Entitlement tables (Stage 1)
create table if not exists token_balances (
  user_id                text        primary key,
  daily_free             integer     not null default 0 check (daily_free >= 0),
  purchased              integer     not null default 0 check (purchased >= 0),
  referral               integer     not null default 0 check (referral >= 0),
  last_daily_grant_date  date,
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now()
);

create table if not exists token_reservations (
  id                     bigserial   primary key,
  user_id                text        not null,
  sequence_id            text        not null unique,
  amount                 integer     not null check (amount > 0),
  daily_free_amount      integer     not null default 0 check (daily_free_amount >= 0),
  purchased_amount       integer     not null default 0 check (purchased_amount >= 0),
  referral_amount        integer     not null default 0 check (referral_amount >= 0),
  status                 text        not null default 'pending'
                         check (status in ('pending', 'finalized', 'released')),
  created_at             timestamptz not null default now(),
  updated_at             timestamptz not null default now(),
  finalized_at           timestamptz,
  released_at            timestamptz,
  meta                   jsonb       not null default '{}'::jsonb
);
create index if not exists token_reservations_user on token_reservations (user_id, created_at desc);
create index if not exists token_reservations_status on token_reservations (status);

create table if not exists token_ledger (
  id                     bigserial   primary key,
  user_id                text        not null,
  transaction_type       text        not null
                         check (transaction_type in (
                           'daily_grant',
                           'daily_expiry',
                           'reservation_created',
                           'reservation_finalized',
                           'reservation_released',
                           'purchase_credit',
                           'referral_credit',
                           'refund',
                           'reversal',
                           'admin_adjustment'
                         )),
  amount                 integer     not null,
  token_source           text        not null
                         check (token_source in ('daily_free', 'purchased', 'referral', 'mixed')),
  daily_free_delta       integer     not null default 0,
  purchased_delta        integer     not null default 0,
  referral_delta         integer     not null default 0,
  sequence_id            text,
  idempotency_key        text        not null unique,
  created_at             timestamptz not null default now(),
  meta                   jsonb       not null default '{}'::jsonb
);
create index if not exists token_ledger_user on token_ledger (user_id, created_at desc);
create index if not exists token_ledger_seq on token_ledger (sequence_id) where sequence_id is not null;

alter table token_balances     enable row level security;
alter table token_reservations enable row level security;
alter table token_ledger       enable row level security;

-- G BOT Referral tables
create table if not exists referral_codes (
  user_id                text        primary key,
  code                   text        not null unique,
  created_at             timestamptz not null default now()
);

create table if not exists referral_attributions (
  id                          bigserial   primary key,
  referrer_user_id            text        not null,
  referred_user_id            text        not null unique,
  referral_code               text        not null,
  status                      text        not null default 'pending'
                              check (status in ('pending', 'qualified', 'connected', 'rewarded', 'rejected')),
  qualifying_transaction_ref  text,
  reward_amount               integer     not null default 0,
  created_at                  timestamptz not null default now(),
  qualified_at                timestamptz,
  rewarded_at                 timestamptz,
  meta                        jsonb       not null default '{}'::jsonb
);
create index if not exists referral_attributions_referrer on referral_attributions (referrer_user_id);
alter table referral_codes        enable row level security;
alter table referral_attributions enable row level security;
do $$
declare r text;
begin
  foreach r in array array['anon','authenticated'] loop
    if exists (select 1 from pg_roles where rolname = r) then
      execute format('revoke all on token_balances, token_reservations, token_ledger, referral_codes, referral_attributions from %I', r);
    end if;
  end loop;
end $$;
"""

_TRADE_COLUMNS = {"status", "broker_trade_id", "outcome", "profit", "settled_at", "error", "opened_at"}
_TRADE_SELECT = ("user_id, client_ref, mode, asset, direction, stake, expiry_seconds, status, broker_trade_id, "
                 "payout, outcome, profit, reason, meta, opened_at, settled_at, error")

_SHADOW_SELECT = ("id, experiment_id, user_id, asset, original_direction, hypothetical_direction, "
                  "entry_timestamp, expiry_seconds, entry_price, settlement_price, hypothetical_outcome, "
                  "status, data_quality, reason, meta, settled_at")
_SHADOW_COLUMNS = {"settlement_price", "hypothetical_outcome", "status", "data_quality", "settled_at", "meta"}


def _trade(r) -> TradeRecord:
    return TradeRecord(user_id=r[0], client_ref=r[1], mode=r[2], asset=r[3], direction=r[4], stake=float(r[5]),
                       expiry_seconds=r[6], status=r[7], broker_trade_id=r[8], payout=r[9], outcome=r[10],
                       profit=float(r[11]) if r[11] is not None else None, reason=r[12], meta=r[13] or {},
                       opened_at=r[14], settled_at=r[15], error=r[16])


def _shadow_record(r) -> ShadowRecord:
    return ShadowRecord(
        id=r[0], experiment_id=r[1], user_id=r[2], asset=r[3],
        original_direction=r[4], hypothetical_direction=r[5],
        entry_timestamp=r[6], expiry_seconds=r[7],
        entry_price=float(r[8]) if r[8] is not None else None,
        settlement_price=float(r[9]) if r[9] is not None else None,
        hypothetical_outcome=r[10], status=r[11], data_quality=r[12],
        reason=r[13], meta=r[14] or {}, settled_at=r[15]
    )




_MARTINGALE_SELECT = """sequence_id, user_id, mode, asset, base_stake, current_step, current_stake,
                         status, initial_client_ref, recovery_client_refs, initial_broker_trade_id,
                         recovery_broker_trade_ids, accumulated_pnl, last_confirmed_outcome,
                         recovery_pending, direction, meta, created_at, updated_at"""

_MARTINGALE_COLUMNS = frozenset({
    "user_id", "mode", "asset", "base_stake", "current_step", "current_stake",
    "status", "initial_client_ref", "recovery_client_refs", "initial_broker_trade_id",
    "recovery_broker_trade_ids", "accumulated_pnl", "last_confirmed_outcome",
    "recovery_pending", "direction", "meta", "updated_at"
})


def _martingale_seq(r: tuple) -> MartingaleSequenceRecord:
    return MartingaleSequenceRecord(
        sequence_id=r[0],
        user_id=r[1],
        mode=r[2],
        asset=r[3],
        base_stake=float(r[4]),
        current_step=int(r[5]),
        current_stake=float(r[6]),
        status=r[7],
        initial_client_ref=r[8],
        recovery_client_refs=r[9] if isinstance(r[9], list) else json.loads(r[9] or "[]"),
        initial_broker_trade_id=r[10],
        recovery_broker_trade_ids=r[11] if isinstance(r[11], list) else json.loads(r[11] or "[]"),
        accumulated_pnl=float(r[12]),
        last_confirmed_outcome=r[13],
        recovery_pending=bool(r[14]),
        direction=r[15],
        meta=r[16] if isinstance(r[16], dict) else json.loads(r[16] or "{}"),
        created_at=r[17],
        updated_at=r[18],
    )


class PostgresRepository:
    """psycopg 3 async pool implementation of ``Repository``."""

    def __init__(self, dsn: str, *, min_size: int = 1, max_size: int = 10):
        from psycopg_pool import AsyncConnectionPool
        from psycopg.conninfo import conninfo_to_dict, make_conninfo

        # Preserve explicit DSN/SSL options; only supply missing liveness defaults.
        options = conninfo_to_dict(dsn)
        for key, value in {"connect_timeout": "10", "keepalives": "1", "keepalives_idle": "30",
                           "keepalives_interval": "10", "keepalives_count": "3"}.items():
            options.setdefault(key, value)
        self._sql_timeouts = tuple(os.getenv(name, default).strip() for name, default in (
            ("AUTOTRADE_DB_STATEMENT_TIMEOUT_MS", "15000"),
            ("AUTOTRADE_DB_LOCK_TIMEOUT_MS", "5000"),
            ("AUTOTRADE_DB_IDLE_TRANSACTION_TIMEOUT_MS", "30000")))
        if any(not value.isdigit() for value in self._sql_timeouts):
            raise ValueError("database timeout settings must be non-negative integer milliseconds")
        self._pool = AsyncConnectionPool(
            make_conninfo(**options), min_size=min_size, max_size=max_size, open=False,
            check=AsyncConnectionPool.check_connection, timeout=10, max_waiting=32,
            max_idle=60, max_lifetime=900, reconnect_timeout=60,
            reconnect_failed=self._reconnect_failed)

    @staticmethod
    async def _reconnect_failed(pool) -> None:
        # Do not log conninfo: it contains the database password.
        log.warning("database reconnect window exhausted; next checkout will retry")

    async def open(self, *, apply_schema: bool = False) -> None:
        await self._pool.open()
        if apply_schema:
            sql = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()
            async with self._pool.connection() as conn:
                await conn.execute(sql)
        try:
            async with self._pool.connection() as conn:
                await conn.execute(MIGRATIONS)
        except Exception as exc:     # e.g. no CREATE privilege: balances just are not persisted
            log.warning("auto-trade migrations skipped (%s); verify Laboratory tables and privileges", type(exc).__name__)

    async def close(self) -> None:
        await self._pool.close()

    async def _set_timeouts(self, conn) -> None:
        # Transaction-local settings work with Neon transaction pooling. Preserve
        # nonzero database/DSN operator settings; never blindly replay writes.
        await conn.execute("""select
            set_config('statement_timeout', case when current_setting('statement_timeout') = '0'
                then %s else current_setting('statement_timeout') end, true),
            set_config('lock_timeout', case when current_setting('lock_timeout') = '0'
                then %s else current_setting('lock_timeout') end, true),
            set_config('idle_in_transaction_session_timeout',
                case when current_setting('idle_in_transaction_session_timeout') = '0'
                then %s else current_setting('idle_in_transaction_session_timeout') end, true)
            """, self._sql_timeouts)

    async def _exec(self, sql: str, params: tuple = ()) -> None:
        # Never replay writes after an SSL drop: COMMIT might already have succeeded.
        async with self._pool.connection() as conn:
            await self._set_timeouts(conn)
            await conn.execute(sql, params)

    async def _all(self, sql: str, params: tuple = ()) -> list[tuple]:
        # SELECT-only callers can safely retry with a new checked-out transaction.
        for attempt in range(3):
            try:
                async with self._pool.connection() as conn:
                    await self._set_timeouts(conn)
                    cur = await conn.execute(sql, params)
                    return await cur.fetchall()
            except Exception as exc:
                if not is_transient(exc) or attempt == 2:
                    raise
                log.warning("database read interrupted (%s); retry %d/2", type(exc).__name__, attempt + 1)
                await asyncio.sleep(0.1 * 2 ** attempt)
        raise RuntimeError("unreachable read retry state")

    # credentials -----------------------------------------------------------------------------
    async def upsert_credential(self, r: CredentialRow) -> None:
        await self._exec(
            """insert into autotrade_credentials (user_id, kind, ciphertext, key_version, status, meta, captured_at)
               values (%s,%s,%s,%s,%s,%s,coalesce(%s, now()))
               on conflict (user_id, kind) do update set ciphertext=excluded.ciphertext, key_version=excluded.key_version,
                   status=excluded.status, meta=excluded.meta, captured_at=excluded.captured_at, last_error=null""",
            (r.user_id, r.kind, r.ciphertext, r.key_version, r.status, json.dumps(r.meta), r.captured_at))

    async def get_credential(self, user_id: str, kind: str) -> CredentialRow | None:
        rows = await self._all(
            "select user_id, kind, ciphertext, key_version, status, captured_at, last_checked_at, last_error, meta "
            "from autotrade_credentials where user_id=%s and kind=%s", (user_id, kind))
        if not rows:
            return None
        r = rows[0]
        meta = r[8] if isinstance(r[8], dict) else (json.loads(r[8]) if r[8] else {})
        return CredentialRow(user_id=r[0], kind=r[1], ciphertext=bytes(r[2]), key_version=r[3], status=r[4],
                             captured_at=r[5], last_checked_at=r[6], last_error=r[7], meta=meta)

    async def list_credentials(self, user_id: str) -> list[CredentialRow]:
        rows = await self._all(
            "select user_id, kind, ciphertext, key_version, status, captured_at, last_checked_at, last_error, meta "
            "from autotrade_credentials where user_id=%s", (user_id,))
        out = []
        for r in rows:
            meta = r[8] if isinstance(r[8], dict) else (json.loads(r[8]) if r[8] else {})
            out.append(CredentialRow(user_id=r[0], kind=r[1], ciphertext=bytes(r[2]), key_version=r[3], status=r[4],
                                     captured_at=r[5], last_checked_at=r[6], last_error=r[7], meta=meta))
        return out

    async def mark_credential(self, user_id: str, kind: str, status: str, error: str | None, now: datetime) -> None:
        await self._exec(
            "update autotrade_credentials set status=%s, last_error=%s, last_checked_at=%s where user_id=%s and kind=%s",
            (status, error, now, user_id, kind))

    async def delete_credentials(self, user_id: str) -> None:
        await self._exec("delete from autotrade_credentials where user_id=%s", (user_id,))

    async def delete_credential(self, user_id: str, kind: str) -> None:
        await self._exec("delete from autotrade_credentials where user_id=%s and kind=%s", (user_id, kind))

    async def list_credentials_to_recheck(self, older_than: datetime, limit: int) -> list[CredentialRow]:
        rows = await self._all(
            "select user_id, kind, ciphertext, key_version, status, captured_at, last_checked_at, last_error, meta "
            "from autotrade_credentials where status='active' and (last_checked_at is null or last_checked_at < %s) "
            "order by last_checked_at nulls first limit %s", (older_than, limit))
        out = []
        for r in rows:
            meta = r[8] if isinstance(r[8], dict) else (json.loads(r[8]) if r[8] else {})
            out.append(CredentialRow(user_id=r[0], kind=r[1], ciphertext=bytes(r[2]), key_version=r[3], status=r[4],
                                     captured_at=r[5], last_checked_at=r[6], last_error=r[7], meta=meta))
        return out

    # settings --------------------------------------------------------------------------------
    async def get_settings(self, user_id: str) -> TradingSettings:
        rows = await self._all("select settings from autotrade_settings where user_id=%s", (user_id,))
        if not rows:
            return TradingSettings()
        raw = rows[0][0]
        data = raw if isinstance(raw, dict) else json.loads(raw)
        return TradingSettings.from_dict(data)

    async def save_settings(self, user_id: str, settings: TradingSettings) -> None:
        await self._exec(
            """insert into autotrade_settings (user_id, settings, updated_at) values (%s,%s,now())
               on conflict (user_id) do update set settings=excluded.settings, updated_at=now()""",
            (user_id, json.dumps(settings.to_dict())))

    # trades ----------------------------------------------------------------------------------
    async def insert_trade(self, t: TradeRecord) -> None:
        await self._exec(
            """insert into autotrade_trades (user_id, client_ref, mode, asset, direction, stake, expiry_seconds, status,
                   broker_trade_id, payout, reason, meta, opened_at)
               values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s, now()))""",
            (t.user_id, t.client_ref, t.mode, t.asset, t.direction, t.stake, t.expiry_seconds, t.status,
             t.broker_trade_id, t.payout, t.reason, json.dumps(t.meta), t.opened_at))

    async def get_trade(self, user_id: str, client_ref: str) -> TradeRecord | None:
        rows = await self._all(f"select {_TRADE_SELECT} from autotrade_trades where user_id=%s and client_ref=%s", (user_id, client_ref))
        return _trade(rows[0]) if rows else None

    async def record_notification_event(self, user_id: str, client_ref: str, event_type: str) -> bool:
        stmt = """
            insert into autotrade_notification_log (user_id, client_ref, event_type)
            values (%s, %s, %s)
            on conflict (user_id, client_ref, event_type) do nothing
            returning 1
        """
        try:
            rows = await self._all(stmt, (user_id, client_ref, event_type))
            return bool(rows)
        except Exception as exc:
            log.warning("Notification event recording failed (%s); allowing delivery", exc)
            return True

    async def update_trade(self, user_id, client_ref, **changes: Any) -> None:
        valid_changes = {c: v for c, v in changes.items() if c in _TRADE_COLUMNS}
        if not valid_changes:
            return
        sets = ", ".join(f"{c}=%s" for c in valid_changes)
        await self._exec(f"update autotrade_trades set {sets} where user_id=%s and client_ref=%s",
                         tuple(valid_changes.values()) + (user_id, client_ref))

    async def open_trades(self, user_id):
        return [_trade(r) for r in await self._all(
            f"select {_TRADE_SELECT} from autotrade_trades where user_id=%s and status in ('pending','open')", (user_id,))]

    async def realized_pnl_since(self, user_id, since, mode) -> float:
        rows = await self._all(
            "select coalesce(sum(profit),0) from autotrade_trades "
            "where user_id=%s and mode=%s and status='settled' and settled_at >= %s", (user_id, mode, since))
        return round(float(rows[0][0]), 2)

    async def recent_trades(self, user_id, limit, mode=None):
        return [_trade(r) for r in await self._all(
            f"select {_TRADE_SELECT} from autotrade_trades where user_id=%s and (%s::text is null or mode=%s) order by opened_at desc limit %s", (user_id, mode, mode, limit))]

    async def trade_stats(self, user_id, since, mode=None):
        r = (await self._all(
            """select count(*),
                      count(*) filter (where status='settled'),
                      count(*) filter (where status in ('pending','open')),
                      count(*) filter (where status in ('failed','unknown')),
                      count(*) filter (where outcome='win'),
                      count(*) filter (where outcome='loss'),
                      count(*) filter (where outcome='draw'),
                      coalesce(sum(profit) filter (where status='settled'),0)
               from autotrade_trades where user_id=%s and (%s::text is null or mode=%s) and (%s::timestamptz is null or opened_at >= %s)""",
            (user_id, mode, mode, since, since)))[0]
        decided = r[4] + r[5]
        return {"trades": r[0], "settled": r[1], "open": r[2], "failed": r[3], "wins": r[4], "losses": r[5],
                "draws": r[6], "win_rate": round(r[4] / decided * 100, 1) if decided else None,
                "net_profit": round(float(r[7]), 2)}

    @traced("DATABASE")
    async def get_all_trades_for_stats(self, user_id: str, since: datetime | None = None, experiment_id: str | None = None) -> list[TradeRecord]:
        rows = await self._all(
            f"select {_TRADE_SELECT} from autotrade_trades where user_id=%s and (%s::timestamptz is null or opened_at >= %s)",
            (user_id, since, since)
        )
        trades = [_trade(r) for r in rows]
        if experiment_id is not None:
            trades = [t for t in trades if t.meta.get("experiment_id") == experiment_id]
        return trades

    # shadow trades ---------------------------------------------------------------------------
    async def insert_shadow_trade(self, r: ShadowRecord) -> None:
        await self._exec(
            """insert into autotrade_shadow_trades (
                   id, experiment_id, user_id, asset, original_direction, hypothetical_direction,
                   entry_timestamp, expiry_seconds, entry_price, settlement_price,
                   hypothetical_outcome, status, data_quality, reason, meta, settled_at)
               values (%s,%s,%s,%s,%s,%s,coalesce(%s, now()),%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (r.id, r.experiment_id, r.user_id, r.asset, r.original_direction, r.hypothetical_direction,
             r.entry_timestamp, r.expiry_seconds, r.entry_price, r.settlement_price,
             r.hypothetical_outcome, r.status, r.data_quality, r.reason, json.dumps(r.meta), r.settled_at))

    async def update_shadow_trade(self, record_id: str, **changes: Any) -> None:
        valid_changes = {c: v for c, v in changes.items() if c in _SHADOW_COLUMNS}
        if not valid_changes:
            return
        vals = []
        for c, v in valid_changes.items():
            if c == "meta":
                vals.append(json.dumps(v))
            else:
                vals.append(v)
        sets = ", ".join(f"{c}=%s" for c in valid_changes)
        await self._exec(f"update autotrade_shadow_trades set {sets} where id=%s", tuple(vals) + (record_id,))

    @traced("DATABASE")
    async def list_shadow_trades(self, user_id: str, experiment_id: str | None = None, since: datetime | None = None) -> list[ShadowRecord]:
        rows = await self._all(
            f"select {_SHADOW_SELECT} from autotrade_shadow_trades where user_id=%s "
            "and (%s::text is null or experiment_id=%s) and (%s::timestamptz is null or entry_timestamp >= %s) "
            "order by entry_timestamp desc", (user_id, experiment_id, experiment_id, since, since))
        return [_shadow_record(r) for r in rows]

    # experiments -----------------------------------------------------------------------------
    @traced("DATABASE")
    async def save_experiment(self, exp: ExperimentConfig) -> None:
        await self._exec(
            """insert into autotrade_experiments (id, name, config, updated_at) values (%s,%s,%s,now())
               on conflict (id) do update set name=excluded.name, config=excluded.config, updated_at=now()""",
            (exp.id, exp.name, json.dumps(exp.to_snapshot())))

    @traced("DATABASE")
    async def get_experiment(self, experiment_id: str) -> ExperimentConfig | None:
        rows = await self._all("select config from autotrade_experiments where id=%s", (experiment_id,))
        if not rows:
            return None
        raw = rows[0][0]
        data = raw if isinstance(raw, dict) else json.loads(raw)
        return ExperimentConfig.from_dict(data)

    @traced("DATABASE")
    async def list_experiments(self) -> list[ExperimentConfig]:
        rows = await self._all("select config from autotrade_experiments order by updated_at desc")
        out = []
        for r in rows:
            raw = r[0]
            data = raw if isinstance(raw, dict) else json.loads(raw)
            out.append(ExperimentConfig.from_dict(data))
        return out

    # bot state / audit -----------------------------------------------------------------------
    async def set_bot_state(self, s: BotState) -> None:
        await self._exec(
            """insert into autotrade_bot_state (user_id, desired_running, status, last_error, updated_at)
               values (%s,%s,%s,%s,coalesce(%s, now()))
               on conflict (user_id) do update set desired_running=excluded.desired_running, status=excluded.status,
                   last_error=excluded.last_error, updated_at=excluded.updated_at""",
            (s.user_id, s.desired_running, s.status, s.last_error, s.updated_at))

    async def get_bot_state(self, user_id):
        rows = await self._all("select user_id, desired_running, status, last_error, updated_at from autotrade_bot_state where user_id=%s", (user_id,))
        return BotState(*rows[0]) if rows else None

    async def list_desired_running(self):
        return [r[0] for r in await self._all("select user_id from autotrade_bot_state where desired_running")]

    # balances ----------------------------------------------------------------------------------
    async def save_balance(self, row: BalanceRow) -> None:
        await self._exec(
            """insert into autotrade_balances (user_id, kind, balance, updated_at) values (%s,%s,%s,coalesce(%s, now()))
               on conflict (user_id, kind) do update set balance=excluded.balance, updated_at=excluded.updated_at""",
            (row.user_id, row.kind, row.balance, row.updated_at))

    async def get_balances(self, user_id) -> dict[str, BalanceRow]:
        rows = await self._all("select user_id, kind, balance, updated_at from autotrade_balances where user_id=%s",
                               (user_id,))
        return {r[1]: BalanceRow(r[0], r[1], float(r[2]), r[3]) for r in rows}

    async def audit(self, user_id, event, detail) -> None:
        await self._exec("insert into autotrade_audit (user_id, event, detail) values (%s,%s,%s)",
                         (user_id, event, json.dumps(detail)))

    @traced("DATABASE")
    async def get_lab_baseline(self, user_id, experiment_id=None):
        rows = await self._all("select extract(epoch from baseline_at) from autotrade_lab_baselines where user_id=%s and experiment_id=%s", (user_id, experiment_id or ""))
        return float(rows[0][0]) if rows else None

    @traced("DATABASE")
    async def save_lab_baseline(self, user_id, experiment_id, timestamp):
        await self._exec("insert into autotrade_lab_baselines (user_id, experiment_id, baseline_at) values (%s,%s,to_timestamp(%s)) on conflict (user_id, experiment_id) do update set baseline_at=excluded.baseline_at", (user_id, experiment_id or "", timestamp))

    # Martingale sequence persistence ---------------------------------------------------------
    async def save_martingale_sequence(self, seq: MartingaleSequenceRecord) -> None:
        await self._exec(
            """insert into autotrade_martingale_sequences (
                   sequence_id, user_id, mode, asset, base_stake, current_step, current_stake,
                   status, initial_client_ref, recovery_client_refs, initial_broker_trade_id,
                   recovery_broker_trade_ids, accumulated_pnl, last_confirmed_outcome,
                   recovery_pending, direction, meta, created_at, updated_at
               ) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,coalesce(%s, now()),coalesce(%s, now()))
               on conflict (sequence_id) do update set
                   current_step=excluded.current_step,
                   current_stake=excluded.current_stake,
                   status=excluded.status,
                   initial_client_ref=coalesce(excluded.initial_client_ref, autotrade_martingale_sequences.initial_client_ref),
                   recovery_client_refs=excluded.recovery_client_refs,
                   initial_broker_trade_id=coalesce(excluded.initial_broker_trade_id, autotrade_martingale_sequences.initial_broker_trade_id),
                   recovery_broker_trade_ids=excluded.recovery_broker_trade_ids,
                   accumulated_pnl=excluded.accumulated_pnl,
                   last_confirmed_outcome=excluded.last_confirmed_outcome,
                   recovery_pending=excluded.recovery_pending,
                   direction=excluded.direction,
                   meta=excluded.meta,
                   updated_at=now()""",
            (seq.sequence_id, seq.user_id, seq.mode, seq.asset, seq.base_stake, seq.current_step,
             seq.current_stake, seq.status, seq.initial_client_ref, json.dumps(seq.recovery_client_refs),
             seq.initial_broker_trade_id, json.dumps(seq.recovery_broker_trade_ids), seq.accumulated_pnl,
             seq.last_confirmed_outcome, seq.recovery_pending, seq.direction, json.dumps(seq.meta),
             seq.created_at, seq.updated_at)
        )

    async def get_martingale_sequence(self, sequence_id: str) -> MartingaleSequenceRecord | None:
        rows = await self._all(
            f"select {_MARTINGALE_SELECT} from autotrade_martingale_sequences where sequence_id=%s",
            (sequence_id,)
        )
        return _martingale_seq(rows[0]) if rows else None

    async def get_active_martingale_sequence(self, user_id: str, mode: str | None = None) -> MartingaleSequenceRecord | None:
        rows = await self._all(
            f"""select {_MARTINGALE_SELECT} from autotrade_martingale_sequences
                where user_id=%s and (%s::text is null or mode=%s)
                  and status in ('INITIAL_TRADE_OPEN', 'RECOVERY_PENDING', 'RECOVERY_TRADE_OPEN', 'SETTLEMENT_UNKNOWN', 'PAUSED')
                order by updated_at desc limit 1""",
            (user_id, mode, mode)
        )
        return _martingale_seq(rows[0]) if rows else None

    async def update_martingale_sequence(self, sequence_id: str, **changes: Any) -> None:
        valid_changes = {c: v for c, v in changes.items() if c in _MARTINGALE_COLUMNS}
        if not valid_changes:
            return

        explicit_updated_at = valid_changes.pop("updated_at", None)

        set_clauses: list[str] = []
        vals: list[Any] = []

        for c, v in valid_changes.items():
            set_clauses.append(f"{c}=%s")
            if c in ("recovery_client_refs", "recovery_broker_trade_ids", "meta") and isinstance(v, (list, dict)):
                vals.append(json.dumps(v))
            else:
                vals.append(v)

        if explicit_updated_at is not None:
            set_clauses.append("updated_at=%s")
            vals.append(explicit_updated_at)
        else:
            set_clauses.append("updated_at=now()")

        sets = ", ".join(set_clauses)
        await self._exec(
            f"update autotrade_martingale_sequences set {sets} where sequence_id=%s",
            tuple(vals) + (sequence_id,)
        )
