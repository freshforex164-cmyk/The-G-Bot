from pathlib import Path
"""Comprehensive test suite for G BOT Monetization and Token Entitlement System (Stage 1)."""
import asyncio
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os
import pytest

from tokens import (
    DuplicateReservationError,
    InMemoryTokenRepository,
    InsufficientTokensError,
    LedgerEntry,
    ReconciliationOutcome,
    ReservationNotFoundError,
    ReservationStateError,
    ReservationStatus,
    TokenBalance,
    TokenCategory,
    TokenConfig,
    TokenError,
    TokenReservation,
    TokenService,
    TransactionType,
)


@pytest.fixture
def token_config():
    return TokenConfig(
        daily_free_allowance=100,
        fixed_stake_cost=10,
        martingale_sequence_cost=10,
        reset_timezone="Africa/Lagos",
    )


@pytest.fixture
def repo():
    return InMemoryTokenRepository()


@pytest.fixture
def service(repo, token_config):
    return TokenService(repo, token_config)


@pytest.mark.asyncio
async def test_1_daily_allowance_creation(service):
    """1. Daily allowance creation: new user gets configured allowance (100) and ledger entry."""
    user_id = "tg:1001"
    balance = await service.get_balance(user_id)

    assert balance.user_id == user_id
    assert balance.daily_free == 100
    assert balance.purchased == 0
    assert balance.referral == 0
    assert balance.total_available == 100
    assert balance.last_daily_grant_date is not None

    history = await service.get_transaction_history(user_id)
    assert len(history) == 1
    assert history[0].transaction_type == TransactionType.DAILY_GRANT
    assert history[0].amount == 100
    assert history[0].token_source == TokenCategory.DAILY_FREE
    assert history[0].daily_free_delta == 100


@pytest.mark.asyncio
async def test_2_duplicate_daily_grant_prevention(service):
    """2. Duplicate daily-grant prevention: repeated calls on same Nigeria day do not grant extra tokens."""
    user_id = "tg:1002"
    b1 = await service.grant_daily_tokens(user_id)
    b2 = await service.grant_daily_tokens(user_id)
    b3 = await service.get_balance(user_id)

    assert b1.total_available == 100
    assert b2.total_available == 100
    assert b3.total_available == 100

    history = await service.get_transaction_history(user_id)
    daily_grants = [h for h in history if h.transaction_type == TransactionType.DAILY_GRANT]
    assert len(daily_grants) == 1


@pytest.mark.asyncio
async def test_3_nigeria_timezone_reset_boundaries(service):
    """3. Nigeria timezone reset boundaries: resets strictly at midnight Africa/Lagos (UTC+1)."""
    user_id = "tg:1003"
    tz = ZoneInfo("Africa/Lagos")

    # Day 1: 2026-12-16 23:59:00 Lagos (22:59:00 UTC)
    t1 = datetime(2026, 12, 16, 22, 59, 0, tzinfo=timezone.utc)
    b1 = await service.get_balance(user_id, as_of=t1)
    assert b1.daily_free == 100

    # Spend 20 tokens on Day 1
    await service.reserve_tokens(user_id, "seq-day1", amount=20, as_of=t1)
    b1_after = await service.get_balance(user_id, as_of=t1)
    assert b1_after.daily_free == 80

    # Still Day 1 at 23:59:59 Lagos (22:59:59 UTC) -> no reset yet
    t_edge = datetime(2026, 12, 16, 22, 59, 59, tzinfo=timezone.utc)
    b_edge = await service.get_balance(user_id, as_of=t_edge)
    assert b_edge.daily_free == 80

    # Day 2: 2026-12-17 00:00:01 Lagos (23:00:01 UTC) -> Midnight Nigeria has passed!
    t2 = datetime(2026, 12, 16, 23, 0, 1, tzinfo=timezone.utc)
    b2 = await service.get_balance(user_id, as_of=t2)
    assert b2.daily_free == 100

    history = await service.get_transaction_history(user_id)
    expiries = [h for h in history if h.transaction_type == TransactionType.DAILY_EXPIRY]
    grants = [h for h in history if h.transaction_type == TransactionType.DAILY_GRANT]

    assert len(expiries) == 1
    assert expiries[0].amount == 80
    assert len(grants) == 2


