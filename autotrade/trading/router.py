"""Payout-aware routing between assets that each have their own verified price-action setup.

The router never moves a setup to another chart: every candidate is a Decision produced from that asset's
own closed 1-minute candles (a GBot signal for its asset, or the engine's pattern on that symbol). It only
decides which of those candidates to place first and drops the ones whose live payout is below the user's
minimum. Order: highest payout first; on equal payout the stable high-yield assets (Brent Oil OTC, then
Gold OTC) come first; then arrival order."""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import Decision

# Pocket Option symbols: Brent Oil OTC, Gold OTC.
PRIORITY_ASSETS: tuple[str, ...] = ("UKBrent_otc", "XAUUSD_otc")
ROTATION_CANDIDATES: tuple[str, ...] = (
    "UKBrent_otc",
    "XAUUSD_otc",
    "EURUSD_otc",
    "GBPUSD_otc",
    "USDJPY_otc",
    "AUDCAD_otc",
    "EURJPY_otc",
    "AUDUSD_otc",
    "USDCAD_otc",
    "USDCHF_otc",
    "EURGBP_otc",
    "NZDUSD_otc",
)
ASSET_DISPLAY_NAMES: dict[str, str] = {
    "UKBrent_otc": "Brent Oil OTC",
    "XAUUSD_otc": "Gold OTC",
    "EURUSD_otc": "EUR/USD OTC",
    "GBPUSD_otc": "GBP/USD OTC",
    "USDJPY_otc": "USD/JPY OTC",
    "AUDCAD_otc": "AUD/CAD OTC",
    "EURJPY_otc": "EUR/JPY OTC",
    "AUDUSD_otc": "AUD/USD OTC",
    "USDCAD_otc": "USD/CAD OTC",
    "USDCHF_otc": "USD/CHF OTC",
    "EURGBP_otc": "EUR/GBP OTC",
    "NZDUSD_otc": "NZD/USD OTC",
}


@dataclass(frozen=True)
class RouteResult:
    ranked: list[tuple[Decision, int]] = field(default_factory=list)          # eligible, best first
    rejected: list[tuple[Decision, str, int | None]] = field(default_factory=list)  # (decision, reason, payout)

    @property
    def best(self) -> tuple[Decision, int] | None:
        return self.ranked[0] if self.ranked else None


def has_verified_setup(d: Decision) -> bool:
    """A decision counts only when it carries a setup computed on its own asset."""
    if d.direction not in ("CALL", "PUT") or not d.asset or not str(d.reason or "").strip():
        return False
    origin = d.meta.get("setup_asset") if isinstance(d.meta, dict) else None
    return origin is None or origin == d.asset


def priority(asset: str) -> int:
    try:
        return PRIORITY_ASSETS.index(asset)
    except ValueError:
        return len(PRIORITY_ASSETS)


def route(decisions: list[Decision], payouts: dict[str, int | None], min_payout: int) -> RouteResult:
    eligible: list[tuple[int, int, int, Decision]] = []
    rejected: list[tuple[Decision, str, int | None]] = []
    seen: set[str] = set()
    for i, d in enumerate(decisions):
        if d.asset in seen:                       # one order per asset per evaluation
            rejected.append((d, "duplicate_asset", payouts.get(d.asset)))
            continue
        seen.add(d.asset)
        if not has_verified_setup(d):
            rejected.append((d, "no_verified_setup", payouts.get(d.asset)))
            continue
        p = payouts.get(d.asset)
        if p is None:
            rejected.append((d, "payout_unavailable", None))
        elif p < min_payout:
            rejected.append((d, "payout_below_minimum", p))
        else:
            eligible.append((-int(p), priority(d.asset), i, d))
    eligible.sort(key=lambda e: e[:3])
    return RouteResult([(d, -neg) for neg, _, _, d in eligible], rejected)


def display_asset_name(symbol: str) -> str:
    return ASSET_DISPLAY_NAMES.get(symbol, symbol)


def select_next_asset(
    payouts: dict[str, int | float | None],
    *,
    exclude: str,
    min_payout: int = 80,
) -> tuple[str, int] | None:
    """Pick the highest-paying open asset (>= min_payout), excluding ``exclude``.

    Tie-breaker: PRIORITY_ASSETS (Brent Oil OTC, Gold OTC) first, then symbol order.
    """
    floor = max(80, int(min_payout))
    candidates: list[tuple[int, int, str, int]] = []
    for sym, raw in payouts.items():
        if not sym or sym == exclude or raw is None:
            continue
        try:
            p = int(raw)
        except (TypeError, ValueError):
            continue
        if p < floor:
            continue
        candidates.append((-p, priority(sym), sym, p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:3])
    _, _, best_sym, best_payout = candidates[0]
    return best_sym, best_payout
