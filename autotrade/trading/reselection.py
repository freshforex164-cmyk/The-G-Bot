"""Strict readiness and ranking for the existing Auto-Select scoring mechanism.

Uses the existing broker connection/history and strategy functions, not a scanner.
"""
import asyncio
from dataclasses import dataclass, field
from math import isfinite
from data.asset_selector import AssetScore, best_asset, score_candles
from data.candles import Candle, CandleBuilder
from strategy.price_action import average_true_range, classify_regime
from strategy.settings import STRATEGY_SETTINGS

SCORE_HYSTERESIS = 8
SWITCH_COOLDOWN_SECONDS = 180


@dataclass(frozen=True)
class Readiness:
    ready: bool
    reason: str
    candles: tuple[Candle, ...] = ()


def ready_history(raw, now: float) -> Readiness:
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


async def evaluate_assets(broker, rows, payouts, current, minimum, now, cooling=frozenset()):
    """Include current; no random or payout-only fallback; bounded history concurrency."""
    from market_assets import match_runtime_assets
    catalog = {a.symbol for a in match_runtime_assets(rows, payouts).values()}
    pool = sorted({r.get("symbol") for r in rows if r.get("is_active", r.get("is_open", False))
                   and r.get("symbol") in catalog})
    slots = asyncio.Semaphore(4)
    histories, ranking, scores = {}, [], []
    reader = getattr(broker, "candle_history", None)
    if not callable(reader):
        return Evaluation(None, None, "history_unavailable")

    async def one(symbol):
        payout = payouts.get(symbol)
        if symbol != current and symbol in cooling:
            return symbol, None, "asset_cooldown", None
        if isinstance(payout, bool) or not isinstance(payout, (int, float)) or not max(80, minimum) <= payout <= 100:
            return symbol, None, "payout_ineligible", None
        try:
            async with slots:
                raw = await asyncio.wait_for(reader(symbol, 60, 60 * 45), timeout=5)
            readiness = ready_history(raw, now)
            if not readiness.ready:
                return symbol, None, readiness.reason, None
            t, r, p, total = score_candles(readiness.candles, payout)
            score = AssetScore(symbol, symbol, int(payout), t, r, p, total)
            return symbol, score, "ready", readiness.candles
        except asyncio.CancelledError:
            raise
        except Exception:
            return symbol, None, "history_feed_error", None

    for symbol, score, reason, candles in await asyncio.gather(*(one(sym) for sym in pool)):
        ranking.append({"asset": symbol, "score": score.total if score else None,
                        "payout": payouts.get(symbol), "ready": score is not None, "reason": reason})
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
