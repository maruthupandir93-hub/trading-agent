"""The profit lock (operator request, 2026-12-11): pinned end to end.

"Entry 70, target 72, I saw 71.4; hours later it closed at 70 or below." With the
lock on, the stop follows the trade up once it is START% of the way to target and
keeps KEEP% of the best profit. Off by default; switched on in Settings.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from backend.core.message_bus import MessageBus
from backend.models.events import OrderFilledEvent, TarApprovedEvent


# ---------------------------------------------------------------------------
# The pure rule
# ---------------------------------------------------------------------------

def test_the_operators_example():
    """Entry 70, target 72, best 71.40, 35% / 80%: 80% of 1.40 = 1.12, rounded
    DOWN to the 0.10 step (5% of the 2.00 target distance) = 70 + 1.10."""
    from backend.algorithms.profit_lock import locked_stop

    assert locked_stop("buy", 70.0, 72.0, 71.4, 35, 80) == pytest.approx(71.10)


def test_nothing_below_the_start_or_without_a_target():
    from backend.algorithms.profit_lock import locked_stop

    assert locked_stop("buy", 70.0, 72.0, 70.69, 35, 80) is None    # 34.5% of the way
    assert locked_stop("buy", 70.0, None, 71.4, 35, 80) is None
    assert locked_stop("buy", 70.0, 68.0, 71.4, 35, 80) is None     # target on the wrong side
    assert locked_stop("buy", None, 72.0, 71.4, 35, 80) is None


def test_a_short_is_the_mirror():
    from backend.algorithms.profit_lock import locked_stop

    assert locked_stop("sell", 70.0, 68.0, 68.6, 35, 80) == pytest.approx(68.90)
    assert locked_stop("sell", 70.0, 68.0, 69.4, 35, 80) is None    # only 30% of the way


def test_the_lock_never_claims_more_than_the_rule_allows():
    """Rounded DOWN to the step, so the level is never beyond KEEP% of the best."""
    from backend.algorithms.profit_lock import locked_stop

    for best in (70.71, 71.0, 71.37, 71.99):
        level = locked_stop("buy", 70.0, 72.0, best, 35, 80)
        assert level is not None and level - 70.0 <= 0.8 * (best - 70.0) + 1e-9


def test_settings_default_off_and_are_clamped(monkeypatch):
    from backend.algorithms.profit_lock import settings

    for v in ("PROFIT_LOCK_ENABLED", "PROFIT_LOCK_START_PCT", "PROFIT_LOCK_KEEP_PCT"):
        monkeypatch.delenv(v, raising=False)
    cfg = settings()
    assert cfg.enabled is False and cfg.start_pct == 35 and cfg.keep_pct == 80
    monkeypatch.setenv("PROFIT_LOCK_ENABLED", "on")
    monkeypatch.setenv("PROFIT_LOCK_START_PCT", "500")
    monkeypatch.setenv("PROFIT_LOCK_KEEP_PCT", "nonsense")
    cfg = settings()
    assert cfg.enabled is True and cfg.start_pct == 95 and cfg.keep_pct == 80


# ---------------------------------------------------------------------------
# The live monitor, driven through its real tick path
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
    def __init__(self):
        self.closes = []

    async def close_position(self, **kw):
        self.closes.append(kw)
        return kw.get("observed_price", 100.0)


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


def _open(monitor, *, side="buy", entry=70.0, stop=69.0, target=72.0):
    tar_id = uuid.uuid4()
    asyncio.run(monitor.handle_event(TarApprovedEvent(
        tar_id=tar_id, symbol="SOL/USDT", direction="LONG" if side == "buy" else "SHORT",
        approved_size=1.0, approved_leverage=10, cro_rationale="ok",
        stop_loss=stop, take_profit=target, tab="paper", strategy="Breakout",
    )))
    asyncio.run(monitor.handle_event(OrderFilledEvent(
        tar_id=tar_id, exchange="simulated_exchange", order_id=str(uuid.uuid4()),
        symbol="SOL/USDT", side=side, tab="paper", fill_price=entry, fill_quantity=1.0,
        slippage_bps=0.0, fee=0.0,
    )))
    return monitor._open[str(tar_id)]


def _tick(monitor, price):
    asyncio.run(monitor._check_price("SOL/USDT", price))


def _lock_on(monkeypatch, start="35", keep="80"):
    monkeypatch.setenv("PROFIT_LOCK_ENABLED", "on")
    monkeypatch.setenv("PROFIT_LOCK_START_PCT", start)
    monkeypatch.setenv("PROFIT_LOCK_KEEP_PCT", keep)


def test_the_operators_scenario_closes_in_profit_with_the_lock(monitor, monkeypatch):
    """70 -> 71.40 -> back down. Without the lock this rode back to entry."""
    _lock_on(monkeypatch)
    pos = _open(monitor)
    _tick(monitor, 71.4)
    assert pos.stop_loss == pytest.approx(71.10)
    _tick(monitor, 71.05)                         # the fall goes through the lock
    close = monitor._execution.closes[0]
    assert close["reason"] == "profit-lock"
    assert close["observed_price"] == pytest.approx(71.05)


def test_with_the_lock_off_nothing_moves_below_one_R(monitor):
    """Today's behaviour, unchanged: the switch ships off."""
    pos = _open(monitor)
    _tick(monitor, 70.7)                          # +0.7R, below the +1R break-even move
    assert pos.stop_loss == pytest.approx(69.0)
    _tick(monitor, 68.9)
    assert monitor._execution.closes[0]["reason"] == "stop-loss"


