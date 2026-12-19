## Strategy Laboratory & Experimental Trading Framework
- [x] Part A: Normal, Reverse, and Shadow execution modes with direction preservation and Martingale sequence consistency.
- [x] Part B: Configurable verified trade expiry durations (5, 15, 30, 60, 120, 180, 300s) independent of 1m candle analysis.
- [x] Part C: Administrator-only Experiment Manager with immutable config snapshot/hash and atomic Demo-only safety guards.
- [x] Part D: Async hypothetical Shadow tracking with complete isolation from actual P&L and balances.
- [x] Part E: Advanced statistics reporting with multi-dimensional breakdowns and baseline timestamp reset.
- [x] Part F: Unified asset rotation consistency with Martingale recovery sequence protection.
- [x] Part G: Zero-latency in-memory execution path caching and concurrency locks preserved.
- [x] Part H: Administrator Telegram commands (/at_lab) and interactive inline menu UX.
- [x] Part I: Comprehensive automated test suite (test_strategy_lab.py) covering all 28 areas.
- [ ] Live VPS/Telegram/broker validation: NOT RUN (requires operator deployment and broker access).

# Requested stages
- [x] Stage 1: Trend filter corrected; 493 tests passed, four database tests skipped; published main 20c313b.
- [x] Stage 2: Bundled robot welcome image; multipart upload, start/main menu restoration, and text fallback verified; 495 tests passed, four database tests skipped.
- Live Oracle VPS, Telegram, and broker verification: NOT RUN (no live service access).

## UI-only maintenance
- [x] Stage 1: Read-only historical pattern recommendations; 51 targeted tests passed; delivered in this stage commit.
- [x] Stage 2: Menus move to the newest message when signals or typed commands push them up; 531 tests passed, four database tests skipped.
- [ ] Live VPS validation (requires operator deployment and Telegram/broker access).
Strategy/filter changes are outside this UI-only request.

## Inactivity loop & pairing hardening
- [x] Reset worker inactivity timer on asset rotation, deferral, and trade execution; require true 5-minute window between switches.
- [x] Verify candidate payout and feed responsiveness before locking rotation; cooldown unresponsive assets.
- [x] Ephemeral tunnel reachability check with fallback to pairing diagnostics and /at_session guidance.
- [x] Sync selected asset with autotrade settings when actively trading.
- [ ] Live VPS/Telegram/broker validation: NOT RUN.

## Browser extension pairing
- [x] Add Manifest V3 token capture, automatic pairing handoff, ZIP download, manual fallback, and tunnel sync helper.
- [x] Verify repository tests and JavaScript/shell syntax.
- [ ] Live Kiwi/Chrome, VPS tunnel, and broker validation (requires operator deployment and browser account access).

## Browser extension MAIN-world hook, broker mirrors & session handoff
- [x] Declarative MAIN-world WebSocket hook in Manifest V3 (`world: "MAIN"`, `document_start`) with isolated fallback.
- [x] Support Pocket Option mirror domains: `pocketoption.com`, `po.trade`, `po.market`, `po.cash`.
- [x] Strict JSON parsing for Engine.IO auth frames, discriminating Demo and Real accounts with duplicate suppression.
- [x] Temporary pairing token preservation across page reloads in `pair_page.html` using scoped sessionStorage.
- [x] `/api/pair` now interprets the existing manager balance/error result instead of assuming connection success.
- [ ] Live broker account identity and connection verification: NOT RUN.
- [x] Dynamic custom domain injection in `/extension.zip` generation.
- [x] Automated suites: root 284 passed; autotrade 316 run, 312 passed and 4 skipped; targeted 14 passed (included in root).
- [ ] Security acceptance: restrict backend origins and trust only browser-provided sender URLs; stop retaining raw frames in extension storage; serialize and hash duplicate submissions.
- [ ] Pairing acceptance: clear extension tokens on success/expiry, remove false verified copy, and verify MAIN/isolated communication in installed browsers.
- [ ] Add behavioral security, token-reload and genuine connection-status regression tests; existing tests do not prove these acceptance criteria.
- [ ] Live Kiwi Browser, Oracle VPS, and Pocket Option broker verification: NOT RUN.


