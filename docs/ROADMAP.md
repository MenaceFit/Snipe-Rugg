# Roadmap

Build order is intentional and sequential — each phase is built and validated
before the next starts, not in parallel. This matches the mandatory order from
the original spec (section 151) and the success criteria in section 152.

## Phase 1 — Real-time core — **done**

RPC WebSocket connectivity, event ingestion, normalization.

- Native Solana WS provider: `logsSubscribe` / `accountSubscribe` /
  `programSubscribe` / `slotSubscribe` / `signatureSubscribe`, multiplexed over
  one connection, with reconnect (exponential backoff) and resubscription.
- Helius Enhanced WS provider (optional, same protocol, lower latency).
- `ProviderManager`: multi-provider redundancy/fan-out.
- RPC HTTP client with retry/backoff, used for gap-recovery backfill.
- `IngestionPipeline`: normalize → signature dedup → queue → publish.
- `GapRecoveryService`: replays missed signatures after a reconnect.
- Per-stage `LatencyTrace` on every event.
- 37 tests, including genuine reconnect/resubscribe behavior against a real
  local WebSocket server (not a mock of the provider's internals).
- Runnable demo: `python -m snipe_rugg.main --wallet <address>`.

Not yet validated against live mainnet from within a development session — see
the note in the top-level summary of whichever session built this; run the
quickstart yourself against a real endpoint to confirm.

## Phase 2 — Wallet tracker — **done**

Spec sections 7–15, 23–30, 63, 70 (subset).

- `TransactionDecoder`: raw `getTransaction(jsonParsed)` → `DecodedTransaction`
  (signature, slot, block_time, success, signer, programs, accounts,
  instructions, inner instructions, SOL/SPL balance deltas), balance-delta
  based rather than per-program instruction parsing — see
  `ARCHITECTURE.md` for why.
- Classifier: `DecodedTransaction` + a wallet → BUY/SELL/SWAP
  (`NormalizedTrade`) or TRANSFER/MINT/BURN/APPROVAL/STAKE/UNSTAKE/
  ACCOUNT_CREATE/ACCOUNT_CLOSE/TOKEN_CREATE (`NormalizedActivity`). Requires an
  external (non-System/Token/Stake) program before calling something a trade,
  specifically so minting tokens to yourself doesn't look like a BUY.
  LIQUIDITY_ADD/LIQUIDITY_REMOVE are **not** implemented — no generic parsed
  form exists for them the way there is for System/Token/Stake; that needs
  each DEX's own instruction layout and is Phase 3 work alongside graduation
  detection.
- SQLAlchemy async DB layer: `tracked_wallets`, `wallet_groups`,
  `wallet_group_members`, `token_trades`, `wallet_activity`, `alerts`. Tests
  run against sqlite+aiosqlite; production targets postgres+asyncpg per
  `.env.example`. No migrations yet (Alembic) — `init_models()` is
  create-all convenience, not a substitute once there's data worth keeping.
- `WalletTracker`: consumes Phase 1's normalized event stream, fetches the
  full transaction, decodes, classifies, persists, and alerts — decoupled from
  discord.py via an `AlertSink` protocol, so it's fully unit-tested without a
  live Discord connection.
- Discord bot: `/wallet add|remove|list|info|pause|resume` and
  `/watchlist add|add-wallet|list` slash commands. Adding a wallet subscribes
  it live immediately; pausing unsubscribes, resuming resubscribes. Command
  logic lives in a plain-Python service layer (`discord_bot/services.py`),
  tested directly; `discord_bot/bot.py` is just the `app_commands` wiring on
  top of it.
- Alert embeds with the real measured latency breakdown from spec section 4.
  USD estimates and token name/ticker are deliberately absent (need a
  market-data / token-metadata provider — still not implemented, see Phase 3
  below); large-sell-% and dev-labeled alerts need position-size and
  creator-identity context that doesn't exist until the dev monitor (Phase 4).
- Full composition root: `python -m snipe_rugg.bot_main` (needs `DISCORD_TOKEN`
  and `DISCORD_ALERT_CHANNEL_ID`).

Not validated against a live Discord connection or live mainnet from within a
development session (same network-policy constraint as Phase 1, plus no bot
token in-session) — the command/decoder/classifier/tracker logic is
extensively tested locally, but running the bot for real needs to happen
outside this sandbox.

## Phase 3 — Token detector — **done**

Spec sections 16–18, 60.

- `LaunchpadDetector` interface with `PumpFunLaunchDetector` (priority 1, spec
  section 18) and a `GenericTokenCreationDetector` fallback. Pump.fun's `create`
  instruction is custom Anchor data this project doesn't decode (see
  `ARCHITECTURE.md` for why) — the mint address instead comes from the SPL
  `initializeMint2` instruction `create` always invokes as a CPI, which the RPC
  already parses. Creator is the transaction signer; Pump.fun's rare
  creator-≠-user free-mint flow isn't distinguished. No token name/symbol/ticker
  — those only exist in Pump.fun's opaque instruction data or a Metaplex
  metadata account this project doesn't fetch (a real, documented gap, not a
  silent one).
