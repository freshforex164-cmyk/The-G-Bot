"""Regression tests for PostgreSQL update_martingale_sequence column deduplication.

Verifies:
1. Explicit "updated_at" supplied by caller is assigned exactly once.
2. Omitted "updated_at" generates automatic "updated_at=now()" assigned exactly once.
3. Explicit "updated_at=None" safely falls back to "updated_at=now()" assigned exactly once.
4. Updates with recovery_pending=False are handled correctly without duplicate assignments.
5. Updates with multiple optional fields assign every column exactly once.
6. Generated SQL NEVER contains duplicate column assignments in the SET clause.
7. End-to-end execution against live PostgreSQL when DATABASE_URL is available.
"""
import os
import re
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from autotrade.storage.postgres import PostgresRepository
from autotrade.storage.repo import InMemoryRepository
from autotrade.trading.models import MartingaleSequenceRecord, MartingaleStatus


class MartingalePostgresUpdateDeduplicationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.repo = PostgresRepository("dbname=offline")
        self.captured_queries: list[tuple[str, tuple]] = []

        async def fake_exec(sql: str, params: tuple = ()) -> None:
            self.captured_queries.append((sql, params))

        self.repo._exec = fake_exec

    def _extract_set_columns(self, sql: str) -> list[str]:
        """Extract all column names from the SET clause of an UPDATE statement."""
        match = re.search(r"set\s+(.*?)\s+where", sql, re.IGNORECASE | re.DOTALL)
        self.assertIsNotNone(match, f"Could not find SET clause in SQL: {sql}")
        clauses = [c.strip() for c in match.group(1).split(",")]
        cols = [c.split("=")[0].strip() for c in clauses]
        return cols

    async def test_explicit_updated_at_supplied_by_caller(self):
        """Caller supplies an explicit updated_at; ensure it is assigned once with %s."""
        explicit_dt = datetime(2026, 12, 17, 14, 0, 0, tzinfo=timezone.utc)
        await self.repo.update_martingale_sequence(
            "seq_001",
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            recovery_pending=False,
            updated_at=explicit_dt,
        )
        self.assertEqual(len(self.captured_queries), 1)
        sql, params = self.captured_queries[0]

        cols = self._extract_set_columns(sql)
        self.assertEqual(cols.count("updated_at"), 1, "updated_at must be assigned exactly once")
        self.assertEqual(len(cols), len(set(cols)), f"Duplicate columns detected: {cols}")
        self.assertIn("updated_at=%s", sql)
        self.assertNotIn("updated_at=now()", sql)
        self.assertEqual(params, (MartingaleStatus.SETTLEMENT_UNKNOWN, False, explicit_dt, "seq_001"))

    async def test_automatic_updated_at_when_omitted(self):
        """Caller omits updated_at; ensure updated_at=now() is added exactly once."""
        await self.repo.update_martingale_sequence(
            "seq_002",
            status=MartingaleStatus.RECOVERY_PENDING,
            current_step=1,
            current_stake=2.0,
            recovery_pending=True,
        )
        self.assertEqual(len(self.captured_queries), 1)
        sql, params = self.captured_queries[0]

        cols = self._extract_set_columns(sql)
        self.assertEqual(cols.count("updated_at"), 1, "updated_at must be assigned exactly once")
        self.assertEqual(len(cols), len(set(cols)), f"Duplicate columns detected: {cols}")
        self.assertIn("updated_at=now()", sql)
        self.assertNotIn("updated_at=%s", sql)
        self.assertEqual(params, (MartingaleStatus.RECOVERY_PENDING, 1, 2.0, True, "seq_002"))

    async def test_recovery_pending_false_with_explicit_timestamp(self):
        """Mirrors worker._restore_martingale_sequence SETTLEMENT_UNKNOWN branch."""
        now_dt = datetime(2026, 12, 17, 14, 5, 0, tzinfo=timezone.utc)
        await self.repo.update_martingale_sequence(
            "seq_003",
            status=MartingaleStatus.SETTLEMENT_UNKNOWN,
            recovery_pending=False,
            updated_at=now_dt,
        )
        sql, params = self.captured_queries[0]
        cols = self._extract_set_columns(sql)

        self.assertEqual(cols.count("recovery_pending"), 1)
        self.assertEqual(cols.count("updated_at"), 1)
        self.assertEqual(len(cols), len(set(cols)))
        self.assertEqual(params, (MartingaleStatus.SETTLEMENT_UNKNOWN, False, now_dt, "seq_003"))

    async def test_multiple_optional_fields_no_duplicate_columns(self):
        """Update with many fields (step, stake, pnl, refs, outcome, meta) assigns each column once."""
        explicit_dt = datetime(2026, 12, 17, 14, 10, 0, tzinfo=timezone.utc)
        await self.repo.update_martingale_sequence(
            "seq_004",
            current_step=2,
            current_stake=4.0,
            status=MartingaleStatus.RECOVERY_TRADE_OPEN,
            recovery_client_refs=["ref_1", "ref_2"],
            recovery_broker_trade_ids=["b_1", "b_2"],
            accumulated_pnl=-3.0,
            last_confirmed_outcome="loss",
            recovery_pending=True,
            meta={"attempt": 2},
            updated_at=explicit_dt,
        )
        sql, params = self.captured_queries[0]
        cols = self._extract_set_columns(sql)

        self.assertEqual(len(cols), len(set(cols)), f"Duplicate columns in SQL: {cols}")
        self.assertEqual(cols.count("updated_at"), 1)
        self.assertEqual(cols.count("current_step"), 1)
        self.assertEqual(cols.count("accumulated_pnl"), 1)
        self.assertEqual(cols.count("recovery_client_refs"), 1)
        self.assertEqual(cols.count("recovery_broker_trade_ids"), 1)
        self.assertEqual(cols.count("meta"), 1)

    async def test_updated_at_none_safely_uses_now(self):
        """Explicit updated_at=None safely defaults to now() instead of null assignment."""
        await self.repo.update_martingale_sequence(
            "seq_005",
            status=MartingaleStatus.PAUSED,
            updated_at=None,
        )
        sql, params = self.captured_queries[0]
        cols = self._extract_set_columns(sql)

        self.assertEqual(cols.count("updated_at"), 1)
        self.assertEqual(len(cols), len(set(cols)))
        self.assertIn("updated_at=now()", sql)
        self.assertEqual(params, (MartingaleStatus.PAUSED, "seq_005"))

    async def test_only_updated_at_updates_timestamp_without_duplicates(self):
        """Passing only updated_at produces valid single-column SQL."""
        explicit_dt = datetime(2026, 12, 17, 14, 15, 0, tzinfo=timezone.utc)
        await self.repo.update_martingale_sequence("seq_006", updated_at=explicit_dt)
        sql, params = self.captured_queries[0]
        cols = self._extract_set_columns(sql)

        self.assertEqual(cols, ["updated_at"])
        self.assertEqual(params, (explicit_dt, "seq_006"))

    async def test_in_memory_repo_updates_timestamp_on_sequence(self):
        """Verify InMemoryRepository also updates updated_at timestamp when updating sequence."""
        mem_repo = InMemoryRepository()
        seq = MartingaleSequenceRecord(
            sequence_id="mem_001",
            user_id="u_mem",
            mode="demo",
            asset="EURUSD_otc",
            base_stake=1.0,
            current_step=0,
            current_stake=1.0,
            status=MartingaleStatus.INITIAL_TRADE_OPEN,
            recovery_client_refs=[],
            recovery_broker_trade_ids=[],
            accumulated_pnl=0.0,
            recovery_pending=False,
            direction="CALL",
            meta={},
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await mem_repo.save_martingale_sequence(seq)

        # Update without explicit updated_at
        await mem_repo.update_martingale_sequence("mem_001", status=MartingaleStatus.RECOVERY_PENDING)
        updated = await mem_repo.get_martingale_sequence("mem_001")
        self.assertIsNotNone(updated)
        self.assertEqual(updated.status, MartingaleStatus.RECOVERY_PENDING)
        self.assertGreater(updated.updated_at, datetime(2026, 1, 1, tzinfo=timezone.utc))

        # Update with explicit updated_at
        explicit = datetime(2026, 12, 17, 14, 30, 0, tzinfo=timezone.utc)
        await mem_repo.update_martingale_sequence("mem_001", updated_at=explicit)
        updated2 = await mem_repo.get_martingale_sequence("mem_001")
        self.assertEqual(updated2.updated_at, explicit)


class LivePostgresMartingaleUpdateTests(unittest.IsolatedAsyncioTestCase):
    """Executes real SQL updates against PostgreSQL when DATABASE_URL is configured."""

    async def test_live_postgres_martingale_update_preserves_data_and_executes_cleanly(self):
        dsn = os.environ.get("DATABASE_URL")
        if not dsn:
            self.skipTest("DATABASE_URL not configured")

        repo = PostgresRepository(dsn)
        await repo.open(apply_schema=False)
        test_seq_id = f"test_regress_{uuid.uuid4().hex[:12]}"
        created_dt = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)

        try:
            # 1. Create a dedicated test record (never touching production rows)
            seq = MartingaleSequenceRecord(
                sequence_id=test_seq_id,
                user_id="test_user_regression",
                mode="demo",
                asset="GBPUSD_otc",
                base_stake=2.0,
                current_step=0,
                current_stake=2.0,
                status=MartingaleStatus.INITIAL_TRADE_OPEN,
                recovery_client_refs=[],
                recovery_broker_trade_ids=[],
                accumulated_pnl=0.0,
                recovery_pending=False,
                direction="PUT",
                meta={"source": "regression_test"},
                created_at=created_dt,
                updated_at=created_dt,
            )
            await repo.save_martingale_sequence(seq)

            # 2. Execute update with explicit updated_at (exactly as called by _restore_martingale_sequence)
            step1_time = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
            await repo.update_martingale_sequence(
                test_seq_id,
                status=MartingaleStatus.RECOVERY_PENDING,
                current_step=1,
                current_stake=4.0,
                accumulated_pnl=-2.0,
                last_confirmed_outcome="loss",
                recovery_pending=True,
                updated_at=step1_time,
            )

            rec = await repo.get_martingale_sequence(test_seq_id)
            self.assertIsNotNone(rec)
            self.assertEqual(rec.status, MartingaleStatus.RECOVERY_PENDING)
            self.assertEqual(rec.current_step, 1)
            self.assertEqual(rec.current_stake, 4.0)
            self.assertEqual(rec.accumulated_pnl, -2.0)
            self.assertEqual(rec.last_confirmed_outcome, "loss")
            self.assertTrue(rec.recovery_pending)
            self.assertEqual(rec.updated_at, step1_time)

            # 3. Execute update without explicit updated_at (auto updated_at=now())
            await repo.update_martingale_sequence(
                test_seq_id,
                status=MartingaleStatus.COMPLETED_SUCCESS,
                accumulated_pnl=1.66,
                last_confirmed_outcome="win",
                recovery_pending=False,
            )

            rec2 = await repo.get_martingale_sequence(test_seq_id)
            self.assertIsNotNone(rec2)
            self.assertEqual(rec2.status, MartingaleStatus.COMPLETED_SUCCESS)
            self.assertEqual(rec2.accumulated_pnl, 1.66)
            self.assertEqual(rec2.last_confirmed_outcome, "win")
            self.assertFalse(rec2.recovery_pending)
            self.assertGreater(rec2.updated_at, step1_time)

        finally:
            # Clean up ONLY the test sequence record
            await repo._exec("delete from autotrade_martingale_sequences where sequence_id=%s", (test_seq_id,))
            await repo.close()
