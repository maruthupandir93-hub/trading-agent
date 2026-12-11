"""Position Monitor — the "Monitor" stage of spec Section 6's chain.

    ... -> Supervisor -> Risk -> Execution -> **Monitor** -> Reflection -> Learning ...

THE GAP THIS FILLS
------------------
The event pipeline could OPEN a position and had nothing that ever closed one.

  * `TarApprovedEvent.stop_loss` travelled all the way to the Execution Engine,
    which logged it and moved on. No component compared price against it.
  * `PositionClosedEvent` was consumed by the CEO (equity tracking) and the
    Reflection agent (learning) but published by nobody, so both were dead.
  * `workers/monitor_worker.py` looked like the missing piece but was entirely
    mocked — `open_positions = [{"symbol": "BTC-USDT", "pnl_pct": -2.5}]`
    hardcoded, its publish call commented out — and `main.py` never started it.

So a position opened through the event chain was held forever, with a stop that
existed only as a number in a log line. Spec Section 22.8 names this exact
failure: *"the worst case is not 'the bot makes a bad trade' but 'the bot goes
silent while holding a leveraged position'."*

HOW IT KNOWS THE STOP
---------------------
Two events are needed and neither carries everything:
  * TAR_APPROVED  -> tar_id, stop_loss, take_profit, tab
  * ORDER_FILLED  -> tar_id, symbol, side, fill_price, fill_quantity

They are joined on `tar_id`. A fill whose TAR was never seen is tracked as an
UNPROTECTED position and logged as critical rather than quietly ignored — an
untracked open position is the thing this agent exists to prevent.

THE SOFT STOP, AND THE RESTING ORDER THAT NOW BACKS IT
------------------------------------------------------
This agent's own stop is a SOFT stop: `_check_price` fires only while this process
is running and receiving ticks. On its own that does nothing while the process is
down.

That gap is now backed for REAL positions: `_place_resting_stop` and
`_place_resting_tp` put a reduce-only stop-market AND a reduce-only take-profit AT
THE VENUE on every real fill, so a crash, deploy or restart leaves the position
protected on both sides by orders that keep working when this process does not.
See the two methods and the "stop-loss now RESTS AT THE VENUE" note in CLAUDE.md.
PAPER positions get no venue order (there is nothing behind a simulated fill), so
for paper the in-process stop is still the whole mechanism — which is correct,
because paper cannot be liquidated. Binance order placement of these resting orders
is unverified (ccxt dropped Binance futures testnet); Bybit is verified.

THE WATCH LIST IS NOW DURABLE — AND WHAT THAT DOES AND DOES NOT FIX
-------------------------------------------------------------------
`_open` and `_pending` used to exist only on the instance, so a restart forgot
every position. They are now mirrored to `monitored_positions`
(`services/position_store.py`) after every mutation, and `restore()` reads them
back at startup.

Read the boundary precisely, because overstating it is worse than the gap:

  * FIXED — the window between a restart and the next fill. The process comes
    back up already knowing what is open and at what stop, and the first tick
    after restore enforces it. Previously it came back empty and confident.
  * FIXED — a restart between TAR_APPROVED and ORDER_FILLED. The pending
    approval is persisted too, so the fill still joins to its approved stop
    instead of being logged as an UNPROTECTED position.
  * The process being DOWN is now covered FOR REAL POSITIONS by the resting stop
    and take-profit at the venue (see above). The in-process watch is still soft;
    the resting orders are what hold while it is down. For PAPER positions nothing
    watches while the process is down, which is acceptable because paper cannot be
    liquidated and no real money is exposed.

So restore narrows the in-process outage window from "forever, silently" to "the
length of the restart, and we know what we were holding", and the venue-resting
orders cover a REAL position across that window regardless. The soft stop is not a
substitute for the resting order — it is the fast path while alive, and the resting
order is the durable one.
"""

import asyncio
import datetime
import logging
import secrets
from typing import Any, Dict, List, Optional, Tuple

from backend.core.agent_base import BaseAgent
from backend.models.events import (
    BaseEvent,
    EventType,
    OrderFilledEvent,
    PositionClosedEvent,
    TarApprovedEvent,
    TickReceivedEvent,
)

logger = logging.getLogger(__name__)


# A PROCESS-UNIQUE TOKEN FOR PROTECTIVE-ORDER IDS.
#
# Bybit requires `orderLinkId` to be unique across ALL orders ever placed, not
# just open ones. The per-position counter that forms the rest of the id lives
# in memory and restarts at 00, so without this a restart could re-ask for an
# id the venue had already seen -- and a REFUSED stop leaves a real position
# with no exchange-side protection.
#
# `secrets` rather than the clock: two processes started in the same second
# (a restart loop, a blue/green deploy) would otherwise collide, which is
# exactly the situation this is for.
_RUN_TOKEN = secrets.token_hex(2)

import os
import time

# Fee arithmetic lives in ONE module so the paper book, the closing row and the
# backtest cannot each carry their own idea of what a trade costs — which they
# did: `execution_agent` modelled 4 bps inline while nothing else modelled any.
from backend.services.fees import FeeResult, modelled_fee, round_trip_fee
from backend.services.funding import estimate_funding

# ---------------------------------------------------------------------------
# PARTIAL PROFIT-TAKING — bank part of the move so a pullback does not give the
# WHOLE gain back to the break-even stop.
#
# This is the fix for the operator's exact complaint: a position goes +1-2%, the
# trailing rule moves the stop to break-even, price drifts back to entry, and it
# closes at 0.0 — the gain evaporates. With scale-out, at +PARTIAL_TP_R() the monitor
# CLOSES PARTIAL_TP_FRACTION() of the position (banking a real, realised profit) and
# moves the stop on the RUNNER to break-even. So the worst case becomes "banked
# ~1% and the runner scratched", not "gave it all back to zero", and the best case
# still rides the runner to the full target.
#
# +1R (one unit of initial risk) is the scale-out point: with the 2.5-ATR stop that
# is roughly +1% on SOL, which is exactly the "1 to 2%" the operator wants to bank.
#
# IT DEFAULTS TO 0 — OFF — AND THAT IS DELIBERATE, NOT AN OVERSIGHT. The
# paragraphs above describe what scale-out is FOR; this says why it is not on.
# The scale-out is gated on `PROFIT_TARGET_PCT() <= 0`, so it was dormant only
# BECAUSE the fixed target was on. When that target was turned off, leaving this
# at 0.5 would have WOKEN it and restored the exact break-even-runner scratch the
# target had been introduced to remove. The two had to move together.
#
# Set both deliberately or neither. `PARTIAL_TP_FRACTION=0.5` with
# `PROFIT_TARGET_PCT=0` reinstates the scale-out and the scratch with it.
def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def PARTIAL_TP_R() -> float:
    """Profit, in R, to scale out at. READ AT CALL TIME (F70)."""
    return _env_float("PARTIAL_TP_R", 1.0)


def PARTIAL_TP_FRACTION() -> float:
    """How much of the position to bank at +PARTIAL_TP_R; 0 disables."""
    return _env_float("PARTIAL_TP_FRACTION", 0.0)

# TRAILING STOP — what turns a trending window into a large win instead of a +2R cap.
#
# The evidence for adding it is this system's own ledger: 12 closed trades, 3 wins,
# and ALL THREE landed inside one 30-minute trending window. A fixed 5-ATR target
# caps exactly the runs that pay for the stop-outs, and the existing protection
# stops ratcheting the moment the partial take-profit sets the stop to break-even —
# from +1R to the target the runner has no protection above entry at all.
#
# MEASURED IN R, NOT IN PERCENT, and that matters. A percentage trail is the same
# distance on a quiet coin and a violent one, so it is either inside the noise band
# (stopping out on every wiggle — the failure this system already diagnosed at
# 1.5 ATR) or far too wide. R is the ATR-derived risk this position was actually
# sized against, so the trail automatically widens on a volatile instrument and
# tightens on a calm one, with no second volatility model to keep in sync.
#
# ARMS AT +1R BY DEFAULT, which is where the partial take-profit also fires. That
# is deliberate sequencing, not a collision: the scale-out banks half and sets the
# stop to break-even, and from that same point the trail takes over protecting the
# runner. Below +1R the original ATR stop is still the right protection — trailing
# a position that has not yet proved anything just converts the ordinary noise this
# system widened its stop to survive back into stop-outs.
#
# DISTANCE 1.0R BY DEFAULT: the stop follows one full unit of initial risk behind
# the best price seen. At +2R the stop sits at +1R.
#
# CORRECTED 2026-12-10: this note used to end "so the target is no longer a
# ceiling — the position can run". That was never true. `_check_price` closes at
# `take_profit` (the 2R target) whenever price reaches it, trail or no trail, so
# this trail only operates between +1R and +2R. The mode that removes the
# ceiling is LET_WINNERS_RUN, below.
#
# TRAILING_STOP_R() = 0 disables the trail entirely (back to fixed stop + target).
# FIXED PROFIT TARGET, as a percentage of the ENTRY PRICE. 0 disables it.
#
# Added because 53.4% of this system's closed trades realised essentially nothing:
# the scale-out banks half at +1R, moves the runner's stop to break-even, and the
# runner then closes at ~0.00 far more often than it reaches the ATR target. The
# operator's description was exact — "it takes a profit and holding and sometimes
# the price reverses and when it reaches 0.00 it finishes".
#
# With this set, a position closes ENTIRELY at the first favourable move of this
# size. Every trade is then a clean win or a clean stop, with no runner left at
# break-even to scratch. It overrides the partial take-profit (see `_check_price`)
# rather than stacking with it, because stacking would reintroduce the break-even
# runner this is meant to remove.
# DEFAULT 2%, ON. Not 0.
#
# IT DEFAULTS TO 0 — OFF — AND THAT IS THE THIRD AND CURRENT DECISION.
#
# This comment used to describe the 2.0 default and was left behind when the
# value changed, which an external review correctly flagged as a code/comment
# mismatch. The CODE is right. Read the history before changing either:
#
#   shipped OFF  -> wrong: 53.4% of trades closed at ~0.00, because the
#                   scale-out banked half at +1R and left the runner sitting at
#                   break-even. A fixed target closes the WHOLE position and
#                   removes the scratch.
#   defaulted 2.0 -> also wrong, for a cost nobody had computed. The target is a
#                   percentage of MARGIN, so the PRICE move it needs is
#                   `PROFIT_TARGET_PCT / leverage`, while the stop stays at
#                   2.5x ATR and does NOT shrink. They collide as leverage rises.
#                   Measured on a live XRP/USDT session (ATR 0.504%, stop 1.26%):
#
#                       2.0% at 10x -> 0.20% target vs 1.26% stop -> 93.2% break-even
#                       2.0% at  3x -> 0.67% target vs 1.26% stop -> 70.6% break-even
#                       0 (ATR pair)-> 2.52% target vs 1.26% stop -> 36.0% break-even
#
#                   A 93% break-even is losing BY CONSTRUCTION. Measured live win
#                   rate at the time: 54.5%.
#   back to 0    -> the exit returns to the ATR pair, which is 2:1 by
#                   construction at EVERY leverage and adapts to each
#                   instrument's own volatility — the property a fixed
#                   percentage cannot have.
#
# SO DO NOT "FIX" THIS MISMATCH BY TURNING THE TARGET BACK ON. At the 10x this
# account runs, that sets a 93% break-even win rate.
#
# 0 DOES NOT MEAN "NO TARGET". Every position always carries an ATR stop (2.5x)
# and an ATR target (5.0x), checked on every tick. This setting only ever added
# a NEARER exit that overrode the ATR one. To keep 2:1 with a fixed target it
# would have to be about `3.6 x leverage`.
def PROFIT_TARGET_PCT() -> float:
    """The operator's fixed profit target; 0 hands the exit to the ATR pair."""
    return _env_float("PROFIT_TARGET_PCT", 0.0)

# WHAT THE PROFIT TARGET PERCENTAGE IS A PERCENTAGE *OF*.
#
# This distinction is the whole difference between a 2% target and a 20% one, and
# it is not obvious from the number alone — which is exactly why it is an explicit
# setting rather than a convention someone has to remember.
#
#   "price"    a move of that much in the INSTRUMENT. Leverage then multiplies
#              the account effect: 2% at 10x is a 20% gain on the margin used.
#
#   "account"  a gain of that much on the MARGIN DEPLOYED, which is what an
#              operator means by "take 2% per trade". The required price move is
#              the target divided by leverage — 0.2% at 10x, 0.4% at 5x, 2% at 1x.
#
# ACCOUNT IS THE DEFAULT, because it is the only one that means the same thing to
# the operator as they change leverage. Under "price" the same setting silently
# becomes a different trade every time the session's leverage changes, and the
# operator is never told.
#
# A CONSEQUENCE WORTH SEEING PLAINLY: at high leverage the required move gets
# very small, and a move that small is inside the spread and the fees on many
# instruments. `_check_price` refuses a target it cannot clear costs on rather
# than banking a "profit" that is really a loss — see MIN_TARGET_MOVE_PCT.
def PROFIT_TARGET_BASIS() -> str:
    """"account" or "price" — what the fixed target is a percentage OF."""
    return (os.getenv("PROFIT_TARGET_BASIS") or "account").strip().lower()

# The smallest price move a profit target may be reduced to.
#
# A round trip costs ~0.10% in taker fees alone (0.05% a side), before spread.
# So a target that resolves to a move below this is not profit — it is a trade
# that pays the venue to close at a loss, dressed as a win. At 10x a 2% account
# target is a 0.2% move, which clears it; at 10x a 1% target would be 0.1% and
# would not.
MIN_TARGET_MOVE_PCT = 0.15

# WHEN THE STOP-LOSS ORDER IS PLACED AT THE VENUE.
#
# The take-profit always rests from entry. The STOP has three options, because
# the operator asked for a specific arrangement: "when the trade is executed via
# API it also sets only the TP; my agent continuously monitors, and if it feels
# any reverse it could make the SL by my agent".
#
#   "always"      Both legs rest from the moment of the fill. The safest, and
#                 what this system did before this setting existed.
#
#   "on_adverse"  THE OPERATOR'S ARRANGEMENT. Only the TP rests at entry. The
#                 monitor holds the stop in memory and places it at the venue the
#                 moment the position has moved against us by
#                 `RESTING_STOP_ARM_R()`. Protection appears exactly on the trades
#                 that turn out to need it.
#
#   "never"       No stop ever rests. The in-process monitor is the only stop.
#
# WHAT THE RESTING STOP IS ACTUALLY FOR, so the trade-off is visible rather than
# implied: it does nothing while this process is alive, because the monitor fires
# first. It exists for the window when the process is NOT alive — a deploy, a
# restart, an OOM kill, a reboot. In that window "never" means the position has
# no protection at all, and at 10x leverage liquidation is ~9.5% away.
#
# "on_adverse" is the honest middle: a position that is winning does not need a
# venue stop, and one that is losing gets one before it can get far. It costs one
# extra API call per losing trade and it is armed long before liquidation.
#
# INVARIANT 3 IS UNAFFECTED BY ALL THREE. Every position still REQUIRES a computed
# stop — `risk_gateway` refuses a trade without one, and the monitor enforces it
# on every tick. This setting only decides whether a copy of it also sits at the
# exchange.
def RESTING_STOP_MODE() -> str:
    """"always" | "on_adverse" | "never" — when to place the venue stop."""
    return (os.getenv("RESTING_STOP_MODE") or "always").strip().lower()

# How far against us the position must move before "on_adverse" places the stop.
#
# 0.5R — half the distance to the stop. Early enough that the venue order is in
# place well before the stop could be reached, late enough that a winning trade
# never spends the API call. Below ~0.2R ordinary noise would arm it on almost
# every position and the mode would collapse into "always" with extra latency.
def RESTING_STOP_ARM_R() -> float:
    """How far against us before "on_adverse" places the venue stop."""
    return _env_float("RESTING_STOP_ARM_R", 0.5)

def TRAILING_STOP_R() -> float:
    """Distance behind the peak, in R. 0 disables the trail.

    DEFAULT 0 SINCE F62, AND THE OLD DEFAULT OF 1.0 WAS MEASURABLY WORSE
    THAN NO TRAIL AT ALL. A paired test on 7,591 identical entries, net of
    fees, after the HTF gate (n = 3,724):

        fixed 2:1, no trail          +0.003 +/- 0.023 R
        LIVE trail (arm 1R, 1R)      -0.025 R   (delta -0.027, z -2.1)
        no target, arm 2R, trail 1.5R  delta +0.020 (z +1.4)
        fixed 3R, no trail             delta +0.026 (z +1.7)

    Arming at +1R turns the 1-2R excursions that would have paid 2R into
    small scratches: 417 exits at about 0R and 770 at about +0.25R.

    Off is the only option that is BOTH better than the live setting and
    does not need a second window to justify. The 2R/1.5R variant looks
    stronger pooled (+0.052R, z 4.9) but is not significant after the
    gate, and adopting an unconfirmed winner is how a sweep becomes a
    curve fit -- see `scripts/sweep_risk_model.py` for the same lesson at
    larger scale.
    """
    return _env_float("TRAILING_STOP_R", 0.0)


def TRAILING_ACTIVATE_R() -> float:
    """Profit, in R, before the trail arms."""
    return _env_float("TRAILING_ACTIVATE_R", 1.0)


# ---------------------------------------------------------------------------
# LET WINNERS RUN (2026-12-10 one-month review, `docs/new.md` section 4.4)
# ---------------------------------------------------------------------------
#
# THE 2R CEILING HAD NO SWITCH. `TRAILING_STOP_R` moves the stop behind the best
# price after +1R, but `_check_price` still closes at `take_profit` (the 2R
# target) whenever price reaches it — the trail only ever operated between +1R
# and +2R. So in a month where coins moved 10-30% in a few days, no trade could
# make more than about 2R, and five trades that reached +1.1R to +1.9R ended at
# zero or below.
#
# With LET_WINNERS_RUN on:
#   * the 2R target is NOT enforced in-process and NOT placed at the exchange;
#   * from +1R the stop moves to break-even and then follows the best price at
#     WINNER_TRAIL_R x the initial risk (default 1.2R = 3 x ATR(15m) at the
#     2.5-ATR stop), through `tighten_stop`, so it can never widen and the
#     exchange's resting stop moves with it;
#   * once +1R has been reached the strategy's time limit no longer applies; a
#     WINNER_MAX_HOLD_MIN ceiling (default 7 days) does.
#
# MEASURED, on the same entries (six months, 10 coins, every live gate, net of
# fees), change per trade against today's exits: +0.003R, +0.099R, +0.024R and
# +0.149R across four periods — never worse, clearly better in trending
# periods. In a one-position dollar simulation at 10x/100% it did NOT reliably
# finish higher (fewer, longer trades; sizing dominates). That is why it is
# OFF by default and meant to be run on the demo account for 30+ trades first.

