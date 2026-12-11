"""The 2026-12-10 one-month review (`docs/new.md`): what was changed, pinned.

1. Scalping is switched off by default (lost in both windows of the replay).
2. A LONG is refused while the DAILY trend is down (the 8 losing longs).
3. The take-profit rests as a reduce-only LIMIT at the target, and a touched
   target gives it a moment to fill before a market close.
4. A close the exchange made by itself is noticed within a minute, booked at the
   exchange's own fill, labelled by the order that filled, and carries its id.
5. LET_WINNERS_RUN (off by default): no 2R ceiling, break-even then a trail,
   and the strategy clock gives way once +1R is reached.
6. Refusal history is kept ~10 days; the event path's constant refusal is
   recorded once per symbol per day.
7. Every session is mirrored into `session_history`.
"""
from __future__ import annotations

import asyncio
import datetime
import inspect
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from backend.core.message_bus import MessageBus
from backend.models.events import OrderFilledEvent, TarApprovedEvent

ROOT = Path(__file__).resolve().parents[1]


def _daily(closes):
    return [{"open": c, "high": c, "low": c, "close": c, "volume": 1.0} for c in closes]


# ---------------------------------------------------------------------------
# 1. Scalping off by default
# ---------------------------------------------------------------------------

def test_scalping_is_disabled_when_the_variable_is_unset(monkeypatch):
    from backend.graphs.nodes.opportunity import DISABLED_STRATEGIES_VAR, disabled_entry_strategies

    monkeypatch.delenv(DISABLED_STRATEGIES_VAR, raising=False)
    assert "scalping" in disabled_entry_strategies()
    monkeypatch.setenv(DISABLED_STRATEGIES_VAR, "")          # explicit: nothing off
    assert disabled_entry_strategies() == frozenset()


# ---------------------------------------------------------------------------
# 2. The daily trend rule for longs
# ---------------------------------------------------------------------------

def test_daily_trend_reads_down_up_mixed_and_unknown():
    from backend.algorithms.market_context import (DAILY_DOWN, DAILY_MIXED, DAILY_UNKNOWN,
                                                   DAILY_UP, daily_trend)

    falling = _daily([200 - i for i in range(80)])           # 200 -> 121
    rising = _daily([100 + i for i in range(80)])
    assert daily_trend(falling, 115.0).state == DAILY_DOWN
    assert daily_trend(rising, 185.0).state == DAILY_UP
    # A bounce above the 20-day average in a falling market is NOT "up".
    assert daily_trend(falling, 140.0).state == DAILY_MIXED
    # Too few completed days, or no price: unknown, never a guess.
    assert daily_trend(falling[:30], 115.0).state == DAILY_UNKNOWN
    assert daily_trend(falling, None).state == DAILY_UNKNOWN
    assert daily_trend(None, 115.0).state == DAILY_UNKNOWN


def test_only_a_LONG_in_a_daily_downtrend_is_refused():
    from backend.algorithms.market_context import daily_long_refusal, daily_trend

    down = daily_trend(_daily([200 - i for i in range(80)]), 115.0)
    unknown = daily_trend(_daily([200 - i for i in range(10)]), 115.0)
    assert "daily trend is down" in (daily_long_refusal("LONG", down) or "")
    assert daily_long_refusal("SHORT", down) is None          # the mirror is NOT built
    assert daily_long_refusal("LONG", unknown) is None        # unmeasured never blocks


def test_the_daily_gate_defaults_on_and_is_read_at_call_time(monkeypatch):
    from backend.algorithms.market_context import DAILY_GATE_VAR, daily_gate_enabled

    monkeypatch.delenv(DAILY_GATE_VAR, raising=False)
    assert daily_gate_enabled() is True
    monkeypatch.setenv(DAILY_GATE_VAR, "false")
    assert daily_gate_enabled() is False


def test_the_entry_snapshot_records_the_daily_trend_before_the_strategy():
    from backend.algorithms.market_context import daily_trend
    from backend.graphs.nodes.risk_gateway import build_entry_context

    trend = daily_trend(_daily([200 - i for i in range(80)]), 115.0)
    text = build_entry_context(symbol="ETH/USDT", technical=None, regime_state=None,
                               volatility=None, strategy="Breakout", daily_trend=trend)
    assert "daily_trend=down" in text
    assert text.index("daily_trend=") < text.index("strategy=Breakout")


