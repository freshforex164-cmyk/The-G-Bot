## 2026-12-16 Stage 2: G BOT Monetization & Referral System — Auto-Trade Execution Entitlement Integration
- Entitlement Rules & Account Mode Enforcement: Integrated Stage 1 TokenService into UserWorker execution flow. Demo Signal Mode (Free), Real Signal Mode (Free), and Demo Auto-Trade (Free) bypass token reservations completely. Only new Real Auto-Trade sequences require tokens (Fixed Stake: 10 tokens; Martingale sequence: 10 tokens total).
- Authoritative Account Mode Verification: Replaced reliance on client/callback data with authoritative broker session verification (`_client_is_demo` matching `s.mode`). If account mode cannot be verified reliably or shows a mismatch, trading is safely refused.
- New Sequence Authorization: Real Auto-Trade sequences reserve tokens via `reserve_tokens` prior to order submission. Insufficient token balance safely halts broker submission without creating trades, resetting user settings, or stopping unrelated Signal Mode or Demo activity, alerting the user with an actionable notification.
- Order Lifecycle Finalization & Failure Release: Broker order acceptance triggers atomic reservation finalization (`finalize_reservation`). Definitive broker failures (e.g., `BrokerError`, `SessionExpired`) immediately release the reservation and restore tokens (`release_reservation`). Uncertain submission outcomes (`Disconnected`, `RateLimited`) keep the reservation pending for reconciliation without duplicate broker retries.
- Martingale Sequence Continuity: Full Martingale recovery sequences consume tokens only once on initial order acceptance (Step 0); subsequent recovery steps reuse the original sequence ID without additional reservations or deductions, completing uninterrupted even across daily resets or if available token balance reaches zero.
- Independent Risk Guard & Safety Order: TSE, MSA, Risk Guard, execution locks, cooldowns, payout checks, and balance floors remain authoritative. If any safety check rejects a trade after reservation, tokens are immediately released.
- Startup Reconciliation: Added `reconcile_pending_reservations` to UserWorker, automatically resolving lingering pending reservations against historical trade status upon worker startup.
- Automated Test Suite: Added `autotrade/tests/test_token_execution_integration.py` covering all 20 required integration scenarios; total repository test suite passes with 832 passed, 4 skipped, 46 subtests passed (0 regressions).

## 2026-12-16 Stage 1: G BOT Monetization & Referral System — Token Entitlements, Ledger & Sequence Reservations
- Token Configuration: Centrally configurable entitlement parameters (`TOKEN_DAILY_FREE_ALLOWANCE=100`, `TOKEN_FIXED_STAKE_COST=10`, `TOKEN_MARTINGALE_SEQUENCE_COST=10`, `TOKEN_RESET_TIMEZONE=Africa/Lagos`) managed through `TokenConfig`.
- Token Balance Categories: Independent tracking of daily free (expires at Nigeria midnight), purchased (non-expiring), and referral (non-expiring) tokens; guaranteed non-negative category balances and dynamic `total_available` property.
- Permanent Transaction Ledger: Append-only immutable ledger recording daily grants, daily expiries, reservations, finalizations, releases, purchase credits, referral credits, refunds, reversals, and administrative adjustments with strict idempotency keys.
- Concurrency-Safe Sequence Reservations: Atomic reservation pipeline with row-level locks (`SELECT FOR UPDATE` and `pg_advisory_xact_lock`), strict 1:1 sequence-to-reservation mapping, duplicate request prevention, and multi-outcome broker reconciliation (accepted -> finalized, rejected -> released, uncertain -> kept pending).
- Martingale Protection: A complete Martingale recovery sequence costs 10 tokens in total, not 10 tokens per broker order; recovery orders reuse the original sequence reservation without additional token charges; active sequences finish uninterrupted across daily reset boundaries.
- Daily Reset Engine: Authoritative database-driven daily reset targeting Africa/Lagos (UTC+1) midnight; user device clocks bypassed; idempotent grants prevent duplicate allowances across restarts or duplicate jobs.
- Clean Internal Service Interface: Implemented `TokenService` with `get_balance`, `grant_daily_tokens`, `reserve_tokens`, `finalize_reservation`, `release_reservation`, `reconcile_submission`, `credit_purchased_tokens`, `credit_referral_tokens`, `adjust_tokens`, and `get_transaction_history`.
- Database Migrations & Schema: Added idempotent DDL for `token_balances`, `token_reservations`, and `token_ledger` to `autotrade/schema.sql` and `autotrade/storage/postgres.py` with RLS and role permissions.
- Test Suite Verification: Added `tests/test_tokens.py` with 19 comprehensive tests covering all 16 required scenarios plus live PostgreSQL verification; full repository test suite passes with 813 passed, 4 skipped (live broker), 0 failed.

