"""Repository interface and implementations (In-Memory & PostgreSQL)."""
from __future__ import annotations

import asyncio
import copy
import json
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Any, AsyncIterator, Protocol

from .models import (
    LedgerEntry,
    TokenBalance,
    TokenReservation,
)


class TokenRepository(Protocol):
    """Protocol defining the Token storage interface."""

    def atomic_user(self, user_id: str) -> Any: ...
    async def get_balance(self, user_id: str) -> TokenBalance | None: ...
    async def save_balance(self, balance: TokenBalance) -> TokenBalance: ...
    async def get_reservation(self, sequence_id: str) -> TokenReservation | None: ...
    async def list_pending_reservations(self, user_id: str) -> list[TokenReservation]: ...
    async def save_reservation(self, reservation: TokenReservation) -> TokenReservation: ...
    async def update_reservation_meta(self, sequence_id: str, meta: dict[str, Any]) -> None: ...
    async def insert_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry: ...
    async def list_ledger_entries(self, user_id: str, *, limit: int = 50, offset: int = 0) -> list[LedgerEntry]: ...
    async def get_ledger_entry_by_idempotency_key(self, idempotency_key: str) -> LedgerEntry | None: ...


class InMemoryTokenRepository:
    """Thread/asyncio-safe in-memory repository for tests and local development."""

    def __init__(self) -> None:
        self._balances: dict[str, TokenBalance] = {}
        self._reservations: dict[str, TokenReservation] = {}  # sequence_id -> reservation
        self._ledger: list[LedgerEntry] = []
        self._ledger_by_idempotency: dict[str, LedgerEntry] = {}
        self._user_locks: dict[str, asyncio.Lock] = {}
        self._global_lock = asyncio.Lock()
        self._reservation_id_seq = 1
        self._ledger_id_seq = 1

    def _get_user_lock(self, user_id: str) -> asyncio.Lock:
        if user_id not in self._user_locks:
            self._user_locks[user_id] = asyncio.Lock()
        return self._user_locks[user_id]

    @asynccontextmanager
    async def atomic_user(self, user_id: str) -> AsyncIterator[None]:
        lock = self._get_user_lock(user_id)
        async with lock:
            yield

    async def get_balance(self, user_id: str) -> TokenBalance | None:
        bal = self._balances.get(user_id)
        return copy.deepcopy(bal) if bal is not None else None

    async def save_balance(self, balance: TokenBalance) -> TokenBalance:
        self._balances[balance.user_id] = copy.deepcopy(balance)
        return copy.deepcopy(balance)

    async def list_pending_reservations(self, user_id: str) -> list[TokenReservation]:
        from .models import ReservationStatus
        return [
            copy.deepcopy(r)
            for r in self._reservations.values()
            if r.user_id == user_id and r.status == ReservationStatus.PENDING
        ]

    async def get_reservation(self, sequence_id: str) -> TokenReservation | None:
        res = self._reservations.get(sequence_id)
        return copy.deepcopy(res) if res is not None else None

    async def save_reservation(self, reservation: TokenReservation) -> TokenReservation:
        res_id = reservation.id or self._reservation_id_seq
        if reservation.id is None:
            self._reservation_id_seq += 1
        res = TokenReservation(
            id=res_id,
            user_id=reservation.user_id,
            sequence_id=reservation.sequence_id,
            amount=reservation.amount,
            daily_free_amount=reservation.daily_free_amount,
            purchased_amount=reservation.purchased_amount,
            referral_amount=reservation.referral_amount,
            status=reservation.status,
            created_at=reservation.created_at,
            updated_at=reservation.updated_at,
            finalized_at=reservation.finalized_at,
            released_at=reservation.released_at,
            meta=copy.deepcopy(reservation.meta),
        )
        self._reservations[reservation.sequence_id] = res
        return copy.deepcopy(res)

    async def update_reservation_meta(self, sequence_id: str, meta: dict[str, Any]) -> None:
        res = self._reservations.get(sequence_id)
        if res:
            updated = TokenReservation(
                id=res.id,
                user_id=res.user_id,
                sequence_id=res.sequence_id,
                amount=res.amount,
                daily_free_amount=res.daily_free_amount,
                purchased_amount=res.purchased_amount,
                referral_amount=res.referral_amount,
                status=res.status,
                created_at=res.created_at,
                updated_at=datetime.now(timezone.utc),
                finalized_at=res.finalized_at,
                released_at=res.released_at,
                meta=copy.deepcopy(meta),
            )
            self._reservations[sequence_id] = updated

    async def insert_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        existing = self._ledger_by_idempotency.get(entry.idempotency_key)
        if existing is not None:
            return copy.deepcopy(existing)
        entry_id = entry.id or self._ledger_id_seq
        if entry.id is None:
            self._ledger_id_seq += 1
        saved = LedgerEntry(
            id=entry_id,
            user_id=entry.user_id,
            transaction_type=entry.transaction_type,
            amount=entry.amount,
            token_source=entry.token_source,
            daily_free_delta=entry.daily_free_delta,
            purchased_delta=entry.purchased_delta,
            referral_delta=entry.referral_delta,
            sequence_id=entry.sequence_id,
            idempotency_key=entry.idempotency_key,
            created_at=entry.created_at,
            meta=copy.deepcopy(entry.meta),
        )
        self._ledger.append(saved)
        self._ledger_by_idempotency[entry.idempotency_key] = saved
        return copy.deepcopy(saved)

    async def list_ledger_entries(self, user_id: str, *, limit: int = 50, offset: int = 0) -> list[LedgerEntry]:
        user_entries = [e for e in self._ledger if e.user_id == user_id]
        # Most recent first
        user_entries.sort(key=lambda e: (e.created_at, e.id or 0), reverse=True)
        return copy.deepcopy(user_entries[offset : offset + limit])

    async def get_ledger_entry_by_idempotency_key(self, idempotency_key: str) -> LedgerEntry | None:
        entry = self._ledger_by_idempotency.get(idempotency_key)
        return copy.deepcopy(entry) if entry is not None else None


