-- ---------------------------------------------------------------------
-- THIS FILE IS APPLIED ON EVERY BACKEND STARTUP, so every statement in it must
-- be safe to re-run. That is why every CREATE is `IF NOT EXISTS` and every seed
-- INSERT carries `ON CONFLICT DO NOTHING`.
--
-- WHY IT CHANGED. `core/db.py:init_db()` used to apply this file only when the
-- `trades` table was absent. Once `trades` existed the file was never read again,
-- so `execution_quality` — added to this schema later — was NEVER CREATED. Every
-- `_persist_execution_quality()` call in the execution agent failed against a
-- missing table and logged an error after the order had already gone to the
-- exchange. 26 tables were declared here; 25 existed in the database.
--
-- Gating a whole schema on one table's existence is not a migration. Keep every
-- statement here idempotent and `init_db` will pick up anything added later.
--
-- ---------------------------------------------------------------------
-- THIS IS NOT THE ONLY DATABASE. THERE ARE THREE SQLITE FILES TOO.
--
-- Found by auditing every table the code writes against this file. They are
-- deliberate, they are NOT declared here, and they must not be "consolidated"
-- into Postgres without a real migration — each is created by its own module at
-- runtime, so adding a Postgres table with the same name produces two stores
-- with one name and no error.
--
--   audit.db                     backend/core/audit.py — `audit_logs`, the
--                                LLM prompt/response/decision trail. Plain
--                                sqlite3, created inline on first write.
--
--   db/knowledge_graph.db        backend/services/semantic_memory.py —
--                                `entities` and `relationships`. aiosqlite.
--                                NOTE the Postgres tables `kg_nodes` /
--                                `kg_edges` below are the BROWSER's knowledge
--                                graph and are a different store with a
--                                different shape. Same idea, two owners.
--
--   .data/graph_checkpoints.sqlite
--                                LangGraph's own checkpointer (see
--                                backend/graphs/runtime.py). Its schema belongs
--                                to the library, not to this file.
--
-- CLAUDE.md's "two data stores" note predates these. The rule it states still
-- holds and applies to all of them: two actors must not write one book.
-- ---------------------------------------------------------------------

