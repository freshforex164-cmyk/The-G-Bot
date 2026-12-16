"""Repository implementations for Feature Entitlements and Suspended Accounts."""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from typing import Any

from .models import UserEntitlement


class EntitlementRepository(ABC):
    @abstractmethod
    async def get_entitlement(self, user_id: str, feature: str) -> UserEntitlement | None: ...

    @abstractmethod
    async def save_entitlement(self, ent: UserEntitlement) -> UserEntitlement: ...

    @abstractmethod
    async def is_user_suspended(self, user_id: str) -> bool: ...

    @abstractmethod
    async def set_user_suspended(self, user_id: str, suspended: bool) -> None: ...


class InMemoryEntitlementRepository(EntitlementRepository):
    def __init__(self) -> None:
        self._ents: dict[tuple[str, str], UserEntitlement] = {}
        self._suspended: set[str] = set()
        self._lock = asyncio.Lock()
        self._next_id = 1

    async def get_entitlement(self, user_id: str, feature: str) -> UserEntitlement | None:
        async with self._lock:
            return self._ents.get((user_id, feature))

    async def save_entitlement(self, ent: UserEntitlement) -> UserEntitlement:
        async with self._lock:
            if ent.id is None:
                ent.id = self._next_id
                self._next_id += 1
            self._ents[(ent.user_id, ent.feature)] = ent
            return ent

    async def is_user_suspended(self, user_id: str) -> bool:
        async with self._lock:
            return user_id in self._suspended

    async def set_user_suspended(self, user_id: str, suspended: bool) -> None:
        async with self._lock:
            if suspended:
                self._suspended.add(user_id)
            else:
                self._suspended.discard(user_id)


class PostgresEntitlementRepository(EntitlementRepository):
    def __init__(self, pool: Any) -> None:
        self.pool = pool

    async def get_entitlement(self, user_id: str, feature: str) -> UserEntitlement | None:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                SELECT id, user_id, feature, status, expires_at, package_id, created_at, updated_at
                FROM user_entitlements
                WHERE user_id = %s AND feature = %s
                """,
                (user_id, feature),
            )
            r = await row.fetchone()
            if not r:
                return None
            return UserEntitlement(
                id=r[0],
                user_id=r[1],
                feature=r[2],
                status=r[3],
                expires_at=r[4],
                package_id=r[5],
                created_at=r[6],
                updated_at=r[7],
            )

    async def save_entitlement(self, ent: UserEntitlement) -> UserEntitlement:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                """
                INSERT INTO user_entitlements (user_id, feature, status, expires_at, package_id, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, feature)
                DO UPDATE SET status = EXCLUDED.status, expires_at = EXCLUDED.expires_at,
                              package_id = EXCLUDED.package_id, updated_at = EXCLUDED.updated_at
                RETURNING id
                """,
                (
                    ent.user_id,
                    ent.feature,
                    ent.status,
                    ent.expires_at,
                    ent.package_id,
                    ent.created_at,
                    ent.updated_at,
                ),
            )
            res = await row.fetchone()
            if res:
                ent.id = res[0]
            return ent

    async def is_user_suspended(self, user_id: str) -> bool:
        async with self.pool.connection() as conn:
            row = await conn.execute(
                "SELECT 1 FROM user_entitlements WHERE user_id = %s AND status = 'suspended'",
                (user_id,),
            )
            res = await row.fetchone()
            return bool(res)

    async def set_user_suspended(self, user_id: str, suspended: bool) -> None:
        from datetime import datetime, timezone
        status = "suspended" if suspended else "active"
        async with self.pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO user_entitlements (user_id, feature, status, updated_at)
                VALUES (%s, 'account', %s, %s)
                ON CONFLICT (user_id, feature) DO UPDATE SET status = EXCLUDED.status, updated_at = EXCLUDED.updated_at
                """,
                (user_id, status, datetime.now(timezone.utc)),
            )
