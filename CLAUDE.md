# TradingOS AI — Project Instructions

This file is read automatically every session. It is the persistent
instruction layer described in `TradingOS-Engineering-Spec-and-Prompts.md`
Section 21, adapted to the architecture that **actually exists here** —
not the idealized one in the spec. Where the two differ, this file wins,
because it is kept in sync with the code.

Supporting long-term context lives in `docs/`. Read the relevant file
before working in a domain.

---

## Mission

An autonomous AI trading platform that continuously analyzes markets,
makes explainable decisions, preserves capital through rigorous risk
management, learns from validated experience, and operates under
human-defined governance.

## Core principles

1. Capital preservation
2. Explainability
3. Reliability
4. Continuous learning
5. Safety
6. Modularity
7. Scalability
8. Research-driven
9. Risk first
10. Evidence-based

## Primary objective

Seek long-term, risk-adjusted capital growth through disciplined trading.

**Do NOT optimize for a guaranteed return multiple** (e.g. "turn $X into
$Y"). That is a financial outcome, not an engineering requirement, and
encoding it as a hard objective pushes the system toward unsafe
risk-taking. A `capital-target` Mission exists so a user can *state* such
a goal and track progress toward it, and it deliberately has no deadline
and only ever produces advisory caution notes — never a hard rule, never
a sizing override. Keep it that way.

---

## What this codebase actually is

A **single-process Next.js 14 app** (App Router, React 18, TypeScript,
Tailwind). Not microservices. Not an event bus. State lives in React
context providers under `components/`; pure logic lives in `lib/`;
persistence is JSON files under `.data/` via `lib/*.server.ts`, plus
`localStorage` for client state.

The spec describes an event-driven microservice org chart (CEO AI → CIO
AI → CRO AI → …). **That is a description of responsibilities, not a
deployment topology to build.** Those responsibilities are already
implemented as modules. Do not rebuild them as separate services — the
spec's own Master Prompt says "Do NOT rebuild existing systems. Reuse
existing modules."

### Two data stores, both real — do not "consolidate" them

This used to say `db/schema.sql` was a future migration target that nothing
read. **That is no longer true**, and believing it leads directly to
reading the wrong book:

- **Postgres** is live and authoritative for the **backend agent**.
  `backend/core/db.py:init_db()` runs at startup and applies
  `db/schema.sql` (31 tables). The agent's fills, decisions, reflections
  and risk events all land there — thousands of rows. `asyncpg`,
  `DATABASE_URL` in `.env`, and LangGraph's `AsyncPostgresSaver`
  checkpointer.
- **JSON under `.data/`** is authoritative for the **browser**: manual
  paper trades, watchlist, client config, via `lib/*.server.ts` and the
  Next `/api/*` routes.

These are two different actors, not a duplication. `/api/catalog/orders`
returns a `source` field naming which one answered, because a page that
shows one book under a heading implying the other is the failure this
split has already caused once.

**`schema.sql` must stay idempotent** (`CREATE ... IF NOT EXISTS`, seed
`INSERT ... ON CONFLICT DO NOTHING`). `init_db` applies it on *every*
startup. It used to apply it only when the `trades` table was absent,
which meant `execution_quality` — added to the schema later — was never
created, and every write to it failed after the order had already
reached the exchange.

**Positions are persisted — and NOT in the `positions` table.**

This used to read "nothing writes to the `positions` table, put the
backend's book there." **That instruction was wrong and following it
would have corrupted both books.**
`lib/portfolioStore.server.ts::saveBook` writes `positions` — with a
`DELETE FROM positions` that replaces the *browser's* whole book, because
"absent from the payload" is how the browser expresses a close. A second
writer there means the operator's next save deletes every position the
agent holds, and the agent's next write resurrects a position the
operator just closed. Same two-actors-two-books rule as above, one level
down.

So the backend owns three of its own tables (`db/schema.sql` SECTION 3b):

- `monitored_positions` — the **live stop-loss watch list**, written by
  `PositionMonitorAgent` after every change and reloaded by `restore()`
  from `backend/main.py`'s lifespan. This is the safety-critical one.
  Rows are **deleted on close**: the table answers "what must be watched
  right now?", and closed history already lives in `trades` /
  `decisions` / `reflections`.
- `agent_positions` / `agent_paper_account` — the backend paper book,
  written through by `backend/services/portfolio_store.py` and reloaded
  by `load_portfolio()`.

`tests/test_post_trade_chain.py`'s two gap tests were **inverted, not
deleted**, and keep their original reasoning; the round-trip coverage is
`tests/test_position_persistence.py`.

**What this still does not fix:** nothing watches while the process is
**down**. Restore narrows the window from "forever, silently" to "the
length of the restart, and we know what we were holding". Only a resting
stop order at the exchange closes it, and `execution_agent` says plainly
that it does not place one. Do not let a docstring here start implying
otherwise.

Two conventions this cost a real bug to learn:
- `monitored_positions.opened_at` is `timestamptz`, so asyncpg returns an
  **aware** datetime while the whole codebase is naive-UTC
  (`utcnow()`). `position_store._as_naive_utc` converts at the storage
  boundary. Without it `_close`'s `held = utcnow() - opened_at` raised
  *after* the exchange had already filled the close, so the position
  never left the watch list and was re-closed on every tick.
- Persist **before** publishing `POSITION_CLOSED`, not after.

### The browser talks ONLY to Next.js. Never to FastAPI, never to an exchange.

```
Browser --https--> Vercel (Next) --http--> FastAPI --> Binance / Yahoo / news / LLM
        same-origin              server-to-server
```

Two independent constraints force this and **either one alone is
sufficient**, so do not "simplify" it away:

1. **Vercel's region is refused by Binance.** A route handler runs in a
   Vercel-chosen region; from a US one, Binance returns `451 Unavailable
   For Legal Reasons`. No retry, key or header fixes it — the caller's
   *location* is refused. Every third-party market call therefore lives
   in `backend/api/marketdata.py` and the Next route is a thin proxy.
2. **Mixed content.** The site is https and the backend has no TLS
   certificate. A browser on an https page refuses `http://` and `ws://`
   outright. It is a browser policy — no CORS header or fetch option
   permits it, and a WebSocket cannot be proxied through a Vercel
   serverless function.

That second one had broken far more than the market data: 18 pages via
`useBackend`, pause/resume, the live-trading toggle, the Polymarket
panel and **the emergency stop** were all firing requests the browser
discarded, with no error anyone would find.

Consequences to respect:

- `backendUrl()` is now **`serverOnlyBackendUrl()`**, so a browser-side
  call is a compile error rather than a silently blocked request.
  Components use `backendProxyPath()`; `app/api/backend/[...path]/route.ts`
  forwards anything to the backend and attaches `TRADES_API_KEY`
  server-side, so the browser never holds the secret.
- **There are no WebSockets in the frontend.** Live prices and agent
  events are polled (`/api/ticks`, `/api/agent-events`, 2s). Only the
  last hop is polled — the backend still holds a real-time Binance
  socket and a cursor-based event buffer. The backend's WS endpoints are
  kept for direct/local clients and are the transport to return to once
  the backend has TLS. See `docs/DEPLOYMENT_NETWORKING.md`.
- `/api/marketdata/*` is the DASHBOARD's spot data. `/api/market/*` is
  the AGENT's ccxt **futures** view. They look interchangeable and are
  not — pointing one at the other silently swaps the market.
- **The operator's exchange path moved too**, to
  `backend/api/operator_exchange.py` at `/api/operator/exchange`. Read
  its docstring before touching it — it is the only HTTP route in the
  system that places a real order.
  `backend/api/exchange.py` stays read-only and its warning still
  stands; the order route is a **separate module** so nobody finds order
  placement while reading the read-only one. Two planes:
  the AGENT's (Supervisor → CRO → `TAR_APPROVED` → ExecutionAgent,
  `LIVE_TRADING`-gated, risk-checked, unreachable over HTTP) and the
  OPERATOR's (a human's own keys, per request, unsupervised by
  invariant 1). What makes the second acceptable: write auth on every
  route, credentials never stored, no kernel/bus registration, listed in
  `FORBIDDEN_IMPORTS`, and every order persisted as
  `origin_tag='manual-click'`. `tests/test_api_surface.py` asserts the
  separation and the auth — if a route there loses its auth dependency,
  that test fails, and it is the most important assertion in the file.

### Provider tree matters

`app/layout.tsx` nests providers in a specific order, and React context
only flows **downward**. This has real consequences that have already
bitten:

- `components/Supervisor.tsx` sits **above** `AppStateProvider`, so it
  **cannot** call `useAppState()`. Config it needs (risk limits, real
  starting capital, second-opinion model) lives in
  `components/TradingControls.tsx`, which is mounted above it precisely
  for this reason.
- `components/AutonomousTrader.tsx` sits **below** `AgentProvider`
  because it calls `startAgent()`.
- Memory/Reflection data cannot currently reach `Supervisor.tsx` for this
  same structural reason. That is a known, documented gap — see
  `docs/07_MEMORY_SYSTEM.md`. Do not "fix" it by restructuring the tree
  without checking every provider's dependencies first.

Before adding a provider, work out where it must sit and say so in a
comment.

### The ref-in-interval pattern

Any provider running a `setInterval` created once (e.g.
`useEffect(..., [hydrated])`) must read live values through refs
refreshed every render, never by closing over state directly. Otherwise
it permanently reads mount-time values. See `components/Agent.tsx`'s
`ticksRef`/`getCandlesRef` and copy that pattern.

---

### The bus delivers an event to EVERYONE before the events it causes

`MessageBus.publish` queues a publish made while a delivery is in flight, rather
than recursing into it. That ordering is load-bearing, not tidiness.

It used to deliver inline, so a subscriber publishing from inside its own handler
ran that nested delivery to completion before the OUTER event reached the
subscribers behind it. `main.py` builds `ExecutionAgent` before
`PositionMonitorAgent`, so on every single approved trade:

```
publish(TAR_APPROVED)
  -> ExecutionAgent      fills, publishes ORDER_FILLED inline
       -> PositionMonitor sees the FILL with an empty pending map
       -> "UNPROTECTED POSITION ... will NOT be monitored"
  -> PositionMonitor     finally receives TAR_APPROVED. Too late.
```

Every position opened was recorded unprotected, no stop was enforceable on any
of them, and the position never entered the watch list — which is also why the
paper book and `/positions` stayed empty while the event log showed a completed
fill.

Do NOT "fix" a future instance of this by reordering construction in `main.py`.
That works until the next reorder and no test can see it. `tests/test_bus_delivery_order.py`
and the two ordering tests in `tests/test_post_trade_chain.py` pin it; all three
fail against inline delivery, which was verified by reverting.

One consequence to know: node events reach the buffer a beat AFTER the HTTP
response that triggered the run. Nothing is lost — a poll issued in the same
millisecond as the response will just miss them, which cost an hour of chasing a
non-bug.

### The specialists have real feeds now

`orderflow`, `liquidity` and `news` used to be hardcoded `available=False` with
reasons saying no depth/tape/news feed was subscribed. Those reasons were true of
the GRAPH and false of the SYSTEM — `api/marketdata.py` had been serving Binance
`/api/v3/depth`, `/api/v3/aggTrades` and four RSS feeds to the dashboard the whole
time.

That was not one missing opinion. `run_debate` scales its verdict by COVERAGE, and
those two directional specialists carry 3.0 of 7.0 weight, so coverage was pinned
at **0.57** and every decision the agent ever made was multiplied by it. Live runs
landed on 0.159, 0.181, 0.196 against a 0.18 minimum — whether the agent traded at
all was decided by rounding. Coverage is now 1.0.

The fetch happens in `validate_market_data` (the single fetch point, Section 39.4)
and lands on `MarketSnapshot`; the specialists are pure readers. Do not move the
fetch into a specialist — a node that fetches its own data is not replay-safe, so
a resumed checkpoint would reason over a different order book than the original run.

Math lives in `algorithms/microstructure.py` and `algorithms/news_sentiment.py`,
both with stated confidence ceilings: a seconds-long tape cannot carry full
conviction about an hours-long position, and a keyword lexicon is not comprehension.

### Reasoning models bill their scratchpad against `max_tokens`

Every model this project is pointed at returns `reasoning_content` alongside
`content`, and the thinking is charged first. A node asking for 400 tokens because
it wants three sentences got `finish_reason="length"`, a full scratchpad and an
EMPTY answer — a 200 OK that reads as "the model had nothing to say".

Call sites pass `request_budget(n)` from `backend/llm/provider.py`, which adds
headroom for the scratchpad on top of the answer length. Do not pass a bare answer
length, and do not make `complete()` add the headroom invisibly — `max_tokens`
must keep meaning `max_tokens` at the call site.

Timeouts are PER TIER for the same class of reason. Measured on this account:
`openai/gpt-oss-120b` 1.4s, `gpt-oss-20b` 2.6s, `moonshotai/kimi-k3` **68-85s**.
The old single 90s ceiling made kimi-k3 lose the race on every real prompt, and
every LLM node reported itself unavailable — which reads from outside as "the
agent ignores the model".

### "Empty result" and "the call failed" are different, and conflating them kills retries

`ExchangeClient.fetch_usdt_perpetual_prices` returned `{}` for BOTH, so
`market_data.fetch_prices`'s retry loop — which retries on exception — was dead
code, because the callee swallowed every exception. A transient ccxt failure
(`'str' object has no attribute 'keys'`, seen live when Binance returns a
non-JSON body) was reported as:

    Price refresh produced no usable symbols ... is now STALE

which describes a symbol-FILTER mismatch and sends you to the wrong file. It now
returns `None` for a failed call and `{}` for "answered, matched nothing"; only
the first is retried. `tests/test_price_cache.py` pins both halves.

### The Research Agent read a key that never existed

`scan_market` did `mtf.get("overall", "Mixed")`, but
`run_multi_timeframe_analysis` sets `features["multi_tf_trend"]`. The default was
therefore always taken, `trend` was permanently `"Mixed"`, and both branches that
set a setup were unreachable — the agent had never discovered a single setup, and
said so in a line that reads like a market observation:
*"Research Agent failed to find any setups."* With the key corrected the same five
symbols immediately produced three "Strong Short Setup" rows.

It now defaults to `"Unknown"` with a warning rather than `"Mixed"`, because
"Mixed" is a real verdict this analysis returns and defaulting to it is what let
the bug hide. The scan also goes through `services/upstream.fetch_json` now: it
previously had `if resp.status_code == 200:` with no `else`, so a 451 or 429 fell
through to `return []` with no log at all, and its one error line printed as
`"Error scanning market: "` because several httpx exceptions stringify to empty.
Both appeared in the live log. `tests/test_research_scan.py` covers all of it.

### The test suite must not read the operator's real LLM config

`tests/conftest.py` clears `LLM_*` / `OPENAI_API_KEY` for every test. Before that,
tests asserting "no provider is configured" passed because nothing WAS configured,
not because they had isolated anything — and the moment a real key went into
`.env` two of them started issuing live HTTP requests. Only the network guard
caught it.

### `get_position_monitor()` and `get_execution_agent()` are singletons NOW

Both used to `return Agent()` — a new, empty object on every call — while
`main.py` built one at startup, subscribed it to the bus and treated it as the
system's book. Every other caller got a different object, and two things broke
silently:

* `GET /api/graphs/positions`, whose docstring calls the monitor "the single
  source of truth on what is open", constructed a fresh empty monitor and
  returned `count: 0` FOREVER. The positions view was not showing an empty book;
  it was showing a different book that could never fill.
* `ExecutionAgent._last_prices` fills from TICK_RECEIVED, so a fresh instance had
  seen no ticks and refused every simulated fill with "no observed price for X
  yet" — which reads as a market-data fault.

`reset_position_monitor()` / `reset_execution_agent()` exist for tests, and
`tests/conftest.py` calls both around every test so one test's open positions
cannot become the next one's starting book.

### `simulation_mode` is a property, read at call time

`ExecutionAgent.simulation_mode` was assigned once in `__init__` from
`settings.LIVE_TRADING`, while `config.set_live_trading`'s docstring claimed the
opposite ("reads it at call time, so the next trade attempt sees the new value").
`main.py` builds the agent once, so the mode was frozen at process start and the
Settings-page toggle changed nothing:

    OFF -> ON   orders keep being simulated; the operator believes they hold
                positions that do not exist.
    ON -> OFF   the operator disables live trading, is told it worked, and REAL
                ORDERS KEEP BEING PLACED until a restart.

A safety control that reports success while doing nothing is worse than none.
An explicit `simulation_mode=` argument still pins the value for the life of the
agent — the backtest engine depends on that and must never follow a mid-run
toggle. `tests/test_live_trading_toggle.py` pins both directions and the override.

### The pipeline view is SEEDED from the last run, not just the live stream

`lib/realtime/usePipeline.ts`. The event stream is a catch-up feed: it opens with
no cursor and the backend deliberately answers that with the head and NO backlog,
so a freshly loaded page knows nothing. Every node rendered IDLE under "No graph
node is running" — true, and useless, because the agent may have finished a
23-node cycle seconds earlier. Between cycles, which is most of the time, the
operator's answer to "what is my agent doing?" was a blank pipeline.

It now seeds from `/api/graphs/runs`, which stores each node's duration, what it
wrote and any error, and the live stream overrides it per node. `source` and
`ageSeconds` are surfaced so a finished run is never rendered as one in progress.

**The run query MUST filter by graph.** The monitoring graph runs once per tick
per open position, so an unfiltered `limit=1` returns a `position_monitoring`
trace essentially always — twelve nodes whose names do not appear in Graph 2, so
nothing matched and the diagram stayed exactly as empty. `/api/graphs/runs` takes
a `graph` parameter for this.

### The operator's manual trade panel

`components/operator/TradePanel.tsx` -> `backend/api/operator_trade.py`. Paper
trades go to `/api/operator/trade/paper`; with `LIVE_TRADING=true` that route
REFUSES (a Buy pressed in live mode means a real order, and booking a simulated
one instead would leave the operator believing they hold something they do not)
and the panel posts to `/api/operator/exchange/order` with the operator's keys.

`GET /context` answers price, balance, leverage ceiling and instrument rules in
ONE call, and the authenticated balance behind it is cached 30s — a panel that
re-read the balance per keystroke would spend the venue's rate limit on a form
nobody had submitted.

Registration with the stop-loss watcher goes through
`PositionMonitorAgent.track_manual_position`, NOT through synthesised
TAR_APPROVED / ORDER_FILLED events. Publishing those makes the AGENT's executor
place a second order, its fill consumes the pending entry, and the hand-published
one is then logged as an UNPROTECTED POSITION — a false alarm on every manual
trade. A TAR also means "the CRO approved this", and minting one for a human's
click would put a fabricated approval in the audit trail.

### `get_price` reads three caches, and the third was missing

`live_market_data` (agent socket), `ticker_stream` (dashboard socket), then the
polled ccxt cache. Source 2 was not consulted, and for the first stretch after
startup 1 and 3 are both empty while 2 is already ticking — so a graph run in
that window aborted at `data_validation` with "no live price for BTC/USDT (feed
returned 0.0)" while `/api/marketdata/ticks` served a price for the same symbol
at the same moment. `price_for` refuses a tick past the stream's staleness
threshold rather than handing back a minutes-old price.

### One `.env`, and the password that was hiding in the second one

There were three. `.env.backup-before-enable` was TRACKED IN GIT and held the
real Postgres password — the only place it existed, so `.env` had the wrong one
and the database had been failing to connect, which is what emptied the
Decisions, History and Learning pages and reset the paper book every boot.
`.env.example` had drifted and documented different variables. Both are gone and
everything is folded into `.env`, which is gitignored.

**That password is still in git history.** Deleting the file does not remove it.

### `/api/chat` runs on NODE, and putting it back on Edge breaks "Ask Agent"

The operator saw one error, on one page:

    Upstream error 403: Direct IP access is not allowed in Vercel's Edge
    environment (hostname: <backend ip>)

That text is written by VERCEL. Its Edge runtime refuses `fetch()` to a bare IP
literal and will only dial a DNS hostname, and `BACKEND_INTERNAL_URL` on this
deployment is `http://<ip>:8000`. The request never reached the backend or the
model provider, so every field an operator would check — API key, model, base
URL, backend health — was fine, and the 403 read as the LLM rejecting the request.

`/api/chat` was the ONLY edge route in the app, which is exactly why chat was the
only broken page while market data, positions and the pipeline all kept working.
A whole-app outage gets found in minutes; one page looked like a chat bug.

The original reason for Edge — that Vercel's Node functions buffer the whole
response — was true of the older Serverless Function model and is not true of
App Router route handlers today; the SSE passthrough is unchanged and still
streams. `lib/chatUpstream.ts` now also DIAGNOSES that 403 by its exact phrase
rather than echoing a hostname, and `lib/chatUpstream.test.ts` fails if the
`runtime` line changes — the bug is invisible in local dev, because `localhost`
is a hostname and edge dials it happily.

### A trade row carrying a `pnl` IS a realized close — the dashboard depended on it

`/api/stats` returned `totalClosedTrades: 0` — every P&L panel, the win rate and
expectancy all blank — on an account whose trade log rendered fine one page over.
`reconstructClosedTrades` had two independent faults with that identical symptom:

  1. **Long-only.** `buy` opened, `sell` closed. This agent trades perpetual
     futures and takes SHORTS, which open on a sell and close on a buy. Every
     short hit the sell branch, found no open state and was skipped by a bare
     `continue`; its closing buy then registered as a brand-new long. Shorts were
     not merely uncounted — they corrupted the running quantity of any long later
     opened on the same symbol.
  2. **It required the opening leg to be in the window.** A close whose open
     predates the log — after any restart, any retention trim, and for every
     position the operator already held — was discarded ENTIRELY, realized P&L
     included. That P&L is authoritative: it was computed at close time against
     the real entry. Discarding it in favour of a pairing walk that failed is
     choosing a reconstruction over a fact.

The rule is now structural, not conventional: the four writers of `trades`
(`execution_agent`, `operator_trade`, `operator_exchange`, `tradeStore.server.ts`)
all insert opening fills with `pnl` ABSENT, and only close paths supply one.
`pnl: 0` is a real break-even close and counts; absent is an open and does not.
The ledger walk survives, demoted from GATE to ENRICHMENT — it supplies hold
time, entry context and direction, and when it fails `paired: false` with
`holdMinutes: null`, never 0. `averageHoldTime` therefore reports a sampleSize
that is NOT `closed.length`.

`TradeLogEntry['originTag']` was also missing `agent-close` and `manual-panel`,
two of the four tags Python actually writes, so real trades grouped under a tag
TypeScript had no name for.

### Volatility history lives in a FRONTEND FILE, capped at 15 — not in Postgres

The obvious home for "volatility history, for learning" is a table, and that is
deliberately not where it is. The volatility node runs on every analysis cycle
AND every monitoring tick per open position — thousands of rows a day, of which
only the few attached to a trade carry a lesson, in a database the operator is
keeping small on purpose.

So: `backend/services/volatility_journal.py` is an in-memory ring (200, cleared
on restart, **write-only with respect to the graph** — nothing reads it back,
which is what keeps `volatility_analysis` replay-safe under Section 39.4), read
through `GET /api/graphs/volatility`. The DURABLE record is
`.data/volatility-history.json` via `lib/volatilityHistoryStore.server.ts`,
capped at `MAX_ENTRIES = 15`, keyed `<runId>:<symbol>`.

Two things that cost real bugs elsewhere and are pinned by tests here:

* The cap is enforced ON WRITE. `pvHistoryStore` does the opposite and says why —
  an equity curve truncated at the front loses the points a drawdown-from-peak
  needs. That reasoning does NOT carry over: a volatility reading is a
  point-in-time observation accumulated into nothing, so trimming on read would
  just let the file grow forever.
* Re-polled readings UPDATE IN PLACE. The ring is polled, so the same reading is
  offered repeatedly; appending would fill all 15 slots with one reading within
  seconds and evict the genuine history.

The backend stamps `time.time()` (seconds) and the frontend renders milliseconds;
`toEntry` converts at the boundary. Without it a reading is stamped ~55 years ago,
sorts last, is evicted immediately, and it reads as the agent having stopped
measuring volatility.

### The pre-execution chain, as actually traced

Graph 2 (`trade_analysis`) is 24 nodes, and a live run visits all of them:

    ... regime_detection -> volatility_analysis -> strategy_scoring
     -> opportunity_detection -> 9 specialists (market, orderflow, liquidity,
        news, funding, portfolio, risk, prediction, event_risk)
     -> debate -> supervisor -> risk_gateway -> external_consultation
     -> trade_thesis_narrative

`external_consultation` was silently OFF: `LLM_CONSULT_PANEL` was unset, so the
node recorded "no panel configured" on every uncertain decision instead of asking
anything. It is now `nvidia`/`openai/gpt-oss-120b` — deliberately NOT kimi-k3,
which is already the reasoning tier, because consulting the same model is one
prior sampled twice and reporting that as a second opinion manufactures
agreement. It stays advisory by CONSTRUCTION: it runs after the Supervisor and
the Risk Gateway, writes only `consultation`, and no gate reads that field.

### The pipeline showed a different coin than the trade being executed

Three causes, all in `lib/realtime/store.ts`, all invisible because the diagram
carried no instrument label at all.

1. **The live node map was shared by every graph.** `route()` discarded `graph`,
   `run_id` and `symbol` — which the backend has always sent — and merged every
   node event into one flat `nodes` map keyed by node NAME. `position_monitoring`
   and `trade_analysis` **share six node names** (`memory_loader`,
   `data_validation`, `feature_generation`, `market_analysis`,
   `regime_detection`, `market_state`), and monitoring runs once per tick per
   open position. So a monitoring tick on BTC constantly overwrote those six
   entries mid-cycle, and a decision run on SOL rendered half from another coin.
2. **Nothing reset the map between runs.** A finished cycle's nodes stayed and
   mixed with the next one's — two cycles displayed as one pipeline, with the
   stale half indistinguishable from the live half.
3. **The seed was not filtered by symbol.** `usePipeline` asked for "the most
   recent `trade_analysis` run", whatever instrument that was.

State is now `graphRuns: Record<graph, GraphRunState>`; a new `runId` within a
graph REPLACES that graph's node map rather than merging; `/api/graphs/runs`
takes a `symbol` filter; `usePipeline(graph, { symbol })` pins the view, and the
four pages that render a pipeline pin it to the running session's coin via
`useActiveSessionSymbol()`. `pipelineSourceLabel` now names the symbol in EVERY
branch, so an unpinned view is readable rather than merely ambiguous, and the
dashboard flags "(not your session)" when they differ.

`mergeNodeStates` takes `NodeDisplayState` (status/detail/duration) rather than
the full `GraphNodeState`: a replayed trace and a selected historical run have no
run identity to offer, and demanding it would have them invent placeholders.

Four tests in `lib/realtime/store.test.ts` pin the reducer.

### A session's start and target are ACCOUNT amounts, not coin prices

"$2 into $5" is a statement about the WALLET. The session ends when the account
reaches the target, whatever the coin is worth then. A price target would say
nothing about how much was staked, so the same move could double the account or
barely touch it.

Where the starting figure comes from differs by book, deliberately:

- **paper** — the operator types it, and `set_paper_starting_amount` WRITES it to
  the paper book's cash. Recording 2.00 on the session while the book held 10,000
  would leave every downstream number about the 10,000: the Risk Gateway sizes a
  percentage of ten thousand, one position exceeds the whole notional stake, and
  the progress bar barely moves. It is REFUSED while paper positions are open —
  rewriting cash underneath a position leaves equity that is part old-basis and
  part new.
- **real** — `real_account_balance()` reads free USDT from the exchange and it is
  NOT typeable. A typed figure would be the denominator of every percentage the
  session reports while the venue held a different number. Cached 30s because
  `/api/session` is polled every 5s and the balance only moves on a fill; `None`
  never `0.0` when unreadable, because "no money" and "could not ask" are
  different facts.

`current_equity('real')` now falls back to that balance. It used to return None
forever — the local store has never held a real cash figure — so a real session
was unstartable and the panel said "equity is not measurable" indefinitely.

`target_equity` still reaches only the stop check. `tests/test_session_amounts.py`
asserts that structurally by scanning the module's own source.

### Truncating the book's tables on a RUNNING backend does nothing

The operator reset their database, and the dashboard still read "Open positions:
1". That is the expected outcome, not a bug in the reset:

* `portfolio_store` keeps the book in a module-level `_portfolio` dict, and
  `_persist()` REPLACES `agent_paper_account` / `agent_positions` from memory
  after every write. The deleted position is back on the next fill.
* `PositionMonitorAgent` keeps the watch list in `self._open`, and
  `save_watch_list` is a `DELETE` + re-`INSERT` of everything it is holding.

So a reset has to clear MEMORY first and let it persist down to empty. That is
`POST /api/admin/reset-paper` (`clear_all` on the monitor, then
`update_portfolio`). Doing it by hand works only if the backend is stopped, or
restarted afterwards so `load_portfolio()` re-reads the empty tables.

**It refuses while `LIVE_TRADING` is on, and that refusal is the most important
line in the route.** `clear_all` stops watching without closing anything — right
when the whole book is being discarded, catastrophic when the position is real and
still open at the venue with nothing enforcing its stop. The check runs before
anything is cleared. Decisions, reflections, traces and volatility history are
deliberately untouched: they are the record of how the book reached the state
being reset.

