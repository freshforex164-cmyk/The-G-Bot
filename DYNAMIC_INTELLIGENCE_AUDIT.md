# Dynamic intelligence architecture audit

Checkpoint: main = 92d8ee8a1754fcafb70b5764dca484c1b9da8a49; no subsequent commits at audit time.

## Existing flow and owners
- Scanner process: scanner_core.SignalScanner owns selected subscriptions, CandleBuilder caches and independent PriceActionStrategy states, pre-close/closed deduplication. Telegram mirrors Signals through SignalIn to UserWorker.
- Engine mode: PriceActionExecution/MultiAssetStrategy owns independent candles per symbol. Market feed uses one shared connection with reference-counted subscriptions. Switching currently discards local strategy history.
- Auto-selection: scanner.auto_select_best and rotation.scan_and_select_best_asset reuse data.asset_selector (trend 40, rhythm 40, payout 20; minimum total 45). Rotation excludes current and has a payout-only fallback. No verified warm cache for all eligible assets; scanner streams selected assets, not the whole catalog.
- Worker owns execution lock, balance cache, pending signals, stake tracker, settlement tasks and rotation. RiskManager owns account mismatch, limits, concurrency, tick freshness and payout approval. Broker adapter owns existing connection/order/result transport; do not modify it.
- Actual trade and experiment statistics use autotrade_trades metadata; shadow records and P&L are separate. Existing audit log supports sensitive-data-safe decisions without new tables.

## Configuration precedence
- Service kill switch and verified account identity are mandatory vetoes.
- TradingSettings database is authoritative for user asset, account, strategy, risk and ordinary stake settings. Manager serializes user changes; worker caches the admitted settings.
- Running Demo-only experiment owns direction transformation, expiry, trading type and experiment stake/limits. Ordinary risk limits still apply. Paused/stopped experiment removes overrides. Shadow is an opposite hypothetical sidecar, NOT a replacement actual execution mode; never adds orders.
- No Smart Mode setting, implementation or owner exists in Python HEAD. Do not invent one or claim compatibility with a nonexistent mode. Normal/reverse currently exist only within experiments; ordinary Live execution is normal.
- Freeze settings and experiment identity throughout unresolved Martingale sequences. Reject conflicting user/lab changes before persistence; operator stop remains available. Do not silently substitute user settings for experiment stake mode.

## Conflicts identified
- apply_settings resets ladder while settlement can still own it; experiment transitions bypass worker state and can change direction during recovery.
- _track drops tracker then resets ladder when a recovery was blocked, allowing unrelated signals to steal the sequence. Unknown settlement is wrongly treated as completion.
- Recovery metadata overwrites original direction with executed reverse direction on later steps.
- Experiment Martingale progression uses ordinary stake mode/base rather than experiment type/stake in multiple places.
- Rotation runs under execution lock but asynchronous settlement does not; a post-trade evaluation must claim the same lock and validate settings again after awaits.
- Current selection requires only 8 candles for scoring whereas price-action regime requires 30. Existing 25-minute history cannot prove readiness.
- No setup snapshot is carried by SignalIn. Preserve original setup context through both signal paths; legacy signals lacking it must block recovery, not guess levels.
- Existing Fixed loss rotation threshold is THREE (not historical two); keep it unchanged.

## Integration points
1. Add a shared, broker-safe readiness/ranking helper in existing rotation module, using existing score_candles/best_asset, closed candles only and 30+ history, no payout fallback for post-trade evaluation.
2. Add MRVC beside price-action using its exact classifier. Only a confirmed opposite regime invalidates the original setup regime; consolidation is uncertain. Original swing context is diagnostic, not permission to invent new close/ATR thresholds for pullbacks.
3. Capture context at PriceActionStrategy._fire, propagate through Signal/SignalIn and engine Decisions, preserve across every recovery.
4. Worker settlement finalizes broker outcome first, protects unresolved sequence identity, validates recovery outside critical placement, then rechecks all ordinary vetoes inside lock. Paused recoveries retry safely; no automatic opposite order.
5. Worker reevaluates after verified Fixed settlements or completed/aborted Martingale sequence, outside submission path. Atomic switch revalidates readiness and payout, clears queued signals, records activation time and requires a later independently generated signal.
6. Reuse trade meta and audit diagnostics; no vault/schema changes. Strategy Laboratory retains Demo guard and shadow separation.

## Preservation / limitations
Keep signal timing, strategy rules, broker transport, pairing/vault, existing defaults, three-loss/inactivity/payout rotations, menu hierarchy and all risk controls. No live VPS deployment or Real tests. Pre-close signals can carry context but MRVC evidence must be confirmed closed candles. No all-market warm subscriptions exist; reuse same-connection history and seed engine history on activation rather than introducing a second scanner/socket. Strict new readiness may legitimately leave trading idle.
