# Runtime architecture

- Run the scanner/Telegram poller and auto-trading engine as separate supervised processes on one VPS; separate event loops isolate their lifecycles without changing hosting.
- Keep SDK initialization in `broker/sdk_async.py` and pin BinaryOptionsToolsV2 0.2.18; its synchronous constructor blocks the event loop and the bridge mirrors that version's wrapper state.
- Use per-account ownership for balance sockets and generation-aware shared-feed teardown; unrelated users must not serialize or close one another's replacement connections.
- Treat `docs/oracle-vps.md` as the deployment authority; earlier project/audit snapshots describe historical environments, not current deployment requirements.
- Retain explicit Live confirmation, vault encryption, payout/risk checks, and no blind order/write retries; hosting changes must not weaken trading safeguards.

- Default `main.py` to persistent serve mode; supervise required loops with FIRST_COMPLETED, retry only the read-only scanner, and reset its stream state on restart so broker outages cannot end Telegram polling.
- Remove stale Telegram webhooks without dropping updates before local polling; treat invalid credentials and duplicate pollers as explicit failures instead of silently looping.

- Classify only completed candles using ATR-normalized balance, structure breaks, and drift; consolidation cannot emit, and the final signal gate enforces regime-specific setups without changing candle timing.

- Bundle the welcome JPEG relative to the Telegram module and upload it with multipart sendPhoto; retain HTTPS overrides and text fallback so VPS deployment needs no external asset host.
- Keep asset recommendations in a read-only presentation module using existing recent closed-candle history; missing evidence earns no badge and recommendations never influence strategy or execution.
- Serialize recovery sequences, verify mode admission using the selected account's live balance, and attach result tracking before acknowledgement persistence; unrelated signals and database interruptions must not duplicate orders.

- Keep login mirror retries limited to navigation transport failures; explicit credentials force fresh handshakes, and direct Cloudflare challenges stop with manual-session guidance to avoid cached-login bypass and idle browsers.

- Route credential login callbacks directly to the private email FSM; preserve HTML only for explicit login replies, because account checks and menu locks must not hide reconnect prompts.
- Keep browser capture serialized and profile-scoped with cancellation cleanup; verify account flags before vault writes, because virtual displays and persistent profiles cannot safely overlap.

- Reset the worker inactivity timer upon asset rotation, rotation rejection, or trade execution, and verify candidate payout before locking; rotation must not cycle before a full inactivity window.
- Probe ephemeral pairing URLs with DNS reachability before rendering button links, falling back to pairing help and manual SSID capture; dead tunnels must not present broken links.

- Keep the pairing extension isolated in `extension/` and serve its ZIP through the VPS API; validate pairing JWTs before reusing the encrypted per-account session vault, without changing scanner or trading rules.

- Register WebSocket hooks declaratively in the MAIN world at document_start across all Pocket Option broker mirrors; parse Engine.IO auth payloads strictly to isolate Demo and Real sessions without secret leaks.

- Evaluate trade opportunities and Martingale recoveries deterministically in-memory using TSE and MSA before Risk Guard; suppress invalidated signals and abort deteriorated recovery sequences without modifying strategy entry rules or risk limits.

- Route pairing through a private Telegram action with a selectable expiring URL; verify fresh broker balance before reporting connection success, because vault presence alone is not verification.