## 2026-12-16 Stage 3: Comprehensive Functional Assessment, Targeted Fixes & Verification
- Stage 1 UX Assessment: Verified redesigned onboarding and returning-user status, seven-button main menu, interactive 11-category Help Centre, unconnected/connected /login flows, public command registration (start, login, help, stop), and admin-only Strategy Laboratory visibility.
- Interactive Help Centre Hardening: Repaired telegram_core.py fallback command dispatch so /help always opens the interactive Help Centre rather than the legacy static summary.
- Startup Notification Restored: Resolved missing VPS restart confirmation in main.py. Restored comprehensive, multi-recipient startup notification clearly distinguishing process start, Telegram polling, Signal Engine stream status, Auto-Trade API availability, broker session auth status, database backend, and operational readiness with git commit tracking and zero-delay broadcast.
- Stage 2 Asset Intelligence Verification: Verified Strategy Compatibility Score (SCS 0-100) across all 7 dimensions, strict 80% payout floor, 45-point threshold, CandidateMarketBuffer rolling closed-candle caching, and unified asset-selection policy across manual auto-select, worker startup, and dynamic reselection.
- Fixed & Martingale Risk Protection: Preserved post-trade reselection hysteresis (8 pts), 180s cooldown, sequence protection, MRVC thesis validation, and execution locks.
- Automated Verification: Added tests/test_startup_notification.py; full test suite passing with 724 passed, 4 skipped, 46 subtests passed.

## 2026-12-15 Strategy Laboratory & Experimental Trading Framework (Parts A-J)
- Normal, Reverse, and Shadow modes implemented with strict execution isolation.
- Reverse mode: BUY executes as PUT, SELL executes as CALL; direction consistency maintained across entire Martingale sequence (Step 0, 1, 2).
- Shadow tracking: records hypothetical opposite outcomes with zero broker orders and zero financial P&L/balance impact.
- Configurable verified expiries (5, 15, 30, 60, 120, 180, 300s); validated before placement and preserved across Martingale recovery.
- Administrator-only Strategy Laboratory with immutable experiment configuration snapshots and SHA-256 config hashes.
- Demo-only enforcement using verified broker account identity; atomic in-memory limits (max trades, max demo loss, max consecutive losses, max duration).
- Advanced Telegram statistics interface with multi-dimensional breakdowns and timestamp-based baseline reset.
- Asset rotation guards: Martingale recovery sequences protected from asset rotation during active recovery.
- Automated tests: 627 passed across root and autotrade suites, 4 skipped (live broker/Postgres), 46 subtests passed.


## 2026-12-15 Execution Pipeline & Deduplication Hardening (Reference Checkpoint 239d0c6)
- Pre-close forming candle evaluation deduplication separated from completed candle deduplication state.
- Pre-close signals no longer suppress completed-candle signal emission or Auto-Trade execution.
- Added in-memory asynchronous balance cache (`get_cached_balance`) eliminating synchronous broker balance calls from the critical order path.
- Configurable balance cache max age (30s) and background refresh loop (15s); stale or missing balances fail safely without placing orders.
- Account switches, reconnects, and session expirations invalidate the balance cache immediately.
- Monotonic timing instrumentation added for signal receipt, risk validation, order placement, and broker acknowledgement.
- Automated tests: 584 passed across root and autotrade suites, 5 skipped (Postgres & live broker), 0 failed.

# GBot — stability checkpoint 1 (2026-11-26)
## 2026-11-28 Stage 1 — bounded recovery execution
- Fixed stakes remain constant; Martingale uses base, x2, x4 only, then resets after either final outcome.
- Demo and Real selection/start require a verified live balance of at least $20; failed reads never qualify.
- One active recovery chain per user; unrelated signals cannot steal its asset/direction or escalated stake.
- Existing broker feeds, vault, trend detection, candle timing, render.yaml and health endpoints unchanged.
- Prior unfinished account-integrity checks completed: fresh balances, account-scoped reports, transient read isolation and acknowledgement tracking without order replay.
- Offline verification: 507 passed, 4 PostgreSQL tests skipped, 32 subtests passed; live VPS/Telegram/broker orders NOT RUN.