@pytest.mark.asyncio
async def test_4_separate_token_source_balances(service):
    """4. Separate token-source balances: daily_free, purchased, and referral tracked independently."""
    user_id = "tg:1004"
    await service.grant_daily_tokens(user_id)
    await service.credit_purchased_tokens(user_id, 50, idempotency_key="buy-50")
    await service.credit_referral_tokens(user_id, 30, idempotency_key="ref-30")

    b = await service.get_balance(user_id)
    assert b.daily_free == 100
    assert b.purchased == 50
    assert b.referral == 30
    assert b.total_available == 180

    d = b.to_dict()
    assert d["daily_free"] == 100
    assert d["purchased"] == 50
    assert d["referral"] == 30
    assert d["total_available"] == 180


@pytest.mark.asyncio
async def test_5_purchased_and_referral_token_non_expiration(service):
    """5. Purchased and referral tokens do not expire across multiple daily resets."""
    user_id = "tg:1005"
    tz = ZoneInfo("Africa/Lagos")

    # Day 1: initialize and credit purchased + referral
    t1 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=tz)
    await service.get_balance(user_id, as_of=t1)
    await service.credit_purchased_tokens(user_id, 150, idempotency_key="buy-150", as_of=t1)
    await service.credit_referral_tokens(user_id, 75, idempotency_key="ref-75", as_of=t1)

    # Advance 3 Nigeria days
    t2 = datetime(2026, 12, 19, 12, 0, 0, tzinfo=tz)
    b2 = await service.get_balance(user_id, as_of=t2)

    assert b2.daily_free == 100  # Today's fresh daily allowance
    assert b2.purchased == 150  # Purchased tokens UNTOUCHED
    assert b2.referral == 75    # Referral tokens UNTOUCHED
    assert b2.total_available == 325


@pytest.mark.asyncio
async def test_6_successful_reservations(service):
    """6. Successful reservations: reserves tokens, creates pending reservation, debits available balance."""
    user_id = "tg:1006"
    res = await service.reserve_tokens(user_id, "seq-001", amount=10, stake_mode="fixed")

    assert res.user_id == user_id
    assert res.sequence_id == "seq-001"
    assert res.amount == 10
    assert res.daily_free_amount == 10
    assert res.purchased_amount == 0
    assert res.referral_amount == 0
    assert res.status == ReservationStatus.PENDING

    bal = await service.get_balance(user_id)
    assert bal.daily_free == 90
    assert bal.total_available == 90

    history = await service.get_transaction_history(user_id)
    reserve_entries = [h for h in history if h.transaction_type == TransactionType.RESERVATION_CREATED]
    assert len(reserve_entries) == 1
    assert reserve_entries[0].amount == 10
    assert reserve_entries[0].sequence_id == "seq-001"


@pytest.mark.asyncio
async def test_7_insufficient_balance_rejection(service):
    """7. Insufficient balance rejection: rejects cleanly when total available < required amount."""
    user_id = "tg:1007"
    # Spend 95 tokens out of 100
    await service.reserve_tokens(user_id, "seq-prep", amount=95)
    bal = await service.get_balance(user_id)
    assert bal.total_available == 5

    with pytest.raises(InsufficientTokensError) as exc_info:
        await service.reserve_tokens(user_id, "seq-fail", amount=10)

    assert exc_info.value.required == 10
    assert exc_info.value.available == 5

    # Balance remains intact at 5
    bal_after = await service.get_balance(user_id)
    assert bal_after.total_available == 5

    # No reservation created for seq-fail
    res = await service.get_reservation("seq-fail")
    assert res is None