def test_the_lock_follows_new_highs_and_never_loosens(monitor, monkeypatch):
    _lock_on(monkeypatch)
    pos = _open(monitor)
    _tick(monitor, 71.4)
    assert pos.stop_loss == pytest.approx(71.10)
    _tick(monitor, 71.9)                          # higher: 80% of 1.9 = 1.52 -> 1.50
    assert pos.stop_loss == pytest.approx(71.50)
    _tick(monitor, 71.6)                          # lower again: the stop does not move back
    assert pos.stop_loss == pytest.approx(71.50)


def test_the_target_still_closes_the_trade(monitor, monkeypatch):
    _lock_on(monkeypatch)
    _open(monitor)
    _tick(monitor, 71.4)
    _tick(monitor, 72.05)
    assert monitor._execution.closes[0]["reason"] == "take-profit"


def test_a_short_locks_too(monitor, monkeypatch):
    _lock_on(monkeypatch)
    pos = _open(monitor, side="sell", entry=70.0, stop=71.0, target=68.0)
    _tick(monitor, 68.6)
    assert pos.stop_loss == pytest.approx(68.90)
    _tick(monitor, 68.95)
    assert monitor._execution.closes[0]["reason"] == "profit-lock"


def test_a_tick_through_the_original_stop_is_a_stop_loss(monitor, monkeypatch):
    """Before the lock starts, the stop is the protective stop and says so."""
    _lock_on(monkeypatch)
    _open(monitor)
    _tick(monitor, 70.5)                          # 25% of the way: no lock yet
    _tick(monitor, 68.9)
    assert monitor._execution.closes[0]["reason"] == "stop-loss"


# ---------------------------------------------------------------------------
# The backtest measures the same rule
# ---------------------------------------------------------------------------

def _bars(n, close=100.0, tr=1.0):
    return [{"open": close, "high": close + tr / 2, "low": close - tr / 2, "close": close,
             "volume": 1000.0, "signal": "HOLD"} for _ in range(n)]


def test_the_backtest_applies_the_same_lock():
    """Entry 100, ATR 1: stop 97.5, target 105 (distance 5). A bar reaching 103.5
    is 70% of the way; the lock keeps 80% of 3.5 = 2.8 -> 2.75 (0.25 steps), so a
    later fall to 102 exits at 102.75: +1.1R gross instead of back at the stop."""
    from backend.algorithms.profit_lock import locked_stop
    from backend.core.strategy_backtest import backtest_strategy

    bars = _bars(22)
    bars[15]["signal"] = "BUY"
    bars[17]["high"] = 103.5
    bars[19]["low"] = 97.0
    sig = lambda hist: hist[-1].get("signal", "HOLD") if hist else "HOLD"

    off = backtest_strategy(bars, sig, name="t", profit_lock=None)
    on = backtest_strategy(bars, sig, name="t", profit_lock=(35, 80))
    assert off.trade_log[0]["r_multiple"] == pytest.approx(-1.0)
    expected = locked_stop("buy", 100.0, 105.0, 103.5, 35, 80)
    assert expected == pytest.approx(102.75)
    assert on.trade_log[0]["r_multiple"] == pytest.approx((expected - 100.0) / 2.5)


def test_the_backtest_reads_the_live_switch_by_default(monkeypatch):
    """No argument measures what production runs: off unless switched on."""
    from backend.core.strategy_backtest import backtest_strategy

    bars = _bars(22)
    bars[15]["signal"] = "BUY"
    bars[17]["high"] = 103.5
    bars[19]["low"] = 97.0
    sig = lambda hist: hist[-1].get("signal", "HOLD") if hist else "HOLD"
    assert backtest_strategy(bars, sig, name="t").trade_log[0]["r_multiple"] == pytest.approx(-1.0)
    _lock_on(monkeypatch)
    assert backtest_strategy(bars, sig, name="t").trade_log[0]["r_multiple"] > 0


# ---------------------------------------------------------------------------
# The Settings switch
# ---------------------------------------------------------------------------

def test_the_settings_page_offers_the_switch_and_both_percentages():
    from backend.api.admin import _EXIT_RULES, _REQUEST_TO_ENV

    assert _EXIT_RULES["PROFIT_LOCK_ENABLED"]["choices"] == ["off", "on"]
    assert _EXIT_RULES["PROFIT_LOCK_ENABLED"]["default"] == "off"
    assert _EXIT_RULES["PROFIT_LOCK_START_PCT"]["default"] == "35"
    assert _EXIT_RULES["PROFIT_LOCK_KEEP_PCT"]["default"] == "80"
    assert {"profitLockEnabled", "profitLockStartPct", "profitLockKeepPct"} <= set(_REQUEST_TO_ENV)


def test_saving_the_switch_applies_now_and_persists(monkeypatch):
    from backend.api import admin
    from backend.core.config import settings as cfg

    written = {}
    monkeypatch.setattr(cfg, "_persist_env", lambda k, v: written.__setitem__(k, v))
    out = asyncio.run(admin.set_exit_rules(admin.ExitRulesRequest(
        profitLockEnabled="on", profitLockStartPct=40, profitLockKeepPct=75)))
    assert out["ok"] is True
    assert written == {"PROFIT_LOCK_ENABLED": "on", "PROFIT_LOCK_START_PCT": "40.0",
                       "PROFIT_LOCK_KEEP_PCT": "75.0"}
    from backend.algorithms.profit_lock import settings

    s = settings()
    assert s.enabled and s.start_pct == 40 and s.keep_pct == 75
    for k in written:
        monkeypatch.delenv(k, raising=False)


def test_a_percentage_outside_the_range_is_refused():
    from pydantic import ValidationError

    from backend.api.admin import ExitRulesRequest

    with pytest.raises(ValidationError):
        ExitRulesRequest(profitLockKeepPct=99)
    with pytest.raises(ValidationError):
        ExitRulesRequest(profitLockEnabled="maybe")