class PostgresTokenRepository:
    """PostgreSQL implementation using psycopg 3 AsyncConnectionPool."""

    def __init__(self, pool: Any):
        self._pool = pool

    @asynccontextmanager
    async def atomic_user(self, user_id: str) -> AsyncIterator[None]:
        async with self._pool.connection() as conn:
            async with conn.transaction():
                # Advisory transaction lock scoped to this user_id hash
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"token_user:{user_id}",))
                yield

    async def get_balance(self, user_id: str) -> TokenBalance | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT user_id, daily_free, purchased, referral, last_daily_grant_date, created_at, updated_at
                FROM token_balances
                WHERE user_id = %s
                """,
                (user_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            return TokenBalance(
                user_id=row[0],
                daily_free=int(row[1]),
                purchased=int(row[2]),
                referral=int(row[3]),
                last_daily_grant_date=row[4],
                created_at=row[5],
                updated_at=row[6],
            )

    async def save_balance(self, balance: TokenBalance) -> TokenBalance:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO token_balances (user_id, daily_free, purchased, referral, last_daily_grant_date, updated_at)
                VALUES (%s, %s, %s, %s, %s, now())
                ON CONFLICT (user_id) DO UPDATE SET
                    daily_free = EXCLUDED.daily_free,
                    purchased = EXCLUDED.purchased,
                    referral = EXCLUDED.referral,
                    last_daily_grant_date = EXCLUDED.last_daily_grant_date,
                    updated_at = now()
                RETURNING user_id, daily_free, purchased, referral, last_daily_grant_date, created_at, updated_at
                """,
                (
                    balance.user_id,
                    balance.daily_free,
                    balance.purchased,
                    balance.referral,
                    balance.last_daily_grant_date,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return TokenBalance(
                user_id=row[0],
                daily_free=int(row[1]),
                purchased=int(row[2]),
                referral=int(row[3]),
                last_daily_grant_date=row[4],
                created_at=row[5],
                updated_at=row[6],
            )

    async def get_reservation(self, sequence_id: str) -> TokenReservation | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, user_id, sequence_id, amount, daily_free_amount, purchased_amount,
                       referral_amount, status, created_at, updated_at, finalized_at, released_at, meta
                FROM token_reservations
                WHERE sequence_id = %s
                """,
                (sequence_id,),
            )
            row = await cur.fetchone()
            if not row:
                return None
            return TokenReservation(
                id=row[0],
                user_id=row[1],
                sequence_id=row[2],
                amount=int(row[3]),
                daily_free_amount=int(row[4]),
                purchased_amount=int(row[5]),
                referral_amount=int(row[6]),
                status=row[7],
                created_at=row[8],
                updated_at=row[9],
                finalized_at=row[10],
                released_at=row[11],
                meta=row[12] if isinstance(row[12], dict) else json.loads(row[12] or "{}"),
            )
    async def list_pending_reservations(self, user_id: str) -> list[TokenReservation]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, user_id, sequence_id, amount, daily_free_amount, purchased_amount,
                       referral_amount, status, created_at, updated_at, finalized_at, released_at, meta
                FROM token_reservations
                WHERE user_id = %s AND status = 'pending'
                ORDER BY created_at ASC
                """,
                (user_id,),
            )
            rows = await cur.fetchall()
            return [
                TokenReservation(
                    id=row[0],
                    user_id=row[1],
                    sequence_id=row[2],
                    amount=int(row[3]),
                    daily_free_amount=int(row[4]),
                    purchased_amount=int(row[5]),
                    referral_amount=int(row[6]),
                    status=row[7],
                    created_at=row[8],
                    updated_at=row[9],
                    finalized_at=row[10],
                    released_at=row[11],
                    meta=row[12] if isinstance(row[12], dict) else json.loads(row[12] or "{}"),
                )
                for row in rows
            ]

    async def save_reservation(self, reservation: TokenReservation) -> TokenReservation:
        meta_json = json.dumps(reservation.meta or {})
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO token_reservations (
                    user_id, sequence_id, amount, daily_free_amount, purchased_amount,
                    referral_amount, status, created_at, updated_at, finalized_at, released_at, meta
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (sequence_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    updated_at = now(),
                    finalized_at = EXCLUDED.finalized_at,
                    released_at = EXCLUDED.released_at,
                    meta = EXCLUDED.meta
                RETURNING id, user_id, sequence_id, amount, daily_free_amount, purchased_amount,
                          referral_amount, status, created_at, updated_at, finalized_at, released_at, meta
                """,
                (
                    reservation.user_id,
                    reservation.sequence_id,
                    reservation.amount,
                    reservation.daily_free_amount,
                    reservation.purchased_amount,
                    reservation.referral_amount,
                    reservation.status,
                    reservation.created_at,
                    reservation.updated_at,
                    reservation.finalized_at,
                    reservation.released_at,
                    meta_json,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return TokenReservation(
                id=row[0],
                user_id=row[1],
                sequence_id=row[2],
                amount=int(row[3]),
                daily_free_amount=int(row[4]),
                purchased_amount=int(row[5]),
                referral_amount=int(row[6]),
                status=row[7],
                created_at=row[8],
                updated_at=row[9],
                finalized_at=row[10],
                released_at=row[11],
                meta=row[12] if isinstance(row[12], dict) else json.loads(row[12] or "{}"),
            )

    async def update_reservation_meta(self, sequence_id: str, meta: dict[str, Any]) -> None:
        async with self._pool.connection() as conn:
            await conn.execute(
                """
                UPDATE token_reservations
                SET meta = %s::jsonb, updated_at = now()
                WHERE sequence_id = %s
                """,
                (json.dumps(meta or {}), sequence_id),
            )

    async def insert_ledger_entry(self, entry: LedgerEntry) -> LedgerEntry:
        meta_json = json.dumps(entry.meta or {})
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                INSERT INTO token_ledger (
                    user_id, transaction_type, amount, token_source, daily_free_delta,
                    purchased_delta, referral_delta, sequence_id, idempotency_key, created_at, meta
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    -- no-op on conflict to preserve immutable ledger row
                    idempotency_key = token_ledger.idempotency_key
                RETURNING id, user_id, transaction_type, amount, token_source, daily_free_delta,
                          purchased_delta, referral_delta, sequence_id, idempotency_key, created_at, meta
                """,
                (
                    entry.user_id,
                    entry.transaction_type,
                    entry.amount,
                    entry.token_source,
                    entry.daily_free_delta,
                    entry.purchased_delta,
                    entry.referral_delta,
                    entry.sequence_id,
                    entry.idempotency_key,
                    entry.created_at,
                    meta_json,
                ),
            )
            row = await cur.fetchone()
            assert row is not None
            return LedgerEntry(
                id=row[0],
                user_id=row[1],
                transaction_type=row[2],
                amount=int(row[3]),
                token_source=row[4],
                daily_free_delta=int(row[5]),
                purchased_delta=int(row[6]),
                referral_delta=int(row[7]),
                sequence_id=row[8],
                idempotency_key=row[9],
                created_at=row[10],
                meta=row[11] if isinstance(row[11], dict) else json.loads(row[11] or "{}"),
            )

    async def list_ledger_entries(self, user_id: str, *, limit: int = 50, offset: int = 0) -> list[LedgerEntry]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, user_id, transaction_type, amount, token_source, daily_free_delta,
                       purchased_delta, referral_delta, sequence_id, idempotency_key, created_at, meta
                FROM token_ledger
                WHERE user_id = %s
                ORDER BY created_at DESC, id DESC
                LIMIT %s OFFSET %s
                """,
                (user_id, limit, offset),
            )
            rows = await cur.fetchall()
            return [
                LedgerEntry(
                    id=r[0],
                    user_id=r[1],
                    transaction_type=r[2],
                    amount=int(r[3]),
                    token_source=r[4],
                    daily_free_delta=int(r[5]),
                    purchased_delta=int(r[6]),
                    referral_delta=int(r[7]),
                    sequence_id=r[8],
                    idempotency_key=r[9],
                    created_at=r[10],
                    meta=r[11] if isinstance(r[11], dict) else json.loads(r[11] or "{}"),
                )
                for r in rows
            ]

    async def get_ledger_entry_by_idempotency_key(self, idempotency_key: str) -> LedgerEntry | None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT id, user_id, transaction_type, amount, token_source, daily_free_delta,
                       purchased_delta, referral_delta, sequence_id, idempotency_key, created_at, meta
                FROM token_ledger
                WHERE idempotency_key = %s
                """,
                (idempotency_key,),
            )
            r = await cur.fetchone()
            if not r:
                return None
            return LedgerEntry(
                id=r[0],
                user_id=r[1],
                transaction_type=r[2],
                amount=int(r[3]),
                token_source=r[4],
                daily_free_delta=int(r[5]),
                purchased_delta=int(r[6]),
                referral_delta=int(r[7]),
                sequence_id=r[8],
                idempotency_key=r[9],
                created_at=r[10],
                meta=r[11] if isinstance(r[11], dict) else json.loads(r[11] or "{}"),
            )