@pytest.mark.asyncio
async def test_8_duplicate_reservation_prevention(service):
    """8. Duplicate reservation prevention: re-reserving same sequence returns existing reservation idempotently."""
    user_id = "tg:1008"
    res1 = await service.reserve_tokens(user_id, "seq-dup", amount=10)
    res2 = await service.reserve_tokens(user_id, "seq-dup", amount=10)

    assert res1.sequence_id == res2.sequence_id
    assert res1.status == res2.status == ReservationStatus.PENDING

    bal = await service.get_balance(user_id)
    # Debited only ONCE (100 - 10 = 90), not twice
    assert bal.total_available == 90


@pytest.mark.asyncio
async def test_9_concurrent_reservation_attempts(service):
    """9. Concurrent reservation attempts: concurrency-safe, exactly one succeeds when balance is limited."""
    user_id = "tg:1009"
    # User has 100 tokens. Spend 85 so only 15 remain.
    await service.reserve_tokens(user_id, "seq-prep-9", amount=85)
    bal = await service.get_balance(user_id)
    assert bal.total_available == 15

    # Launch two concurrent reservations of 10 tokens each
    async def try_reserve(seq_id: str):
        try:
            return await service.reserve_tokens(user_id, seq_id, amount=10)
        except Exception as exc:
            return exc

    results = await asyncio.gather(
        try_reserve("seq-c1"),
        try_reserve("seq-c2"),
    )

    successes = [r for r in results if isinstance(r, TokenReservation)]
    errors = [r for r in results if isinstance(r, InsufficientTokensError)]

    assert len(successes) == 1
    assert len(errors) == 1

    bal_final = await service.get_balance(user_id)
    assert bal_final.total_available == 5
    assert bal_final.daily_free >= 0


@pytest.mark.asyncio
async def test_10_successful_reservation_finalization(service):
    """10. Successful reservation finalization: broker confirms initial order accepted -> status becomes finalized."""
    user_id = "tg:1010"
    await service.reserve_tokens(user_id, "seq-fin", amount=10)

    finalized = await service.finalize_reservation("seq-fin", meta={"broker_trade_id": "po_9988"})
    assert finalized.status == ReservationStatus.FINALIZED
    assert finalized.finalized_at is not None
    assert finalized.meta.get("broker_trade_id") == "po_9988"

    # Idempotent re-finalization
    finalized2 = await service.finalize_reservation("seq-fin")
    assert finalized2.status == ReservationStatus.FINALIZED

    history = await service.get_transaction_history(user_id)
    fin_entries = [h for h in history if h.transaction_type == TransactionType.RESERVATION_FINALIZED]
    assert len(fin_entries) == 1


@pytest.mark.asyncio
async def test_11_definite_submission_failure_and_reservation_release(service):
    """11. Definite submission failure and reservation release: restores tokens to balance on broker rejection."""
    user_id = "tg:1011"
    await service.reserve_tokens(user_id, "seq-rel", amount=10)
    b_mid = await service.get_balance(user_id)
    assert b_mid.total_available == 90

    released = await service.release_reservation("seq-rel", reason="broker rejected: minimum payout changed")
    assert released.status == ReservationStatus.RELEASED
    assert released.released_at is not None
    assert released.meta.get("release_reason") == "broker rejected: minimum payout changed"

    # Tokens restored back to available balance
    b_restored = await service.get_balance(user_id)
    assert b_restored.total_available == 100

    # Cannot finalize an already released reservation
    with pytest.raises(ReservationStateError):
        await service.finalize_reservation("seq-rel")


@pytest.mark.asyncio
async def test_12_uncertain_submission_outcome_and_pending_reconciliation(service):
    """12. Uncertain submission outcome: keeps reservation pending until reconciliation establishes outcome."""
    user_id = "tg:1012"
    await service.reserve_tokens(user_id, "seq-unc", amount=10)

    # Broker submission timed out / network glitch
    res = await service.reconcile_submission("seq-unc", outcome="uncertain", reason="network timeout")
    assert res is not None
    assert res.status == ReservationStatus.PENDING
    assert res.meta.get("uncertain_reason") == "network timeout"

    # Tokens remain reserved while outcome is uncertain
    bal = await service.get_balance(user_id)
    assert bal.total_available == 90

    # Later reconciliation discovers broker accepted order
    res_final = await service.reconcile_submission("seq-unc", outcome="accepted", meta={"confirmed_by": "poll"})
    assert res_final is not None
    assert res_final.status == ReservationStatus.FINALIZED


