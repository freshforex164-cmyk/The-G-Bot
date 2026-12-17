"""Repository implementations for Referral Codes and Attributions."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any

from .models import ReferralAttribution, ReferralCode, ReferralStatus


class ReferralRepository(ABC):
    @abstractmethod
    async def get_code_by_user_id(self, user_id: str) -> ReferralCode | None: ...

    @abstractmethod
    async def get_user_id_by_code(self, code: str) -> str | None: ...

    @abstractmethod
    async def save_code(self, ref_code: ReferralCode) -> ReferralCode: ...

    @abstractmethod
    async def get_attribution_by_referred(self, referred_user_id: str) -> ReferralAttribution | None: ...

    @abstractmethod
    async def create_attribution(self, attr: ReferralAttribution) -> ReferralAttribution: ...

    @abstractmethod
    async def update_attribution(self, attr: ReferralAttribution) -> ReferralAttribution: ...

    @abstractmethod
    async def list_attributions_by_referrer(
        self, referrer_user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[ReferralAttribution]: ...

    @abstractmethod
    async def count_attributions_by_referrer(self, referrer_user_id: str) -> dict[str, int]: ...

    @abstractmethod
    async def is_broker_uid_rewarded(self, broker_uid: str, *, exclude_user_id: str | None = None) -> bool: ...


class InMemoryReferralRepository(ReferralRepository):
    def __init__(self) -> None:
        self._codes_by_user: dict[str, ReferralCode] = {}
        self._user_by_code: dict[str, str] = {}
        self._attributions: dict[str, ReferralAttribution] = {}  # key = referred_user_id
        self._lock = asyncio.Lock()
        self._next_id = 1

    async def get_code_by_user_id(self, user_id: str) -> ReferralCode | None:
        async with self._lock:
            return self._codes_by_user.get(user_id)

    async def get_user_id_by_code(self, code: str) -> str | None:
        async with self._lock:
            return self._user_by_code.get(code.lower())

    async def save_code(self, ref_code: ReferralCode) -> ReferralCode:
        async with self._lock:
            self._codes_by_user[ref_code.user_id] = ref_code
            self._user_by_code[ref_code.code.lower()] = ref_code.user_id
            return ref_code

    async def get_attribution_by_referred(self, referred_user_id: str) -> ReferralAttribution | None:
        async with self._lock:
            return self._attributions.get(referred_user_id)

    async def create_attribution(self, attr: ReferralAttribution) -> ReferralAttribution:
        async with self._lock:
            attr.id = self._next_id
            self._next_id += 1
            self._attributions[attr.referred_user_id] = attr
            return attr

    async def update_attribution(self, attr: ReferralAttribution) -> ReferralAttribution:
        async with self._lock:
            self._attributions[attr.referred_user_id] = attr
            return attr

    async def list_attributions_by_referrer(
        self, referrer_user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[ReferralAttribution]:
        async with self._lock:
            matching = [a for a in self._attributions.values() if a.referrer_user_id == referrer_user_id]
            matching.sort(key=lambda a: a.created_at, reverse=True)
            return matching[offset : offset + limit]

    async def count_attributions_by_referrer(self, referrer_user_id: str) -> dict[str, int]:
        async with self._lock:
            matching = [a for a in self._attributions.values() if a.referrer_user_id == referrer_user_id]
            res = {"total": len(matching), "pending": 0, "qualified": 0, "connected": 0, "rewarded": 0, "earned_tokens": 0}
            for a in matching:
                if a.status == ReferralStatus.PENDING:
                    res["pending"] += 1
                elif a.status in (ReferralStatus.QUALIFIED, ReferralStatus.CONNECTED):
                    res["qualified"] += 1
                    res["connected"] += 1
                elif a.status == ReferralStatus.REWARDED:
                    res["rewarded"] += 1
                    res["earned_tokens"] += a.reward_amount
            return res

    async def is_broker_uid_rewarded(self, broker_uid: str, *, exclude_user_id: str | None = None) -> bool:
        clean = str(broker_uid).strip()
        if not clean:
            return False
        async with self._lock:
            for a in self._attributions.values():
                if a.status == ReferralStatus.REWARDED and a.referred_user_id != exclude_user_id:
                    meta_uid = str((a.meta or {}).get("broker_uid", "")).strip()
                    if meta_uid and meta_uid == clean:
                        return True
            return False


class PostgresReferralRepository(ReferralRepository):
    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def ensure_schema(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS referral_codes (
                  user_id                TEXT        PRIMARY KEY,
                  code                   TEXT        NOT NULL UNIQUE,
                  created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                CREATE TABLE IF NOT EXISTS referral_attributions (
                  id                          BIGSERIAL   PRIMARY KEY,
                  referrer_user_id            TEXT        NOT NULL,
                  referred_user_id            TEXT        NOT NULL UNIQUE,
                  referral_code               TEXT        NOT NULL,
                  status                      TEXT        NOT NULL DEFAULT 'pending'
                                              CHECK (status IN ('pending', 'qualified', 'connected', 'rewarded', 'rejected')),
                  qualifying_transaction_ref  TEXT,
                  reward_amount               INTEGER     NOT NULL DEFAULT 0,
                  created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                  qualified_at                TIMESTAMPTZ,
                  rewarded_at                 TIMESTAMPTZ,
                  meta                        JSONB       NOT NULL DEFAULT '{}'::JSONB
                );
                CREATE INDEX IF NOT EXISTS referral_attributions_referrer ON referral_attributions (referrer_user_id);
                """
            )

    async def get_code_by_user_id(self, user_id: str) -> ReferralCode | None:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                "SELECT user_id, code, created_at FROM referral_codes WHERE user_id = %s", (user_id,)
            )
            r = await row.fetchone()
            if not r:
                return None
            return ReferralCode(user_id=r[0], code=r[1], created_at=r[2])

    async def get_user_id_by_code(self, code: str) -> str | None:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                "SELECT user_id FROM referral_codes WHERE lower(code) = lower(%s)", (code,)
            )
            r = await row.fetchone()
            return r[0] if r else None

    async def save_code(self, ref_code: ReferralCode) -> ReferralCode:
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO referral_codes (user_id, code, created_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE SET code = EXCLUDED.code
                """,
                (ref_code.user_id, ref_code.code, ref_code.created_at),
            )
            return ref_code

    async def get_attribution_by_referred(self, referred_user_id: str) -> ReferralAttribution | None:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                SELECT id, referrer_user_id, referred_user_id, referral_code,
                       status, qualifying_transaction_ref, reward_amount,
                       created_at, qualified_at, rewarded_at, meta
                FROM referral_attributions
                WHERE referred_user_id = %s
                """,
                (referred_user_id,),
            )
            r = await row.fetchone()
            if not r:
                return None
            return ReferralAttribution(
                id=r[0],
                referrer_user_id=r[1],
                referred_user_id=r[2],
                referral_code=r[3],
                status=r[4],
                qualifying_transaction_ref=r[5],
                reward_amount=int(r[6]),
                created_at=r[7],
                qualified_at=r[8],
                rewarded_at=r[9],
                meta=r[10] if isinstance(r[10], dict) else {},
            )

    async def create_attribution(self, attr: ReferralAttribution) -> ReferralAttribution:
        import json
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                INSERT INTO referral_attributions (
                    referrer_user_id, referred_user_id, referral_code, status,
                    qualifying_transaction_ref, reward_amount, created_at, meta
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (referred_user_id) DO NOTHING
                RETURNING id, created_at
                """,
                (
                    attr.referrer_user_id,
                    attr.referred_user_id,
                    attr.referral_code,
                    attr.status,
                    attr.qualifying_transaction_ref,
                    attr.reward_amount,
                    attr.created_at,
                    json.dumps(attr.meta),
                ),
            )
            res = await row.fetchone()
            if res:
                attr.id = res[0]
                attr.created_at = res[1]
            return attr

    async def update_attribution(self, attr: ReferralAttribution) -> ReferralAttribution:
        import json
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                UPDATE referral_attributions
                SET status = %s, qualifying_transaction_ref = %s, reward_amount = %s,
                    qualified_at = %s, rewarded_at = %s, meta = %s
                WHERE referred_user_id = %s
                """,
                (
                    attr.status,
                    attr.qualifying_transaction_ref,
                    attr.reward_amount,
                    attr.qualified_at,
                    attr.rewarded_at,
                    json.dumps(attr.meta),
                    attr.referred_user_id,
                ),
            )
            return attr

    async def list_attributions_by_referrer(
        self, referrer_user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[ReferralAttribution]:
        async with self.pool.connection() as conn:
            rows = await conn.execute(
                """
                SELECT id, referrer_user_id, referred_user_id, referral_code,
                       status, qualifying_transaction_ref, reward_amount,
                       created_at, qualified_at, rewarded_at, meta
                FROM referral_attributions
                WHERE referrer_user_id = %s
                ORDER BY created_at DESC
                LIMIT %s OFFSET %s
                """,
                (referrer_user_id, limit, offset),
            )
            records = await rows.fetchall()
            return [
                ReferralAttribution(
                    id=r[0],
                    referrer_user_id=r[1],
                    referred_user_id=r[2],
                    referral_code=r[3],
                    status=r[4],
                    qualifying_transaction_ref=r[5],
                    reward_amount=int(r[6]),
                    created_at=r[7],
                    qualified_at=r[8],
                    rewarded_at=r[9],
                    meta=r[10] if isinstance(r[10], dict) else {},
                )
                for r in records
            ]

    async def count_attributions_by_referrer(self, referrer_user_id: str) -> dict[str, int]:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                SELECT
                    count(*) as total,
                    count(*) FILTER (WHERE status = 'pending') as pending,
                    count(*) FILTER (WHERE status IN ('qualified', 'connected')) as qualified,
                    count(*) FILTER (WHERE status = 'rewarded') as rewarded,
                    coalesce(sum(reward_amount) FILTER (WHERE status = 'rewarded'), 0) as earned_tokens
                FROM referral_attributions
                WHERE referrer_user_id = %s
                """,
                (referrer_user_id,),
            )
            r = await row.fetchone()
            if not r:
                return {"total": 0, "pending": 0, "qualified": 0, "connected": 0, "rewarded": 0, "earned_tokens": 0}
            return {
                "total": int(r[0] or 0),
                "pending": int(r[1] or 0),
                "qualified": int(r[2] or 0),
                "connected": int(r[2] or 0),
                "rewarded": int(r[3] or 0),
                "earned_tokens": int(r[4] or 0),
            }

    async def is_broker_uid_rewarded(self, broker_uid: str, *, exclude_user_id: str | None = None) -> bool:
        clean = str(broker_uid).strip()
        if not clean:
            return False
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                SELECT count(*) FROM referral_attributions
                WHERE status = 'rewarded'
                  AND meta->>'broker_uid' = %s
                  AND referred_user_id != coalesce(%s, '')
                """,
                (clean, exclude_user_id),
            )
            r = await row.fetchone()
            return bool(r and r[0] > 0)