### The venue layer: Binance and Bybit, and the four things that were missing

`backend/services/venue.py` replaced a hardcoded `ccxt.binance(...)` that sent
market orders carrying nothing but a `clientOrderId`. Enough to open a position;
not enough to trade real money. Each of these is a way to lose money, not a rough
edge:

1. **Leverage was never set on the venue.** The Risk Gateway sized for the
   operator's chosen leverage; the exchange used whatever its UI was last set to.
   `ensure_leverage` now runs before every entry and a refusal ABORTS the trade —
   filling at a leverage we know is wrong is trading on a false number.
2. **Closes had no `reduceOnly`.** A close was just an opposite-side order, and
   any surplus over the live size OPENS a position the other way.
3. **Sizes were not rounded to the venue's filters.** A size below the minimum is
   REFUSED, never rounded up — bumping up would stake more than any gate approved.
4. **Nothing compared the local book to the venue's.** See reconciliation below.

**Two clients, and the split is load-bearing.** `public` carries no credentials
and serves all tickers, candles and market metadata; only balance, positions,
leverage and orders use `private`. The key's rate budget is what places orders,
and spending it on price polls throttles the request that matters.

**The parameter matrix is where the venues genuinely disagree** and is centralised
in `_order_params` so no call site can get half of it right:

    Binance one-way : reduceOnly, no positionSide
    Binance hedge   : positionSide — and NO reduceOnly (Binance REJECTS it)
    Bybit  one-way  : positionIdx 0 + reduceOnly
    Bybit  hedge    : positionIdx 1/2, acting on the leg OPPOSITE the order side
    Bybit idempotency key is `orderLinkId`; `clientOrderId` is ignored

Getting the hedge close backwards does not error — it opens a second position on
the other leg. `EXCHANGE_ID` selects the venue; credentials are per-venue
(`BINANCE_*` / `BYBIT_*`) because these are different accounts holding different
money.

### The stop-loss now RESTS AT THE VENUE

CLAUDE.md used to say plainly that nothing watches while the process is down, and
that only a resting stop order closes that window. It exists now.

`PositionMonitorAgent._place_resting_stop` places a reduce-only stop-market at the
venue on every REAL fill (paper gets none — there is no venue order behind a
simulated fill). Three properties, each pinned by `tests/test_resting_stop.py`:

* **Placed on the EXIT side.** A long's stop sells. On the entry side it would add
  to the position at the stop rather than close it.
* **Tightening CANCELS then places** — never the reverse. Two live reduce-only
  stops means the second, after the first fires and flattens, is an order to OPEN
  the opposite position. A brief gap with no stop is recoverable; that is not.
* **Cancelled when the position closes.** A stop left resting on a flat account is
  an order to open a reversed position the next time price touches it. A failed
  cancel is CRITICAL and KEEPS the id — it is the only handle on that order.

`monitored_positions.stop_order_id` persists it, so a restart can still cancel the
stop this process left behind.

A refused stop does NOT reject the position: it is already open and the money has
moved, so refusing to track it would leave it open AND unwatched. It logs CRITICAL
instead, because the operator is then relying on this process staying up.

**THE TAKE-PROFIT RESTS TOO, as the mirror of the stop.**
`_place_resting_tp` -> `Venue.place_take_profit` places a reduce-only take-profit
beside the stop on every real fill (`monitored_positions.tp_order_id` persists it,
and both legs are cancelled on close). Without it, a favourable move that reaches
the target while the process is restarting is simply MISSED — the position rides
back through it and the monitor, once alive, has a smaller or negative unrealised
to act on. The TP makes the target as durable as the stop.

Two asymmetries with the stop are deliberate:
  * A REFUSED TP is a WARNING, not CRITICAL. An unprotected downside is a loss
    that runs; a missed target is only an upside not captured while down, and the
    in-process monitor still takes it the moment the process is alive. The stop is
    the safety-critical leg; the TP is the profit leg.
  * The two are NOT linked as exchange OCO. Both are reduce-only, so if one fires
    while the process is down the other cannot open or reverse a position — it can
    only close, and closing a flat account does nothing. That reduce-only backstop
    is why they can rest together safely; the in-process close still cancels both
    when alive. ccxt does not expose OCO cleanly for market orders on either venue,
    and it is not needed given reduce-only.
`place_take_profit` uses ccxt's unified `takeProfitPrice` (TAKE_PROFIT_MARKET on
Binance, side-derived trigger on Bybit, mark-price trigger on both) — the exact
mirror of `stopLossPrice`, and it avoids the bare-`triggerPrice` generic-trigger
bug that once stopped the Bybit stop reaching the venue at all.
`tests/test_resting_stop.py` (both legs placed on a fill, both cancelled on close,
tp_order_id survives a watch-row round trip) and `tests/test_venue_live_path.py`
(the unified param, mark price, reduce-only, resolved perpetual) pin it. Binance
order placement of the TP is unverified for the same reason the stop's is — ccxt
dropped Binance futures testnet.

### Reconciliation REPORTS, and must never repair

`backend/services/reconciliation.py` asks the venue what it holds and compares.
It runs once a minute, only while `LIVE_TRADING` is on, and is read through
`GET /api/graphs/reconciliation`.

It never closes, opens or forgets a position, and `tests/test_reconciliation.py`
asserts that against the module's own source. Every automatic "fix" is itself a
trade: forgetting a local position abandons a real one if the venue read was
stale, and closing an unknown venue position fires a market order nobody asked for
— possibly on the operator's own manual trade in the same account.

**`None` from `open_positions()` is not an empty book.** None means "could not
ask"; `[]` means "the venue holds nothing". Collapsing them would flag every real
position as a phantom on one timeout, and anything acting on that report would
flatten the book on a network blip.

### THE AGENT NEVER UPDATED THE PAPER BOOK, and that was four bugs in one

`execution_agent` wrote a row to `trades`, handed the position to
`PositionMonitorAgent`, and never touched `portfolio_store`. Only the OPERATOR's
manual panel ever moved the book. On the paper account that produced four
separate "broken panels" from one absent write:

* cash sat at its starting figure forever, however many trades filled
* `positions` stayed empty, so the dashboard's "Open positions" read 0
* there was no unrealized P&L to move when price moved
* `current_equity()` is cash + marked positions, so a session's progress toward
  its target never moved either

And it could not simply call `buy_paper`, which is LONG-ONLY: this agent shorts,
`sell_paper` rejects a sell with no long open, and its P&L formula is
(exit - entry) — the opposite sign for a short. So
`portfolio_store.apply_paper_fill` is the general, direction-aware, margin-aware
implementation, and `buy_paper`/`sell_paper` stay as the operator's manual API.

**Positions now carry a `side`** (`agent_positions.side`, defaulting to `'buy'`
so pre-existing rows read as the longs they were). Without it the book cannot
represent a short at all.

### Equity is FREE CASH + LOCKED MARGIN + UNREALIZED — `cash + qty*price` is 1x-only

`buy_paper` deducts MARGIN from cash, so cash is free cash. Adding the full
notional back double-counts the leveraged part: at 10x a $7,000 position funded
by $700 reported **$6,300 of equity that did not exist**, and every percentage
derived from it — session progress, drawdown, risk-per-trade — was wrong by the
same factor, in the direction that flatters the account. The old form also
ignored DIRECTION, so a short moving against the operator read as equity going
UP.

Fixed in `portfolio_store.book_equity` and mirrored in `lib/api/portfolio.ts`'s
`equity()`/`unrealised()`. `tests/test_trading_session.py`'s equity test had been
ASSERTING the buggy formula and was rewritten.

### `decisions` grew to 80,525 rows in one day and nothing pruned it

All of them `rejected` — the agent records a decision on every evaluation it
declines. `listDecisions` had **no LIMIT**, so the Decisions page fetched every
row and laid them out. That is a growth problem, not a page problem.

Two fixes, both needed: `/api/decisions` caps at `DECISIONS_PAGE_LIMIT` (300) and
returns `total`/`truncated` so a capped view says so; and
`backend/services/retention.py` prunes hourly.

**The retention bound is a COUNT, not an age.** A 14-day window was written first
and would have deleted NOTHING — every row was from a single day. An age window
is sensitive to how hard the agent happened to be working, which is the one thing
the bound must not depend on. `MIN_KEEP = 2000` is both a floor (a quiet week
cannot blank the page) and a cap. Decisions that EXECUTED a trade are never
pruned, and `trades` is never touched at all. First live pass deleted 78,602 and
left 2,003.

### `/log` was deleted in the UI migration and `TradeLogPanel` still linked at it

`components/TradeLogPanel.tsx` — mounted on `/history` via `HistoryOperator` —
linked to `/log/${id}` and `/log?tab=`. `app/log/` no longer exists; the trade
detail page's own header says it is "the replacement for the old /log/[id]". So
every Detail click from that panel hit Next's 404. Repointed at `/history`.

### A fill row does not say whether its position is still open

`trades` is a fill log, not a position log. The history table rendered every row
under a heading reading "Closed trades" with `—` in the P&L column for most of
them, so an open entry and a completed exit looked identical and the em-dash read
as missing data rather than "no result yet, by definition".

`lib/tradeStatus.ts::annotateTrades` walks the ledger per `(tab, symbol)` and
tags each row `role` (open/close), `status` (OPEN/CLOSED), the id of its
counterpart leg, `holdMs` and `direction`. Closes consume open legs FIFO. It
never recomputes P&L from the pairing — the row's own `pnl` was calculated at
close time against the real entry and is authoritative. Must be annotated BEFORE
any tab filter: a row's status depends on the whole ledger, and filtering first
orphans every close whose entry sits in the other book.

### A CHECK constraint silently discarded every closing trade

This is the one that blanked the entire P&L dashboard, and it was in the SCHEMA,
not in any of the code that reads it.

`trades_origin_tag_check` permitted five `origin_tag` values. The code writes
SEVEN, and the two missing ones were the two that mattered:

    agent-close    `position_monitor._persist_closed_trade` — the ONLY writer of
                   a row carrying a realized `pnl`
    manual-panel   `api/operator_trade` — a manual paper trade

A CHECK that omits a value the code emits does not degrade. It REJECTS the
INSERT. Every close the agent ever made was rolled back with

    new row for relation "trades" violates check constraint
    "trades_origin_tag_check"

logged at ERROR and swallowed — correctly, because by then the position was
already closed and the money had moved, so raising would have made the caller
retry an exit for a flat position. **The positions closed correctly every time;
only the record of them was lost.**

The symptom appeared three pages away and looked like arithmetic: `trades` held
nothing but opening fills, `realised()` found no row carrying a pnl, and the P&L
panel, win rate, expectancy and max drawdown were all blank on an account that
had been trading. Sessions were spent auditing the reconstruction logic that
reads this table.

**`CREATE TABLE IF NOT EXISTS` CANNOT WIDEN A CHECK ON A LIVE TABLE.** That is
the trap: adding the tag to the CREATE block does nothing to an existing
database, exactly as it did nothing for `execution_quality`. The fix is a
`DO $$ ... $$` block that DROPs and re-ADDs the constraint, which is idempotent
under `init_db`'s apply-on-every-startup.

`tests/test_origin_tag_constraint.py` compares the three copies of this list —
the schema CREATE block, the schema constraint block, and
`TradeLogEntry['originTag']` — and scans the writers for tags none of them
permit. Its first run immediately caught a false positive
(`manual-position-tracked`, a `record_decision` kind), which is why the scan is
scoped to `INSERT INTO trades` windows rather than matching hyphenated literals.

Verified end to end after the fix: a monitored long, stop fired, and the log
recorded `manual-panel` entry -> `agent-close` exit carrying a pnl, with
`/api/stats` reporting `totalClosedTrades: 1` and a measured hold time for the
first time.

### The trade waited ~18 seconds for prose about itself

`run_analysis_graph` did `await graph.ainvoke(...)` and published
`EXECUTION_PLAN_READY` afterwards — so the order reached the bus only once all 24
nodes had finished. Measured on a live BTC/USDT run:

    trade_thesis_narrative   7.6s -> 10.2s   LLM
    external_consultation    2.4s ->  8.3s   LLM
    data_validation          2.3s            upstream fetches
    memory_loader            0.8s
    the other 20 nodes       0.04s           combined

Both LLM nodes run AFTER `risk_gateway`, and neither contributes to the trade.
Their contracts say so structurally — `trade_thesis_narrative` writes
`("thesis_narrative",)`, `external_consultation` writes
`("consultation", "llm_calls_made", "llm_tokens_used")`. Not `execution_plan`,
not `risk_assessment`, not `decision`.

The graph is now STREAMED (`astream(..., stream_mode="values")`) and the plan is
published the moment the gateway's output appears. Measured after:

    decision complete, plan on the bus     4.8s
    the two explanation nodes (after)     18.5s
    HTTP response, whole run              23.6s

So the TRADE leaves at ~4.8s instead of ~23.6s. **The HTTP response still takes
the full run** — that endpoint reports the run, and the reporting path is not the
trading path. Do not "fix" that by returning early; the summary needs the final
state.

Three things keep this sound, all in `tests/test_analysis_latency.py`:

* **Publishing stays in the RUNNER, never in a node.** The original reason holds:
  a node that published would make emitting an execution request part of
  reasoning, and a future node could emit one before the gateway ran. The guard
  is still `execution_plan` being present, and only the gateway produces one.
* **Published exactly once.** `stream_mode="values"` re-offers the whole
  accumulated state after every superstep, so the plan appears in every chunk
  from the gateway onward — without the caller's `published` flag, one decision
  becomes a dozen identical submissions. `_publish_plan` returns `bool` for this;
  every refusal path returns False so the post-stream retry still gets a chance.
* **An explanation node may not write a decision key.** Asserted against the
  registered `NodeContract`. If one ever could, the published plan could be stale
  by the time the graph ended — the system would submit one trade and record
  another.

`tests/test_sections_26_to_39.py::test_streaming_is_separate_from_the_invoking_runners`
used to assert `"astream" not in` the runner's source. That was checking the
implementation rather than the property; it now asserts the CONTRACT — that
`stream_run` is an async generator and `run_analysis_graph` is not. The runner
still returns a single dict, so it is still an invoking runner to every caller.

### A hardcoded symbol list meant most instruments had no enforceable stop

`live_market_data` watched a literal `['BTC/USDT', 'ETH/USDT', 'SOL/USDT']`.
`PositionMonitorAgent` enforces every stop by reacting to `TICK_RECEIVED`, and
this module is the ONLY publisher of that event — so a position in any other
instrument received no ticks, `_check_price` never ran for it, and **its stop
could never fire**.

Nothing reported it. The monitor listed the position as watched and the dashboard
showed its stop, so the operator had every reason to believe it was protected.

The subscription set is now derived from what needs watching — open positions,
the running session's symbol, the book, plus `DEFAULT_SYMBOLS` — and reconciled
every 20s, because positions open and close while the process runs. A set
computed once at startup is the same bug with extra steps.

Three properties, pinned by `tests/test_tick_subscription.py`:

* **The set is a UNION and an open position is always in it.** A reconcile that
  dropped a live position's feed would silently disarm its stop, which is worse
  than never subscribing — it looks protected the whole time. A failure reading
  the monitor therefore keeps the existing feeds rather than shrinking the set.
* **A dead watcher is restarted.** A crashed task left in `_watchers` would leave
  its symbol unwatched while still appearing subscribed.
* **Unsubscribing PURGES the cached price.** `get_live_price` carries no
  timestamp, so a value left behind is served forever as a live websocket price
  — `/api/market/price` even labels its source `websocket`. Dropping it makes
  `get_price` fall through to the polled cache, which knows how old it is.

Verified live: opening an XRP/USDT position flipped its price source from
`polled-http-cache` to `websocket` within 10 seconds.

### The stress simulation OOM was REJECTING TRADES, not just failing

    Stress simulation failed for SOL/USDT: Unable to allocate 3.05 MiB for an
    array with shape (2000, 200) and data type float64

`SimulationAgent` FAILS CLOSED by design, so an allocation error is a REJECTED
TRADE. The OOM was manufacturing rejections — and `decisions` held 80,525 rows
that day, every one of them `rejected`.

`monte_carlo_trade_sequence` is SEEDED and otherwise pure, and the agent calls it
with the same arguments every time (`settings.RISK_PER_TRADE` plus two module
constants). It re-derived one number that cannot change, thousands of times a
day, allocating six full 2000x200 float64 arrays (~16 MB) on each call.

Two changes, and the results are bit-identical — verified against a captured
baseline before/after:

* **`lru_cache`.** Exact rather than approximate, because the function is seeded;
  `tests/test_algorithm_library.py` already asserts that determinism. The
  returned dict is now SHARED — callers must not mutate it.
* **Row-blocked simulation** (`_SIM_BLOCK_ROWS = 250`), so peak memory does not
  scale with `num_simulations`. `rng.random` fills row-major, so sequential row
  blocks from one generator yield the same numbers as one big draw.

Measured: peak 16 MB -> 2.78 MB, cold call 37.5ms, cached call 0.24us.

### The trade detail page shows a LIFECYCLE, not one row

`/history/[id]` rendered the clicked fill's price, quantity and timestamp and
nothing else — so an entry leg showed a P&L of `—` with no way to tell that
meant "still running" rather than "missing".

It now annotates the WHOLE ledger (`annotateTrades`) and renders the round trip:
opened/closed timestamps, hold time, direction, entry and exit price, origin,
which leg this fill is, and a link to the counterpart. Absences are dimmed and
worded — "still open", "not in this log" — rather than dashed, because a dash and
a missing measurement look identical.

`usePortfolio().tradeLog` already reads `/api/trades`, the same source the
history table uses, so the page resolves any trade in the database. The 404 was
never a lookup failure — it was the dead `/log/` link in `TradeLogPanel`.

ONE CONSEQUENCE OF `reset-paper` WORTH KNOWING: it forgets positions without
closing them, so it writes no closing row. Entries that were open at reset time
stay OPEN in the trade log forever. That is accurate rather than a bug — they
genuinely never closed — but it means the history can show open legs that the
book no longer has. Writing a synthetic close would mean inventing an exit price
and a P&L, which invariant 6 forbids.

### The three changes that came out of reading the live ledger

Nine closed trades, 33% win rate, +$24.67 net. Five of six losses were stop-outs
of 0.45-0.79% while SOL's 15m ATR% was ~0.43 — the stop sat INSIDE the noise
band. The three wins all landed in one 30-minute trending window.

**1. THE SIZING CAP WAS OVERRIDING RISK SIZING ON EVERY TRADE.**
`max_qty_by_cash = equity * 0.5 / price` — half the NOTIONAL, ignoring leverage.
Measured: the risk sizer wanted 310 SOL, the cap allowed 50, on every trade. Two
consequences, the second dangerous:

  * `RISK_PER_TRADE` did nothing. Actual risk was ~0.3% while it said 2%.
  * Widening the stop would have INCREASED risk, not held it: same quantity over
    twice the distance is twice the loss. 1.5 -> 3.0 ATR doubled risk from $32 to
    $64 while looking like a safety improvement.

Now `MAX_MARGIN_FRACTION_PER_TRADE = 0.20` on MARGIN, which scales with leverage
(the old notional cap got STRICTER as leverage rose). `position_size_detail`
reports whether the cap bound, so a size that ignores the risk setting is visible
instead of silent.

**2. STOP AND TARGET WIDENED TOGETHER.** 1.5/3.0 -> 2.5/5.0. The stop moves
outside the noise band; the target had to move with it because widening only the
stop makes the payoff 1.2:1, which at a 33% win rate is reliably losing. 2:1 is
preserved. `RISK_PER_TRADE` dropped 2% -> 0.5%, which is the level at which risk
sizing GOVERNS rather than the cap — that is what makes a wider stop
automatically reduce size and hold dollar risk constant.

**3. VERY_LOW JOINED `BLOCKED_REGIMES`.** A market in the bottom fifth of its own
recent range has no momentum to carry a position to a 5-ATR target. Fewer trades
is the intended effect.

All three are HYPOTHESES. A wider stop takes fewer noise stop-outs and a wider
target is hit less often; which dominates is empirical and nine trades cannot
say. That is why the learning loop below exists.

### The learning loop — `historical_success_rate` is real now

All nine profiles carried `historical_success_rate=None` and the scorer reported
it on every run. The agent picked strategies purely on current-conditions fit and
nothing it learned from an outcome ever reached that choice.

Two things blocked it, both fixed: `trades` did not record WHICH strategy
produced a fill (`trades.strategy` now exists, carried plan -> TAR -> CRO ->
approval -> row, alongside `trades.run_id`), and nothing aggregated
(`backend/services/strategy_performance.py`).

Scoring gained a fourth weight: signal 0.4, trend 0.25, volatility 0.15,
**track record 0.2**. Conditions still carry 0.8.

**WHY THIS IS NOT AN INVARIANT-5 VIOLATION.** That invariant forbids an
LLM-authored HYPOTHESIS rewriting a strategy (`Loss -> AI rewrites strategy ->
Live`). This is deterministic arithmetic over closed trades: no model is
consulted, the same ledger always gives the same numbers, and it cannot invent,
edit or disable a strategy — it supplies the measured win rate the profile
already declares and Section 11.3 already lists as required for a score. A test
asserts the module contains no model call.

**THE SAMPLE FLOOR IS THE SAFETY ARGUMENT.** `MIN_SAMPLE = 20`. Below it the rate
is reported but must not steer selection — one lucky run would otherwise entrench
a bad strategy, which is how naive adaptive systems destroy themselves. And no
record scores NEUTRAL (0.5), never zero: zero would permanently freeze out every
strategy that has not traded yet, including the one that would have worked.

Read through `GET /api/graphs/strategy-performance`.

### Cash does NOT move while a position is open, and that looked like a bug

The operator reported paper cash "static at 10000". It was not stuck — the panel
showed one figure and that figure genuinely does not move:

    cash $9790.86 | locked $209.14 | unreal $+0.000 | equity $10000.000
    cash $9790.86 | locked $209.14 | unreal $+0.400 | equity $10000.400
    cash $9790.86 | locked $209.14 | unreal $+0.700 | equity $10000.700

Margin is LOCKED, not spent. Cash moves exactly twice per position — out on open,
back plus P&L on close — and everything that moves in between lives in
`unrealized`. A single "Account now" number therefore looks identical whether the
book is FLAT or the number is STUCK, and those have opposite responses.

`equity_breakdown()` returns the three parts and the panel renders them. On an
idle book it reads free cash 10,000 / locked 0 / unrealised 0 / 0 positions,
which is plainly idle rather than broken.

`session_progress()` is computed SERVER-SIDE for the same reason the plan is
published from the runner: the number the operator reads and the check that ends
the session must come from one place. `gained` is signed and unclamped so a
session that is down says so; only `fraction` is clamped, because a bar cannot
render backwards.

### "How this trade happened" — the middle was never recorded, not lost

The journey view showed market data and execution with an unknown middle. Not a
display bug: `trades.entry_context` existed and NOTHING WROTE IT.

A join could not have recovered it either. `trades` now carries `run_id`, but the
run trace records which node ran and which state KEYS it wrote — not the values —
and the graph state holding the indicators is gone by the time a fill is booked.

So `risk_gateway.build_entry_context` writes a snapshot at decision time, because
the gateway is the last node holding `technical_analysis`, `market_regime` and
`volatility` together. It travels plan -> TAR -> CRO -> approval -> trade row
beside `run_id` and `strategy`.

The format is the one `learningDashboard.classifyEntryContext` already parsed;
`lib/viz/entryContext.ts` is the second reader. `tests/test_entry_context.py`
duplicates the TypeScript regexes deliberately — a snapshot the frontend cannot
parse is the same as no snapshot at all.

**A MISSING INPUT IS OMITTED, NEVER DEFAULTED.** An invented RSI would be the most
persuasive fabrication available here, because it would look exactly like
evidence. The page says "this trade predates the snapshot" rather than rendering
an empty journey that reads as a failure.

TESTED AS A PURE FUNCTION AFTER THE FIRST ATTEMPT FAILED SILENTLY. Driving
`gate()` with synthetic state made every test SKIP — the gateway reads the live
book and ledger and refused the fabricated inputs. A test that always skips
proves nothing, so the formatter was extracted and the WIRING is asserted
separately against the node's source.

### Switching venue is an ACCOUNT change, and it refuses with a position open

`POST /api/admin/venue` (Settings -> Exchange) moves the agent between Binance and
Bybit and persists `EXCHANGE_ID` to `.env`.

**It refuses while a REAL position is open, and that refusal is the route's
reason for existing.** The two venues are different accounts holding different
money — a position opened on one does not exist on the other. Switching
underneath one would leave it at the old venue while:

* `PositionMonitorAgent` goes on enforcing its stop by placing orders on the NEW
  venue, where the position is not;
* the resting stop this process left behind stays live and cannot be cancelled
  through the new client;
* reconciliation compares the local book against the wrong exchange and reports
  every real position as a phantom.

None of those announce themselves — the switch would look like it worked. Paper
positions do NOT block it: they have no venue counterpart at all.

`reset_venue()` drops the singleton so the next call rebuilds the client. The old
instance holds the other venue's markets, credentials and cached position mode,
and reusing it would place orders with one venue's parameters against the other's
API.

The panel shows credentials PER VENUE and renders the blocker BEFORE the control,
because discovering it from a 409 is worse than never being offered the action. A
venue with no keys can still be selected — market data needs none — and the
response says plainly that every private call will be refused until they are set.

### The Bybit testnet round trip, and the three faults it found

`scripts/bybit_testnet_roundtrip.py` — entry -> resting stop -> tighten -> close
against Bybit's sandbox. It is a SCRIPT, not a test: `tests/conftest.py` blocks
the network for every test on purpose, and this places real (testnet) orders.
It refuses to run against mainnet — a hard exit, not a warning — and cleans up in
a `finally`, because a run that dies at step 10 must not leave a position open
with a stop resting behind it.

**Every offline test passed while the real-money path was broken in three
places.** That is the value of this file and the reason it stays. All three were
invisible to a hand-built fixture because each depends on what the VENUE holds or
what ccxt does with a parameter.

**1. THE AGENT'S OWN SYMBOL RESOLVED TO THE SPOT MARKET.** Every caller says
`SOL/USDT`, and that exact key is a SPOT market in ccxt's dict; the perpetual is
`SOL/USDT:USDT`. `check_size` used a plain `dict.get`, so a perpetual order was
filtered against spot limits. Measured live on Bybit testnet:

    SOL/USDT       spot  minQty 0.001      <- what the code read
    SOL/USDT:USDT  perp  minQty 0.1        <- what the venue enforces

Worse, **the two venues disagree about where the order goes.** ccxt's binance
honours `defaultType: future` inside `market()` and resolves the bare key to the
swap; bybit's does NOT and returns spot. So the same call placed a perpetual on
one venue and a SPOT order on the other, while `positionIdx`, `reduceOnly`, the
leverage call, the stop and reconciliation all described a perpetual.

`Venue.resolve_symbol` now maps the caller's form to the venue's perpetual and
every order path goes through it. **It never falls back to spot** — a spot fill
is a different instrument: no leverage, no reduce-only close, and no position to
rest a stop against. Resolution lives in the venue layer rather than at the call
sites because a symbol form is a venue detail, and thirty callers remembering to
append `:USDT` is thirty chances to place a spot order with real money.

**2. THE BYBIT STOP NEVER REACHED THE VENUE.** `place_stop_loss` sent
`triggerPrice`, which makes ccxt treat the order as a GENERIC trigger order — and
a generic trigger order requires an explicit direction:

    ArgumentsRequired: bybit stop/trigger orders require a triggerDirection
    parameter, either "ascending" or "descending"

raised before any request left the process. The handler caught it and logged
"stop-loss order REJECTED", which reads as the venue refusing a stop rather than
as this process never having asked for one. It also passed `stopLoss` as a bare
string where ccxt expects an object, which would have attached a SECOND
position-level stop on top.

Both venues now take the unified `stopLossPrice`, read out of ccxt 4.5's own
source: binance turns it into `STOP_MARKET` + `stopPrice`, and bybit DERIVES
`triggerDirection` from the order side (a sell stop triggers on a fall, a buy
stop on a rise) and forces `reduceOnly`. The trigger is the MARK price on both
now; it was set on Bybit only, leaving every Binance stop on last price, which a
thin book can move on a single print.

**3. RECONCILIATION COMPARED TWO SPELLINGS OF ONE POSITION.** The local book
holds `SOL/USDT`; ccxt reports the same perpetual as `SOL/USDT:USDT`. `_compare`
keyed on the raw strings, so every real position was reported CRITICAL
`missing_at_venue` AND the venue's own position as unknown. That is a false alarm
on precisely the alert that is supposed to mean a liquidation, an ADL or a close
by hand — and an alert that fires on every position teaches an operator to ignore
it, which is worse than not having it. `open_positions` returns the display form
(keeping `venueSymbol` alongside) and `_compare` normalises both sides.

`resting_stops()` exists so the script can assert **exactly one** stop rests
after a tighten. Listing them is itself venue-specific: Binance returns
STOP_MARKET orders from a plain `fetch_open_orders`, while Bybit keeps
conditional orders in a separate book and returns nothing unless the request asks
(`trigger=True` -> `orderFilter=StopOrder`). Asking Bybit the Binance way answers
"no stops are resting" while a stop rests.