@pytest.mark.asyncio
async def test_13_one_reservation_per_sequence(service):
    """13. One reservation per sequence: strict 1:1 mapping between sequence ID and reservation."""
    user_id_a = "tg:1013a"
    user_id_b = "tg:1013b"

    await service.reserve_tokens(user_id_a, "seq-shared", amount=10)

    # Another user cannot claim or reuse the same sequence ID
    with pytest.raises(DuplicateReservationError):
        await service.reserve_tokens(user_id_b, "seq-shared", amount=10)


@pytest.mark.asyncio
async def test_14_martingale_recovery_without_additional_token_charges(service):
    """14. Martingale recovery without additional token charges: entire sequence costs 10 tokens once."""
    user_id = "tg:1014"
    seq_id = "seq-martingale-chain"

    # Initial order step 0
    res_step0 = await service.reserve_tokens(user_id, seq_id, amount=10, stake_mode="martingale")
    await service.finalize_reservation(seq_id)

    bal_after_step0 = await service.get_balance(user_id)
    assert bal_after_step0.total_available == 90

    # Recovery order step 1 arrives with same sequence_id
    res_step1 = await service.reserve_tokens(user_id, seq_id, amount=10, stake_mode="martingale")
    assert res_step1.status == ReservationStatus.FINALIZED

    # Recovery order step 2 arrives with same sequence_id
    res_step2 = await service.reserve_tokens(user_id, seq_id, amount=10, stake_mode="martingale")
    assert res_step2.status == ReservationStatus.FINALIZED

    # Balance must still be 90 (NO additional tokens charged for recovery steps!)
    bal_after_recoveries = await service.get_balance(user_id)
    assert bal_after_recoveries.total_available == 90


@pytest.mark.asyncio
async def test_15_existing_sequence_continuity_after_daily_reset(service):
    """15. Existing sequence continuity after daily reset: sequence can finish even if daily allowance resets."""
    user_id = "tg:1015"
    tz = ZoneInfo("Africa/Lagos")

    # Day 1: sequence begins and reserves tokens
    t1 = datetime(2026, 12, 16, 23, 50, 0, tzinfo=tz)
    res_d1 = await service.reserve_tokens(user_id, "seq-cross-midnight", amount=10, as_of=t1)
    assert res_d1.status == ReservationStatus.PENDING

    # Day 2: Midnight Nigeria passes while sequence is in flight
    t2 = datetime(2026, 12, 17, 0, 10, 0, tzinfo=tz)
    bal_d2 = await service.get_balance(user_id, as_of=t2)
    assert bal_d2.daily_free == 100

    # Sequence completes and broker confirms execution on Day 2
    finalized = await service.finalize_reservation("seq-cross-midnight", as_of=t2)
    assert finalized.status == ReservationStatus.FINALIZED

    # Day 2 balance remains untouched at 100
    bal_final = await service.get_balance(user_id, as_of=t2)
    assert bal_final.daily_free == 100


@pytest.mark.asyncio
async def test_16_idempotent_ledger_operations(service):
    """16. Idempotent ledger operations: duplicate keys return existing state without duplicate ledger entries."""
    user_id = "tg:1016"
    idem = "purchase-unique-txn-777"

    b1 = await service.credit_purchased_tokens(user_id, 25, idempotency_key=idem)
    b2 = await service.credit_purchased_tokens(user_id, 25, idempotency_key=idem)

    assert b1.purchased == b2.purchased == 25

    history = await service.get_transaction_history(user_id)
    matching = [h for h in history if h.idempotency_key == idem]
    assert len(matching) == 1
    assert matching[0].amount == 25