- `tokens` DB table (mint, creator, launchpad, pair, status, first/graduated
  slot+time+signature). `WalletTracker` now also runs launch detection after
  classifying a tracked wallet's transaction: it always persists a detected
  launch and auto-subscribes to the mint (regardless of alert preference —
  watching is a data-completeness concern, separate from notification), and
  sends the "🚨 DEV LAUNCH DETECTED" alert only when the wallet's
  `alert_launches` is on.
- `TokenTracker`: new tracker watching auto-subscribed mints for graduation
  (spec section 60). Detection is single-transaction, not stateful across
  many: a Pump.fun `migrate` and a PumpSwap `create_pool` land in the same
  transaction, so graduation is just "does this transaction touch both
  program IDs." Sends "🎓 GRADUATED" through the same `AlertSink` (extended
  with `send_launch`/`send_graduation` alongside the existing `send`), gated
  the same way (always persisted, alert only if the creator's
  `alert_launches` is on, or unconditionally if the creator wallet is no
  longer tracked).
- `bot_main.py` now subscribes both trackers to the event bus and, on
  startup, resubscribes not just active wallets but every ungraduated token
  too — so graduation tracking survives a restart the same way wallet
  tracking already did.
- Token metadata provider integration (name/ticker/USD, e.g. via Solscan /
  DEX Screener / Birdeye / on-chain Metaplex metadata) is explicitly **not**
  done — verify current docs/rate limits/pricing before implementing any of
  them, per spec section 101; `API_MATRIX.md` is a starting point, not a
  substitute for checking at implementation time.

Not validated against live mainnet from within a development session (same
constraint as Phases 1-2): the launch and graduation fixtures are realistic
but synthetic, built from verified program IDs and documented instruction
shapes rather than captured from an actual mainnet transaction.

## Phase 4 — Dev monitor — **done**

Spec sections 20–37, 56–59, 84.

- `dev/profile.py`: `build_profile()` — a pure function turning a creator's
  persisted `tokens` + `token_trades` rows into a `DevProfile` (launch count,
  graduated count/rate, average time between launches, average time to
  graduation, count of "sold its own launch within an hour" trades). Every
  field is a real aggregate; nothing here is estimated.
- `dev/patterns.py`: four pattern detectors over a `DevProfile` —
  `SERIAL_LAUNCHER` (N+ launches within a 24h window), `LOW_GRADUATION_RATE`
  (N+ launches, most/all still on the bonding curve), `RAPID_RELAUNCH`
  (launches averaging under 10 minutes apart), `DEV_SOLD_OWN_LAUNCH` (sold its
  own token within an hour of launching it, one or more times). Each threshold
  is an explicit, named constant. Spec section 62's "never a single-signal
  verdict" is enforced structurally, not just in wording: `assess_dev()`'s
  `_combine()` only reaches an overall HIGH once *two* independent signals are
  HIGH — a lone HIGH signal is still reported (in `signals`), but the combined
  read is capped at MEDIUM. Labels are "HIGH-RISK REPEATED PATTERN" /
  "REPEATED PATTERN — WATCH" — never "rugger", "scam", or "fraud".
