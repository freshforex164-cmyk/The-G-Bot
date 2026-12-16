"""High-level Token Entitlement, Reservation, and Ledger Service."""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from typing import Any, Callable

from .config import TokenConfig, load_token_config
from .models import (
    DuplicateReservationError,
    InsufficientTokensError,
    LedgerEntry,
    ReconciliationOutcome,
    ReservationNotFoundError,
    ReservationStateError,
    ReservationStatus,
    TokenBalance,
    TokenCategory,
    TokenReservation,
    TransactionType,
)
from .repository import TokenRepository

log = logging.getLogger("gbot.tokens")


class TokenService:
    """Provides internal service methods for token entitlements, reservations, and ledger audit."""

    def __init__(
        self,
        repo: TokenRepository,
        config: TokenConfig | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.repo = repo
        self.config = config or load_token_config()
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self, as_of: datetime | None = None) -> datetime:
        dt = as_of or self._clock()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    def _nigeria_date(self, as_of: datetime | None = None) -> date:
        dt = self._now(as_of)
        return dt.astimezone(self.config.tz).date()

    async def _ensure_daily_grant(self, user_id: str, *, as_of: datetime | None = None) -> TokenBalance:
        """Internal helper: verify and idempotently grant daily free allowance for Nigeria day."""
        now_dt = self._now(as_of)
        current_nig_date = self._nigeria_date(as_of)

        bal = await self.repo.get_balance(user_id)
        if bal is None:
            # First-time user initialization
            new_bal = TokenBalance(
                user_id=user_id,
                daily_free=self.config.daily_free_allowance,
                purchased=0,
                referral=0,
                last_daily_grant_date=current_nig_date,
                created_at=now_dt,
                updated_at=now_dt,
            )
            saved_bal = await self.repo.save_balance(new_bal)
            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=TransactionType.DAILY_GRANT,
                    amount=self.config.daily_free_allowance,
                    token_source=TokenCategory.DAILY_FREE,
                    daily_free_delta=self.config.daily_free_allowance,
                    purchased_delta=0,
                    referral_delta=0,
                    sequence_id=None,
                    idempotency_key=f"daily_grant:{user_id}:{current_nig_date.isoformat()}",
                    created_at=now_dt,
                    meta={"timezone": self.config.reset_timezone, "calendar_day": current_nig_date.isoformat()},
                )
            )
            return saved_bal

        # Existing user: check if Nigeria calendar day has rolled over
        if bal.last_daily_grant_date is None or bal.last_daily_grant_date < current_nig_date:
            expired_daily = bal.daily_free
            if expired_daily > 0:
                # Log expiry of unspent daily free tokens from prior day
                await self.repo.insert_ledger_entry(
                    LedgerEntry(
                        id=None,
                        user_id=user_id,
                        transaction_type=TransactionType.DAILY_EXPIRY,
                        amount=expired_daily,
                        token_source=TokenCategory.DAILY_FREE,
                        daily_free_delta=-expired_daily,
                        purchased_delta=0,
                        referral_delta=0,
                        sequence_id=None,
                        idempotency_key=f"daily_expiry:{user_id}:{(bal.last_daily_grant_date or current_nig_date).isoformat()}",
                        created_at=now_dt,
                        meta={"prior_grant_date": bal.last_daily_grant_date.isoformat() if bal.last_daily_grant_date else None},
                    )
                )

            # Grant today's fresh allowance; purchased and referral balances remain untouched
            updated_bal = TokenBalance(
                user_id=user_id,
                daily_free=self.config.daily_free_allowance,
                purchased=bal.purchased,
                referral=bal.referral,
                last_daily_grant_date=current_nig_date,
                created_at=bal.created_at,
                updated_at=now_dt,
            )
            saved_bal = await self.repo.save_balance(updated_bal)
            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=TransactionType.DAILY_GRANT,
                    amount=self.config.daily_free_allowance,
                    token_source=TokenCategory.DAILY_FREE,
                    daily_free_delta=self.config.daily_free_allowance,
                    purchased_delta=0,
                    referral_delta=0,
                    sequence_id=None,
                    idempotency_key=f"daily_grant:{user_id}:{current_nig_date.isoformat()}",
                    created_at=now_dt,
                    meta={"timezone": self.config.reset_timezone, "calendar_day": current_nig_date.isoformat()},
                )
            )
            return saved_bal

        return bal

    async def get_balance(self, user_id: str, *, as_of: datetime | None = None, auto_grant: bool = True) -> TokenBalance:
        """Retrieve the user's token balances. Automatically provisions daily allowance if due."""
        async with self.repo.atomic_user(user_id):
            if auto_grant:
                return await self._ensure_daily_grant(user_id, as_of=as_of)
            bal = await self.repo.get_balance(user_id)
            if bal is None:
                now_dt = self._now(as_of)
                return TokenBalance(user_id=user_id, daily_free=0, purchased=0, referral=0, created_at=now_dt, updated_at=now_dt)
            return bal

    async def grant_daily_tokens(self, user_id: str, *, as_of: datetime | None = None) -> TokenBalance:
        """Idempotently grant daily free allowance for the current Nigeria calendar day."""
        async with self.repo.atomic_user(user_id):
            return await self._ensure_daily_grant(user_id, as_of=as_of)

    async def reserve_tokens(
        self,
        user_id: str,
        sequence_id: str,
        amount: int | None = None,
        *,
        stake_mode: str = "fixed",
        idempotency_key: str | None = None,
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenReservation:
        """Reserve required tokens for a new auto-trade sequence before order placement."""
        if not sequence_id:
            raise ValueError("sequence_id must not be empty")

        req_amount = (
            amount
            if amount is not None
            else (self.config.martingale_sequence_cost if stake_mode == "martingale" else self.config.fixed_stake_cost)
        )
        if req_amount <= 0:
            raise ValueError(f"Token reservation amount must be positive, got {req_amount}")

        async with self.repo.atomic_user(user_id):
            # 1. Check if a reservation already exists for this sequence ID
            existing = await self.repo.get_reservation(sequence_id)
            if existing is not None:
                if existing.user_id != user_id:
                    raise DuplicateReservationError(
                        f"Sequence {sequence_id} is already reserved by another user ({existing.user_id})"
                    )
                if existing.status == ReservationStatus.PENDING:
                    return existing  # Idempotent replay of existing pending reservation
                if existing.status == ReservationStatus.FINALIZED:
                    return existing  # Already finalized (e.g. Martingale recovery step; no additional charge)
                if existing.status == ReservationStatus.RELEASED:
                    raise ReservationStateError(
                        f"Sequence {sequence_id} reservation was previously released and cannot be re-reserved"
                    )

            # 2. Ensure daily grant is current
            bal = await self._ensure_daily_grant(user_id, as_of=as_of)

            # 3. Check sufficient total available balance
            if bal.total_available < req_amount:
                raise InsufficientTokensError(
                    f"Insufficient tokens: required {req_amount}, available {bal.total_available}",
                    required=req_amount,
                    available=bal.total_available,
                )

            # 4. Allocate deduction in strict priority order: daily_free -> referral -> purchased
            # Daily free tokens expire at midnight so spending them first preserves user non-expiring tokens.
            daily_deduct = min(bal.daily_free, req_amount)
            rem = req_amount - daily_deduct
            ref_deduct = min(bal.referral, rem)
            rem -= ref_deduct
            pur_deduct = rem

            assert daily_deduct + ref_deduct + pur_deduct == req_amount
            assert bal.daily_free >= daily_deduct
            assert bal.referral >= ref_deduct
            assert bal.purchased >= pur_deduct

            now_dt = self._now(as_of)

            # 5. Update user balance
            new_bal = TokenBalance(
                user_id=user_id,
                daily_free=bal.daily_free - daily_deduct,
                purchased=bal.purchased - pur_deduct,
                referral=bal.referral - ref_deduct,
                last_daily_grant_date=bal.last_daily_grant_date,
                created_at=bal.created_at,
                updated_at=now_dt,
            )
            await self.repo.save_balance(new_bal)

            # 6. Determine token source classification
            if daily_deduct == req_amount:
                source = TokenCategory.DAILY_FREE
            elif pur_deduct == req_amount:
                source = TokenCategory.PURCHASED
            elif ref_deduct == req_amount:
                source = TokenCategory.REFERRAL
            else:
                source = TokenCategory.MIXED

            # 7. Create reservation
            res = TokenReservation(
                id=None,
                user_id=user_id,
                sequence_id=sequence_id,
                amount=req_amount,
                daily_free_amount=daily_deduct,
                purchased_amount=pur_deduct,
                referral_amount=ref_deduct,
                status=ReservationStatus.PENDING,
                created_at=now_dt,
                updated_at=now_dt,
                meta=meta or {},
            )
            saved_res = await self.repo.save_reservation(res)

            # 8. Record permanent ledger transaction
            idem = idempotency_key or f"reserve:{sequence_id}"
            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=TransactionType.RESERVATION_CREATED,
                    amount=req_amount,
                    token_source=source,
                    daily_free_delta=-daily_deduct,
                    purchased_delta=-pur_deduct,
                    referral_delta=-ref_deduct,
                    sequence_id=sequence_id,
                    idempotency_key=idem,
                    created_at=now_dt,
                    meta={"stake_mode": stake_mode, **(meta or {})},
                )
            )
            return saved_res

    async def finalize_reservation(
        self,
        sequence_id: str,
        *,
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenReservation:
        """Finalize a token reservation once the broker definitively accepts the order."""
        res = await self.repo.get_reservation(sequence_id)
        if res is None:
            raise ReservationNotFoundError(f"Reservation for sequence {sequence_id} not found")

        async with self.repo.atomic_user(res.user_id):
            res = await self.repo.get_reservation(sequence_id)
            assert res is not None
            if res.status == ReservationStatus.FINALIZED:
                return res  # Idempotent
            if res.status == ReservationStatus.RELEASED:
                raise ReservationStateError(
                    f"Cannot finalize released reservation for sequence {sequence_id}"
                )

            now_dt = self._now(as_of)
            merged_meta = dict(res.meta)
            if meta:
                merged_meta.update(meta)

            updated = TokenReservation(
                id=res.id,
                user_id=res.user_id,
                sequence_id=res.sequence_id,
                amount=res.amount,
                daily_free_amount=res.daily_free_amount,
                purchased_amount=res.purchased_amount,
                referral_amount=res.referral_amount,
                status=ReservationStatus.FINALIZED,
                created_at=res.created_at,
                updated_at=now_dt,
                finalized_at=now_dt,
                released_at=None,
                meta=merged_meta,
            )
            saved = await self.repo.save_reservation(updated)

            source = (
                TokenCategory.MIXED
                if sum(bool(x) for x in (res.daily_free_amount, res.purchased_amount, res.referral_amount)) > 1
                else (
                    TokenCategory.DAILY_FREE
                    if res.daily_free_amount
                    else (TokenCategory.PURCHASED if res.purchased_amount else TokenCategory.REFERRAL)
                )
            )

            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=res.user_id,
                    transaction_type=TransactionType.RESERVATION_FINALIZED,
                    amount=res.amount,
                    token_source=source,
                    daily_free_delta=0,
                    purchased_delta=0,
                    referral_delta=0,
                    sequence_id=sequence_id,
                    idempotency_key=f"finalize:{sequence_id}",
                    created_at=now_dt,
                    meta=merged_meta,
                )
            )
            return saved

    async def release_reservation(
        self,
        sequence_id: str,
        *,
        reason: str = "",
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenReservation:
        """Release a reservation and restore tokens when order is definitively rejected by broker."""
        res = await self.repo.get_reservation(sequence_id)
        if res is None:
            raise ReservationNotFoundError(f"Reservation for sequence {sequence_id} not found")

        async with self.repo.atomic_user(res.user_id):
            res = await self.repo.get_reservation(sequence_id)
            assert res is not None
            if res.status == ReservationStatus.RELEASED:
                return res  # Idempotent
            if res.status == ReservationStatus.FINALIZED:
                raise ReservationStateError(
                    f"Cannot release finalized reservation for sequence {sequence_id}"
                )

            now_dt = self._now(as_of)
            current_nig_date = self._nigeria_date(as_of)
            res_nig_date = res.created_at.astimezone(self.config.tz).date()

            # Purchased and referral tokens NEVER expire under current policy -> 100% restored
            pur_restore = res.purchased_amount
            ref_restore = res.referral_amount

            # Daily free tokens are restored if release occurs on the same Nigeria calendar day
            same_day = current_nig_date == res_nig_date
            daily_restore = res.daily_free_amount if same_day else 0

            bal = await self.repo.get_balance(res.user_id)
            if bal:
                updated_bal = TokenBalance(
                    user_id=bal.user_id,
                    daily_free=bal.daily_free + daily_restore,
                    purchased=bal.purchased + pur_restore,
                    referral=bal.referral + ref_restore,
                    last_daily_grant_date=bal.last_daily_grant_date,
                    created_at=bal.created_at,
                    updated_at=now_dt,
                )
                await self.repo.save_balance(updated_bal)

            merged_meta = dict(res.meta)
            if reason:
                merged_meta["release_reason"] = reason
            if meta:
                merged_meta.update(meta)

            updated = TokenReservation(
                id=res.id,
                user_id=res.user_id,
                sequence_id=res.sequence_id,
                amount=res.amount,
                daily_free_amount=res.daily_free_amount,
                purchased_amount=res.purchased_amount,
                referral_amount=res.referral_amount,
                status=ReservationStatus.RELEASED,
                created_at=res.created_at,
                updated_at=now_dt,
                finalized_at=res.finalized_at,
                released_at=now_dt,
                meta=merged_meta,
            )
            saved = await self.repo.save_reservation(updated)

            source = (
                TokenCategory.MIXED
                if sum(bool(x) for x in (res.daily_free_amount, res.purchased_amount, res.referral_amount)) > 1
                else (
                    TokenCategory.DAILY_FREE
                    if res.daily_free_amount
                    else (TokenCategory.PURCHASED if res.purchased_amount else TokenCategory.REFERRAL)
                )
            )

            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=res.user_id,
                    transaction_type=TransactionType.RESERVATION_RELEASED,
                    amount=res.amount,
                    token_source=source,
                    daily_free_delta=daily_restore,
                    purchased_delta=pur_restore,
                    referral_delta=ref_restore,
                    sequence_id=sequence_id,
                    idempotency_key=f"release:{sequence_id}",
                    created_at=now_dt,
                    meta={"same_day_release": same_day, **merged_meta},
                )
            )
            return saved

    async def reconcile_submission(
        self,
        sequence_id: str,
        outcome: str,
        *,
        reason: str = "",
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenReservation | None:
        """Handle reconciliation outcomes: accepted, rejected, or uncertain."""
        norm = outcome.strip().lower()
        if norm == ReconciliationOutcome.ACCEPTED:
            return await self.finalize_reservation(sequence_id, meta=meta, as_of=as_of)
        elif norm == ReconciliationOutcome.REJECTED:
            return await self.release_reservation(sequence_id, reason=reason, meta=meta, as_of=as_of)
        elif norm == ReconciliationOutcome.UNCERTAIN:
            # Uncertain outcome: do NOT auto-release. Keep pending for manual or delayed broker reconciliation.
            res = await self.repo.get_reservation(sequence_id)
            if res is not None and res.status == ReservationStatus.PENDING:
                merged = dict(res.meta)
                merged["uncertain_at"] = self._now(as_of).isoformat()
                if reason:
                    merged["uncertain_reason"] = reason
                if meta:
                    merged.update(meta)
                await self.repo.update_reservation_meta(sequence_id, merged)
                return await self.repo.get_reservation(sequence_id)
            return res
        else:
            raise ValueError(f"Invalid reconciliation outcome: {outcome}")

    async def credit_purchased_tokens(
        self,
        user_id: str,
        amount: int,
        idempotency_key: str,
        *,
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenBalance:
        """Credit purchased tokens to a user (e.g. Telegram Stars in later stages). Purchased tokens never expire."""
        if amount <= 0:
            raise ValueError(f"Credit amount must be positive, got {amount}")

        async with self.repo.atomic_user(user_id):
            existing = await self.repo.get_ledger_entry_by_idempotency_key(idempotency_key)
            if existing is not None:
                bal = await self.repo.get_balance(user_id)
                assert bal is not None
                return bal

            bal = await self._ensure_daily_grant(user_id, as_of=as_of)
            now_dt = self._now(as_of)

            updated = TokenBalance(
                user_id=user_id,
                daily_free=bal.daily_free,
                purchased=bal.purchased + amount,
                referral=bal.referral,
                last_daily_grant_date=bal.last_daily_grant_date,
                created_at=bal.created_at,
                updated_at=now_dt,
            )
            saved_bal = await self.repo.save_balance(updated)

            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=TransactionType.PURCHASE_CREDIT,
                    amount=amount,
                    token_source=TokenCategory.PURCHASED,
                    daily_free_delta=0,
                    purchased_delta=amount,
                    referral_delta=0,
                    sequence_id=None,
                    idempotency_key=idempotency_key,
                    created_at=now_dt,
                    meta=meta or {},
                )
            )
            return saved_bal

    async def credit_referral_tokens(
        self,
        user_id: str,
        amount: int,
        idempotency_key: str,
        *,
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenBalance:
        """Credit referral reward tokens to a user. Referral tokens never expire."""
        if amount <= 0:
            raise ValueError(f"Credit amount must be positive, got {amount}")

        async with self.repo.atomic_user(user_id):
            existing = await self.repo.get_ledger_entry_by_idempotency_key(idempotency_key)
            if existing is not None:
                bal = await self.repo.get_balance(user_id)
                assert bal is not None
                return bal

            bal = await self._ensure_daily_grant(user_id, as_of=as_of)
            now_dt = self._now(as_of)

            updated = TokenBalance(
                user_id=user_id,
                daily_free=bal.daily_free,
                purchased=bal.purchased,
                referral=bal.referral + amount,
                last_daily_grant_date=bal.last_daily_grant_date,
                created_at=bal.created_at,
                updated_at=now_dt,
            )
            saved_bal = await self.repo.save_balance(updated)

            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=TransactionType.REFERRAL_CREDIT,
                    amount=amount,
                    token_source=TokenCategory.REFERRAL,
                    daily_free_delta=0,
                    purchased_delta=0,
                    referral_delta=amount,
                    sequence_id=None,
                    idempotency_key=idempotency_key,
                    created_at=now_dt,
                    meta=meta or {},
                )
            )
            return saved_bal

    async def adjust_tokens(
        self,
        user_id: str,
        *,
        daily_delta: int = 0,
        purchased_delta: int = 0,
        referral_delta: int = 0,
        transaction_type: str = TransactionType.ADMIN_ADJUSTMENT,
        idempotency_key: str,
        reason: str = "",
        meta: dict[str, Any] | None = None,
        as_of: datetime | None = None,
    ) -> TokenBalance:
        """Perform administrative adjustment, refund, or reversal."""
        async with self.repo.atomic_user(user_id):
            existing = await self.repo.get_ledger_entry_by_idempotency_key(idempotency_key)
            if existing is not None:
                bal = await self.repo.get_balance(user_id)
                assert bal is not None
                return bal

            bal = await self._ensure_daily_grant(user_id, as_of=as_of)
            now_dt = self._now(as_of)

            new_daily = bal.daily_free + daily_delta
            new_pur = bal.purchased + purchased_delta
            new_ref = bal.referral + referral_delta

            if new_daily < 0 or new_pur < 0 or new_ref < 0:
                raise ValueError("Adjustment would result in a negative token balance category")

            updated = TokenBalance(
                user_id=user_id,
                daily_free=new_daily,
                purchased=new_pur,
                referral=new_ref,
                last_daily_grant_date=bal.last_daily_grant_date,
                created_at=bal.created_at,
                updated_at=now_dt,
            )
            saved_bal = await self.repo.save_balance(updated)

            total_delta = daily_delta + purchased_delta + referral_delta
            source = (
                TokenCategory.DAILY_FREE
                if (daily_delta and not purchased_delta and not referral_delta)
                else (
                    TokenCategory.PURCHASED
                    if (purchased_delta and not daily_delta and not referral_delta)
                    else (
                        TokenCategory.REFERRAL
                        if (referral_delta and not daily_delta and not purchased_delta)
                        else TokenCategory.MIXED
                    )
                )
            )

            merged_meta = dict(meta or {})
            if reason:
                merged_meta["reason"] = reason

            await self.repo.insert_ledger_entry(
                LedgerEntry(
                    id=None,
                    user_id=user_id,
                    transaction_type=transaction_type,
                    amount=abs(total_delta),
                    token_source=source,
                    daily_free_delta=daily_delta,
                    purchased_delta=purchased_delta,
                    referral_delta=referral_delta,
                    sequence_id=None,
                    idempotency_key=idempotency_key,
                    created_at=now_dt,
                    meta=merged_meta,
                )
            )
            return saved_bal

    async def get_transaction_history(
        self, user_id: str, *, limit: int = 50, offset: int = 0
    ) -> list[LedgerEntry]:
        """Retrieve token ledger transaction history in reverse chronological order."""
        return await self.repo.list_ledger_entries(user_id, limit=limit, offset=offset)

    async def get_reservation(self, sequence_id: str) -> TokenReservation | None:
        """Lookup an existing token reservation by sequence ID."""
        return await self.repo.get_reservation(sequence_id)
    async def list_pending_reservations(self, user_id: str) -> list[TokenReservation]:
        """List all currently pending reservations for a given user."""
        return await self.repo.list_pending_reservations(user_id)