## Commits on main (pushed via GitHub API, remote tree verified after each)
| Checkpoint | Commit | Scope |
|---|---|---|
| Start | `7fd3870` | Phase 2 baseline |
| 1 | `336a0fcdf57a2c2b08d3f01c50ef339670e2364e` | 512 MB memory tuning, handshake challenge guidance, Direct SSID removed, expired-session teardown |
| 2 | `5b86d1905ce78598d1ccee1a5cf120f3de16e0d0` | Demo/Real vault isolation, pooled balance reads, Real `isDemo=0` fix |
| 3 | `ed035dd74ccc29ad54ea4aed67a7c4458fb45179` | Fixed / Martingale stake selector, stop-loss exposure |
| 4 | `3b65f1f118333504ce5ca0b100e4ba2688526ed3` | Min-payout filter and multi-asset payout routing |
| 5 | `dd1201d1a7bb4ef14f085302fb8929585e2b46c9` | Telegram opened / settled / daily summary tracking |
| 6 | `60c93f447581d5bd87a8e8246139864eb4e6ecfe` | Final verification, PostgreSQL Phase 3 test |
| 1b | `451f531896b0c8b0e985211b177d06e19f42e5c4` | "Sign in again anyway" replaces stale sessions; login view never blank |
| 2b | `90097575c84aee3617df3cf4d8d6428b864b4d86` | PostgreSQL check: wiping one slot keeps the other |
| 6b | `a2f0443821de9e2b2594b79d3bda37259aea545e` | Re-login verification report |
| 7 | `517acb1fd62f8497f6c86b8f5f3fae9848f50c25` | Signal → trade pipeline fix, Auto-Trade vs Signal Mode, threaded alerts |
| 8 | `9ff4aac9715695eec1c811a1574735aa81f91fdc` | Login browser memory safety (flags, throttle, guard, verified close) |

## Implemented
- Memory (render.yaml, Dockerfile): MALLOC_ARENA_MAX=2, MALLOC_TRIM_THRESHOLD_=131072, NODE_OPTIONS 256 MB
  heap cap, no bytecode writes; idle pooled sockets closed after 60 s, pool capped at 16.
- Handshake reports Cloudflare Turnstile, CAPTCHA and 2FA with clear next steps instead of timeouts.
- Direct SSID login removed (buttons, menus, `/at_ssid`, `/auth/ssid`); pasted session strings are deleted
  and refused. Sign-in is email/password handshake into the encrypted vault only; passwords never stored.
- Expired sessions close their pooled connection and prompt `/at_login`.
- "Sign in again anyway" (force): on success every captured slot is overwritten, uncaptured slots are
  deleted; no stale SSID survives. Reproduced before the fix (old sessions kept), verified after.
- Login view: Telegram script async (was render-blocking: blank page), loading panel until the first
  picture with Try again / Cancel after 30 s, 204 while Chromium starts, 8 s screenshot cap, any phone
  size clamped, proxy HTTPS headers. Closing the page or 150 s without polling frees Chromium.
- Demo and Real sessions live in separate vault rows keyed by (user, kind); one never overwrites the other.
- Balance reads reuse worker or pooled connections with a rate-limit cooldown; no short-lived sockets.
- Account kind comes from the session's own `isDemo` flag; valid Real (`isDemo=0`) sessions start cleanly.
- Stake mode `fixed` or `martingale` (multiplier 2.0, max 3 steps, base stake); resets on win or after the
  last step; a draw keeps the step; daily stop-loss checks worst-case open exposure before every order.
- Payout routing: candidates below `min_payout` (default 80) are dropped, the rest ranked by live payout
  (Brent Oil OTC, then Gold OTC on ties). Only setups computed on their own asset are eligible.
- Telegram: Trade Opened (mode, asset, BUY/SELL, stake, payout, 1m), Trade Settled (WIN/LOSS, net P/L,
  balance, win streak / step), Daily Summary (trades, win rate, realized P/L). Alerts are queued per chat,
  sent in order off the trading loop, retried on 429/5xx, capped at 50 queued.
- Signal pipeline (7): GBot hands each confirmed signal to every auto-trader's bot the moment it is
  confirmed, before the Telegram card queue (slow card fan-out used to expire signals), and for every
  scanned asset, not only the chart the user chose. Auto-traders get no signal text; others get cards.
- Bot side: GBot signals skip the anti-retry cooldown; trades past their 1-minute expiry no longer block
  the next minute's signal (stop-loss exposure still counts them); signals arriving while reconnecting are
  queued; pre-order balance read capped at 2.5 s; every trade (Demo and Real) uses a 60 s expiry.
- Routine skips (payout, max open trades, expired) post nothing and are counted in `/at_status`; low
  balance and limits are told once. The settled alert replies to its TRADE OPENED message.
- Unchanged: 1-minute candle price-action engine and candle close timing.

