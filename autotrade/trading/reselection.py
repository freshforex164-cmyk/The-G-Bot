"""Strict readiness and Strategy Compatibility Scoring (SCS) ranking for dynamic asset selection.

Uses the unified Strategy Compatibility Scoring model, evaluating trend structure, pullback quality,
continuation quality, candle quality, market rhythm, and volatility extension."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from math import isfinite
from typing import Sequence

from data.asset_selector import (
    AssetScore,
    best_asset,
    evaluate_strategy_compatibility,
    score_candles,
)
from data.candles import Candle, CandleBuilder
from strategy.price_action import average_true_range, classify_regime
from strategy.settings import STRATEGY_SETTINGS

from .preparation import CandidateMarketBuffer

SCORE_HYSTERESIS = 8
SWITCH_COOLDOWN_SECONDS = 180


@dataclass(frozen=True)
class Readiness:
    ready: bool
    reason: str
    candles: tuple[Candle, ...] = ()


def ready_history(raw: Sequence[Candle] | Sequence[dict] | None, now: float) -> Readiness:
    try:
        if raw and isinstance(raw[0], Candle):
            candles = tuple(c for c in raw if c.time + 60 <= now)
        else:
            b = CandleBuilder(max_candles=60, clock=lambda: now)
            b.seed(raw or [])
            candles = tuple(b.closed)
        s = STRATEGY_SETTINGS
        if len(candles) < max(s.min_regime_candles, s.atr_period + 1):
            return Readiness(False, "insufficient_history")
        if any(not all(isfinite(float(v)) for v in (c.open, c.high, c.low, c.close))
               or c.high < max(c.open, c.close, c.low) or c.low > min(c.open, c.close)
               for c in candles):
            return Readiness(False, "invalid_ohlc")
        if any(b.time - a.time != 60 for a, b in zip(candles, candles[1:])):
            return Readiness(False, "gapped_history")
        if now - (candles[-1].time + 60) >= 60:
            return Readiness(False, "stale_history")
        atr = average_true_range(candles[-s.regime_lookback:], s.atr_period)
        regime = classify_regime(candles)
        if atr is None or not isfinite(atr) or atr <= 0:
            return Readiness(False, "invalid_atr")
        if regime.name not in ("UPTREND", "DOWNTREND"):
            return Readiness(False, "non_trading_regime")
        if not regime.swing_highs or not regime.swing_lows:
            return Readiness(False, "missing_confirmed_swings")
        return Readiness(True, "ready", candles)
    except (ValueError, TypeError, OverflowError, KeyError):
        return Readiness(False, "malformed_history")


@dataclass
class Evaluation:
    chosen: str | None
    payout: int | None
    reason: str
    ranking: list[dict] = field(default_factory=list)
    histories: dict[str, tuple[Candle, ...]] = field(default_factory=dict)


async def evaluate_assets(
    broker,
    rows: list[dict],
    payouts: dict,
    current: str,
    minimum: int,
    now: float,
    cooling: frozenset | set = frozenset(),
    buffer: CandidateMarketBuffer | None = None,
) -> Evaluation:
    """Evaluate candidate open assets using Strategy Compatibility Scoring (SCS).
    Includes current; respects hysteresis and cooldown; no random or unvalidated fallback."""
    from market_assets import match_runtime_assets
    catalog = {a.symbol for a in match_runtime_assets(rows, payouts).values()}
    pool = sorted({r.get("symbol") for r in rows if r.get("is_active", r.get("is_open", False))
                   and r.get("symbol") in catalog})
    slots = asyncio.Semaphore(4)
    histories, ranking, scores = {}, [], []
    reader = getattr(broker, "candle_history", None)
    if not callable(reader) and buffer is None:
        return Evaluation(None, None, "history_unavailable")

    async def one(symbol: str):
        payout = payouts.get(symbol)
        if symbol != current and symbol in cooling:
            return symbol, None, "asset_cooldown", None
        if isinstance(payout, bool) or not isinstance(payout, (int, float)) or not max(80, minimum) <= payout <= 100:
            return symbol, None, "payout_ineligible", None

        # Check prepared market buffer first to eliminate redundant network fetches
        cached = buffer.get(symbol, now) if buffer is not None else None
        if cached:
            readiness = ready_history(cached, now)
            if readiness.ready:
                scs = evaluate_strategy_compatibility(readiness.candles, payout)
                t, r, p, total = score_candles(readiness.candles, payout)
                score = AssetScore(symbol, symbol, int(payout), t, r, p, total, details=scs.breakdown)
                return symbol, score, scs.reason, readiness.candles

        if not callable(reader):
            return symbol, None, "history_unavailable", None

        try:
            async with slots:
                raw = await asyncio.wait_for(reader(symbol, 60, 60 * 45), timeout=5)
            readiness = ready_history(raw, now)
            if not readiness.ready:
                return symbol, None, readiness.reason, None
            if buffer is not None:
                buffer.store(symbol, readiness.candles, now)
            scs = evaluate_strategy_compatibility(readiness.candles, payout)
            t, r, p, total = score_candles(readiness.candles, payout)
            score = AssetScore(symbol, symbol, int(payout), t, r, p, total, details=scs.breakdown)
            return symbol, score, scs.reason, readiness.candles
        except asyncio.CancelledError:
            raise
        except Exception:
            return symbol, None, "history_feed_error", None

    results = await asyncio.gather(*(one(sym) for sym in pool))
    for symbol, score, reason, candles in results:
        ranking.append({
            "asset": symbol,
            "score": score.total if score else None,
            "payout": payouts.get(symbol),
            "ready": score is not None,
            "reason": reason,
            "breakdown": score.details if score else {},
        })
        if score:
            scores.append(score)
            histories[symbol] = candles

    ranking.sort(key=lambda r: (r["score"] if r["score"] is not None else -1, r["payout"] or 0, r["asset"]), reverse=True)
    pick = best_asset(scores)
    if pick is None:
        return Evaluation(None, None, "no_ready_eligible_asset", ranking, histories)

    current_score = next((s for s in scores if s.asset_id == current and s.total >= 45), None)
    if current_score and (pick.asset_id == current or pick.total - current_score.total < SCORE_HYSTERESIS):
        return Evaluation(current, current_score.payout, "current_best_or_hysteresis", ranking, histories)
    return Evaluation(pick.asset_id, pick.payout, "better_ready_candidate", ranking, histories)
