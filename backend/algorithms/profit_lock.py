"""The profit lock: once a trade has gone far enough toward its target, keep most of it.

WHY (operator, 2026-12-11)
==========================
"Entry 70, target 72, I see 71.4 and leave the screen; hours later it closed at 70
or 69." Measured on the live ledger: 10 of 26 closed trades reached +0.5R or better
and still ended at zero or a loss, together -$5.80. Below +1R nothing protected the
profit, and at +1R the only move was to break-even, which closes at ~0.00 after
fees.

WHAT IT DOES
============
Once the best price has gone START% of the way from entry to target, the stop is
placed at entry + KEEP% x (best - entry), and it follows new best prices. It only
ever TIGHTENS (the caller goes through `tighten_stop`, which refuses anything
looser). The target, the original stop and every other exit are unchanged.

Your example with the suggested values (START 35%, KEEP 80%): entry 70, target 72,
at 71.4 the trade is 70% of the way there, so the stop goes to 70 + 0.8 x 1.4 =
71.12.

MEASURED BEFORE IT WAS BUILT (six months, 10 coins, every live entry gate, net of
fees; "kind" moves the lock at each 15m close, "strict" assumes every candle hits
its best first and then falls):

    rule                       account change per trade at 10x x 100%   win rate
                               kind      strict
    today (break-even at +1R)  -1.75%    -2.01%                          31-32%
    keep 80% from 35% (+0.7R)  -1.03%    -1.34%                          58%
    keep 70% from 35%          -1.25%    -1.94%                          58%
    keep 50-60%                better only in the kind replay

The cost, stated: in strong trend months fewer trades reach the full 2R (the last
month, strict: +0.085R -> +0.024R per trade). It cuts losses; it does not create
an edge.

OFF BY DEFAULT. The operator switches it on in Settings -> Exit rules and chooses
the two percentages. Read at CALL time, like every exit setting, so a change
applies from the next tick.

Pure and shared: `PositionMonitorAgent._apply_profit_lock` (live) and
`core.strategy_backtest` (measurement) both call `locked_stop`, so the backtest
measures the rule that actually runs.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional

ENABLED_VAR = "PROFIT_LOCK_ENABLED"
START_VAR = "PROFIT_LOCK_START_PCT"
KEEP_VAR = "PROFIT_LOCK_KEEP_PCT"

DEFAULT_START_PCT = 35.0     # of the way from entry to target (= +0.7R at a 2R target)
DEFAULT_KEEP_PCT = 80.0      # of the best open profit
START_RANGE = (5.0, 95.0)
KEEP_RANGE = (10.0, 95.0)

# The lock moves in steps of this share of the target distance. Each move replaces
# the resting stop at the exchange (cancel, then place); following every tick would
# send a stream of order changes for moves of a fraction of a tick.
STEP_FRACTION_OF_TARGET = 0.05


@dataclass(frozen=True)
class ProfitLockSettings:
    enabled: bool
    start_pct: float
    keep_pct: float


def _pct(var: str, default: float, lo: float, hi: float) -> float:
    raw = (os.getenv(var) or "").strip()
    try:
        value = float(raw) if raw else default
    except ValueError:
        value = default
    if not math.isfinite(value):
        value = default
    return max(lo, min(hi, value))


def settings() -> ProfitLockSettings:
    """The operator's choice, read now. Off unless explicitly switched on."""
    raw = (os.getenv(ENABLED_VAR) or "").strip().lower()
    return ProfitLockSettings(
        enabled=raw in ("1", "true", "yes", "on"),
        start_pct=_pct(START_VAR, DEFAULT_START_PCT, *START_RANGE),
        keep_pct=_pct(KEEP_VAR, DEFAULT_KEEP_PCT, *KEEP_RANGE),
    )


def locked_stop(
    side: str,
    entry: Optional[float],
    target: Optional[float],
    best_price: Optional[float],
    start_pct: float,
    keep_pct: float,
) -> Optional[float]:
    """The stop level the lock asks for, or None when it asks for nothing.

    `side` is the position's side ("buy" / "long" for a long, anything else a
    short). None below the start, without a usable target, or when the target is
    on the wrong side of entry — the lock never invents a level from missing data.
    The result is rounded DOWN to the lock's step, so it never claims more profit
    than the rule allows.
    """
    if entry is None or target is None or best_price is None:
        return None
    try:
        entry, target, best_price = float(entry), float(target), float(best_price)
    except (TypeError, ValueError):
        return None
    long_ = str(side).lower() in ("buy", "long")
    sign = 1.0 if long_ else -1.0
    distance = (target - entry) * sign          # > 0 when the target is on the profit side
    if not (distance > 0) or not math.isfinite(distance):
        return None
    gained = (best_price - entry) * sign
    if gained <= 0 or gained / distance < start_pct / 100.0:
        return None
    step = distance * STEP_FRACTION_OF_TARGET
    keep = gained * keep_pct / 100.0
    keep = math.floor(keep / step + 1e-9) * step   # round DOWN to the step
    if keep <= 0:
        return None
    return entry + sign * keep