## Offline verification
- Stability 1: pool checkout checks, keep-alives, bounded read retries; writes never replayed.
- Full suite: 432 passed, 4 PostgreSQL tests skipped, 21 subtests passed; SSL faults simulated.
- Login page driven in headless Chromium at 384x661 against a simulated broker: re-login replaces both
  sessions; loading panel shown, then the live picture; page close cancels the server browser.
- New tests: re-login override (7), stake ladder, routing (14), tracking (8), PostgreSQL settings + dual vault.
- Schema applied twice (idempotent); invalid `stake_mode` rejected by its check constraint.

## Live verification
- Render deploy and memory under real load: NOT RUN.
- Production PostgreSQL migration: NOT RUN.
- Pocket Option login, "Sign in again anyway" on the real site, Turnstile/CAPTCHA/2FA: NOT RUN.
- Login view on a Render instance inside Telegram: NOT RUN. Demo and Real balances: NOT RUN.
- Live payouts, multi-asset routing and order placement: NOT RUN.
- Martingale progression on real settlements: NOT RUN.
- Telegram delivery of trade alerts and daily summary: NOT RUN.
- Signal → order rate on the live scanner and broker (checkpoint 7): NOT RUN.
- Login browser memory on the 512 MB Render instance (checkpoint 8): NOT RUN.
- No secrets printed or logged; tests use fake brokers and sessions.

## Risks / limits
- No payout level is guaranteed; assets without their own valid setup are never traded.
- Martingale raises exposure after losses; the daily stop-loss is the hard limit.
- A forced re-login that captures only one account type deletes the other; sign in again to restore it.
- A running bot keeps its current connection and uses the new session on its next reconnect.

## Needs your action
- Deploy, apply `autotrade/schema.sql`, then confirm a Demo login, balance and one Demo trade with alerts
  before switching to Real.

## Automated Asset Rotation on Loss Sequences & Payout Filtering (Stage 1)
- **Martingale Mode**: When a complete 3-trade sequence (Base 1x -> Step 1 2x -> Step 2 4x) ends in a loss on the current asset, resets the stake back to the base amount and automatically switches the active trading symbol to a different eligible asset.
- **Fixed Mode**: Tracks consecutive losses per asset; after 2 consecutive losses on the current asset, automatically switches to a different eligible asset and resets the consecutive loss counter to zero.
- **Payout Guardrails**: Queries the live broker payout feed/dictionary (`select_next_asset` in `autotrade/trading/router.py`), filters for open assets with payout >= 80%, excludes the triggering asset, and prioritizes highest payouts with Brent Oil OTC (`UKBrent_otc`) and Gold OTC (`XAUUSD_otc`) as tie-breakers.
- **Notifications & Continuation**: Sends a brief Telegram notification (`🔄 Loss limit reached on [Old Asset]. Switched automatically to [New Asset] (Payout: XX%) to continue trading.`) and immediately persists/resumes scanning on the newly selected asset.
- **Tests**: Added `autotrade/tests/test_asset_rotation.py` covering Martingale 3-loss rotation, Fixed 2-loss rotation, payout >= 80% filtering, and Telegram alert formatting.


## Login credential freshness and bounded navigation (2026-12-01)
- Explicit email/password submission sets `force: true` before creating the handshake and clears old connection panels, notices, and timestamps. The password remains transient and is cleared from the form.
- Browser navigation uses a 20-second timeout per site. Transport failures on the configured primary site try `po.cash` and then `po.trade`, without repeating a site; both cabinet URLs follow a successful fallback. Retries do not submit credentials. Rate limits, cancellation, and unrelated browser errors do not rotate.
- A detected Cloudflare/Turnstile challenge without a proxy ends promptly with `/at_session` guidance, closes the isolated browser, and does not save tokens. Proxy-backed verification remains interactive; no challenge bypass is implemented.
- Added offline regressions for force submission in Chromium, exact timeout, mirror order/exhaustion, cabinet alignment, rate-limit/cancellation handling, proxy verification, challenge detection during capture, and browser cleanup.
- Verification is offline only: real broker login, Google SSO, VPS deployment, and trade execution were not exercised. The separately reported VPS `OSError` restart loop is NOT resolved by this login-only change.
- Publication is pending until these tested source changes are committed to GitHub main.

