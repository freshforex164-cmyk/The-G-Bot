"""Pure selection guard: no broker connection or strategy mutation."""
from .router import select_next_asset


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