@pytest.mark.asyncio
async def test_17_priority_deduction_order(service):
    """17. Deductions follow strict priority: daily_free first, then referral, then purchased."""
    user_id = "tg:1017"
    await service.grant_daily_tokens(user_id)  # 100 daily
    # Manually adjust daily to 5
    await service.adjust_tokens(user_id, daily_delta=-95, idempotency_key="adj-1")
    await service.credit_referral_tokens(user_id, 10, idempotency_key="ref-10")
    await service.credit_purchased_tokens(user_id, 20, idempotency_key="pur-20")

    b_initial = await service.get_balance(user_id)
    assert b_initial.daily_free == 5
    assert b_initial.referral == 10
    assert b_initial.purchased == 20
    assert b_initial.total_available == 35

    # Reserve 12 tokens: should consume 5 daily, 7 referral, 0 purchased
    res = await service.reserve_tokens(user_id, "seq-prio", amount=12)
    assert res.daily_free_amount == 5
    assert res.referral_amount == 7
    assert res.purchased_amount == 0

    b_after = await service.get_balance(user_id)
    assert b_after.daily_free == 0
    assert b_after.referral == 3
    assert b_after.purchased == 20
    assert b_after.total_available == 23


@pytest.mark.asyncio
async def test_18_release_after_daily_reset_restores_non_expiring_tokens(service):
    """18. Release across daily boundary: purchased/referral 100% restored, expired daily tokens not resurrected."""
    user_id = "tg:1018"
    tz = ZoneInfo("Africa/Lagos")

    t1 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=tz)
    # Grant daily (100) and purchased (50)
    await service.credit_purchased_tokens(user_id, 50, idempotency_key="pur-50", as_of=t1)
    # Drain daily free to 0
    await service.adjust_tokens(user_id, daily_delta=-100, idempotency_key="drain-daily", as_of=t1)

    # Reserve 10 tokens (comes 100% from purchased)
    res = await service.reserve_tokens(user_id, "seq-purchased", amount=10, as_of=t1)
    assert res.purchased_amount == 10

    # Roll over to next day
    t2 = datetime(2026, 12, 17, 12, 0, 0, tzinfo=tz)
    # Release on Day 2
    await service.release_reservation("seq-purchased", reason="canceled", as_of=t2)

    bal = await service.get_balance(user_id, as_of=t2)
    # Purchased tokens 100% restored (back to 50)
    assert bal.purchased == 50
    # Day 2 gets fresh daily free (100)
    assert bal.daily_free == 100


DSN = os.environ.get("AUTOTRADE_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")


@pytest.mark.skipif(not DSN, reason="PostgreSQL test database not configured")
@pytest.mark.asyncio
async def test_postgres_token_repository():
    """Verify PostgresTokenRepository against real PostgreSQL instance when configured."""
    from psycopg_pool import AsyncConnectionPool
    from tokens import PostgresTokenRepository

    schema_sql = (Path(__file__).resolve().parent.parent / "autotrade" / "schema.sql").read_text()
    async with AsyncConnectionPool(DSN, min_size=1, max_size=3) as pool:
        async with pool.connection() as conn:
            await conn.execute(schema_sql)

        pg_repo = PostgresTokenRepository(pool)
        pg_service = TokenService(pg_repo)
        user = f"tg:test_pg_{int(datetime.now().timestamp())}"

        # 1. Daily grant
        b = await pg_service.get_balance(user)
        assert b.daily_free == 100

        # 2. Reserve tokens
        seq = f"seq_pg_{int(datetime.now().timestamp())}"
        res = await pg_service.reserve_tokens(user, seq, amount=10)
        assert res.status == ReservationStatus.PENDING

        # 3. Finalize reservation
        fin = await pg_service.finalize_reservation(seq)
        assert fin.status == ReservationStatus.FINALIZED

        # 4. Transaction history
        hist = await pg_service.get_transaction_history(user)
        assert len(hist) >= 2