def LET_WINNERS_RUN() -> bool:
    raw = (os.getenv("LET_WINNERS_RUN") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def WINNER_TRAIL_R() -> float:
    return max(0.1, _env_float("WINNER_TRAIL_R", 1.2))


def WINNER_MAX_HOLD_MIN() -> int:
    return int(max(60.0, _env_float("WINNER_MAX_HOLD_MIN", 10080.0)))


# HOW OFTEN A MIRRORED POSITION ASKS THE EXCHANGE WHETHER IT STILL EXISTS.
#
# A resting stop or take-profit can close the position AT THE EXCHANGE and
# nothing tells this process (the Binance demo has no order stream). In the
# reviewed month that happened twice: the XRP short's break-even stop filled at
# about 01:08 and this process kept the "open" position — and the only position
# slot — until 05:58, then booked it as "take-profit". One cheap read per minute
# per position closes that gap to a minute.
def VENUE_CHECK_INTERVAL_S() -> float:
    return max(15.0, _env_float("VENUE_CHECK_INTERVAL_S", 60.0))


# Gap between the two "flat" reads that must agree before a venue close is acted on.
VENUE_CONFIRM_DELAY_S = 3.0



# HOW MANY CONSECUTIVE FAILED CLOSES BEFORE THIS BECOMES A CRITICAL.
#
# ~2 minutes at the 12s session poll, which is long enough that a single venue
# hiccup does not page anyone and short enough that F1's four-day silence
# cannot happen again. Not env-tunable on purpose: an operator lowering it to
# zero would restore exactly the silence it exists to break.
_CLOSE_FAILURE_ALERT = 10

# HOW LONG AN APPROVED-BUT-UNFILLED TAR STAYS IN THE PENDING MAP.
#
# A fill follows its approval within milliseconds on every working path, so an
# hour is generous by three orders of magnitude and still well short of a
# restart cycle. Long enough that a slow venue cannot lose a legitimate entry;
# short enough that a refused one does not accumulate for months (F65).
_PENDING_TTL_S = 3600.0

# How many extra replacement passes one trailing stop may trigger.
#
# A fast trail can tighten again while the retry is still at the venue, so one
# extra pass is not always enough — but an unbounded loop would spin a cancel
# and a place per tick against the key's rate budget, which is what the
# coalescing exists to prevent. Three bounds it while covering any realistic
# move; the in-process monitor enforces the true level throughout either way.
_MAX_STOP_REPLACE_PASSES = 3

# WHAT IS ACTUALLY ENFORCING THIS POSITION'S STOP.
#
# `stop_order_id is None` was the only record, and it is written by three
# different outcomes an operator must tell apart: never attempted, attempted
# and FAILED, and a venue that cannot rest orders at all. The dashboard renders
# the stop level in every case, so all three read as "protected".
#
# Only VENUE survives this process dying. The rest are honest names for
# degrees of exposure, and the difference between IN_PROCESS and UNPROTECTED
# is intent: one is the design for a venue that cannot rest orders, the other
# is a real-money position whose stop the exchange REFUSED.
PROTECTION_VENUE = "venue"            # the exchange holds a stop for the full size
PROTECTION_IN_PROCESS = "in-process"  # by design: paper, or a venue without resting orders
PROTECTION_PARTIAL = "partial"        # a stop rests, but for LESS than the position
PROTECTION_UNPROTECTED = "unprotected"  # real money, and the venue refused the stop

# How far the resting stop's quantity may fall short before the position stops
# counting as protected. A venue legitimately trims the last fraction to its
# step size, which is not a gap worth alarming on; anything more is a slice of
# a real position with nothing behind it. Same relative tolerance the close
# path uses for a partial fill, and for the same reason.
PROTECTION_QTY_TOLERANCE = 0.999


class _Tracked:
    """One open position being watched."""

    __slots__ = (
        "tar_id", "symbol", "side", "tab", "qty", "entry_price",
        "stop_loss", "take_profit", "opened_at", "peak_price",
        # THE ADVERSE EXTREME — the mirror of `peak_price`, and the half that was
        # never recorded.
        #
        # `peak_price` answers "how far did this go my way?" (maximum favourable
        # excursion). `worst_price` answers "how far did it go against me before
        # it worked?" (maximum adverse excursion), which is the only way to tell a
        # stop that was genuinely hit from one that was merely too tight — a trade
        # that dipped to -0.9R and then reached the target is evidence the stop was
        # nearly right; a hundred of them is evidence it is too tight.
        #
        # Neither is derivable from a closed trade log afterwards: the log records
        # entry and exit, never the path between. That is exactly why the trailing
        # stop could not be evaluated against five days of real fills.
        "worst_price",
        # The venue's id for the RESTING stop protecting this position, when one
        # was placed. None for paper (there is no venue order) and None when the
        # venue refused it — which is a materially less safe position and is
        # logged as such rather than left to be inferred from a null.
        "stop_order_id",
        # WHAT IS ACTUALLY ENFORCING THE STOP, stated rather than inferred.
        #
        # `stop_order_id is None` is written by THREE different outcomes an
        # operator must tell apart — never attempted, attempted and REFUSED,
        # and a venue that cannot rest orders at all — and the dashboard
        # rendered the stop level in every case, so all three read as
        # "protected". Only PROTECTION_VENUE survives this process dying.
        "protection",
        # How much of the position the resting order actually covers. A venue
        # can accept a reduce-only stop for LESS than the position (a step-size
        # trim, a stale size), and the uncovered remainder then has no
        # venue-side protection while `result.ok` says the stop was placed.
        "protected_qty",
        # The venue's id for the RESTING take-profit, when one was placed. Same
        # rules as `stop_order_id`: None for paper and when the venue refused it.
        # Both rest reduce-only, so if one fires while the process is down the
        # other cannot reverse the position — see `Venue.place_take_profit`.
        "tp_order_id",
        # Set once the position has scaled out at +PARTIAL_TP_R(), so it banks only
        # ONCE. In-memory only (not a DB column): after a scale-out the stop is
        # moved to break-even, so on a restart the restored stop sits AT entry and
        # the R multiple that gates a scale-out is 0 — which naturally prevents a
        # second scale-out without needing to persist this flag.
        "partial_done",
        # HOW MANY TIMES IN A ROW THE CLOSE HAS FAILED. In-memory only: a
        # restart re-reads the venue anyway, and a counter that survived one
        # would suppress the alert on the very boot that could still act on it.
        "close_failures",
        # ATTRIBUTION, carried from the approval so the CLOSING trade row can
        # record it.
        #
        # THE LEARNING LOOP WAS STRUCTURALLY DEAD WITHOUT THIS.
        # `strategy_performance` aggregates `WHERE pnl IS NOT NULL AND strategy
        # IS NOT NULL`. Only a CLOSE carries a pnl, and only an OPEN carried a
        # strategy — so the intersection was always empty, every profile's
        # `historical_success_rate` stayed None forever, and the 0.2 track-record
        # weight in strategy scoring was permanently neutral. The agent could not
        # learn from a single one of its own outcomes.
        #
        # Confirmed against the live database before fixing: 12 closed trades,
        # strategy NULL on all 12.
        "strategy", "run_id", "entry_context",
        # THE LEVERAGE THIS POSITION WAS OPENED AT.
        #
        # Needed because a profit target expressed as a share of the ACCOUNT is a
        # different price move at every leverage: a 2% account gain is a 2% price
        # move at 1x and a 0.2% move at 10x. Without it the monitor can only
        # measure price, and an operator asking for "2%" at 10x would get 20%.
        "leverage",
        # THE FEE PAID TO OPEN. Carried so `_close` can report P&L net of the
        # whole round trip. Without it the close knows only its own side's cost,
        # and a trade that paid more in fees than it made would still be recorded
        # as a winner — which is what every closed trade in this system did.
        "entry_fee",
        # THE ENTRY-TO-STOP DISTANCE AT ENTRY, in price units.
        #
        # A SEPARATE FIELD FROM `stop_loss` ON PURPOSE, and the reason is the
        # interaction with the partial take-profit. `_r_multiple` derives R from
        # `abs(entry_price - stop_loss)`, which is correct for gating the
        # scale-out precisely BECAUSE it collapses to zero once the stop moves to
        # break-even — that is the documented guard stopping a second scale-out
        # after a restart. The trail needs the opposite property: a denominator
        # that does NOT move when the stop does, or the trail distance would
        # shrink every time it tightened and ratchet itself into the price.
        #
        # So the two measurements are kept apart rather than one being reused for
        # both. See `_r_from_initial_risk`.
        "initial_risk",
        # THE FUNDING RATE AS IT STOOD AT ENTRY, per settlement.
        #
        # Captured at fill time — where an HTTP call is already being made to
        # place the resting stop — so the CLOSE path never waits on one. That
        # makes the funding figure an estimate: the rate floats between
        # settlements and a long hold may be billed a different one at each.
        # `services/funding` reports it as modelled for exactly that reason.
        "funding_rate",
        # The furthest the trail has actually moved the stop, or None while the
        # trail has not yet armed. In-memory only: it is derivable from
        # `stop_loss` and exists to keep the log line honest about whether a
        # given tighten came from the trail or from the break-even move.
        "trail_armed",
        # WHY A JUDGEMENT EXIT HAPPENED, set by `close_tracked` just before the
        # close. In-memory only: it exists between the decision and the closing
        # row being written, which is one call.
        #
        # An external forensic review (2026-11) found five `thesis-invalidated`
        # closes whose rows said only that — no opposing direction, no
        # confidence, no run — so nobody could tell whether the panel reversed
        # early, late or correctly. The Supervisor computes exactly that
        # sentence ("the specialist evidence now reads LONG at 0.21 ...") and the
        # plan carries it; it was dropped here, one hop before the record.
        "exit_evidence",
        # True once `tighten_stop` has MOVED the stop from where it was placed.
        # The exit label and the path note read this FACT rather than inferring a
        # move from prices: a stop that was simply placed on the wrong side of
        # entry (a misconfiguration) is not a trailed stop. In-memory only, so
        # after a restart a moved stop reads as plain `stop-loss` — the label
        # that claims least.
        "stop_moved",
        # 2026-12-10, all in-memory only:
        #   tp_is_limit       the resting take-profit is a LIMIT at the target
        #                     (`services/exit_orders`), so a touched target is
        #                     given a moment to fill at its own price before a
        #                     market close. None after a restart = no wait.
        #   target_touched_at monotonic time this process first saw the target
        #                     while that limit rested.
        #   venue_checked_at  monotonic time of the last "is the exchange still
        #                     holding this?" check (see `_maybe_check_venue`).
        "tp_is_limit",
        "target_touched_at",
        "venue_checked_at",
        #   entry_exchange    the exchange label on the ENTRY fill. "<venue>_testnet"
        #                     means the demo exchange really holds this position;
        #                     a paper fill that fell back to a simulation does not,
        #                     and must never be "closed because the exchange is flat".
        "entry_exchange",
        #   profit_locked     True once the PROFIT LOCK has moved the stop into
        #                     profit, so the close is labelled `profit-lock`.
        "profit_locked",
    )

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))
        # DEFAULTS THAT STATE SOMETHING TRUE RATHER THAN None.
        #
        # Every slot above is set to `kw.get(k)`, so an unsupplied field is
        # None — and None for `protection` would read as "unknown" on a paper
        # position whose stop genuinely IS enforced in-process, which is the
        # ambiguity this field exists to remove. A position starts with no
        # venue order by definition; `_place_resting_stop` overwrites this the
        # moment it knows better.
        if self.protection is None:
            self.protection = PROTECTION_IN_PROCESS
        if self.protected_qty is None:
            self.protected_qty = 0.0


def stop_side_fault(side: str, entry_price: float, stop_loss: Optional[float]) -> Optional[str]:
    """Is this stop on the WRONG side of its entry? Returns why, or None.

    WHY IT LIVES HERE AND NOT ON THE REQUEST MODEL (#22).

    `operator_trade.PaperTradeRequest` and `operator_exchange.PlaceOrderRequest`
    both carry a `_stop_on_the_right_side` validator, and NEITHER HAS EVER RUN.
    Both read `getattr(self, "limitPrice", None) or getattr(self, "price", None)`
    and neither model declares either field, so `entry` was always None and the
    validator returned on its first line. Its own docstring said "a market order
    has no entry price here, so the monitor's own check is what catches it" —
    and the monitor had no such check, so a stop on the wrong side was accepted
    by both planes while two comments claimed it could not be.

    A stop on the wrong side is not weak protection, it is none: it is either
    already triggered or unreachable, and in the first case the position would
    be closed on the very next tick at a loss the operator never intended.

    Pure, so it can be used BEFORE anything is booked (the paper route, which
    knows the fill price before it writes) and AFTER a venue fill (the exchange
    route, where the position already exists and refusing it would leave it
    open AND unwatched — the same reasoning a refused resting stop follows).
    """
    if stop_loss is None:
        return None
    try:
        entry = float(entry_price)
        stop = float(stop_loss)
    except (TypeError, ValueError):
        return None
    if not (entry > 0) or not (stop > 0):
        return None
    if side == "buy" and stop >= entry:
        return (
            f"a LONG's stop ({stop:.8g}) must sit BELOW its entry ({entry:.8g}); "
            f"above it the stop is already triggered and would close the position "
            f"on the next tick"
        )
    if side == "sell" and stop <= entry:
        return (
            f"a SHORT's stop ({stop:.8g}) must sit ABOVE its entry ({entry:.8g}); "
            f"below it the stop is already triggered and would close the position "
            f"on the next tick"
        )
    return None


def _venue_backed(pos: "_Tracked") -> bool:
    """Is there a REAL exchange order standing behind this position?

    This replaced six copies of `pos.tab != "real"`, and the reason it had to is
    that the answer stopped being "the tab". A paper fill used to have nothing at
    any venue, so placing a stop, a take-profit or reading a funding rate for one
    was meaningless — that is what those guards meant.

    With the Bybit testnet mirror on (`services/paper_testnet`), a PAPER entry
    places a real market order on the testnet and the position genuinely exists
    there. Leaving the old guard in place would open a real testnet position with
    NO stop at the venue, which is precisely the gap the resting stop exists to
    close, and it would make the test unfaithful in the one direction that
    matters: it would look safer than the real thing.

    Reads the mirror at CALL time, like every other operator toggle here.
    """
    if pos.tab == "real":
        return True
    try:
        from backend.services import paper_testnet

        return paper_testnet.active()
    except Exception:  # noqa: BLE001 - never break the tick loop over a toggle
        return False


def _venue_for(pos: "_Tracked"):
    """The venue this position's orders belong at.

    A REAL position goes to the configured mainnet venue. A mirrored PAPER
    position exists on Bybit's testnet and nowhere else, so its stop, its
    take-profit and its cancels must go there — sending them to the mainnet
    client would place live orders against a position that does not exist there,
    which is the single worst thing this file could do.
    """
    if pos.tab != "real":
        from backend.services import paper_testnet

        return paper_testnet.get_venue()
    from backend.services.venue import get_venue

    return get_venue()



def _resting_qty(result: Any, requested: float) -> Optional[float]:
    """How much the venue's accepted stop actually covers, or None.

    None means the venue did not say — which is NOT the same as zero and must
    not be read as a partial. ccxt reports an order's size under several names
    depending on the venue, and a conditional order sometimes reports none at
    all; in that case the requested size is the best available statement and
    the caller treats it as full cover, exactly as it did before this check
    existed.
    """
    raw = getattr(result, "raw", None)
    if not isinstance(raw, dict):
        return None
    for key in ("amount", "quantity", "origQty", "qty"):
        value = raw.get(key)
        try:
            if value is not None and float(value) > 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    info = raw.get("info") if isinstance(raw.get("info"), dict) else {}
    for key in ("origQty", "qty", "quantity"):
        value = info.get(key)
        try:
            if value is not None and float(value) > 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    return None