- `dev/service.py` (`DevMonitorService`) + `dev/alerts.py`
  (`refresh_and_maybe_alert`): the shared recompute-persist-escalate path
  `WalletTracker`, `TokenTracker`, and the new `LaunchMonitor` all call after
  any activity that could change a creator's profile (a launch, a graduation,
  a sell). `dev_risk_signals` stores one upserted row per (creator, pattern) —
  re-detecting a standing pattern doesn't spam Discord again, and a pattern
  that later stops holding (e.g. a graduation improves the rate) is deleted,
  not left stale. Alerts fire only when the *combined* assessment reaches HIGH
  and something was newly escalated.
- `launchpad/monitor.py` (`LaunchMonitor`): closes a real gap Phase 3 left.
  `WalletTracker`'s launch detection only ever fired for a launch made *by an
  already-tracked wallet* — it can't discover a dev nobody added yet, which is
  the actual point of a launch monitor. `LaunchMonitor` subscribes once to
  `PUMP_FUN_PROGRAM`'s own logs (the same one-address-per-subscription
  `logsSubscribe` mechanism, just pointed at a program ID instead of a
  wallet) and sees every Pump.fun launch network-wide. On an unknown creator
  it auto-tracks them (`tracked_wallets.source = auto_dev`, conservative
  default alert flags — launches on, routine buy/sell/transfer alerts off)
  and subscribes to both the new mint and the creator's own wallet, so their
  *future* activity — further launches, a sell of what they just launched —
  keeps flowing through the same decode/classify/persist pipeline every other
  wallet uses. If `WalletTracker` already recorded the same launch first
  (the creator happened to already be tracked), `record_token_launch`'s
  existing idempotency makes this a harmless no-op, not a duplicate.
- `/dev profile <address>`: on-demand profile + risk-signal lookup,
  independent of whether any alert has ever fired for that address.
- `DevCluster` / cross-wallet creator-cluster detection (shared funding
  wallets, not just shared creator address) is **not** implemented here — it
  needs the wallet relationship graph, which is Phase 5's job; `early_sell`
  and the other single-address patterns above don't need it.

Not validated against live mainnet from within a development session (same
constraint as Phases 1-3): pattern thresholds are reasonable starting points,
not tuned against real rug-pull data, and are meant to be adjusted with real
observation, not treated as ground truth from day one.

## Phase 5 — Graph — **done**

Spec sections 64–69, 122, 144–145.

- `graph/builder.py` (`build_wallet_graph`): turns already-persisted rows into
  a typed `networkx.MultiDiGraph` — nothing new is tracked or inferred. SOL
  transfers (`WalletActivity` where `mint == "SOL"`) become `FUNDED` edges,
  SPL transfers become `TRANSFERRED` edges (direction from the sign of the
  recorded amount, sender → receiver), `TokenTrade` rows become `BOUGHT`/
  `SOLD` edges wallet → mint, and `Token.creator_address` becomes a `CREATED`
  edge creator → mint. Scoped to a starting set of addresses, not "the whole
  database" — a global graph isn't meaningful to render.
- `graph/analysis.py`: `funders_of` / `funded_by` / `shares_a_funder_with` /
  `funder_clusters` — cross-wallet correlation restricted to `FUNDED` edges.
  This is the concrete form of the "DevCluster" idea Phase 4 flagged as
  needing the graph: two token creators funded from the same wallet is a
  real, observable signal they may be the same operator running multiple
  accounts, without claiming that outright.
- `graph/service.py` (`GraphService`): builds one address's direct graph,
  then re-builds including its funders/funded addresses so `/wallet graph`
  shows a chain of funding relationships, not just one node's own edges.
  Bounded to one expansion pass, not open-ended recursion.
