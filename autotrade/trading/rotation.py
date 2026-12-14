"""Asset rotation: scan-and-score the best open asset, deterministic fallback."""
import asyncio
import logging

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
        # Use the scanner's exact same catalog matcher, including verified aliases.
        catalog_symbols = {a.symbol for a in match_runtime_assets(rows, payouts).values()}

    eligible = {}
    for row in rows:
        symbol = row.get('symbol')
        if not isinstance(symbol, str) or not 3 <= len(symbol) <= 32:
            continue
        if not symbol.replace('_', '').replace('-', '').replace('#', '').isalnum():
            continue
        if not row.get('is_active', row.get('is_open', False)):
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


async def scan_and_select_best_asset(broker, rows, payouts, old, minimum=80, cooling=frozenset(),
                                     catalog_symbols=None, max_scan=12):
    """Auto-Select Best Asset scan for rotations: payout >= 80%, not cooling, not the old asset,
    scored on recent closed 1-minute candles (trend vs consolidation). If no asset scores well
    or candles are unavailable, fall back to the highest-payout eligible asset (never random,
    never the old one). Returns (symbol, payout, score_or_None) or None."""
    fallback = select_open_asset(rows, payouts, old, minimum, cooling, catalog_symbols)
    if fallback is None:
        return None
    history = getattr(broker, "candle_history", None)
    if not callable(history):
        return fallback[0], fallback[1], None
    try:
        from data.asset_selector import AssetScore, best_asset, score_candles
        from data.candles import Candle, CandleBuilder
        floor = max(80, minimum)
        pool = []
        for row in rows:
            sym = row.get("symbol")
            raw = payouts.get(sym)
            if (not isinstance(sym, str) or sym == old or sym in cooling
                    or not row.get("is_active", row.get("is_open", False))
                    or isinstance(raw, bool) or not isinstance(raw, (int, float)) or not floor <= raw <= 100):
                continue
            if catalog_symbols is not None and sym not in catalog_symbols:
                continue
            pool.append((sym, int(raw)))
        pool.sort(key=lambda x: -x[1])
        slots = asyncio.Semaphore(4)

        async def one(sym, pay):
            try:
                async with slots:
                    data = await asyncio.wait_for(history(sym, 60, 60 * 25), timeout=5)
                if data and isinstance(data[0], Candle):
                    candles = list(data)
                else:
                    b = CandleBuilder(period_seconds=60, max_candles=30)
                    b.seed(data or [])
                    candles = list(b.closed)
                t, r, pp, total = score_candles(candles, pay)
                return AssetScore(sym, display_asset_name(sym), pay, t, r, pp, total)
            except asyncio.CancelledError:
                raise
            except Exception:
                return None

        scores = [s for s in await asyncio.gather(*(one(s, p) for s, p in pool[:max_scan])) if s]
        pick = best_asset(scores)
        if pick is not None:
            return pick.asset_id, pick.payout, pick.total
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("rotation scan failed (%s); using payout fallback", type(exc).__name__)
    return fallback[0], fallback[1], None
