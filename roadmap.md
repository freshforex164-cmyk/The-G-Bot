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