- `graph/render.py`: a real PNG bubble map (matplotlib, headless `Agg`
  backend — no display server needed), node size from real SOL-denominated
  volume through that node, edges colored/legended by kind. No fabricated
  "risk" visual encoding — size and color both come straight from the graph's
  own edge data.
- `/wallet graph <address>`: posts the bubble map plus a text summary
  (funders, who this address funded, other addresses sharing a funder).
- `networkx`/`matplotlib` moved from the `analysis` optional extra into core
  dependencies, matching how SQLAlchemy/discord.py were promoted once
  actually used (Phase 2) — `numpy`/`pandas` stay optional since nothing here
  uses them directly.

Not validated against live mainnet (same constraint as prior phases). Graph
construction and rendering are both exercised with real persisted rows in
tests; the bubble map's *layout* (networkx's spring layout) isn't visually
reviewed by a human in this sandbox — only that it produces a structurally
valid PNG.

## Phase 6 — Strategy — **done**

Spec sections 38–39, 54–55, 88, 119–121, 126–140.

- `core/topics.py` / `TOPIC_NEW_TRADE`: `WalletTracker` now also publishes
  every persisted `NormalizedTrade` onto the shared `EventBus`, so the
  strategy engine reacts to real trade activity without importing or
  coupling to `tracking/*` internals — the same decoupling `EventBus`
  already provided between ingestion and everything downstream of it.
- `strategy/engine.py` (`StrategyEngine`): entries follow a tracked wallet's
  own real BUY, priced from that exact transaction's own observed rate
  (`amount_in / amount_out`) — never a fabricated fill. This deliberately
  does **not** snipe a token the instant its launch is detected: an instant
  entry would need either a continuous market-data feed (not integrated —
  see `API_MATRIX.md`) or hand-decoding Pump.fun's bonding-curve account
  layout without a verified spec, which `launchpad/detector.py` already
  declines to do for the exact same reason (spec section 101). A tracked
  wallet's own trade — including an auto-discovered dev's own buy of their
  freshly-launched token — sidesteps that without inventing a number. This
  is a deliberate, documented scope limit, not an oversight; a live
  bonding-curve price read is a natural fast-follow once its account layout
  is verified against current docs.
- `CreatorExitRule`: closes a position the moment the token's own creator
  address sells that same mint, priced from that SELL's own observed rate.
  No other exit path exists yet.
- `strategy/rules.py` (`should_enter`): risk gate skipping entries into
  tokens whose creator's *combined* dev-risk assessment (Phase 4) is HIGH —
  same "never a single-signal verdict" discipline as `dev/patterns.py`, since
  it gates on the already-corroborated `overall_severity`, not a raw signal.
  Plus a max-open-positions gate and a duplicate-position guard.
- `paper_positions` table + `/strategy status|positions|pnl`: MODE=PAPER is
  the only mode that exists through this phase — `StrategyConfig` has no
  live/execution field at all, not even a disabled one; that's Phase 8.
- **Bug found via these tests, fixed project-wide**: plain SQLAlchemy
  `Numeric` on SQLite round-trips a `Decimal` through binary floating point
  (`Decimal("0.1")` came back as `Decimal("0.100000000000000006")`) — a real
  precision bug, not a test artifact, since `DEFAULT_SQLITE_URL` in
  `bot_main.py` is a real fallback deployment target. Fixed with
  `db/types.py`'s `ExactNumeric` (stores the exact decimal string on SQLite,
  native `NUMERIC` — already exact — everywhere else) and applied to every
  monetary/token-amount column in `db/models.py`, not just the new
  `paper_positions` ones.

Not validated against live mainnet (same constraint as prior phases). No
backtest exists yet to validate these thresholds/PnL logic against
historical data — that's Phase 7.

## Phase 7 — Backtest — **done**

Spec sections 41–47, 82–83, 91–94, 134–136.