## Pipeline latency & deduplication corrections (Reference Checkpoint 239d0c6)
- [x] Separate pre-close and completed-candle deduplication states in scanner_core.py and PriceActionStrategy.
- [x] Ensure pre-close signals do not suppress completed-candle evaluation or Auto-Trade execution.
- [x] In-memory asynchronous balance cache in UserWorker with configurable max age (30s) and background refresh.
- [x] Remove synchronous balance reads and DB writes from the critical order-placement path.
- [x] Monotonic execution timing instrumentation (receipt, decision, risk, order submission, broker ack).
- [x] Automated suites: root 284 passed; autotrade 300 passed, 4 postgres skipped; new test suite test_balance_cache_and_dedup.py 9 passed.
- [ ] Live Oracle VPS, Telegram, and broker verification: NOT RUN.

## Dynamic intelligence request (work scoped to /tmp/gb only)
- [x] Verify HEAD and report architecture/ownership/risks before code edits.
- [x] Implement settlement-triggered readiness-aware reselection through existing scorer.
- [x] Implement original-thesis MRVC and protected unresolved recovery lifecycle.
- [x] Coordinate user/laboratory configuration changes and diagnostics.
- [x] Run full pytest and commit tested changes to GitHub main using REST; no VPS deployment.

## System-wide restoration (current request)
- [ ] Phase 0: dependency audit and delivery report.
- [ ] Phase 1: private pairing link, selectable/copy fallback, callback/status verification; offline regression tests and incremental push.
- [ ] Phases 2–4: converge manual, settlement and inactivity selection; synchronized state, freshness, concurrency tests.
- [ ] Phases 5–7: central persistent ledger audit; verified Stars and activation-based referrals, configurable terms.
- [ ] Phases 8–9: full offline suites and safe integration coverage.
- [ ] Live Telegram/browser/broker/PostgreSQL verification requires external integration access; never live funds.

## PostgreSQL syntax repair (Reference: SyntaxError multiple assignments to column "updated_at")
- [x] Fix duplicate "updated_at" column assignment in autotrade/storage/postgres.py update_martingale_sequence.
- [x] Preserve automatic updated_at=now() when updated_at is omitted while supporting explicit caller-provided timestamps.
- [x] Deduplicate column generation in update_trade and update_shadow_trade.
- [x] Align autotrade/storage/repo.py InMemoryRepository update_martingale_sequence with timestamp behavior.
- [x] Added regression tests in autotrade/tests/test_martingale_postgres_update.py covering all caller parameter combinations.
- [x] Full test suites verified: 602 passed in tests/, 66 passed in autotrade/tests/ with zero failures.

## Stage 3 — Shared Trade Suitability Engine (TSE) and Martingale Suitability Assessment (MSA)
- [ ] Audit existing price action, setup classification, regime, TSE, MSA, and MRVC modules.
- [ ] Refine Trade Suitability Engine (TSE) across six structural dimensions with tri-state decisions.
- [ ] Refine Martingale Suitability Assessment (MSA) for recovery decisions across five structural dimensions.
- [ ] Multi-pathway coordination across Signal Mode, Fixed Stake Auto-Trade, and Martingale Auto-Trade.
- [ ] Comprehensive unit and integration test coverage.

## Broker Connectivity, Authentication and Market Data Recovery
- [x] Session authentication & handshake repair: non-blocking server confirmation polling and uid payload normalization.
- [x] Correct exception classification: distinguish authentication errors from network/timeout errors.
- [x] Direct single-symbol payout retrieval with robust catalog fallback.
- [x] Structured connection-health reporting distinguishing all 10 required states (SESSION_MISSING through FEED_HEALTHY).
- [x] Improved asset selection diagnostics: distinguish broker/feed/payout errors from genuine strategy incompatibility.
- [x] Vault session preservation: transient network errors during pairing do not mark tokens expired.
- [x] Comprehensive test suite covering all 20 required verification scenarios (tests/test_broker_connectivity_and_health.py).
- [ ] Live VPS/Telegram/broker validation: NOT RUN (requires operator deployment).
## Stage 5 — Definitive Pocket Option Connection and Feed Recovery
- [x] Correct exception classification in broker/pocket_option.py: explicit authentication errors separated from connection, network, and feed/subscription failures.
- [x] Reliable connection lifecycle: bounded session confirmation deadline, responsive check after asset loading, and leak-free client shutdown.
- [x] Exception-name misspelling repair with backward-compatibility aliases (PocketOptionAuthenticationErro, PocketOptionConnectionErro).
- [x] Concurrency protection: prevent duplicate connection tasks and overlapping reconnect attempts via asyncio.Lock.
- [x] Session selection integrity: strict Demo and Real session isolation without silent cross-fallback.
- [x] Vault companion protection: derived with_kind() sessions verified independently before activation; existing stored credentials preserved without overwrite.
- [x] Truthful readiness & health reporting: distinct API availability (ok=true) from live market data streaming (market_data_ready=true, FEED_HEALTHY).
- [x] Comprehensive 17-scenario regression test suite in tests/test_stage5_connection_recovery.py.
- [ ] Live Oracle VPS, Telegram, and Pocket Option broker verification: NOT RUN (requires operator deployment).

