"""One service-scoped poll synchronizes charts across the two VPS processes."""
import asyncio
import logging

log = logging.getLogger('gbot.rotation')


async def sync_rotations(client, scanner, subscribers) -> int:
    changes = await client.rotations()
    if not changes:
        return 0
    matches = await scanner.refresh_asset_matches()
    for uid, change in changes.items():
        try:
            subscriber = subscribers.subscribers.get(uid)
            if subscriber is None or not subscriber.subscribed:
                continue
            old, new = change.get('old_asset'), change.get('asset')
            selected = subscriber.selected_asset
            if selected == new:
                # Repeated polls/failed acknowledgements are idempotent, but stale prices never confirm a switch.
                if scanner.price_for_symbol(new) is not None:
                    await client.acknowledge_rotation(uid, new)
                continue
            if selected != old:
                # A later manual chart choice wins over this automatic request.
                await client.update_settings(uid, {'symbol_otc': selected})
                continue
            candidate = next((a for a in matches.values() if a.symbol == new and a.is_open), None)
            if candidate is not None:
                result = await scanner.rotate_asset(uid, old, candidate.catalog_id)
                if result is not None and result.symbol == new:
                    await client.acknowledge_rotation(uid, new)
        except Exception as exc:
            log.warning('Chart synchronization deferred for subscriber %s (%s: %s)', uid, type(exc).__name__, exc)
    return len(changes)


async def run_rotation_sync(client, scanner, subscribers, stop_event) -> None:
    backoff = 10.0
    startup_grace = 30.0
    started_at = asyncio.get_running_loop().time()
    while not stop_event.is_set():
        if client is not None:
            try:
                processed = await asyncio.wait_for(sync_rotations(client, scanner, subscribers), timeout=30)
                # When idle (no rotations pending), poll at a relaxed interval (10s) to reduce VPS load.
                # When a rotation was processed, poll quickly (2s) to verify subsequent state.
                backoff = 2.0 if processed else 10.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                elapsed = asyncio.get_running_loop().time() - started_at
                is_unreachable = getattr(exc, "code", None) == "unreachable" or "unreachable" in str(exc).lower()
                if elapsed < startup_grace and is_unreachable:
                    log.info('Auto-trade API starting up; chart synchronization deferred (%s)', exc)
                else:
                    log.warning('Chart synchronization deferred (%s: %s)', type(exc).__name__, exc)
                backoff = min(30.0, backoff * 2.0)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=backoff)
        except TimeoutError:
            pass
