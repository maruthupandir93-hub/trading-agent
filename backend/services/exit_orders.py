"""How a resting take-profit is placed at the exchange: a LIMIT at the target.

WHY (2026-12-10 one-month review, `docs/new.md` section 4.5)
============================================================
The take-profit used to be a TAKE_PROFIT_MARKET order: when the MARK price
touched the target, the exchange sent a MARKET order into whatever book was
there. On the Binance demo book — thin and partly synthetic — four of the five
take-profits of the month filled well short of their target:

    LINK  target 9.0056  booked 9.104  (the real market traded 9.004)  -1.06R
    LINK  target 9.2457  booked 9.311                                  -0.50R
    SOL   target 69.79   booked 70.16                                  -0.34R
    AVAX  target 6.154   booked 6.189                                  -0.23R

A reduce-only LIMIT resting at the target cannot fill worse than the target, and
it pays the maker fee instead of the taker fee. It stays reduce-only, so — like
the TP-market it replaces — it can only ever CLOSE a position, never open or
reverse one, which is what makes it safe to rest beside the stop.

WHAT IT GIVES UP, stated: a limit can be touched without filling (queue
priority). The monitor covers that: when its own price reaches the target while
a LIMIT take-profit rests, it gives the order `tp_limit_grace_s()` to fill and
then closes at market as before (`PositionMonitorAgent._check_price`). The STOP
stays a stop-MARKET everywhere — a stop must always fill.

`TAKE_PROFIT_ORDER_TYPE=market` restores the old trigger order. Read at call
time, like every exit setting.

DEMO / TESTNET ONLY BY DEFAULT — REAL MONEY KEEPS ITS TRIGGER ORDER.
`TAKE_PROFIT_ORDER_TYPE_REAL` (default "market") governs a MAINNET venue. Two
reasons, the second decisive:

  * The problem is the demo book. On a real book a trigger-market TP fills near
    its trigger, which is what the order was designed for.
  * The REAL close path (`ExecutionAgent.close_position`, live branch) has no
    "the exchange is already flat" handling — only the paper mirror has it. A
    resting limit is EXPECTED to fill before this process closes, so after the
    grace period the monitor's reduce-only market close would meet a flat
    account, be refused, return None and retry forever: the F1 freeze, on real
    money. Until that path can settle a venue-made close, real money must not
    be put on a design that makes one routine.
"""
from __future__ import annotations

import os

TP_ORDER_TYPE_VAR = "TAKE_PROFIT_ORDER_TYPE"
TP_ORDER_TYPE_REAL_VAR = "TAKE_PROFIT_ORDER_TYPE_REAL"
TP_LIMIT_GRACE_VAR = "TAKE_PROFIT_LIMIT_GRACE_S"
DEFAULT_TP_LIMIT_GRACE_S = 20.0


def take_profit_order_type(*, real: bool = False) -> str:
    """"limit" or "market" for a take-profit resting at a venue.

    Demo/testnet (`real=False`): "limit" unless TAKE_PROFIT_ORDER_TYPE=market.
    Mainnet (`real=True`): "market" unless TAKE_PROFIT_ORDER_TYPE_REAL=limit —
    see the module note for why real money keeps the trigger order.
    """
    if real:
        raw = (os.getenv(TP_ORDER_TYPE_REAL_VAR) or "").strip().lower()
        return "limit" if raw == "limit" else "market"
    raw = (os.getenv(TP_ORDER_TYPE_VAR) or "").strip().lower()
    return "market" if raw == "market" else "limit"


def tp_limit_grace_s() -> float:
    """Seconds a touched LIMIT take-profit is given to fill before a market close."""
    raw = (os.getenv(TP_LIMIT_GRACE_VAR) or "").strip()
    try:
        value = float(raw) if raw else DEFAULT_TP_LIMIT_GRACE_S
    except ValueError:
        value = DEFAULT_TP_LIMIT_GRACE_S
    return max(0.0, min(value, 300.0))