- `backtest/replay.py` (`ReplayEngine`): runs `strategy/engine.py`'s exact
  live `StrategyEngine` against already-persisted history — not a separate
  backtest-only reimplementation, so a strategy that performs well in
  backtest is provably the same code path that runs live. `ReplayEvent`s are
  always sorted into chronological order before processing, regardless of
  the order they're handed in, and applied one at a time to an isolated
  scratch database that starts empty. Speed multiplier (1x/10x/100x/1000x):
  optional pacing between events (`real_gap / multiplier`, capped at 5s/step)
  — off by default, since nothing watches a replay over wall-clock time yet.
- **No look-ahead, enforced by construction**: a Token/TokenTrade row only
  exists in the scratch database once its own event has actually been
  replayed, so a strategy decision at time T structurally cannot see
  anything that only happened after T — there's no future data sitting in
  the database to accidentally query. Proven directly in
  `test_backtest_replay.py`: 9 more launches from the same creator, placed
  *earlier in the input list* than an early buy but with genuinely later
  timestamps, do not block that buy's entry (they would, if visible early —
  a paired test confirms the same 9 launches placed genuinely first *do*
  block it, so this isn't a threshold that never fires).
- `backtest/source.py`: builds the replay's event feed from this
  deployment's own recorded `tokens`/`token_trades` history — never a
  separately-fabricated dataset.
- `backtest/metrics.py`: win rate, total PnL, max drawdown (from a
  chronological running-equity curve), average hold time — computed only
  from real closed `PaperPosition` rows.
- `backtest/service.py` (`BacktestService`): provisions a fresh scratch
  database per run/per compared config, so a backtest can never mutate live
  paper-trading state and live state can never leak look-ahead into a
  backtest. `compare()` replays the identical historical feed through
  multiple `StrategyConfig`s (spec's "strategy comparison / parameter
  optimization").
- `/backtest run [position_size_sol] [max_open_positions] [skip_high_risk_creators]`.
- **Fee/slippage simulation, explicitly scoped out, not silently assumed
  zero**: entry/exit prices are always a real observed trade's own rate (see
  Phase 6), so whatever slippage that real trade actually experienced is
  already baked in — there's nothing extra to simulate on top of an already-
  real number. Transaction fees are a genuine gap: `DecodedTransaction`
  already carries a real `fee_lamports` per transaction, but it isn't
  threaded through `NormalizedTrade`/`TokenTrade` yet, so backtest PnL
  doesn't subtract it. See `backtest/metrics.py`'s docstring.

Not validated against live mainnet (same constraint as prior phases) and,
because no live tracking has run against real mainnet data from within this
sandbox, there is no real historical data yet for `/backtest run` to
actually replay — it's exercised in tests against synthetic-but-realistic
seeded history, the same honesty posture as every other phase's fixtures.

## Phase 8 — Optional execution adapter — **done**

Spec sections 50–53, 95–98. Built last, after the detection engine and
paper trading (Phases 1–7) were validated through 200+ tests — not
alongside them.

- `execution/base.py` (`ExecutionProvider`): `StrategyEngine` now opens and
  closes positions through an injected provider instead of writing to the
  database directly. Defaults to `PaperExecutionProvider` when none is
  given, so every Phase 6-7 call site — and every one of their tests — kept
  working completely unchanged; this is the actual proof that the
  abstraction was inserted at the right seam.
- `execution/paper.py` (`PaperExecutionProvider`): a pure extraction of the
  simulated-fill logic that used to live inline in `strategy/engine.py` —
  no behavior change. The only provider `bot_main.py` ever constructs.
- `execution/manual.py` (`ManualExecutionProvider`): spec section 95-98's
  "manual confirmation before any real order," as a confirmation gate
  wrapped around another provider. No Discord UI (an embed with buttons, a
  timeout) is wired to its `confirm` callback in this repository — nothing
  here constructs a provider that would need gating, so building that UI is
  left for whoever actually enables live execution, not bundled in
  speculatively.