class PositionMonitorAgent(BaseAgent):
    version = "1.0.0"
    priority = 15  # after execution, before learning

    def __init__(self, execution_agent=None) -> None:
        # tar_id -> stop/target, captured at approval and joined to the fill.
        self._pending: Dict[str, Dict[str, Any]] = {}
        # tar_id -> tracked open position
        self._open: Dict[str, _Tracked] = {}
        self._execution = execution_agent
        # Guards against a re-entrant close: a tick can arrive while an await
        # on the exchange is in flight, and without this the same position
        # would be closed twice.
        self._closing: set = set()
        # Positions with an "is the exchange still holding this?" check in
        # flight, and the background tasks running those checks (2026-12-10).
        self._venue_checking: set = set()
        self._venue_tasks: set = set()
        # F24: one venue-side stop replacement at a time per position, a fresh
        # client id per placement, and a strong reference to the in-flight task.
        self._stop_locks: Dict[str, asyncio.Lock] = {}
        self._stop_replacing: set = set()
        # Tighten requests that arrived while a replacement was already at the
        # venue. Without this they were dropped and the exchange kept the older,
        # WIDER stop — see `_replace_resting_stop_soon`.
        self._stop_dirty: set = set()
        self._stop_tasks: set = set()
        self._protective_seq: Dict[str, int] = {}
        super().__init__()

    # ---------------- contract ----------------

    @property
    def name(self) -> str:
        return "Position Monitor"

    @property
    def purpose(self) -> str:
        return "Watches every open position against its approved stop-loss and take-profit, closes it when either is reached, and reports the realized outcome."

    @property
    def permissions(self) -> List[str]:
        # CLOSE_POSITIONS but not ROUTE_ORDERS: it may exit a position, never
        # enter one. The distinction is what stops a monitoring loop from
        # becoming a second entry path that bypasses Risk.
        return ["READ_MARKET_DATA", "CLOSE_POSITIONS"]

    @property
    def inputs(self) -> List[str]:
        return [
            "TAR_APPROVED events (stop-loss and take-profit, keyed by tar_id)",
            "ORDER_FILLED events (entry price, quantity, symbol, side)",
            "TICK_RECEIVED events (current price, to compare against the stop)",
        ]

    @property
    def outputs(self) -> List[str]:
        return [
            "POSITION_CLOSED events with real realized P&L and a specific exit_reason",
            "Market close orders via the Execution Engine's close_position()",
            "Critical log lines for a fill with no matching TAR (an unprotected position)",
        ]

    @property
    def category(self) -> str:
        return "execution"

    @property
    def events_consumed(self) -> List[EventType]:
        return ["TAR_APPROVED", "ORDER_FILLED", "TICK_RECEIVED"]

    @property
    def events_published(self) -> List[EventType]:
        return ["POSITION_CLOSED"]

    @property
    def responsibilities(self) -> List[str]:
        return [
            "Join TAR_APPROVED to ORDER_FILLED so every position has a known stop.",
            "Compare each tick against stop and target, and close on breach.",
            "Report realized P&L and WHY the position closed, not just that it did.",
            "Flag any filled position it cannot protect.",
        ]

    @property
    def dependencies(self) -> List[str]:
        return ["MessageBus", "ExecutionAgent (for the close path)"]

    @property
    def memory_ttl(self) -> str:
        return (
            "Open positions held in-process for the life of the position and mirrored to the "
            "monitored_positions table after every change, so a restart resumes the watch. Still "
            "a soft stop: nothing enforces it while the process is down, so it is not a "
            "substitute for a resting exchange order."
        )

    @property
    def knowledge_sources(self) -> List[str]:
        return ["Approved TARs", "Order fills", "Live ticks"]

    @property
    def prompt_reference(self) -> str:
        return "POSITION_MONITOR_DETERMINISTIC_V1"

    @property
    def apis_used(self) -> List[str]:
        return ["Exchange market orders, via ExecutionAgent.close_position"]

    @property
    def database_tables(self) -> List[str]:
        # NOT `positions` — that table is the browser's book and is replaced
        # wholesale by lib/portfolioStore.server.ts::saveBook. See db/schema.sql
        # SECTION 3b.
        return ["monitored_positions"]

    @property
    def metrics_reported(self) -> List[str]:
        return ["Open positions watched", "Closes by exit reason", "Unprotected fills detected"]

    @property
    def failure_recovery_strategy(self) -> str:
        return (
            "A failed close leaves the position tracked and retries on the next tick — it is NOT "
            "dropped from the watch list, because an untracked open position is the failure this "
            "agent exists to prevent. A restart reloads the watch list from monitored_positions "
            "via restore(); with no database that reload is empty and the agent says so at "
            "WARNING rather than starting up silently blank."
        )

    @property
    def health_status(self) -> str:
        return "Active"

    # ---------------- behaviour ----------------

    def attach_execution(self, execution_agent) -> None:
        """Wire the close path after construction (main.py builds both)."""
        self._execution = execution_agent

    @property
    def open_position_count(self) -> int:
        return len(self._open)

    # ------------------------------------------------------------------
    # Durability
    # ------------------------------------------------------------------

    def _watch_rows(self) -> List[Dict[str, Any]]:
        """The whole watch list as storable rows — pending approvals included.

        Pending rows matter as much as open ones. A restart between TAR_APPROVED
        and ORDER_FILLED would otherwise lose the approved stop, and the fill
        arriving afterwards would land in `_register_fill` with no match and be
        logged as an UNPROTECTED POSITION — a real, monitorable position
        reported as unmonitorable purely because of the restart.
        """
        rows: List[Dict[str, Any]] = []

        for tar_id, appr in self._pending.items():
            rows.append({
                "tar_id": tar_id,
                "status": "pending",
                "symbol": appr.get("symbol"),
                "tab": appr.get("tab"),
                "side": None,
                "qty": None,
                "entry_price": None,
                "stop_loss": appr.get("stop_loss"),
                "take_profit": appr.get("take_profit"),
                "peak_price": None,
                "worst_price": None,
                "opened_at": None,
                # A pending approval has no venue order yet — the stop is placed
                # on the FILL — so this is genuinely None rather than dropped.
                "stop_order_id": None,
                "tp_order_id": None,
                "strategy": appr.get("strategy"),
                "run_id": appr.get("run_id"),
                "entry_context": appr.get("entry_context"),
                # No fill has happened, so no fee has been paid and there is no
                # entry price to measure a risk distance from. Both are genuinely
                # None here rather than zero — a 0.0 entry fee would be read as
                # "this fill was free" by the close that nets it.
                "entry_fee": None,
                "initial_risk": None,
                "funding_rate": None,
            })

        for pos in self._open.values():
            rows.append({
                "tar_id": pos.tar_id,
                "status": "open",
                "symbol": pos.symbol,
                "tab": pos.tab,
                "side": pos.side,
                "qty": pos.qty,
                "entry_price": pos.entry_price,
                "stop_loss": pos.stop_loss,
                "take_profit": pos.take_profit,
                "peak_price": pos.peak_price,
                "worst_price": pos.worst_price,
                "opened_at": pos.opened_at,
                # WAS MISSING ENTIRELY, and `save_watch_list` binds by name from
                # `_FIELDS` — so `stop_order_id` was written as NULL on every
                # single row. The column existed, the schema comment explained
                # why it mattered, and nothing ever put a value in it.
                #
                # The consequence is the one that column was added to prevent: a
                # restart could not cancel the stop this process left resting at
                # the venue, and a reduce-only stop left on a flat account is an
                # order to OPEN a reversed position the next time price touches
                # it. `_cancel_resting_stop` had no id to work with.
                "stop_order_id": pos.stop_order_id,
                "tp_order_id": pos.tp_order_id,
                "strategy": pos.strategy,
                "run_id": pos.run_id,
                "entry_context": pos.entry_context,
                "entry_fee": pos.entry_fee,
                "initial_risk": pos.initial_risk,
                "funding_rate": pos.funding_rate,
            })

        return rows

    async def persist_watch_list(self) -> bool:
        """Mirror the current watch list to storage. Never raises.

        Called after every mutation. Awaited rather than fired into a background
        task on purpose: a task scheduled and not awaited can lose the race
        against the very crash this exists to survive, which would make the
        durability guarantee true only when it was not needed.
        """
        from backend.services.position_store import save_watch_list

        return await save_watch_list(self._watch_rows())

    def _persist_soon(self) -> None:
        """Persist from a SYNCHRONOUS caller, best-effort.

        Exists for exactly one caller: `tighten_stop`, which is sync and has nine
        tests plus a graph node depending on that signature. Making it async to
        get one awaited write would be a wide change to the most safety-critical
        method in the file.

        The compromise is stated honestly rather than hidden: this schedules the
        write on the running loop and returns immediately, so a crash in the
        microseconds before it lands leaves the OLD stop on disk. That old stop is
        always WIDER than the new one (tighten_stop is a one-way ratchet), so the
        failure mode is "restores with less protection than it had", never "more".
        Callers already in async context should await `persist_watch_list()`
        directly — `graphs/monitoring.py::_apply_modify` does.

        With no running loop (a sync unit test) this is a no-op. That is correct:
        there is no database in that context either.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.create_task(self.persist_watch_list())

    async def _replace_resting_stop(self, pos: "_Tracked") -> None:
        """Move the venue-side stop to `pos.stop_loss`. Cancel first, then place.

        A TIGHTENED STOP THAT IS NOT MOVED AT THE VENUE IS THE WORST OF BOTH.
        The operator is told the stop is now tighter, the in-process monitor
        enforces the tighter level, and the order actually resting at the exchange
        is still at the ORIGINAL level. If the process then dies, the position is
        protected at a level the operator was told it had moved away from — a
        larger loss than they believe is possible.

        Cancel-then-place, in that order and not the reverse: two live reduce-only
        stops on one position means the second one, after the first fires and
        flattens, becomes an order to OPEN the opposite position. A brief window
        with NO stop is recoverable; a duplicate that opens a reversed position is
        not.
        """
        if not _venue_backed(pos) or pos.stop_loss is None:
            return

        # ONE REPLACEMENT AT A TIME, PER POSITION. Without this lock two ticks
        # 20 ms apart interleave their cancel/place pairs, and the trailing stop
        # calls `tighten_stop` on EVERY new peak (F24):
        #
        #   A cancel(old) -> B cancel(old, already gone) -> A place(new1)
        #                 -> B place(new2) -> pos.stop_order_id = new2
        #
        # leaving new1 RESTING AT THE VENUE with nothing holding its id. A close
        # cannot cancel it and a restart cannot find it; on a hedge-mode account
        # it later opens a reversed position. Reproduced with three CRITICAL
        # "NO RESTING STOP" logs before this lock existed.
        lock = self._stop_locks.setdefault(pos.tar_id, asyncio.Lock())
        async with lock:
            # RE-READ THE LEVEL AFTER ACQUIRING. Callers coalesce onto one
            # in-flight replacement, so by the time this runs `pos.stop_loss`
            # may have tightened again — and the LATEST level is the one the
            # operator was told about and the one the in-process monitor is
            # enforcing. Using the level captured before the wait would place a
            # stop the system has already moved past.
            if pos.stop_loss is None:
                return
            await self._cancel_resting_stop(pos, "stop tightened")
            await self._place_resting_stop(pos)

    def _protective_id(self, kind: str, pos: "_Tracked") -> str:
        """A client id that is UNIQUE TO THIS PLACEMENT, not to the position.

        Every replacement used to reuse `sl_{tar_id}`, and the two venues break
        differently on that (F24):

          * **Bybit** requires `orderLinkId` to be unique across ALL orders
            ever, not just open ones. So the first tighten cancelled the old
            stop and had the new one REFUSED as a duplicate — leaving the
            position with no resting stop at all, which is the failure the
            resting stop exists to prevent.
          * **Binance** requires it to be unique among OPEN orders, so a racing
            replacement could place a second order that then outlived the id
            the monitor was holding.

        `<kind>_<18 hex of tar>_<run>_<nn>` stays inside Binance's 36-character
        limit and inside Bybit's, and still greps back to the position it
        protects.

        THE RUN TOKEN IS WHAT MAKES A RESTART SAFE, and the paragraph that used
        to stand here was WRONG about that. It said an in-memory counter
        restarting at 00 "is safe because the ids it would collide with were
        cancelled on the way down or are cancelled by `stop_order_id` on
        restore". Both of those can fail, and this module already treats one of
        them as CRITICAL and KEEPS the id precisely because it can:

            a tighten cancels the old stop and the cancel FAILS
            the process restarts
            the counter is 00 again, so the next stop for this position asks
            for an id the venue has already seen
            -> Bybit REFUSES it as a duplicate orderLinkId
            -> the position is left with NO exchange stop, which is the exact
               failure the resting stop exists to prevent

        `_RUN_TOKEN` is drawn once per process from `secrets`, so two runs
        cannot produce the same id for the same position however the counter
        resets. It costs four characters and removes the whole class.
        """
        n = self._protective_seq.get(pos.tar_id, 0) + 1
        self._protective_seq[pos.tar_id] = n
        return f"{kind}_{str(pos.tar_id)[:18]}_{_RUN_TOKEN}_{n % 100:02d}"

    def _replace_resting_stop_soon(self, pos: "_Tracked") -> None:
        """Schedule `_replace_resting_stop` from a SYNCHRONOUS caller.

        Same compromise as `_persist_soon`, and stated as plainly: `tighten_stop`
        is sync and widely depended on, so this returns immediately and the venue
        order moves a moment later. Until it does, the exchange still holds the
        OLDER, WIDER stop — which is less protection than the operator was just
        told they have, but never more. A failure is logged at CRITICAL by
        `_place_resting_stop`, so it does not pass silently.
        """
        if not _venue_backed(pos):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        # COALESCE. The trail tightens on every new peak, so a fast move used to
        # queue a replacement per tick; each one is a cancel and a place against
        # the venue's rate budget, and they raced (F24). One in flight is enough
        # — it re-reads `pos.stop_loss` after taking the lock, so it carries the
        # newest level rather than the one that scheduled it.
        # ...BUT A REQUEST THAT ARRIVES MID-FLIGHT MUST NOT BE DROPPED.
        #
        # Coalescing alone lost the tightest stop. The in-flight replacement
        # re-reads `pos.stop_loss` when it takes the lock, which covers a
        # tighten arriving BEFORE that moment — and a tighten arriving AFTER
        # it, while the cancel/place pair is at the venue, simply returned
        # here. The exchange was then left holding a LOOSER stop than the one
        # the monitor believes it has.
        #
        # In-process that is invisible, because `_check_price` enforces the
        # tighter level on every tick. It matters exactly when the resting stop
        # matters: if this process dies, the venue executes the stale, wider
        # level — which is the window the resting stop exists to close, so
        # losing the update there defeats the feature.
        #
        # Trailing edge: mark it dirty, and re-run once when the in-flight
        # attempt finishes. One extra pass, never a queue per tick.
        if pos.tar_id in self._stop_replacing:
            self._stop_dirty.add(pos.tar_id)
            return
        self._stop_replacing.add(pos.tar_id)

        async def _run() -> None:
            try:
                await self._replace_resting_stop(pos)
                # Re-read in a loop rather than once: the venue call is slow
                # enough that a fast trail can tighten again while the retry
                # itself is running. Bounded by `_MAX_STOP_REPLACE_PASSES` so a
                # pathological trail cannot spin against the rate budget.
                for _ in range(_MAX_STOP_REPLACE_PASSES):
                    if pos.tar_id not in self._stop_dirty:
                        break
                    self._stop_dirty.discard(pos.tar_id)
                    logger.debug(
                        "%s: a tighten arrived during the stop replacement; "
                        "running once more so the venue holds the newest level.",
                        pos.symbol,
                    )
                    await self._replace_resting_stop(pos)
            finally:
                self._stop_dirty.discard(pos.tar_id)
                self._stop_replacing.discard(pos.tar_id)

        task = loop.create_task(_run())
        # KEEP A REFERENCE. A bare `create_task` is only weakly held by the loop
        # and can be garbage-collected mid-flight, which would abandon a
        # cancel/place pair halfway and leave exactly the orphan this fixes.
        self._stop_tasks.add(task)
        task.add_done_callback(self._stop_tasks.discard)

    async def restore(self) -> int:
        """Reload the watch list at startup. Returns how many positions resumed.

        WHAT THIS DOES NOT CLAIM: nothing was watching while the process was
        down. Restoring means the stop is enforced again from the next tick
        onward, not that it was enforced during the outage. Price may already be
        far through it, in which case the first tick closes at whatever the
        market is now — which is exactly what a stop-out after a gap looks like,
        and is reported as `stop-loss` because that is what it is.

        Safe to call on a live agent: restored entries never overwrite something
        already tracked in memory, so a restore racing a live fill cannot revert
        that fill's position to a stale snapshot.
        """
        from backend.services.position_store import load_watch_list

        rows = await load_watch_list()
        if not rows:
            return 0

        resumed = 0
        pending = 0
        for row in rows:
            tar_id = row["tar_id"]

            if row["status"] == "pending":
                if tar_id not in self._pending and tar_id not in self._open:
                    self._pending[tar_id] = {
                        "stop_loss": row["stop_loss"],
                        "take_profit": row["take_profit"],
                        "tab": row["tab"],
                        "symbol": row["symbol"],
                        "strategy": row.get("strategy"),
                        "run_id": row.get("run_id"),
                        "entry_context": row.get("entry_context"),
                        # A RESTORED PENDING MUST BE ABLE TO EXPIRE.
                        #
                        # `_expire_stale_pending` filters on `approved_at`, and
                        # this row never carried one -- the DB column is the
                        # watch row, not the approval -- so the filter's `and`
                        # short-circuited and a restored approval was
                        # IMMORTAL. It was then re-persisted and re-restored on
                        # every boot, and `may_open_new_position` counts it, so
                        # one approval that never filled could occupy the
                        # single allowed slot forever.
                        #
                        # Stamped with NOW rather than a guessed original time:
                        # the real approval time is not recorded anywhere, and
                        # inventing one would either expire it instantly or
                        # never. Now means "this gets one more TTL to fill,
                        # measured from when we noticed it" -- which is the
                        # honest reading of a restart.
                        "approved_at": time.time(),
                    }
                    pending += 1
                continue

            if tar_id in self._open:
                continue

            # A stored open position with no stop cannot be enforced. It is
            # loaded anyway and flagged CRITICAL rather than dropped: an open
            # position nobody is tracking is worse than one tracked without a
            # level, and dropping it would hide it from every dashboard too.
            if row["stop_loss"] is None:
                logger.critical(
                    "Restored position %s (%s) has NO stop-loss on record. It is being "
                    "tracked so it stays visible, but no level can be enforced — close it "
                    "manually or set a stop.",
                    tar_id, row["symbol"],
                )

            self._open[tar_id] = _Tracked(
                tar_id=tar_id,
                symbol=row["symbol"],
                side=row["side"],
                tab=row["tab"],
                qty=row["qty"],
                entry_price=row["entry_price"],
                stop_loss=row["stop_loss"],
                take_profit=row["take_profit"],
                opened_at=row["opened_at"] or datetime.datetime.utcnow(),
                # Falls back to the entry price, not to 0 or None. peak_price
                # feeds tighten_stop's "would this fire immediately?" guard, and
                # a None there would disable that guard on every restored
                # position. The entry is the one value guaranteed to have been
                # reached, so it is the honest conservative floor.
                peak_price=row["peak_price"] if row["peak_price"] is not None else row["entry_price"],
                # Same fallback and the same reasoning as peak_price: the entry is
                # the one price guaranteed to have been touched, so it is the
                # honest floor for an excursion we have no record of.
                worst_price=(
                    row.get("worst_price") if row.get("worst_price") is not None
                    else row["entry_price"]
                ),
                # Restored so a close after a restart can CANCEL the stop this
                # process left resting at the venue. An orphaned stop is an order
                # to open the opposite position the next time price touches it.
                stop_order_id=row.get("stop_order_id"),
                tp_order_id=row.get("tp_order_id"),
                # Restored so a position that opened before a restart still
                # attributes its eventual close to the strategy that chose it.
                # Dropping them here would reopen the learning-loop gap one
                # restart at a time.
                strategy=row.get("strategy"),
                run_id=row.get("run_id"),
                entry_context=row.get("entry_context"),
                # Restored so the eventual close still nets the ENTRY fee, not
                # just the exit's. Losing it across a restart would report the
                # round trip as cheaper than it was, in the flattering direction.
                entry_fee=row.get("entry_fee"),
                # Restored so the trailing stop keeps its scale. A position
                # opened before this column existed restores with None, and
                # `_apply_trailing_stop` then leaves it on the fixed stop and
                # target it already had — degraded, but never less protected.
                initial_risk=row.get("initial_risk"),
                # Restored so a position held across a restart is still charged
                # for the settlements it lived through. Losing it would report a
                # multi-day hold as free, in the flattering direction.
                funding_rate=row.get("funding_rate"),
            )
            resumed += 1

        # F65: a restored pending row may be months old. A restart between
        # approval and fill is exactly how one gets there, and a restored
        # stale approval would attach its stop to an unrelated later fill.
        self._expire_stale_pending()
        pending = len(self._pending)

        if resumed or pending:
            logger.warning(
                "Restored %d open position(s) and %d pending approval(s) from storage. "
                "NOTHING enforced these stops while this process was down — the first tick "
                "for each symbol will act on the CURRENT price, which may already be through "
                "the stop.",
                resumed, pending,
            )
            self.record_decision(
                "watch-list-restored",
                f"Resumed monitoring {resumed} position(s) and {pending} pending approval(s) after a restart.",
                {"resumed": resumed, "pending": pending},
                acted=True,
            )

        return resumed

    # ------------------------------------------------------------------
    # Phase 30 / spec Section 13 — read and modify, for the monitoring graph
    # ------------------------------------------------------------------

    @staticmethod
    def _excursions(pos: "_Tracked") -> Tuple[Optional[float], Optional[float]]:
        """(MFE, MAE) in units of INITIAL risk, or (None, None) if unmeasurable.

        WHAT THESE ANSWER THAT A TRADE LOG CANNOT
        -----------------------------------------
        A closed trade records entry and exit. It does not record the PATH, and
        without the path two questions are unanswerable from history:

          * Would a TRAILING stop have beaten a fixed target? A trail sits at
            `peak - TRAILING_STOP_R()`, so the answer depends entirely on where the
            peak was. Replaying a trail against five days of real fills was
            impossible for exactly this reason.
          * Was the stop too TIGHT? A trade that dipped to -0.9R and then reached
            its target is evidence the stop was nearly right. Many of them is
            evidence it is converting winners into losers.

        MEASURED IN R, not percent or price, so they are comparable across
        instruments and volatility regimes — the same reason the trail itself is
        in R. `initial_risk` is the denominator because it is fixed at entry;
        using the CURRENT stop would make the scale move whenever the stop did.

        BOTH ARE None WHEN `initial_risk` IS UNKNOWN, never 0.0. A zero MFE is a
        real and rare fact — a trade that never went a single tick into profit —
        and it must not be confused with "not measured" (invariant 6).

        MAE is returned as a POSITIVE magnitude of adverse movement: 0.9 means it
        went 0.9R against the position. Signing it would invite the sign being
        applied twice by a reader who assumed it was already negative.
        """
        if not pos.initial_risk or pos.initial_risk <= 0 or pos.entry_price is None:
            return None, None
        d = 1.0 if pos.side == "buy" else -1.0
        mfe = mae = None
        if pos.peak_price is not None:
            mfe = ((pos.peak_price - pos.entry_price) * d) / pos.initial_risk
        if pos.worst_price is not None:
            mae = ((pos.entry_price - pos.worst_price) * d) / pos.initial_risk
        # Clamped at zero: an excursion cannot be negative in its own direction.
        # A peak below entry means price never went favourable at all, which is
        # MFE 0, not a negative "favourable" excursion.
        return (
            round(max(0.0, mfe), 6) if mfe is not None else None,
            round(max(0.0, mae), 6) if mae is not None else None,
        )

    async def _persist_closed_trade(
        self, pos: "_Tracked", exit_price: float, realized: float, reason: str,
        qty: Optional[float] = None, fee: Optional["FeeResult"] = None,
        funding: Optional[float] = None,
    ) -> Optional[str]:
        """Record the completed round trip, WITH its realized P&L. Never raises.

        `qty` overrides the position's quantity for a PARTIAL close (scale-out): the
        row must record the quantity actually closed, not the whole position, or the
        P&L reconstruction would pair the wrong size. Defaults to the full position.

        The row's `side` is the EXIT side, not the entry side, because that is
        what actually happened at this moment — a long closing is a sell. The
        entry leg is already in the table from `execution_agent._persist_trade`,
        so recording the exit as another buy would make the log read as two
        opens.

        A failure here is logged and swallowed: the position IS closed and the
        money has already moved. Raising would leave the caller believing the
        close failed and retrying an exit for a position that is already flat —
        the exact double-exit the persist-before-publish ordering above exists to
        prevent.
        """
        import uuid

        from backend.core.db import get_db_pool

        pool = get_db_pool()
        if pool is None:
            logger.error(
                "Closed %s with realized %+.2f but did NOT persist it: no database "
                "pool. The P&L dashboard and win rate will not include this trade.",
                pos.symbol, realized,
            )
            return

        exit_side = "sell" if pos.side == "buy" else "buy"
        row_qty = qty if qty is not None else pos.qty
        try:
            # THE ROW ID IS RETURNED, because the reflection's foreign key
            # points at `trades.id` and the event carried the TAR id instead
            # (F88). A `manual-<hex>` TAR is not in `trades` at all, so every
            # reflection on a manual trade was rejected by the FK and lost —
            # logged at ERROR and swallowed.
            closing_row_id = str(uuid.uuid4())
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO trades
                        (id, ts, tab, symbol, side, qty, price, pnl, origin_tag, note,
                         strategy, run_id, entry_context, fee, fee_measured, funding,
                          mfe_r, mae_r, exchange_order_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
                            $17, $18, $19)
                    """,
                    closing_row_id, datetime.datetime.utcnow(), pos.tab,
                    pos.symbol, exit_side, row_qty, exit_price, realized,
                    "agent-close",
                    f"closed by {reason} from entry {pos.entry_price:.8g}"
                    + (f". Exit evidence: {pos.exit_evidence}"
                       if getattr(pos, "exit_evidence", None) else ""),
                    # THE ROW THE LEARNING LOOP READS. `strategy_performance`
                    # selects closed trades carrying a strategy; before this the
                    # close was the only row with a pnl and the only row WITHOUT
                    # a strategy, so that query could never return anything.
                    #
                    # None stays None — a manually tracked position genuinely has
                    # no strategy, and inventing one would attribute a human's
                    # outcome to an algorithm that never chose it.
                    pos.strategy, pos.run_id, pos.entry_context,
                    # THIS LEG's fee only. `pnl` above is already net of BOTH
                    # legs, so summing the `fee` column across a round trip gives
                    # the total cost without double-counting it into the P&L —
                    # the two columns answer different questions and must not be
                    # combined by a later reader expecting one to include the
                    # other.
                    fee.cost if fee is not None else None,
                    fee.measured if fee is not None else None,
                    # SIGNED, and already included in `pnl` above. Stored
                    # separately so the cost of HOLDING can be told apart from
                    # the cost of TRADING — a strategy that is profitable per
                    # trade but bleeds funding on long holds looks identical to
                    # one that is simply losing, unless the two are split.
                    funding,
                    # THE PATH, not just the endpoints. On a PARTIAL close these
                    # are the excursions SO FAR; the final close carries the
                    # position's whole life. That difference is deliberate and
                    # useful — comparing the two shows how much further a runner
                    # travelled after the scale-out, which is precisely the
                    # question the partial-vs-trail decision turns on.
                    *self._excursions(pos),
                    getattr(exit_price, "order_id", None),
                )
            return closing_row_id
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Failed to persist the closing trade for %s (realized %+.2f): %s",
                pos.symbol, realized, exc,
            )
            # None, not the id: nothing was written, so the reflection has no
            # row to attach to and must say so rather than target a phantom.
            return None

    async def _arm_resting_stop_if_adverse(self, pos: "_Tracked", price: float) -> None:
        """Place the venue stop once the position has moved against us. Never raises.

        THE OPERATOR'S ARRANGEMENT, made concrete: only the take-profit rests at
        entry, and the stop-loss order appears at the exchange the moment the
        trade starts going wrong. A winning position never spends the API call; a
        losing one is protected long before the stop could be reached.

        IDEMPOTENT. `stop_order_id` being set means a stop is already resting, so
        this does nothing on every subsequent tick. Without that check a losing
        position would place a new stop on every price update — dozens of live
        reduce-only orders, and after the first one fires the rest become orders
        to OPEN the opposite position.

        Measured against `mae_r`, the adverse excursion the monitor already
        tracks, so this needs no new measurement and inherits its direction
        handling — a short arms when price rises, a long when it falls.
        """
        if RESTING_STOP_MODE() != "on_adverse":
            return
        if not _venue_backed(pos) or pos.stop_order_id is not None:
            return
        if pos.stop_loss is None:
            return

        _, mae = self._excursions(pos)
        if mae is None or mae < RESTING_STOP_ARM_R():
            return

        logger.warning(
            "%s has moved %.2fR against us and has no resting stop. Placing one at "
            "the venue now (RESTING_STOP_MODE()=on_adverse).",
            pos.symbol, mae,
        )
        await self._place_resting_stop(pos)
        self._persist_soon()

    async def _capture_funding_rate(self, pos: "_Tracked") -> None:
        """Record the funding rate in force at entry. Best-effort, never raises.

        REAL POSITIONS ONLY, and the reason is the same one that keeps the resting
        stop off the paper path: a paper fill has no venue order behind it, so
        reaching the exchange for it makes a SIMULATED book depend on live network
        I/O. That is a dependency the simulation should not have — it fails
        differently, it is slower, and it makes the paper path untestable without
        a network.

        A paper position is still CHARGED funding. It just uses the venue baseline
        rate rather than the live one, and `services/funding` says so in its own
        detail string, so the estimate is never dressed up as a measurement
        (invariant 6). The difference between the baseline and the live rate is a
        modelling error in a simulation; omitting funding entirely — which is what
        happened before — was a systematic overstatement of every long hold.

        Leaves `funding_rate` as None on any failure rather than substituting a
        number, for the same reason.
        """
        if not _venue_backed(pos):
            return
        try:
            from backend.services.venue import get_venue

            rate = await get_venue().funding_rate(pos.symbol)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not capture the funding rate for %s (%s). Funding on this "
                "position will be estimated from the venue baseline.",
                pos.symbol, exc,
            )
            return
        if rate is not None:
            pos.funding_rate = rate

    async def _place_resting_stop(self, pos: "_Tracked") -> None:
        """Put the stop-loss ON THE EXCHANGE for a real position.

        THIS CLOSES THE GAP CLAUDE.md HAS ALWAYS NAMED. Every stop in this system
        was enforced by `_check_price` reacting to ticks IN THIS PROCESS. That
        works while the process is alive and does nothing whatsoever while it is
        not: a crash, a deploy, an OOM or a restart left a real position open with
        no stop anywhere in the world. Restoring the watch list narrowed the window
        from "forever, silently" to "the length of the restart" — only an order
        resting at the venue closes it, because the venue keeps working when we do
        not.

        PAPER POSITIONS GET NOTHING, and that is correct rather than an omission:
        there is no venue order behind a simulated fill, so there is nothing to
        rest. The in-process monitor is the whole mechanism there and always was.

        A FAILURE HERE DOES NOT CLOSE OR REJECT THE POSITION. The position is
        already open and the money has already moved; refusing to track it would
        leave it open AND unwatched, which is strictly worse. It is logged at
        CRITICAL because the operator is now relying on this process staying up.
        """
        if not _venue_backed(pos) or pos.stop_loss is None:
            return

        venue = _venue_for(pos)
        if not venue.has_credentials():
            return

        # The EXIT side: a long is closed by selling.
        exit_side = "sell" if pos.side == "buy" else "buy"
        result = await venue.place_stop_loss(
            symbol=pos.symbol,
            side=exit_side,
            qty=pos.qty,
            stop_price=pos.stop_loss,
            client_order_id=self._protective_id("sl", pos),
        )

        if result.ok:
            pos.stop_order_id = result.order_id

            # THE QUANTITY IS CHECKED, NOT ASSUMED.
            #
            # A venue can accept a reduce-only stop for LESS than the position
            # — a step-size trim, a partial reduction that already happened, a
            # stale size. `result.ok` is true either way, and the uncovered
            # remainder then has NO venue-side protection while the system
            # reports the position as protected. That is the review's point:
            # do not label it protected until the venue confirms the order AND
            # its quantity.
            covered = _resting_qty(result, pos.qty)
            if covered is not None and covered < pos.qty * PROTECTION_QTY_TOLERANCE:
                pos.protection = PROTECTION_PARTIAL
                pos.protected_qty = covered
                logger.critical(
                    "PARTIAL RESTING STOP for %s: the venue accepted %.8g of %.8g "
                    "(order %s). The uncovered %.8g has NO exchange-side protection "
                    "and relies entirely on this process staying up.",
                    pos.symbol, covered, pos.qty, result.order_id, pos.qty - covered,
                )
            else:
                pos.protection = PROTECTION_VENUE
                pos.protected_qty = covered if covered is not None else pos.qty
                logger.warning(
                    "Resting stop placed at %s for %s %s @ %s (order %s). The position is now "
                    "protected even if this process stops.",
                    venue.id, pos.symbol, pos.qty, pos.stop_loss, result.order_id,
                )
        elif not getattr(venue, "supports_resting_orders", True):
            # A VENUE THAT CANNOT REST ORDERS AT ALL IS A LIMITATION, NOT A FAULT,
            # and logging it CRITICAL on every fill is how an alert stops being
            # read. Binance's futures TESTNET refuses every conditional type on
            # `/fapi/v1/order` with -4120 "use the Algo Order API endpoints
            # instead", while `exchangeInfo` advertises them — see
            # `services/binance_testnet` for the six shapes that were tried.
            #
            # IT IS ONLY EVER THE MIRROR THAT LANDS HERE. A real `Venue` has no
            # such attribute, so `getattr(..., True)` keeps the CRITICAL below
            # for every real-money position, which is the half that matters.
            pos.stop_order_id = None
            # BY DESIGN, not a failure — named so it cannot be confused with
            # the real-money case below.
            pos.protection = PROTECTION_IN_PROCESS
            pos.protected_qty = 0.0
            logger.info(
                "%s cannot rest a stop (%s). %s's stop is enforced in-process on every "
                "tick, exactly as an unmirrored paper position's is — the mirror is no "
                "less protected than paper, it just cannot add venue-side protection.",
                venue.id, result.error, pos.symbol,
            )
        else:
            pos.stop_order_id = None
            # REAL MONEY, AND THE VENUE REFUSED. The one state that must never
            # be read as "protected" — and the one `stop_order_id is None`
            # could not distinguish from the two benign cases above.
            pos.protection = PROTECTION_UNPROTECTED
            pos.protected_qty = 0.0
            logger.critical(
                "NO RESTING STOP AT THE VENUE for %s (%s): %s. The in-process monitor is the "
                "ONLY thing enforcing this stop, so a crash or restart leaves this REAL "
                "position unprotected until the process returns.",
                pos.symbol, pos.tar_id, result.error,
            )

    async def _cancel_resting_stop(self, pos: "_Tracked", reason: str) -> None:
        """Remove the venue-side stop once the position it protected is gone.

        A stop left resting after its position closes is an order to OPEN the
        opposite position the next time price touches that level. Cancelling is
        therefore not tidy-up, it is the second half of the close.
        """
        if not pos.stop_order_id:
            return

        venue = _venue_for(pos)
        ok = await venue.cancel_order(pos.stop_order_id, pos.symbol)
        if ok:
            pos.stop_order_id = None
        else:
            logger.critical(
                "COULD NOT CANCEL the resting stop %s for %s after %s. It may still be live at "
                "%s, where it would OPEN an opposite position if price reaches it. Cancel it "
                "manually.",
                pos.stop_order_id, pos.symbol, reason, venue.id,
            )

    async def _place_resting_tp(self, pos: "_Tracked") -> None:
        """Put the take-profit ON THE EXCHANGE for a real position, beside the stop.

        The mirror of `_place_resting_stop`. It captures the UPSIDE while the
        process is down: a favourable move that reaches the target during a restart
        is otherwise simply missed, the position rides back through it, and the
        monitor returns to a smaller or negative unrealised. A resting TP makes the
        target as durable as the stop.

        PAPER GETS NOTHING (no venue order behind a simulated fill), and a position
        with no `take_profit` gets nothing — some entries are stop-only.

        A FAILURE HERE DOES NOT CLOSE OR REJECT THE POSITION, and is only a WARNING
        rather than the stop's CRITICAL: an unprotected DOWNSIDE is a loss that can
        run, but a missed target is only an upside not captured while the process is
        down — the in-process monitor still takes it the moment the process is
        alive. The stop is the safety-critical leg; this is the profit leg.
        """
        if not _venue_backed(pos) or pos.take_profit is None:
            return
        if LET_WINNERS_RUN():
            # No ceiling in this mode — a resting take-profit would be one.
            logger.info(
                "LET_WINNERS_RUN is on: no resting take-profit for %s; the trailing "
                "stop is the exit.", pos.symbol,
            )
            return

        venue = _venue_for(pos)
        if not venue.has_credentials():
            return

        # THE VENUE COPY MUST SIT WHERE THIS MONITOR WOULD ACTUALLY ACT, NOT AT
        # THE ATR TARGET. This was a REAL-vs-PAPER divergence, and it only bit
        # real money.
        #
        # `pos.take_profit` is the Risk Gateway's 5x-ATR target. But since
        # PROFIT_TARGET_PCT() became the default exit, the in-process monitor
        # closes at a FIXED PERCENTAGE instead, and that is much nearer. Measured
        # on a live 3x SOL/USDT short: entry 121.37, the 2%-of-margin target is a
        # 0.667% move -> 120.56, while the ATR target sat at 116.96 — 5.4x
        # further away.
        #
        # So on paper the position closed at 120.56, and a real one would too
        # WHILE THIS PROCESS IS ALIVE. But the resting order — the whole point of
        # which is the window when it is NOT alive — sat at 116.96. A real trade
        # that reached its target during a deploy or a restart would sail through
        # it and ride back, while the paper book booked the win. Same settings,
        # same symbol, different outcome, and only on real money.
        #
        # `_effective_target` takes whichever level the monitor would reach
        # FIRST, so the exchange enforces the same exit this process would.
        target = self._effective_target(pos)

        exit_side = "sell" if pos.side == "buy" else "buy"
        result = await venue.place_take_profit(
            symbol=pos.symbol,
            side=exit_side,
            qty=pos.qty,
            take_profit_price=target,
            client_order_id=self._protective_id("tp", pos),
        )

        if result.ok:
            pos.tp_order_id = result.order_id
            from backend.services.exit_orders import take_profit_order_type

            # The same rule the venue used to choose the order: demo/testnet ->
            # limit by default, mainnet -> trigger-market by default.
            pos.tp_is_limit = take_profit_order_type(
                real=not getattr(venue, "testnet", False)
            ) == "limit"
            logger.info(
                "Resting take-profit placed at %s for %s %s @ %s (order %s). The target is "
                "now captured even if this process stops.",
                venue.id, pos.symbol, pos.qty, target, result.order_id,
            )
        else:
            pos.tp_order_id = None
            logger.warning(
                "No resting take-profit at the venue for %s (%s): %s. The stop still rests; "
                "only the upside target waits on this process being alive.",
                pos.symbol, pos.tar_id, result.error,
            )

    async def _cancel_resting_tp(self, pos: "_Tracked", reason: str) -> None:
        """Remove the venue-side take-profit once its position is gone.

        Same reasoning as `_cancel_resting_stop`: a reduce-only order left resting
        on a now-flat account is clutter that a reconcile would flag, so cancelling
        is the second half of the close. It is reduce-only so it cannot reverse the
        position, but a stale order must not be left behind.
        """
        if not pos.tp_order_id:
            return

        venue = _venue_for(pos)
        ok = await venue.cancel_order(pos.tp_order_id, pos.symbol)
        if ok:
            pos.tp_order_id = None
        else:
            logger.warning(
                "Could not cancel the resting take-profit %s for %s after %s. It is "
                "reduce-only so it cannot reverse the position, but cancel it manually at "
                "%s to keep the venue's open-order list clean.",
                pos.tp_order_id, pos.symbol, reason, venue.id,
            )

    async def track_manual_position(
        self,
        *,
        symbol: str,
        side: str,
        qty: float,
        entry_price: float,
        stop_loss: float,
        take_profit: Optional[float] = None,
        tab: str = "paper",
    ) -> str:
        """Watch a position the OPERATOR opened by hand. Returns its tracking id.

        WHY THIS IS A PUBLIC METHOD AND NOT A PAIR OF BUS EVENTS
        --------------------------------------------------------
        The obvious way to register a manual trade is to publish TAR_APPROVED and
        ORDER_FILLED, so it travels the same path as an agent trade. That was
        tried and it is wrong on three counts, each found by running it:

          1. `ExecutionAgent` also subscribes to TAR_APPROVED, so publishing one
             makes the AGENT'S EXECUTOR place a second (simulated) order for a
             trade the operator has already booked.
          2. Its own ORDER_FILLED then consumes the pending entry, and a
             hand-published second fill arrives for a `tar_id` that is no longer
             pending — logged, correctly, as an UNPROTECTED POSITION. A false
             alarm on every manual trade is how a real one stops being read.
          3. `ExecutionAgent` compares `tar.direction` against the literal
             "LONG", so the case of a hand-built event silently decides whether
             the order is a buy or a sell.

        More fundamentally, a TAR is an AGENT artifact: it means the Supervisor
        proposed and the CRO approved. Synthesising one for a human's click would
        put a fabricated approval in the audit trail for a decision no agent made.
        CLAUDE.md invariant 1 keeps the operator plane outside the agent plane;
        this method is that boundary, and the `tar_id` it mints is prefixed
        `manual-` so nothing downstream can mistake it for a CRO approval.

        WHAT IT DOES NOT RELAX. The position is watched by exactly the same
        `_check_price` loop as an agent position, the stop can still only ever be
        TIGHTENED, and it is persisted to the same watch list so a restart
        restores it.
        """
        import uuid as _uuid

        # THE STOP SIDE IS CHECKED HERE, BECAUSE NOWHERE ELSE WAS (#22).
        #
        # Both request models carry a validator for this and neither has ever
        # run — see `stop_side_fault`. This is the first point where the entry
        # price certainly exists.
        #
        # IT RECORDS RATHER THAN REFUSES. By the time an exchange-routed manual
        # trade reaches here the position is already open and the money has
        # moved; refusing to track it would leave it open AND unwatched, which
        # is the same trade-off a refused resting stop makes and resolves the
        # same way. The caller that can still refuse — the paper route, which
        # knows the fill price before it writes anything — calls
        # `stop_side_fault` itself and never gets this far.
        fault = stop_side_fault(side, entry_price, stop_loss)

        tar_id = f"manual-{_uuid.uuid4().hex[:12]}"
        self._open[tar_id] = _Tracked(
            tar_id=tar_id,
            symbol=symbol,
            side=side,
            tab=tab,
            qty=qty,
            entry_price=entry_price,
            stop_loss=stop_loss,
            take_profit=take_profit,
            opened_at=datetime.datetime.utcnow(),
            # Seeded at entry, exactly as `_register_fill` does. A None peak
            # would make the first tick look like an unbounded excursion.
            peak_price=entry_price,
            worst_price=entry_price,
        )
        if fault:
            # NOT "protected". The vocabulary exists precisely so a position
            # whose stop cannot work is not rendered beside one whose stop the
            # venue is holding.
            self._open[tar_id].protection = PROTECTION_UNPROTECTED
            self._open[tar_id].protected_qty = 0.0
            logger.critical(
                "MANUAL %s %s is tracked with an UNUSABLE STOP: %s. The position is "
                "watched, but this level is not protection — fix it with a tighten "
                "or close the position by hand.",
                side, symbol, fault,
            )
        logger.info(
            "Monitoring MANUAL %s %s %s from %s (stop %s, target %s). %d position(s) watched.",
            side, qty, symbol, entry_price, stop_loss, take_profit, len(self._open),
        )
        self.record_decision(
            "manual-position-tracked",
            f"{symbol} opened by the operator; stop {stop_loss} is now enforced.",
            {"tarId": tar_id, "entryPrice": entry_price, "stopLoss": stop_loss},
            acted=True,
        )
        await self.persist_watch_list()
        return tar_id

    async def clear_all(self, reason: str) -> bool:
        """Forget every watched position, in memory AND in storage.

        FOR AN OPERATOR RESET ONLY. This does NOT close anything — it stops
        watching. On the paper book that is exactly right: the reset is throwing
        the whole book away, so there is nothing left to protect. On a real book
        it would be the worst possible action, leaving a live position open at the
        venue with nothing enforcing its stop, which is why the only caller
        (`api/admin.reset_paper`) refuses to run while `LIVE_TRADING` is on.

        Pending approvals are cleared too. A TAR whose fill has not arrived yet
        would otherwise open a position into a book that no longer expects it, and
        be logged as UNPROTECTED for a position the operator believes they deleted.

        Returns whether the empty list reached storage. False means memory is
        clear but `monitored_positions` still holds rows — a restart would then
        resurrect them, so the caller should say so rather than report success.
        """
        count = len(self._open)
        self._open.clear()
        self._pending.clear()
        self._closing.clear()
        logger.warning("Position monitor cleared: %s watched position(s) dropped (%s).", count, reason)
        return await self.persist_watch_list()

    async def close_tracked(
        self, symbol: str, reason: str, price: Optional[float] = None,
        tab: Optional[str] = None, evidence: Optional[str] = None,
    ) -> Optional[float]:
        """Close a WATCHED position through the full close sequence. For the
        execution service's thesis-invalidated exits.

        WHY THIS EXISTS: `execution_service._close` called
        `ExecutionAgent.close_position` directly. That places the order and
        settles the paper book, and it does NOTHING ELSE — every other step of a
        close lives in `_close` here:

            the closed-trade row (the ONLY row that carries a realized pnl)
            the watch row's deletion
            cancelling the resting stop and take-profit at the venue
            POSITION_CLOSED, which is what drives reflection and learning
            the Telegram close alert, which subscribes to that same event

        So a graph-driven exit left a stale row in `monitored_positions` for a
        position that no longer existed. Reproduced: a closed paper book position
        with one stale monitored position and zero POSITION_CLOSED events. The
        stale row is not inert — `may_open_new_position` counts it, so the exit
        the graph took to free the slot did not free it, and the trade produced
        no lesson because nothing told the reflection agent it had ended.

        Returns the fill price, or None if the position is not watched here or
        the close did not complete. **None means NOT CLOSED** and the caller must
        treat it as retryable — `_close` deliberately keeps a position under
        watch when its fill fails.

        `price` is the price the caller decided against, passed through to
        `_close` as the simulated fill (see `close_position`'s `observed_price`).
        It falls back to `market_data.get_price`, and refuses rather than
        inventing one.
        """
        base = str(symbol).split(":")[0].upper()
        pos = next(
            (p for p in self._open.values()
              if str(p.symbol).split(":")[0].upper() == base
              and (tab is None or p.tab == tab)),
            None,
        )
        if pos is None:
            return None

        trigger = float(price) if (price or 0) > 0 else 0.0
        if trigger <= 0:
            # `market_data.get_price` reads all three caches (agent socket,
            # dashboard socket, polled ccxt) and refuses a stale tick rather than
            # handing back a minutes-old price.
            from backend.services.market_data import get_price

            try:
                trigger = float(get_price(pos.symbol) or 0.0)
            except Exception:  # noqa: BLE001 - a price lookup must not raise here
                trigger = 0.0
        if not trigger or trigger <= 0:
            # Invariant 6. A close needs a price to book a realized P&L against,
            # and a fabricated one would be recorded as the trade's result.
            logger.error(
                "Cannot close %s (%s): no observed price. The position remains open and "
                "under watch.",
                pos.symbol, reason,
            )
            return None

        before = pos.tar_id in self._open
        # Recorded on the closing row and carried on POSITION_CLOSED, so the
        # reflection — and a human — can see what the panel believed when it
        # chose to exit. Cleared if the close fails, so a later stop-out of the
        # same position is not mislabelled with a stale judgement.
        pos.exit_evidence = (evidence or "").strip()[:1000] or None
        fill = await self._close(pos, float(trigger), reason)
        if pos.tar_id in self._open:
            pos.exit_evidence = None
        # `_close` keeps the position tracked when the fill fails, so its
        # departure from `_open` is the signal that the close completed. Reading
        # a return value would be nicer; `_close` returns None either way and is
        # called from the tick loop, where a return nobody reads is the honest
        # signature.
        if before and pos.tar_id not in self._open:
            return float(fill) if fill is not None else None
        return None

    def snapshot_open(self) -> List[Dict[str, Any]]:
        """Plain-dict view of every watched position.

        THIS AGENT IS THE SINGLE SOURCE OF TRUTH ON WHAT IS OPEN, and the
        monitoring graph reads through here rather than keeping its own book. Two
        books would disagree after a restart, and the one that must be right is the
        one enforcing the stop.

        Returns copies, not `_Tracked` objects: a caller holding a reference could
        otherwise assign `pos.stop_loss` directly and bypass `tighten_stop`'s
        widen-refusal, which is the one rule in this phase that must not be
        bypassable.
        """
        out: List[Dict[str, Any]] = []
        for pos in self._open.values():
            out.append({
                "tarId": pos.tar_id,
                "symbol": pos.symbol,
                "side": pos.side,
                "tab": pos.tab,
                "qty": pos.qty,
                "entryPrice": pos.entry_price,
                "stopLoss": pos.stop_loss,
                # WHAT IS ACTUALLY ENFORCING THAT STOP. Rendering the level
                # alone let three different outcomes read as "protected": a
                # venue order, an in-process-only design, and a real position
                # whose stop the exchange REFUSED.
                "protection": pos.protection or PROTECTION_IN_PROCESS,
                "protectedQty": pos.protected_qty or 0.0,
                "takeProfit": pos.take_profit,
                "openedAtTs": self._epoch_seconds(pos.opened_at),
                "peakPrice": pos.peak_price,
                "worstPrice": pos.worst_price,
                # Live excursion, so an operator can see how far a position has
                # travelled in each direction without waiting for it to close.
                "mfeR": self._excursions(pos)[0],
                "maeR": self._excursions(pos)[1],
            })
        return out

    def tighten_stop(self, tar_id: str, new_stop: float) -> Tuple[bool, str]:
        """Move a stop CLOSER to price. Refuses to move it further away.

        THE MOST IMPORTANT RULE IN PHASE 30.

        Widening a stop increases risk beyond what the Risk Gateway approved and
        sized the position against. The per-trade risk limit was computed from the
        entry-to-stop distance, so moving the stop away silently invalidates that
        computation — the position now risks more than 3% of equity while every
        record still says it risks 3%.

        It is also the specific mechanism by which a small loss becomes a large
        one: "give it room to breathe" is a widened stop, and a stop that can be
        widened when price approaches it is not a stop at all.

        So this is a one-way ratchet, enforced here rather than trusted to callers.
        The monitoring graph REQUESTS a new stop; this method decides.

        Returns `(applied, reason)`. A refusal is not an error — a trailing rule
        that proposes a stop already worse than the current one is ordinary.
        """
        pos = self._open.get(tar_id)
        if pos is None:
            return False, f"no open position with tar_id {tar_id} is being monitored"

        if new_stop is None or new_stop <= 0:
            return False, f"refusing a non-positive stop ({new_stop!r})"

        current = pos.stop_loss
        if current is None:
            # A tracked position with no stop should be impossible — `_register_fill`
            # requires an approved stop. Accepting one here anyway is strictly safer
            # than leaving it unprotected, and it is logged loudly.
            pos.stop_loss = new_stop
            logger.warning(
                "Position %s had NO stop; set to %s. This should be unreachable — "
                "_register_fill requires an approved stop.",
                pos.symbol, new_stop,
            )
            self._persist_soon()
            self._replace_resting_stop_soon(pos)
            return True, f"position had no stop; set to {new_stop:.8g}"

        # 'buy' means a long: a HIGHER stop is tighter. 'sell' is the mirror.
        tighter = new_stop > current if pos.side == "buy" else new_stop < current

        if not tighter:
            return False, (
                f"refused: {new_stop:.8g} is not tighter than the current "
                f"{current:.8g} for a {'long' if pos.side == 'buy' else 'short'}. "
                f"Widening a stop increases risk beyond what was approved and sized "
                f"against — this is a one-way ratchet."
            )

        # A stop already through the current price would close instantly at whatever
        # the next tick is. That is not a tightened stop, it is a market exit
        # disguised as one, and it must be requested as an EXIT so it is recorded as
        # a decision rather than as a stop-out.
        if pos.side == "buy" and pos.peak_price is not None and new_stop >= pos.peak_price:
            return False, (
                f"refused: {new_stop:.8g} is at or above the peak price "
                f"{pos.peak_price:.8g}, so it would fire on the next tick. Request an "
                f"EXIT instead of disguising one as a stop."
            )
        if pos.side == "sell" and pos.peak_price is not None and new_stop <= pos.peak_price:
            return False, (
                f"refused: {new_stop:.8g} is at or below the trough price "
                f"{pos.peak_price:.8g}, so it would fire on the next tick. Request an "
                f"EXIT instead of disguising one as a stop."
            )

        pos.stop_loss = new_stop
        pos.stop_moved = True
        logger.info(
            "Tightened stop on %s %s: %.8g -> %.8g (entry %s)",
            pos.side, pos.symbol, current, new_stop, pos.entry_price,
        )
        self.record_decision(
            "stop-tightened",
            f"{pos.symbol} stop moved {current:.8g} -> {new_stop:.8g} (tighter only).",
            {"tarId": tar_id, "previousStop": current, "newStop": new_stop},
            acted=True,
        )
        self._persist_soon()
        # The venue's resting order has to move too, or the exchange keeps
        # protecting this position at the OLD, wider level while everything on
        # screen says otherwise.
        self._replace_resting_stop_soon(pos)
        return True, f"stop tightened {current:.8g} -> {new_stop:.8g}"

    def _expire_stale_pending(self) -> None:
        """Drop approvals that were never filled.

        `_pending` was cleared only by a FILL or by `clear_all`, so every TAR
        that was approved and then refused downstream -- below the venue's
        minimum, unfundable, or interrupted by a restart -- stayed in the map
        forever (F65). Each one is re-persisted on every watch-list write and
        re-restored on every boot, and `_register_fill` would attach a stop
        from a months-old approval to any later fill that happened to reuse
        the id.

        An approval that has not filled within `_PENDING_TTL_S` is not going
        to. Dropping it loses nothing that is still true: a fill arriving after
        that is handled as an UNPROTECTED POSITION and logged, which is the
        correct, loud outcome for an entry nobody approved recently.
        """
        if not self._pending:
            return
        cutoff = time.time() - _PENDING_TTL_S
        # A MISSING STAMP IS ADOPTED, NOT IGNORED AND NOT DROPPED.
        #
        # Two earlier readings of this were each half right and the gap between
        # them was a real bug.
        #
        #   "keep it"  -- the original: `if float(row.get("approved_at") or 0)
        #       and ... < cutoff` short-circuited to False, so an undated row
        #       could NEVER expire. Its justification was that the TTL "will
        #       catch it once it is rewritten", and a restored row is never
        #       rewritten -- it was re-persisted undated on every boot. So it
        #       survived forever, and `may_open_new_position` counts it: one
        #       approval that never filled held the single allowed slot against
        #       every real entry, which is the F1 symptom by another route.
        #
        #   "drop it"  -- expiring it immediately instead. Also wrong: a fill
        #       arriving just after would find no pending entry and be logged
        #       UNPROTECTED, which is the one outcome this map exists to
        #       prevent.
        #
        # Adopting it satisfies both. The row gets a full TTL measured from
        # when we noticed it -- an honest reading of a restart -- and is then
        # expirable like any other, so it cannot be immortal. Nothing is lost
        # and nothing is held forever.
        now = time.time()
        for tar_id, row in self._pending.items():
            if not float(row.get("approved_at") or 0.0):
                row["approved_at"] = now
                logger.info(
                    "Pending TAR %s on %s carried no approval time; dating it now so "
                    "it can expire rather than holding a position slot forever.",
                    tar_id, row.get("symbol", "?"),
                )

        stale = [
            tar_id for tar_id, row in self._pending.items()
            if float(row.get("approved_at") or 0.0) < cutoff
        ]
        for tar_id in stale:
            row = self._pending.pop(tar_id, {})
            logger.warning(
                "Approved TAR %s on %s was never filled within %.0f minutes and has been "
                "dropped from the pending map. It was most likely refused after approval "
                "(venue minimum, unfundable book, or a restart between approval and fill).",
                tar_id, row.get("symbol", "?"), _PENDING_TTL_S / 60.0,
            )

    async def handle_event(self, event: BaseEvent) -> None:
        if isinstance(event, TarApprovedEvent):
            self._pending[str(event.tar_id)] = {
                "stop_loss": event.stop_loss,
                "take_profit": event.take_profit,
                "tab": event.tab,
                # Carried so the pending row can be stored and restored. The
                # fill supplies the symbol too, but not if the restart lands
                # between the approval and the fill — which is the whole reason
                # pending approvals are persisted.
                "symbol": event.symbol,
                # THE APPROVAL IS THE LAST PLACE THESE EXIST. The chain carries
                # them plan -> TAR -> CRO -> approval, and this handler was the
                # hop that dropped them: the fill event does not carry them, so
                # anything not kept here is gone by the time the position closes.
                "strategy": getattr(event, "strategy", None),
                "run_id": getattr(event, "run_id", None),
                # AND THE LEVERAGE, for the same reason: the fill event does not
                # carry it, so if it is not kept here the monitor can only measure
                # PRICE — and an account-based profit target needs to divide by
                # the leverage to know what price move satisfies it.
                "leverage": getattr(event, "approved_leverage", None),
                "entry_context": getattr(event, "entry_context", None),
                # WHEN IT WAS APPROVED, so it can be expired (F65).
                "approved_at": time.time(),
            }
            self._expire_stale_pending()
            await self.persist_watch_list()
            return

        if isinstance(event, OrderFilledEvent):
            tracked = self._register_fill(event)
            # Placed BEFORE the persist, so the row that lands carries the stop
            # order id. Persisting first and placing after would leave a window
            # where a crash loses the id and orphans the stop at the venue.
            if tracked is not None:
                # THE TAKE-PROFIT ALWAYS RESTS; THE STOP DEPENDS ON THE MODE.
                #
                # Under "on_adverse" the stop is deliberately NOT placed here —
                # `_arm_resting_stop_if_adverse` places it on the first tick that
                # goes against the position. Under "always" this is unchanged.
                if RESTING_STOP_MODE() == "always":
                    await self._place_resting_stop(tracked)
                # The take-profit rests beside the stop — see `_place_resting_tp`.
                # Placed AFTER the stop deliberately: the stop is the
                # safety-critical leg and goes on first, so a failure placing the
                # TP cannot delay the downside protection.
                await self._place_resting_tp(tracked)
                # THE FUNDING RATE, CAPTURED HERE AND NOT AT CLOSE.
                #
                # This is the one moment an HTTP call is affordable: the position
                # is open, both protective legs are already placed, and nothing is
                # waiting on this. Reading it at CLOSE time instead would put a
                # network round trip between a stop firing and the position
                # leaving the watch list — and an unclosed position is a risk
                # problem while an unmeasured cost is only an accounting one.
                #
                # LAST, after both protective orders, so a funding-rate failure
                # can never delay the stop. It never raises and a None simply
                # means `services/funding` falls back to the venue baseline.
                await self._capture_funding_rate(tracked)
            await self.persist_watch_list()
            return

        if isinstance(event, TickReceivedEvent):
            await self._check_price(event.symbol, event.price)
            return

    def _register_fill(self, event: OrderFilledEvent) -> Optional["_Tracked"]:
        """Join a fill to its approval. Returns the tracked position, or None when
        there was no matching approval and nothing can be watched."""
        tar_id = str(event.tar_id)
        approved = self._pending.pop(tar_id, None)

        if approved is None:
            # A fill with no matching approval. Loud, not silent: this position
            # is open and has no stop this agent can enforce.
            logger.critical(
                "UNPROTECTED POSITION: %s %s %s filled at %s (order %s) with no matching "
                "TAR_APPROVED, so no stop-loss is known and this position will NOT be "
                "monitored. Close it manually or restart the pipeline.",
                event.side, event.fill_quantity, event.symbol, event.fill_price, event.order_id,
            )
            self.record_decision(
                "unprotected-fill",
                f"{event.symbol} filled with no approved stop — not monitorable.",
                {"orderId": event.order_id, "tarId": tar_id},
                acted=False,
            )
            return None

        tracked = _Tracked(
            tar_id=tar_id,
            symbol=event.symbol,
            entry_exchange=getattr(event, "exchange", None),
            # The first "is the exchange still holding this?" check waits one
            # interval after the fill: a position read in the same second as its
            # entry is the read most likely to lag the fill.
            venue_checked_at=time.monotonic(),
            side=event.side,
            tab=approved["tab"],
            qty=event.fill_quantity,
            entry_price=event.fill_price,
            stop_loss=approved["stop_loss"],
            take_profit=approved["take_profit"],
            opened_at=datetime.datetime.utcnow(),
            peak_price=event.fill_price,
            worst_price=event.fill_price,
            strategy=approved.get("strategy"),
            run_id=approved.get("run_id"),
            entry_context=approved.get("entry_context"),
            # THE ENTRY FEE, carried off the fill event so the eventual close can
            # report P&L net of the whole round trip. `OrderFilledEvent.fee` has
            # always existed and nothing ever read it — the cost was published,
            # then discarded, and every realized figure was gross.
            entry_fee=getattr(event, "fee", None),
            # From the CRO's approval — the leverage the venue was actually set to.
            leverage=approved.get("leverage"),
            # THE SCALE THE TRAIL MEASURES ON, captured once, here, while the stop
            # is still the one the Risk Gateway approved. Computed now rather than
            # on demand because `stop_loss` moves: the partial take-profit sets it
            # to break-even, after which `abs(entry - stop)` is zero and the trail
            # would have no denominator. None when either side is missing, which
            # `_apply_trailing_stop` treats as "no trail", never as zero risk.
            initial_risk=(
                abs(event.fill_price - approved["stop_loss"])
                if approved.get("stop_loss") is not None and event.fill_price is not None
                else None
            ),
        )
        self._open[tar_id] = tracked
        logger.info(
            "Monitoring %s %s %s from %s (stop %s, target %s). %d position(s) watched.",
            event.side, event.fill_quantity, event.symbol, event.fill_price,
            approved["stop_loss"], approved["take_profit"], len(self._open),
        )
        self.record_decision(
            "monitoring",
            f"Watching {event.symbol} from {event.fill_price} with stop {approved['stop_loss']}.",
            {"tarId": tar_id, "stopLoss": approved["stop_loss"], "takeProfit": approved["take_profit"]},
            acted=True,
        )
        return tracked

    async def _check_price(self, symbol: str, price: float) -> None:
        if price <= 0:
            return  # a zero tick is missing data, not a price collapse

        # Snapshot the keys: closing mutates self._open mid-iteration.
        for tar_id in list(self._open.keys()):
            pos = self._open.get(tar_id)
            if pos is None or pos.symbol != symbol or tar_id in self._closing:
                continue

            if pos.side == "buy":
                pos.peak_price = max(pos.peak_price, price)
                pos.worst_price = min(
                    pos.worst_price if pos.worst_price is not None else price, price
                )
                hit_stop = pos.stop_loss is not None and price <= pos.stop_loss
                hit_target = pos.take_profit is not None and price >= pos.take_profit
            else:
                pos.peak_price = min(pos.peak_price, price)
                # A SHORT's adverse direction is UP. Mirrored rather than shared,
                # because "worst" is not "lowest" — getting this backwards would
                # record every short's best price as its worst.
                pos.worst_price = max(
                    pos.worst_price if pos.worst_price is not None else price, price
                )
                hit_stop = pos.stop_loss is not None and price >= pos.stop_loss
                hit_target = pos.take_profit is not None and price <= pos.take_profit

            # HAS THE EXCHANGE ALREADY CLOSED IT? At most once a minute, in the
            # background, for a position with a resting order at the demo venue.
            self._maybe_check_venue(pos, price)

            # LET WINNERS RUN: the 2R target is not an exit in this mode. The
            # stop still is, and it trails (see `_apply_winner_trail`).
            if hit_target and LET_WINNERS_RUN():
                hit_target = False

            # A LIMIT TAKE-PROFIT IS RESTING AT THE TARGET: give it a moment to
            # fill at its own price before closing at market. Without this the
            # monitor's market close usually wins the race on the same tick and
            # the limit is cancelled unused — which would bring back exactly the
            # thin-book fills it exists to avoid. A stop on the same tick still
            # takes precedence (checked below), and after the grace period the
            # market close goes ahead as before.
            if hit_target and not hit_stop and pos.tp_is_limit and pos.tp_order_id:
                from backend.services.exit_orders import tp_limit_grace_s

                now_m = time.monotonic()
                if pos.target_touched_at is None:
                    pos.target_touched_at = now_m
                    self._maybe_check_venue(pos, price, force=True)
                if now_m - pos.target_touched_at < tp_limit_grace_s():
                    continue
            elif not hit_target:
                # Price left the target: a later touch gets the full grace again.
                pos.target_touched_at = None

            if not hit_stop and not hit_target:
                # ---- TIME EXIT: this is no longer the trade that was entered --
                #
                # Checked FIRST among the non-stop exits, and only here: a tick
                # that hit the stop or the target closes as "stop-loss" or
                # "take-profit", because that is the honest reason and
                # re-labelling it would corrupt the attribution the learning
                # loop reads.
                #
                # Every profile declares `expected_holding_time` and nothing
                # read it, so a Scalping position whose profile says "Seconds to
                # minutes" ran over an hour on the live book and another ran 14
                # hours. Past its horizon a position has stopped being the trade
                # the signal justified: the setup has expired, it is paying
                # funding it never budgeted for, and it is exposed to a market
                # nothing analysed.
                #
                # This only ever CLOSES, so invariant 4 is untouched.
                bound = self._max_holding_minutes(pos)
                # A winner being allowed to run is not stuck: once it has reached
                # +1R the strategy's clock gives way to the WINNER_MAX_HOLD_MIN
                # ceiling. Below +1R the strategy's own bound still applies.
                if bound and LET_WINNERS_RUN() and self._reached_one_r(pos):
                    bound = WINNER_MAX_HOLD_MIN()
                if bound:
                    held = self._held_minutes(pos)
                    if held is not None and held >= bound:
                        logger.info(
                            "%s held %.0f min, past the %d-min bound for %s — closing on time.",
                            pos.symbol, held, bound, getattr(pos, "strategy", "?"),
                        )
                        await self._close(pos, price, "max-holding-time")
                        continue

                # ---- FIXED PROFIT TARGET: bank the whole position at +X% -----
                #
                # THE SCRATCH PROBLEM, MEASURED. Of 4,003 closed trades, 2,136
                # (53.4%) realised less than 0.001 — and 1,121 of those exited as
                # "stop-loss". That is not the market: it is this system's own
                # scale-out. The partial banks half at +1R and moves the runner's
                # stop to BREAK-EVEN, so the runner's most likely outcome is an
                # exit at almost exactly zero. The operator watched a position go
                # into profit, pull back, and close at 0.00, over and over.
                #
                # A fixed percentage target closes the WHOLE position in one go.
                # Every trade then ends as a clean win at +PROFIT_TARGET_PCT() or a
                # clean loss at the stop — there is no runner left sitting at
                # break-even, which is the only thing that produced the scratches.
                #
                # WHAT THE PERCENTAGE MEANS: a favourable move of that much in
                # PRICE. With leverage it is amplified against the margin — at 3x
                # a 2% move is ~6% of the margin deployed, at 10x ~20%. It is
                # measured on price rather than on account equity so that the same
                # setting means the same thing whatever leverage the session uses.
                #
                # IT BYPASSES THE PARTIAL DELIBERATELY. Leaving both on would
                # scale out at +1R, move the stop to break-even, and reintroduce
                # exactly the scratch this exists to remove. Off (0) restores the
                # previous ATR-target + scale-out behaviour completely.
                if PROFIT_TARGET_PCT() > 0 and pos.entry_price:
                    move_pct = (
                        (price - pos.entry_price) / pos.entry_price * 100.0
                        * (1.0 if pos.side == "buy" else -1.0)
                    )
                    needed = self._target_move_pct(pos)
                    if needed is not None and move_pct >= needed:
                        await self._close(pos, price, "profit-target")
                        continue

                # PARTIAL PROFIT-TAKING, before the plain HOLD. If the position has
                # reached +PARTIAL_TP_R() and has not yet scaled out, bank part of it
                # and move the runner's stop to break-even. This is what stops a
                # +1-2% gain from dying at 0.0 on a pullback.
                if PROFIT_TARGET_PCT() <= 0 and PARTIAL_TP_FRACTION() > 0 and not pos.partial_done:
                    r = self._r_multiple(pos, price)
                    if r is not None and r >= PARTIAL_TP_R():
                        await self._take_partial(pos, price)

                # ARM THE VENUE STOP IF THIS IS GOING WRONG.
                #
                # Under "on_adverse" no stop rests until the position has moved
                # against us. This is the tick that notices. Placed BEFORE the
                # trail so a position that is losing gets its venue protection
                # ahead of any bookkeeping.
                await self._arm_resting_stop_if_adverse(pos, price)

                # THEN TRAIL. After the scale-out, not before it — `_take_partial`
                # moves the stop to break-even and the trail must ratchet from
                # there, never propose something looser and be refused.
                #
                # Ordered this way rather than `elif` because on the tick that
                # scales out, the position is already far enough along to deserve a
                # trailed stop too; making it wait a tick leaves the runner at
                # break-even while price is at its peak.
                self._apply_trailing_stop(pos, price)
                self._apply_winner_trail(pos, price)
                self._apply_profit_lock(pos, price)
                continue

            # Stop takes precedence when a single tick spans both levels. A
            # candle that gapped through the stop AND the target is far more
            # likely to have hit the stop first, and assuming the favourable
            # one would systematically overstate performance.
            reason = self._stop_exit_label(pos) if hit_stop else "take-profit"
            await self._close(pos, price, reason)

    @staticmethod
    def _epoch_seconds(when: Optional[datetime.datetime]) -> Optional[float]:
        """Epoch seconds of a naive-UTC datetime (this codebase's convention).

        `naive.timestamp()` treats the value as LOCAL time, so on any host that
        is not on UTC it is wrong by the UTC offset: measured on a UTC+5:30
        machine, a position opened seconds ago was exported as opened 5.5 hours
        ago — which the monitoring graph reads as "held 5.5h" (its stale-position
        rule) and which loosens the "a fill older than the position cannot be
        its exit" filter on a venue close by the same 5.5 hours. Correct on a
        UTC server by accident, not by construction.
        """
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return when.timestamp()

    @staticmethod
    def _stop_exit_label(pos: "_Tracked") -> str:
        """`stop-loss`, `breakeven-stop` or `trailing-stop` — what the stop WAS.

        A STOP THAT HAD BEEN MOVED TO ENTRY WAS RECORDED AS `stop-loss`
        (2026-11-12 review, issue 8). Live trade 12 reached +1.29R, the graph
        review moved its stop to entry, and it closed there for -0.038 (fees).
        The row said "stop-loss at 1.1051 from entry 1.1052", so the reflection
        model concluded the stop had been PLACED 0.0001 from entry — a false
        lesson from a misleading input — and every statistic counted a scratch
        as a stopped-out loss.

        The stop's position relative to entry is the fact: on the loss side it
        is the protective stop; at entry it is a break-even stop; beyond entry
        it is a trailed stop locking profit. The 5%-of-risk band absorbs tick
        rounding. When the entry is unknown it stays `stop-loss`, the label that
        claims least.
        """
        if pos.entry_price is None or pos.stop_loss is None                 or not getattr(pos, "stop_moved", None):
            # Never moved (or unknown): it is the protective stop as placed,
            # wherever that was.
            return "stop-loss"
        d = 1.0 if pos.side == "buy" else -1.0
        beyond = (pos.stop_loss - pos.entry_price) * d      # >0 = locked profit
        band = 0.05 * pos.initial_risk if (pos.initial_risk or 0) > 0 \
            else abs(pos.entry_price) * 1e-4
        if beyond > band:
            # The operator's profit lock moved it there: say so, because "trailing
            # stop" would credit a mechanism that is switched off.
            return "profit-lock" if getattr(pos, "profit_locked", None) else "trailing-stop"
        if beyond >= -band:
            return "breakeven-stop"
        return "stop-loss"

    def _path_note(self, pos: "_Tracked") -> Optional[str]:
        """How the trade went, in the units a reader needs: where the stop was
        PLACED, where it was when the trade ended, and the best and worst points
        reached. Built only from measured fields; None when the risk is unknown
        (invariant 6 — no invented stop)."""
        if pos.entry_price is None or not pos.initial_risk or pos.initial_risk <= 0:
            return None
        d = 1.0 if pos.side == "buy" else -1.0
        placed = pos.entry_price - d * pos.initial_risk
        parts = [f"stop was PLACED at {placed:.8g} (1R = {pos.initial_risk:.6g})"]
        if pos.stop_loss is not None and getattr(pos, "stop_moved", None):
            parts.append(f"and had been MOVED to {pos.stop_loss:.8g} before the exit")
        mfe, mae = self._excursions(pos)
        if mfe is not None:
            parts.append(f"best point reached {mfe:+.2f}R")
        if mae is not None:
            parts.append(f"worst point {-abs(mae):.2f}R")
        return "; ".join(parts)

    @staticmethod
    def _max_holding_minutes(pos: "_Tracked") -> Optional[int]:
        """The strategy's own holding bound, or None when there is none.

        Reads `strategy_profiles`, which is where the horizon is DECLARED, so
        the enforced bound and the documented one cannot drift -- the mistake
        the ATR multipliers already made once across two files.

        None for a position with no strategy. A manual position closes with
        `strategy` NULL on purpose (a human's click was not chosen by an
        algorithm), and inventing a horizon for it would close the operator's
        own trade on a rule they never chose.
        """
        name = getattr(pos, "strategy", None)
        if not name:
            return None
        try:
            # THE SHARED RULE, not the raw profile value. `effective_holding_minutes`
            # floors the bound at MIN_HOLDING_BARS of the analysis timeframe so the
            # clock stays a backstop rather than becoming the primary exit --
            # measured, Arbitrage and Scalping were ending 98% and 95% of trades on
            # the clock because their stated horizons are one and two bars.
            #
            # The BACKTEST calls the same function, which is what keeps it
            # measuring the strategy production actually runs (Issue E).
            from backend.algorithms.strategy_profiles import effective_holding_minutes

            return effective_holding_minutes(str(name))
        except Exception:  # pragma: no cover - a missing profile is not fatal
            return None

    def _held_minutes(self, pos: "_Tracked") -> Optional[float]:
        """How long this position has been open, in minutes, or None.

        Naive-UTC throughout, matching the rest of this module.
        `position_store._as_naive_utc` already converts at the storage boundary
        -- without it an aware `opened_at` raised AFTER the exchange had filled
        a close, which is the bug that made a position un-closable.
        """
        opened = getattr(pos, "opened_at", None)
        if opened is None:
            return None
        try:
            return (datetime.datetime.utcnow() - opened).total_seconds() / 60.0
        except TypeError:  # pragma: no cover - an aware datetime slipped through
            logger.warning(
                "Could not measure holding time for %s: opened_at is not naive UTC.",
                pos.symbol,
            )
            return None

    def _r_multiple(self, pos: "_Tracked", price: float) -> Optional[float]:
        """Profit in units of INITIAL risk, or None when it cannot be computed.

        Once the stop has been moved to break-even (which a scale-out does), the
        entry-to-stop distance is 0, so this returns None and a second scale-out
        cannot fire — the natural guard that makes persisting `partial_done`
        unnecessary across a restart.
        """
        if pos.entry_price is None or pos.stop_loss is None or not pos.qty:
            return None
        risk = abs(pos.entry_price - pos.stop_loss)
        if risk <= 0:
            return None
        move = (price - pos.entry_price) if pos.side == "buy" else (pos.entry_price - price)
        return move / risk

    def _effective_target(self, pos: "_Tracked") -> float:
        """The price this monitor would actually close at, taking profit.

        Two targets can be in play and only the NEARER one is ever reached:

          * `pos.take_profit` — the Risk Gateway's ATR-derived level, carried on
            the TAR.
          * PROFIT_TARGET_PCT() — the operator's fixed percentage, which is what
            `_check_price` actually tests once it is set (and it is, by default).

        Returns whichever is closer to entry in the direction of the trade, so a
        resting exchange order enforces the same exit this process would. Falls
        back to `pos.take_profit` when the percentage target is off or
        unmeasurable, which is the previous behaviour exactly.

        NOT RE-PLACED WHEN THE SETTING CHANGES. The exit-rules panel applies on
        the next tick, and the in-process monitor picks that up immediately; the
        resting order keeps the level computed at entry. That is acceptable
        because the venue copy exists only for the window when this process is
        DOWN — while it is up, the monitor closes first either way — and
        re-placing every resting order on a settings change would cancel and
        re-issue live reduce-only orders across the whole book to fix a window
        that is not open.
        """
        target = pos.take_profit
        if target is None:
            return target
        move = self._target_move_pct(pos)
        if move is None or not pos.entry_price:
            return target
        if pos.side == "buy":
            pct_target = pos.entry_price * (1.0 + move / 100.0)
            return min(target, pct_target)
        pct_target = pos.entry_price * (1.0 - move / 100.0)
        return max(target, pct_target)

    @staticmethod
    def _target_move_pct(pos: "_Tracked") -> Optional[float]:
        """The PRICE move that satisfies the profit target for this position.

        Under `PROFIT_TARGET_BASIS()="account"` the operator's percentage is a share
        of the MARGIN DEPLOYED, so the price only has to move that much divided by
        the leverage: a 2% account target is a 2% move at 1x and a 0.2% move at
        10x. That is the arithmetic an operator means by "take 2% per trade", and
        it is the only reading that keeps the setting meaning the same thing when
        the session's leverage changes.

        UNKNOWN LEVERAGE FALLS BACK TO 1x, which makes the required move the FULL
        percentage — the most demanding interpretation. Erring the other way would
        divide by a leverage we are not sure of and close positions early on a
        guess, which is the direction that invents profit.

        REFUSES A TARGET SMALLER THAN THE ROUND TRIP COSTS. A 0.05%-a-side taker
        fee means ~0.10% before spread, so a target that resolves below
        `MIN_TARGET_MOVE_PCT` is not a profit at all — it is a trade that pays the
        venue to close, recorded as a win. Returning None leaves the position to
        the stop, the trail and the ATR target, all of which are cost-aware
        because they are derived from volatility rather than from a fixed number.
        """
        if PROFIT_TARGET_PCT() <= 0:
            return None
        if PROFIT_TARGET_BASIS() == "price":
            return PROFIT_TARGET_PCT()

        try:
            lev = float(pos.leverage or 1.0)
        except (TypeError, ValueError):
            lev = 1.0
        lev = max(1.0, lev)

        needed = PROFIT_TARGET_PCT() / lev
        if needed < MIN_TARGET_MOVE_PCT:
            logger.warning(
                "%s: a %.2f%% ACCOUNT target at %gx needs only a %.3f%% price move, "
                "which is below the %.2f%% round-trip cost floor. The fixed target is "
                "SKIPPED for this position; its stop, trail and ATR target still apply.",
                pos.symbol, PROFIT_TARGET_PCT(), lev, needed, MIN_TARGET_MOVE_PCT,
            )
            return None
        return needed

    def _r_from_initial_risk(self, pos: "_Tracked", price: float) -> Optional[float]:
        """Profit in units of the risk this position was ORIGINALLY sized against.

        Deliberately NOT `_r_multiple`. That one divides by the CURRENT
        entry-to-stop distance, which is the right denominator for gating the
        scale-out — it collapses to zero once the stop reaches break-even, and
        that collapse is the documented guard preventing a second scale-out after
        a restart.

        The trail needs the opposite property. If its denominator shrank every
        time the stop tightened, the trail distance would shrink with it and the
        stop would ratchet itself into the price, closing a healthy position on
        ordinary noise — a runaway that gets worse the better the trade is doing.
        So it measures against `initial_risk`, which is captured once at entry and
        never moves.
        """
        if pos.entry_price is None or not pos.initial_risk or pos.initial_risk <= 0:
            return None
        move = (price - pos.entry_price) if pos.side == "buy" else (pos.entry_price - price)
        return move / pos.initial_risk

    # ------------------------------------------------------------------
    # 2026-12-10: exchange-side closes, and letting winners run
    # ------------------------------------------------------------------

    @staticmethod
    def _demo_venue_holds(pos: "_Tracked") -> bool:
        """Did the ENTRY really fill on the demo exchange?

        A paper entry the mirror could not place falls back to a simulated fill
        (paper_testnet property 3), and the demo account then holds nothing —
        a "flat" answer for that position would be true and meaningless. Only a
        fill labelled `<venue>_testnet`, or a resting demo algo order after a
        restart, says the exchange holds the position.
        """
        if pos.tab != "paper":
            return False
        if str(pos.entry_exchange or "").endswith("_testnet"):
            return True
        return str(pos.stop_order_id or "").startswith("algo:")

    def _maybe_check_venue(self, pos: "_Tracked", price: float, *, force: bool = False) -> None:
        """Schedule, at most once per VENUE_CHECK_INTERVAL_S(), a check that the
        demo exchange still holds this position. Never blocks the tick; never raises.
        """
        try:
            if not (pos.stop_order_id or pos.tp_order_id) or not self._demo_venue_holds(pos):
                return
            if pos.tar_id in self._closing or pos.tar_id in self._venue_checking:
                return
            from backend.services import paper_testnet

            if not paper_testnet.active():
                return
            now_m = time.monotonic()
            if (not force and pos.venue_checked_at is not None
                    and now_m - pos.venue_checked_at < VENUE_CHECK_INTERVAL_S()):
                return
            pos.venue_checked_at = now_m
            self._venue_checking.add(pos.tar_id)
            task = asyncio.get_running_loop().create_task(
                self._check_venue_closed(pos.tar_id, price)
            )
            self._venue_tasks.add(task)
            task.add_done_callback(self._venue_tasks.discard)
        except Exception as exc:  # noqa: BLE001 - a check must never break the tick loop
            self._venue_checking.discard(getattr(pos, "tar_id", None))
            logger.debug("Venue check not scheduled for %s: %s", getattr(pos, "symbol", "?"), exc)

    async def _check_venue_closed(self, tar_id: str, price: float) -> None:
        """If the exchange no longer holds the position, settle it NOW.

        Only a definite "flat" (True) acts — None ("could not ask") and False
        ("still holding") change nothing, the three-valued rule this codebase has
        paid for several times. The close goes through `_close`, which finds the
        venue flat, books the exchange's OWN fill and labels the close by the
        order that actually filled (`_venue_exit_label`).
        """
        try:
            pos = self._open.get(tar_id)
            if pos is None or tar_id in self._closing:
                return
            from backend.services import paper_testnet

            flat = await paper_testnet.venue_flat(pos.symbol)
            if flat is not True:
                return
            # CONFIRMED BY A SECOND READ. Acting on "flat" sends a reduce-only
            # close first (`close_position`), and if one lagging read were wrong
            # that order would close a position the exchange really holds. Two
            # reads a few seconds apart must agree before anything happens.
            await asyncio.sleep(VENUE_CONFIRM_DELAY_S)
            if await paper_testnet.venue_flat(pos.symbol) is not True:
                return
            pos = self._open.get(tar_id)
            if pos is None or tar_id in self._closing:
                return
            logger.warning(
                "%s is no longer held at the exchange: a resting order closed it. "
                "Settling the book at the exchange's own fill now, instead of on this "
                "process's next exit decision.", pos.symbol,
            )
            await self._close(pos, price, "venue-closed")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Exchange-side close check failed for %s: %s", tar_id, exc)
        finally:
            self._venue_checking.discard(tar_id)

    def _venue_exit_label(self, pos: "_Tracked", fill: float) -> str:
        """Which resting order made the exchange flat, judged by where it filled.

        The fill is compared with the two levels that were resting: whichever is
        nearer names the leg. The stop leg keeps its honest sub-label
        (`breakeven-stop` / `trailing-stop` / `stop-loss`). With no resting order
        at all the exchange closed it for some other reason (a liquidation, a
        manual close in the exchange's app) and the label says only that.
        """
        if not (pos.stop_order_id or pos.tp_order_id):
            return "venue-closed"
        stop = pos.stop_loss if pos.stop_order_id else None
        target = None
        if pos.tp_order_id and pos.take_profit is not None:
            try:
                target = self._effective_target(pos)
            except Exception:  # noqa: BLE001
                target = pos.take_profit
        if target is not None and (stop is None or abs(fill - target) < abs(fill - stop)):
            return "take-profit"
        if stop is not None:
            return self._stop_exit_label(pos)
        return "venue-closed"

    def _reached_one_r(self, pos: "_Tracked") -> bool:
        """Has the best price seen been at least +1R (of the INITIAL risk)?"""
        if pos.peak_price is None:
            return False
        progress = self._r_from_initial_risk(pos, pos.peak_price)
        return progress is not None and progress >= 1.0

    def _apply_winner_trail(self, pos: "_Tracked", price: float) -> None:
        """LET_WINNERS_RUN: from +1R, break-even, then WINNER_TRAIL_R behind the peak.

        Through `tighten_stop`, like the other trail, so it can never widen a stop
        and the exchange's resting stop is replaced with it. Never raises.
        """
        if not LET_WINNERS_RUN():
            return
        try:
            if pos.entry_price is None or not pos.initial_risk or pos.initial_risk <= 0:
                return
            if not self._reached_one_r(pos):
                return
            distance = WINNER_TRAIL_R() * pos.initial_risk
            if pos.side == "buy":
                candidate = max(pos.peak_price - distance, pos.entry_price)
                if pos.stop_loss is not None and candidate <= pos.stop_loss:
                    return
            else:
                candidate = min(pos.peak_price + distance, pos.entry_price)
                if pos.stop_loss is not None and candidate >= pos.stop_loss:
                    return
            applied, why = self.tighten_stop(pos.tar_id, candidate)
            if applied:
                pos.trail_armed = True
                logger.info("Winner trail on %s %s: stop now %.8g (peak %.8g).",
                            pos.side, pos.symbol, candidate, pos.peak_price)
            else:
                logger.debug("Winner trail on %s not applied: %s", pos.symbol, why)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Winner trail failed for %s: %s", getattr(pos, "symbol", "?"), exc)

    def _apply_profit_lock(self, pos: "_Tracked", price: float) -> None:
        """Keep KEEP% of the best open profit once START% of the way to target.

        The operator's switch (Settings -> Exit rules; `algorithms.profit_lock`
        holds the rule, the measurement and the defaults). Through `tighten_stop`
        like every other stop move, so it can never loosen a stop and the
        exchange's resting stop is replaced with it. Never raises.
        """
        try:
            from backend.algorithms.profit_lock import locked_stop, settings

            cfg = settings()
            if not cfg.enabled:
                return
            level = locked_stop(pos.side, pos.entry_price, pos.take_profit,
                                pos.peak_price, cfg.start_pct, cfg.keep_pct)
            if level is None:
                return
            if pos.stop_loss is not None:
                tighter = level > pos.stop_loss if pos.side == "buy" else level < pos.stop_loss
                if not tighter:
                    return
            applied, why = self.tighten_stop(pos.tar_id, level)
            if applied:
                pos.profit_locked = True
                logger.info(
                    "Profit lock on %s %s: best %.8g, stop now %.8g (keeps %.0f%% of the "
                    "best profit; started at %.0f%% of the way to target %.8g).",
                    pos.side, pos.symbol, pos.peak_price, level, cfg.keep_pct,
                    cfg.start_pct, pos.take_profit,
                )
            else:
                logger.debug("Profit lock on %s not applied: %s", pos.symbol, why)
        except Exception as exc:  # noqa: BLE001 - a stop move must never break the tick
            logger.debug("Profit lock failed for %s: %s", getattr(pos, "symbol", "?"), exc)

    def _apply_trailing_stop(self, pos: "_Tracked", price: float) -> None:
        """Ratchet the stop to TRAILING_STOP_R() behind the best price seen. Never raises.

        WHY THIS IS SYNCHRONOUS AND GOES THROUGH `tighten_stop`
        ------------------------------------------------------
        `tighten_stop` is the one-way ratchet, and routing the trail through it
        means the trail CANNOT widen a stop even if this method computes something
        wrong — the refusal path is already written, already tested, and already
        handles the "would fire on the next tick" case. A trail that wrote
        `pos.stop_loss` directly would be a second, unguarded authority over the
        single number invariant 3 exists to protect.

        It also inherits the resting-order replacement for free: `tighten_stop`
        schedules `_replace_resting_stop_soon`, so the venue's stop moves with the
        local one. A trail that only moved the in-process stop would leave the
        exchange protecting this position at the ORIGINAL level while every screen
        showed the trailed one — and the exchange's copy is the one that survives
        a crash.

        A refusal is ORDINARY here, not an error: on most ticks the trailed level
        is worse than the current stop and `tighten_stop` declines. That is the
        ratchet working, so it is logged at debug and nothing else happens.
        """
        if TRAILING_STOP_R() <= 0:
            return  # trail disabled by configuration
        if pos.entry_price is None or not pos.initial_risk or pos.initial_risk <= 0:
            # No scale to measure against. Positions opened before `initial_risk`
            # existed restore without one; they keep their fixed stop and target,
            # which is exactly the protection they had before this feature.
            return

        progress = self._r_from_initial_risk(pos, price)
        if progress is None or progress < TRAILING_ACTIVATE_R():
            # Not yet proved enough to protect. Below the activation point the
            # original ATR stop is the correct protection — trailing here would
            # turn the noise this system widened its stop to survive back into
            # stop-outs, which is the failure the 1.5 -> 2.5 ATR change fixed.
            return

        distance = TRAILING_STOP_R() * pos.initial_risk
        # `peak_price` is the best price SEEN, maintained by the caller on every
        # tick. Trailing from the peak rather than from the current price is what
        # makes this a ratchet at all: from the current price the stop would
        # follow a pullback back down and give up the ground it had gained.
        anchor = pos.peak_price if pos.peak_price is not None else price
        candidate = (anchor - distance) if pos.side == "buy" else (anchor + distance)

        applied, why = self.tighten_stop(pos.tar_id, candidate)
        if applied:
            pos.trail_armed = True
            logger.info(
                "Trailing stop on %s %s: +%.2fR reached, stop now %.8g "
                "(%.2fR behind peak %.8g).",
                pos.side, pos.symbol, progress, candidate, TRAILING_STOP_R(), anchor,
            )
        else:
            logger.debug("Trail on %s not applied: %s", pos.symbol, why)

    async def _take_partial(self, pos: "_Tracked", price: float) -> None:
        """Bank PARTIAL_TP_FRACTION() of the position at +PARTIAL_TP_R(), ONCE.

        Closes part of the position down the same ungated close path a stop uses
        (reduce-only for real), records the realised P&L as a trade row so the win
        rate and P&L dashboard count it, trims the tracked quantity, and moves the
        RUNNER's stop to break-even.

        It does NOT publish POSITION_CLOSED — the position is trimmed, not closed —
        so reflection and the Telegram close alert still fire once, on the eventual
        full exit. A failure is logged and left for the next tick: banking profit is
        not safety-critical the way a stop is, so it must never raise into the loop.
        """
        if self._execution is None or not pos.qty or pos.tar_id in self._closing:
            return

        full_qty = abs(pos.qty)
        partial_qty = full_qty * PARTIAL_TP_FRACTION()
        if partial_qty <= 0:
            return

        self._closing.add(pos.tar_id)
        try:
            fill_price = await self._execution.close_position(
                symbol=pos.symbol, entry_side=pos.side, qty=partial_qty,
                tab=pos.tab, reason="partial-tp", position_id=pos.tar_id,
                # Same reason as the full close — the scale-out is triggered by a
                # price this agent observed, and a simulated fill must use it.
                observed_price=price,
            )
            if fill_price is None:
                logger.warning(
                    "Partial take-profit on %s did not fill; will retry next tick.",
                    pos.symbol,
                )
                return

            partial_qty = min(partial_qty, getattr(fill_price, "filled_qty", None) or partial_qty)

            sign = 1 if pos.side == "buy" else -1
            gross = (fill_price - pos.entry_price) * partial_qty * sign

            # NET, and the entry fee is apportioned BY SIZE.
            #
            # A scale-out closes part of the position, so it must bear only the
            # matching part of the entry cost — charging the whole entry fee here
            # would make the banked half look worse than it was and leave the
            # runner's eventual close carrying none of it, so the round trip would
            # still net correctly in total but be attributed wrongly between the
            # two rows. `strategy_performance` reads rows, not round trips, so
            # that misattribution would land directly in the win rate.
            share = partial_qty / full_qty if full_qty else 0.0
            entry_share = abs(pos.entry_fee or 0.0) * share
            exit_fee = modelled_fee(partial_qty * fill_price)
            # Funding on the SCALED-OUT portion only, for the settlements it was
            # open across. The runner keeps accruing its own and is charged for
            # the full window on its eventual close — the two windows overlap,
            # which is correct: both halves really were open for the first one.
            partial_funding = estimate_funding(
                side=pos.side,
                notional=partial_qty * pos.entry_price,
                opened_at=pos.opened_at,
                closed_at=datetime.datetime.utcnow(),
                rate=pos.funding_rate,
            )
            realized = gross - round_trip_fee(entry_share, exit_fee.cost) - partial_funding.cost
            if pos.tab == "paper" and partial_funding.cost:
                from backend.services.portfolio_store import adjust_paper_costs
                await adjust_paper_costs(-partial_funding.cost)

            # Trim to the runner, and mark done so this fires only once (belt to the
            # break-even braces below).
            pos.qty = full_qty - partial_qty
            pos.partial_done = True
            # The runner keeps only the UNBANKED remainder of the entry fee, so
            # its own close does not charge the part this row already paid.
            pos.entry_fee = abs(pos.entry_fee or 0.0) - entry_share

            await self._persist_closed_trade(
                pos, fill_price, realized, "partial-tp", qty=partial_qty,
                fee=exit_fee, funding=partial_funding.cost,
            )
            await self.persist_watch_list()

            logger.info(
                "Partial TP on %s: banked %.10g (%.0f%%) at %s, realized %+.2f — "
                "runner %.10g left, moving its stop to break-even.",
                pos.symbol, partial_qty, PARTIAL_TP_FRACTION() * 100, fill_price,
                realized, pos.qty,
            )
            self.record_decision(
                "partial-take-profit",
                f"{pos.symbol} banked {PARTIAL_TP_FRACTION() * 100:.0f}% at {fill_price} "
                f"(+{PARTIAL_TP_R():g}R), realized {realized:+.2f}; runner to break-even.",
                {"partialQty": partial_qty, "exitPrice": fill_price, "realizedPnl": realized},
                acted=True,
            )
        finally:
            self._closing.discard(pos.tar_id)

        # Move the runner's stop to break-even, OUTSIDE the _closing guard so the
        # tighten's own resting-order replacement is not skipped. tighten_stop
        # refuses anything not tighter, so from the original stop this always
        # applies; it also makes the entry-to-stop distance 0, which is the guard
        # that stops a second scale-out (see `_r_multiple`).
        if pos.entry_price is not None:
            applied, why = self.tighten_stop(pos.tar_id, pos.entry_price)
            if not applied:
                logger.info("Break-even move on %s not applied: %s", pos.symbol, why)

    async def _close(self, pos: _Tracked, trigger_price: float, reason: str) -> Optional[float]:
        if self._execution is None:
            logger.critical(
                "%s hit for %s at %s but no Execution Engine is attached — the position is "
                "STILL OPEN and cannot be closed by this agent.",
                reason, pos.symbol, trigger_price,
            )
            return

        self._closing.add(pos.tar_id)
        # The trade's PATH joins whatever judgement evidence `close_tracked` set,
        # so the closing row and the reflection see where the stop started and
        # ended. The prior value is restored if the close FAILS, so a retry does
        # not double the note.
        _prior_evidence = getattr(pos, "exit_evidence", None)
        try:
            _path = self._path_note(pos)
        except Exception:  # noqa: BLE001 - a note must never block an exit
            _path = None
        if _path:
            pos.exit_evidence = "; ".join(x for x in (_prior_evidence, _path) if x)[:1000]
        try:
            fill_price = await self._execution.close_position(
                symbol=pos.symbol,
                entry_side=pos.side,
                qty=pos.qty,
                tab=pos.tab,
                reason=reason,
                # THE PRICE THIS DECISION WAS MADE AGAINST. A simulated fill
                # otherwise used the executor's own tick cache, which is a beat
                # behind whenever the bus reaches the executor after this agent —
                # an ordering dependency on the construction order in `main.py`.
                # Measured: a profit-target decided at 122.0587 filled at 121.25
                # and booked -18.80 on a winning move. A REAL close ignores this
                # and reports the venue's fill, which is why the P&L below is
                # still computed from `fill_price` and not from `trigger_price`.
                observed_price=trigger_price,
                # SO A CLOSE THAT FINDS THE VENUE FLAT CAN READ THE FILL THAT
                # MADE IT FLAT. These are the ids of the orders resting at the
                # exchange; when one of them fires, the exchange closes the
                # position and nothing tells us (F1). Handing them over lets
                # `close_position` settle the book at the venue's own price
                # instead of at the price this agent happened to be looking at.
                venue_order_ids=[i for i in (pos.stop_order_id, pos.tp_order_id) if i],
                # F26: scope the close's idempotency key to THIS position, so a
                # failed take-profit id cannot be inherited by a later position
                # that happens to be the same size.
                position_id=pos.tar_id,
                # AND BOUND THE VENUE-FILL SEARCH TO THIS TRADE'S OWN LIFETIME.
                #
                # Without it the unmatched fallback blended every reducing fill
                # in a seven-day window into one average price — a -$5 loss was
                # measured booked as -$37.7. A fill that predates this position
                # cannot possibly be its exit.
                opened_ms=(
                    int(self._epoch_seconds(pos.opened_at) * 1000) if pos.opened_at else None
                ),
            )

            if fill_price is None:
                # Kept in the watch list on purpose — see
                # failure_recovery_strategy. Dropping it would leave an open
                # position with nothing watching it.
                #
                # BUT A RETRY THAT NEVER SUCCEEDS MUST STOP BEING QUIET. This
                # logged at ERROR on every tick and nothing escalated: the
                # operator's session retried the same close every twelve
                # seconds for FOUR DAYS (F1) while the dashboard showed a
                # running session holding a position. Each retry was also a
                # signed order to the venue.
                #
                # The position still stays tracked — forgetting it is the one
                # thing that is worse — but after `_CLOSE_FAILURE_ALERT` in a
                # row this is a CRITICAL that names the operator action, and
                # the line is emitted ONCE per threshold crossing rather than
                # on every tick, so it is findable instead of drowned.
                pos.close_failures = int(pos.close_failures or 0) + 1
                if pos.close_failures == _CLOSE_FAILURE_ALERT:
                    logger.critical(
                        "CLOSE OF %s HAS FAILED %d TIMES IN A ROW (%s at %s). The "
                        "position is still tracked and still being retried, so nothing "
                        "is unwatched — but it is not exiting. Check whether the venue "
                        "already holds nothing (a resting stop may have closed it), "
                        "whether the size is below the venue's reduce-only minimum, and "
                        "whether the mirror credentials still work. A session will not "
                        "open anything else while this position is believed open.",
                        pos.symbol, pos.close_failures, reason, trigger_price,
                    )
                else:
                    logger.error(
                        "Close of %s failed (%s at %s), attempt %d. Position REMAINS "
                        "TRACKED and will be retried on the next tick.",
                        pos.symbol, reason, trigger_price, pos.close_failures,
                    )
                return

            # A SUCCESS CLEARS THE COUNTER, so a later unrelated failure gets a
            # fresh count rather than inheriting an old streak.
            pos.close_failures = 0

            # THE EXCHANGE CLOSED IT, NOT THIS DECISION (2026-12-10). When the
            # venue was already flat, `fill_price` is the fill of the resting
            # order that closed it, and `reason` is only what this process was
            # doing when it noticed. The month reviewed had an XRP short booked as
            # "take-profit" at its break-even price and a SOL long booked as
            # "max-holding-time" BELOW its own break-even stop — labels that
            # mislead the learning loop and the reflection model. Name the leg
            # that actually filled, and keep what this process was doing in the
            # note.
            if getattr(fill_price, "closed_by_venue", False):
                try:
                    venue_reason = self._venue_exit_label(pos, float(fill_price))
                except Exception:  # noqa: BLE001 - a label must never block an exit
                    venue_reason = reason
                if venue_reason != reason:
                    noticed = (
                        f"closed AT THE EXCHANGE by its resting order ({venue_reason}); "
                        f"this process noticed while handling '{reason}'"
                    )
                    pos.exit_evidence = "; ".join(
                        x for x in (noticed, pos.exit_evidence) if x
                    )[:1000]
                    reason = venue_reason

            filled_qty = min(pos.qty, getattr(fill_price, "filled_qty", None) or pos.qty)
            if filled_qty < pos.qty - max(1e-10, pos.qty * 1e-10):
                share = filled_qty / pos.qty
                fee = modelled_fee(filled_qty * float(fill_price))
                entry_share = float(pos.entry_fee or 0.0) * share
                funding_part = estimate_funding(
                    side=pos.side, notional=filled_qty * pos.entry_price,
                    opened_at=pos.opened_at, closed_at=datetime.datetime.utcnow(),
                    rate=pos.funding_rate)
                net = ((float(fill_price) - pos.entry_price) * filled_qty
                       * (1 if pos.side == "buy" else -1)
                       - entry_share - fee.cost - funding_part.cost)
                await self._persist_closed_trade(pos, fill_price, net, reason,
                                                qty=filled_qty, fee=fee, funding=funding_part.cost)
                pos.qty -= filled_qty
                pos.entry_fee = float(pos.entry_fee or 0.0) - entry_share
                if pos.tab == "paper" and funding_part.cost:
                    from backend.services.portfolio_store import adjust_paper_costs
                    await adjust_paper_costs(-funding_part.cost)
                await self.persist_watch_list()
                # Existing reduce-only protection stays live for the remainder.
                return None

            # Realized P&L from the ACTUAL fill, not the trigger price. The two
            # differ by slippage, and using the trigger would report the P&L we
            # hoped for rather than the one we got.
            sign = 1 if pos.side == "buy" else -1
            gross = (fill_price - pos.entry_price) * pos.qty * sign

            # NET OF THE WHOLE ROUND TRIP, and this is the line that was missing.
            #
            # `realized` used to be the gross figure above, stored in `trades.pnl`
            # and aggregated by `strategy_performance` — so every P&L number this
            # system has ever reported excluded the cost of producing it. At this
            # system's stop distance that is ~0.093R per round trip against
            # backtested edges of 0.125-0.160R: 58-74% of the entire edge, and
            # enough to flip Swing and Trend from break-even to losing.
            #
            # BOTH legs are subtracted here because both are paid by this round
            # trip. The entry fee was paid at entry and carried on `_Tracked`; the
            # exit fee is modelled on this fill. Netting only the exit — the
            # tempting simplification, since it is the one this method computes —
            # would still report a trade as profitable that paid more in fees
            # than it made.
            exit_fee = modelled_fee(abs(pos.qty) * fill_price)
            fees = round_trip_fee(pos.entry_fee, exit_fee.cost)

            # FUNDING, for the settlements this position was actually open across.
            #
            # DISCRETE, not pro-rated: funding is charged at 00:00/08:00/16:00 UTC
            # to whoever is open at that instant, so a six-hour hold that crosses
            # none of them owes NOTHING. Pro-rating by hours would bill most of
            # this system's trades — which are typically well under 8 hours — for
            # funding they never paid. See `services/funding`.
            #
            # Signed: a short is CREDITED when the rate is positive, and that
            # income is real, so it is added back rather than discarded.
            funding = estimate_funding(
                side=pos.side,
                notional=abs(pos.qty) * pos.entry_price,
                opened_at=pos.opened_at,
                closed_at=datetime.datetime.utcnow(),
                rate=pos.funding_rate,
            )
            realized = gross - fees - funding.cost
            held = (datetime.datetime.utcnow() - pos.opened_at).total_seconds()

            # CANCEL THE RESTING STOP BEFORE FORGETTING THE POSITION.
            #
            # A stop left at the venue after its position closes is not litter —
            # it is a live reduce-only order that, on a venue now flat, becomes an
            # order to OPEN the opposite position the next time price touches that
            # level. Cancelling is the second half of the close, not tidy-up.
            #
            # Done here rather than after `_open.pop` so the id is still in hand,
            # and awaited so a failure is logged while the symbol is still known.
            await self._cancel_resting_stop(pos, f"close by {reason}")
            # And the take-profit — the other resting leg. Cancelled here for the
            # same reason and while its id is still in hand.
            await self._cancel_resting_tp(pos, f"close by {reason}")

            # The venue is now flat and its protection is cancelled. Only now
            # spend a bounded accounting read; never delay protecting an entry.
            measured = None
            if pos.tab == "paper" and getattr(fill_price, "exchange", None) == "binance_testnet":
                from backend.services.demo_accounting import closed_round_trip
                measured = await closed_round_trip(
                    tar_id=str(pos.tar_id), symbol=pos.symbol,
                    exit_order_id=fill_price.order_id, quantity=pos.qty,
                    opened_at=pos.opened_at, closed_at=datetime.datetime.utcnow())
            if pos.tab == "paper":
                from backend.services.portfolio_store import adjust_paper_costs
                # The paper fill already paid modelled fees, but not funding.
                book_net = gross - fees
                if measured:
                    from dataclasses import replace
                    pos.entry_fee = measured["entry_fee"]
                    exit_fee = FeeResult(measured["exit_fee"], True, "Binance demo trade fills")
                    fees = round_trip_fee(pos.entry_fee, exit_fee.cost)
                    funding = replace(funding, cost=measured["funding"], measured=True,
                                      detail="Binance demo funding income")
                    realized = measured["realized"]
                    try:
                        from backend.core.db import get_db_pool
                        pool = get_db_pool()
                        if pool:
                            async with pool.acquire() as conn:
                                await conn.execute(
                                    "UPDATE trades SET fee=$1, fee_measured=true WHERE "
                                    "exchange_order_id=$2 AND symbol=$3 AND tab='paper' AND pnl IS NULL",
                                    pos.entry_fee, measured["entry_order_id"], pos.symbol)
                    except Exception as exc:
                        logger.error("Entry fee reconciliation persistence failed: %s", type(exc).__name__)
                delta = realized - book_net
                if abs(delta) > 1e-12:
                    await adjust_paper_costs(delta)

            self._open.pop(pos.tar_id, None)
            # Persisted BEFORE POSITION_CLOSED is published. A crash between the
            # two would otherwise leave a closed position on the watch list, and
            # the restart would resume monitoring something that no longer
            # exists — then "close" it again at the next stop touch, sending a
            # second exit order for a position already flat.
            #
            # `peak_price` deliberately is NOT persisted on every tick; only real
            # mutations write. A restored peak that lags the true one makes
            # tighten_stop's would-fire-immediately guard STRICTER, never looser,
            # so the stale value is safe in the only direction that matters.
            await self.persist_watch_list()

            # THE CLOSING TRADE, WITH ITS REALIZED P&L. This did not exist, and it
            # is why the P&L dashboard, the win rate and the trade log were empty.
            #
            # `execution_agent._persist_trade` writes the OPENING fill, and an
            # opening fill has no P&L — the trade has not finished. Nothing then
            # wrote the CLOSE, so of 2,626 rows in `trades`, 2,623 (every
            # `agent-plan` row) carried `pnl IS NULL`. `lib/api/portfolio.realised`
            # counts only rows where `typeof t.pnl === 'number'`, so it counted 3,
            # reported "no trade carries a pnl", and every derived figure — total
            # P&L, win rate, biggest win, max drawdown — was blank or meaningless.
            #
            # It is written HERE rather than in the executor because this is the
            # only place that holds entry, exit, quantity and side together, which
            # is exactly what a closed round trip is. The executor sees one leg.
            closing_row_id = await self._persist_closed_trade(
                pos, fill_price, realized, reason, fee=exit_fee, funding=funding.cost,
            )

            # Feeds the same-side RE-ENTRY COOLDOWN (services/reentry_cooldown).
            # Only a FULL close records — a partial scale-out banks profit and
            # declares nothing wrong. Never raises.
            from backend.services.reentry_cooldown import record_close

            record_close(pos.symbol, pos.side, reason, realized)

            logger.info(
                "Closed %s at %s (%s, triggered at %s): gross %+.2f, fees %.4f, "
                "funding %+.4f (%d settlement(s)), realized %+.2f after %.0fs. "
                "%d position(s) still watched.",
                pos.symbol, fill_price, reason, trigger_price, gross, fees,
                funding.cost, funding.settlements, realized, held, len(self._open),
            )
            self.record_decision(
                f"closed-{reason}",
                f"{pos.symbol} closed at {fill_price} ({reason}), realized {realized:+.2f}.",
                {
                    "entryPrice": pos.entry_price,
                    "exitPrice": fill_price,
                    "triggerPrice": trigger_price,
                    "realizedPnl": realized,
                    "heldSeconds": held,
                },
                acted=True,
            )

            await self.publish(
                PositionClosedEvent(
                    # THE CLOSING ROW'S OWN ID (F88). This was `pos.tar_id`,
                    # and `reflections.trade_id` is a FOREIGN KEY into `trades`
                    # — a `manual-<hex>` TAR is not in that table at all, so
                    # every reflection on a manual trade was rejected by the
                    # constraint, logged at ERROR and swallowed. Falls back to
                    # the TAR id only when the row could not be written, which
                    # the reflection then reports rather than persisting.
                    # Only a real string id is used; anything else — a failed
                    # write, or a stand-in from a caller that patched the
                    # persist — falls back to the TAR id, which at least
                    # identifies the position.
                    trade_id=(
                        closing_row_id
                        if isinstance(closing_row_id, str) and closing_row_id
                        else pos.tar_id
                    ),
                    symbol=pos.symbol,
                    side=pos.side,
                    tab=pos.tab,
                    entry_price=pos.entry_price,
                    exit_price=fill_price,
                    quantity=pos.qty,
                    realized_pnl=realized,
                    exit_reason=reason,
                    held_seconds=held,
                    # `strategies` (the list the deterministic attribution reads)
                    # AND the singular `strategy` — populated from the tracked
                    # position, which now carries it from the approval. This list
                    # was previously always empty, so `classify_outcome`'s
                    # attribution never fired and the lesson had nothing to
                    # attribute to.
                    strategies=[pos.strategy] if pos.strategy else [],
                    strategy=pos.strategy,
                    run_id=pos.run_id,
                    entry_context=pos.entry_context,
                    exit_context=getattr(pos, "exit_evidence", None),
                    # THE TAR, SEPARATELY FROM `trade_id`. Since F88 those are
                    # two different identifiers and the readers that need the
                    # TAR were quietly given the other one — see the field's
                    # comment on `PositionClosedEvent`.
                    tar_id=pos.tar_id,
                )
            )
            return float(fill_price)
        finally:
            self._closing.discard(pos.tar_id)
            if pos.tar_id in self._open:
                # Still open: the close did not complete.
                pos.exit_evidence = _prior_evidence