## Strategy Laboratory Telegram Interface & Callback Repair (2026-12-15)
- **Problem Resolved**: Corrected Telegram displaying literal HTML tags (`<b>`, `<code>`, `<i>`) instead of formatted text when running `/at_lab`, caused by `autotrade_commands.py:reply()` omitting `parse_mode`, which triggered double-escaping in `_autotrade_send()`.
- **Callback Pipeline Repaired**: Registered explicit callback routing for all `lab:*` and `lab` queries in `telegram_bot.py` and `telegram_core.py`. Every query is promptly acknowledged via `answerCallbackQuery` and verified against admin authorization before dispatching to `_navigate_locked()`.
- **Two-Step Safeguards**: Added explicit two-step confirmation prompts for `Reset Statistics Reporting Baseline` (`lab:reset` -> `lab:reset:confirm`) and `Stop Experiment` (`lab:stop:<id>` -> `lab:stop:confirm:<id>`), protecting active experiment configurations and preserving all database trade records.
- **Interactive Control Matrix**: Integrated dynamic inline keyboards for Actual Stats (`lab:stats`), Shadow Stats (`lab:shadow`), Experiment Listing & Management (`lab:experiments`), Start (`lab:start:<id>`), Pause (`lab:pause:<id>`), Stop, Refresh (`lab:refresh`), and Menu navigation (`lab:menu`, `menu:main`).
- **Administrator Security**: Strictly enforced admin-only access across `telegram_bot.py`, `telegram_core.py`, and `autotrade_commands.py`. Non-admin users cannot execute or trigger lab actions via crafted callbacks or direct commands.
- **Error Sanitization**: Sanitized all error replies to prevent leaking API tokens, passwords, raw SSIDs, or database connection strings.
- **Automated Verification**: Comprehensive test suite `tests/test_strategy_lab_telegram.py` (16 test methods) and backend `autotrade/tests/test_strategy_lab.py` (22 test methods) all passing; 643 total tests passing, 0 regressions.

## Dynamic Asset Intelligence & Structure-Aware Martingale (MRVC) (2026-12-15)
- **Dynamic Post-Trade Asset Reselection**:
  - Automatically reassesses asset quality after each settled trade in Fixed mode and upon cycle completion or invalidation in Martingale mode.
  - Re-evaluates assets through the existing `score_candles` / `best_asset` scorer, enforcing an 8-point score hysteresis (`SCORE_HYSTERESIS`) and 180s switching cooldown (`SWITCH_COOLDOWN_SECONDS`) to avoid churn.
  - Strict market-data readiness check (`ready_history`) validates >= 30 closed 1m candles, clean OHLC, non-zero ATR, confirmed swing structure, and >= 80% payout before activation.
  - If no candidate satisfies criteria, sets worker idle (`no_ready_eligible_asset`) without falling back to random assets.
- **Market Structure-Aware Martingale Recovery Validation (MRVC)**:
  - Validates the original strategy setup thesis (`validate_recovery_thesis`) against confirmed closed candles before placing recovery orders.
  - Only confirmed opposite regimes invalidate the thesis; consolidation remains uncertain; intrabar wicks are ignored.
  - If invalidated, cleanly aborts the sequence, resets the Martingale stake to base, updates the trade status (`mrvc_invalidated`), and triggers asset reassessment.
  - Full Reverse mode compatibility: consistently evaluates the original strategy signal and swing levels rather than the reversed execution direction.
- **Unified Mode Coordination**:
  - Prevents mid-sequence asset rotation or settings modifications while a Martingale sequence is in progress (`sequence_protected`).
  - Serializes configuration updates with order submission and rotation via `_execution_lock`.
  - Blocks concurrent experiment overrides during active sequences.
- **Automated Verification**:
  - Added test suites `autotrade/tests/test_mrvc.py` (6 tests), `autotrade/tests/test_dynamic_reselection.py` (3 tests), and `autotrade/tests/test_mode_coordination.py` (3 tests).
  - All 695 tests passing across the repository (355 autotrade, 340 root, 4 postgres skipped).

## Stage 2 — Intelligent Asset Selection & Strategy Compatibility Scoring (2026-12-16)
- **Strategy Compatibility Scoring (SCS)**:
  - Upgraded G BOT's asset selection from crude trend/payout ranking to a multi-dimensional Strategy Compatibility Score (`evaluate_strategy_compatibility`) measuring suitability for G BOT's price-action strategy (`UP_PULLBACK_SELL`, `UP_CONTINUATION_BUY`, `DOWN_PULLBACK_BUY`, `DOWN_CONTINUATION_SELL`).
  - Evaluates six distinct structural dimensions: Trend Structure (0–20), Pullback Quality (0–20: 20–60% retracement depth, 1–3 bar duration, controlled candle range vs. ATR), Continuation Quality (0–15: follow-through closes near extremes), Candle Quality (0–15: body-to-range ratio, directional pressure), Market Rhythm (0–10: healthy flip ratio 0.12–0.45 vs. erratic chop), Volatility Extension (0–10: ATR viability and extension limit from baseline), plus Payout Points (0–10). Total score bounded at 0–100.
  - Symmetrical evaluation for bullish and bearish market regimes; high payout (even 100%) cannot turn an unsuitable or choppy market into an eligible candidate.
  - An orderly trend with clean pullbacks (score ~80) cleanly outranks a steep runaway vertical trend with zero pullbacks (score ~64) and decisively rejects chop (score ~20) and erratic whipsaws (score ~25).