- `execution/live.py` (`LiveExecutionProvider`): the only code path that can
  ever submit a real transaction, and it's unreachable through
  `bot_main.py` as this repository stands. Three structural (not just
  configured) guarantees: **disabled by default**
  (`LiveExecutionConfig.enabled = False`); **never touches a private key** —
  submission goes through an externally-injected `Signer` Protocol this
  repository ships zero implementations of, permanently (see the module's
  own docstring); **hard limits checked before every signer call** — max
  trade size, a trailing-24h realized-loss cap (queried from real closed
  positions, never estimated), max open positions. Two spec-named limits
  (slippage ceiling, minimum liquidity) are accepted as config fields for
  shape-completeness but not enforced — this codebase has no live price
  feed or DEX liquidity read to check them against, the same documented gap
  `strategy/engine.py` already applies to entry pricing; not silently
  ignored, the config fields' own docstrings say so.
- **Bugs found via these tests, fixed project-wide**: a sibling of Phase 6's
  `ExactNumeric` bug — plain `DateTime(timezone=True)` also loses tzinfo
  through SQLite, surfaced the moment live-execution's loss-limit check
  compared a DB-read timestamp against a live `utc_now()`. Fixed with
  `db/types.py`'s `UTCDateTime`, applied to every timestamp column in
  `db/models.py`. See `docs/ARCHITECTURE.md`'s "Type fidelity on SQLite".

No private key is ever accepted through Discord, `.env`, the database, or
logs — not a runtime check, a structural fact: there is no code path in this
repository that reads, derives, or stores one.

## Phase 9 — Top-trader / insider discovery — **done**