def test_the_gateway_applies_the_daily_rule_after_the_exit_branch():
    """Driving `gate()` needs the live book and ledger, which is why the
    formatter is tested as a pure function; the WIRING is asserted here."""
    from tests.sourceutil import code_only

    from backend.graphs.nodes import risk_gateway

    raw = inspect.getsource(risk_gateway.gate)
    src = code_only(raw).replace(" ", "")
    assert "daily_long_refusal(decision.direction,daily)" in src
    assert "daily_gate_enabled()" in src
    assert 'snapshot.candles.get("1d")' in raw
    assert src.index("ema_alignment(") < src.index("daily_long_refusal(")
    assert "daily_trend=daily" in src


def test_the_daily_chart_is_fetched_without_changing_the_htf_consensus():
    from backend.graphs.nodes.market import DAILY_TIMEFRAME, TIMEFRAMES

    assert DAILY_TIMEFRAME == "1d" and DAILY_TIMEFRAME not in TIMEFRAMES


def test_a_daily_refusal_has_its_own_abstention_bucket():
    from backend.algorithms.market_context import daily_long_refusal, daily_trend
    from backend.services.abstention import classify

    text = daily_long_refusal("LONG", daily_trend(_daily([200 - i for i in range(80)]), 115.0))
    assert classify(text) == "daily-trend"


# ---------------------------------------------------------------------------
# 3. The limit take-profit
# ---------------------------------------------------------------------------

def test_take_profit_order_type_defaults_to_limit(monkeypatch):
    from backend.services.exit_orders import (DEFAULT_TP_LIMIT_GRACE_S, take_profit_order_type,
                                              tp_limit_grace_s)

    monkeypatch.delenv("TAKE_PROFIT_ORDER_TYPE", raising=False)
    assert take_profit_order_type() == "limit"
    monkeypatch.setenv("TAKE_PROFIT_ORDER_TYPE", "market")
    assert take_profit_order_type() == "market"
    monkeypatch.setenv("TAKE_PROFIT_ORDER_TYPE", "nonsense")
    assert take_profit_order_type() == "limit"
    monkeypatch.delenv("TAKE_PROFIT_LIMIT_GRACE_S", raising=False)
    assert tp_limit_grace_s() == DEFAULT_TP_LIMIT_GRACE_S
    monkeypatch.setenv("TAKE_PROFIT_LIMIT_GRACE_S", "9999")
    assert tp_limit_grace_s() == 300.0


@pytest.mark.asyncio
async def test_the_demo_take_profit_is_a_reduce_only_GTC_limit(monkeypatch):
    from backend.services import binance_testnet as bt

    monkeypatch.delenv("TAKE_PROFIT_ORDER_TYPE", raising=False)
    rules = {"step": .1, "minQty": .1, "quantityPrecision": 1, "tick": .0001, "pricePrecision": 4}
    monkeypatch.setattr(bt, "_instrument_rules", AsyncMock(return_value=rules))
    signed = AsyncMock(return_value=(True, {"orderId": 777}))
    monkeypatch.setattr(bt, "_signed", signed)

    result = await bt.place_take_profit(symbol="XRP/USDT", side="buy", qty=.3,
                                        take_profit_price=0.82994, client_order_id="tp-1")
    assert result.ok and result.order_id == "777"            # plain id, not "algo:"
    args = signed.await_args.args
    assert args[1:3] == ("POST", "/fapi/v1/order")
    sent = args[3]
    assert sent["type"] == "LIMIT" and sent["timeInForce"] == "GTC"
    assert sent["reduceOnly"] == "true" and sent["price"] == "0.8299"


@pytest.mark.asyncio
async def test_the_old_trigger_take_profit_is_still_available(monkeypatch):
    from backend.services import binance_testnet as bt

    monkeypatch.setenv("TAKE_PROFIT_ORDER_TYPE", "market")
    rules = {"step": .1, "minQty": .1, "quantityPrecision": 1, "tick": .0001, "pricePrecision": 4}
    monkeypatch.setattr(bt, "_instrument_rules", AsyncMock(return_value=rules))
    signed = AsyncMock(return_value=(True, {"algoId": 5}))
    monkeypatch.setattr(bt, "_signed", signed)
    result = await bt.place_take_profit(symbol="XRP/USDT", side="buy", qty=.3,
                                        take_profit_price=0.83)
    assert result.order_id == "algo:5"
    assert signed.await_args.args[3]["type"] == "TAKE_PROFIT_MARKET"