- **Unified Pipeline & Safe Idling**:
  - Replaced divergent selection paths with a single coherent policy across manual Auto-Select, automatic startup, post-trade reselection, and rotation.
  - Eliminated silent fallback to unsuitable highest-payout assets when no candidate qualifies: workers safely remain idle (`no_ready_eligible_asset` / `no_eligible_rotation_asset`) rather than forcing entries on choppy charts.
  - Retained backward-compatible 4-tuple unpacking `(trend, rhythm, payout_points, total)` via `ScoredCandles` tuple subclass while exposing rich breakdown diagnostics.
- **Candidate Market Data Preparation (`CandidateMarketBuffer`)**:
  - Implemented `CandidateMarketBuffer` in `autotrade/trading/preparation.py` maintaining rolling bounded closed-candle histories (up to 60 candles for top candidate assets).
  - Eliminates redundant broker history fetches during evaluation and provides instant strategy seeding (`worker._warm_history`) when an asset switch occurs.
- **Automated Verification**:
  - Added dedicated test suites `tests/test_strategy_compatibility_score.py` (7 tests) and `tests/test_candidate_market_buffer.py` (3 tests).
  - Full test suite verified: 721 passed, 4 skipped, 46 subtests passed across root and autotrade suites with 0 regressions.

## Stage 5B Phase 2 — Trade Suitability Engine (TSE) & Martingale Suitability Assessment (MSA) (2026-12-16)
- **Trade Suitability Engine (TSE) (`strategy/trade_suitability.py`)**:
  - Deterministic evaluation of individual trade opportunities across six structural dimensions:
    1. Market Regime (MarketRegimeEngine integration; alignment with prevailing trend; countertrend restriction).
    2. Setup Quality (SetupClassifier integration; pullback depth/duration, candle body ratio, wick rejection).
    3. Structural Integrity (Confirmed swings, break of structure detection, proximity to invalidation level).
    4. Momentum & Displacement (Normalized slope, directional efficiency, adverse movement detection).
    5. Volatility & Market Conditions (ATR viability, abnormal range expansion > 3.5x ATR, candle data freshness).
    6. Historical Behaviour (Sample size validation; neutral when data unavailable).
  - Tri-state explainable decision model: `APPROVED`, `CAUTION`, `REJECTED`.
  - In-memory bounded LRU cache keyed by `(asset, direction, candle_time, close)`.
  - Benchmark performance: ~18.8 microseconds average latency per evaluation (< 1 ms requirement).
- **Martingale Suitability Assessment (MSA) (`strategy/martingale_suitability.py`)**:
  - Opportunity-level recovery assessment evaluating whether losing trade sequences remain structurally justified:
    1. Original Trade Thesis (Validation of original asset, direction, setup, regime, and structural level).
    2. Current Market Structure (Confirmed swings, break of structure, opposite trend transition).
    3. Adverse Momentum (Displacement against original direction, acceleration vs. ATR).
    4. Recovery Confirmation (Intrabar rejection wicks, directional candle closes in original direction).
    5. Historical Evidence (Empirical outcome validation; neutral when unavailable).
  - Tri-state decision model: `SUITABLE`, `CAUTION`, `UNSUITABLE`.
  - Benchmark performance: ~107.3 microseconds average latency per evaluation (< 1 ms requirement).
- **Multi-Pathway Integration**:
  - **Signal Mode (`scanner_core.py`)**: Evaluates strategy-generated signals via TSE before emission. Approved signals carry `signal.context["tse"]` metadata; caution signals are held/logged; rejected signals are suppressed.
  - **Fixed Stake Auto-Trade (`autotrade/trading/worker.py`)**: Initial trades pass through TSE. Approved trades advance to Risk Guard; caution trades are deferred; rejected opportunities never reach execution.
  - **Martingale Initial Trade (`worker.py`)**: Initial trade (step 0) passes through the same TSE as Fixed Stake.
  - **Martingale Recovery (`worker.py`, `autotrade/trading/mrvc.py`)**: Recovery trades require fresh MSA evaluation. Suitable recoveries proceed through Risk Guard; caution recoveries wait within the 60s recovery window; unsuitable recoveries cleanly abort the sequence (`status = "mrvc_invalidated"`), reset stakes to base (1x), and schedule asset reassessment without reversing direction or switching assets.
