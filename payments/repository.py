"""Data repository implementations for Payment Transactions and Webhook Logs."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from .models import PaymentStatus, PaymentTransaction, WebhookEventLog


class PaymentRepository(ABC):
    """Abstract interface for payment persistence."""

    @abstractmethod
    async def create_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        """Insert a new payment transaction."""

    @abstractmethod
    async def get_transaction_by_reference(self, reference: str) -> PaymentTransaction | None:
        """Find a transaction by provider/internal reference."""

    @abstractmethod
    async def update_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        """Update transaction status, verification, and fulfilment timestamps."""

    @abstractmethod
    async def list_user_transactions(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[PaymentTransaction]:
        """List transactions belonging to a specific user, newest first."""

    @abstractmethod
    async def list_all_transactions(
        self, *, limit: int = 100, offset: int = 0
    ) -> list[PaymentTransaction]:
        """List all transactions for admin inspection."""

    @abstractmethod
    async def record_webhook_event(self, event: WebhookEventLog) -> WebhookEventLog:
        """Record an incoming webhook event log."""

    @abstractmethod
    async def is_event_processed(self, event_id: str) -> bool:
        """Return True if this webhook event ID has already been successfully processed."""

    @abstractmethod
    async def mark_event_processed(self, event_id: str) -> None:
        """Mark a webhook event as successfully processed."""

    @abstractmethod
    async def list_unfulfilled_successful_transactions(self) -> list[PaymentTransaction]:
        """List successful transactions whose token fulfilment remains pending."""


class InMemoryPaymentRepository(PaymentRepository):
    """Thread-safe in-memory payment repository for testing and offline operation."""

    def __init__(self) -> None:
        self._txs: dict[str, PaymentTransaction] = {}
        self._events: dict[str, WebhookEventLog] = {}
        self._lock = asyncio.Lock()
        self._next_id = 1

    async def create_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        async with self._lock:
            tx.id = self._next_id
            self._next_id += 1
            self._txs[tx.reference] = tx
            return tx

    async def get_transaction_by_reference(self, reference: str) -> PaymentTransaction | None:
        async with self._lock:
            return self._txs.get(reference)

    async def update_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        async with self._lock:
            self._txs[tx.reference] = tx
            return tx

    async def list_user_transactions(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[PaymentTransaction]:
        async with self._lock:
            matching = [t for t in self._txs.values() if t.user_id == user_id]
            matching.sort(key=lambda t: t.created_at, reverse=True)
            return matching[offset : offset + limit]

    async def list_all_transactions(
        self, *, limit: int = 100, offset: int = 0
    ) -> list[PaymentTransaction]:
        async with self._lock:
            txs = list(self._txs.values())
            txs.sort(key=lambda t: t.created_at, reverse=True)
            return txs[offset : offset + limit]

    async def record_webhook_event(self, event: WebhookEventLog) -> WebhookEventLog:
        async with self._lock:
            event.id = self._next_id
            self._next_id += 1
            self._events[event.event_id] = event
            return event

    async def is_event_processed(self, event_id: str) -> bool:
        async with self._lock:
            ev = self._events.get(event_id)
            return ev is not None and ev.processed

    async def mark_event_processed(self, event_id: str) -> None:
        async with self._lock:
            ev = self._events.get(event_id)
            if ev is not None:
                ev.processed = True

    async def list_unfulfilled_successful_transactions(self) -> list[PaymentTransaction]:
        async with self._lock:
            return [
                t
                for t in self._txs.values()
                if t.status == PaymentStatus.SUCCESSFUL and not t.token_fulfilled
            ]


class PostgresPaymentRepository(PaymentRepository):
    """PostgreSQL implementation of PaymentRepository."""

    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def ensure_schema(self) -> None:
        try:
            async with self.pool.connection() as conn:
                await conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS payment_transactions (
                        id SERIAL PRIMARY KEY,
                        reference TEXT UNIQUE NOT NULL,
                        provider TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        package_id TEXT NOT NULL,
                        amount NUMERIC(12, 2) NOT NULL,
                        currency TEXT NOT NULL,
                        status TEXT NOT NULL,
                        token_amount INTEGER NOT NULL DEFAULT 0,
                        token_fulfilled BOOLEAN NOT NULL DEFAULT FALSE,
                        checkout_url TEXT NOT NULL DEFAULT '',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        verified_at TIMESTAMPTZ,
                        fulfilled_at TIMESTAMPTZ,
                        meta JSONB NOT NULL DEFAULT '{}'::jsonb
                    );
                    CREATE INDEX IF NOT EXISTS payment_transactions_user ON payment_transactions (user_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS payment_transactions_status ON payment_transactions (status);

                    CREATE TABLE IF NOT EXISTS payment_webhook_events (
                        id SERIAL PRIMARY KEY,
                        event_id TEXT UNIQUE NOT NULL,
                        provider TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        reference TEXT NOT NULL,
                        raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                        processed BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
        except Exception as exc:
            import logging
            logging.getLogger("gbot.payments.repo").warning("Payment schema ensure warning: %s", exc)

    async def create_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        import json
        for attempt in range(2):
            try:
                async with self.pool.connection() as conn:
                    row = await conn.execute(
                        """
                        INSERT INTO payment_transactions (
                            reference, provider, user_id, package_id, amount, currency,
                            status, token_amount, token_fulfilled, checkout_url, created_at, meta
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id, created_at
                        """,
                        (
                            tx.reference,
                            tx.provider,
                            tx.user_id,
                            tx.package_id,
                            tx.amount,
                            tx.currency,
                            tx.status,
                            tx.token_amount,
                            tx.token_fulfilled,
                            tx.checkout_url,
                            tx.created_at,
                            json.dumps(tx.meta),
                        ),
                    )
                    res = await row.fetchone()
                    if res:
                        tx.id = res[0]
                        tx.created_at = res[1]
                    return tx
            except Exception as exc:
                if attempt == 0 and "payment_transactions" in str(exc).lower():
                    await self.ensure_schema()
                    continue
                raise
        return tx

    async def get_transaction_by_reference(self, reference: str) -> PaymentTransaction | None:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                SELECT id, reference, provider, user_id, package_id, amount, currency,
                       status, token_amount, token_fulfilled, checkout_url,
                       created_at, verified_at, fulfilled_at, meta
                FROM payment_transactions
                WHERE reference = %s
                """,
                (reference,),
            )
            r = await row.fetchone()
            if not r:
                return None
            return PaymentTransaction(
                id=r[0],
                reference=r[1],
                provider=r[2],
                user_id=r[3],
                package_id=r[4],
                amount=float(r[5]),
                currency=r[6],
                status=r[7],
                token_amount=r[8],
                token_fulfilled=bool(r[9]),
                checkout_url=r[10] or "",
                created_at=r[11],
                verified_at=r[12],
                fulfilled_at=r[13],
                meta=r[14] if isinstance(r[14], dict) else {},
            )

    async def update_transaction(self, tx: PaymentTransaction) -> PaymentTransaction:
        import json
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                UPDATE payment_transactions
                SET status = %s, token_fulfilled = %s, verified_at = %s, fulfilled_at = %s, meta = %s
                WHERE reference = %s
                """,
                (
                    tx.status,
                    tx.token_fulfilled,
                    tx.verified_at,
                    tx.fulfilled_at,
                    json.dumps(tx.meta),
                    tx.reference,
                ),
            )
            return tx

    async def list_user_transactions(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[PaymentTransaction]:
        async with self.pool.connection() as conn:
            rows = await conn.execute(
                """
                SELECT id, reference, provider, user_id, package_id, amount, currency,
                       status, token_amount, token_fulfilled, checkout_url,
                       created_at, verified_at, fulfilled_at, meta
                FROM payment_transactions
                WHERE user_id = %s
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                (user_id, limit, offset),
            )
            records = await rows.fetchall()
            return [
                PaymentTransaction(
                    id=r[0],
                    reference=r[1],
                    provider=r[2],
                    user_id=r[3],
                    package_id=r[4],
                    amount=float(r[5]),
                    currency=r[6],
                    status=r[7],
                    token_amount=r[8],
                    token_fulfilled=bool(r[9]),
                    checkout_url=r[10] or "",
                    created_at=r[11],
                    verified_at=r[12],
                    fulfilled_at=r[13],
                    meta=r[14] if isinstance(r[14], dict) else {},
                )
                for r in records
            ]

    async def list_all_transactions(
        self, *, limit: int = 100, offset: int = 0
    ) -> list[PaymentTransaction]:
        async with self.pool.connection() as conn:
            rows = await conn.execute(
                """
                SELECT id, reference, provider, user_id, package_id, amount, currency,
                       status, token_amount, token_fulfilled, checkout_url,
                       created_at, verified_at, fulfilled_at, meta
                FROM payment_transactions
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                (limit, offset),
            )
            records = await rows.fetchall()
            return [
                PaymentTransaction(
                    id=r[0],
                    reference=r[1],
                    provider=r[2],
                    user_id=r[3],
                    package_id=r[4],
                    amount=float(r[5]),
                    currency=r[6],
                    status=r[7],
                    token_amount=r[8],
                    token_fulfilled=bool(r[9]),
                    checkout_url=r[10] or "",
                    created_at=r[11],
                    verified_at=r[12],
                    fulfilled_at=r[13],
                    meta=r[14] if isinstance(r[14], dict) else {},
                )
                for r in records
            ]

    async def record_webhook_event(self, event: WebhookEventLog) -> WebhookEventLog:
        import json
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                INSERT INTO payment_webhook_events (event_id, provider, event_type, reference, raw_payload, processed, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (event_id) DO NOTHING
                RETURNING id
                """,
                (
                    event.event_id,
                    event.provider,
                    event.event_type,
                    event.reference,
                    json.dumps(event.raw_payload),
                    event.processed,
                    event.created_at,
                ),
            )
            res = await row.fetchone()
            if res:
                event.id = res[0]
            return event

    async def is_event_processed(self, event_id: str) -> bool:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                "SELECT processed FROM payment_webhook_events WHERE event_id = %s", (event_id,)
            )
            res = await row.fetchone()
            return bool(res and res[0])

    async def mark_event_processed(self, event_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE payment_webhook_events SET processed = true WHERE event_id = %s",
                (event_id,),
            )

    async def list_unfulfilled_successful_transactions(self) -> list[PaymentTransaction]:
        async with self.pool.connection() as conn:
            rows = await conn.execute(
                """
                SELECT id, reference, provider, user_id, package_id, amount, currency,
                       status, token_amount, token_fulfilled, checkout_url,
                       created_at, verified_at, fulfilled_at, meta
                FROM payment_transactions
                WHERE status = %s AND token_fulfilled = false
                ORDER BY created_at ASC
                """,
                (PaymentStatus.SUCCESSFUL,),
            )
            records = await rows.fetchall()
            return [
                PaymentTransaction(
                    id=r[0],
                    reference=r[1],
                    provider=r[2],
                    user_id=r[3],
                    package_id=r[4],
                    amount=float(r[5]),
                    currency=r[6],
                    status=r[7],
                    token_amount=r[8],
                    token_fulfilled=bool(r[9]),
                    checkout_url=r[10] or "",
                    created_at=r[11],
                    verified_at=r[12],
                    fulfilled_at=r[13],
                    meta=r[14] if isinstance(r[14], dict) else {},
                )
                for r in records
            ]
