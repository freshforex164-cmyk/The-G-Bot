"""Asset rotation: scan-and-score the best open asset using Strategy Compatibility Scoring."""
from __future__ import annotations

import asyncio
import logging
from typing import Sequence

from data.asset_selector import AssetScore, best_asset, score_candles
from data.candles import Candle, CandleBuilder

from .preparation import CandidateMarketBuffer
from .router import display_asset_name, select_next_asset

log = logging.getLogger("autotrade.rotation")


def select_open_asset(
    rows: list[dict],
    payouts: dict,
    old: str,
    minimum: int,
    cooling: frozenset | set = frozenset(),
    catalog_symbols: set | frozenset | None = None,
) -> tuple[str, int] | None:
    if catalog_symbols is None:
        from market_assets import match_runtime_assets
        catalog_symbols = {a.symbol for a in match_runtime_assets(rows, payouts).values()}

    eligible = {}
    for row in rows:
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or not 3 <= len(symbol) <= 32:
            continue
        if not symbol.replace("_", "").replace("-", "").replace("#", "").isalnum():
            continue
        if not row.get("is_active", row.get("is_open", False)):
            continue
        if symbol in cooling:
            continue
        if catalog_symbols is not None and symbol not in catalog_symbols:
            continue
        raw = payouts.get(symbol)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not max(80, minimum) <= raw <= 100:
            continue
        eligible[symbol] = raw
    return select_next_asset(eligible, exclude=old, min_payout=minimum, catalog_symbols=catalog_symbols)


async def scan_and_select_best_asset(
    broker,
    rows: list[dict],
    payouts: dict,
    old: str,
    minimum: int = 80,
    cooling: frozenset | set = frozenset(),
    catalog_symbols: set | frozenset | None = None,
    max_scan: int = 12,
    buffer: CandidateMarketBuffer | None = None,
    allow_payout_fallback: bool = True,
    allow_current: bool = False,
) -> tuple[str, int, int | None] | None:
    """Auto-Select Best Asset scan for rotations using Strategy Compatibility Scoring:
    payout >= 80%, not cooling, not the old asset, scored on recent closed 1-minute candles.
    Returns (symbol, payout, score_or_None) or None."""
    fallback = select_open_asset(rows, payouts, old, minimum, cooling, catalog_symbols)
    if fallback is None and not allow_current:
        return None
    history = getattr(broker, "candle_history", None)
    if not callable(history) and buffer is None:
        return (fallback[0], fallback[1], None) if (fallback and allow_payout_fallback) else None

    try:
        floor = max(80, minimum)
        pool = []
        for row in rows:
            sym = row.get("symbol")
            raw = payouts.get(sym)
            if (not isinstance(sym, str)
                    or (not allow_current and sym == old)
                    or (sym in cooling and (not allow_current or sym != old))
                    or not row.get("is_active", row.get("is_open", False))
                    or isinstance(raw, bool) or not isinstance(raw, (int, float)) or not floor <= raw <= 100):
                continue
            if catalog_symbols is not None and sym not in catalog_symbols:
                continue
            pool.append((sym, int(raw)))
        pool.sort(key=lambda x: -x[1])
        slots = asyncio.Semaphore(4)

        async def one(sym: str, pay: int):
            try:
                if buffer is not None:
                    cached = buffer.get(sym, 0.0, max_age=float("inf"))
                    if cached:
                        t, r, pp, total = score_candles(cached, pay)
                        return AssetScore(sym, display_asset_name(sym), pay, t, r, pp, total)

                if not callable(history):
                    return None

                async with slots:
                    data = await asyncio.wait_for(history(sym, 60, 60 * 25), timeout=5)
                if data and isinstance(data[0], Candle):
                    candles = list(data)
                else:
                    b = CandleBuilder(period_seconds=60, max_candles=30)
                    b.seed(data or [])
                    candles = list(b.closed)
                if buffer is not None and candles:
                    buffer.store(sym, candles, 0.0)
                t, r, pp, total = score_candles(candles, pay)
                return AssetScore(sym, display_asset_name(sym), pay, t, r, pp, total)
            except asyncio.CancelledError:
                raise
            except Exception:
                return None

        scores = [s for s in await asyncio.gather(*(one(s, p) for s, p in pool[:max_scan])) if s]
        if not scores:
            return (fallback[0], fallback[1], None) if (fallback and allow_payout_fallback) else None

        if allow_current:
            from .reselection import SCORE_HYSTERESIS
            current_score = next((s for s in scores if s.asset_id == old and s.payout >= floor and s.total >= 45), None)
            if current_score:
                pick = best_asset(scores)
                if pick is None or pick.asset_id == old or (pick.total - current_score.total < SCORE_HYSTERESIS):
                    return (old, current_score.payout, current_score.total)
                return (pick.asset_id, pick.payout, pick.total)

        pick = best_asset(scores)
        if pick is not None:
            return pick.asset_id, pick.payout, pick.total
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("rotation scan failed (%s)", type(exc).__name__)

    return (fallback[0], fallback[1], None) if (fallback and allow_payout_fallback) else None
