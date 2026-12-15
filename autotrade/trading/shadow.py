"""Shadow trading models and hypothetical outcome tracking."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any
import uuid


@dataclass
class ShadowRecord:
    id: str
    experiment_id: str
    user_id: str
    asset: str
    original_direction: str          # CALL | PUT
    hypothetical_direction: str      # CALL | PUT
    entry_timestamp: datetime
    expiry_seconds: int
    entry_price: float | None = None
    settlement_price: float | None = None
    hypothetical_outcome: str | None = None   # win | loss | draw | incomplete
    status: str = "pending"                   # pending | settled | incomplete
    data_quality: str = "complete"            # complete | missing_entry_price | missing_settlement_price | incomplete
    reason: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
    settled_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.entry_timestamp:
            data["entry_timestamp"] = self.entry_timestamp.isoformat()
        if self.settled_at:
            data["settled_at"] = self.settled_at.isoformat()
        return data


def create_shadow_record(
    experiment_id: str,
    user_id: str,
    asset: str,
    original_direction: str,
    hypothetical_direction: str,
    entry_timestamp: datetime,
    expiry_seconds: int,
    entry_price: float | None = None,
    reason: str = "",
    meta: dict[str, Any] | None = None,
) -> ShadowRecord:
    record_id = uuid.uuid4().hex
    return ShadowRecord(
        id=record_id,
        experiment_id=experiment_id,
        user_id=user_id,
        asset=asset,
        original_direction=original_direction,
        hypothetical_direction=hypothetical_direction,
        entry_timestamp=entry_timestamp,
        expiry_seconds=expiry_seconds,
        entry_price=entry_price,
        data_quality="missing_entry_price" if entry_price is None else "complete",
        reason=reason,
        meta=dict(meta or {}),
    )


def evaluate_shadow_outcome(
    hypothetical_direction: str,
    entry_price: float | None,
    settlement_price: float | None,
) -> tuple[str, str, str]:
    """Evaluate hypothetical trade outcome.
    Returns: (outcome, status, data_quality)
    Never invents a win or loss if data is missing.
    """
    if entry_price is None and settlement_price is None:
        return "incomplete", "incomplete", "missing_entry_and_settlement"
    if entry_price is None:
        return "incomplete", "incomplete", "missing_entry_price"
    if settlement_price is None:
        return "incomplete", "incomplete", "missing_settlement_price"

    direction = hypothetical_direction.upper()
    if settlement_price == entry_price:
        return "draw", "settled", "complete"

    if direction == "CALL":
        outcome = "win" if settlement_price > entry_price else "loss"
    elif direction == "PUT":
        outcome = "win" if settlement_price < entry_price else "loss"
    else:
        return "incomplete", "incomplete", f"invalid_direction_{direction}"

    return outcome, "settled", "complete"