@pytest.mark.asyncio
async def test_the_exit_fill_reports_the_exchange_order_id(monkeypatch):
    from backend.services import binance_testnet as bt

    rows = [
        {"orderId": 11, "qty": "1", "price": "0.8700", "realizedPnl": "0.01", "time": 1000},
        {"orderId": 12, "qty": "1", "price": "0.8702", "realizedPnl": "0.02", "time": 2000},
    ]
    monkeypatch.setattr(bt, "_signed", AsyncMock(return_value=(True, rows)))
    fill = await bt.recent_exit_fill("XRP/USDT", since_ms=0)
    assert fill["order_id"] == "12"


def test_a_close_fill_defaults_to_not_closed_by_the_venue():
    from backend.agents.execution_agent import CloseFill

    plain = CloseFill(1.5, order_id="x")
    venue = CloseFill(1.5, order_id="x", closed_by_venue=True, fill_time_ms=5)
    assert plain.closed_by_venue is False and float(plain) == 1.5
    assert venue.closed_by_venue is True and venue.fill_time_ms == 5


# ---------------------------------------------------------------------------
# Monitor fixtures (the same shape as tests/test_max_holding_time.py)
# ---------------------------------------------------------------------------

@pytest.fixture
def bus(monkeypatch):
    private = MessageBus()
    import backend.core.message_bus as mb

    monkeypatch.setattr(mb, "get_message_bus", lambda: private)
    for module in ("backend.core.agent_base", "backend.agents.position_monitor"):
        mod = __import__(module, fromlist=["get_message_bus"])
        if hasattr(mod, "get_message_bus"):
            monkeypatch.setattr(mod, "get_message_bus", lambda: private)
    return private


class FakeExecution:
    def __init__(self, result=None):
        self.closes = []
        self.result = result

    async def close_position(self, **kw):
        self.closes.append(kw)
        return self.result if self.result is not None else kw.get("observed_price", 100.0)


@pytest.fixture
def monitor(bus, monkeypatch):
    monkeypatch.setenv("PROFIT_TARGET_PCT", "0")
    monkeypatch.setenv("PARTIAL_TP_FRACTION", "0")
    monkeypatch.setenv("TRAILING_STOP_R", "0")
    from backend.agents.position_monitor import PositionMonitorAgent

    agent = PositionMonitorAgent()
    agent.rebind_bus(bus)
    agent.attach_execution(FakeExecution())
    return agent


def _open(monitor, *, strategy="Breakout", entry=100.0, stop=97.5, target=105.0,
          side="buy", exchange="simulated_exchange"):
    tar_id = uuid.uuid4()
    asyncio.run(monitor.handle_event(TarApprovedEvent(
        tar_id=tar_id, symbol="SOL/USDT", direction="LONG" if side == "buy" else "SHORT",
        approved_size=1.0, approved_leverage=3, cro_rationale="ok",
        stop_loss=stop, take_profit=target, tab="paper", strategy=strategy,
    )))
    asyncio.run(monitor.handle_event(OrderFilledEvent(
        tar_id=tar_id, exchange=exchange, order_id=str(uuid.uuid4()), symbol="SOL/USDT",
        side=side, tab="paper", fill_price=entry, fill_quantity=1.0,
        slippage_bps=0.0, fee=0.0,
    )))
    return monitor._open[str(tar_id)]


def _tick(monitor, price):
    asyncio.run(monitor._check_price("SOL/USDT", price))


# ---------------------------------------------------------------------------
# 3b. A touched target waits for the resting limit
# ---------------------------------------------------------------------------