**TESTNET KEYS ARE SEPARATE VARIABLES** (`BYBIT_TESTNET_API_KEY` / `_SECRET`).
`_credentials(venue, testnet=)` reads them only in sandbox mode, and **mainnet
never reads them** — the asymmetry is the point: verifying on testnet must not
require pasting keys over the mainnet pair and putting them back, because that
put-them-back step is where a real key ends up in play by accident. Testnet still
falls back to the mainnet variable, which is what existed before and fails closed
(a mainnet key is refused by a sandbox endpoint).

`tests/test_venue_live_path.py` pins all of it offline, since the round trip
needs testnet keys and a funded wallet and cannot run in CI. One thing that file
learned the hard way: its first sizing fixture used `f"{amount:.1f}"`, which
ROUNDS where ccxt truncates — so 0.05 became 0.1, cleared the perpetual's
minimum, and the test asserting a refusal passed for the wrong reason. **A
fixture kinder than the venue proves nothing.**

**WHAT IS STILL NOT VERIFIED: Binance order placement.** ccxt dropped Binance
futures testnet support, so the only way to exercise it is with real funds. The
parameter matrix is shared and unit-tested, and the two faults above were fixed
on both venues — but "tested on Bybit" is not "tested on Binance", and this note
exists so nobody upgrades it to that.

### One missing field declaration disabled the entire learning loop

The learning-loop section above says `trades.strategy` is "carried plan -> TAR ->
CRO -> approval -> row". It was not. Read from the live database:

    30 trade rows. strategy, run_id AND entry_context NULL on EVERY one —
    openings and closings alike. `strategy_performance.aggregate()` returned {}
    on an account that had traded for three days.

`strategy_performance` selects `WHERE pnl IS NOT NULL AND strategy IS NOT NULL`.
Only a CLOSE carries a `pnl`; only an OPEN was ever going to carry a `strategy`.
Even with the plumbing working those two sets never intersect — so the query
could not return a row, every profile's `historical_success_rate` stayed None,
and the 0.2 track-record weight was permanently neutral (0.5). The loop was wired
end to end and structurally incapable of producing a number.

The root cause was one hop earlier than the symptom and is a Pydantic footgun:
**`TarApprovedEvent` did not DECLARE `run_id`, `strategy` or `entry_context`.**
`TarSubmittedEvent` declared all three and `cro_agent` passed all three to the
`TarApprovedEvent(...)` constructor — but Pydantic v2 IGNORES unknown keyword
arguments by default, so nothing raised. The CRO believed it forwarded them; the
event that came out simply did not have them.

It stayed invisible because every reader is defensive: `getattr(tar, "strategy",
None)` in `execution_agent`, and the same in the position monitor. **A defensive
read of a field that does not exist is indistinguishable from a legitimate
absence** — the whole chain reported None and looked like it was working. The
frontend panel said "No strategy has closed a trade yet", which is exactly what an
honest, empty, WORKING loop also says.

Two more drops fixed on the way, both found by following the same thread:

* THE CLOSING ROW NEVER RECORDED ATTRIBUTION AT ALL. `position_monitor`'s closing
  INSERT named only ten columns; `strategy`/`run_id`/`entry_context` were absent
  from the SQL. Now carried on `_Tracked` from the approval and written on close.
  A MANUAL position closes with strategy NULL rather than a fabricated one — a
  human's click was not chosen by an algorithm, and crediting one would poison the
  measurement it feeds.

* `stop_order_id` WAS NEVER PERSISTED. `save_watch_list` binds `row.get(f) for f
  in _FIELDS`, and `_watch_rows` never emitted `stop_order_id` — so the column was
  written NULL on every row despite the schema comment explaining precisely why it
  had to survive a restart (to CANCEL the orphaned venue stop). Same class of bug:
  a field named where it is consumed and silently never produced.
  `tests/test_close_attribution.py::test_every_persisted_field_is_actually_emitted_by_the_watch_rows`
  now asserts `_FIELDS` is a subset of `_watch_rows()` keys so a future addition
  to one cannot silently NULL out the other.

`tests/test_close_attribution.py` pins the whole chain, including that
`OrderFilledEvent` is the LAST place attribution could be dropped (it does not
carry these fields, so the TAR handler keeping them in `_pending` is load-bearing,
not incidental).

### BTC is a SIGNAL, not a tradeable instrument — and those are different sets

The operator asked not to trade BTC/USDT. On the live ledger it earned that:

    BTC/USDT    2 closed trades, 0 wins, -43.59
    SOL/USDT   10 closed trades, 3 wins, -13.42

Two of twelve trades produced 76% of the total loss. Two trades cannot prove BTC
is a bad instrument and `tradeable_universe` does not claim they do — it makes the
operator's preference a configured fact.

**The important design point: this could NOT be done by removing BTC from a watch
list.** BTC is the market's beta. `triggers.py` attributes regime triggers to
`BTC_SYMBOL` because "the underlying condition is market-wide", `REGIME_WATCH`
polls it, and `market_context` now reads it as the benchmark for every OTHER
symbol's relative strength. Deleting it as an OBSERVED symbol would blind every
alt decision. So two questions that were answered by one list are now separate:

    OBSERVED   what needs prices and context?   (BTC stays in — live_market_data,
                                                  REGIME_WATCH, the benchmark)
    TRADEABLE  what may we open a position in?   (BTC excluded — the new module)

`backend/services/tradeable_universe.py`. `UNTRADEABLE_SYMBOLS` env var, default
`BTC/USDT`, read at CALL time (a frozen-at-import list is the `simulation_mode`
bug again — the operator excludes an instrument, is told it worked, and the agent
keeps trading it until a restart). The blocklist normalises the `:USDT` perpetual
suffix, so a list matching one spelling is not bypassed by whichever hop resolves
the symbol first.

The gate is in `risk_gateway.gate`, placed AFTER the EXIT branch (invariant 4 — a
position in a now-excluded symbol must still be closable) and FIRST among the
entry checks (a refusal that is a property of the instrument must not be reachable
by making the trade smaller). `analysis.subscribe_to_triggers` also skips the full
24-node run early for an untradeable symbol WITH NOTHING OPEN in it — pure cost
saving; the gate is what makes it correct, and a held position still runs so an
EXIT can be reached.

### Higher-timeframe alignment — the fetched-but-unused signal

`validate_market_data` has fetched 15m, 1h and 4h since the beginning, and
`_multi_timeframe_trend` computes their consensus into
`TechnicalAnalysis.multi_timeframe_trend` — where `build_entry_context` RECORDED
it and nothing GATED on it. The comment on `TIMEFRAMES` even said the higher ones
exist "to cut conviction on a counter-trend read". Nothing cut anything.

The ledger is the argument. 12 closed trades, 3 wins (25%), payoff 2.27:1 —
break-even needs 30.6%. The 9 losses average -26.04 and are tightly clustered:
stop-outs at a consistent risk, not disasters. All 3 wins landed in one 30-minute
window on one day. That is a trend-follower run in conditions that are not
trending, and the lever is SELECTIVITY.

`backend/algorithms/market_context.py` (pure, deterministic, no I/O — reads
candles `validate_market_data` already fetched; a node fetching its own data is
not replay-safe, Section 39.4). `assess(direction, context)` blocks a CLEAR
counter-trend entry — a 15m long into a 1h/4h downtrend — in `risk_gateway.gate`.

Two deliberate non-blocks, and the reasoning differs from the volatility gate
right beside it: UNKNOWN (fewer than two timeframes measurable) and MIXED (1h and
4h disagree) both pass. Volatility feeds sizing and stop distance, so unmeasured
volatility means the loss cannot be bounded at all — a hard block. An unmeasured
higher-timeframe trend costs conviction, not bounding: the stop is still computed,
enforced and sized against measured ATR. Blocking on it would halt trading
whenever a 4h fetch was slow, and refusing every MIXED state refuses the turns
this strategy exists to trade.

`market_context.build` also reads BTC as the benchmark (fetched onto
`MarketSnapshot.benchmark_candles` at the single fetch point) and computes the
coin's relative strength. The context is appended to the entry-context snapshot —
AFTER the existing fields, so every frontend parser regex still matches — so the
learning loop can later answer whether the gate was worth having.

`REQUIRE_HTF_ALIGNMENT` (env, default on) gates it; the context is BUILT
unconditionally so turning the gate off does not also stop recording the data that
would judge it. Gate, universe and benchmark are pinned by
`tests/test_market_context.py`.

**ALL THREE ARE HYPOTHESES.** They will reduce the number of trades and should
raise the win rate. Whether they raise EXPECTANCY — the number that actually
matters — depends on how many removed trades would have won, and 12 trades cannot
say. The learning loop, now that it records a strategy, is what will. A win rate
targeted directly (a tiny target, a huge stop) is trivially reachable and reliably
loses money; these raise win rate as a CONSEQUENCE of selectivity, which is the
only version worth having.

### The learning kept repeating one canned lesson — three causes, all fixed

The operator saw the same line on every loss:

    "Check if losses cluster in this regime before changing weighting."

That is `reflection.rule_based_lesson`'s FALLBACK — reached only when the model
call did not produce an answer. So the learning was not shallow; the model was
not being reached, or was reasoning over almost nothing. Three causes:

**1. A MODEL DIED AND NOTHING SAID SO.** `openai/gpt-oss-120b` reached end of life
on 2026-09-03 and the NVIDIA endpoint returns **HTTP 410 Gone**. It was the
NARRATIVE tier AND the consultation model. So from that date the thesis narrative
and every second opinion had been silently failing to their fallbacks. A live
probe of the catalog found it gone; `nvidia/nemotron-3-super-120b-a12b` replaced
it — a 120b-class NVIDIA reasoning model, verified live at ~2.9s, producing real
causal analysis. **Verify a model is alive before trusting a config that names
it** — the provider fails closed, so a dead model looks exactly like a quiet
degradation. There are no hardcoded model ids in code; `.env` is the only place.

**2. NOTHING RATE-LIMITED THE KEY.** `budget.py` caps calls PER RUN (loop
protection) and says so: "Rate limiting across runs is the trigger layer's job."
But the trigger layer limits trade ANALYSIS, not model CALLS, and the NVIDIA free
tier is 40 requests/minute PER KEY, shared by the analysis narrative, the
consultation panel and the reflection. A busy minute returned HTTP 429, and 429
fell straight through to the canned fallback. `backend/llm/rate_limit.py` is a
process-wide sliding-window limiter keyed by the API key (the main provider and
the panel share one NVIDIA key, so they must share one bucket — a limiter per
provider-id would let them spend 80/min between them). It WAITS for a slot rather
than failing; every LLM call here is off the trading critical path (the trade is
on the bus at ~4.8s, narration and reflection run after), so a wait costs latency
on prose, never on a fill. `provider.complete` acquires a slot before the request
and, on a 429 from usage this process cannot see (another client on the same key),
honours `Retry-After` for ONE retry. `LLM_MAX_RPM` configures it. A live probe of
kimi-k3 on 2026-09-05 returned 429 immediately — the limit is real and was being
hit. `tests/test_rate_limit.py` pins it.

**3. THE REFLECTION PROMPT WAS THIN.** Even when the model was reached it saw only
symbol, side, pnl and exit reason — NOT the RSI/ATR/structure/regime/HTF-trend/BTC
snapshot the Risk Gateway records at entry. A model given only the outcome cannot
tell "stopped inside the noise band in a range" from "counter-trend against the
4h", so it retreats to a category. Three fixes: `PositionClosedEvent` now carries
`entry_context`/`strategy`/`run_id` (the receipt read them off an event that never
had them — `strategies` was even published empty, so the deterministic attribution
never fired); the lesson prompt includes the entry context and demands a specific
CAUSE, naming the old canned line as what NOT to produce; and the lesson runs on
the REASONING tier, not NARRATIVE — connecting an outcome to its context is the
judgment Section 39.6 reserves the strongest model for, and it is off the critical
path so the slower tier costs nothing a fill waits on. The contract is unchanged:
the node still writes only `reflection_lesson` and cannot reach the calibration
delta that feeds sizing.

Verified end to end on 2026-09-05 against the fixed config — a losing SOL long
with full entry context produced, from the model:

    "The trade was stopped out because a long was entered while the 1h and 4h
    trends and the 15m structure were bearish, putting the position against the
    dominant direction; in a low-volatility range regime the price drifted down
    ~0.6% (~1 ATR) and hit the stop-loss. This hypothesis can be checked by
    comparing the stop-out rate of TrendFollowing longs taken when both
    higher-timeframe trend and 15m structure are bearish versus when they are not."

`tests/test_reflection_analysis.py` pins that the context reaches the prompt, that
a missing context is stated rather than faked (invariant 6), and that the tier is
REASONING.

One model the operator asked for was NOT usable: `writer/palmyra-fin-70b-32k` (a
finance model) is in the catalog but returns 404 "Not found for account" — it is
not enabled on this key. If it is ever enabled, it is a natural fit for the
consultation slot (a genuinely different, finance-specialised prior).

### Risk parameters are now aligned across TS and Python

An external audit (Sept 2026) flagged that `lib/riskManager.ts` used 1.2x/1.8x ATR
while `backend/core/risk_manager.py` used 2.5x — so the SAME setup sized a tighter
stop on the browser/manual path than on the autonomous backend path. Python is
authoritative (it carries the only live-trade evidence — the nine-SOL-trade
finding that drove 1.5x -> 2.5x because five of six losses were noise-band
stop-outs), so the TS side was aligned TO it: `ATR_FLOOR_MULTIPLIER` and
`ATR_FALLBACK_MULTIPLIER` are both 2.5 now, reward ratio still 2 (== 5.0/2.5). The
structural swing stop is kept but floored at 2.5x ATR for the same noise-band
reason. If these change again, change the Python file first and mirror it; two
numbers that must agree live in two files, kept in sync deliberately.

### LLM health is a metric now, not something a human notices in prose

`backend/llm/health.py` records the outcome of every `complete()` call — the
provider wires `_record_health` into all six return paths — and
`GET /api/monitoring` exposes `llmHealth`: the FALLBACK RATE over a rolling 500
calls, a breakdown by failure class (rate_limited / timeout / model_eol / auth /
empty), and any configured model that looks DEAD.

This exists because the reasoning layer degraded silently once (the gpt-oss-120b
EOL) and the only reason it was caught is a human noticing the lessons all read
the same. The provider fails closed, so a dead model is invisible from the
outside. Dead-model detection is DERIVED FROM REAL CALLS, not a scheduled probe:
two 410/404 responses for a model in the window flag it (one is a fluke), and the
note names it and says to update `.env`. No probe means no extra spend against the
40/min key budget, and it reflects the requests that actually matter. It is
measurement only — it never retries, degrades or gates. `tests/test_llm_health.py`
pins the classification, the fallback-rate maths, the two-strike dead-model rule,
and that a recovered model ages out of the window.

### The strategies are backtested now, and the results are stored

The audit's §2.6: `core/backtest_engine.py` existed but produced no per-strategy
P&L ("we just track trade count"), so every profile carried
`historical_success_rate=None` with nothing measured.

`backend/core/strategy_backtest.py` is a pure, deterministic simulation: for each
strategy it walks historical candles, feeds the trailing 120-bar window to that
strategy's REAL `STRATEGY_FUNCTIONS[name]` signal function, and simulates every
signal under the SAME risk model the live agent places —
`ATR_STOP_MULTIPLIER`/`ATR_TARGET_MULTIPLIER` imported from `core/risk_manager`,
so the backtest and the live system (and now the aligned TS path) cannot disagree
about the stop and target. Outcomes are in R (1R = the risk); expectancy in R is
the edge figure, comparable across symbols and ATRs. `tests/test_strategy_backtest.py`
pins the arithmetic offline (a target is +2R, a stop -1R, an ambiguous bar assumes
the stop, and — a fixture lesson — a resolving bar's large range inflates the
14-bar ATR, so trades must be spaced for clean numbers; the engine was right and
the first fixture was naive).

`scripts/run_backtests.py` fetches real klines (public Binance, no key), runs all
eleven strategies over several symbols/timeframes, prints a ranked table and
STORES `backtests/<date>/summary.json` (reproducible — the candle window is
stamped in). First run, 2026-09-06, 1000 candles each of SOL/ETH/XRP at 15m/1h,
pooled expectancy in R:

    Scalping   +0.160    Breakout  +0.142    Momentum  +0.125     (net positive)
    Swing      -0.007    Trend     -0.007                          (break-even)
    MeanReversion -0.103  Range -0.184  Grid -0.206  Arbitrage -0.212  VWAP -0.328

READ THIS HONESTLY, and the script says so in its output:
  * Gross of fees and slippage. Scalping tops the list but its own profile says a
    gross backtest overstates it — fees eat the edge — so treat its +0.16R as
    break-even net.
  * IN-SAMPLE and mostly a trending window (ETH 1913->2500, XRP 1.10->1.42). The
    range/mean-reversion/grid strategies losing here is partly that they were
    tested in a trend, which their regime gate would have muted live. A ranging
    window would rank them differently. This is EVIDENCE for the ensemble weights,
    not a verdict to delete a strategy.
  * The payoff is a fixed 2:1 (the risk model), so win rate alone decides sign —
    break-even is 33.3%, which is exactly where the table splits.
  * `strategy_performance.MIN_SAMPLE` (20 REAL closed trades) still governs live
    promotion. A backtest informs; it does not deploy (invariant 5).

### `exchange_agent.py` no longer swallows exceptions silently

The four multi-exchange price fetchers (dashboard widget only — NOT the trade
path) did `except Exception: pass; return None`, so a rate-limit, a schema change,
a timeout and a real outage were indistinguishable and the widget blanked with no
line anywhere. Each now logs the reason at WARNING before returning None, per
invariant 6. None is still the return; the widget still shows the venues that
answered; the reason is now diagnosable.

### Telegram alerts — entry and close, paper and real on separate channels

`backend/services/telegram_notifier.py`. For an operator running the agent 24/7
unattended, the two messages that matter: an ENTRY on every fill, and a CLOSE
carrying realised P&L, the current WIN RATE and the current TOTAL BALANCE.

WHY THESE TWO EVENTS. `ORDER_FILLED` is published only on the execution agent's
OPEN path; `close_position` publishes nothing and the CLOSE is announced by
`POSITION_CLOSED` (which carries the realised P&L). So entry->ORDER_FILLED and
close->POSITION_CLOSED with no open/close ambiguity. Manual operator-panel trades
do NOT flow through ORDER_FILLED and are deliberately not notified — a human
clicking Buy already knows; this is for the agent nobody is watching.

TWO CHANNELS, ROUTED BY TAB. `TELEGRAM_CHAT_ID_PAPER` and `TELEGRAM_CHAT_ID_REAL`;
the message goes to the channel for `event.tab`. A tab with no chat id is SKIPPED,
never cross-posted — a real fill must never land in the paper channel because the
real one is not set up yet, so paper-only is a valid config.

IT NEVER BLOCKS OR BREAKS THE BUS. The bus delivers an event to every subscriber
in turn, so an awaited ~200ms Telegram POST would delay POSITION_CLOSED reaching
the reflection and monitor agents. The send is FIRE-AND-FORGET: `handle_event`
schedules the HTTP call and returns; the call has its own 10s timeout and swallows
every error. A missed alert is a missed alert; it may never slow a trade.
`current_equity(tab)` supplies the balance (exchange balance for real, marked book
for paper); the win rate is a direct `count(pnl>0)/count(pnl)` over the tab's
closed trades. Both are OMITTED if unreadable (invariant 6), and their absence
never suppresses the P&L line. Off unless `TELEGRAM_BOT_TOKEN` + a chat id are set;
status (never the token) is on `GET /api/monitoring` as `telegram`.
`tests/test_telegram_notifier.py` pins routing, content, the skip-not-crosspost
rule, and that a send neither blocks nor raises.

### Session capital allocation — trade with 25 / 50 / 75 / 100% of the balance

The operator picks, per session on the home page, how much of the account the
agent may deploy. `TradingSession.capital_fraction` (default 1.0), set through
`POST /api/session/start` (`capitalFraction`), read by the Risk Gateway via
`trading_session.active_capital_fraction()`.

**THIS IS NOW BROKER-STYLE SIZING, AND THE OLD "NOT A LEVERAGE SOURCE" NOTE IS
GONE ON PURPOSE.** The operator asked for exactly what Binance/Bybit do: the
allocation is the MARGIN POOL and the chosen leverage turns it into notional. "10k
at 5x" deploys ~50k of position, so a +2% move is +10% of the account. The old
design sized by RISK (a stop-out lost a fixed small %), which made leverage change
only the locked margin and never the position or the profit — which is precisely
why leverage "did nothing" and the operator kept hitting a $2,000 ceiling on a
$10,000 account (the 20% margin cap at a hardcoded 1x).

Two modes now, chosen in `risk_gateway.gate()` by whether an operator SESSION is
driving the trade (`active_session_leverage()` returns non-None):

  * **BROKER-STYLE (a session).** `per_trade_margin = fraction × account_capital`,
    held back by `MARGIN_BUFFER_MULTIPLIER`, which is **1.0** today and env-readable
    (it was 1.2, which made 100% deploy ~83% rather than literally every dollar;
    at 1.0 the buffer is off and 100% means 100%. Raising it back is a one-line
    `.env` change and is the conservative direction). `notional =
    per_trade_margin × leverage`; `size = notional / entry`. The leverage is the
    session's own choice (`active_session_leverage()`), bounded AGAIN by
    `max_leverage_ceiling` — invariant 2 still hard-caps it at 3x real / 10x paper,
    and `GRAPH_REQUESTED_LEVERAGE = 1` is now only the NO-session default.
  * **RISK-BASED (no session).** The autonomous 1x path, unchanged: Kelly capped
    downward, then the margin cap. An unattended agent with no validated track
    record does not amplify.

`account_capital` is `cash + deployed_margin` (real capital, NOT the
leverage-inflated `cash + notional`); `_deployed_margin` reads `marginLocked` and
falls back to notional/leverage (unknown leverage → 1x, over-counts, caps SOONER).
Once the pool is deployed, `CapitalPool` rejects new entries until one closes.

**THE SOFT DOLLAR CAPS IN `validate_trade` NOW SCALE WITH LEVERAGE, and only in
broker mode.** A position MEANT to be `leverage ×` the account cannot be judged by
a limit written for 1x. `validate_trade` reads `sizingMode` ("broker"/"risk"): in
broker mode the single-position cap is `100% × leverage`, total exposure
`100% × leverage`, and the per-trade-risk backstop `10% × leverage` (loose,
because the per-trade loss is inherently `~= leverage × stop%` and the MANDATORY
STOP is the real bound). At 1x / no session these are byte-for-byte the original
50% / 100% / 3%. The two things that DO NOT scale are the actual invariants: the
leverage ceiling (invariant 2) and the mandatory stop (invariant 3).

THE RISK THIS ACCEPTS, STATED PLAINLY: a stop-out loses roughly `leverage × stop%`
— ~3% per trade at 3x real, ~10% at 10x paper — the symmetric cost of the
amplified upside. The operator chose it; the stop keeps each loss well inside the
liquidation distance. `tests/test_capital_allocation.py` pins the leverage
multiplication, the pool rejection, the margin-buffer haircut at 100%, and that a
no-session trade still uses risk-based sizing.

### Partial profit-taking — bank half at +1R, run the rest from break-even

The operator's exact complaint: a position goes +1-2%, the trailing rule moves the
stop to break-even, price drifts back to entry, and it closes at **0.0** — the gain
evaporates. `position_monitor` now SCALES OUT. At `+PARTIAL_TP_R` (default 1R ≈
+1% with the 2.5-ATR stop) `_take_partial` closes `PARTIAL_TP_FRACTION` (default
half) down the same ungated reduce-only close path a stop uses, records the banked
P&L as an `agent-close` row (so the win rate and P&L dashboard count it), trims the
tracked quantity, and moves the RUNNER's stop to break-even. Worst case becomes
"banked ~1% and the runner scratched"; best case still rides the runner to target.

Two properties, pinned by `tests/test_partial_tp.py`:
  * **Fires exactly ONCE.** A `partial_done` flag on `_Tracked` (in-memory only)
    guards it, AND the break-even move makes the entry-to-stop distance 0 so
    `_r_multiple` returns None — which is why the flag need not be a DB column: a
    restart restores a stop at break-even and a second scale-out cannot fire.
  * **It does NOT publish POSITION_CLOSED** — the position is trimmed, not closed —
    so reflection and the Telegram close alert still fire once, on the full exit.
Env-tunable; `PARTIAL_TP_FRACTION=0` disables it (back to all-or-nothing).

### The session trades CONTINUOUSLY and can bank a daily target

Two changes to `trading_session._run_session`, both for "take 1-2% a day over many
trades, one trade ending and the next starting":

  * **Continuous re-entry.** The loop polls on the short `SESSION_POLL_S` (12s) but
    only runs the expensive 24-node decision every `DECISION_INTERVAL_S` (30s) while
    flat — EXCEPT immediately after a position closes, when it re-decides at once
    (`was_holding` → `just_closed`). So a closed trade is followed by the next
    within a poll, without spending the rate limit re-deriving an unchanged market.
    Both are env-configurable.
  * **Daily profit target.** `TradingSession.daily_target_pct` (optional, e.g. 0.02
    = +2%), set via `POST /api/session/start` (`dailyTargetPct`), UI on the home
    panel. `_daily_target_reached` anchors the day's starting equity (`day_anchor_*`,
    reset each UTC day) and, once the day is up that fraction, stops OPENING new
    positions until the next UTC day — the session keeps working toward its overall
    `target_equity` across days. It gates OPENING only; the monitor still closes open
    positions (invariant 4). A module-level `_daily_lock_noted` throttles the log so
    the 12s poll does not append the same line repeatedly.
    `tests/test_daily_target.py` pins the anchor, the lock and the UTC-rollover reset.

### Volume: relative volume and SUDDEN-surge detection

The operator watches per-candle volume on Binance: a slight increase in a candle's
volume tends to precede a move, and a sudden spike should be ACTED on, not averaged
away. The debate already had a Volume leg, but it used a 5-vs-20 SMA that DILUTES a
single heavy candle — exactly the sudden move worth catching.

`backend/algorithms/volume_analysis.py` (pure, deterministic, no I/O) adds
`analyze_volume` → `VolumeSignal`: RVOL (the LATEST candle's volume vs the prior
20-bar average — fast, catches the spike a 5-bar average would erase), the smoothed
baseline ratio, a `surge` flag (RVOL ≥ 1.5), and a signed `strength`. Volume has NO
direction of its own — the direction is the LATEST candle's price move, never
invented from volume, so heavy SELLING cannot read as bullish; a surge with no move
contributes nothing (indecision, not confirmation).

`score_debate`'s Volume argument now takes the STRONGER of the smoothed baseline
rise and the sudden-surge magnitude, so a fresh spike lifts conviction even when the
5-bar average is quiet, while a sustained rise still counts without a spike. A surge
only boosts when its own candle agrees with the recent 5-candle direction — a surge
AGAINST the move is left to the trend/momentum legs, not read as confirmation. Weight
is unchanged (1.5). `generate_features` records `rvol`/`volume_surge`/
`volume_direction` on `TechnicalAnalysis.features` so the signal that moved a trade is
visible in the trace, not only inside the debate. `tests/test_volume_analysis.py`
pins the surge detection, the no-direction-without-a-move rule, and that the debate's
Volume leg reacts to a sudden surge. It stays DETERMINISTIC (Section 39.4): same
candles, same signal.

### Reading the live traces found two big wastes — a doomed session and a dead-slow consult

500 stored `graph_traces` on 2026-09-10 showed the agent spending most of its
cycles on work that could never produce a trade:

**1. A SESSION WAS RUNNING ON BTC/USDT, WHICH IS UNTRADEABLE.** 55 full 23-second
`trade_analysis` runs on BTC — every one rejected at the Risk Gateway's
tradeable-instrument gate, because BTC is a signal/benchmark, not a tradeable
instrument (`tradeable_universe`). Expensive repeated analysis, LLM budget and the
40/min rate limit spent, nothing openable. `analysis.subscribe_to_triggers` already
skips untradeable symbols, but the SESSION loop called `run_analysis_graph`
directly and bypassed that. `start_session` now REFUSES an untradeable symbol up
front with a message naming tradeable ones — the gate still protects the entry;
this stops a doomed session being started at all. `tests/test_trading_session.py`
pins the refusal (and clears the blocklist for the tests that use BTC as a generic
symbol).

**2. THE CONSULTATION MODEL WAS `moonshotai/kimi-k3` — 68-85s PER CALL.** Every
`external_consultation` node in the traces took ~8s and recorded `llm_calls=0`: the
call never completed. kimi-k3 is the slowest model in the catalog and heavily
rate-limited, so the "second opinion" never actually arrived, while still stalling
the run ~8s and taking a slot of the 40/min budget the narrative and reflection
then could not get (their nodes showed 10s / `llm_calls=0` too — starved, not
broken). `.env` `LLM_CONSULT_MODEL_NVIDIA` is now `openai/gpt-oss-20b` (~2.6s, and
still a genuinely different family from the nemotron reasoning tier, so it is a real
second prior). The consultation now actually returns AND the run stops stalling on
it. **This is a `.env` change — apply it to the Oracle backend's `.env` too.**

