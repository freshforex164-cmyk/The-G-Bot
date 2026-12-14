"""Payout-aware routing between assets that each have their own verified price-action setup.

The router never moves a setup to another chart: every candidate is a Decision produced from that asset's
own closed 1-minute candles (a GBot signal for its asset, or the engine's pattern on that symbol). It only
decides which of those candidates to place first and drops the ones whose live payout is below the user's
minimum. Order: highest payout first; on equal payout the stable high-yield assets (Brent Oil OTC, then
Gold OTC) come first; then arrival order."""
from __future__ import annotations

from dataclasses import dataclass, field
from market_assets import CATALOG

from .models import Decision

# Pocket Option symbols: Brent Oil OTC, Gold OTC.
PRIORITY_ASSETS: tuple[str, ...] = ("UKBrent_otc", "XAUUSD_otc")
ROTATION_CANDIDATES: tuple[str, ...] = tuple(a.symbol for a in CATALOG if a.symbol)
ASSET_DISPLAY_NAMES: dict[str, str] = {a.symbol: a.name for a in CATALOG if a.symbol}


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
        elif p < max(80, min_payout):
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
    catalog_symbols: set | frozenset | None = None,
) -> tuple[str, int] | None:
    """Pick the highest-paying open asset (>= min_payout), excluding ``exclude``.

    Tie-breaker: PRIORITY_ASSETS (Brent Oil OTC, Gold OTC) first, then symbol order.
    """
    if catalog_symbols is None:
        catalog_symbols = frozenset(ROTATION_CANDIDATES)
    floor = max(80, int(min_payout))
    candidates: list[tuple[int, int, str, int]] = []
    for sym, raw in payouts.items():
        if not sym or sym == exclude or raw is None:
            continue
        if sym not in catalog_symbols:
            continue
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not floor <= raw <= 100:
            continue
        p = int(raw)
        candidates.append((-p, priority(sym), sym, p))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[:3])
    _, _, best_sym, best_payout = candidates[0]
    return best_sym, best_payout