Added on request after the original 154-section spec and its mandatory
Phase 1-8 build order above. Two scope questions were resolved with the
user via a direct clarifying question before building, rather than guessed:
**Solana only** (not multi-chain — DexScreener is discovery-only, every
transaction is still decoded through this project's existing Solana stack),
and **a bounded recent window** (not genuine all-time history). See
`ARCHITECTURE.md`'s "Top-trader / insider discovery" for the full design
rationale.

- `discovery/dexscreener.py` (`DexScreenerClient`) + `discovery/trending.py`
  (`find_trending_solana_pairs`): trending-token discovery via DexScreener's
  public search/tokens endpoints (no API key). No dedicated trending
  endpoint exists, so this derives one (search broadly, filter to Solana +
  a liquidity floor, sort by 24h volume). Schema cross-referenced from two
  independent secondary sources, not a live response — both
  `api.dexscreener.com` and `docs.dexscreener.com` are unreachable from this
  project's development sandbox; defensive `Optional`/`extra="ignore"`
  parsing throughout so a schema drift degrades gracefully.
- `traders/backfill.py`: `backfill_mint_trades()` fetches a mint's recent
  signatures and classifies each transaction from *its own signer's*
  perspective (`classify(tx, tx.signer)`) rather than a pre-tracked wallet —
  the one new decoding idea this phase needed, and the decoder/classifier
  stack was already general enough to support it unmodified.
  `backfill_wallet_funders()` reuses the same pattern to find who sent a
  wallet SOL recently. Both bounded (`DEFAULT_MINT_BACKFILL_LIMIT = 300`,
  `DEFAULT_WALLET_FUNDER_BACKFILL_LIMIT = 50`), both built on the existing
  `TransactionProvider` interface and `SolanaRpcHttpClient`'s own
  concurrency/retry handling — no new rate-limiting code.
- `traders/stats.py` (`compute_trader_stats`): per-wallet average-cost-basis
  PnL and win rate over a mint's backfilled trades. A SELL whose matching
  BUY predates the backfill window has no known cost basis — excluded from
  PnL/win-rate rather than guessed, tracked in
  `trades_with_unknown_cost_basis` so a partial-window result is never
  presented as complete.
- `traders/insiders.py` (`detect_insider_signals`): correlates top traders'
  SOL funding sources against the token's creator and against each other,
  reusing `graph/analysis.py`'s funder-correlation functions unmodified
  over a freshly-built in-memory graph (not this bot's persisted activity —
  the point is reasoning about wallets nobody has tracked before). Signals
  are always hedged — "POSSIBLE INSIDER" / "POSSIBLE SIDE WALLET" — the
  same spec section 62 discipline `dev/patterns.py` already applies to
  dev-risk patterns, reused here for a different signal type.
- `traders/service.py` (`TraderAnalysisService`): orchestrates backfill +
  stats + creator resolution + insider signals into one
  `TokenAnalysisReport`. Creator resolution checks this bot's own `tokens`
  table first, then falls back to a *capped* backward walk over the mint's
  signature history looking for its creation transaction
  (`MAX_CREATOR_LOOKUP_PAGES = 3` pages of 1000 signatures) — an old/active
  mint whose creation falls outside that cap degrades to `creator=None`
  rather than an unbounded historical walk.
- `/token trending` and `/token traders <mint>`: `TraderCommandService`
  (`discord_bot/services.py`) formats a trending list and a top-trader
  leaderboard with inline insider-signal warnings; both commands defer
  their Discord response since a real backfill can exceed the 3-second
  initial-response window (same pattern as `/backtest run`).
- **Bug found via this phase's tests, fixed at the source**:
  `decoder/classifier.py`'s balance-delta TRANSFER classification never
  populated `NormalizedActivity.counterparty` — latent since Phase 2, and
  silently affecting Phase 5's graph `FUNDED`/`TRANSFERRED` edges too, since
  every prior test built `NormalizedActivity` by hand rather than running a
  real transaction through `classify()`. `backfill_wallet_funders()` was
  the first real caller to depend on it and surfaced the gap immediately.
  Fixed with `_find_transfer_counterparty()`, reading the RPC's own
  already-parsed transfer instructions rather than inferring the
  counterparty — consistent with "read what's already parsed" (see
  `ARCHITECTURE.md`'s "Why balance deltas"). Regression tests added to
  `test_classifier.py`.
- 43 new tests (272 total), ruff clean, mypy clean.

Not validated against live mainnet or a live Discord connection (same
constraint as every prior phase). Additionally, and unlike every other
external integration in this codebase, `discovery/dexscreener.py` has not
been smoke-tested against a real HTTP response at all — see
`API_MATRIX.md`'s DEX Screener row before relying on it in production.

## Phase 10 — Runners and wallets on any EVM chain (1.0) — **done**

The radar described in `ARCHITECTURE.md`, its command line (`snipe-rugg`), and
`/radar` in the bot. SQLite by default, PostgreSQL if asked for, no Redis.

The Solana engine was also checked against real mainnet transactions for the first
time, which earlier phases said had not been done. Fixed as a result:

- most real trades of tracked wallets failed to be saved (13 of 19 in a sample);
- a wallet's trade was dropped when the launch feed had seen it first;
- gap recovery after a reconnection recovered nothing;
- version-1 transactions were refused by the node (6 of 25 in a sample);
- most real swaps were not recognised as purchases or sales (16 of 19);
- a graduation was announced as a new launch; one purchase could alert four times;
- `/token trending` returned fake "SOL" tokens; it now ranks promoted tokens by the
  volume of the last hour;
- HTTP addresses containing an API key were written to the logs.

Known gaps: the bot was never run against a real Discord server from here, the Docker
image was never built here, and win rates on Solana are per token only.

## Phase 11 — A window and an installer (1.1) — **done**

`Installer.bat`, `Snipe-Rugg.bat` and `snipe-rugg app` (see "The window" in
`ARCHITECTURE.md`). An announced token is now followed up: x2, x5, x10… since the
alert, and withdrawn liquidity, each told once.

Known gaps: Solana isn't in the window; the installer isn't signed, so Windows may
warn before running it; it was only run on GitHub's Windows machines.