The TRADE itself was never the slow part: the graph is streamed, so
`EXECUTION_PLAN_READY` is published at the Risk Gateway (~4.8s), and the two LLM
explanation nodes run AFTER that. These two fixes cut the wasted post-decision time
and stop the agent burning its whole rate budget narrating trades it then could not
afford to reason about.

### The persistent live price bar

`components/LivePriceBar.tsx`, mounted in `app/layout.tsx` ABOVE `{children}` so Next
keeps it mounted across every page navigation — the SOL/BTC/ETH prices stay on screen
and keep ticking wherever the operator goes, instead of re-mounting and blanking on
each route change. It fetches its OWN ticks from `/api/ticks` (the backend's Binance
socket cache) rather than through MarketData context, so no page's provider set can
blank it, and asking for the three majors keeps them subscribed for every other view.
Same last-hop-polling rule as the rest of the app (https page, no backend TLS, so no
browser ws://).

### Why the agent barely trades in sideways markets (it is not a bug)

**THE NUMBERS THIS SECTION USED TO QUOTE WERE STALE, AND READING THEM COST A
WRONG DIAGNOSIS.** It said "Bull Trend 0.60, Bear Trend 0.65, Range 0.75, Low
Volatility 0.70, High Vol 0.85". Those are the PRE-RESCALING values.
`dynamic_thresholding` was rescaled to the units `score_debate` actually emits —
its own docstring explains why — and the live table is:

    Bull Trend 0.180   Bear Trend 0.194   Range 0.225
    Low Volatility 0.211   High Volatility 0.256
    Liquidity Crisis / Unknown -> UNREACHABLE (1.01, above the 1.0 cap)

    graphs/nodes/supervisor.MIN_CONFIDENCE_TO_TRADE = 0.18   <- the GRAPH path's
                                                                flat bar

and `BASE_CONFIDENCE_TO_TRADE` is pinned equal to that 0.18 by a test. The
difference is not cosmetic. Against 0.75 a live reading of 0.12 looks five times
short and the agent looks structurally unable to trade; against 0.225 the same
reading is marginal, and a measured max of 0.21 is ABOVE the graph path's 0.18.
That is the behaviour `MIN_CONFIDENCE_TO_TRADE`'s own note describes — "whether
the agent traded at all was decided by rounding" — not a wall.

WHICH BAR APPLIES DEPENDS ON THE PATH, and only one of them runs today. The
per-regime table is read by `agents/supervisor_agent` (the EVENT path), which
no longer originates entries while `GRAPH_EXECUTION_ENABLED=true`. The path that
does is `graphs/nodes/supervisor`, whose bar is the flat 0.18. Quoting the
per-regime numbers as "the" threshold describes a path that is switched off.

In a ranging/quiet market the debate reaches only ~0.09-0.21, so the Supervisor
returns WAIT or DO_NOT_TRADE. This is the trend-follower correctly staying out of chop: the
backtest showed the range strategies (MeanReversion, Range, Grid) are
net-negative, and the ledger's noise-band stop-outs were exactly what forcing
range trades produces. Longs-only recently is the same cause — the debate found no
confident SHORT, not a hardcoded bias (`score_debate` returns SHORT and the
Supervisor sizes it). The operator was asked whether to lower the range threshold
to trade sideways and chose to keep the current selectivity.

### An external source review found two NameError crashes and an auth gap

A source-level review (Sept 2026) surfaced real bugs the test suite had not — a
reminder that a green suite proves the paths it exercises, not the ones it skips.

**1. THE BACKEND PROXY HANDED THE SERVER KEY TO ANYONE.**
`app/api/backend/[...path]/route.ts` attaches `TRADES_API_KEY` to every forwarded
request, and `middleware.ts` excludes `/api` from its `DASHBOARD_PASSWORD` gate —
its comment even claimed these routes "have their own TRADES_API_KEY auth", which
was backwards: the proxy SUPPLIES that key, it does not check one. So any caller
reaching the public Vercel URL could invoke backend write routes (enable live
trading, switch venue, start/stop a session, reset-paper, emergency-stop) with the
server's credential. The proxy now authenticates the INCOMING caller before
attaching the key: with `DASHBOARD_PASSWORD` set it requires the matching Basic
auth (the browser sends it automatically after the middleware challenge); with it
UNSET it allows reads but REFUSES writes, because an open write proxy on a
real-money system is the exposure and leaving it open "so nothing breaks" is not a
fix. **`DASHBOARD_PASSWORD` must be set on the Vercel deployment.**

**2. `risk_gateway.gate()` CRASHED ON A COUNTER-TREND REJECTION.** The HTF gate
built the context as a local `context` but referenced `market_context` in the
rejection branch — a NameError on the exact path the gate exists for, which no
test drove into. Fixed by building `market_context` once (which also restored the
market context to `build_entry_context`, dropped by a partial revert).
`tests/test_market_context.py` now drives `gate()` into the block branch.

**3. THE EVENT-DRIVEN SUPERVISOR CRASHED THE INSTANT IT APPROVED A TRADE.**
`supervisor_agent.py`'s approval rationale referenced `sizing['rule']` /
`sizing['detail']` — a dict that method never defines (`size` is a bare number
from `calculate_position_size`). A NameError fired right before TAR submission. Now
uses the risk fraction it actually computed. Guarded by a comment-stripped source
scan.

Also corrected: stale comments the review flagged. `position_monitor`'s docstring
said "this system does not place a resting stop" (it does now, stop AND take-profit
for real fills); `provider.py` opened with "There is no LLM client anywhere in
backend/" (this file IS it); `research_graph.BACKTEST_UNAVAILABLE` cited the
bus-clearing backtester defect that is already fixed. The review's remaining
finding — "task execution passes 0 as time and hardcodes sell on closes" — does
NOT apply to the live code: every close path computes `exit_side` by direction
(`sell if buy else buy`), and no such task scheduler exists in the tree.

### TWO PATHS COULD START A TRADE, AND THE ONE WITHOUT THE AGENTS WON EVERY RACE

The operator's report: *"in the trade history page how the trade happens ... each
trade is market data and directly execute, all the agent doesn't working
together"*. It was literally true. Read from the live database on 2026-09-25:

    23 rows in `trades`. strategy, run_id AND entry_context NULL on EVERY one,
    openings and closings alike.
    5 of the 12 opening rows join `decisions` on the TAR id, and every one of
    those rationales opens "Debate concluded LONG at 0% confidence".

Those are the EVENT path's rows. There were two originators of entries:

    GRAPH PATH   trigger/session -> 24 nodes (9 specialists, regime detection,
                 strategy scoring, debate, Supervisor, Risk Gateway)
                 -> EXECUTION_PLAN_READY -> execution_service -> TAR -> CRO
    EVENT PATH   DEBATE_CONCLUDED -> agents/supervisor_agent -> TAR -> CRO

They are NOT two routes to one answer. The event path reaches a trade from a
four-to-five leg technical debate (Structure, Momentum, Trend, Volume,
StrategyEnsemble). None of the nodes that produce `strategy`, `run_id` or
`entry_context` run on it — which is exactly why the trade-detail journey showed
Market Data, an unknown middle, then Execution. The middle was not lost; the
nodes that record it never ran.

Measured disagreement, same symbol, same minute: the full panel reached NEUTRAL
at 0.067 (the portfolio constraint binding at 0.40) and the Supervisor returned
DO_NOT_TRADE, while the event path's own debate put SOL at 0.23-0.24 and traded
it. The shortcut wins because it is CHEAPER — milliseconds against the graph's
~5 seconds to its gateway — so it claimed the one allowed position and the
graph's run was then refused for already holding one. Adding gates to both paths
(`services/trade_scope`) stopped the *limit* being bypassed; it did not stop the
less-informed path being the one that traded.

**So while `GRAPH_EXECUTION_ENABLED=true`, the event path no longer originates
entries.** It refuses with a reason, so the refusal lands in `decisions` and "why
did this not trade?" stays answerable. `GRAPH_EXECUTION_ENABLED=false` hands the
role back, and that path keeps every gate it has. Exits are untouched —
`_consider_trade` only ever opens, and closes belong to the position monitor
(invariant 4).

TWO THINGS THIS ALSO EXPLAINS, both reported as separate complaints:

  * **"I chose 100% allocation but it only takes some amount."** The event path
    hardcodes `requested_leverage = min(1, ceiling)` and sizes by RISK FRACTION;
    it never reads `capital_fraction` or `active_session_leverage()`. The live
    open position was $1,687 of a $25,074 book — 6.7%, at 1x. Broker-style
    sizing lives in `risk_gateway` and was never reached.
  * **The learning loop measuring nothing.** `strategy_performance.aggregate()`
    needs `strategy IS NOT NULL`, and only the graph path writes it.

EXPECT FEWER TRADES. That is the point, and it should be said plainly rather than
discovered: across six live runs on SOL/ETH/XRP/DOGE/BNB on 2026-09-25 every
instrument was in a Range regime and the Supervisor returned DO_NOT_TRADE on all
six. The agent was trading because a shortcut was bypassing the panel, not
because the panel saw opportunities.

`tests/test_single_trade_originator.py` pins all of it.

### `UnboundLocalError` made a working limit invisible

The scope gate added to `supervisor_agent._consider_trade` sat ABOVE
`debate = self._debates.get(symbol)` and passed `debate` to `self._refuse(...)`.
Python makes `debate` a local of the whole method because it is assigned later,
so every scope refusal raised

    UnboundLocalError: cannot access local variable 'debate' where it is not
    associated with a value

instead of recording one. Proven at runtime, not inferred: the live `decisions`
table holds 1,995 rejections and NOT ONE is a scope rejection. The gate stopped
the trade by crashing, so the operator could never see it working — and a limit
that cannot be observed is indistinguishable from one that is not running.

Related, and the reason it took a runtime probe to find: `MessageBus.publish`
swallows a subscriber exception and logged it WITHOUT a traceback, so a
`NameError` on the CRO's approval path printed one line naming the subscriber and
the message, and an approved trade simply never appeared — no fill, no rejection,
no stack. It now logs `exc_info=True`. This codebase has hit that class three
times (`supervisor_agent`'s sizing dict, `risk_gateway`'s counter-trend branch,
and the CRO), and each time the cost was finding the line, not reading the
message.

### A DEAD MODEL, NOT A SLOW GRAPH — 300 seconds per run

`openai/gpt-oss-20b` is DEAD on this NVIDIA account. It is still returned by
`GET /v1/models`, so nothing reports it missing; it simply never answers. Direct
curl on the same key and endpoint, 2026-09-25:

    openai/gpt-oss-20b                 no HTTP status at all in 120s
    nvidia/nemotron-3-super-120b-a12b  HTTP 200 in 0.79s
    mistralai/mistral-nemotron         HTTP 200 in 0.31 / 0.49 / 0.31s (3/3)

It was configured in TWO places — `LLM_MODEL_MECHANICAL` and the consultation
panel — so every graph run paid up to 60s on the mechanical tier and up to 300s
on `external_consultation`. A live trace recorded `external_consultation
300,612.9ms`: the reasoning-tier ceiling to the millisecond, three times of
three. That is the "the agent is very slow" symptom, and it was one dead model.

**SUPERSEDED 2026-10-16 — SEE THE MODEL CENSUS BELOW. `mistralai/mistral-nemotron`
is now DEAD and `openai/gpt-oss-20b` is ALIVE: the two have swapped places since
this was written.** The reasoning in this section still holds and is why the
census exists; only the names are out of date. Both then pointed at
`mistralai/mistral-nemotron` — a MISTRAL-family model, so the
consultation remains a genuinely different prior from the NVIDIA Nemotron-3
reasoning tier, which is the property that makes it a second opinion rather than
the same model agreeing with itself. Measured after: run 300s+ -> 19.0s,
`external_consultation` 300,612.9ms -> 3.9ms, a real second opinion returning in
2.8s with a parsed stance.

**AND THE TIER MISMATCH IS FIXED STRUCTURALLY, not just in config.**
`ai_consultation` asks for `ModelTier.REASONING`, whose 300s read timeout is
correct for a slow reasoning model on a path nothing waits on — but
`external_consultation` is a graph node, `run_analysis_graph` does not return
until every node finishes, and `trading_session._run_session` awaits that call
between decisions. So a session that re-decides every 30s was instead blind for
five minutes. `CONSULT_DEADLINE_S = 30.0` bounds it. The asymmetry is the whole
argument: the node writes only `consultation` and no gate reads it, so a second
opinion that does not arrive costs nothing a decision depends on, while waiting
five minutes for it costs the monitoring cadence of a live position. A timeout is
recorded as an opinion that did not arrive — never as agreement.

**AND THE DEAD-MODEL DETECTOR DID NOT SEE IT.** `GET /api/monitoring` reported
`"deadModels": [], "healthy": true` throughout, because `llm/health` counted only
`model_eol` / `model_not_found` — it was written after gpt-oss-120b went EOL with
an HTTP 410, and it had learned exactly that one shape of death. A model that
accepts the request and never answers is just as gone. `_UNRESPONSIVE_THRESHOLD`
(3) now flags a model that has timed out repeatedly AND has not succeeded ONCE in
the window. The zero-successes test is what separates it from a 410: a genuinely
slow model under load times out sometimes and answers the rest of the time, and
flagging that would send the operator to change a model id when what they need is
a longer tier timeout. The note reports the reason PER MODEL, because it
previously asserted "returning end-of-life / not-found responses" for everything
it flagged — a confident wrong diagnosis that sends you to check a status code
that never arrived. `tests/test_llm_unresponsive_model.py` pins it.

### The CRO's VaR check ignored the stop, and capped every position at 0.5x equity

Found by running a real plan through the real execution plane, not by reading
code. The Risk Gateway sized a 25%-allocation 3x session exactly as the
broker-style section above describes, and the CRO refused it:

    Global VaR limit exceeded: a 10% adverse move on $18815.50 notional is
    $1881.55, above the 5% of $25088.49 equity limit ($1254.42)

`implied_var = notional * 0.10` is the right shape for a position with NO stop,
and this system has none: invariant 3 makes a computed stop mandatory, the
gateway hard-rejects without one, and the CRO's own previous constraint
re-verifies the stop is on the correct side of entry. The stop on that trade sat
1.71% away — a real worst case near $483, about a quarter of what the check
asserted.

The effect was a flat cap of `0.05 / 0.10 = 0.5x equity` notional whatever the
leverage, so two gates over one quantity disagreed: 25% at 3x (0.75x equity) and
100% at 3x (3.0x equity) were both sized by the gateway and refused by the CRO.

`_adverse_move_fraction` now derives the move from the trade's own stop distance
x a named `STOP_SLIPPAGE_MULTIPLIER` (1.5, for gapping through the trigger),
capped at the flat worst case and FALLING BACK to it when no usable stop is
present — so an unbounded position is still judged unbounded. **The 5% policy is
unchanged and still enforced against equity**; only the number compared against
it is now a measurement rather than a constant that ignores the stop. A WIDER
stop now consumes more of the limit, which is the correct direction.
`MAX_PORTFOLIO_VAR_FRACTION` is readable from the env (default 0.05, read at call
time) so raising it stays the operator's deliberate decision, and the refusal now
states the largest notional that WOULD fit — a limit that only says "no" is what
made the operator's allocation feel arbitrary.

`tests/test_cro_var_limit.py` pins the measurement, the fallback and the policy.

### Nothing counted a closed trade, so the win rate was permanently unmeasurable

`services/ai_memory.record_trade` is the only writer of `global_stats`, and its
only caller is `agents/trading_agent.trading_agent_tick` — the legacy task-based
path the autonomous system does not run. The autonomous close path is
`PositionMonitorAgent._close` -> POSITION_CLOSED, and it never touched the file.

    backend/data/ai_memory.json   total_trades 0, wins 0, trade_ledger []
    Postgres `trades`             11 closed rows carrying a realised pnl

Three readers therefore reported "unmeasurable" forever, and each reads as an
honest young system rather than a broken feed: `probability.measured_accuracy`
(so `decision.probability` was null on every run — a live trace says "only 0
resolved trade(s), need 20"), `ConfidenceAgent` (fell back to its prior every
call), and `supervisor_agent._measured_win_rate` (so Kelly used the fixed
fraction instead of the measured edge).

`record_closed_trade` is called from `ReflectionAgent.handle_event`, which is
already the POSITION_CLOSED subscriber that owns learning. It records stats and a
bounded ledger and makes NO model call — `record_trade` calls `analyze_mistake`,
and doing that here would reflect on every loss twice and spend two slots of the
40/min key budget writing one analysis. It is called BEFORE the reflection,
because the count is a fact that must not depend on a model answering, and it
never raises: the money has already moved by the time it runs.

### `trades.strategy` and `trades.run_id` were written and read by nobody

The backend has populated both for some time. `lib/tradeStore.server.ts`'s SELECT
did not name them, so they could not reach `TradeLogEntry`, and the one view that
could have shown which strategy chose a trade rendered "no strategy was selected"
on every row — including rows that had one.

And the trade-detail journey supplied SIX of `buildJourney`'s eight steps:
`risk` and `decision` were simply omitted from the object literal, so the builder
took its `unknown` branch for both — "the gateway was not reached", "the run
ended before a decision" — on EVERY trade ever displayed. Half of the missing
middle was the caller, not the data. Both are facts about the row rather than
reconstructions: a fill exists, and by invariant 1 no AI-originated trade reaches
a book without an approval. Neither asserts a DETAIL it does not have — no
passed/total count is shown, because the per-check results live in the run trace
and are not carried on the trade row.

`lib/viz/journey.test.ts` pins the builder for both branches.

### REAL AND PAPER DIVERGED IN TWO PLACES, AND ONLY THE REAL SIDE LOST

Most of this system is tab-agnostic by construction — the graph, the gates, the
sizing and the exit rules read the same constants whichever book is trading, and
the only `pos.tab != "real"` branches in `position_monitor` guard VENUE CALLS,
because a paper fill has no exchange order behind it to protect. Two things were
not, and neither was visible from the paper side.

**1. THE RESTING TAKE-PROFIT SAT WHERE THE MONITOR NO LONGER EXITS.**
`pos.take_profit` is the Risk Gateway's 5x-ATR level, and `_place_resting_tp`
used it directly. But since `PROFIT_TARGET_PCT` became the default exit,
`_check_price` closes at a FIXED PERCENTAGE instead, which is much nearer.
Measured on a live 3x SOL/USDT short: the percentage target was a 0.667% move to
120.56, while the ATR target sat at 116.96 — **5.4x further away**.

While the process is alive both books behave identically, because the in-process
monitor fires first. The divergence is exactly the window the resting order
exists for: a real trade reaching its target during a deploy, a restart or an OOM
kill would sail straight through the venue order and ride back, while the paper
book booked the win. Same settings, same symbol, different outcome, real money
only. `_effective_target` now takes whichever level is reached FIRST — and it is
NOT always the percentage one, because at low leverage a tight ATR target can sit
inside it, and taking the percentage unconditionally would move the resting order
AWAY from entry, which is the take-profit equivalent of widening a stop.

It is not re-placed when the setting changes. The exit-rules panel applies on the
next tick and the in-process monitor picks that up immediately; re-issuing every
live reduce-only order across the book to fix a window that is not currently open
is the worse trade.

**2. THE LEDGER DID NOT RECORD WHICH BOOK A TRADE CAME FROM.**
Nothing wrote `ai_memory`'s ledger until the close path was connected, so every
reader was reading an empty list and none of them could be wrong. Turning the
writer on turned the readers on — and two are tab-sensitive:

  * `risk_gateway._ledger()` feeds `validate_trade`'s DAILY-LOSS check. Unfiltered,
    a bad day on PAPER counts against the real book's limit and halts real
    trading, and a bad day on REAL money halts paper testing. Neither is a
    measurement of the book being gated.
  * `supervisor_agent._measured_win_rate` feeds KELLY SIZING. Paper fills are
    simulated against an observed price with no real slippage and no partial
    fills, so a paper win rate is optimistic relative to a real one — and an
    optimistic probability estimate driving real position size is Kelly at its
    most dangerous.

`global_stats` stays as the all-books total so every existing reader and the
`/api/memory` surface keep working; `tab_stats` carries the split and each ledger
row is stamped. A row written before the field existed is EXCLUDED from both
books rather than assumed into one: attributing an unlabelled loss to real could
halt real trading on a paper result, and attributing it to paper could let a real
daily-loss limit be exceeded. Neither guess is safe.

`tests/test_real_paper_parity.py` pins both, and asserts structurally that the
exit rules have no per-tab variant and that `_close` / `_check_price` never
branch on the book.

### The Telegram alert says what the trade IS, not just that one happened

For an operator who reads the channel instead of a dashboard, the messages
carried the fill and almost nothing else. The ENTRY read "SELL (SHORT) 155 @
121.37" and **the CLOSE never stated the direction at all** — scrolling the
channel you could not tell which way a closed position had been facing without
reading entry and exit and doing the subtraction.

Entry now leads with LONG/SHORT and carries notional AND margin at the chosen
leverage (showing one without the other is how "10k at 5x" gets misread in either
direction), the stop and target WITH their distances from entry (a bare price says
nothing about how far away it is), the risk/reward, the strategy, the entry fee
and slippage, and the Risk Gateway's entry-context snapshot — which is what turns
"the bot sold SOL" into something the operator can agree or disagree with. Close
now leads with the direction and adds hold time, the signed price move, P&L AS A
PERCENTAGE OF MARGIN ("+106.71" means something different on 1,000 of margin than
on 20,000), the strategy, and names which book the win rate counted.

**THE JOIN IS SAFE, NOT LUCKY.** None of leverage, stop, target or strategy is on
`OrderFilledEvent`; they live on `TarApprovedEvent` one hop earlier. The notifier
caches the approval and joins on the fill, and that works because
`MessageBus.publish` queues a publish made while a delivery is in flight rather
than recursing into it — so TAR_APPROVED reaches EVERY subscriber before
ORDER_FILLED reaches any. That is the same guarantee `position_monitor._pending`
depends on, and it is why this does NOT depend on the order agents are constructed
in `main.py`. The cache is bounded and an entry is dropped on close, because a TAR
that is approved and never fills would otherwise sit there forever on a 24/7
process. A fill with no cached approval still sends — it loses the terms, never
the alert, and never invents a leverage.

### A SIMULATED CLOSE FILLED AT THE WRONG PRICE, AND WHICH PRICE DEPENDED ON CONSTRUCTION ORDER

Found by exercising the running system, not by reading code — and it had been
sitting behind `main.py`'s agent ordering the whole time.

`ExecutionAgent.close_position` filled a simulated close at
`self._last_prices[symbol]` — its own cache, fed by TICK_RECEIVED.
`PositionMonitorAgent._check_price` decides to close from the tick IT received.
Both subscribe to the same event, so whether the two prices agree depends
entirely on which subscriber the bus reaches first, which is the order the agents
were constructed. `main.py` builds the executor before the monitor, so production
happened to be correct; a harness that built the monitor first measured:

    monitor decided profit-target at 122.0587   (a +0.667% move on a long)
    close filled at 121.25 — the entry price, the executor's stale tick
    booked P&L -18.80 on a WINNING move, almost exactly the round-trip fee

A profit target that fires and books a loss the size of the fees is
indistinguishable from the scratch exits this system spent weeks removing, and it
would have been read as one. This is the same hazard as the inline-delivery bug
above, and the same rule applies: do not fix it by reordering `main.py`.

`close_position` now takes `observed_price` and both close paths (`_close` and
`_take_partial`) pass the price they decided on. **REAL FILLS ARE UNAFFECTED** —
a live close is a market order and its price comes back from the venue, so
`observed_price` is read only inside the simulation branch and the "realized P&L
from the ACTUAL fill, not the trigger price" rule still holds there, because
slippage is real. For a SIMULATED fill there is no separate reality to defer to:
the observed price at the moment of the decision IS the honest fill, and it is
the one the decision was made against. It falls back to the cache when not
supplied, and refuses when neither is available rather than inventing a price.
Measured after: the same target booked +106.67. `tests/test_close_fill_price.py`.

### The full-system exercise, and what it is allowed to touch

`scratch`-style harnesses that drive the REAL bus against the REAL Postgres are
the only thing that has found several of the bugs in this file — the dead model,
the CRO's VaR cap, this close-price bug. They are worth running. But one of them
ran against the operator's LIVE paper book and left 11 rows in `trades`, an
orphaned watch row, and a blended position, because it opens on the same symbol
the operator already holds and `apply_paper_fill` keys positions BY SYMBOL.

Two things make that recoverable, and both are worth keeping:

* **The graph path writes a `run_id` and the event path does not.** While the
  deployed backend still takes every trade through the event path, that field is
  an exact discriminator between "the operator's agent did this" and "a harness
  did this". Cleanup scoped on it removed exactly 11 rows and touched nothing
  else.
* **`scripts/repair_paper_book.py`** reports the divergence between the watch
  list and the book and, with `--confirm`, restores the book from it.

It also produced a MIS-ATTRIBUTION worth recording, because the same trap is
waiting for the next reader: a close of the operator's position at +34.02 looked
like the harness's doing and was NOT — it was the live backend, on a real tick,
through its own 2% target (122.43 against a 119.88 entry is +2.13%). The run_id
split is what settled it. Check the discriminator before concluding a harness
caused something.

### The watchlist has TWO seed sources, and only one of them was there

`memory_prefs`, `paper_account` and `trading_controls` all carry a seed row in
`db/schema.sql`, so a full reset empties them and the next `init_db` puts them
straight back. `watchlist` had none — making it the ONE table where a reset was a
permanent loss, with nothing saying so. A reset on 2026-09-26 erased it.

Seeding it exposed the second writer. `components/MarketData.tsx` mirrors the
BROWSER's copy back to Postgres on every change, so whenever the table is EMPTY
an open tab refills it from `lib/constants.DEFAULT_WATCHLIST`. Within seconds of
the schema seeding five crypto pairs, a tab wrote NVDA and SPY back on top and
the table held seven rows with no indication where the extra two came from.

The two lists are now identical and `lib/watchlistSeed.test.ts` fails when they
drift — the same arrangement, and the same hazard, as the ATR multipliers in
`lib/riskManager.ts` and `backend/core/risk_manager.py`.

**THE EQUITIES ARE GONE ON PURPOSE.** This agent trades crypto perpetual futures
through ccxt and cannot open a position in NVDA or SPY at all, so listing them
offered the operator a session symbol that every entry path would then refuse —
which reads as the agent being broken rather than as the instrument being
impossible. **BTC STAYS AND IS STILL NOT TRADEABLE**, for the reason the
tradeable-universe section above gives: it is the benchmark every alt decision
reads, and "what needs prices?" is a different question from "what may we open?".
### Paper trades with REAL fills — the Bybit testnet mirror

A simulated fill books at the last observed price, instantly, in full. That is
honest bookkeeping and also the most flattering possible execution: no spread
crossed, no slippage, no partial fill, no minimum size, no leverage rejection, no
rate limit, no venue outage. Every one of those is a real cost that appears on
day one of real money and on none of the paper days before it.

`services/paper_testnet` + Settings -> "Connect to Bybit testnet". With it on, a
PAPER entry places a real market order on Bybit's TESTNET and the paper book is
credited with the price the exchange returned. Same book, same P&L, same panels —
the fill simply stops being a model. Closes are mirrored too, reduce-only,
because a mirrored entry that closes only locally leaves a real position open on
the testnet account which then drifts from the paper book.

FOUR PROPERTIES, EACH ENFORCED RATHER THAN DOCUMENTED:

1. **Unreachable while `LIVE_TRADING` is on.** The execution agent consults it
   inside `if self.simulation_mode:`, which is false whenever live trading is on.
   Asserted structurally, because the guarantee IS the code's shape.
2. **It can never touch mainnet.** `bybit` and `testnet=True` are HARDCODED, not
   read from `EXCHANGE_ID` — a mirror a config typo could point at mainnet is not
   a testing aid. Binance is not an option anyway: ccxt dropped its futures
   testnet, which is why this project's Binance order path is still unverified.
3. **It never blocks a paper trade.** Any failure — outage, refused size, expired
   key — falls back to the simulated fill. A paper account that stops working
   because a sandbox is down is the worse failure.
4. **The fallback is visible.** `trades.exchange_order_id` is this system's
   discriminator: set means a venue order stood behind the row, NULL means it
   did not. **THAT WAS ASSERTED IN FOUR PLACES AND TRUE IN NONE UNTIL
   2026-09-30.** `order_id` is a `uuid.uuid4()` minted at the top of
   `_execute_tar` and only REPLACED when a venue returns its own id, so it was
   non-NULL on every row — simulated, mirrored or live alike. This file, the
   `paper_testnet` docstring and the Settings panel's footer all told the
   operator otherwise, and it is the field you reach for to answer "was this
   paper result real?". `_execute_tar` now tracks `venue_backed` and writes the
   column only when one was. The uuid is still the CORRELATION id on the bus and
   in `execution_quality` — a simulated fill needs one to be traceable — it just
   stops being written into the column that means "the venue acknowledged
   this".

THE TOGGLE VERIFIES WITH A REAL AUTHENTICATED CALL rather than checking that a
key exists. A key can be revoked, lack trade permission, or be a MAINNET key
pasted into the testnet slot, and all three look identical until an order is
refused. Enabling without credentials is REFUSED — a switch that reports success
while every order it routes is rejected is the `simulation_mode` failure again.

**`pos.tab != "real"` STOPPED BEING THE RIGHT QUESTION.** Six copies of it
guarded the venue calls in `position_monitor`, and they all meant "is there a
real order behind this position?". With the mirror on, a paper position genuinely
exists at the testnet, so `_venue_backed()` replaces them and `_venue_for()`
routes each position's orders to ITS venue. Leaving the old guard would open a
real testnet position with NO stop at the venue — the exact gap the resting stop
exists to close — and would make the test unfaithful in the one direction that
matters: it would look safer than the real thing. Sending a mirrored position's
stop to the MAINNET client would be worse still: live orders against a position
that does not exist there.

One deliberate asymmetry with the live path: a leverage refusal does NOT abort a
mirrored order. On mainnet, filling at a leverage we know is wrong is trading on
a false number and the trade aborts. On testnet the position is play money and a
less-faithful mirror still beats no mirror.

`tests/test_paper_testnet.py` pins all four properties and the routing.

### The scorer knew nothing it had already measured

`services/strategy_performance` closes the learning loop correctly and had
never produced a number: it needs `MIN_SAMPLE` (20) real closed trades per
strategy and `trades` holds zero. So all eleven profiles carried
`historical_success_rate=None`, the 0.2 track-record weight returned the neutral
0.5 for every strategy on every run, and selection was decided entirely by
conditions-fit. Read from the operator's live session on 2026-09-30:

    "DO NOT TRADE: the Grid setup is LONG but the specialist panel reads
     NEUTRAL at 0.05."

In a Range regime the conditions-fit scorer keeps choosing Grid, Range and
MeanReversion — the three worst strategies in this project's OWN stored backtest
(Grid -0.206R, Range -0.184R, MeanReversion -0.103R) — and the specialist panel
then correctly refuses to act on them. Nothing was broken. The agent simply had
no way, at SELECTION time, to use what it already knew from `backtests/`.

`services/strategy_priors` carries it there. `opportunity._rate` asks
`strategy_performance` first and falls back to the prior.

**WHY THIS IS NOT AN INVARIANT-5 VIOLATION**, and it is the same argument
`strategy_performance` makes: deterministic arithmetic over a committed file,
no model consulted (asserted against the module's source), and it cannot invent,
edit, disable or author a strategy — it supplies one field Section 11.3 already
lists as required. A human ran `scripts/run_backtests.py` and committed the
result; nothing here generates the evidence it reads.

CLAUDE.md already said "a backtest INFORMS; it does not deploy", and the module
is built around that sentence:

* **A LIVE MEASUREMENT ALWAYS WINS.** The prior is consulted only when
  `strategy_performance` has nothing usable for that strategy, so `MIN_SAMPLE`
  still governs promotion exactly as before. Pinned by asserting the ORDER of
  the two lookups in the source.
* **IT IS SHRUNK HALFWAY TOWARD NEUTRAL.** The backtest is in-sample, gross of
  fees, and was measured over a mostly trending window — `run_backtests.py` says
  so in its own output. `effective_n` is capped at the same 20-trade floor, so a
  1,000-candle run buys no more influence than the minimum live sample would:
  more backtested trades is more of the same window, not more independent
  evidence.
* **NO BACKTEST MEANS NEUTRAL, NEVER ZERO.** Same rule as a missing live record.

**THE SHRINKAGE TARGET IS DERIVED FROM THE SCORER'S SCALE, AND THE FIRST VERSION
GOT IT WRONG IN AN INSTRUCTIVE WAY.** It anchored on break-even (33.3%), which
is BELOW the win rate `_track_record_score` maps to 0.5 (37.5%, being
`TRACK_RECORD_FLOOR_WIN_RATE + 0.5 * TRACK_RECORD_SPAN`). So every strategy —
including the profitable ones — scored lower than an unmeasured one, the whole
field drifted toward `MIN_SCORE_TO_SELECT`, and the agent would have traded LESS
rather than better. Those two constants are now NAMED and imported rather than
restated, because two numbers that must agree in two files is exactly how
`lib/riskManager.ts` and `core/risk_manager.py` drifted apart on the ATR
multipliers.

**THE MEASURED EFFECT, STATED HONESTLY BECAUSE IT IS SMALLER THAN IT SOUNDS.**
Against the committed 2026-09-06 backtest:

    Scalping   38.7% raw -> 38.1% shrunk -> +0.003 on the final score
    Momentum   37.5%     -> 37.5%        ->  0.000
    Grid       26.5%     -> 32.0%        -> -0.031
    VWAP       22.4%     -> 30.0%        -> -0.043

It is ASYMMETRIC, and that is the conservative direction: the neutral-equivalent
rate (37.5%) sits above the backtest's best performer, so the prior mostly
DEMOTES strategies the backtest says lose rather than promoting ones it says
win. Best-to-worst spread on the final score is 0.046 — a tie-breaker between
two strategies that both see a setup, and enough to push a marginal proposal
below `MIN_SCORE_TO_SELECT` (0.35). It is NOT an override, by construction:
conditions still carry 0.8. **It will not stop Grid being proposed in a market
where Grid is the only thing seeing a setup.** It stops Grid being preferred to
Breakout when both do.

`HISTORICAL_UNAVAILABLE` gained a sibling for the same
do-not-state-something-false reason the note was made conditional in the first
place: its text claims "scores reflect current-conditions fit only", which is a
false statement about a run that used a prior. `HISTORICAL_FROM_BACKTEST` says
which evidence was actually used, and a test asserts the two never both appear.

`GET /api/graphs/strategy-performance` returns the prior under `backtestPrior`,
ALONGSIDE the realised numbers and never merged into them, carrying the caveats
`run_backtests.py` prints and a JSON file does not preserve on its own. "38%
backtested" is a claim about a 1,000-candle window in September; "38% realised"
is a claim about this account's money, and a reader who cannot tell them apart
will trust the wrong one.

`tests/test_strategy_priors.py` pins all four properties.

### An external audit found eleven real defects, and they share one shape

A third-party audit (2026-09-30) ran the whole suite green — 2,059 backend, 469
frontend, tsc, build — and then found eleven confirmed defects with its own
scenarios. Every one was verified against the source before anything was
changed, and they are worth reading together because they are the SAME BUG
ELEVEN TIMES:

> a value is carried all the way to the decision point, and then not used.

    close_position(tab=...)     branched on a process-wide flag
    specialist_portfolio        hardcoded tab = "paper"
    load_portfolio              read `side` from a SELECT that never asked for it
    supervisor's exit branch    read direction from the SIGN of a quantity
    paper_testnet.place         substituted the requested qty for the filled one
    _execute_tar                ignored the paper book's refusal
    close_position (live)       checked the price and not the filled quantity

In each case the code LOOKS like it is using the right input. That is why a
green suite could sit on top of them, and why the tests added for them
(`tests/test_audit_findings.py`) assert against the INPUT REACHING THE DECISION
rather than against a happy path.

**THE TWO THAT COULD MOVE REAL MONEY.**

*Execution routed by the global live/paper setting, not by the position.* Every
routing decision in `execution_agent` was `if self.simulation_mode:` while `tab`
was carried on the very same call. So:

    a PAPER position is opened while LIVE_TRADING is off
    the operator turns LIVE_TRADING on
    the monitor's stop fires on that paper position
    -> the close takes the LIVE branch, because the flag flipped
    -> a reduce-only market order is sent to MAINNET

`reduceOnly` bounds it — it cannot OPEN anything — but it is not harmless: if
the operator holds a real position in the same symbol, that order closes part of
the REAL one to satisfy a paper stop, and the paper book books its own simulated
close on top. Both books move on one event and neither is right.
`routes_to_venue(tab)` is now the single predicate and needs BOTH terms:
`tab == "real"` stops a paper order reaching a venue, and `not simulation_mode`
stops the backtest engine reaching one however a position is labelled.

One consequence: the testnet mirror's property 1 (unreachable while LIVE_TRADING
is on) was a consequence of the branch's SHAPE and is now an EXPLICIT term in
the condition. A guarantee that holds only until someone restructures the branch
is not a guarantee, and `tests/test_paper_testnet.py` asserts the condition
rather than the ordering of two substrings.

*A price is not a close.* The live close checked `result.ok` and
`average_price` and returned the fill — but never `filled_qty`. The caller reads
a non-None return as "the position is flat", so a reduce-only close that filled
0, or 30 of 100, deleted the watch row, cancelled the resting stop AND
take-profit, published POSITION_CLOSED and booked a realised P&L against a
quantity that never traded, **while the residual stayed open at the exchange
with nothing enforcing its stop**. That is the precise failure the resting stop
and the monitor both exist to prevent, reached by reporting success. A shortfall
now returns None, which is the retryable answer: the monitor keeps watching and
closes again next tick, and `reduce_only=True` is what makes the retry safe —
it can only ever shrink what is actually there. The tolerance is RELATIVE
(0.999) because a venue's step size legitimately trims the last fraction.

**THE REST, EACH WITH THE CONSEQUENCE THAT MADE IT WORTH FIXING.**

* `specialist_portfolio` hardcoded `tab = "paper"` and is the ONLY writer of
  `portfolio_state`, which the Supervisor (Phase 27) and the Risk Gateway (Phase
  28) both read. Every real-money decision was made against the paper book's
  cash, exposure and positions. Its equity was also still `cash + notional` —
  the 1x-only formula removed from `book_equity` and from the TS side, which
  survived here and is the number the gateway sizes a fraction of. It is
  `cash + locked margin` now, with the absent unrealized term NAMED in the
  evidence rather than zero-marked, because this node has no per-symbol marks
  and fetching them would be a second market-data path inside one run.
* `load_portfolio`'s SELECT omitted `side`. The row builder reads it
  defensively (`if "side" in r.keys()`), so it took the "buy" default on every
  row and **every stored short came back from a restart as a long**. Same shape
  as the `TarApprovedEvent` fields that were passed but never declared: a
  defensive read of a value that does not arrive is indistinguishable from a
  legitimate absence.
* The graph Supervisor's exit branch read `qty > 0` as LONG. The book stores a
  POSITIVE quantity plus an explicit `side` — added because it could not
  represent a short at all otherwise — so every short read as a long and the
  confident LONG verdict that should close a short was discarded. One-sided and
  therefore invisible from the winning side: longs exited on an opposing view
  exactly as designed, shorts never did.
* `paper_testnet.place` did `float(filled) if filled else float(qty)`, so an
  order the testnet accepted and filled NOTHING came back as a complete fill of
  everything asked for. That is exactly the flattering execution the mirror
  exists to remove.
* `_execute_tar` ignored `apply_paper_fill`'s refusal and published ORDER_FILLED
  anyway, so an unfundable open left the trade log, the monitor and the book
  disagreeing — with the component holding the MONEY as the one saying no. It
  now stops, and removes its own trade row, when nothing happened anywhere; when
  a REAL order stands behind it (mirrored) it publishes and logs CRITICAL,
  because an unwatched real position is worse than a book that disagrees.
  `_apply_paper_fill` had to change its return type for this: `Optional[float]`
  meant `None` for both "refused" and "this was an open, which has no realised
  P&L", so the refusal was unobservable.
* `execution_service._close` called `close_position` directly, which places the
  order and settles the book and does NOTHING ELSE. The closed-trade row, the
  watch-row deletion, the resting stop/TP cancels and POSITION_CLOSED — which
  drives reflection, the learning ledger and the Telegram alert — all live in
  `PositionMonitorAgent._close`. A graph-driven exit therefore left a STALE row
  in `monitored_positions`, and that row is not inert: `may_open_new_position`
  counts it, so the slot the exit was taken to free stayed occupied, and the
  trade produced no lesson. It routes through `close_tracked` now, and the
  direct call REMAINS as the fallback — a position the monitor is not tracking
  still has to be closable (invariant 4).
* `_handle`'s idempotency check and its `_submitted[basis] = ...` were separated
  by three awaits, and every await is a yield point. Two tasks carrying the same
  plan both passed the duplicate test before either recorded it: one plan, two
  TAR submissions, one position opened twice at full size. The basis is claimed
  before the first await now. **A close is deliberately exempt** — `_close`
  withholds its basis on a wiring failure precisely so the exit stays retryable.
* `POST /live-trading/enable` checked `exchange_client`, the older Binance-only
  client, and named `BINANCE_API_KEY` in the refusal. The order path is
  `services/venue`, whose credentials are PER VENUE. Both directions were wrong
  and one is dangerous: a fully configured Bybit deployment was refused for the
  absence of Binance keys, and leftover Binance keys would have PASSED the check
  on a Bybit deployment with no Bybit keys at all.
* `ReflectionCompletedEvent` carried no symbol, so `HypothesisAgent._symbol_from`
  returned `"unknown"` — and every hypothesis this system has ever saved is a
  research record about a trade with the field naming its market missing. The
  event DECLARES `symbol` now (declares, because Pydantic v2 silently drops an
  undeclared kwarg — the `TarApprovedEvent` lesson), and a missing value is still
  `"unknown"` rather than anything plausible.
* The Settings panel said **"Connected to Bybit testnet"** directly above
  **"Verification failed."** The setting deliberately STAYS ON when verification
  fails — reverting it would hide a fixable problem behind a switch that
  silently refused to move — but an unverified mirror falls back to simulated
  fills, and the whole point of the toggle is to trust that paper fills are
  real. It reads "Enabled but NOT verified" now.

**AND THE CYCLE COUNTER WAS MEASURING THE WRONG THING, WHICH COST TWO DAYS.**
`session.cycles_run` increments at the top of every 12s poll — before the pause
check, the equity read, the target/floor checks, the open-position check, the
daily-target lock and the decision interval. The audit reproduced 10,001 cycles,
0 analysis calls and 0 trades on a PAUSED system. "9,000 cycles and no trade"
reads as nine thousand rejected decisions and may be zero attempted ones, and it
is what sent the search to the decision logic rather than to the gate that was
actually refusing. `analyses_run` now counts graph runs and the panel shows the
funnel — polls, decisions, approved plans, fills — because any one of those read
alone is misleading. `trades_opened` also moved: it counted a PUBLISHED PLAN,
which is two gates and a fill early (the CRO was rejecting every one of them on
GLOBAL_VAR_LIMIT), and now counts the flat -> holding transition, which is the
only fill this loop can observe. `plans_approved` keeps the old meaning under an
honest name.

WHAT THE AUDIT GOT WRONG, for the record, because checking mattered: it reported
the zero/partial-fill defect as applying to execution generally. The OPEN path
already treated a missing or zero `filled` as a non-fill and had a comment
saying why; only the CLOSE path was affected.

### The fixed profit target was reversed, and both decisions were right

`PROFIT_TARGET_PCT` shipped OFF, was defaulted to 2.0, and is now 0 again. That
is not churn — each step corrected the one before, and the arithmetic for the
last one is worth keeping because it is not obvious.

It was defaulted ON because 53.4% of trades were closing at ~0.00: the scale-out
banked half at +1R, moved the runner's stop to break-even, and the runner
scratched. A fixed target closes the WHOLE position and removes that.

The cost nobody had computed: the target is a percentage of MARGIN, so the PRICE
move it needs is `PROFIT_TARGET_PCT / leverage` — while the stop stays at 2.5x
ATR and does NOT shrink. They collide as leverage rises. Measured on a live
XRP/USDT session (ATR 0.504%, stop 1.26%):

    2.0% at 10x  ->  0.20% target vs 1.26% stop  ->  93.2% break-even
    2.0% at  3x  ->  0.67% target vs 1.26% stop  ->  70.6% break-even
    0 (ATR pair) ->  2.52% target vs 1.26% stop  ->  36.0% break-even

Measured live win rate at the time: 54.5% (6 of 11). A 93% break-even is losing
by construction.

**0 DOES NOT MEAN "NO TARGET", and the Settings help text now says so.** Every
position always carries an ATR stop (2.5x) and an ATR target (5.0x), checked on
every tick by `_check_price`. This setting only ever added a NEARER exit that
overrode the target. Turning it off hands the exit back to the ATR pair, which is
2:1 BY CONSTRUCTION at every leverage and adapts to each instrument's own
volatility — the property a fixed percentage cannot have. To keep 2:1 with a
fixed target it has to be about `3.6 x leverage`.

**`PARTIAL_TP_FRACTION` HAD TO MOVE WITH IT (0.5 -> 0).** The scale-out is gated
on `PROFIT_TARGET_PCT <= 0`, so it was dormant only BECAUSE the target was on.
Turning the target off alone would have woken it and restored the exact failure
the target was introduced to remove.

A TESTING LESSON FROM THE SAME CHANGE: `tests/test_partial_tp.py` pinned the
profit target off in its fixture but INHERITED `PARTIAL_TP_FRACTION` from the
default. When that default moved to 0 the scale-out stopped firing and four tests
failed — a file testing the scale-out mechanism had been relying on it being the
default. A test that reads its own enablement from a default is really a test of
the default, and it breaks the moment an operator changes their mind.

### A session scans SEVERAL coins now, because one coin is flat most of the time

The operator asked for more trades in the dead time. Measured on their live
XRP/USDT session over 35.5 hours, before changing anything:

    6,806 polls -> 2,397 graph runs -> 3 approved plans -> 3 trades  (1 in 799)
    in a position   8.8h (35%)      gaps between fills: 11.5h, 4.5h
    flat, hunting  15.9h (65%)      total +769.72 on 10,000 (+7.7%)

**THE REFUSALS WERE NOT CLOSE CALLS, AND THAT IS WHY THE FIX IS NOT A LOWER
BAR.** Panel confidence on 46 of the last 50 decision cycles ran 0.00-0.12
against a 0.60 floor — five times below the *easiest* regime threshold, and XRP
needs 0.75 in a Range. The selected strategy was Range or Grid on 43 of those
46. All three fills were **Breakout**: the three times XRP actually broke out.

So the system was working. Lowering the threshold buys entries in precisely the
regime this project's own backtest says the range strategies lose money in
(Grid -0.206R, Range -0.184R, MeanReversion -0.103R), and the three selective
trades returned +7.7% in a day. The lever for trade COUNT is more instruments.

`TradingSession.watch_symbols` + `scan_list()`. While FLAT, the loop rotates:
one graph run per decision interval, pointed at the next coin in turn.

**THE ROTATION IS COST-NEUTRAL, AND THAT IS THE WHOLE DESIGN.** It runs the
graph exactly as often as before. Five coins cost the same LLM budget and the
same share of the 40/min rate limit as one — the alternative, analysing all five
per interval, is 5x the spend for no extra edge, because a breakout takes
minutes to develop and checking each coin every ~4 minutes instead of every ~50
seconds misses nothing. `tests/test_session_symbol_rotation.py` asserts the
decision is NOT inside a loop over the scan list, and that `analyses_run` still
increments exactly once per decision.

**THE SAFETY-CRITICAL PART IS THE TICK SUBSCRIPTION, AND IT IS THE SAME BUG THIS
FILE ALREADY RECORDS.** `PositionMonitorAgent` enforces every stop by reacting
to `TICK_RECEIVED`, and `live_market_data` is the ONLY publisher of that event.
A position in an unsubscribed instrument receives no ticks, `_check_price` never
runs for it, and **its stop can never fire** — while the monitor still lists it
as watched and the dashboard still shows its stop, so nothing anywhere reports a
problem. That happened once already with a hardcoded three-symbol list. A
rotating session can open in ANY coin on its list, so `live_market_data` now
adds `session.scan_list()` rather than `session.symbol`, with an `AttributeError`
fallback for a session restored from before the field existed.

Three smaller properties, each with a reason:

* **One position at a time, checked across EVERY scanned symbol.**
  `_any_open_position` wraps `_has_open_position` over the whole list, because
  with a rotation the open position may be in a different coin from the one
  about to be analysed. Checking only `session.symbol` would reach the Risk
  Gateway with a second entry — which it refuses, but only after a full 24-node
  run has been spent to arrive at a no. It fails CLOSED, inheriting
  `_has_open_position`'s "True when it cannot tell".
* **An untradeable extra is REFUSED, never dropped.** Dropping it would tell the
  operator the session covers five coins while it scanned four. BTC is the live
  example — the benchmark every alt decision reads, deliberately untradeable, and
  55 doomed BTC graph runs were measured before `start_session` began refusing.
* **Every decision line names its coin** (`[SOL/USDT] DO_NOT_TRADE: ...`). With
  a rotation the log interleaves instruments, and "the Grid setup is LONG but
  the panel reads NEUTRAL at 0.05" is unreadable when the reader cannot tell
  which coin it was about. It was omitted before because a session had one.

**EMPTY IS EXACTLY THE OLD BEHAVIOUR**, for every existing session, every
caller, and every row restored from before the field existed.

A TESTING LESSON FROM THE SAME CHANGE, twice over. The untradeable-extra test
first passed for the wrong reason — `tests/conftest.py` CLEARS
`UNTRADEABLE_SYMBOLS` so the many tests using BTC as a generic symbol are not
refused, so the refusal that fired was the unrelated *target-below-equity* check
against a 25,000 paper book. The test now sets the blocklist itself and asserts
the message names BTC *and* the rotation. And `StartSessionRequest.symbols` was
typed `Optional[List[str]]` without importing `List`: Pydantic left it an
unresolved `ForwardRef` and the route would have 500'd on the first request —
while `model_fields` still reported the field as present, so the obvious check
passed. **A field is only wired when a value round-trips through it.**

### What raises PROFIT, as distinct from trade count

The same operator asked for both in one sentence, and they are different levers
with different risks. Trade count is the rotation above. Size is
`MAX_PORTFOLIO_VAR_FRACTION`, and it is NOT exposed in the UI — it is a
deliberate `.env` decision, because raising it raises the loss on every stop-out
by the same multiple.

Measured on the three real trades: the gateway sizes the FULL balance
(`$10,259 margin x 10x = $102,590 notional`) and the 5% VaR policy then caps it
at 2.2-4.2x equity — 22-42% of the balance as margin. On two of three it bound
at 99.5% of the budget, which is `e6d06c2` working as written. A second
reduction follows it: `volatility.RISK_MULTIPLIER` (`HIGH: 0.6`) multiplies the
SIZE afterwards, which is why trade 2 used only 60% of its VaR budget while the
others used 99.5% — a reader checking only the VaR arithmetic cannot reproduce
that trade.

    MAX_PORTFOLIO_VAR_FRACTION   deployed            a stop-out costs
                0.05 (default)   42% / 18% / 40%     3.3% / 2.0% / 3.3%
                0.10             84% / 36% / 80%     6.6% / 4.0% / 6.6%
                0.12            100% / 43% / 96%     7.9% / 4.8% / 8.0%
                0.17            100% / 60% / 100%    7.9% / 6.7% / 8.3%

**0.12 IS WHERE FULL DEPLOYMENT IS REACHED. Above it only the high-volatility
trade improves, and only to 60%**, because the volatility multiplier is not a
risk budget and does not read this variable. The same three trades return +8.7%
at 0.05 and about +19% at 0.12 — and the one loss grows from -137 to about -340.

### The mirror runs on BINANCE testnet now, and ccxt cannot take it there

The operator supplied Binance futures testnet credentials and asked for the
Settings toggle to route paper fills there. CLAUDE.md already said Binance was
"not an option anyway: ccxt dropped its futures testnet" — that was an
INHERITED claim, and the rule in this file is to verify rather than repeat it,
because the same note once wrongly said `api.binance.com` was unreachable and
hid a real bug for months.

Verified, and the inherited claim is RIGHT — with a sharper and more dangerous
reason than it recorded:

**1. `set_sandbox_mode(True)` IS HARD-REFUSED.** ccxt 4.5.75:

    NotSupported: binanceusdm testnet/sandbox mode is not supported for
    futures anymore ... consider using the demo trading instead

**2. OVERRIDING `urls['api']` LOOKS LIKE IT WORKS AND SILENTLY REACHES
MAINNET.** This is the one worth knowing. With every `fapi*` entry repointed at
the testnet, `load_markets()` SUCCEEDED and `fetch_balance()` then returned

    AuthenticationError: binanceusdm {"code":-2008,"msg":"Invalid Api-Key ID."}

The key is valid on the testnet, so that error meant the request had gone
somewhere else. Intercepting the dial showed where:

    https://api.binance.com/sapi/v1/capital/config/getall

`binanceusdm.fetch_balance` routes through `sapi` — a MAINNET SPOT host that no
`fapi*` override touches. ccxt's url map holds 22 entries across five hosts, so
repointing the ones you happen to think of leaves authenticated requests going
to the live exchange with whatever keys are configured. That is precisely the
hazard `paper_testnet` property 2 is built around, except it is ccxt's own
routing doing it rather than a config typo.

So `services/binance_testnet` is a DELIBERATE, NARROW EXCEPTION to "no agent
talks to an exchange directly, ever": a direct signed-REST client with ONE
hardcoded host and no mainnet sibling to fall back to. There is nothing to
override and nothing to get wrong, and
`tests/test_binance_testnet_mirror.py::test_the_module_contains_exactly_one_host_and_it_is_the_sandbox`
asserts that against the source — the exception stops being justified the
moment a second host appears. **That test's first run failed on
`api.binance.com` appearing in the module's own DOCSTRING**, where the mainnet
host is recorded as the finding; it strips comments and strings with `tokenize`
now, because a mention is not a call and the explanation has to keep naming the
host it warns about.

**THE CLOCK SKEW LOOKS EXACTLY LIKE A BAD KEY.** The first signed probe
returned `{"code":-1021,"msg":"Timestamp for this request is outside of the
recvWindow."}` — which reads as a credential problem and is not one. This
machine's clock is **33.2 seconds behind** Binance's server, and every signed
request would have failed with perfectly valid keys. `_server_offset()`
measures it, re-measures on a cadence, and a `-1021` forces one re-measure and
a single retry. Same class as the `-2008` above: an error whose text sends you
to the wrong file.

**WHAT IS VERIFIED AGAINST THE REAL SANDBOX**, not a fixture — a full round
trip, twice:

    open 79.5 XRP @ 1.5099   (order 3513737131)
    position present at the venue, buy 79.5 @ 1.5099
    reduce-only close @ 1.509
    account flat, balance 5,000.00 -> 4,999.83

That -0.17 on a $120 notional is real spread and fees, and it is the whole
point: a simulated fill reports that cost as zero. The mirror also carried the
venue's **79.5** when 79.6 was requested — the step-size truncation being
honest rather than rounding up to what was asked, which is the mistake
`paper_testnet.place` already made once.

**CORRECTION (2026-10-03): Binance demo supports protective orders.**
The regular `/fapi/v1/order` endpoint rejects conditional types with -4120;
the documented route is `/fapi/v1/algoOrder`, not `/fapi/v1/algo/order`.
The adapter now uses `https://demo-fapi.binance.com`, creates stop/target
algo orders and cancels them by algoId. Actual long and short demo round trips
verified both protective legs and ended flat with no open orders.

The earlier 79.6 -> 79.5 quantity reduction was a binary-float truncation bug,
not desirable venue rounding. Decimal arithmetic now preserves valid lots.
Clock retries are bounded to one, and demo ticks/candles use the demo host.
See `docs/BINANCE_FUTURES_DEMO.md` and `scripts/binance_demo_verify.py` for
setup and repeatable verification. The application mirror remains opt-in.

**TWO TESTS WERE PASSING BECAUSE A VARIABLE WAS EMPTY**, and populating
`BINANCE_TESTNET_*` exposed both — the `LLM_*` isolation lesson again:

* `test_paper_testnet`'s fixture now PINS `PAPER_TESTNET_VENUE=bybit`. That
  file is entirely about the Bybit branch, and
  `test_enabled_without_credentials_is_not_active` cleared BYBIT's keys and
  then asked whether the mirror was active — while the mirror had moved to
  Binance and was reading real keys out of `.env`. A test that reads its own
  enablement from a default is really a test of the default.
* `test_venue`'s `test_the_public_client_carries_no_credentials` builds
  `Venue(testnet=True)` and asserted `private.apiKey == "bn-key"`. It passed
  for years only because `BINANCE_TESTNET_API_KEY` was EMPTY, so `_credentials`
  fell through to the mainnet pair — it was exercising the fallback while
  claiming to check which client carries credentials. It clears the testnet
  pair explicitly now.

That second one also made a documented guarantee TESTABLE FOR THE FIRST TIME.
`_credentials`' fallback is one-directional — *"Mainnet never reads the testnet
variable, so a testnet key can never be reached by a client that is about to
spend real money"* — and with both variables empty the two branches returned
the same thing, so nothing could assert it. `test_a_MAINNET_client_never_reads_the_testnet_key`
pins it now, and it is the direction that costs money if it ever breaks.

`PAPER_TESTNET_VENUE` selects the sandbox (`binance` default, `bybit` still
supported), read at call time, with an unrecognised value falling back and
WARNING rather than silently disabling a mirror the panel reports as on. Both
branches are sandboxes, so the fallback cannot reach mainnet. The Settings
panel picks the venue, and `POST /api/admin/testnet` sets it BEFORE checking
credentials — checking Bybit's variables and then switching to Binance would
refuse a correctly configured mirror, or accept one with no keys at all.

### A $2 account is BELOW the venue's own floor, and that is why it barely traded

The operator: *"24 hours only 2 trades ... improve it fully"*. Read from the
live session before changing anything:

    22.7 hours -> 4,270 polls -> 1,855 graph runs -> 27 APPROVED plans -> 2 fills
    watch_symbols: []          panel confidence, last 50 decisions: median 0.125

THREE SEPARATE CAUSES, and only the first is the one that gets guessed at.

**1. 25 OF 27 APPROVED PLANS DIED SILENTLY AT THE VENUE'S MINIMUM.**
`execution_service._handle` step 4 quantises every plan — paper included,
deliberately, because a paper fill the real venue would reject is not a
rehearsal — and returned with NO LOG LINE. `plans_approved` incremented,
`trades_opened` did not, and nothing connected them.

The cause is arithmetic rather than a fault. Broker-style sizing gives a
notional ceiling of `fraction x equity x leverage` = $19.18, and the CRO's VaR
budget then caps it at `equity x VAR / (stop% x 1.5)`:

    equity $1.92, VaR 0.05        stop 1.0%  1.5%  2.0%  2.5%  3.0%
    notional                          6.40  4.27  3.20  2.56  2.13
    XRP/SOL/DOGE/ADA/SUI minimum      5.00 -- so only the tightest stop fits

XRP's 2.5-ATR stop sits at 1.5-2.5%, so almost every ordinary decision produced
an order the venue would refuse. The two that filled were the moments the stop
happened to be tight. `MAX_PORTFOLIO_VAR_FRACTION=0.12` lifts the whole row to
$5.12-$15.36 and clears it everywhere.

**THE BETTER FIX IS MONEY, NOT A HIGHER VaR, and it is worth saying plainly.**
At $5 of equity the SAFE 0.05 budget already clears every stop width
($5.56-$16.67). Raising the VaR fraction buys the same unblocking by doubling
the loss on every stop-out (~2.7% -> ~6.4% of the account, so the 30% drawdown
limit tolerates ~5 consecutive losses instead of ~11). Funding the book past
about $5 is strictly the safer of the two, and past ~$25 the venue minimum
stops being a consideration at all. **This system has a practical account
floor, set by the exchange and not by anything here.**

**2. ONE COIN, AND ONE COIN IS FLAT MOST OF THE TIME.** `watch_symbols` was
empty, so the rotation built for exactly this was deployed and unused. The 50
most recent decisions were all XRP, all `the Grid setup is LONG but the
specialist panel reads NEUTRAL/SHORT`, at a median confidence of 0.125 against
a Range threshold of 0.75.

**THE PANEL-DISAGREEMENT REFUSALS ARE A RED HERRING, and measuring that is what
stopped a bad fix.** The obvious reading is that the scorer picks a LONG setup
while the panel reads SHORT, so selecting a strategy that AGREES would trade.
It would not: ZERO of those 50 cleared even the easiest regime threshold
(0.60), so an aligned thesis would have been refused one step later at the
confidence gate. Choosing whichever strategy matches the panel would also make
the disagreement check vacuous — the panel would agree by construction — for no
extra trade. The same arithmetic rules out swapping Grid for a directional
family: 0.09 fails 0.75 whatever name is on it.

So the lever is INSTRUMENTS, and it is the one lever that does not lower a bar.
The session now runs XRP/SOL/DOGE/ADA/SUI. Within fifteen minutes it had
produced a decision on all five, and the rotation is cost-neutral by design:
one graph run per decision interval, pointed at the next coin in turn.

**A QUIET COIN IS CHEAP, which is what makes a wide rotation affordable.**
Measured on DOGE: the run ended at node 9 of 24 in 1.6s with ZERO LLM calls,
because `strategy_scoring` found nothing above `MIN_SCORE_TO_SELECT`. A coin
that reaches the full panel costs ~19s and two model calls. Adding instruments
mostly adds the cheap kind.

**3. A SESSION COULD BE STARTED ON A COIN THE ACCOUNT CAN NEVER OPEN.**
`tradeable_universe` answers "may we open this?"; nothing answered "could we,
at this account size?" — and a NO to the second is just as permanent and was
just as silent. Measured against ccxt's parsed limits, cross-checked against
the raw Binance filters in the same market object:

    XRP  min order $5.00   SOL $5.00   DOGE $5.00   ADA $5.00   SUI $5.00
    BNB  min order $7.39   (minQty 0.01 x $739)
    AVAX min order $10.17  (minQty 1 x $10.17 — the MIN_NOTIONAL of $5 is NOT
                            the binding number, so quoting $5 would send an
                            operator to top up to a figure that still cannot trade)
    ETH  min order $20.00  NEVER, against a $19.18 ceiling

`trading_session._venue_minimum_refusal` refuses the session, for the primary
symbol and every rotated one, at the LARGEST size the session could ever reach
— if the biggest order is refused, every smaller one is too, so one call
settles it for the session rather than for one moment's volatility. It goes
through `Venue.check_size`, the same call that refuses at execution time,
because a pre-check that re-derives the venue's rules is how
`lib/riskManager.ts` and `core/risk_manager.py` drifted apart on the ATR
multipliers.

Two properties that keep it safe to add: an unreadable OR SLOW venue is **not**
a refusal (it is deadlined at 8s — `start_session` runs inside an HTTP request,
and a check whose only value is saving wasted analysis may not become the
slowest thing in the path it guards), and a rotated symbol is REFUSED rather
than dropped, so the operator is never told the session covers five coins while
it scans four.

A FIRST PASS OF THAT TABLE WAS WRONG — a hand-rolled read of `exchangeInfo` put
LTC and LINK at $20; both are $5. The committed numbers come from the same pair
of sources `check_size` itself reads. **A table measured one way and enforced
another is how a pre-check starts disagreeing with the gate it stands in for.**

### `NO_DECISION:` with nothing after the colon

Within three minutes of the five-coin rotation going live, a third of it was
answering the operator's standing question — *why does it only trade twice a
day?* — with a blank line.

`summarise_analysis` did not carry the graph's `unavailable` list, while
`market_state`, `monitoring` and `reflection_graph` all carry theirs. TWO
readers were already asking for it:

  * `analysis.subscribe_to_triggers` logs
    `"; ".join(result.get("unavailable") ...) or "no reason recorded"`, and so
    printed *"no reason recorded"* on every no-thesis run
  * `trading_session` fell back to `result["noDecisionReason"]`, a key only
    `api/catalog` produces from a stored decision ROW and that an analysis
    result has never had

Same shape as the `TarApprovedEvent` fields that were passed but never
declared: the reasons were computed the whole time — every node that cannot run
appends one — and had nowhere to go, while a defensive `.get` on each side made
the chain look like it was working. The last two entries are reported, because
they are nearest to where the run stopped; the earlier ones are standing notes
that are true on every cycle and explain nothing about this one. A run with no
recorded reason says exactly that rather than rendering an empty string, which
reads as a display fault instead of a gap in the graph's account of itself.

`tests/sourceutil.py` came out of this. Three separate tests assert a property
by reading this project's source, and all three first failed on the
EXPLANATION rather than the code — `api.binance.com` in the docstring that
records the mainnet host as the finding, `MIN_NOTIONAL` in the table of
measured minimums, `noDecisionReason` in the comment saying why that key is
dead. A mention is not a call and the comment has to keep naming what it warns
about, so the answer is always to strip comments and strings with `tokenize`,
never to water down the comment.

### What actually raises profit, measured — and the three numbers that were noise

The operator asked for "more profitable trades" and for the whole system to be
tested. Four experiments, all committed and reproducible, all storing their
output under `backtests/<date>/`. Two produced findings; two produced the
absence of one, which took longer to establish and matters more.

**1. THE RISK MODEL IS NOT THE LEVER.** `scripts/sweep_risk_model.py` walks
twenty (stop, reward-ratio) pairs over 10,000 candles, splitting each series
60/40 so the first half chooses and the second half judges. NINETEEN of twenty
pairs are negative out of sample, the live 2.5x/2:1 among them, and the best
in-sample pair (2.0x/2.5:1, +0.1082R) is **-0.1460R** out of sample — a
textbook curve fit, which is exactly what the split exists to expose.

The explanation is not the risk model. Measured on the same halves:

    IN-SAMPLE  (every series trending UP)    long win 46.4%   short win 30.0%
                                             ...and it took 52.8% SHORTS
    OUT-OF-SAMPLE (every series trending DOWN) long win 30.8%  short win 41.3%
                                             ...and it took 55.1% LONGS

Each side wins in the regime that favours it, comfortably above the 33.3%
break-even a 2:1 payoff needs. What loses money is the MIX: the raw ensemble is
systematically on the wrong side of the prevailing trend, because the
mean-reversion and range strategies fire hardest exactly when a trend extends.
No stop/target pair fixes a direction problem.

**2. THE HIGHER-TIMEFRAME GATE IS NOW DEMONSTRATED, which CLAUDE.md had
explicitly left open.** The section that added it says: *"ALL THREE ARE
HYPOTHESES ... whether they raise EXPECTANCY depends on how many removed trades
would have won, and 12 trades cannot say."* `scripts/measure_htf_gate.py` says,
over 3,539 trades on twelve instruments and two timeframes:

    every signal          -0.0591R +/-0.0232   35.1%   3,539 trades
    the gate LETS THROUGH +0.0079R +/-0.0346   36.8%   1,691 trades
    the gate BLOCKS       -0.1204R +/-0.0311   33.6%   1,848 trades

    z = +2.76 on kept-vs-blocked, and it survives a correction for the
    comparisons made.

It calls the REAL `market_context.build` + `assess` on bars up to and including
the entry bar — never a re-implementation, and never a hindsight filter on
"which way the window went", which would prove only that the winning side wins.

TWO HONEST LIMITS, both printed by the script itself. The kept set's +0.0079R is
NOT distinguishable from zero; its interval includes it. So the gate is
demonstrated to REMOVE A LOSING HALF, and is not demonstrated to leave a
profitable one — the remaining edge has to come from strategy selection and the
panel, which this experiment does not isolate. And `mixed` (+0.0616R, 325
trades) is positive but also indistinguishable from zero, so the design choice
not to block MIXED is consistent with the data without being proved by it.

**3. CONVICTION DOES NOT PREDICT OUTCOME ON THE DETERMINISTIC DEBATE.**
`scripts/measure_conviction.py`, 799 trades: the 0.3-0.4 confidence bucket
returned +0.0779R and the 0.2-0.3 bucket +0.0703R. z = +0.03. Flat.

This is `algorithms.debate.score_debate` — the EVENT path's five-leg debate, a
pure function of candles, which is why it can be replayed at all. It is NOT the
graph's nine-specialist panel, which needs an order book, a tape and news and
cannot be replayed offline. So it does not license moving the live bar in either
direction; it says the premise is unverified on the one debate that can be
measured.

**4. THE THREE NUMBERS THAT WERE NOISE, and the throwaway script that nearly
made them findings.** `backend/core/evidence.py` exists because of this.

A first pass printed every table as bare expectancies. Three readings looked
decisive: the gate result, "the debate AGREEING with a setup did WORSE than
disagreeing", and the conviction buckets. A quick script written to check them
passed the expectancy where the reward ratio belonged — a positional-argument
slip — which inflated every z by about three and turned all three into
findings. The error ran in the direction the author was hoping for, which is the
only direction this kind of error ever seems to run.

The true values on that sample were z = +1.01, -0.78 and +0.03. All noise. The
gate result only became real at five times the sample.

So expectancies now carry a standard error everywhere, derived in CLOSED FORM
from the win rate — backtested outcomes under this risk model are bimodal at
exactly +reward/-1R, which `strategy_backtest` preserves on purpose, so the
spread follows from the win rate rather than from a sample estimate and a
35-trade cell's error bar is trustworthy even though its expectancy is not.
`sample_std` covers the cases where that does not hold. `significant_after`
applies a Bonferroni correction because a sweep makes five comparisons and two
sigma on one of five is a 1-in-4 coincidence, not 1-in-20.

AND THE "AGREEMENT IS WORSE" READING WAS CHASED DOWN RATHER THAN DISMISSED,
because it contradicts the premise the Supervisor's direction check rests on. A
separate probe scored `score_debate` against the forward move at 1h, 4h and 12h:
hit rate 46-51%, mean move in the predicted direction +0.09% to +0.27%. Not
inverted — just weak. Which is consistent with the gap being noise, and would
have been the thing to know before weakening a safety gate on a coin flip.

**`required_gap(n)` turns "we need more data" into a quantity.** At 300 trades
nothing under 0.17R is visible; the gate's 0.11R gap needed ~1,400 per side, and
getting there is why the final run used twelve instruments rather than five.

### The full-system exercise, and the direction field that could invert a trade

`scripts/full_system_exercise.py` drives the REAL bus and the REAL agents
through eleven scenarios and asserts, at the end, that no database pool was ever
opened. That last assertion is the licence for the rest: `DATABASE_URL` is
pointed at TEST-NET-1 **before any backend import and again after `load_dotenv`**,
because a `.env` carrying the live Supabase URL would otherwise overwrite it and
this harness would repeat exactly what the previous one did — 11 rows in the
operator's live `trades`, an orphaned watch row and a blended position.

It covers bus delivery order, long and short opens, a stop firing, a short
reaching target, the close-fill-price regression, equity arithmetic in both
directions, invariant 4 under all three halt states, an unfundable open, the
learning ledger and the session refusals. 11/11.

**AND IT FOUND A REAL ONE ON ITS FIRST RUN.** Driving a `TarApprovedEvent` with
`direction="long"` through the real executor produced a book row reading
`{"symbol": "SOL/USDT", "qty": 1.0, "side": "sell"}`. A LONG opened as a SHORT.
`execution_agent` derives the side with an exact, case-sensitive comparison --
`side = "buy" if tar.direction == "LONG" else "sell"` -- so anything that is not
exactly `"LONG"` falls to the else. That is not a failed trade, it is the
OPPOSITE trade, with the stop above the entry where the target belongs.

NO LIVE TRADE HAS EVER BEEN REVERSED BY THIS, and that matters as much as the
fix: both producers emit uppercase (`execution_service` writes `"LONG" if
event.side == "buy" else "SHORT"`, and `supervisor_agent` refuses outright
unless the debate's direction is in `("LONG", "SHORT")`). `TarApprovedEvent.direction`
was nonetheless a bare `str` while `TarSubmittedEvent.direction` one class up
has always been `Literal['LONG','SHORT']` and `tab` inside the same class is a
Literal. It is a Literal now, so a wrong value is a loud ValidationError at the
boundary instead of a silently inverted position.

The present exposure was in the SUITE. Seven test files built the event with
lowercase — `test_partial_tp`, `test_profit_target`, `test_trailing_stop`,
`test_excursion`, `test_resting_stop_mode`, `test_post_trade_chain`,
`test_position_persistence` — so every one had been exercising the SELL branch
whatever its fixture said, and the LONG path through `_execute_tar` was less
covered than a green suite suggested. All 78 still pass uppercased, because they
derived their expectations from the `side` they passed separately; they were
internally consistent and building an event production cannot produce.
`tests/test_tar_direction_literal.py` scans for the eighth.

### The model census is dated, and a model's state is not a property of its name

**Measured live against this account's NVIDIA key on 2026-10-16**, by direct
HTTP, because the catalog (`GET /v1/models`) still lists models that are gone:

    ALIVE   nvidia/nemotron-3-super-120b-a12b    HTTP 200 in 1.23s
    ALIVE   openai/gpt-oss-20b                   HTTP 200 in 0.90s
    410     mistralai/mistral-nemotron
    410     openai/gpt-oss-120b
    410     moonshotai/kimi-k3
    410     meta/llama-3.3-70b-instruct
    410     qwen/qwen3-next-80b-a3b-instruct

`LLM_MODEL_MECHANICAL` and `LLM_CONSULT_MODEL_NVIDIA` are both
`openai/gpt-oss-20b` in `.env` now. **This file has twice recorded the OPPOSITE
of each of those two lines** — gpt-oss-20b as "DEAD on this account, no HTTP
status at all in 120s" and mistral-nemotron as the working replacement — and
both statements were true when written. That is the lesson, not a correction:
a model's state is a property of the ACCOUNT AND THE DATE, never of the name,
and the provider fails closed, so a dead model looks exactly like a quiet
degradation. **Probe before trusting a config that names one.**

**RE-MEASURED 2026-11-02 — BOTH OF THE ABOVE ARE NOW DEAD.**
`nvidia/nemotron-3-super-120b-a12b` returns HTTP 404 `Function '<uuid>': Not
found for account`, and `openai/gpt-oss-20b` accepts and never answers (60s
read timeout). Every LLM node — narrative, consultation, reflection — was on
its canned fallback. A concurrent probe of all 55 chat-capable catalog entries,
then three realistic prompts each for the survivors:

    ALIVE   nvidia/nemotron-3-ultra-550b-a55b    11-18s on a real prompt  -> LLM_MODEL / NARRATIVE / REASONING
    ALIVE   nvidia/nemotron-3.5-bolt-e4b         1.3-2.0s                 -> LLM_MODEL_MECHANICAL
    ALIVE   google/diffusiongemma-26b-a4b-it     2-5s                     -> LLM_CONSULT_MODEL_NVIDIA
    ALIVE   nvidia/nemotron-3.5-lightning-30b    10-17s  (spare)
    ALIVE   poolside/laguna-xs-2.1               1.5-2.6s (spare; a code model)
    "OK"    mistralai/mistral-large-4-1t-a52b    answers "say OK", TIMES OUT (90s) on every real prompt

The consultation is a GEMMA model so it stays a different family from the
Nemotron reasoning tier. Note the mistral-large row: a liveness probe that asks
for one word is not enough — probe with a realistic prompt before trusting one.
**Apply the same `.env` change on the Oracle backend.**

`GET /api/monitoring`'s `llmHealth` is the standing version of that probe, and
it now flags BOTH shapes of death — the 410/404 that gpt-oss-120b returned, and
the model that accepts a request and never answers, which is what cost 300s a
run before `_UNRESPONSIVE_THRESHOLD` existed.

### The October 2026 diagnosis, and the one shape most of it had

`docs/DIAGNOSIS_2026-10-15_REMEDIATION.md` records a 94-finding audit across four rounds (the audit document itself has since been removed from the tree; the remediation is the surviving record), run
against a deployment that had been **frozen since 2026-10-11** on a phantom XRP
position: 47,298 polls, 2,469 analyses, 2 trades. Every finding is fixed or
explicitly declined, and the ones with lasting consequences are written into
the sections above rather than left in that document.

**THE FREEZE ITSELF (F1) IS WORTH KNOWING AS A PATTERN.**
`close_position` returned `None` for every testnet-mirror refusal, and the
caller reads `None` as "retry next tick". The venue was already flat, so the
retry could never succeed and the monitor re-closed the same position forever.
`paper_testnet.venue_flat()` now returns **True / False / None** — and only a
definite True settles the book, because "the venue holds nothing" and "I could
not ask" are the distinction this codebase has now paid for in three separate
places (`fetch_usdt_perpetual_prices`, `open_positions()`, and this).

**THE SHAPE MOST OF THEM SHARED** is the one the September audit already named,
and it recurred eleven more times: *a value is carried all the way to the
decision point and then not used.* The funding specialist voted on BTC's
funding for every coin. The session scope gate compared against `session.symbol`
while the session rotated a list. Eight exit settings were read once at import,
so the Settings page changed nothing until a restart. In each case the code
LOOKS like it is using the right input, which is why a green suite sat on top
of them — and why the tests added for them assert *the input reaching the
decision*, never a happy path.

**THREE FIXES CHANGED BEHAVIOUR DELIBERATELY AND SHOULD NOT BE QUIETLY
REVERTED:**

* **`TRAILING_STOP_R` defaults to 0.** Measured on the live ledger the trail
  returned **-0.027R against the fixed 2:1** (z = -2.1). It is still available;
  it is simply not the default any more, and `scripts/sweep_risk_model.py`
  exists to re-measure before it changes back.
* **A fee gate in the Risk Gateway.** An entry whose round-trip fee exceeds
  `MAX_FEE_FRACTION_OF_R` (0.12R, about a 0.83% stop) is refused. That removed
  7 of the last 10 approved plans, which had needed a 40-44% win rate to break
  even on fees alone.
* **The backend is authenticated.** `auth.open_closed` makes every WRITE route
  503 without `TRADES_API_KEY`, and the Next proxy authenticates the INCOMING
  caller before attaching that key — its comment previously claimed these
  routes "have their own TRADES_API_KEY auth", which was backwards: the proxy
  SUPPLIES the key. **`DASHBOARD_PASSWORD` and `TRADES_API_KEY` must both be
  set on the deployment**; without them the write proxy was an open door to
  enable live trading, switch venue or fire the emergency stop.

**ONE FINDING WAS DECLINED, ON PURPOSE.** F66 reports that the volatility
node's `STOP_ATR_MULTIPLE` is computed, written into the state and never
applied — `opportunity` always uses 2.5. The report is correct; applying it
would set a 1.5x stop in low volatility, and the nine-SOL-trade finding above
is that five of six losses were stop-outs INSIDE the noise band at exactly that
multiple. So only the trace line, which claimed a multiple that was not used,
was fixed. The unused value stays unused until there is evidence for it.

**TWO OF THEM CHANGED WHAT THE SYSTEM REASONS ABOUT, AND BOTH ARE EASY TO
UNDO BY ACCIDENT.**

* **The order book and the tape are read from the REAL market, always (F11).**
  `binance_testnet.demo_data_active()` still moves the PRICE and the CANDLES to
  the demo venue while the paper mirror is on, and that is right — fills happen
  there, and marking a book against another market's price is not the book. It
  used to move the DEPTH and the TAPE as well, and that is a different claim:
  Binance's demo book is thin and largely synthetic, a fill simulator rather
  than a market, and the `orderflow` and `liquidity` specialists reading it
  carry **3.0 of the debate's 7.0 directional weight**. The panel was voting on
  the microstructure of a market that does not exist while the trade it decided
  would be sized against the real one. Execute where the money is; reason about
  the market that is actually there.

  `test_demo_microstructure_uses_futures_and_separate_cache` asserted the
  opposite and passed. It was replaced, with its reasoning kept.

* **A cycle with no entry setup can now still EXIT (F44).** This system claims
  two exit reasons: the stop or target, enforced on every tick by
  `position_monitor` and authoritative; and "the panel now argues against the
  position I am holding". The second was close to unreachable, because
  `_after_opportunity` convened the panel only when `strategy_scoring` produced
  a fresh ENTRY thesis — so the branch whose job is to notice an OPEN position
  has gone wrong required a cycle that was already hunting a new one, and most
  cycles find no setup. The router now also convenes the panel when we HOLD the
  instrument.

  `holding_position` is stamped ONCE in `start_run`, beside `started_at`, for
  the same Section 39.4 reason: a node asking the live monitor would get a
  different answer on replay. **The entry path is unchanged and a review run
  can never produce a decision** — there is nothing to enter — which is the
  property the tests assert hardest, because loosening invariant 1's gate would
  be a far worse bug than the one being fixed. `external_consultation` also
  skips a run with no decision, or a held position would buy a model call every
  decision interval against the 40/min key budget.

**WHAT THE EXERCISE HARNESS NOW COVERS.**
`scripts/full_system_exercise.py` is 18 scenarios against the real bus and the
real agents, ending in an assertion that no database pool was ever opened. It
now drives BOTH origination paths — the automatic chain through the real
`subscribe_to_plans` wiring, and the operator's manual one in the route's own
order — plus an import sweep of every backend module, the agent roster's
declarations, and the whole 24-node graph on live mainnet candles. Run it
before and after anything that touches the trading plane; several of the bugs
in this file were found by nothing else.

### Fail-closed writes broke production on the first deploy, and the status page said the opposite

The F6 fix is right and stays: `require_write_auth` used to be a complete no-op
with `TRADES_API_KEY` unset, on a VM whose port 8000 is internet-reachable, so
anyone who found it could enable live trading, switch venue or place a real
order. Writes fail closed now.

What that cost on the first deploy, because the variables were not set first:

    {"detail":"This endpoint changes state and TRADES_API_KEY is not
     configured, so writes are refused. ..."}

on every control, as raw JSON, **after** each click. Reads stay open on purpose
— the browser polls them and cannot hold a server secret — which is exactly why
the dashboard renders perfectly while nothing on it works, and that combination
reads as a frontend bug rather than as missing configuration.

**THE STATUS PAGE WAS ASSERTING THE OPPOSITE OF THE TRUTH.** `auth_status`
reported *"TRADES_API_KEY is not set, so ALL endpoints are open"* and the
Settings badge rendered **"All endpoints open"**. Both were true while the
dependency was a no-op and became exactly backwards the moment it started
refusing. An operator whose every button was returning 503 was reading a status
page telling them nothing was protected. `writesPossible` / `openWritesAllowed`
/ `remedy` are machine-readable now, and the badge's third state is
"Writes refused — no key set".

**TWO GATES, AND FIXING ONE LOOKS IDENTICAL TO FIXING NEITHER.**
`DASHBOARD_PASSWORD` on the FRONTEND (the proxy attaches the backend key, so it
must authenticate the caller first — unset means writes 401) and
`TRADES_API_KEY` on the BACKEND **and** the frontend (the backend checks it, the
proxy supplies it — set it on one side only and the 503 does not change).

`lib/writeBlocker.ts` rewrites only those two refusals and leaves every other
one exactly as the backend worded it: flattening a 409 "a real position is open"
into advice about environment variables would be worse than the bug being fixed.
It deliberately does NOT repeat the backend's own mention of
`ALLOW_UNAUTHENTICATED_WRITES` — that is correct on a laptop and is the hole F6
closed on a reachable host, and offering it as an equal option is how an
operator "fixes" this by re-opening it. A 401 is read as "the frontend has no
password configured", not "wrong password": the browser replays Basic
automatically once the middleware has challenged it.

The blocker renders ABOVE the controls on Settings, which is the rule
`VenueSwitchPanel` already follows. `docs/WRITES_REFUSED_FIX.md` has the
deployment steps.

**AND IT EXPOSED THE SAME ISOLATION BUG THE `LLM_*` SECTION ABOVE RECORDS.**
Writing a real key into `.env` turned three `test_api_surface` tests red at
once. They POST with no credential and assert 200, and had passed for years
because nothing was configured — not because they had isolated anything.
`tests/conftest.py::isolate_write_auth` clears `TRADES_API_KEY` and
`DASHBOARD_PASSWORD` and pins `ALLOW_UNAUTHENTICATED_WRITES` explicitly, so the
suite runs a KNOWN configuration instead of the operator's. `test_api_auth.py`
owns the real behaviour and sets both itself.

### The risk configuration halted itself on routine variance, and nothing checked

The operator reported four losses in five trades with "more amount losses" and
a stopped agent, and read it as broken strategies. The arithmetic says
otherwise, and separating the two is the whole finding:

    MAX_PORTFOLIO_VAR_FRACTION  0.12   -> a stop-out costs ~12% of equity
    MAX_DRAWDOWN_FROM_HWM       0.30   -> the killswitch fires at 30%
    losses to halt              2.5

**FOUR LOSSES IN FIVE IS ROUTINE AT THIS PAYOFF.** The fixed 2:1 makes
break-even a 33% win rate, so the per-trade loss probability is ~0.64 and four
in a row is 0.64^4 = 17%, about one session in six. The strategies were not
disproved. The account was sized so that ordinary variance ended the session
before enough trades existed to measure anything — and five trades cannot
distinguish a profitable strategy from a worthless one in any case.

**THE SHIPPED DEFAULTS ARE SELF-DEFEATING TOO**, which is why this is a check
and not a correction to one operator's `.env`: 0.05 against 0.10 halts after
**2.0** losses, which happens 41% of the time. `ceo_agent` already carried this
arithmetic in a comment — *"a limit certain to fire within the first handful of
trades stops being a disaster brake and becomes a scheduled outage"* — and
nothing acted on it. The same shape as every other finding in this file: a
value computed, written down, and never used.

`backend/services/risk_coherence.py` refuses a session whose own limits cannot
survive `MIN_LOSSES_BEFORE_HALT` (8, env-readable at call time) consecutive
stop-outs. Eight is derived, not picked: 0.64^8 = 2.8%, the point where a halt
means something is genuinely wrong rather than that the coin came up tails.

**IT REFUSES; IT NEVER RESIZES.** Silently trading a smaller size than the
operator configured is the `simulation_mode` failure in a new place — they
choose one risk and the system runs another. It names all three levers and says
plainly that they are not equivalent: lowering the VaR fraction is the only one
that reduces risk, raising the drawdown limit accepts a deeper one instead, and
funding the account is what makes a safe fraction still clear the venue's
minimum order. **"Could not measure" passes** with its reason stated — the
True/False/None distinction this codebase has now paid for four times.

### A strategy may not outlive the strategy that chose it

`position_monitor` had exactly three exits — stop, target, partial scale-out —
and **no concept of time anywhere in the codebase**, while every profile had
carried `expected_holding_time` since Section 11.3 as prose nothing read. So a
`Scalping` position whose own profile says "Seconds to minutes" ran over an
hour on the live book and another ran 14 hours.

It is a loss source, not untidiness: past its horizon a position is no longer
the trade the signal justified — the setup has expired, it is paying funding
nobody budgeted for, and it is exposed to a market nothing analysed. A scalp
whose risk note says it "needs a high win rate to survive costs", held 14
hours, is pure cost.

`max_holding_minutes` is on all eleven profiles, derived from the same sentence
so the two cannot drift, and `_check_price` closes on it as `max-holding-time`.
Four properties, pinned by `tests/test_max_holding_time.py`:

* **Near the TOP of each stated range, not the median.** This is a backstop
  against a stuck position, not a second profit target — cutting winners early
  is exactly how a 2:1 payoff is destroyed.
* **A tick that hits the stop still closes as `stop-loss`.** Re-labelling it
  would tell `strategy_performance` the clock took a trade out when the market
  did.
* **A manual position gets no horizon.** It closes with `strategy` NULL by
  design; inventing one would close the operator's own trade on a rule they
  never chose. Absence means no bound, never a default.
* **It only ever closes**, through the ungated `_close` the stop uses, so
  invariant 4 is untouched.

### Two more ATR multipliers had drifted, and a test found them, not the review

An external review flagged the Trend profile's `exit_logic` as "ATR stop at
1.5x, target 3.0x" against the 2.5x/5.0x the system places. Prose, so never a
live divergence in placed orders — and still the exact failure it names, for
the third time in this codebase: a strategy whose SPEC and EXECUTION disagree
can look profitable in a backtest and behave differently in production.

The fix is structural rather than a correction: `exit_logic` INTERPOLATES
`ATR_STOP_MULTIPLIER` / `ATR_TARGET_MULTIPLIER` and
`tests/test_spec_matches_execution.py` fails if anyone restates them. **Its
first run immediately caught two more the review had missed** (`VWAP`,
`VolatilityBreakout`), which is the argument for a test over a correction.

**AND THE REVIEW'S REMEDY FOR THE OTHER MISMATCH WOULD HAVE COST MONEY.** It
correctly flagged that `position_monitor`'s comments describe a 2% profit
target and a scale-out as enabled while both default to 0. The COMMENTS were
stale; the CODE is right, and turning them on at this account's 10x sets a
**93% break-even win rate** — the measurement already in the "fixed profit
target was reversed" section above. The comments now carry that arithmetic so
the next reader cannot make the change without seeing the cost.

**WHAT THE BACKTEST STILL DOES NOT MODEL** is the live exit policy
(`PROFIT_TARGET_PCT`, `PARTIAL_TP_FRACTION`, `TRAILING_STOP_R`,
`max_holding_minutes`). With all four at their defaults the two agree — the ATR
pair IS the live policy — which is why the stored backtests remain valid
evidence. A test fails if one is turned on, so divergence is a deliberate act
with a visible consequence rather than a silent one.

**AND IT COST THE SUITE ELEVEN TESTS, the isolation lesson a third time.**
Adding the risk-coherence refusal failed eleven `trading_session` tests about
COMPLETELY DIFFERENT refusals — an untradeable symbol, a target below equity, a
leverage above the ceiling — because `start_session` refused on risk coherence
before reaching the condition each test was written to check. They had never
pinned a risk configuration, so they inherited whichever was in force.
`tests/conftest.py::isolate_risk_coherence` pins a coherent one, exactly as
`isolate_write_auth` and `isolate_llm_configuration` do.

### The external review, and the identifier that stopped meaning what it meant

A third-party review (October 2026) produced 14 numbered issues and a further
36. All are fixed or explicitly declined. Most had the shape this file already
names — *a value is carried to the decision point and then not used* — but one
variant recurred often enough to be worth its own note:

**AN IDENTIFIER WAS REPOINTED AND ITS READERS WERE NOT.** F88 changed
`PositionClosedEvent.trade_id` from the TAR id to the CLOSING ROW's id, for a
correct reason: `reflections.trade_id` is a foreign key into `trades`, and a
`manual-<hex>` TAR is not in that table, so every reflection on a manual trade
was rejected by the constraint. Two readers were using `trade_id` AS the TAR:

    telegram_notifier  caches the approved terms keyed by tar_id and joins
                       them on the close. The lookup has missed on every close
                       since, so the P&L message silently lost its "% of
                       margin" — the figure that says whether the result was
                       worth the capital.
    reflection_agent   puts it on the receipt as `tar_id`, which
                       `assess_execution_quality` looks up in
                       `execution_quality.tar_id`. A trade row id in a tar_id
                       column finds nothing, so EVERY reflection graded its own
                       execution "unavailable" — which reads as "no reference
                       price was recorded".

Neither failed. Both produced a plausible, honest-looking absence. The event
DECLARES `tar_id` now, and the usual Pydantic caveat applies: the test that
caught the fix had been passing a raw `uuid.uuid4()` as `tar_id` for years and
nothing complained, because v2 drops an undeclared keyword in silence.

**A GUARD THAT REFUSED REAL HOSTS.** `lib/ssrfGuard.ts` tested
`h.startsWith('fc')` on a bare hostname to catch the `fc00::/7` unique-local
range — so `fcc.gov` and `fdic.gov` were refused as private addresses, with a
message about probing our own network. An IPv6 literal always contains a colon;
a DNS name need not. The same file's `/api/mcp-status` caller followed
redirects, so a public host could 302 it into `169.254.169.254` and have the
status and latency reported back — the probe the guard exists to refuse,
reached by asking politely.

**THE PROXY COULD WALK OUT OF `/api`, UNDER A COMMENT SAYING IT COULD NOT.**
`encodeURIComponent` does not encode a dot: `.` and `..` are unreserved and
come back unchanged. `/api/backend/%2e%2e/openapi.json` was rebuilt as
`<backend>/api/../openapi.json` and normalised by `new URL()`. Encoding was
never the right tool — the job is to REFUSE a traversal segment, and then to
assert the resolved path still starts with `/api/`.

**EXCHANGE SECRETS WERE CROSSING A PLAIN-HTTP HOP.**
`lib/api/backendProxy.server.ts` says this hop being server-to-server "is what
makes plain http OK". That is true of MARKET DATA and false of CREDENTIALS:
Vercel to the Oracle box is the public internet, and `TradePanel` posts the
operator's `apiKey`/`apiSecret` in the body of `/api/operator/exchange/order`.
The proxy now REFUSES a credential-bearing body over a non-https, non-loopback
backend origin — refuses rather than warns, because it is the only point in the
path that can see both the secret and the scheme it is about to cross.
`ALLOW_PLAINTEXT_EXCHANGE_SECRETS` is the named opt-out for a genuinely private
link. **Browser localStorage still holds those keys in plain text**, which
`components/ExchangeAccounts.tsx` states plainly and which remains true.

**THE SECOND CORRUPTION OF `ai_memory.json` WAS PERMANENT.** The quarantine
used a fixed `.corrupt` path and skipped the move when one existed, so a second
corruption left the damaged file at the live path. `_load_memory` then returned
`{}` forever, and `record_closed_trade` begins `if not memory: return` — so
every close after that was dropped and the win rate, the Kelly input and the
daily-loss check froze at zero for the life of the deployment. The FIRST
corruption only recovered by accident: `os.replace` clears the path, so the next
load took the does-not-exist branch. Making the move always succeed is what
turns that accident into the rule.

**A STREAMED RUN LOST EIGHT SPECIALISTS OUT OF NINE.** `stream_run` accumulated
the graph's deltas with a plain `dict.update`, which applies no reducer. The
specialists run in ONE parallel superstep and each writes `specialist_findings`,
so the accumulated state kept whichever the loop saw last.
`graphs/state.merge_delta` applies the state's own reducers, discovered through
`get_type_hints(..., include_extras=True)` — NOT `__annotations__`, which under
`from __future__ import annotations` holds strings and so finds no `Annotated`
at all, returning an empty map. That failure mode is the bug being fixed wearing
a different hat, and it was caught by driving the function rather than reading
it.

**THE BACKTEST'S HOLDING FLOOR MOVED WITH THE DATA.**
`effective_holding_minutes` took the candle interval the backtest had measured,
so on 1h candles the floor became `8 x 60 = 480` minutes while the live monitor
applied `8 x 15 = 120`. That is the Issue E defect reintroduced INSIDE the one
function written to prevent it. The floor is a property of the LIVE DECISION
CADENCE; the candle interval is only ever an input to converting minutes into
bars.

**THE MANUAL STOP-SIDE CHECK POINTED AT A FIELD THAT DOES NOT EXIST.** Both
operator request models carry a `_stop_on_the_right_side` validator reading
`limitPrice` / `price`, and NEITHER MODEL DECLARES EITHER — so both returned on
their first line, while each one's comment said the other layer would catch it
and the monitor had no such check. `position_monitor.stop_side_fault` is the
real one: called by the paper route BEFORE it books (where refusing costs
nothing) and by `track_manual_position` after a venue fill, where it RECORDS
`PROTECTION_UNPROTECTED` rather than refusing — the position is already open,
and refusing to track it would leave it open AND unwatched.

### Three states, four planes, and two claims that were being settled by one number

**POSITION PROTECTION IS THREE INDEPENDENT MECHANISMS**, and
`positionMonitoringEnabled` was standing in for all of them. It decides whether
the GRAPH's review decisions are ACTED on, and nothing else:

    MECHANICAL     `_check_price` compares every tick against every open stop
                   and runs whatever that flag says. It needs TICKS, so a
                   position in an unsubscribed instrument is listed as watched
                   while its stop can never fire.
    EXCHANGE-SIDE  a reduce-only stop RESTING at the venue — the only
                   protection that survives this process dying.
    GRAPH REVIEW   the Phase-30 worker. `start()` catches every cycle exception
                   so one bad pass cannot kill the loop, which meant a loop
                   failing on EVERY pass looked identical to a healthy idle one.

`GET /api/monitoring`'s `protection` block reports all three separately, and the
worker records `consecutive_failures` so the third is answerable at all.

**"REAL" MEANS TWO DIFFERENT INSTRUMENTS**, and that was already load-bearing
in code before it was visible anywhere. `api/operator_exchange` pins
`defaultType: "spot"` deliberately; the agent trades leveraged linear
perpetuals. A spot holding has no position for a reduce-only order to reduce, so
the perpetual monitor cannot close one — which is why that route already
REFUSES to register a spot position with it. Both rendered as the word "Real".
`services/execution_planes` states, per plane, the venue, market type, network,
account, position mode and what protective orders actually exist.

**RANKING WELL IS NOT HAVING BEEN SHOWN TO MAKE MONEY.** `strategy_scoring`
answers "which of these is most promising right now" and answers it well.
Nothing answered "has this demonstrated a net edge over enough real closed
trades", and one number — a 0.2 track-record weight inside a score whose other
0.8 is conditions-fit — was settling both. `services/strategy_approval`
separates them: a live sample at `MIN_SAMPLE`, a positive expectancy AFTER costs
(`trades.pnl` is a real fill's realised P&L, so the venue's own fees are inside
it), and the clock not ending most trades.

**A BACKTEST CAN NEVER APPROVE.** This file's rule is "a backtest INFORMS; it
does not deploy", and that module is where it stops being advice:
`strategy_priors` says in four places that its evidence is in-sample, gross of
the costs measured since, and taken over a mostly trending window. A live closed
trade is out-of-sample by construction; nothing else here is.

**THE GATE IS OFF BY DEFAULT AND THE RECORD IS NOT**, and the asymmetry is the
design. No strategy here has twenty closed real trades, so
`REQUIRE_STRATEGY_APPROVAL=true` stops real trading entirely until one does — a
legitimate policy and the OPERATOR's to choose, not one the Risk Gateway imposes
unasked. What runs unconditionally is the RECORD: every approval carries a
`StrategyApproval` check at `status: "info"`, so the question stays answerable
afterwards on a deployment that never turns the gate on. It reads the CACHE,
never a query — a node that read the ledger mid-run would not be replay-safe.

**THE BACKTEST MODELS FUNDING NOW.** It was named as deliberately unmodelled,
which was defensible while trades lasted minutes; `max_holding_minutes` made
multi-hour holds routine and funding settles every eight hours regardless of
outcome. Settlements are COUNTED, not prorated — a venue charges the whole rate
at each mark and nothing in between, so prorating would understate a 30-minute
trade that straddles one and overstate a 7-hour one that does not. It is charged
to BOTH sides: funding is a transfer and a short is paid when the rate is
positive, but this is a magnitude with no signed series behind it, and assuming
the direction that flatters a backtest is the mistake `core/evidence.py` exists
because of. `BACKTEST_FUNDING_RATE=0` reproduces the stored 2026-09-06 cost
model. Fee and funding are reported SEPARATELY: one is paid per round trip and
shrinks as the stop widens, the other accrues with time, and which a strategy is
losing to decides what to do about it.

**ONE REVIEW ITEM IS DECLINED, AND THE REASON IS A STATED DECISION.** Issue 7
asks that one authoritative validator govern "every automated AND MANUAL entry".
It already governs both automated paths — `trade_scope`'s header records what
happened when it did not — but invariant 1 deliberately scopes supervision to
AI-originated trades: *"supervising agents means supervising agents, not
overriding the operator."* The manual plane keeps the two limits that are
properties of the ACCOUNT rather than supervision rules — the leverage ceiling
and a stop that can actually fire — and is otherwise unsupervised on purpose.

### The write gate has two halves, and the banner could only see one

`writeBlocker` read `GET /api/admin/status`, which reports the BACKEND's
`TRADES_API_KEY`. The frontend's `DASHBOARD_PASSWORD` is checked by
`app/api/backend/[...path]/route.ts` and nothing reported it. So the
configuration that actually happens on a first deploy — backend key set,
dashboard password not — rendered NO banner while every control returned 401,
and with both missing the banner named only `TRADES_API_KEY`, so an operator who
fixed that one saw no change at all. That is the "two gates, and fixing one
looks identical to fixing neither" failure recorded above, reached through the
UI built to prevent it. `GET /api/proxy-status` reports the frontend's half as
BOOLEANS ONLY — the presence of a secret is the fact the UI needs; the secret is
not — and needs no auth for the same reason.

Two controls were also failing in silence. `togglePause` awaited its fetch and
never read `res.ok`, so a 401 or a 503 resolved normally, the reload showed the
unchanged state, and a SAFETY CONTROL appeared to do nothing with no error
anywhere. The portfolio mirror's `.catch(() => {})` catches a thrown fetch and
nothing else, while its comment claimed failures were logged — and the server
copy is what a cleared browser store or a second device loads from, so a
silently refused write loses paper trades at exactly the moment the local copy
stops being available.

### A local-book close is a RECORD of an exit, not the exit

The F25 fabricated-price guard refuses a `sim-fallback` price on entries and
exempted every close, reasoning that invariant 4 is absolute and "the close
books at whatever the executor fills at". With no connected exchange there IS no
executor: `sellPaper(symbol, qty, params.price)` books the realised P&L at
exactly that number, so an invented price wrote a fabricated exit and P&L into
the ledger that feeds the win rate and expectancy permanently.

The two invariants do not actually collide. Invariant 4 protects the ability to
EXIT A POSITION; a row in the browser's ledger is a record of an exit, and
nothing is trapped by declining to write one at a number nobody measured. Real
prices refresh every 2s and `sim-fallback` only appears after 12s of staleness,
so the close retries almost immediately — against a price that exists. A
venue-routed close is never affected.

### "Avoid chasing an extended candle" — measured, and it is backwards here

The review's Section 6C asks for a gate on late entries, and
`strategy_profiles.Breakout` has named the same thing as its own worst
condition since it was written: *"a market already extended in the breakout
direction — the move is over."* Two independent sources agreeing, and nothing
in the code enforcing it. `algorithms/entry_extension` measures how far price
has already travelled, in ATR, from the swing the move began at.

**NONE OF THE GATES BESIDE IT COVERED THIS**, which is why it looked like a
real hole. The HTF gate refuses a COUNTER-trend entry and chasing is the
opposite error — the direction agrees, the entry is just late. The fee gate
refuses a stop too TIGHT; chasing produces one too WIDE. The volatility gate
scales SIZE, and a late entry at a smaller size is still a late entry.

**THEN IT WAS MEASURED BEFORE BEING SHIPPED ON, AND THE MEASUREMENT SAYS THE
OPPOSITE.** `scripts/measure_entry_extension.py`, 17,157 signals over six
instruments and 1,000 real 15m candles each, calling each strategy's REAL
signal function and the REAL `assess` on bars up to and including the entry
bar:

    every signal          -0.0182R +/-0.0211   32.7%   17,157 trades
    the gate would KEEP   -0.0503R +/-0.0259   31.7%   11,144 trades
    the gate would BLOCK  +0.0412R +/-0.0361   34.7%    6,013 trades

    gap -0.0915R, z = -4.04, surviving a correction for the comparisons made.
    `evidence.required_gap(6013)` = 0.0371R, so the gap is 2.5x the smallest
    this sample could detect.

**THE GATE BLOCKS THE BETTER HALF.** Entering 3+ ATR into a move is momentum,
and momentum is what has worked on these instruments — the same ledger that
shows the range and mean-reversion strategies losing, and that showed the HTF
gate removing a genuinely losing half.

So `REQUIRE_ENTRY_PROXIMITY` defaults **OFF**, and that is the finding rather
than a failure to build the gate. The result ran AGAINST the hypothesis, which
is the only direction this kind of result is worth much: `core/evidence.py`
exists because a throwaway script once turned three noise readings into
findings, every one of them in the direction the author was hoping for.

The EXTENSION IS STILL MEASURED and written into every entry-context snapshot,
because turning a gate off must not also stop recording the data that would
judge it — the arrangement `REQUIRE_HTF_ALIGNMENT` already uses. It is appended
AFTER `context:` and before `strategy=`, so every frontend regex still matches.

One limit, stated: this replays the DETERMINISTIC signal functions, not the
nine-specialist panel, which needs an order book, a tape and news and cannot be
replayed offline. It says the premise is wrong on what can be measured; it does
not license the opposite gate.

**OVERTURNED 2026-11-02 — THE GATE NOW DEFAULTS ON.** The 17,157 above counted
EVERY BAR's signal, so one move was counted on 10-20 consecutive bars (the
same rerun put z=+39 on a three-trade bucket), over one 10-day window. Re-run
with `--non-overlapping --candles 6000` (~62 days, a strategy may not re-enter
while its last trade is unresolved):

    kept    +0.0535R +/-0.0433   4,209     <- interval EXCLUDES zero
    blocked -0.0822R +/-0.0479   3,200     z = +4.12, gap 0.136R vs 0.051R detectable

The gate removes the WORSE half, and its survivors are the first filtered set
in this project with an edge distinguishable from nothing. A 1,000-candle
overlapping rerun the same day gave z=+19 — the opposite sign from -4.04 —
which is the evidence that the short overlapping window measured a regime.
Stored in `backtests/2026-11-02/`. Cost: ~43% fewer entries.
`REQUIRE_ENTRY_PROXIMITY=false` turns it off. **Measure non-overlapping trades
over a long window before trusting any z in this file.**

### The 2026-11 forensic review of six XRP shorts — what was true

`docs/DIAGNOSIS.md` (another agent, read-only). Every finding was checked
against the code, and against real Binance candles where only data could
decide. `tests/test_diagnosis_2026_11.py` pins the outcome.

* **"Five thesis-invalidated exits caused the losses" — FALSE.** Replayed with
  the live stop rule (2.5x 15m ATR, ending before entry; reconstruction matched
  the report's MFE/MAE within ~0.1-0.2R): held to stop/target the five would
  have lost **-2.90R** against the **-2.37R** the exits took — three would have
  hit the full stop. The exit was PROTECTING the account. `MIN_CONFIDENCE_TO_EXIT`
  is deliberately unchanged; the losses were ENTRIES (XRP rose 1.21 -> 1.26
  while the agent shorted it five times on a bearish 1h/4h read).
* **11-second same-side re-entry — TRUE.** A SHORT closed because the panel read
  LONG; another SHORT opened 11s later. `services/reentry_cooldown` refuses the
  SAME side of the SAME symbol for `REENTRY_COOLDOWN_S` (1800) after a loss or
  thesis exit. Opposite side, other coins and exits are untouched. Consulted by
  the gateway AND the event path. In-memory; a restart clears it.
* **"Drawdown killswitch not implemented and NOT checked" — a FALSE SENTENCE IN
  EVERY APPROVAL.** `ceo_agent` enforces it via Observation Mode and
  `execution_agent` re-checks `may_open_new_position()` before every fill. The
  stale string was written before the CEO existed and the reviewer, reasonably,
  believed it. `_portfolio_controls_note()` now states the live state, and admits
  correlation is unchecked whenever `MAX_CONCURRENT_POSITIONS > 1`.
* **Exit evidence not linked — TRUE.** The Supervisor's sentence ("evidence now
  reads LONG at 0.21") was on the close plan and dropped at `close_tracked`. It
  now reaches the closing row's `note`, `PositionClosedEvent.exit_context`
  (declared) and the reflection prompt.
* **`reflections.entry_context_used` always NULL — TRUE**, and
  `exit_context_used` was the literal "Auto-generated reflection". Both now
  record what the reflection was given.
* **Reflection model 404 — TRUE**, fixed by the 2026-11-02 model census above.
* **12% VaR at 10x — TRUE, and the OPERATOR'S configuration**, not a code
  defect. Not changed.

### RUN_UNTIL_TARGET — the operator chose that losses never stop the agent

`services/loss_brakes`. The operator (2026-11-02): *"i don't need any stop after
loss i need it to run until the target amount is reach"*. With
`RUN_UNTIL_TARGET=true` (in their `.env`; **code default is OFF**) the five
loss brakes MEASURE and LOG but do not act: the session floor, the CEO drawdown
killswitch (a halt latched earlier is released by the session loop — safe only
because the CEO is Observation Mode's SOLE writer, which a test asserts), the
daily loss limit, the risk-coherence refusal at session start, and the re-entry
cooldown. **Not touched:** the per-trade stop-loss (invariant 3), pause,
emergency stop, the leverage ceiling, exits. Do not extend the switch to any of
those. `tests/conftest.py::isolate_loss_brakes` pins it off for the suite —
writing it into `.env` turned nine brake tests red, the isolation lesson again.

**ONE LIMIT IT CANNOT SWITCH OFF (2026-11-03):** `loss_brakes.hard_stop_breached`
ends the session once equity is `ACCOUNT_HARD_STOP_LOSS_FRACTION` (default 0.50,
clamped to [0.10, 0.95], never "off") below the session START. Checked before the
floor in `_run_session`. Without it a losing run trades the account below the
venue minimum, where no target is reachable at all.

### The 2026-11-03 re-analysis — two losing shorts, and what was true

**THE SESSION TRADED COINS THE OPERATOR NEVER SELECTED, AND THIS FILE'S OWN
PREVIOUS CHANGE CAUSED IT.** `DEFAULT_ALSO_SCAN` pre-selected six coins for one
day; the operator chose XRP and the next trades were DOGE and LTC. It is EMPTY
again, and the panel now NAMES every coin a session can trade before Start. A
running session keeps the list it started with — restart it after deploying.

**`portfolio_risk` measured NOTIONAL against a 1x limit, so at 10x its concern
was pinned at 0.8 on every position** and the REDUCE gate's "conditions
deteriorated" half was true by construction — both losses closed on "binding
constraint is portfolio_risk at 0.80". It now measures locked MARGIN
(`risk_gateway._deployed_margin`, the leverage-correct sum), and the position's
own unrealised P&L is evidence only, never concern (`CONDITION_DIMENSIONS`'
independence rule). The 1x-only-formula bug, a fourth time.

**AND THE REPLAY SAID THE ACCIDENTAL BEHAVIOUR LOOKED GOOD — WHICH IS WHY IT WAS
MEASURED.** Both cut trades would have hit the full stop (-1R) had they been
held, and the six XRP thesis exits also beat holding. Seven anecdotes.
`scripts/measure_reduce_rule.py`, 5,826 non-overlapping trades: an unconditional
"cut half at -0.5R" is **-0.011R per trade WORSE** than holding (z = -1.76). The
seven were the losers we happened to look at. Fixing the gate is right.

**RELATIVE STRENGTH: THE REVIEW'S HYPOTHESIS WAS BACKWARDS.** It flagged a DOGE
short while DOGE outperformed BTC. `scripts/measure_relative_strength.py`:
CHASING strength (long a coin >1% ahead of BTC over 6h, short one >1% behind)
lost in every window — 31d -0.20R, 62d -0.39R, 104d **-0.41R +/-0.10 (559)**;
trading AGAINST it was positive but NOT stable (flat on 31d). So
`market_context.chases_relative_strength` refuses ONLY the chase, in
`risk_gateway.gate` after EXIT; nothing prefers the against side.
`REQUIRE_RS_NOT_CHASING` / `MAX_CHASE_RELATIVE_STRENGTH_PCT` (1.0). Stored in
`backtests/2026-11-03/`.

**EXECUTED TRADES HAD NO `decisions` ROW.** Only the EVENT path wrote that table,
and it originates nothing while the graph is enabled — so the table held its
refusals and nothing about the trades. `execution_service.record_graph_decision`
writes the graph decision keyed by the TAR id BEFORE the TAR is published (so
the CRO's veto UPDATE has a row), and the executor resolves it to
`approved-executed` with `trade_log_entry_id` (same id) after the trade row.

**`execution_submissions.outcome` WAS NEVER WRITTEN, AND `tar_id` HELD THE RUN
ID.** Now: `run_id` has its own column; outcomes are claimed -> refused /
dry-run / submitted -> filled / not-filled / rejected-by-risk. The executor
records not-filled in a `finally`, so a future refusal path cannot forget to.

**RLS IS ON for every `public` table the connecting role owns, and every view is
`security_invoker`.** No policies, on purpose: both apps connect as the OWNER,
which bypasses RLS unless FORCEd (never). Verified on a real local Postgres 18:
applied twice (idempotent), 32/32 tables, the owner reads and writes, an
anon-style role with SELECT sees 0 rows through tables AND views.

**LESSONS DO NOT STEER ENTRIES, BY DESIGN.** `memory_context` is read only by the
reflection node. What feeds selection is `strategy_performance` (deterministic
win rates, after `MIN_SAMPLE`). Model prose steering trades would be invariant 5.

`tests/test_review_2026_11_03.py` pins all of it.

**THE LIVE DATABASE IS IPv6-ONLY FROM HERE — use the session pooler.** The
direct host `db.<ref>.supabase.co` resolves to an AAAA record only, and this
machine has no IPv6 route, so `getaddrinfo failed` is NOT "the database is
down". The IPv4 session pooler works: `aws-0-ap-southeast-1.pooler.supabase.com:5432`,
user `postgres.<ref>`, the same password (URL-DECODED — passing the encoded form
returns "password authentication failed", which reads as a wrong password).
Verified 2026-11-03: PostgreSQL 17.6, `postgres` has BYPASSRLS and owns all 32
tables, and the schema was migrated live and re-verified with
`scripts/verify_schema.py` (RLS 32/32, views security_invoker, the three new
`execution_submissions` columns). The 11 pre-existing submissions keep
`outcome = NULL` on purpose — their outcomes were never recorded, and inventing
them now would be a fabricated history.

**RUNNING THE REAL BACKEND AGAINST A LOCAL POSTGRES FOUND THREE MORE**, none of
which a unit test or the in-process harnesses could see (local PostgreSQL 18 is
installed: `initdb` into scratch, `DATABASE_URL` overridden in the environment —
`load_dotenv` does not override an existing variable):

* A Supervisor "TRADE" the Risk Gateway refused was logged as just "TRADE ...",
  with the refusal recorded nowhere visible (traces store KEYS, not values). The
  session log now appends "REFUSED by the Risk Gateway: <reasons>" and the action
  reads `TRADE_REFUSED`. The live case was LTC refused for chasing at 4.0 ATR.
* Every NO_DECISION line LED with the standing "BACKTESTED priors" note, pushing
  this cycle's real reason off the panel. Filtered by the named constants.
* "only at 0.18, below the 0.18 minimum" — two-decimal rounding of 0.178. Three
  decimals now.

### The 2026-11-04 re-analysis — three proposals measured and REJECTED

Five losing trades, all shorts, all Range/Grid or a late Breakout, each reaching
+0.73R to +0.90R before reversing to the stop. The review proposed three entry or
exit changes; every one was measured first (non-overlapping trades, live gates
applied, net of fees, 31 / 62 / 104-day windows) and **none survived**:

* **A nearer target for range strategies (I-2).** 1.0R and 0.75R were never
  better than 2.0R and were significantly WORSE on 62 days (0.75R: -0.051R per
  trade, z = -2.22): a nearer winner pays the same fee. `measure_range_rules.py`.
* **"Range shorts only at the top of the range" (I-3).** Edge entries did WORSE
  than mid-range ones in all three windows. Same script.
* **"1h trending + 4h Ranging is not a trend" (I-4, the short bias).**
  `_consensus` does count that as a trend, which does push a ranging market onto
  one side — but whether it costs money flips sign by window (31d z = -2.19,
  62d +2.49, 104d +1.77). Unchanged. The 31-day window also showed shorts
  out-earning longs, so the recent short bias was the right side of that month.
  `measure_htf_consensus.py`.

**THE FINDING THAT MATTERS: no strategy has a measured edge after fees.**
`measure_strategy_net.py` (all live entry gates, fees at `2 x taker / stop%`):
every one of the eleven is negative on the 104-day window; Breakout is positive
on two windows and negative on the third, its interval including zero each time.
Fees alone are ~0.07R per trade, about the size of the losses. So the dependable
levers are SIZE (I-1 below) and COST, not another filter. Outputs in
`backtests/2026-11-04/`. Do not ship an entry/exit rule from a few trades — this
review is the fourth time a plausible small-sample fix measured the other way.

**What was fixed:**
* **I-1, the approval record lied.** With `HONOUR_SESSION_ALLOCATION` governing,
  the CRO SKIPS its VaR veto, and the stored rationale still read "implied VaR
  $0.65 ... within $0.39". It now says "VaR check SKIPPED ... EXCEEDS the limit".
  The setting itself (13-20% of equity per stop at 10x/100%) is the operator's.
* **I-5, graph refusals never reached `decisions`.** All 408 `rejected` rows in
  three days were the switched-off event path's "the graph originates entries".
  `execution_service.record_graph_refusal` now writes DO_NOT_TRADE / WAIT /
  TRADE_REFUSED for a SETUP (never for a no-setup cycle: a row needs a side and
  inventing one is invariant 6), origin_tag `graph-analysis`, throttled per symbol
  (verdict change, else once per 600s — the F10 retention lesson).
  `abstention` drops the event path's refusals while the graph owns entries.

`tests/test_review_2026_11_04.py` pins both, and that the three rejecting
measurements stay committed.

**THE FINAL END-TO-END RUN (real backend, local Postgres) FOUND TWO MORE, both in
the I-5 fix's own path:** a Supervisor DO_NOT_TRADE row recorded the GATEWAY's
placeholder "nothing to validate: the Supervisor decided DO_NOT_TRADE" as its
reason (the gateway's list is only meaningful when the gateway refused), and
`abstention.classify` filed every WAIT ("only at 0.169, below the 0.180
minimum") as `venue-minimum`, because that rule was the bare word "minimum".
Neither was reachable until graph refusals started arriving. Fixed and pinned.

### The 2026-11-12 loss analysis — what was built, and what the measurement refused

`TRADE_LOSS_ANALYSIS_2026-11-12.md` (another agent): 15 live closes, all
shorts, 2 wins, -3.33. Its diagnosis is right — **no strategy has an edge after
fees** — and it asked for its entry proposals to be MEASURED first. They were
(`scripts/measure_ema_trend_gate.py`, the REAL functions on 120 clock-aligned
candles, 9 coins, 104 and 166 days, non-overlapping, net of fees;
`backtests/2026-11-13/`).

**SHIPPED:**
* **The EMA20/EMA50 trend gate** (`market_context.ema_alignment`, in
  `risk_gateway.gate` after EXIT; `REQUIRE_EMA_TREND_ALIGNMENT`, default ON). It
  refuses COUNTER only — a 1h/4h EMA state against the trade with none for it.
  COUNTER averaged a loss in all six time-thirds (-0.086R / -0.115R), and of the
  trades the existing gate passes, the ones this also refuses made -0.16R and
  -0.24R (worse than the kept set in 5 of 6 thirds). An ADDITION to `assess`,
  ~9% fewer entries. The verdict is recorded as `ema_trend=` in the entry
  snapshot.
* **Honest stop labels.** A stop moved to entry closed as `stop-loss`, so the
  reflection model concluded a stop had been PLACED 0.0001 from entry. Now
  `breakeven-stop` / `trailing-stop`, decided by a `stop_moved` FACT set in
  `tighten_stop` — not inferred from prices (a first version labelled a
  misconfigured stop "trailing"; the suite caught it). `_path_note` puts the
  placed stop, the move and MFE/MAE on the closing row and into the reflection.
* **`GRAPH_BREAKEVEN_AT_R`** — the break-even move was an unswitchable
  constant. **Default stays 1.0**: paired over 4,214 trades it was +0.017R
  BETTER than none (z = +1.65), and z > 3 on 1h. The review wanted it off after
  one painful scratch; the data did not agree.
* **`DISABLED_ENTRY_STRATEGIES`** — an operator deny-list, call-time. **Empty by
  default**: Grid and Range are among the LEAST bad of eleven after the gates.
* One reflection retry on an EMPTY completion only; the full-system harness
  pins `GRAPH_EXECUTION_ENABLED` (it passed 18/18 only with the operator's `.env`).

**MEASURED AND NOT BUILT:**
* **No kept set is profitable.** With both gates: -0.09R to -0.10R.
* **Replacing `assess` with the EMA rule** looked far better (-0.007R / -0.038R
  vs -0.098R / -0.115R; the existing gate's KEPT set was worse than what it
  blocked in both windows) — but the advantage comes from one time-third and
  reverses in the oldest. Unstable; an operator may try
  `REQUIRE_HTF_ALIGNMENT=false`, it is not the default.
* **Pullback into the trend** (issue 7): 7-11 trades, inconclusive; negative on
  a first pass. **Nearer/further targets, 1h candles, a time exit**: none helps
  (2026-11-12 exit study).

**THE ONE POSITIVE LEAD, UNPROVEN:** the live PANEL's own direction, scored
against the market from the recorded verdicts (8 days, 46 verdicts): +0.95R vs
+0.42R for shorting at random hours (z = +2.44), and best exactly when it
DISAGREED with the strategy setup. The agent only trades when a zero-edge
strategy and the panel agree. One falling market is not evidence; re-score
weekly before building a panel-led entry.

`tests/test_trade_logic_2026_11_13.py` pins the shipped parts.

### The 2026-11-13 local verification — the models had died again, and two more

Run on the REAL backend against a local Postgres 18 (uvicorn on 8011,
`PAPER_TESTNET_MIRROR=false` so nothing reached the demo venue), plus the
automatic chain driven in-process against its own database.

**MODEL CENSUS, 2026-11-13 — three of the four configured models were dead.**
`nvidia/nemotron-3-ultra-550b-a55b` accepts and never answers (90s timeout, so
the session loop was blind for 90s per decision), `google/diffusiongemma-26b-a4b-it`
is 410, `nemotron-3.5-lightning-30b` 404. Of 62 chat-looking catalog entries, 5
answer; probed twice with a realistic prompt:

    ALIVE  nvidia/nemotron-3.5-super-vl-120b-a12b          8-25s   -> LLM_MODEL / REASONING
    ALIVE  nvidia/nemotron-3-nano-omni-30b-a3b-reasoning   5-28s   -> NARRATIVE and CONSULT
    ALIVE  nvidia/nemotron-3.5-bolt-e4b                    1.5s    -> MECHANICAL (unchanged)
    "OK"   poolside/laguna-xs-2.1    answers a one-liner, times out on a real prompt

No non-Nemotron model answers a real prompt, so the consultation is a DIFFERENT
MODEL but the same family as the reasoning tier — a weaker second opinion than
before, and the note should say so. **Apply the same `.env` change on the Oracle
backend.**

**THE EMPTY-ANSWER RETRY REUSED THE BUDGET THE MODEL HAD JUST RUN OUT OF.** With
the new reasoning model all three closes in the chain run returned
`finish_reason=length` twice and stored the canned lesson. The retry now asks
for `RETRY_BUDGET_MULTIPLE` (2) times the first budget, still under the tier
cap; re-run, all three lessons came from the model and each named the placed
stop, the move and the excursion.

**`naive_utc.timestamp()` IS LOCAL TIME.** `openedAtTs` and the venue-close
`opened_ms` were computed that way, so on this UTC+5:30 machine a position
opened seconds ago was exported as opened 5.5h ago (the monitoring graph's
stale-position rule reads that) and the "a fill older than the position cannot
be its exit" filter was 5.5h loose. Correct on a UTC server by accident.
`PositionMonitorAgent._epoch_seconds`.

**VERIFIED WORKING, on a real database:** all 24 nodes on five coins; a manual
long stopped out by a live tick in 12s; the automatic chain plan -> CRO ->
fill -> take-profit / stop-loss / breakeven-stop, with `decisions`
approved-executed and linked, `execution_submissions` filled, strategy / run id
/ entry context on all six rows, the path note on each close, an empty watch
list, and cash 5.00 + realised = the book to the cent. A $5 six-coin session
rotated every ~35s and refused every setup (panel NEUTRAL at 0.00-0.17 in a
Range market) — it opened nothing, which is the gates working, not a fault.

### The 2026-12-10 one-month review — $5 → $10.38 → $4.58, and what was changed

`docs/new.md`. 26 closed trades, 10 Nov – 10 Dec, while every coin fell 27-36%.
The 18 shorts made +7.06R; the 8 longs lost all 8 (-7.50R, more than the whole
fall from the peak). Measured on a six-month replay (16,636 trades, real signal
functions, every live gate, non-overlapping, net of fees) before anything shipped:

* **A LONG is refused while the DAILY trend is down** (`market_context.daily_trend`
  / `daily_long_refusal`, gate in `risk_gateway.gate` after the EMA gate,
  `REQUIRE_DAILY_TREND_FOR_LONGS`, default ON, `daily_trend=` in the entry
  snapshot). Every losing long was taken in a 2-3 day bounce that flipped 1h AND
  4h — both trend gates passed all 8. Refused longs were the worst group in all
  four periods (-0.14R to -0.73R per trade). **The short-side mirror is NOT built:
  it removed the better shorts in two of three periods.** `"1d"` is fetched for
  the symbol beside `TIMEFRAMES`, never inside it, so `_multi_timeframe_trend` is
  unchanged.
* **Scalping is off when `DISABLED_ENTRY_STRATEGIES` is UNSET** (set-but-empty
  re-enables all). The only strategy negative in both windows (z -4.9, -4.2).
  Breakout won the month and LOST the five months before — "Breakout only" is not
  a fix.
* **On the demo/testnet the take-profit rests as a reduce-only GTC LIMIT at the
  target** (`services/exit_orders`, `TAKE_PROFIT_ORDER_TYPE=market` restores the
  trigger). The demo filled TP-market orders up to 1.06R short. A touched target
  waits `TAKE_PROFIT_LIMIT_GRACE_S` (20) for the limit before a market close; a
  stop on the same tick is never delayed. **MAINNET KEEPS THE TRIGGER ORDER**
  (`TAKE_PROFIT_ORDER_TYPE_REAL`, default market): the live branch of
  `close_position` has NO "venue already flat" handling, so a resting limit that
  routinely fills first would leave the monitor's reduce-only close refused and
  retried forever — F1 on real money. Do not flip it until that path can settle
  a venue-made close.
* **An exchange-side close is noticed within a minute** (`_maybe_check_venue`,
  `VENUE_CHECK_INTERVAL_S`), only for entries that really filled on the demo
  (`entry_exchange` ends `_testnet`, or a resting `algo:` stop after a restart) —
  a paper entry that fell back to a simulation must never be "closed because the
  exchange is flat". The close is LABELLED BY THE ORDER THAT FILLED
  (`_venue_exit_label`, `CloseFill.closed_by_venue`) and carries the exchange's
  order id: two closes of the month said "take-profit"/"max-holding-time" on what
  was really the break-even stop, and 17 of 26 closes had `exchange_order_id` NULL.
* **`LET_WINNERS_RUN` (default OFF).** `TRAILING_STOP_R` never removed the 2R
  ceiling — its comment said it did; `_check_price` always closed at
  `take_profit`. In this mode: no 2R exit and no resting TP, break-even then
  `WINNER_TRAIL_R` (1.2R ≈ 3 ATR) behind the peak from +1R, and the strategy clock
  gives way to `WINNER_MAX_HOLD_MIN` once +1R is reached. Per trade it was never
  worse than today's exits in four periods (+0.003R to +0.149R); in a one-slot
  10x/100% dollar simulation it did not reliably finish higher. Demo-test 30+
  trades before trusting it.
* Retention keeps `DECISIONS_MIN_KEEP` (15,000, ~10 days) — 2,000 was ~40 hours
  and the missed 3-5 Dec crash could not be explained. The event path's constant
  refusal is recorded once per symbol per DAY. Sessions are mirrored into
  `session_history`. ADA left the panel's coin list (one-tick spread ≈ 68%
  confidence cut; never traded).

**FOUND BY RUNNING IT (2026-12-11), not by the suite:**
* **The daily rule was inert off the demo mirror.** With the mirror off and
  `USE_TESTNET=true`, `fetch_klines` goes through ccxt's sandbox, which serves ~10
  daily candles (and ~56 4h). Every daily trend read "unknown" and no long was
  ever refused. `validate_market_data` now falls back to Binance's public futures
  daily klines when the source returns < `DAILY_MIN_CANDLES` (60) — never on a run
  whose 15m candles failed. With the mirror on (the live server) the demo host
  serves 120 and the fallback is unused. Driven through the REAL `gate()` on live
  data: LTC's long passed the 1h/4h AND EMA gates and was refused only by
  `DailyTrendForLongs` — the bounce case exactly.
* **The exchange-flat check acts only on two agreeing reads** (3s apart), and
  not in the first interval after a fill: acting on "flat" first sends a
  reduce-only close, which would close a position the venue really holds if one
  lagging read were wrong.
* **Two tests wrote the REAL `backend/data/ai_memory.json`** (gitignored, but the
  live ledger behind the daily-loss check and Kelly) — found by hashing it after
  every test. The operator's checkout already held the fake -2.50 SOL row they
  write, dated 2026-11-04; check the server's copy if the suite was ever run there.
  `conftest.isolate_ai_memory_file` gives each test a private copy, in its own
  sub-folder (sharing `tmp_path/ai_memory.json` collided with tests that set up
  an empty one and failed nine of them).

**THE ONE THING NOT CHANGED, AND WHY THE BALANCE STILL SWINGS.** At 100% × 10x
each stop costs 10 × the stop distance — 8-29% of the account this month. At
~15% per trade a 2:1 payoff needs >~42% winners for the account to grow at all;
every month of the replay rose then fell 79-99% from its peak. That is the
operator's chosen sizing and was left alone. `tests/test_review_2026_12_10.py`.

### The profit lock, and RUN_UNTIL_TARGET's refusal that never switched off (2026-12-11)

**THE PROFIT LOCK** (`algorithms/profit_lock.py`, operator request). The complaint:
"entry 70, target 72, I saw 71.4, hours later it closed at 70 or below". Measured:
10 of 26 live closes reached +0.5R and ended at zero or a loss (-$5.80); below +1R
nothing protected profit and at +1R the stop only went to break-even (~0.00 after
fees). Once the best price is `PROFIT_LOCK_START_PCT` (35) of the way to target, the
stop goes to entry + `PROFIT_LOCK_KEEP_PCT` (80)% of the best profit, in 5%-of-target
steps (each move replaces the exchange's resting stop), via `tighten_stop` so it can
never loosen. Closes are labelled `profit-lock`. **OFF by default** —
`PROFIT_LOCK_ENABLED`, switched on in Settings -> Exit rules, which also takes both
percentages. ONE function, two callers: the monitor (`_apply_profit_lock`) and
`core/strategy_backtest` (`profit_lock=` defaults to the LIVE switch), so the
backtest measures what runs.

Measured before building (six months, every live gate, 10x x 100% sizing): account
change per trade -1.75% -> -1.03% (kind replay) / -2.01% -> -1.34% (strict: each
candle hits its best first, then falls); win rate 31% -> 58%. 50-60% keep was WORSE
than no lock in the strict replay — the operator chooses, the help text says so.
The 26 live trades on real 1m candles: +$1.06 -> +$5.29, wins 10 -> 17. The cost:
fewer full 2R targets in strong trends (last month +0.085R -> +0.024R, strict). It
cuts losses; the entries still have no proven edge.

**`RUN_UNTIL_TARGET=true` NEVER SKIPPED THE COHERENCE REFUSAL.** Its branch logged
"not enforced" and a standalone `if not _coherence.ok: raise` below it — written
earlier, never joined to the chain — refused the session anyway. The operator's own
VaR 0.12 / drawdown 0.30 could not start a session with the switch on. Now `elif`.
The old test only asserted the NAME `_run_until_target()` appeared in the source;
`test_risk_coherence.py::test_RUN_UNTIL_TARGET_really_skips_the_refusal` drives it.

**A LOCAL LIVE-PRICE RUN (real backend, local Postgres, paper only, no exchange
keys, Telegram off):** 153 analyses over 1.5 hours on nine coins, zero trades — the
panel's specialists disagreed (momentum/funding long, flow/news short) and netted
0.02-0.16 against the 0.18 bar. That is the panel staying out of a sideways market,
matching the live server's 8-10 Dec refusals, not a fault.

### The two rows of the review's measurement table that had nothing behind them

Section 6 lists six things the agent should measure. Four already existed:
regime and volatility are computed on every run, `execution_quality` records
slippage, partial fills and latency, and liquidation distance is not merely
measured but ENFORCED by `liquidation_safe_leverage`. Two did not.

**ABSTENTION — `services/abstention.py`.** *"How often the agent correctly
rejects weak or conflicting opportunities."* Arguably the most important row on
a system that declines far more often than it trades: 1,995 rejections against
a handful of fills was the live ratio when the scope gate was found.

It measures the SHAPE of the abstention, not its size, and the distinction
matters because this project has twice gone hunting for a fault that was not
there — 10,001 cycles on a PAUSED system, and 46 of 50 decisions refused at
0.00-0.12 against a 0.60 floor. So it reports WHICH GATE is binding (a funnel
over `rejection_reasons`, with one example kept per bucket so `other` and
`unstated` can be chased rather than merely counted) and HOW DECISIVE the
refusals were. "The agent did not trade" is not a finding; "88% of refusals
were the confidence floor and 2% were the venue minimum" is, and they have
completely different remedies.

**IT DOES NOT ESTIMATE WHETHER A REFUSED TRADE WOULD HAVE LOST**, deliberately.
That needs the forward path of a trade never taken, simulated under the same
stop and target — an in-sample counterfactual with all the flattery
`strategy_priors` already warns about, reported beside real measurements where
a reader could not tell them apart. `backtests/` is where a counterfactual
belongs, with its caveats travelling alongside it.

An unreadable `decisions` table reports `available: false`, never zeros —
zeros would read as an agent that takes every trade it sees, which is both
false and the more alarming of the two misreadings.

**PERFORMANCE BY REGIME — `strategy_performance.by_regime()`.** The pooled
expectancy is the right number for promotion and the wrong one for
understanding: this project's own backtest shows the range strategies losing in
a TRENDING window, which is a statement about the window as much as about the
strategies, and one number cannot express that. It also reports PROFIT FACTOR,
the review's own term, as `None` rather than infinity when nothing has been
lost yet — infinity reads as a perfect record.

The regime is recovered by parsing `regime=` out of `trades.entry_context`, and
A SEPARATE COLUMN IS DELIBERATELY NOT BUILT: the snapshot already carries it for
every row the gateway wrote, INCLUDING HISTORICAL ONES, so a new column would
leave every existing trade NULL and the split would report "no data" on exactly
the ledger it exists to analyse.

**IT DOES NOT FEED SELECTION.** A per-regime sample is `MIN_SAMPLE` divided by
the number of regimes, and steering on a handful of trades is how naive
adaptive systems destroy themselves. `_track_record_score` reads the pooled
rate and continues to; a test asserts `opportunity` never imports the split.

**THE REST OF SECTION 6'S A-D GUIDANCE WAS ALREADY ENFORCED**, and it is worth
recording that it was checked rather than assumed: strategy/regime suitability
is scored from each profile's own `active_regimes` (A), a grid cannot
accumulate inventory because `MAX_CONCURRENT_POSITIONS` is 1 and the range-break
exit is the mandatory stop (B), and `Liquidity Crisis` sits in
`BLOCKED_REGIMES` (D). Only 6C was missing — and 6C turned out to be wrong for
this account.

### The guard refused the product's own defaults, and that reached production

The operator redeployed and could not start a session. The refusal was
`risk_coherence` working exactly as written — and the configuration it refused
included **the shipped defaults**, so a fresh deployment could not trade at
all. A product whose own guard rejects its own defaults is broken out of the
box, and nothing caught it because every test of that guard passed one
configuration in by hand.

TWO SEPARATE ERRORS, and the first made the second worse.

**1. THE LOSS PER STOP-OUT WAS OVERSTATED BY 50%.** The module said the
slippage multiplier "is NOT applied here, because the VaR budget is already
expressed post-slippage", and used `var_fraction` itself. The CRO's constraint
is `notional x (stop_distance x SLIPPAGE) <= equity x var_fraction`, so the
largest position it permits loses `equity x var_fraction / SLIPPAGE` when it is
stopped. The budget is sized for a stop that GAPS; an ordinary stop-out — the
kind a losing STREAK is made of — costs two thirds of it at the 1.5x allowance.
Corrected, the operator's 0.12/0.30 survives **3.75** losses rather than 2.5,
and the defaults 3.0 rather than 2.0. Still refused, but the number is now the
one the system actually risks. `DEFAULT_STOP_SLIPPAGE_MULTIPLIER` imports the
CRO's own constant, because a budget built with one multiplier and judged with
another is the two-numbers-in-two-places failure this file keeps recording.

**2. `MAX_DRAWDOWN_FROM_HIGH_WATER_MARK` WAS 0.10 WHILE THE COMMENT DIRECTLY
ABOVE IT ARGUED AGAINST 0.10.** That comment works the arithmetic out in full —
a 2.66% stop-out against a 10% limit trips in 3.8 losses — and ends *"a limit
that is certain to fire within the first handful of trades stops being a
disaster brake and becomes a scheduled outage."* The constant stayed at 0.10
anyway. The same shape as every other finding here: the value was computed,
written down, and never acted on. Turning the argument into an enforced check
is what finally surfaced it, by breaking the deploy.

It is **0.30** now. At the 0.05 VaR default a stop-out costs ~3.33%, so:

    limit 0.10  ->  3.0 losses   26% likely on variance alone: a scheduled outage
    limit 0.30  ->  9.0 losses   1.8% likely: something is genuinely wrong

**RAISING IT ACCEPTS A DEEPER DRAWDOWN; IT DOES NOT REDUCE RISK.** The lever
that reduces risk is `MAX_PORTFOLIO_VAR_FRACTION`, and an operator who wants a
10% brake should lower that to ~0.019 rather than lower this back. The two are
one decision, which is the entire point of the coherence check.

**THE TESTS THAT BROKE WERE PINNING NUMBERS, NOT PROPERTIES**, and thirteen of
them failed on this change. Each was repaired toward the property: the
observation route asserts it REPORTS `max_drawdown_fraction()` rather than
that the limit is 10%, the spec test asserts the PAIR is coherent rather than
that the drawdown is any particular value, and the one test that genuinely
needs 0.10 (the arithmetic that condemns it) states it as a literal and now
also asserts the default has moved off it. A test that pins a default is a
test of the default.

`tests/test_risk_coherence.py::test_the_SHIPPED_DEFAULTS_can_actually_start_a_session`
drives the real defaults through the real guard, with the operator's own `.env`
cleared first — the `isolate_write_auth` rule, because the question is about
the defaults and the operator's configuration must not be able to answer it.

## Safety invariants — never break these

These are enforced in code, and there are tests that exist specifically
to keep them enforced. Breaking one is a serious regression, not a
refactor.

1. **No AI-initiated trade may bypass the Supervisor gate.**
   `components/Supervisor.tsx`'s `reviewAndExecute()` is the single
   execution path for every AI-originated trade (chat trade-action,
   agent-plan ticks, Debate "Act on this", the autonomous loop). Manual
   human clicks are deliberately out of scope — supervising agents means
   supervising agents, not overriding the operator.

2. **The leverage ceiling is not RUNTIME-overridable.**
   `ABSOLUTE_MAX_LEVERAGE` (now **10x real / 10x paper**) in
   `lib/riskManager.ts` and `backend/core/risk_manager.py` is deliberately
   **not** part of `RiskConfig`, so no setting, agent, or confidence level
   can raise it AT RUNTIME. It is checked before any stop-distance math so a
   tight stop cannot compute past it. Do not move it into `RiskConfig`.
   **The real ceiling was raised from 3x to 10x on 2026-09-10 at the owner's
   explicit, repeated, informed request** (they own the account, accept the
   risk, and want Binance/Bybit-style leverage on both books). That was a
   deliberate code edit to the constant — exactly the barrier this invariant
   imposes — not a runtime override, and the two copies (TS + Python) still
   must agree. Invariant 3 (the mandatory stop) is the per-trade guard and is
   untouched; the ceiling is only the outer bound.

3. **Every position requires a computed stop-loss.** If no stop can be
   computed (no ATR), `validateTrade()` hard-rejects. Do not soften this
   back to a non-blocking `'unavailable'`.

4. **Closes/exits are never blocked.** Not by pause, not by risk checks,
   not by a Debate veto. Refusing to let someone exit a position they are
   already in is actively harmful. This holds for real money more, not
   less.

5. **Learning never auto-deploys.** Reflection → Hypothesis produces
   *understanding*. A hypothesis reaching production requires an explicit
   human click. `Loss → AI rewrites strategy → Live` must remain
   impossible. Nothing in `lib/hypothesis*` or `lib/curiosityEngine.ts`
   may write to production risk config or strategy selection.

6. **Never fabricate market data.** No invented prices, fills, or
   indicator values. If something isn't computable, say so honestly and
   return `null`/`'unavailable'` rather than a plausible number. This
   codebase's comments are full of this discipline — match it.

---

## Engineering conventions actually used here

- **Comments explain *why*, especially non-obvious tradeoffs and past
  bugs.** This codebase documents root causes inline so regressions
  don't recur (see `components/Agent.tsx`'s React Strict Mode
  double-invocation comment). Match that density; don't strip it.
- **Pure logic in `lib/`, side effects in `components/`.** Decision
  functions (`agentTick`, `scoreOpportunity`, `moderate`,
  `validateTrade`) are pure and unit-tested. Keep them that way — pass
  computed context in rather than reaching for I/O.
- **Deterministic over LLM where the math is real.** The Debate
  moderator, opportunity scanner, and curiosity engine are deliberately
  pure computation, not model calls — asking a model to "reason over"
  numbers already on hand adds hallucination risk to a financial
  decision for no benefit and isn't reproducible. Reserve LLM calls for
  genuine judgment (chat, reflection, hypothesis, second opinion).
- **Stores follow one pattern:** `lib/<name>Store.server.ts`, JSON under
  `.data/`, lazy file creation, a serialize() promise queue against write
  races. Copy an existing one.
- **New LLM call?** Reuse the `/api/chat` + `readSSEStream` buffering
  pattern from `components/Reflection.tsx`. There is no separate
  non-streaming endpoint.

## Verification — run these

```bash
npx tsc --noEmit -p tsconfig.json   # must be clean
npm run test                        # vitest; 37 files / 522 tests, must all pass
npm run build                       # catches route/provider issues tsc won't
```

**Run these SEQUENTIALLY, not chained into one parallel invocation.**
Vitest run alongside `tsc` or `next build` on a memory-constrained
machine loses workers and prints `Test Files 23 passed (29)` — six files
that never ran, on a line that reads as a pass. Run alone it is
deterministic (37/37, 522/522). The
count in the header is there so a short run is recognisable as short.

**`next.config.js` caps the build worker count, and that is load-bearing
— do not delete it as noise.** The build used to compile and type-check
clean and then die in *Collecting page data* with `worker exited with
code: 3221226505`. That is `0xC0000409`, the Windows `__fastfail` code,
which reads as a stack buffer overrun and sends you hunting for infinite
recursion in a route module. It was not that: V8 raises the same
fast-fail on a failed allocation, so on Windows an OOM worker and a
corrupted stack look identical from the exit code.

Next spawns one static worker per CPU and each loads the whole app (57
routes, 22 providers, lightweight-charts). Sixteen did not fit in
available memory. Bisected: 16 fails, 8 fails, 4 passes, 1 passes — so
it is fan-out, not any one page. `experimental.cpus` is derived from
free memory there, with the measurement written down. Two dead ends
already checked, so nobody re-checks them: `workerThreads: false` is
unnecessary, and removing `--max-old-space-size=4096` from the build
script does NOT help even though every worker inherits it.

`npx next lint` will try to run a first-time ESLint setup wizard (no
config exists) — it is not part of the verification loop.

```bash
.venv/Scripts/python.exe -m pytest -q   # backend; 2729 passed + 2 skipped, must all pass (~5.5 min)
```

**Network: `api.binance.com` IS reachable from this machine.** This note
previously said it was not, and that assumption hid a real bug for
months: `market_data.fetch_prices()` was filtering ccxt's futures ticker
keys with `symbol.endswith("/USDT")` — but futures keys are
`BTC/USDT:USDT`, so it matched nothing, the price cache stayed empty, and
the code logged *"Failed to fetch prices via CCXT after maximum
retries"*. Everyone read that as the documented network limitation. It
was a string-matching bug, and `fetch_tickers` had been succeeding all
along.

So: public Binance endpoints (tickers, klines) work and are worth
verifying against. **Private** calls still fail while `USE_TESTNET=true`,
because Binance dropped futures testnet support in ccxt — that one is
real, and `fetch_balance` reports it once rather than on every poll.
Polymarket reachability is untested. Verify before claiming either way
rather than inheriting a note.

---

## Output expectations

When implementing a feature: analyze the current architecture first,
explain the design, name affected modules, then write production-ready
code **with tests, honest comments, and failure handling**. Describe
risks and how to roll back. Ask rather than guess when a decision is the
user's to make. Never invent functionality that conflicts with what's
already here.
