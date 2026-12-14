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