def test_a_touched_target_gives_the_resting_limit_time_to_fill(monitor, monkeypatch):
    monkeypatch.setenv("TAKE_PROFIT_LIMIT_GRACE_S", "60")
    pos = _open(monitor)
    pos.tp_order_id, pos.tp_is_limit = "777", True
    _tick(monitor, 105.5)
    assert monitor._execution.closes == []                    # waiting for the limit
    assert pos.target_touched_at is not None

    monkeypatch.setenv("TAKE_PROFIT_LIMIT_GRACE_S", "0")      # grace over -> market close
    monkeypatch.setattr(monitor, "_cancel_resting_tp", AsyncMock())
    _tick(monitor, 105.5)
    assert monitor._execution.closes and monitor._execution.closes[0]["reason"] == "take-profit"


def test_a_stop_is_never_delayed_by_the_limit_grace(monitor, monkeypatch):
    monkeypatch.setenv("TAKE_PROFIT_LIMIT_GRACE_S", "60")
    pos = _open(monitor)
    pos.tp_order_id, pos.tp_is_limit = "777", True
    monkeypatch.setattr(monitor, "_cancel_resting_tp", AsyncMock())
    _tick(monitor, 97.0)
    assert monitor._execution.closes[0]["reason"] == "stop-loss"


# ---------------------------------------------------------------------------
# 4. Exchange-side closes
# ---------------------------------------------------------------------------

def test_only_an_entry_filled_on_the_demo_exchange_is_checked_for_a_venue_close(monitor):
    simulated = _open(monitor)
    assert monitor._demo_venue_holds(simulated) is False      # nothing at the exchange
    mirrored = _open(monitor, exchange="binance_testnet")
    assert monitor._demo_venue_holds(mirrored) is True


def test_the_venue_label_names_the_order_that_filled(monitor):
    pos = _open(monitor)
    assert monitor._venue_exit_label(pos, 99.0) == "venue-closed"   # nothing was resting
    pos.stop_order_id, pos.tp_order_id = "algo:1", "777"
    assert monitor._venue_exit_label(pos, 104.9) == "take-profit"
    assert monitor._venue_exit_label(pos, 97.6) == "stop-loss"
    pos.stop_loss, pos.stop_moved = 100.0, True                  # break-even move
    assert monitor._venue_exit_label(pos, 99.98) == "breakeven-stop"


def test_a_venue_close_is_booked_under_the_order_that_filled(monitor, monkeypatch):
    """Trade 24 of the reviewed month: the break-even stop filled at the exchange,
    this process noticed on its target, and the row said "take-profit"."""
    from backend.agents.execution_agent import CloseFill

    pos = _open(monitor)
    pos.stop_order_id, pos.tp_order_id = "algo:1", "777"
    pos.stop_loss, pos.stop_moved = 100.0, True
    # exchange left None: "binance_testnet" would start the demo-accounting read.
    monitor._execution.result = CloseFill(99.99, order_id="555", filled_qty=1.0,
                                          closed_by_venue=True)
    captured = {}

    async def _persist(p, fill, realized, reason, **kw):
        captured.update(reason=reason, note=p.exit_evidence, order=getattr(fill, "order_id", None))

    monkeypatch.setattr(monitor, "_persist_closed_trade", _persist)
    monkeypatch.setattr(monitor, "_cancel_resting_stop", AsyncMock())
    monkeypatch.setattr(monitor, "_cancel_resting_tp", AsyncMock())
    asyncio.run(monitor._close(pos, 105.0, "take-profit"))
    assert captured["reason"] == "breakeven-stop"
    assert "closed AT THE EXCHANGE" in captured["note"] and "'take-profit'" in captured["note"]
    assert captured["order"] == "555"


def test_the_venue_check_closes_only_on_a_definite_flat(monitor, monkeypatch):
    from backend.services import paper_testnet

    pos = _open(monitor, exchange="binance_testnet")
    pos.stop_order_id = "algo:1"
    closed = []

    async def _close(p, price, reason):
        closed.append(reason)

    monkeypatch.setattr(monitor, "_close", _close)
    import backend.agents.position_monitor as pm

    monkeypatch.setattr(pm, "VENUE_CONFIRM_DELAY_S", 0.0)
    # (first read, second read) -> closes?
    for answers, expected in (((None,), []), ((False,), []), ((True, False), []),
                              ((True, None), []), ((True, True), ["venue-closed"])):
        monkeypatch.setattr(paper_testnet, "venue_flat", AsyncMock(side_effect=list(answers)))
        closed.clear()
        asyncio.run(monitor._check_venue_closed(pos.tar_id, 100.0))
        assert closed == expected, answers
        assert pos.tar_id not in monitor._venue_checking