# The ONE monitor. See `get_position_monitor`.
_monitor: Optional[PositionMonitorAgent] = None


def get_position_monitor() -> PositionMonitorAgent:
    """The process-wide position monitor.

    IT WAS NOT A SINGLETON, AND THAT SILENTLY BROKE /api/graphs/positions
    ---------------------------------------------------------------------
    This used to be `return PositionMonitorAgent()` — a NEW, EMPTY agent on every
    call. `main.py` builds one at startup, subscribes it to the bus and hands it
    the execution engine, and that instance is the one holding every watched
    position. Every other caller got a different object.

    So `GET /api/graphs/positions`, whose own docstring calls this agent "the
    single source of truth on what is open", constructed a fresh empty monitor and
    reported `count: 0` — always, no matter how many positions the real one was
    watching. The positions view was not showing an empty book; it was showing a
    different book that could never have anything in it.

    The same shape hid a second fault: `ExecutionAgent` keeps `_last_prices` from
    TICK_RECEIVED, so a freshly constructed one has seen no ticks and refuses to
    simulate a fill with "no observed price for X yet".

    Every other accessor in this codebase is already a singleton —
    `get_message_bus`, `get_event_buffer`, `get_ticker_stream`,
    `get_polymarket_client`. This one only looked like one.
    """
    global _monitor
    if _monitor is None:
        _monitor = PositionMonitorAgent()
    return _monitor


def reset_position_monitor() -> None:
    """Drop the singleton. For tests, which must not inherit another test's book."""
    global _monitor
    # DETACH BEFORE DROPPING. The bus holds a bound method, so releasing the
    # reference alone leaves the old agent subscribed and still receiving
    # events forever — see `BaseAgent.detach`.
    if _monitor is not None:
        _monitor.detach()
    _monitor = None