- **Risk Guard & Safety Preservation**:
  - Risk Guard remains authoritative: daily stop-loss, take-profit, max drawdown, minimum balance, and execution locks cannot be bypassed by TSE or MSA.
  - Martingale 1x -> 2x -> 4x stake progression and asset identity remain strictly preserved.
  - SCS asset compatibility scoring in `data/asset_selector.py` remains authoritative for asset selection.
- **Automated Verification**:
  - Added test suites `tests/test_trade_suitability_engine.py` (17 tests), `tests/test_martingale_suitability_assessment.py` (14 tests), and `tests/test_tse_msa_integration.py` (8 tests).
  - Full repository test suites passing: 439 passed in `tests/`, 355 passed in `autotrade/tests/` (794 total passed, 4 skipped, 46 subtests passed, 0 failures, 0 regressions).

## Stage 5 — Definitive Pocket Option Connection and Feed Recovery (2026-12-17)
- **Accurate Exception Classification (`broker/pocket_option.py`)**:
  - Differentiated authentication errors from network, timeout, and feed/subscription failures; unexpected SDK errors no longer falsely invalidate credentials.
  - Added backward-compatibility aliases `PocketOptionAuthenticationErro` and `PocketOptionConnectionErro` preventing NameError.
- **Connection Lifecycle & Concurrency (`broker/pocket_option.py`)**:
  - Guarded connection initialization with `asyncio.Lock` to prevent duplicate clients and overlapping reconnects.
  - Bounded session confirmation deadline; never silently proceeds on unconfirmed sessions; verifies responsiveness post-asset loading.
- **Account & Session Vault Integrity (`autotrade/api/app.py`, `autotrade/trading/worker.py`)**:
  - Demo and Real sessions strictly isolated without silent cross-fallback.
  - Derived `with_kind()` companion tokens independently verified before activation; existing vault credentials protected from overwrite.
- **Truthful Readiness & Health Reporting (`autotrade/market/feed.py`, `autotrade/api/app.py`, `autotrade_client.py`, `main.py`, `telegram_core.py`)**:
  - Distinct API HTTP availability (`ok=True`) from live trading market-data readiness (`market_data_ready=True`, `FEED_HEALTHY`).
  - Telegram setup screen truthfully distinguishes pairing stored from verified live broker balance.
- **Automated Verification**:
  - 17 regression tests in `tests/test_stage5_connection_recovery.py`. Full suite: 1,082 passed, 4 skipped, 46 subtests passed, 0 failures.

## Stage 5 — Critical Incident Recovery: Telegram Crash Root Cause & Broker Isolation (2026-12-17)
- **Verified Telegram Exit Status 1 Root Causes (`main.py`, `telegram_core.py`, `admin_http.py`)**:
  - `service_tasks` coupling: `scan_task` and `rotation_task` were bundled into `asyncio.wait(service_tasks, return_when=FIRST_COMPLETED)`. Any transient scanner feed disconnect or clean worker return triggered an immediate shutdown of `poll_task`, killing Telegram polling and triggering systemd restart counter 93.
  - Startup `config.load_ssid()` crash: `SignalScanner(PocketOptionBroker(config.load_ssid()))` was called unprotected at line 662. If `PO_SSID` was missing, malformed, or invalid, `ConfigurationError` aborted the entire process before Telegram long polling could start.
  - Error masking: Outermost exception handlers in `main()` logged only `type(exc).__name__` (e.g. `GBot stopped unexpectedly (OSError).`), suppressing tracebacks and hiding underlying causes.
  - Port 5000 contention: `AdminHttpServer.start()` called `asyncio.start_server` without `reuse_address=True`, causing `OSError: [Errno 98] Address already in use` when restarting while the previous socket was in TIME_WAIT.
  - Update handler loop stall: `TelegramPollingService.poll_once` only caught `TelegramSendError`; any unhandled exception in `handle_update` escaped, backed off for up to 30s without advancing `offset`, poisoning the queue and freezing command response.
  - Blocking command calls: `_show_category` in `telegram_bot.py` called `refresh_asset_matches` unconditionally; when the broker was disconnected, this blocked on 20s-60s reconnect backoff, making Telegram commands sluggish or unresponsive.
  - Excessive rotation polling: `asset_rotation_sync.py` polled `/trading/rotations` every 2.0s continuously even when idle, generating thousands of HTTP requests per hour on the 1GB VPS.