def test_the_first_venue_check_waits_one_interval_after_the_fill(monitor):
    """A read in the same second as the entry is the one most likely to lag it."""
    import time as _time

    pos = _open(monitor, exchange="binance_testnet")
    assert pos.venue_checked_at is not None
    assert _time.monotonic() - pos.venue_checked_at < 5


def test_real_money_keeps_the_trigger_take_profit_by_default(monkeypatch):
    """The live close path cannot settle a venue-made close, so a resting limit
    that routinely fills first would freeze a real position (F1)."""
    from backend.services.exit_orders import take_profit_order_type

    monkeypatch.delenv("TAKE_PROFIT_ORDER_TYPE_REAL", raising=False)
    monkeypatch.delenv("TAKE_PROFIT_ORDER_TYPE", raising=False)
    assert take_profit_order_type(real=True) == "market"
    assert take_profit_order_type(real=False) == "limit"
    monkeypatch.setenv("TAKE_PROFIT_ORDER_TYPE_REAL", "limit")
    assert take_profit_order_type(real=True) == "limit"


# ---------------------------------------------------------------------------
# 5. Let winners run
# ---------------------------------------------------------------------------

def test_by_default_the_2R_target_still_closes(monitor):
    _open(monitor)
    _tick(monitor, 105.5)
    assert monitor._execution.closes[0]["reason"] == "take-profit"


def test_let_winners_run_ignores_the_target_and_trails_from_break_even(monitor, monkeypatch):
    monkeypatch.setenv("LET_WINNERS_RUN", "true")
    pos = _open(monitor)                                         # 1R = 2.5
    _tick(monitor, 103.0)                                        # +1.2R
    assert pos.stop_loss == pytest.approx(100.0)                 # break-even floor
    _tick(monitor, 110.0)                                        # +4R, past the target
    assert monitor._execution.closes == []
    assert pos.stop_loss == pytest.approx(110.0 - 1.2 * 2.5)     # 1.2R behind the peak
    _tick(monitor, 106.9)                                        # through the trail
    assert monitor._execution.closes[0]["reason"] in ("trailing-stop", "breakeven-stop", "stop-loss")


def test_a_running_winner_is_not_cut_by_the_strategy_clock(monitor, monkeypatch):
    pos = _open(monitor, strategy="MeanReversion")              # 480-minute bound
    pos.opened_at = datetime.datetime.utcnow() - datetime.timedelta(minutes=600)
    pos.peak_price = 103.0                                       # reached +1.2R
    monkeypatch.setenv("LET_WINNERS_RUN", "true")
    _tick(monitor, 101.0)
    assert monitor._execution.closes == []
    monkeypatch.setenv("LET_WINNERS_RUN", "false")
    _tick(monitor, 101.0)
    assert monitor._execution.closes[0]["reason"] == "max-holding-time"


def test_let_winners_run_places_no_resting_take_profit(monitor, monkeypatch):
    import backend.agents.position_monitor as pm

    pos = _open(monitor)
    monkeypatch.setenv("LET_WINNERS_RUN", "true")
    monkeypatch.setattr(pm, "_venue_backed", lambda pos: True)
    called = []

    def _venue(pos):
        called.append(pos)
        raise AssertionError("no venue call expected")

    monkeypatch.setattr(pm, "_venue_for", _venue)
    asyncio.run(monitor._place_resting_tp(pos))
    assert called == [] and pos.tp_order_id is None


def test_the_trailing_stop_comment_no_longer_claims_to_remove_the_target():
    src = (ROOT / "backend" / "agents" / "position_monitor.py").read_text()
    assert "so the target is no longer a\n# ceiling — the position can run while giving back" not in src
    assert "CORRECTED 2026-12-10" in src


# ---------------------------------------------------------------------------
# 6. Refusal history
# ---------------------------------------------------------------------------