-- ============================================================================
-- TradingOS AI — PostgreSQL schema (migration target)
--
-- This schema is NOT wired into the app yet. It is a 1:1 mapping of what
-- already exists in:
--   - .data/*.json file-backed stores (lib/*Store.server.ts)
--   - client-side localStorage state (components/*.tsx, lib/storage.ts)
-- to real tables, so a future migration off file/localStorage storage has
-- an exact target instead of being designed from scratch. See db/README.md
-- for how to run this and what changes in application code when you do.
--
-- Conventions used throughout:
--   - text ids, matching the app's existing id format (lib/storage.ts's
--     uid(), or Date.now().toString(36)+random suffix) — no extension
--     required to adopt this as-is.
--   - CHECK constraints instead of native ENUM types (easier to extend
--     later without an ALTER TYPE dance).
--   - jsonb for fields that are already loosely-structured nested objects
--     in the TypeScript types (risk check breakdowns, agent opinions,
--     plan conditions, etc.) rather than forcing them into more tables.
--   - Singleton tables (memory_prefs, paper_account, config,
--     trading_controls) use a fixed id ('default') since this app assumes
--     one operator today — see the multi-user note at the bottom.
-- ============================================================================


-- ============================================================================
-- SECTION 1 — already server-persisted (.data/*.json today)
-- ============================================================================

-- Source: lib/tradeStore.server.ts / TradeLogEntry (lib/types.ts)
CREATE TABLE IF NOT EXISTS trades (
  id              text PRIMARY KEY,
  ts              timestamptz NOT NULL,
  tab             text NOT NULL CHECK (tab IN ('paper', 'real')),
  symbol          text NOT NULL,
  side            text NOT NULL CHECK (side IN ('buy', 'sell')),
  qty             numeric NOT NULL,
  price           numeric NOT NULL,
  note            text,
  pnl             numeric,               -- realized P&L; only set on a closing/reducing row
  entry_context   text,                  -- indicator/structure snapshot captured at entry (buy rows only)
  debate_id       text,                  -- links to debate_records.id when acted on from the Debate System
  -- WHO originated this fill. MUST list every tag the code actually writes —
  -- see the CONSTRAINT REPLACEMENT section below for what happens when it does
  -- not. `agent-close` and `manual-panel` were missing, and a CHECK that omits a
  -- tag the code emits does not degrade: it REJECTS the INSERT outright.
  origin_tag      text CHECK (origin_tag IN (
                      'debate', 'chat-trade-action', 'agent-plan', 'agent-close',
                      'user-command', 'manual-click', 'manual-panel'
                  )),
  -- Set only when this row was actually filled by a live Binance/Bybit
  -- order. Absent on paper rows and on manual 'real' ledger entries made
  -- without a connected exchange.
  exchange_order_id text,
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_trades_tab_ts ON trades (tab, ts DESC);
CREATE INDEX IF NOT EXISTS idx_trades_symbol ON trades (symbol);
COMMENT ON TABLE trades IS 'Append-heavy trade log. Replaces .data/trades.json.';


-- Source: lib/decisionStore.server.ts / DecisionRecord (lib/types.ts)
CREATE TABLE IF NOT EXISTS decisions (
  id                       text PRIMARY KEY,
  ts                       timestamptz NOT NULL,
  symbol                   text NOT NULL,
  side                     text NOT NULL CHECK (side IN ('buy', 'sell')),
  tab                      text NOT NULL CHECK (tab IN ('paper', 'real')),
  origin_tag               text NOT NULL,
  requested_qty            numeric NOT NULL,
  requested_price          numeric NOT NULL,
  outcome                  text NOT NULL CHECK (outcome IN (
                              'approved-executed', 'approved-not-executed', 'rejected',
                              'pending-approval', 'manually-approved', 'manually-rejected',
                              -- The CRO's veto. Omitted here once, and every veto
                              -- update was rejected and swallowed (F42). The DO
                              -- block near the end of this file is what fixes an
                              -- EXISTING database; this keeps a new one identical.
                              'rejected-by-risk'
                            )),
  urgency                  text NOT NULL,
  rejection_reasons        jsonb NOT NULL DEFAULT '[]',
  conflict_notes           jsonb NOT NULL DEFAULT '[]',
  caution_notes            jsonb NOT NULL DEFAULT '[]',
  risk_checks              jsonb,          -- { [checkName]: { ok, status, detail } }
  stop_loss                numeric,
  take_profit               numeric,
  recommended_qty          numeric,
  ensemble_consensus       text,
  ensemble_confidence_pct  numeric,
  debate_recommendation    text,
  debate_confidence_pct    numeric,
  rationale                text,
  trade_log_entry_id       text REFERENCES trades (id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS idx_decisions_symbol_ts ON decisions (symbol, ts DESC);
CREATE INDEX IF NOT EXISTS idx_decisions_outcome ON decisions (outcome);
COMMENT ON TABLE decisions IS 'Complete Audit Trail — every Supervisor decision, not just executed trades. Replaces .data/decisions.json.';
-- Every decision is written once and never edited by application code
-- (see components/Supervisor.tsx / TradingControlsPanel.tsx) — enforce
-- that at the DB layer too, same as strategy_versions below.
REVOKE UPDATE, DELETE ON decisions FROM PUBLIC;


-- Source: lib/reflectionStore.server.ts / ReflectionRecord
CREATE TABLE IF NOT EXISTS reflections (
  trade_id             text PRIMARY KEY REFERENCES trades (id) ON DELETE CASCADE,
  ts                   timestamptz NOT NULL,
  symbol               text NOT NULL,
  content              text NOT NULL,
  sections             jsonb,           -- parsed {WHY, FAILED_SIGNAL, EARLIER_EXIT, CONFIDENCE, LESSON}; null if the model didn't follow the labeled format
  entry_context_used   text,
  exit_context_used    text NOT NULL,
  finish_reason        text,
  -- WHO WROTE `content`: 'model' or 'rules'.
  --
  -- Added when the reflection graph gained an LLM node (Phase 33). Before that
  -- every lesson came from the same three template strings, so provenance was
  -- implicit. Now a row can hold either a template or real model analysis, and
  -- those carry very different weight as evidence — the Evaluation layer and the
  -- learning dashboard both read this table, and without this column they would
  -- average a canned string and a reasoned finding together as if they were the
  -- same observation.
  --
  -- Nullable: rows written before this existed genuinely have unknown
  -- provenance, and defaulting them to 'rules' would assert something not known.
  lesson_source        text CHECK (lesson_source IN ('model', 'rules')),
  -- The model and token count, or why the model was not used. Answers "why is
  -- this lesson generic?" without reading the logs.
  lesson_detail        text
);
COMMENT ON TABLE reflections IS 'One post-trade reflection per closed trade. Replaces .data/reflections.json.';


-- Source: lib/memoryStore.server.ts — a SINGLETON today, not a list.
CREATE TABLE IF NOT EXISTS memory_prefs (
  id               text PRIMARY KEY DEFAULT 'default',
  risk_preference  text CHECK (risk_preference IN ('conservative', 'moderate', 'aggressive')),
  updated_at       timestamptz
);
INSERT INTO memory_prefs (id) VALUES ('default') ON CONFLICT (id) DO NOTHING;
COMMENT ON TABLE memory_prefs IS 'Only the explicitly-stated risk preference — everything else "memory" surfaces (win rate, favorite assets, active hours) is computed live from trades, never duplicated here. Replaces .data/memory-prefs.json.';


-- Source: lib/debateStore.server.ts / DebateRecord (lib/debate/types.ts)
CREATE TABLE IF NOT EXISTS debate_records (
  id                       text PRIMARY KEY,
  ts                       timestamptz NOT NULL,
  symbol                   text NOT NULL,
  opinions                 jsonb NOT NULL,  -- array of {agent, label, recommendation, confidence, evidence[]} — one per of the 7 debate agents
  moderator                jsonb NOT NULL,  -- {recommendation, rawConfidence, agreementSummary, supportingEvidence[], opposingViews[], agentBreakdown[]}
  regime                   jsonb,           -- nullable {trend, vol}
  calibrated_confidence    numeric,
  risk_level               text NOT NULL CHECK (risk_level IN ('Low', 'Medium', 'High')),
  suggested_position_pct   numeric,
  trade_id                 text REFERENCES trades (id) ON DELETE SET NULL,
  outcome                  text CHECK (outcome IN ('win', 'loss')),
  outcome_pnl_usd          numeric
);
CREATE INDEX IF NOT EXISTS idx_debate_records_symbol_ts ON debate_records (symbol, ts DESC);
CREATE INDEX IF NOT EXISTS idx_debate_records_trade_id ON debate_records (trade_id);
COMMENT ON TABLE debate_records IS 'Starts as a prediction (trade_id/outcome null); updated once linked to a trade that has since closed. Replaces .data/debate-records.json.';


-- Source: lib/strategyVersionStore.server.ts / StrategyVersion — APPEND-ONLY.
CREATE TABLE IF NOT EXISTS strategy_versions (
  id               text PRIMARY KEY,
  ts               timestamptz NOT NULL,     -- deployment date
  symbol           text NOT NULL,
  asset_type       text NOT NULL CHECK (asset_type IN ('crypto', 'equity')),
  interval         text NOT NULL,
  objective        text NOT NULL CHECK (objective IN ('profitFactor', 'totalReturnPct', 'sharpeApprox', 'expectancyUsd')),
  algorithm        text NOT NULL CHECK (algorithm IN ('grid', 'random', 'genetic', 'bayesian')),
  params           jsonb NOT NULL,           -- {emaFast, emaSlow, rsiThreshold, atrMultiplier, rewardRiskRatio}
  train_metrics    jsonb,                    -- {tradeCount, winRate, profitFactor, maxDrawdownPct, totalReturnPct}
  test_metrics     jsonb,                    -- same shape, OUT-OF-SAMPLE — the number to trust over train_metrics
  stability_score  numeric,                  -- 0-100, nullable
  note             text
);
CREATE INDEX IF NOT EXISTS idx_strategy_versions_symbol_ts ON strategy_versions (symbol, ts DESC);
COMMENT ON TABLE strategy_versions IS 'Versions the Backtest Optimizer''s TunableParams (the live 9-agent Strategy Ensemble is hardcoded with no parameters — nothing to version there). Never overwritten. Replaces .data/strategy-versions.json.';
REVOKE UPDATE, DELETE ON strategy_versions FROM PUBLIC;


-- Source: lib/missionStore.server.ts / Mission (lib/missionPlanner.ts)
CREATE TABLE IF NOT EXISTS missions (
  id           text PRIMARY KEY,
  type         text NOT NULL CHECK (type IN (
                 'growth', 'capital-preservation', 'event-reduction',
                 'accumulation', 'cash-allocation', 'capital-target'
               )),
  name         text NOT NULL,
  description  text NOT NULL,
  status       text NOT NULL CHECK (status IN ('active', 'paused', 'completed', 'failed', 'expired')),
  created_at   timestamptz NOT NULL,
  updated_at   timestamptz NOT NULL,
  expires_at   timestamptz,          -- NULL = no expiry
  -- Discriminated union on `type` — kept as jsonb rather than six nullable
  -- column sets. Note 'capital-target' deliberately carries NO deadline
  -- (see lib/missionPlanner.ts): a hard time limit on a dollar goal pushes
  -- toward unsafe risk-taking.
  target       jsonb NOT NULL,
  progress     jsonb NOT NULL,       -- {currentPct, status, lastEvaluatedAt, detail}
  constraints  jsonb NOT NULL DEFAULT '[]',
  checkpoints  jsonb NOT NULL DEFAULT '[]',  -- capped at ~100 most recent in application code
  -- Total equity OBSERVED when the mission was created: the anchor every
  -- "since the mission began" figure is measured from.
  --
  -- A column rather than a key inside `target` because it is a plain number every
  -- mission type has, and because progress used to be computed against
  -- `target.startEquityUsd` — a figure the USER TYPED — which made a
  -- capital-target mission read 100% and flip straight to 'completed' the moment
  -- it was created. NULL means "created before this column existed";
  -- `evaluateMission` then falls back to the observed context equity, never to
  -- the declared start.
  baseline_equity_usd  numeric
);
CREATE INDEX IF NOT EXISTS idx_missions_status ON missions (status);
COMMENT ON TABLE missions IS 'Strategic missions (Phase 22). At most one row should be status=active at a time — enforced in application code, not by a DB constraint. Replaces .data/missions.json.';


-- Source: lib/hypothesisStore.server.ts / HypothesisRecord
CREATE TABLE IF NOT EXISTS hypotheses (
  id              text PRIMARY KEY,
  trade_id        text NOT NULL REFERENCES trades (id) ON DELETE CASCADE,
  ts              timestamptz NOT NULL,
  symbol          text NOT NULL,
  claim           text NOT NULL,
  suggested_test  text NOT NULL,
  status          text NOT NULL CHECK (status IN ('proposed', 'dismissed', 'validated', 'rejected', 'applied')),
  review_note     text,                -- the human's own note when changing status
  updated_at      timestamptz NOT NULL,
  UNIQUE (trade_id)                    -- upserted by trade_id, matching saveHypothesis()
);
CREATE INDEX IF NOT EXISTS idx_hypotheses_status ON hypotheses (status);
COMMENT ON TABLE hypotheses IS
  'Stage 2 of the self-learning pipeline. CRITICAL: status=''applied'' only ever records that a HUMAN made a change themselves — no application code sets it, and nothing here may write to trading_controls or strategy config. See lib/hypothesisAgent.ts. Replaces .data/hypotheses.json.';


-- Source: lib/collaborationStore.server.ts / CollaborationRecord — APPEND-ONLY.
CREATE TABLE IF NOT EXISTS collaboration_requests (
  id                  text PRIMARY KEY,
  ts                  timestamptz NOT NULL,
  symbol              text NOT NULL,
  side                text NOT NULL CHECK (side IN ('buy', 'sell')),
  own_confidence_pct  numeric NOT NULL,
  trigger_reason      text NOT NULL,     -- what conflicted / why a second opinion was requested
  provider            text NOT NULL,     -- which second-opinion provider was asked
  model               text NOT NULL,
  opinion             jsonb,             -- {recommendation, confidencePct, reasoning}; NULL if the request failed or didn't parse
  error               text,              -- populated instead of `opinion` on failure — never both null silently
  CHECK (opinion IS NOT NULL OR error IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_collaboration_symbol_ts ON collaboration_requests (symbol, ts DESC);
COMMENT ON TABLE collaboration_requests IS
  'Every second-opinion request/response, for attribution. Advisory only — a recorded opinion never overrides Risk or the Supervisor. Replaces .data/collaboration.json.';
REVOKE UPDATE, DELETE ON collaboration_requests FROM PUBLIC;


-- Source: lib/autonomousCycleStore.server.ts / AutonomousCycleRecord
CREATE TABLE IF NOT EXISTS autonomous_cycles (
  id                    text PRIMARY KEY,
  ts                    timestamptz NOT NULL,
  outcome               text NOT NULL CHECK (outcome IN ('traded', 'no-trade', 'error')),
  -- The full ranked slate this cycle weighed, best-first, each with its
  -- own reasons AND blockers — so a decision is auditable against what it
  -- was chosen OVER, not just what was chosen.
  considered            jsonb NOT NULL DEFAULT '[]',
  acted_symbol          text,
  acted_side            text CHECK (acted_side IN ('buy', 'sell')),
  acted_margin_usd      numeric,
  acted_leverage        numeric,
  -- Deliberately NOT a foreign key to agent_tasks. That table is in
  -- SECTION 2 (client-side localStorage today), so a FK here would both
  -- fail on execution order and break a Section-1-only migration — which
  -- is the realistic first migration, since Section 1 is what's already
  -- server-persisted. Add the constraint if and when agent_tasks actually
  -- moves server-side.
  agent_task_id         text,
  -- Always populated, including for no-trade cycles. A cycle that decided
  -- not to trade is still a decision and must state why.
  decision_summary      text NOT NULL,
  mission_id            text REFERENCES missions (id) ON DELETE SET NULL,
  mission_progress_pct  numeric
);
CREATE INDEX IF NOT EXISTS idx_autonomous_cycles_ts ON autonomous_cycles (ts DESC);
CREATE INDEX IF NOT EXISTS idx_autonomous_cycles_outcome ON autonomous_cycles (outcome);
COMMENT ON TABLE autonomous_cycles IS
  'Journal of EVERY autonomous loop cycle including no-trade ones. Unlike the other append-only stores this one is TRIMMED (application code keeps the most recent 500) because it appends on a fixed interval indefinitely. Replaces .data/autonomous-cycles.json.';


-- Source: lib/newsProviderUsage.server.ts — a SINGLETON daily counter,
-- reset when the UTC date rolls over. Exists to respect free-tier news
-- provider quotas, not as analytics.
CREATE TABLE IF NOT EXISTS news_provider_usage (
  id      text PRIMARY KEY DEFAULT 'default',
  date    date NOT NULL,        -- UTC date these counts belong to
  counts  jsonb NOT NULL DEFAULT '{}'   -- { [providerId]: callCount }
);
COMMENT ON TABLE news_provider_usage IS 'Per-UTC-day news API call counts. Replaces .data/news-usage.json.';


-- ============================================================================
-- SECTION 2 — currently client-side only (localStorage), included for
-- completeness if you ever centralize chat/portfolio/agent state server-side.
-- ============================================================================

-- Source: components/AppState.tsx / Conversation, Message (lib/types.ts)
CREATE TABLE IF NOT EXISTS conversations (
  id          text PRIMARY KEY,
  title       text NOT NULL,
  created_at  timestamptz NOT NULL,
  updated_at  timestamptz NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
  id               text PRIMARY KEY,
  conversation_id  text NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,
  role             text NOT NULL CHECK (role IN ('user', 'assistant')),
  content          text NOT NULL,
  ts               timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation_ts ON messages (conversation_id, ts);


-- Source: components/Portfolio.tsx / PortfolioState, Position (lib/types.ts)
CREATE TABLE IF NOT EXISTS positions (
  id        bigserial PRIMARY KEY,
  tab       text NOT NULL CHECK (tab IN ('paper', 'real')),
  symbol    text NOT NULL,
  qty       numeric NOT NULL,
  avg_cost  numeric NOT NULL,
  UNIQUE (tab, symbol)
);

CREATE TABLE IF NOT EXISTS paper_account (
  id    text PRIMARY KEY DEFAULT 'default',
  cash  numeric NOT NULL
);
INSERT INTO paper_account (id, cash) VALUES ('default', 25000) ON CONFLICT (id) DO NOTHING;
COMMENT ON TABLE paper_account IS 'Real tab has no tracked cash/equity in this app by design — see lib/riskManager.ts''s checkPositionRisk. Starting balance (25000) matches PAPER_STARTING_EQUITY.';


-- Source: lib/types.ts / AgentTask — includes the advanced-agent fields
-- (trailing stop, scale-out, ATR stops, signal-gated entries).
CREATE TABLE IF NOT EXISTS agent_tasks (
  id                            text PRIMARY KEY,
  conversation_id               text REFERENCES conversations (id) ON DELETE SET NULL,
  tab                           text NOT NULL CHECK (tab IN ('paper', 'real')),
  symbol                        text NOT NULL,
  side                          text NOT NULL CHECK (side IN ('buy', 'sell')),
  margin_usd                    numeric NOT NULL,
  leverage                      numeric NOT NULL,
  total_trades                  integer NOT NULL,
  executed_trades               integer NOT NULL DEFAULT 0,
  mode                          text NOT NULL CHECK (mode IN ('interval', 'take-profit', 'conditional-watch')),
  interval_minutes              numeric,
  tp_percent                    numeric,
  sl_percent                    numeric,
  trigger_condition             jsonb,          -- PlanCondition
  watch_condition               jsonb,          -- PlanCondition
  plan_stage                    text CHECK (plan_stage IN ('trigger', 'watch')),
  status                        text NOT NULL CHECK (status IN ('running', 'completed', 'cancelled', 'error')),
  created_at                    timestamptz NOT NULL,
  next_run_at                   timestamptz,
  current_entry_price           numeric,
  current_qty                   numeric,
  realized_total                numeric NOT NULL DEFAULT 0,
  rationale                     text,
  error_message                 text,
  trailing_stop_percent         numeric,
  current_peak_price            numeric,
  scale_out_levels              jsonb,          -- [{tpPercent, closeFraction}, ...]
  scaled_out_levels             jsonb,          -- [0, 1, ...] indices already fired
  break_even_armed              boolean NOT NULL DEFAULT false,
  use_atr_stops                 boolean NOT NULL DEFAULT false,
  atr_multiplier_tp             numeric,
  atr_multiplier_sl             numeric,
  require_signal_confirmation   boolean NOT NULL DEFAULT false,
  min_ensemble_confidence_pct   numeric,
  min_debate_confidence_pct     numeric,
  -- Continuous monitoring: close an open leg early when the Strategy
  -- Ensemble flips decisively against it. Unset reproduces the original
  -- TP/SL-only behavior. See lib/agentEngine.ts's ThesisContext.
  exit_on_thesis_invalidation   boolean NOT NULL DEFAULT false,
  thesis_exit_confidence_pct    numeric   -- defaults to 70 in code when unset
);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks (status);

CREATE TABLE IF NOT EXISTS agent_events (
  id               text PRIMARY KEY,
  ts               timestamptz NOT NULL,
  agent_id         text NOT NULL REFERENCES agent_tasks (id) ON DELETE CASCADE,
  conversation_id  text REFERENCES conversations (id) ON DELETE SET NULL,
  kind             text NOT NULL CHECK (kind IN ('opened', 'closed', 'completed', 'cancelled', 'error', 'staged')),
  message          text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_events_agent_ts ON agent_events (agent_id, ts);


-- Source: lib/types.ts / WatchItem, Config, McpServer
CREATE TABLE IF NOT EXISTS watchlist (
  symbol          text PRIMARY KEY,
  type            text NOT NULL CHECK (type IN ('crypto', 'equity')),
  binance_symbol  text
);

-- SEEDED, AND IT WAS NOT BEFORE — which cost the operator their watchlist.
--
-- `memory_prefs`, `paper_account` and `trading_controls` all carry a seed row
-- here, so a full reset (`scripts/reset_database.py --all`) empties them and the
-- next `init_db` puts them straight back. `watchlist` had no seed, so it was the
-- ONE table where a reset was a permanent loss — and nothing said so. On
-- 2026-09-26 a reset erased four symbols that had to be re-entered by hand.
--
-- These five are the operator's trading universe. Kept in the DISPLAY form
-- (`SOL/USDT`, not `SOL/USDT:USDT`) because that is the form every caller in
-- this system uses; `Venue.resolve_symbol` maps it to the venue's perpetual at
-- the order boundary, and `tradeable_universe._normalise` strips the settle
-- suffix when comparing, so one spelling is enough here.
--
-- BTC IS HERE AS A SIGNAL, NOT AS SOMETHING TO TRADE. `tradeable_universe`
-- blocks it by default (`UNTRADEABLE_SYMBOLS`), and `start_session` refuses a
-- session on it outright. It stays in the watchlist because it is the market's
-- beta: `triggers.py` attributes regime triggers to it, `REGIME_WATCH` polls it,
-- and `market_context` reads it as the benchmark for every other symbol's
-- relative strength. Removing it as an OBSERVED symbol would blind every alt
-- decision — the two questions ("what needs prices?" and "what may we open?")
-- are answered by two different lists on purpose.
--
-- ON CONFLICT DO NOTHING, so an operator who removes one from the dashboard does
-- not have it silently reappear on the next restart. Only a wiped table refills.
INSERT INTO watchlist (symbol, type) VALUES
  ('BTC/USDT',  'crypto'),
  ('ETH/USDT',  'crypto'),
  ('SOL/USDT',  'crypto'),
  ('XRP/USDT',  'crypto'),
  ('DOGE/USDT', 'crypto')
ON CONFLICT (symbol) DO NOTHING;

CREATE TABLE IF NOT EXISTS config (
  id                 text PRIMARY KEY DEFAULT 'default',
  provider           text NOT NULL,
  model              text NOT NULL DEFAULT '',
  temperature        numeric NOT NULL,
  max_tokens         integer NOT NULL,
  theme              text NOT NULL CHECK (theme IN ('amber', 'cyan', 'green', 'magenta')),
  api_keys           jsonb NOT NULL DEFAULT '{}',   -- see db/README.md's security note before storing this server-side
  base_url_override  text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS mcp_servers (
  id    text PRIMARY KEY,
  name  text NOT NULL,
  url   text NOT NULL
);


-- Source: components/TradingControls.tsx — pause/approval-threshold/risk overrides + the pending-approval queue.
CREATE TABLE IF NOT EXISTS trading_controls (
  id                             text PRIMARY KEY DEFAULT 'default',
  paused                         boolean NOT NULL DEFAULT false,
  manual_approval_threshold_usd  numeric,
  risk_config_overrides          jsonb NOT NULL DEFAULT '{}',  -- Partial<RiskConfig> — see lib/riskManager.ts's DEFAULT_RISK_CONFIG for the full field list
  -- Operator-declared starting capital for the 'real' tab, which has no
  -- exchange-tracked cash balance. NULL means the equity-dependent risk
  -- checks (position risk, daily loss, drawdown, portfolio exposure) read
  -- 'unavailable' for real trades — see lib/riskManager.ts.
  --
  -- NOTE: this is NOT a hard leverage ceiling. ABSOLUTE_MAX_LEVERAGE lives
  -- in code, deliberately outside RiskConfig, precisely so it cannot be
  -- overridden from configuration — including from this table. Do not add
  -- a leverage column here.
  real_starting_capital_usd      numeric,
  -- Collaboration Protocol second-opinion model. Lives here rather than
  -- in `config` because components/Supervisor.tsx (the consumer) sits
  -- above AppStateProvider in the provider tree and cannot read Config.
  second_opinion_provider           text NOT NULL DEFAULT '',   -- '' = feature disabled
  second_opinion_model              text NOT NULL DEFAULT '',
  second_opinion_api_keys           jsonb NOT NULL DEFAULT '{}',  -- keyed by provider id; see db/README.md's security note
  second_opinion_base_url_override  text NOT NULL DEFAULT ''
);
INSERT INTO trading_controls (id) VALUES ('default') ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS pending_approvals (
  id                   text PRIMARY KEY,
  dedupe_key           text,             -- e.g. an agent_tasks.id, so a repeating tick loop doesn't queue duplicates
  created_at           timestamptz NOT NULL,
  symbol               text NOT NULL,
  side                 text NOT NULL CHECK (side IN ('buy', 'sell')),
  tab                  text NOT NULL CHECK (tab IN ('paper', 'real')),
  qty                  numeric NOT NULL,
  price                numeric NOT NULL,
  notional_usd         numeric NOT NULL,
  origin_tag           text NOT NULL,
  rationale            text,
  requested_leverage   numeric,
  entry_context        text,
  debate_id            text,
  decision_summary     text NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_approvals_dedupe ON pending_approvals (dedupe_key);


-- ============================================================================
-- SECTION 3 — Additional TradingOS AI Core Tables (Phase 2 Additions)
-- ============================================================================

-- Source: 13_DATABASE_SCHEMA.md / Risk Engine Events
CREATE TABLE IF NOT EXISTS risk_events (
  event_id        text PRIMARY KEY,
  tar_id          text, -- Links to trade request (may not exist in trades table if rejected)
  decision        text NOT NULL CHECK (decision IN ('APPROVED', 'REJECTED')),
  rule_breached   text,
  rationale       text NOT NULL,
  timestamp       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_risk_events_ts ON risk_events (timestamp DESC);
COMMENT ON TABLE risk_events IS 'Immutable log of every Chief Risk Officer (CRO) decision (approvals and vetoes).';

-- Source: 13_DATABASE_SCHEMA.md / Knowledge Graph (Relational Mapping)
-- Note: While Cypher/Neo4j is ideal, this provides a relational fallback for the Knowledge Graph.
CREATE TABLE IF NOT EXISTS kg_nodes (
  id              text PRIMARY KEY,
  type            text NOT NULL CHECK (type IN ('Trade', 'Strategy', 'MarketRegime', 'MacroEvent', 'Lesson')),
  properties      jsonb NOT NULL DEFAULT '{}',
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_kg_nodes_type ON kg_nodes (type);

CREATE TABLE IF NOT EXISTS kg_edges (
  id              text PRIMARY KEY,
  source_node_id  text NOT NULL REFERENCES kg_nodes (id) ON DELETE CASCADE,
  target_node_id  text NOT NULL REFERENCES kg_nodes (id) ON DELETE CASCADE,
  relation_type   text NOT NULL CHECK (relation_type IN ('EXECUTED_DURING', 'CAUSED_LIQUIDATION', 'INVALIDATED_BY', 'SUPPORTED_BY', 'GENERATED_LESSON')),
  properties      jsonb NOT NULL DEFAULT '{}',
  created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_kg_edges_relations ON kg_edges (source_node_id, target_node_id);
COMMENT ON TABLE kg_nodes IS 'Knowledge Graph entities mapping.';
COMMENT ON TABLE kg_edges IS 'Knowledge Graph edges/relationships mapping.';


-- =====================================================================
-- Source: spec Section 19 + Section 22.4 (Execution Engine)
--
--   "Every execution must be scored (latency, slippage, fill quality) and
--    that score written back to docs/13_DATABASE_SCHEMA.md so the
--    Evaluation layer can use it."
--
-- This table did not exist, and none of the three inputs was being
-- captured: slippage was hardcoded to 0.0 in OrderFilledEvent, latency was
-- never measured, and fill_quantity was set to the REQUESTED size, so a
-- partial fill was recorded as complete.
--
-- Written by backend/agents/execution_agent.py::_persist_execution_quality.
-- =====================================================================
CREATE TABLE IF NOT EXISTS execution_quality (
  -- order_id is the primary key rather than a surrogate: one exchange order
  -- gets exactly one score, and the idempotent client-order-id means a
  -- retried submission must not produce a second row.
  order_id            text PRIMARY KEY,
  tar_id              text NOT NULL,
  ts                  timestamptz NOT NULL DEFAULT now(),
  symbol              text NOT NULL,
  exchange            text NOT NULL,
  tab                 text NOT NULL CHECK (tab IN ('paper', 'real')),

  requested_qty       numeric NOT NULL,
  -- The quantity the exchange actually filled. Distinct from requested_qty
  -- on purpose: a partial fill must be visible, not inferred.
  filled_qty          numeric NOT NULL,
  fully_filled        boolean NOT NULL,

  -- Signed so positive is always a COST, and side-aware (a fill above the
  -- reference costs a buyer and benefits a seller). NULL when there was no
  -- reference price to measure against.
  slippage_bps        numeric,
  latency_ms          numeric,

  -- NULL means "not measurable", NOT zero. The Evaluation layer must
  -- EXCLUDE NULL scores from averages rather than treat them as bad
  -- executions — a fill with no reference price is not a bad fill. Averaging
  -- unmeasurable fills in as zero would make execution quality look worse
  -- the more often the price feed drops out.
  score               numeric CHECK (score IS NULL OR (score >= 0 AND score <= 100)),
  components_measured integer NOT NULL,
  components_total    integer NOT NULL,

  notes               jsonb NOT NULL DEFAULT '[]',
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_execution_quality_ts ON execution_quality (ts DESC);
CREATE INDEX IF NOT EXISTS idx_execution_quality_symbol ON execution_quality (symbol, ts DESC);
-- Partial fills are the rows worth finding quickly when reconciling the book
-- against the exchange.
CREATE INDEX IF NOT EXISTS idx_execution_quality_partial ON execution_quality (fully_filled) WHERE fully_filled = false;
COMMENT ON TABLE execution_quality IS 'Per-order execution score (fill completeness, slippage, latency). A NULL score means not measurable and must be excluded from averages, never counted as zero.';

-- ---------------------------------------------------------------------
-- Browser-state tables, added when localStorage stopped being the store.
--
-- Everything above was already declared with a "Source: lib/xStore.server.ts"
-- comment — this schema was designed for exactly this migration and simply had
-- not been wired to the Next.js side. These two had no table because they lived
-- ONLY in localStorage and so had no server store to name.
-- ---------------------------------------------------------------------

-- Source: LS_KEYS.exchangeAccounts / components/ExchangeAccounts.tsx
CREATE TABLE IF NOT EXISTS exchange_accounts (
  id              text PRIMARY KEY,
  label           text NOT NULL,
  exchange        text NOT NULL,
  -- Whether the operator has marked this account live. Advisory only: the
  -- backend's LIVE_TRADING flag is the gate that actually routes real orders,
  -- and nothing in this table can raise it.
  enabled         boolean NOT NULL DEFAULT false,
  testnet         boolean NOT NULL DEFAULT true,
  -- SECRETS ARE DELIBERATELY NOT STORED HERE.
  --
  -- An API key with trading permission, sitting in a hosted database, is a
  -- materially different risk from one in a single browser's localStorage: a
  -- database backup, a read replica, a leaked connection string or a SQL
  -- injection anywhere in the app now exposes funds. So the key STAYS in the
  -- browser and only its last four characters are recorded, which is enough to
  -- tell two accounts apart in the UI and useless to an attacker.
  --
  -- If you want cross-device keys, that needs envelope encryption with a KMS
  -- key the database itself cannot read. Do not "temporarily" add a
  -- plaintext api_key column here.
  api_key_last4   text,
  has_secret      boolean NOT NULL DEFAULT false,
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE exchange_accounts IS 'Exchange account metadata. Credentials are NOT stored — see the api_key_last4 comment.';

-- Source: LS_KEYS.pvHistory — the portfolio-value curve the analytics panels plot.
CREATE TABLE IF NOT EXISTS pv_history (
  -- One row per (tab, ts). A second sample in the same millisecond is the same
  -- observation, so the primary key drops it rather than double-counting.
  tab             text NOT NULL CHECK (tab IN ('paper', 'real')),
  ts              timestamptz NOT NULL,
  -- Cash + marked positions at that instant.
  total_value     numeric NOT NULL,
  cash            numeric,
  -- NULL when a position could not be priced, so the total is PARTIAL. A caller
  -- must not treat a partial total as a complete one — that is how an equity
  -- curve comes to show a drop that was really a missing price.
  positions_value numeric,
  complete        boolean NOT NULL DEFAULT true,
  PRIMARY KEY (tab, ts)
);
CREATE INDEX IF NOT EXISTS idx_pv_history_tab_ts ON pv_history (tab, ts DESC);
COMMENT ON TABLE pv_history IS 'Portfolio value samples. `complete=false` means some position had no price and total_value is partial.';

-- ============================================================================
-- SECTION 3b — BACKEND-OWNED STATE (the Python agent, not the browser)
--
-- WHY THESE ARE SEPARATE TABLES AND NOT `positions` / `paper_account`
--
-- CLAUDE.md said Postgres had "a `positions` table built for this that nothing
-- writes to", and the obvious fix was to have the backend write it. That would
-- have corrupted both books.
--
-- `lib/portfolioStore.server.ts::saveBook` runs `DELETE FROM positions` and
-- re-inserts the BROWSER's whole book in one transaction, because "absent from
-- the payload" is how the browser expresses a close. So `positions` is not
-- unowned — it is owned by the Next.js side, and it is replaced wholesale on
-- every save. Two writers on it would mean:
--
--   * the operator saving the browser book DELETES every position the agent is
--     holding, and the agent then re-creates them on its next write, and
--   * the agent's write resurrects a position the operator just closed.
--
-- That is precisely the "two data stores, both real — do not consolidate them"
-- failure CLAUDE.md warns about, one level down. The backend gets its own
-- tables, named so the ownership is unmistakable at a glance in psql.
--
-- These are the AGENT's book. `positions` / `paper_account` remain the
-- BROWSER's. They are two actors holding two books, which is the existing
-- design — see `/api/catalog/orders`'s `source` field.
-- ============================================================================

-- Source: backend/services/portfolio_store.py — the backend paper book.
CREATE TABLE IF NOT EXISTS agent_paper_account (
  id          text PRIMARY KEY DEFAULT 'default',
  cash        numeric NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
-- NOT seeded with a starting balance, deliberately. An absent row means "this
-- process has never traded", which `load_portfolio()` answers with
-- PAPER_STARTING_CASH; a seeded row would be indistinguishable from an account
-- that had genuinely traded its way back to exactly 25,000.
COMMENT ON TABLE agent_paper_account IS 'Backend agent paper cash. Distinct from paper_account, which is the browser''s. See SECTION 3b.';

CREATE TABLE IF NOT EXISTS agent_positions (
  tab            text NOT NULL CHECK (tab IN ('paper', 'real')),
  symbol         text NOT NULL,
  qty            numeric NOT NULL,
  avg_cost       numeric NOT NULL,
  -- Margin actually locked, which is NOT qty*avg_cost once leverage is involved.
  -- portfolio_store already tracks it and releases it proportionally on a
  -- partial close; dropping it here would make a restart over-report free cash.
  margin_locked  numeric,
  -- WHICH DIRECTION. 'buy' is a long, 'sell' a short. Absent this the book
  -- could only represent longs, and this agent trades perpetual futures and
  -- takes shorts — whose P&L is (entry - exit), the opposite sign. Defaults to
  -- 'buy' so rows written before this column existed read as the longs they
  -- were, rather than as NULL-direction positions nothing can value.
  side           text NOT NULL DEFAULT 'buy' CHECK (side IN ('buy', 'sell')),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tab, symbol)
);
COMMENT ON TABLE agent_positions IS 'Backend agent open positions, aggregated per symbol. Distinct from positions, which is the browser''s. See SECTION 3b.';

-- Source: backend/agents/position_monitor.py — THE LIVE WATCH LIST.
--
-- This is the safety-critical one. It is not a second copy of `agent_positions`:
-- that table is an aggregated book with no stops, and this one is keyed by the
-- TAR whose approval carries the stop the monitor is enforcing. Spec Section
-- 22.8's worst case is "the bot goes silent while holding a leveraged position",
-- and before this table a restart WAS that silence — the position stayed open at
-- the exchange with a stop that existed only in a dead process's memory.
--
-- Rows are DELETED on close rather than marked closed. This table answers one
-- question — "what must be watched right now?" — and a closed row can only make
-- that answer wrong. Closed-position history already lives in `trades`,
-- `decisions` and `reflections`; a fourth copy here would be a fourth thing to
-- disagree with them.
-- ---------------------------------------------------------------------------
-- EXECUTION SUBMISSIONS — the idempotency key store.
--
-- `execution_service._submitted` is an in-process dict, so a plan whose TAR was
-- published immediately before a crash could be submitted AGAIN after the
-- restart. For an open that means the position is opened twice, at full size,
-- against one decision — the same outcome the concurrent-claim fix already
-- closed for two tasks in one process, reached instead by a restart.
--
-- The basis is the PRIMARY KEY, so the claim is the INSERT: concurrency and
-- durability are the same operation, decided by the database rather than by
-- ordering in this codebase.
--
-- A CLOSE IS NEVER RECORDED HERE. `_close` withholds its basis on a wiring
-- failure precisely so the exit stays retryable (invariant 4), and a durable
-- claim would make that permanent — the retry refused as a duplicate while the
-- position stayed open. Exits are never blocked, including by this table.
CREATE TABLE IF NOT EXISTS execution_submissions (
  basis       text PRIMARY KEY,
  ts          timestamptz NOT NULL DEFAULT now(),
  symbol      text,
  intent      text,
  tar_id      text,
  outcome     text
);
CREATE INDEX IF NOT EXISTS idx_execution_submissions_ts ON execution_submissions (ts DESC);

CREATE TABLE IF NOT EXISTS monitored_positions (
  tar_id       text PRIMARY KEY,
  -- 'pending' = risk approved it and the fill has not arrived. Persisted too,
  -- because a restart between approval and fill is exactly how a fill becomes an
  -- UNPROTECTED position: the monitor would have no stop to join it to.
  status       text NOT NULL CHECK (status IN ('pending', 'open')),
  symbol       text NOT NULL,
  tab          text NOT NULL CHECK (tab IN ('paper', 'real')),
  -- NULL while pending: side, size and entry are properties of the FILL.
  side         text CHECK (side IN ('buy', 'sell')),
  qty          numeric,
  entry_price  numeric,
  stop_loss    numeric,
  take_profit  numeric,
  peak_price   numeric,
  opened_at    timestamptz,
  -- The venue's id for the RESTING stop-loss order protecting this position.
  -- Persisted because a restart must be able to CANCEL it: an orphaned stop
  -- becomes an order to OPEN the opposite position the next time price touches
  -- it. NULL for paper positions, which have no venue order.
  stop_order_id text,
  -- The venue's id for the RESTING take-profit, the mirror of stop_order_id.
  -- Persisted for the same reason: a restart must be able to cancel it.
  tp_order_id   text,
  -- ATTRIBUTION, carried from the approval so the CLOSING trade row can record
  -- it. Without these three the learning loop is structurally dead:
  -- `strategy_performance` selects `WHERE pnl IS NOT NULL AND strategy IS NOT
  -- NULL`, only closes carry a pnl, and only opens carried a strategy — so the
  -- intersection was ALWAYS EMPTY and no strategy could ever accumulate a
  -- measured win rate. Verified against the live database: 12 closed trades,
  -- every one of them strategy NULL.
  strategy      text,
  run_id        text,
  entry_context text,
  updated_at   timestamptz NOT NULL DEFAULT now()
);

-- CREATE TABLE IF NOT EXISTS cannot add a column to a live table, exactly as it
-- could not widen the origin_tag CHECK. `init_db` applies this file on every
-- startup, so the ALTERs below are the part that actually reaches an existing
-- database.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS tp_order_id   text;
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS strategy      text;
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS run_id        text;
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS entry_context text;
CREATE INDEX IF NOT EXISTS idx_monitored_positions_status ON monitored_positions (status);
COMMENT ON TABLE monitored_positions IS 'Live stop-loss watch list. Rows are deleted on close — this is what must be watched NOW, not history.';


-- ---------------------------------------------------------------------
-- COLUMN ADDITIONS
--
-- `CREATE TABLE IF NOT EXISTS` above is a no-op on a table that already exists,
-- so it CANNOT add a column to a live database. Adding a field to a CREATE block
-- and expecting it to appear is the same mistake that left `execution_quality`
-- declared-but-never-created for months: the file was read, the statement ran, and
-- nothing happened.
--
-- Column additions therefore go HERE, as `ADD COLUMN IF NOT EXISTS`, which is
-- idempotent and safe to re-run on every startup alongside everything else.
--
-- Keep both in sync: a new column needs a line in its CREATE block (for a fresh
-- database) AND a line here (for an existing one). They are not redundant — they
-- serve two different starting states.
-- ---------------------------------------------------------------------

ALTER TABLE missions ADD COLUMN IF NOT EXISTS baseline_equity_usd numeric;

-- Phase 33 — lesson provenance. See the comment in the `reflections` CREATE
-- block for why a template lesson and a model-written one must stay
-- distinguishable in the table the Evaluation layer averages over.
ALTER TABLE reflections ADD COLUMN IF NOT EXISTS lesson_source text;
ALTER TABLE reflections ADD COLUMN IF NOT EXISTS lesson_detail text;

-- The venue's resting stop-loss order id. See the `monitored_positions` CREATE
-- block: without it a restart cannot cancel the stop it left behind, and an
-- orphaned stop is an order to open the opposite position.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS stop_order_id text;

-- Position direction. See the `agent_positions` CREATE block: a book that cannot
-- represent a short computes every short's realized P&L with the wrong sign.
ALTER TABLE agent_positions ADD COLUMN IF NOT EXISTS side text NOT NULL DEFAULT 'buy';

-- The graph run that produced this fill, so a trade can be traced back to the
-- 24-node reasoning behind it. Without it the trade-detail page's "How this
-- trade happened" can only show the entry and the outcome — the analysis,
-- regime and specialist votes exist in `graph_traces` with no way to join.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS run_id text;

-- Which strategy profile chose this trade. Without it no realised win rate can
-- be attributed, `historical_success_rate` stays None on all nine profiles, and
-- strategy scoring can never learn from its own results — which is the state the
-- system shipped in.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS strategy text;
CREATE INDEX IF NOT EXISTS idx_trades_strategy ON trades (strategy) WHERE strategy IS NOT NULL;

-- THE COST OF THE FILL. Nothing in this system subtracted a fee from any P&L
-- figure: `realized_pnl = (price - avgCost) * qty`, stored gross, aggregated
-- gross, and reported gross. Against this system's own backtest that is 58-74%
-- of the edge on every strategy it ranks as profitable, and it flips Swing and
-- Trend from break-even to losing. See `backend/services/fees.py`.
--
-- Recorded PER LEG rather than only on the close, because the entry leg's fee is
-- paid at entry and a round trip must subtract both. `position_monitor` carries
-- the entry fee on the watch row so the close can net it out.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS fee numeric;

-- Whether `fee` is what the VENUE reported or what this system MODELLED.
--
-- Invariant 6 applied to a cost. A paper fill has no venue and therefore no fee
-- to report, so modelling is the only honest option — but a modelled cost
-- presented indistinguishably from a measured one makes paper P&L look exactly
-- as authoritative as real P&L when it is strictly an estimate. NULL means the
-- row predates fee accounting, which is different again from either.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS fee_measured boolean;

-- The fee paid to OPEN this position, carried so the close can report P&L net of
-- the whole round trip. Without it the close knows only its own side's cost and
-- would report a trade as profitable that paid more in fees than it made.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS entry_fee numeric;

-- The entry-to-stop distance as it was AT ENTRY, in price units.
--
-- Needed because the trailing stop measures progress in R, and `stop_loss` stops
-- being a usable denominator the moment anything moves it: the partial take-profit
-- moves the stop to break-even, which makes `abs(entry - stop)` zero. Persisted so
-- a restart does not lose the scale the trail is measured on and silently stop
-- trailing a position it is still watching.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS initial_risk numeric;

-- The funding rate as it stood when this position was opened, per settlement.
--
-- Perpetuals charge funding at 00:00/08:00/16:00 UTC to whoever is open at that
-- instant, and nothing in this system ever accounted for it. Captured at ENTRY
-- rather than read at close, because the close path is safety-critical and must
-- not wait on an HTTP round trip to learn what a position cost.
--
-- That makes the resulting figure an ESTIMATE: the rate floats between
-- settlements. See `backend/services/funding.py` for why funding is counted in
-- DISCRETE settlements crossed rather than pro-rated by hours held.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS funding_rate numeric;

-- The ADVERSE extreme reached while this position was open, the mirror of
-- peak_price. Persisted so a restart does not reset it to the entry and quietly
-- understate how far the position went against us.
ALTER TABLE monitored_positions ADD COLUMN IF NOT EXISTS worst_price numeric;

-- Funding paid (positive) or received (negative) over the life of the trade.
-- Signed, because a SHORT is CREDITED when the rate is positive and that income
-- is real — a model that only ever subtracts would understate exactly the trades
-- this system takes most.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS funding numeric;

-- EXCURSION, IN R. The two numbers a closed trade log cannot otherwise answer.
--
-- A trade row records entry and exit. It does NOT record the PATH between them,
-- and without the path whole classes of question are unanswerable from history:
--
--   mfe_r  maximum FAVOURABLE excursion — the best unrealised profit reached,
--          in units of initial risk. This is what decides whether a trailing
--          stop would have captured more than a fixed target or a break-even
--          stop. Replaying a trail against five days of real fills was
--          impossible precisely because this was not stored: a trailed stop sits
--          at `peak - 1R`, so its outcome depends entirely on where the peak was.
--
--   mae_r  maximum ADVERSE excursion — the worst unrealised loss survived. This
--          separates a stop that was genuinely hit from one that was merely too
--          tight. A trade that dipped to -0.9R and then reached its target is
--          evidence the stop was nearly right; many of them is evidence it is
--          too tight and is converting winners into losers.
--
-- Both are NULL when `initial_risk` is unknown (a position opened before that
-- column existed, or one with no computable stop). NULL means "not measured" and
-- must not be read as zero — a zero MFE is a trade that never went a single tick
-- in profit, which is a completely different and much rarer fact.
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mfe_r numeric;
ALTER TABLE trades ADD COLUMN IF NOT EXISTS mae_r numeric;


-- ---------------------------------------------------------------------
-- CONSTRAINT REPLACEMENT
--
-- A CHECK constraint cannot be widened with `ADD ... IF NOT EXISTS`, and
-- `CREATE TABLE IF NOT EXISTS` is a no-op on a table that already exists — so a
-- CHECK written too narrowly the first time stays too narrow forever unless it
-- is explicitly dropped and re-added. That is what happened here, and it cost
-- the operator every closing trade they ever made.
--
-- `trades_origin_tag_check` listed five tags. The code writes SEVEN. The two
-- missing ones were the two that matter most:
--
--     agent-close    written by `position_monitor._persist_closed_trade` — the
--                    ONLY writer of a row carrying a realized `pnl`
--     manual-panel   written by `api/operator_trade` for a manual paper trade
--
-- A CHECK that omits a value the code emits does not degrade gracefully. It
-- REJECTS the INSERT. So every close the agent ever made was rolled back with
--
--     new row for relation "trades" violates check constraint
--     "trades_origin_tag_check"
--
-- logged at ERROR and swallowed — deliberately, because by then the position was
-- already closed and the money had moved, and raising would have made the caller
-- retry an exit for a flat position. The position closed correctly EVERY TIME;
-- only the record of it was lost.
--
-- The visible symptom was three pages away and looked like arithmetic: `trades`
-- held nothing but opening fills, so `realised()` found no row carrying a pnl,
-- and the P&L panel, the win rate, expectancy and max drawdown were all blank on
-- an account that had traded. Three sessions were spent looking at the
-- reconstruction logic that reads this table.
--
-- Wrapped in a DO block so it is idempotent: `init_db` applies this file on EVERY
-- startup, and a bare `ADD CONSTRAINT` would fail the second time.
-- ---------------------------------------------------------------------

DO $$
BEGIN
  ALTER TABLE trades DROP CONSTRAINT IF EXISTS trades_origin_tag_check;
  ALTER TABLE trades ADD CONSTRAINT trades_origin_tag_check
    CHECK (origin_tag IN (
      'debate', 'chat-trade-action', 'agent-plan', 'agent-close',
      'user-command', 'manual-click', 'manual-panel'
    ));
END $$;


-- ---------------------------------------------------------------------
-- THE SAME TRAP AGAIN, ON `decisions.outcome` (F42)
--
-- The CHECK permitted six values. `supervisor_agent._update_decision_outcome`
-- writes `'rejected-by-risk'` when the CRO vetoes a trade, which is not among
-- them — so EVERY CRO VETO UPDATE FAILED and was swallowed, and the single
-- most interesting class of decision ("risk said no, and here is why") was
-- never recorded at all.
--
-- Identical in shape to `trades_origin_tag_check` above: a CHECK that omits a
-- value the code emits does not degrade, it REJECTS the write. And
-- `CREATE TABLE IF NOT EXISTS` cannot widen a CHECK on a live table, so the
-- CREATE block alone would have changed nothing on the operator's database.
--
-- `approved-executed` is kept even though nothing writes it yet: retention no
-- longer depends on it (it joins `trades` instead), but it remains the correct
-- vocabulary for a decision that filled.
-- ---------------------------------------------------------------------

DO $$
BEGIN
  ALTER TABLE decisions DROP CONSTRAINT IF EXISTS decisions_outcome_check;
  ALTER TABLE decisions ADD CONSTRAINT decisions_outcome_check
    CHECK (outcome IN (
      'approved-executed', 'approved-not-executed', 'rejected',
      'pending-approval', 'manually-approved', 'manually-rejected',
      'rejected-by-risk'
    ));
END $$;

-- ---------------------------------------------------------------------
-- session_history — a durable record of every autonomous session (2026-12-10).
--
-- The session itself lives in `.data/trading_sessions.json` on the backend VM,
-- which nothing outside that machine can read. The one-month review could not
-- tell when the operator's target was set, whether $10.38 had reached it, or
-- when a session was restarted — the ledger shows only trades. This mirrors the
-- session's identity, its amounts and how it ended. Written by
-- `trading_session._record_history` on start and on finish; best-effort, never
-- on the trading path. Backend-owned, like SECTION 3b.
-- ---------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS session_history (
  id               text PRIMARY KEY,
  symbol           text NOT NULL,
  watch_symbols    text,
  tab              text,
  leverage         numeric,
  capital_fraction numeric,
  start_equity     numeric,
  target_equity    numeric,
  floor_equity     numeric,
  status           text NOT NULL,
  stop_reason      text,
  started_at       timestamptz NOT NULL,
  finished_at      timestamptz,
  analyses_run     integer,
  trades_opened    integer,
  updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_session_history_started ON session_history (started_at DESC);


-- ============================================================================
-- SECTION 4 — VIEWS: Paper vs Real trade separation
--
-- The `tab` column already separates paper from real in every relevant table.
-- These views provide clean, named access without duplicating the schema:
--
--   SELECT * FROM real_trades;     -- only live-money trades
--   SELECT * FROM paper_trades;    -- only simulated trades
--
-- Views are `CREATE OR REPLACE`, so they are safe to re-run on every startup.
-- They have no storage cost — they are just named WHERE clauses.
-- ============================================================================

CREATE OR REPLACE VIEW real_trades AS
  SELECT * FROM trades WHERE tab = 'real';

CREATE OR REPLACE VIEW paper_trades AS
  SELECT * FROM trades WHERE tab = 'paper';

-- THESE TWO READ THE **BROWSER'S** BOOK, NOT THE AGENT'S (F94).
--
-- `positions` is written by `lib/portfolioStore.server.ts` — the dashboard's
-- own book. The AGENT's positions live in `agent_positions`, written by
-- `backend/services/portfolio_store.py`, and the two are deliberately separate
-- actors (see CLAUDE.md, "Two data stores, both real").
--
-- So anyone querying `paper_positions` to see what the agent holds got the
-- browser's answer, which is usually empty — and an empty result reads as
-- "the agent holds nothing" rather than "you asked the wrong table". The
-- agent views below are the ones to use for that.
CREATE OR REPLACE VIEW real_positions AS
  SELECT * FROM positions WHERE tab = 'real';

CREATE OR REPLACE VIEW paper_positions AS
  SELECT * FROM positions WHERE tab = 'paper';

-- The AGENT's own book, which is what "what is the bot holding?" means.
CREATE OR REPLACE VIEW agent_open_positions AS
  SELECT * FROM agent_positions;

-- And what it is actively watching a stop for, which is the safety-critical
-- list and is narrower than the book: a row here is a position with an
-- enforceable exit.
CREATE OR REPLACE VIEW agent_watched_positions AS
  SELECT * FROM monitored_positions WHERE status = 'open';

CREATE OR REPLACE VIEW real_decisions AS
  SELECT * FROM decisions WHERE tab = 'real';

CREATE OR REPLACE VIEW paper_decisions AS
  SELECT * FROM decisions WHERE tab = 'paper';

CREATE OR REPLACE VIEW real_pv_history AS
  SELECT * FROM pv_history WHERE tab = 'real';

CREATE OR REPLACE VIEW paper_pv_history AS
  SELECT * FROM pv_history WHERE tab = 'paper';

-- ===========================================================================
-- EXECUTION SUBMISSIONS: a real run_id column and a terminal outcome
-- ===========================================================================
-- `tar_id` was being written with the RUN id (the TAR is minted later), and
-- `outcome` was never written at all, so every submission sat at NULL and a
-- reader could not tell a fill from a refusal (2026-11-03 review).
-- `execution_service` now records the run here, the real TAR id once minted,
-- and a terminal outcome. ADD COLUMN IF NOT EXISTS keeps this idempotent under
-- `init_db`'s apply-on-every-startup.
ALTER TABLE execution_submissions ADD COLUMN IF NOT EXISTS run_id text;
ALTER TABLE execution_submissions ADD COLUMN IF NOT EXISTS detail text;
ALTER TABLE execution_submissions ADD COLUMN IF NOT EXISTS updated_at timestamptz;
CREATE INDEX IF NOT EXISTS idx_execution_submissions_tar ON execution_submissions (tar_id);

-- ===========================================================================
-- ROW LEVEL SECURITY on every table this role owns
-- ===========================================================================
-- Supabase exposes `public` through its Data API to the `anon` and
-- `authenticated` roles. No table here had RLS, so any of them was readable
-- (and writable, where grants allow) by anyone holding the project's anon key.
--
-- ENABLED WITH NO POLICIES, ON PURPOSE. Nothing in this project uses the Data
-- API: the backend (asyncpg) and the frontend (`lib/db.server.ts`, pg) both
-- connect as the TABLE OWNER, and an owner BYPASSES RLS unless it is FORCEd —
-- which this never does. So this closes the Data API path and cannot lock out
-- the application. Restricted to tables owned by `current_user` so it can never
-- touch a table whose access model it does not know. Idempotent.
DO $$
DECLARE t record;
BEGIN
  FOR t IN SELECT tablename FROM pg_tables
           WHERE schemaname = 'public' AND tableowner = current_user
  LOOP
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t.tablename);
  END LOOP;
END $$;

-- Views run with their OWNER's rights by default, so a view over an RLS table
-- would hand the Data API exactly what RLS now refuses. `security_invoker`
-- (Postgres 15+, which Supabase runs) makes a view check the CALLER's access.
-- Wrapped so an older server skips it rather than failing the startup apply.
DO $$
DECLARE v record;
BEGIN
  FOR v IN SELECT viewname FROM pg_views
           WHERE schemaname = 'public' AND viewowner = current_user
  LOOP
    BEGIN
      EXECUTE format('ALTER VIEW public.%I SET (security_invoker = true)', v.viewname);
    EXCEPTION WHEN OTHERS THEN
      RAISE NOTICE 'security_invoker not set on %: %', v.viewname, SQLERRM;
    END;
  END LOOP;
END $$;