- **Implemented Incident Repairs**:
  - **Decoupled Background Tasks (`main.py`)**: `service_tasks` now monitors only primary foreground services (`poll_task` and `http_task`). Background scanner (`scan_forever`) and rotation sync run as supervised loops that log warnings with backoff and never terminate Telegram polling.
  - **Resilient Startup (`main.py`, `config.py`)**: Added `config.load_ssid_safe()`; missing or malformed `PO_SSID` logs a warning and allows Telegram commands to start and operate normally.
  - **Traceback Logging (`main.py`)**: `main()` uses `logger.exception()` on fatal exits to preserve complete Python tracebacks.
  - **Poller Error Recovery (`telegram_core.py`)**: `poll_once` catches general exceptions, logs tracebacks, and advances `offset`. `run()` retries HTTP 409 conflicts up to 5 times with backoff instead of immediate termination.
  - **Non-blocking Menus (`telegram_bot.py`)**: `_show_category` checks broker connectivity first; when offline, it uses cached matches instantly without blocking.
  - **Polling Rate Reduction (`asset_rotation_sync.py`, `autotrade_client.py`)**: `run_rotation_sync` relaxes polling interval to 10s when idle (no pending rotations) and polls at 2s only when rotations are active. `AutotradeClient.rotations()` deduplicates calls with a 3s cache.
  - **Socket Reuse & Fallback (`admin_http.py`, `main.py`)**: `AdminHttpServer` binds with `reuse_address=True` and retries on address-in-use contention without crashing Telegram polling.
  - **Credential Sanitization (`broker/pocket_option.py`)**: Added `sanitize_log_message` stripping auth frames, session tokens, and cookies from logs and exception strings. `PocketOptionBrokerError` preserves underlying `__cause__`.
- **Automated Verification**:
  - Added 13 regression tests in `tests/test_stage5_incident_recovery.py`.
  - Full repository test suite passing: 657 passed in `tests/`, 438 passed / 4 skipped in `autotrade/tests/` (1,095 total passed, 4 skipped, 46 subtests passed, 0 failures, 0 regressions).

### Martingale Persistent Settlement Reconciliation (Stage 2 Repair)

- **Lifecycle Gap Resolved**: Previously, when `_track()` timed out or encountered an uncertain broker outcome, it marked the trade as `status="unknown", error="settlement_unresolved"`, set sequence to `MartingaleStatus.SETTLEMENT_UNKNOWN`, and popped the tracker. The running worker loop only checked `_recovery_pending` and never periodically revisited `SETTLEMENT_UNKNOWN` sequences while running, requiring a full service restart to trigger `_restore_martingale_sequence()`.
- **Persistent Reconciliation Loop (`autotrade/trading/worker.py`)**:
  - Integrated periodic reconciliation directly into the existing `_session()` worker loop (`_reconcile_settlement_unknown()`).
  - Reuses `_reconcile_trade_outcome()` with the existing `BrokerClient` abstraction.
  - Bounded retries with exponential backoff (`SETTLEMENT_RECONCILE_BASE_SECONDS = 5.0` to `SETTLEMENT_RECONCILE_MAX_SECONDS = 60.0`) to avoid excessive broker requests.
  - Protected by `_settlement_reconcile_lock` to prevent duplicate concurrent reconciliation tasks for the same trade.
- **Idempotent Outcome Handling (`_apply_reconciled_settlement`)**:
  - Confirmed outcome (`win`, `loss`, `draw`) persists trade settlement timestamp, profit, and outcome.
  - Re-checks sequence status from repository; redundant or overlapping calls cannot advance the sequence step twice.
  - Confirmed `win`: marks `COMPLETED_SUCCESS`, resets step to 0, clears `_sequence`, releases asset lock.
  - Confirmed `loss`: advances ladder step by 1 (if < 2), transitions to `RECOVERY_PENDING`, populates `_recovery_pending`, triggering the existing MRVC/MSA thesis validation and recovery trade placement. If step >= 2, terminates as `COMPLETED_LOSS`.
  - Confirmed `draw`: step 0 completes break-even; step > 0 preserves step and re-enters at same stake.
  - Unknown outcome: preserves `SETTLEMENT_UNKNOWN`, keeps asset lock intact, retries with backoff. Never interprets timeout or missing response as loss.
- **Fixed Stake & Strategy Isolation**: Fixed Stake mode does not create Martingale sequences; price action, TSE/MSA, and asset selection rules remain untouched.
- **Automated Verification**:
  - Added 11 tests in `autotrade/tests/test_martingale_persistent_reconciliation.py`.
  - Full test suite passing: 657 passed in `tests/`, 449 passed / 4 skipped in `autotrade/tests/` (1,106 passed, 4 skipped, 0 failures).