def test_decision_retention_keeps_about_ten_days(monkeypatch):
    from backend.services.retention import MIN_KEEP, min_keep

    monkeypatch.delenv("DECISIONS_MIN_KEEP", raising=False)
    assert min_keep() == MIN_KEEP == 15_000
    monkeypatch.setenv("DECISIONS_MIN_KEEP", "50")
    assert min_keep() == 2_000                                    # floor
    monkeypatch.setenv("DECISIONS_MIN_KEEP", "30000")
    assert min_keep() == 30_000


def test_the_event_path_refusal_is_recorded_once_per_symbol_per_day():
    from backend.agents import supervisor_agent

    assert supervisor_agent._SCOPE_REFUSAL_INTERVAL_S == 86400.0


# ---------------------------------------------------------------------------
# 7. Session history
# ---------------------------------------------------------------------------

def test_sessions_are_mirrored_into_session_history():
    from tests.sourceutil import code_only

    from backend.services import trading_session

    schema = (ROOT / "db" / "schema.sql").read_text()
    assert "CREATE TABLE IF NOT EXISTS session_history" in schema
    for fn in (trading_session._finish, trading_session.start_session):
        assert "_record_history(session)" in code_only(inspect.getsource(fn)).replace(" ", "")


def test_recording_history_without_a_loop_or_pool_is_harmless():
    from backend.services import trading_session

    class _S:
        id, symbol, watch_symbols = "x", "SOL/USDT", []
        leverage, capital_fraction = 10, 1.0
        start_equity, target_equity, floor_equity = 5.0, 10.0, 2.5
        status, stop_reason, started_at, finished_at = "running", None, 0.0, None
        analyses_run, trades_opened = 0, 0

        def scan_list(self):
            return [self.symbol]

    trading_session._record_history(_S())                        # no running loop

    async def _inside_a_loop():
        trading_session._record_history(_S())                    # no pool -> no-op
        await asyncio.sleep(0)

    asyncio.run(_inside_a_loop())


# ---------------------------------------------------------------------------
# The daily chart's fallback (found by running the real fetch, 2026-12-11)
# ---------------------------------------------------------------------------

def _bars(n, tf_ms, start=1_700_000_000_000, price=100.0):
    return [{"openTime": start + i * tf_ms, "open": price, "high": price + 1, "low": price - 1,
             "close": price, "volume": 1.0, "closeTime": start + (i + 1) * tf_ms - 1}
            for i in range(n)]


def _patch_market(monkeypatch, daily_n, public_n, primary=True):
    from backend.graphs.nodes import market

    async def fetch(symbol, tf, limit=100):
        if tf == "1d":
            return _bars(daily_n, 86_400_000)
        return _bars(120, 900_000) if primary else []

    async def public(symbol):
        return _bars(public_n, 86_400_000)

    async def feeds(symbol):
        return [], [], [], [], {}

    monkeypatch.setattr(market, "fetch_klines", fetch)
    monkeypatch.setattr(market, "_public_daily_candles", AsyncMock(side_effect=public))
    monkeypatch.setattr(market, "_fetch_specialist_feeds", feeds)
    monkeypatch.setattr(market, "get_price", lambda s: 100.0)
    return market


def test_a_short_daily_history_is_replaced_from_the_public_endpoint(monkeypatch):
    """ccxt's sandbox serves ~10 daily candles; EMA50 needs 51. Without this the
    daily rule read "unknown" on every run and never refused anything."""
    market = _patch_market(monkeypatch, daily_n=10, public_n=120)
    out = asyncio.run(market.validate_market_data({"symbol": "XRP/USDT", "started_at": 2e9}))
    assert len(out["market_data"].candles["1d"]) == 120
    market._public_daily_candles.assert_awaited_once()


def test_a_full_daily_history_never_calls_the_fallback(monkeypatch):
    market = _patch_market(monkeypatch, daily_n=120, public_n=120)
    asyncio.run(market.validate_market_data({"symbol": "XRP/USDT", "started_at": 2e9}))
    market._public_daily_candles.assert_not_awaited()


def test_a_failed_fallback_keeps_the_short_series_and_says_so(monkeypatch):
    market = _patch_market(monkeypatch, daily_n=10, public_n=0)
    out = asyncio.run(market.validate_market_data({"symbol": "XRP/USDT", "started_at": 2e9}))
    assert len(out["market_data"].candles["1d"]) == 10
    assert any("daily trend will read unknown" in u for u in out.get("unavailable", []))