## Stage 5 — Critical Incident Recovery: Telegram Crash Loop & Feed Decoupling
- [x] Identify Telegram service exit status 1 root cause: background scanner and rotation tasks bundled into FIRST_COMPLETED service_tasks, unprotected load_ssid() startup failure, and port 5000 reuse contention.
- [x] Outermost exception logging: main() logs full Python tracebacks via logger.exception() rather than swallowing details into type names.
- [x] Background feed decoupling: Telegram polling service decoupled from background scanner and rotation tasks; scanner outages never terminate Telegram polling.
- [x] Resilient Telegram startup: bot starts and handles user commands even when PO_SSID is missing, invalid, or broker is unreachable.
- [x] Non-blocking Telegram menus: category and asset navigation check broker connection and use cached catalog matches when offline, eliminating 20s-60s command freezes.
- [x] Telegram poller hardening: poll_once catches update handler exceptions, logs traceback, and advances offset; transient HTTP 409 conflicts retry with backoff.
- [x] Excessive API polling reduction: rotation sync relaxes from 2s tight loop to 10s when idle; AutotradeClient deduplicates rapid rotation queries.
- [x] Address contention repair: AdminHttpServer binds with reuse_address=True and retries port binding without crashing the bot.
- [x] Sensitive credential sanitization: sanitize_log_message strips auth frames, session tokens, and cookies from logs and exception messages; preserves __cause__.
- [x] Regression verification: 13 new regression tests in tests/test_stage5_incident_recovery.py (1095 tests passed, 0 failures).
- [ ] Live Oracle VPS deployment and verification: NOT RUN (requires operator deployment).

### Martingale Persistent Settlement Reconciliation Checklist
- [x] Lifecycle gap fix: Periodic reconciliation for unresolved settlements (`SETTLEMENT_UNKNOWN`) integrated into `_session()` worker loop.
- [x] Bounded backoff: Reconciles with 5s-60s backoff without spamming broker requests.
- [x] Idempotent settlement: `_apply_reconciled_settlement` prevents double-advancement under concurrent or repeated checks.
- [x] Confirmed outcome processing: Confirmed win completes sequence; confirmed loss triggers existing MRVC/MSA recovery; draw preserves step.
- [x] Protective invariants: Unknown outcome never advances or triggers recovery; asset lock preserved; 1x/2x/4x multipliers and recovery limits untouched.
- [x] Restart & running continuity: Resumes across worker restarts and runs continuously during normal operation.
- [x] Comprehensive test coverage: 11 tests added in `autotrade/tests/test_martingale_persistent_reconciliation.py` (1106 total tests passed, 0 failures).
- [ ] Live Oracle VPS verification: NOT RUN (requires operator deployment).

### Unified Trading System Coordination & Reliability (Production Implementation)
- **TSE & Strategy Engine Coordination**: TSE now recognizes trend pullback/retracements via setup parameter (`UP_PULLBACK_SELL` / `DOWN_PULLBACK_BUY`) and approves them when structural status is INTACT, PULLBACK, or TESTING with ATR validity, avoiding false countertrend rejections. Added strategy state snapshot/restore so rejected setups never leave the engine frozen in `AWAIT_CONTINUATION`.
- **Cross-User Asset Leakage Prevention**: Enforced strict asset authorization at Telegram fanout, worker ingestion (`submit_signal`), and execution dispatch. Normalized symbols (`EURUSD_otc`) and bound Martingale recovery exclusively to original sequence assets.
- **Martingale Recovery & MSA Reliability**: Extended recovery grace window to 180s (`RECOVERY_MAX_GRACE_SECONDS = 180.0`). Temporary candle-history delays or `DATA_UNAVAILABLE` now trigger bounded exponential backoff rather than early expiry. Corrected MRVC validation flow in `_process_recovery`.
- **Settlement & Notification Idempotency**: Added `autotrade_notification_log` table with unique constraint `(user_id, client_ref, event_type)` in PostgreSQL and InMemoryRepository. Wrapped final settlement win/loss alerts so duplicate notifications and sequence transitions are rejected.
- **Test Suite**: Added `tests/test_unified_trading_system_coordination.py` covering all coordination interaction flows. Full root suite passed (682 passed, 22 subtests).