def test_no_fallback_on_a_run_whose_primary_candles_failed(monkeypatch):
    """That run must stay "no market data", not become a snapshot of daily bars."""
    market = _patch_market(monkeypatch, daily_n=0, public_n=120, primary=False)
    out = asyncio.run(market.validate_market_data({"symbol": "XRP/USDT", "started_at": 2e9}))
    market._public_daily_candles.assert_not_awaited()
    assert out.get("market_data") is None or "15m" not in out["market_data"].candles


# ---------------------------------------------------------------------------
# The REAL gate, driven into the daily refusal (not only its source)
# ---------------------------------------------------------------------------

def _gate_state(direction, daily_closes, monkeypatch):
    monkeypatch.setenv("SESSION_ONLY_TRADING", "false")
    monkeypatch.setenv("MAX_CONCURRENT_POSITIONS", "99")
    monkeypatch.setenv("UNTRADEABLE_SYMBOLS", "")
    # Isolate the rule under test: the 1h/4h and EMA gates read the same
    # synthetic intraday bars and would otherwise refuse first.
    monkeypatch.setenv("REQUIRE_HTF_ALIGNMENT", "false")
    monkeypatch.setattr("backend.graphs.nodes.risk_gateway.REQUIRE_HTF_ALIGNMENT", False,
                        raising=False)
    monkeypatch.setenv("REQUIRE_EMA_TREND_ALIGNMENT", "false")
    monkeypatch.setattr("backend.services.ai_memory.get_memory_stats",
                        lambda: {"trade_ledger": []})
    from backend.graphs.state import (MarketSnapshot, PortfolioStateSnapshot,
                                      TechnicalAnalysis, TradeDecision, TradeThesis, new_state)
    from backend.graphs.triggers import TriggerReason

    flat = [{"open": 100.0, "high": 100.5, "low": 99.5, "close": 100.0, "volume": 1.0}
            for _ in range(60)]
    long_ = direction == "LONG"
    st = new_state(run_id="x", symbol="SOL/USDT",
                   trigger=TriggerReason(kind="manual", symbol="SOL/USDT", detail="t"),
                   started_at=0.0)
    st.update(
        decision=TradeDecision(action="TRADE", direction=direction, probability=None),
        trade_thesis=TradeThesis(direction=direction, strategy="Breakout", entry_price=100.0,
                                 stop_loss=97.5 if long_ else 102.5,
                                 take_profit=105.0 if long_ else 95.0),
        technical_analysis=TechnicalAnalysis(atr=1.0),
        market_data=MarketSnapshot(symbol="SOL/USDT", price=100.0,
                                   candles={"15m": flat, "1h": flat, "4h": flat,
                                            "1d": _daily(daily_closes)}),
        portfolio_state=PortfolioStateSnapshot(tab="paper", equity=10_000.0,
                                               cash=10_000.0, open_positions=[]),
    )
    return st


def test_the_gate_refuses_a_LONG_in_a_daily_downtrend(monkeypatch):
    from backend.graphs.nodes.risk_gateway import gate

    out = gate(_gate_state("LONG", [200 - i for i in range(80)], monkeypatch))
    ra = out["risk_assessment"]
    assert ra.approved is False
    assert "DailyTrendForLongs" in ra.checks
    assert "daily trend is down" in ra.rejection_reasons[0]


def test_the_gate_does_not_refuse_a_SHORT_in_a_daily_downtrend(monkeypatch):
    from backend.graphs.nodes.risk_gateway import gate

    out = gate(_gate_state("SHORT", [200 - i for i in range(80)], monkeypatch))
    assert "DailyTrendForLongs" not in out["risk_assessment"].checks


def test_the_daily_gate_switch_turns_the_refusal_off(monkeypatch):
    from backend.graphs.nodes.risk_gateway import gate

    st = _gate_state("LONG", [200 - i for i in range(80)], monkeypatch)
    monkeypatch.setenv("REQUIRE_DAILY_TREND_FOR_LONGS", "false")
    assert "DailyTrendForLongs" not in gate(st)["risk_assessment"].checks
