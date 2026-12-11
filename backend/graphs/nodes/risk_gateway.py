"""Phase 28 — Risk Gateway node (spec Section 11).

    AI Decision -> Risk Gateway -> APPROVED

      Max Position · Max Leverage · Max Drawdown · Margin · Correlation
      Daily Loss · Exposure · Liquidity · Kill Switch

    "One of the most important phases. Do not make the CRO an LLM-only node —
     use deterministic risk code."
    "An LLM can recommend. Code enforces."

THIS IS THE ONLY NODE THAT SIZES A POSITION
-------------------------------------------
Phase 27 deliberately left `decision.size` and `decision.leverage` as `None` and
said in its own docstring that this phase owns them. It does — and it is the only
place in the reasoning layer that does, so there is exactly one answer to "who
decided how big this was".

Sizing happens BEFORE validation, not after, because most of Section 11's checks
are functions of size: margin, exposure, and per-trade risk are all meaningless
until a quantity exists. A gateway that validated an unsized request would be
checking nothing.

Sizing then feeds back into the checks, which can reject the size that was just
computed. That is the intended shape: the sizer proposes, the checks dispose.

WHAT THIS NODE WRITES, AND WHAT IT DELIBERATELY DOES NOT
--------------------------------------------------------
Writes `risk_assessment` (the verdict and all nine checks) and `execution_plan`
(the inert boundary object of Section 12).

Does NOT write `decision`. The Supervisor owns that record, and a second node
mutating it would mean an auditor could not tell which node's reasoning produced
which field. The plan is a separate object precisely so approval is visibly
downstream of the decision rather than folded into it.

`ExecutionPlan` is a dataclass, not an event and not a call. Producing one is not
placing an order: a separate deterministic service converts an approved plan into
a TAR, and `FORBIDDEN_IMPORTS` means nothing in this module can reach an order
call even if a later edit tried. The cognitive plane can be entirely wrong and
still cannot move money.

EXITS ARE NOT GATED
-------------------
An `EXIT` decision produces an unconditionally-approved plan. `validate_trade`
short-circuits on `intent='close'` before any check runs, and this node routes
exits down that path. CLAUDE.md invariant 4: a close is never blocked — and it is
most important not to block one when a limit has already been breached, which is
exactly when a gateway would otherwise refuse.

STRICT MODE
-----------
This node calls `validate_trade(..., strict=True)`, so a check that could not run
REJECTS rather than cautioning. The graph always has a portfolio snapshot (the
Phase 26 portfolio specialist writes it) and can always read the ledger, so a
missing input here is a bug in the graph rather than a limitation of the caller —
and an unrun check must never be allowed to look like a passed one.
"""

from __future__ import annotations

import hashlib
import logging
import os
from typing import Any, Dict, List, Optional

from backend.core.risk_manager import (
    ATR_STOP_MULTIPLIER,
    ATR_TARGET_MULTIPLIER,
    MARGIN_BUFFER_MULTIPLIER,
    calculate_position_size,
    kelly_risk_fraction,
    liquidation_safe_leverage,
    max_leverage_ceiling,
    validate_trade,
)
from backend.graphs.contracts import NodeContract
from backend.graphs.registry import register_node
from backend.graphs.state import ExecutionPlan, RiskAssessment, TradingState

logger = logging.getLogger(__name__)

RISK_GATEWAY_NODE = "risk_gateway"

# Actions this node acts on. Anything else (WAIT / DO_NOT_TRADE) needs no plan and
# no validation — there is nothing to approve.
ACTIONABLE = ("TRADE", "EXIT")

# Fraction of equity to risk when Kelly has no usable win probability. Matches
# `kelly_risk_fraction`'s own fallback, referenced rather than re-picked so the two
# cannot drift apart.
DEFAULT_RISK_FRACTION = 0.02

# Leverage requested for a graph-originated plan.
#
# 1x, always. Not "up to the ceiling" — the ceiling is the maximum a human may
# configure, not a target for an autonomous system to aim at. This node has no
# validated track record to justify amplifying anything (every strategy profile
# still carries `historical_success_rate=None`), and leverage multiplies the
# consequences of a wrong read rather than the quality of it.
#
# Still passed through `max_leverage_ceiling` so the value can never exceed the
# hard limit even if this constant is edited carelessly.
GRAPH_REQUESTED_LEVERAGE = 1


from backend.algorithms.market_context import assess as assess_alignment
from backend.algorithms.market_context import build as build_market_context
from backend.algorithms.market_context import (
    chase_gate_enabled,
    daily_gate_enabled,
    daily_long_refusal,
    daily_trend as measure_daily_trend,
    ema_alignment,
    ema_gate_enabled,
    chases_relative_strength,
)
from backend.services.tradeable_universe import refusal_reason as untradeable_reason
# SECTION 6C: how far into the move this entry sits. Pure and deterministic --
# it reads candles `validate_market_data` already fetched, because a node that
# fetched its own data would not be replay-safe (Section 39.4).
from backend.algorithms.entry_extension import (
    assess as assess_entry_extension,
    gate_enabled as entry_proximity_required,
)
from backend.services.trading_session import (
    active_capital_fraction,
    active_session,
    active_session_leverage,
)

# THE SCOPE RULES LIVE IN `services/trade_scope`, NOT HERE.
#
# They used to be defined in this module, which meant they applied to the GRAPH
# path only — and `agents/supervisor_agent` is a second path that can submit a
# trade without passing through this node at all. It traded 4,080 times in five
# days with none of these checks. A limit that only one of two execution paths
# respects is not a limit, so the definition moved to a place both can import.
from backend.services.fees import taker_rate
# THE SAME TWO FUNCTIONS THE CRO USES, imported rather than reimplemented.
#
# The CRO remains the authority on VaR — this node sizes to fit its limit so it
# is not handed a trade it must refuse, and two copies of that arithmetic would
# drift into exactly the disagreement this import exists to end.
from backend.agents.cro_agent import (
    _adverse_move_fraction as cro_adverse_move,
    max_portfolio_var_fraction,
    # ONE PREDICATE, SHARED. The CRO vetoes on VaR independently, so a flag
    # read by one gate and not the other is two gates disagreeing over one
    # quantity — 9,926 cycles and 0 trades, measured.
    HONOUR_ALLOCATION_VAR,
    honour_session_allocation,
)

# Named here so the refusal text and the variable cannot drift apart.
def volatility_haircut_enabled() -> bool:
    """May the volatility regime scale DOWN an operator-chosen allocation?

    DEFAULT OFF for a SESSION, always on for the unattended risk-based path —
    see the call site. An operator who selects 100% and gets 37% because two
    invisible multipliers compounded has not been kept safe, they have been
    given a control that does not mean what it says.

    Read at call time, never frozen at import.
    """
    raw = (os.getenv("VOLATILITY_SIZE_HAIRCUT") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def volatility_leverage_cap_enabled() -> bool:
    """Should the volatility regime be allowed to LOWER the chosen leverage?

    DEFAULT OFF. See the call site: the table (NORMAL 4x, HIGH 2x, EXTREME 1x)
    means an operator who selects 10x gets a different number on every cycle
    depending on the regime, which is the "a control that silently delivers
    something other than what was selected" failure this codebase treats as
    worse than a refusal.

    It is a heuristic, not an invariant. The ABSOLUTE ceiling (invariant 2) and
    the LIQUIDATION cap are both unconditional and unaffected by this.

    Read at call time, never frozen at import.
    """
    raw = (os.getenv("VOLATILITY_LEVERAGE_CAP") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


REQUIRE_APPROVAL_VAR = "REQUIRE_STRATEGY_APPROVAL"

# How much of the VaR budget the gateway actually spends when it caps a position.
#
# MODULE SCOPE ON PURPOSE: this is a number the CRO's verdict depends on, so it
# has to be readable by the tests and by anyone diagnosing a refusal, not buried
# in a function body. See the comment at the cap itself for why sizing to exactly
# 1.0 does not work.
VAR_HEADROOM = 0.995
from backend.services.trade_scope import (
    max_concurrent_positions,
    normalise_symbol as _norm_symbol,
    session_only_trading,
)


def _deployed_margin(positions: List[Dict[str, Any]]) -> float:
    """Margin already locked across open positions — the capital in play now.

    Reads `marginLocked` (the paper book records it per position). For a venue
    position without it, approximates margin as notional / leverage, and treats an
    unknown leverage as 1x — which OVER-counts margin and so caps the pool
    CONSERVATIVELY (it stops opening trades sooner, never later). Never raises.
    """
    total = 0.0
    for p in positions or []:
        m = p.get("marginLocked")
        if m is not None:
            try:
                total += float(m)
                continue
            except (TypeError, ValueError):
                pass
        try:
            qty = abs(float(p["qty"]))
            price = float(p.get("avgCost") or p.get("entryPrice") or 0.0)
            lev = float(p.get("leverage") or 1.0) or 1.0
            total += qty * price / lev
        except (KeyError, TypeError, ValueError):
            continue
    return total

# Refuse an entry that fights the 1h/4h consensus. Configurable because it is a
# hypothesis about selectivity rather than a safety invariant — an operator
# testing whether it helps must be able to turn it off without editing code.
def _atr_for(state: Any) -> Optional[float]:
    """The ATR the rest of this node already sizes against, or None.

    Read from `technical_analysis` rather than recomputed: two copies of an ATR
    is how `lib/riskManager.ts` and `core/risk_manager.py` drifted apart on the
    stop multipliers, and a gate measuring against a DIFFERENT ATR than the one
    that placed the stop would refuse trades for arithmetic nobody can
    reproduce.
    """
    technical = state.get("technical_analysis") if hasattr(state, "get") else None
    for attr in ("atr", "atr_value", "average_true_range"):
        value = getattr(technical, attr, None)
        if value is None and isinstance(technical, dict):
            value = technical.get(attr)
        try:
            if value is not None and float(value) > 0:
                return float(value)
        except (TypeError, ValueError):
            continue
    return None


REQUIRE_HTF_ALIGNMENT: bool = (
    os.getenv("REQUIRE_HTF_ALIGNMENT", "true").strip().lower() == "true"
)


def build_entry_context(
    *,
    symbol: str,
    technical: Any,
    regime_state: Any,
    volatility: Any,
    strategy: Optional[str],
    market_context: Any = None,
    # HOW LATE THIS ENTRY WAS (Section 6C). Recorded even when the proximity
    # gate is off, because turning a gate off must not also stop recording the
    # data that would judge it -- the arrangement REQUIRE_HTF_ALIGNMENT uses.
    entry_extension: Any = None,
    # The EMA20/EMA50 trend verdict (aligned / mixed / counter / unknown).
    # Recorded on every entry for the same reason: the learning loop must be
    # able to judge the EMA gate from real closed trades later.
    ema_trend: Any = None,
    # The DAILY trend (down / up / mixed / unknown), 2026-12-10. Recorded on every
    # entry, gate on or off, so the rule can be judged from real closes later.
    daily_trend: Any = None,
) -> str:
    """A compact snapshot of what the agent saw, for the trade row.

    WHY THIS EXISTS. "How this trade happened" could only ever show market data
    and execution with an unknown middle — and that was not a display bug.
    `trades.entry_context` existed and nothing wrote it, and a join could not have
    recovered the values either: the run trace records which node ran and what
    state KEYS it wrote, not what was in them. The graph state holding the
    indicators is gone by the time a fill is booked.

    The gateway is where this belongs because it is the last node holding
    `technical_analysis`, `market_regime` and `volatility` together.

    PURE, so it can be tested without driving the whole node — the gateway has
    real dependencies (the live book, the ledger) that make end-to-end synthetic
    approval brittle, and the thing worth pinning here is the FORMAT.

    A MISSING INPUT IS OMITTED, NEVER DEFAULTED. An invented RSI would be the most
    persuasive fabrication available in this system, because it would look exactly
    like evidence. The frontend renders "not recorded" for what is absent.

    The format is the one `learningDashboard.classifyEntryContext` and
    `lib/viz/entryContext.parseEntryContext` already read — one shape of snapshot
    in the system, not two.
    """
    bits: List[str] = [f"{symbol} @ 15m:"]

    if technical is not None:
        if getattr(technical, "rsi", None) is not None:
            bits.append(f"RSI(14)={technical.rsi:.1f},")
        if getattr(technical, "atr", None) is not None:
            bits.append(f"ATR(14)={technical.atr:.4g},")
        if getattr(technical, "multi_timeframe_trend", None):
            bits.append(f"structure trend={technical.multi_timeframe_trend},")

    if regime_state is not None and getattr(regime_state, "regime", None):
        bits.append(f"regime={regime_state.regime},")

    if volatility is not None and getattr(volatility, "regime", None):
        percentile = getattr(volatility, "percentile", None)
        bits.append(
            f"volatility={volatility.regime}"
            + (f" ({percentile:.0f}th pct)" if percentile is not None else "")
            + ","
        )

    # APPENDED LAST, and only when it measured something. The existing fields
    # are what the two frontend parsers already read by regex; adding this at the
    # end leaves every one of those patterns matching exactly as before, which is
    # what `test_entry_context` asserts. A snapshot the frontend cannot parse is
    # the same as no snapshot at all.
    if market_context is not None:
        described = market_context.describe()
        if described:
            bits.append(f"context: {described},")

    # APPENDED AFTER `context:` FOR THE SAME REASON IT WAS. Every frontend
    # regex is written against the fields that precede it; a new field at the
    # END leaves all of them matching, while one inserted in the middle would
    # silently stop a parser finding the value after it.
    if entry_extension is not None:
        try:
            described = entry_extension.as_context()
        except Exception:  # noqa: BLE001
            described = ""
        if described:
            bits.append(f"{described},")

    if ema_trend is not None and getattr(ema_trend, "verdict", None):
        bits.append(f"ema_trend={ema_trend.verdict},")

    # After ema_trend and before strategy, for the reason every field since
    # `context:` was appended: the frontend regexes match the fields before it.
    if daily_trend is not None and getattr(daily_trend, "state", None):
        bits.append(f"daily_trend={daily_trend.state},")

    if strategy:
        bits.append(f"strategy={strategy}")

    return " ".join(bits).rstrip(",")


def max_fee_fraction_of_r() -> float:
    """The most of 1R this system will spend on the round trip (F61).

    DEFAULT 0.12R, which is a stop of about 0.83% at a 0.05% taker. Below that
    the break-even win rate climbs past 37.4% and keeps going — 43.8% at a
    0.32% stop — while the measured rate is 34-36%.

    Read at CALL time so an operator can tune it without a restart (the
    `simulation_mode` rule), and 0 disables the gate entirely for anyone who
    wants the old behaviour back. It is deliberately NOT in the UI: loosening
    it re-admits trades that cannot pay for themselves, which is a decision
    that should be made on purpose and in a file.
    """
    raw = os.getenv("MAX_FEE_FRACTION_OF_R")
    if raw is None or not str(raw).strip():
        return 0.12
    try:
        value = float(raw)
    except (TypeError, ValueError):
        logger.warning("MAX_FEE_FRACTION_OF_R=%r is not a number; using 0.12.", raw)
        return 0.12
    if value < 0:
        logger.warning("MAX_FEE_FRACTION_OF_R=%r is negative; using 0.12.", raw)
        return 0.12
    return value


def _session_symbols(session) -> list:
    """Every instrument the session may trade, normalised.

    `scan_list()` is the session's own answer to "which instruments am I
    trading?" and already includes the primary symbol. The `AttributeError`
    fallback is for a session restored from before `watch_symbols` existed; it
    behaves exactly as the old single-symbol check did.
    """
    try:
        raw = list(session.scan_list() or [])
    except AttributeError:
        raw = []
    if not raw:
        raw = [session.symbol]
    return [_norm_symbol(x) for x in raw if x]


def _symbol_in_session(session, symbol: str) -> bool:
    return _norm_symbol(symbol) in set(_session_symbols(session))



def _depth_cap(thesis: Any, snapshot: Any):
    """The order book's own ceiling for this trade, or an unmeasured verdict.

    Never raises: a sizing path that could die on a malformed book would turn
    a market-data problem into a refused trade, and the VaR cap above already
    bounds the loss.
    """
    from backend.algorithms.liquidity_cap import DepthVerdict, cap_for

    try:
        side = "buy" if str(getattr(thesis, "direction", "")).upper() == "LONG" else "sell"
        return cap_for(side, snapshot)
    except Exception as exc:  # pragma: no cover - a ceiling, never a gate
        logger.debug("Depth cap unavailable: %s", exc)
        return DepthVerdict(None, 0, f"unavailable ({type(exc).__name__})")


def gate(state: TradingState) -> Optional[Dict[str, Any]]:
    """Size, validate, and produce an inert execution plan. Deterministic."""
    decision = state.get("decision")

    if decision is None:
        return {"unavailable": ["risk gateway (no decision to validate)"]}

    if decision.action not in ACTIONABLE:
        # WAIT and DO_NOT_TRADE need no plan. Recorded as an assessment rather than
        # silence, so the trace shows the gateway ran and why it had nothing to do —
        # an absent `risk_assessment` is indistinguishable from a gateway that
        # failed to execute.
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    f"nothing to validate: the Supervisor decided {decision.action}, "
                    f"not TRADE or EXIT"
                ],
                checks={
                    "NotApplicable": {
                        "status": "pass",
                        "detail": (
                            f"{decision.action} requires no risk validation and no "
                            f"execution plan."
                        ),
                    }
                },
            )
        }

    thesis = state.get("trade_thesis")
    portfolio = state.get("portfolio_state")
    snapshot = state.get("market_data")
    symbol = state["symbol"]
    tab = portfolio.tab if portfolio else "paper"

    # ---- EXIT: invariant 4, no gate ---------------------------------------
    if decision.action == "EXIT":
        return _exit_plan(state, decision, portfolio, symbol, tab)

    # ---- TRADEABLE-INSTRUMENT GATE ---------------------------------------
    #
    # Placed AFTER the EXIT branch and FIRST among the entry checks, and both
    # positions are deliberate.
    #
    # After EXIT, because invariant 4 is absolute: a close is never blocked. A
    # position already open in a symbol the operator has since excluded must
    # still be closable — refusing the exit would leave them holding exactly the
    # instrument they asked to stop holding.
    #
    # First among entry checks, for the reason the volatility gate gives: a
    # refusal that is a property of the INSTRUMENT rather than of the proposed
    # trade must not be reachable by making the trade smaller or moving its stop.
    # No size is acceptable, so nothing should be sized.
    refusal = untradeable_reason(symbol)
    if refusal is not None:
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[refusal],
                checks={
                    "TradeableInstrument": {
                        "status": "reject",
                        "detail": (
                            f"{symbol} may be watched and reasoned about but not opened. "
                            f"This is an instrument preference, not a risk limit."
                        ),
                    }
                },
            )
        }

    # ---- SAME-SIDE RE-ENTRY COOLDOWN --------------------------------------
    #
    # Measured: a SHORT closed thesis-invalidated (panel read LONG) and another
    # SHORT opened on the same coin ELEVEN SECONDS later (panel read SHORT). A
    # panel that reverses in eleven seconds is reporting noise; re-entering the
    # side just declared wrong pays the round trip for it. Same reasoning and
    # placement as the instrument gate: after EXIT (invariant 4), and not
    # reachable by making the trade smaller. Shared with the event path.
    if thesis is not None and getattr(thesis, "direction", None):
        from backend.services.reentry_cooldown import refusal as reentry_refusal

        cooldown = reentry_refusal(symbol, thesis.direction)
        if cooldown is not None:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[cooldown],
                    checks={"ReentryCooldown": {"status": "reject", "detail": cooldown}},
                )
            }

    # ---- RANKING WELL IS NOT HAVING BEEN SHOWN TO MAKE MONEY --------------
    #
    # The review's Issues 12 and 14. `strategy_scoring` answers "which of these
    # is the most promising right now" and answers it well; nothing answered
    # "has this strategy demonstrated a net edge over enough real closed
    # trades", and the two were being settled by one number.
    #
    # IT RECORDS UNCONDITIONALLY AND GATES ONLY WHEN ASKED, and that asymmetry
    # is the whole design. No strategy here has twenty closed real trades yet,
    # so a gate on by default would stop real trading entirely until one does —
    # a legitimate policy, and the OPERATOR's to choose rather than one this
    # node imposes while they are not looking. The record runs either way, so
    # every real entry's evidence says whether the strategy behind it had
    # demonstrated an edge, and the question stays answerable afterwards on a
    # deployment that never turns the gate on.
    #
    # PAPER IS NEVER GATED. Paper research is how a strategy earns a record in
    # the first place; refusing the trades that would produce the evidence is a
    # loop with no exit.
    approval = None
    try:
        from backend.services import strategy_approval

        approval = strategy_approval.assess_cached(getattr(thesis, "strategy", None))
        if (
            tab == "real"
            and strategy_approval.gate_enabled()
            and not approval.approved_for_real_money
        ):
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[
                        f"{approval.strategy or 'this trade'} is not approved for real "
                        f"money: {approval.reason}"
                    ],
                    checks={
                        "StrategyApproval": {
                            "status": "reject",
                            "detail": (
                                f"{REQUIRE_APPROVAL_VAR} is on, so a REAL entry requires a "
                                f"strategy with a demonstrated net edge. Status "
                                f"{approval.status}. {approval.reason}."
                            ),
                        }
                    },
                )
            }
    except Exception as exc:  # noqa: BLE001
        # A bookkeeping read must never stop a trade the risk model approves.
        # "Could not measure" is not "measured and unprofitable" — the
        # distinction this codebase has now paid for five times.
        logger.debug("Strategy approval could not be assessed: %s", exc)

    # ---- THE FEE MUST NOT EAT THE EDGE (F61) ------------------------------
    #
    # NOTHING WEIGHED THE ROUND-TRIP FEE AGAINST THE STOP DISTANCE, and on a
    # 2:1 payoff that decides whether a trade can win at all.
    #
    # The fee is paid in PRICE and the outcome is measured in R, so the cost of
    # a trade in R is `2 x taker / stop%` — it rises as the stop tightens. At
    # this venue's 0.05% taker:
    #
    #     stop 0.32%  ->  0.31R of fees  ->  break-even win rate 43.8%
    #     stop 0.48%  ->  0.21R          ->  40.3%
    #     stop 0.82%  ->  0.12R          ->  37.4%
    #     stop 2.50%  ->  0.04R          ->  34.7%
    #
    # Measured win rate on this system is 34-36%. So SEVEN OF THE LAST TEN
    # CRO-approved plans needed a win rate it has never demonstrated just to
    # break even — not because the signal was wrong, but because the stop was
    # too tight to pay for the trade.
    #
    # Placed among the ENTRY checks, after the exit branch, and before sizing:
    # like the tradeable-instrument gate above, this is a property of the
    # proposed trade's GEOMETRY and must not be reachable by making it smaller.
    # Invariant 4 is untouched — a close never reaches here.
    if thesis is not None and thesis.entry_price and thesis.stop_loss:
        stop_fraction = abs(thesis.entry_price - thesis.stop_loss) / thesis.entry_price
        fee_r = (2.0 * taker_rate() / stop_fraction) if stop_fraction > 0 else float("inf")
        max_fee_r = max_fee_fraction_of_r()
        if max_fee_r > 0 and fee_r > max_fee_r:
            payoff = ATR_TARGET_MULTIPLIER / ATR_STOP_MULTIPLIER
            breakeven = (1.0 + fee_r) / (1.0 + payoff)
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[
                        f"the round trip costs {fee_r:.2f}R in fees on a "
                        f"{stop_fraction * 100:.2f}% stop, above the {max_fee_r:.2f}R "
                        f"limit. At a {payoff:.0f}:1 payoff this trade needs a "
                        f"{breakeven * 100:.1f}% win rate just to break even, and the "
                        f"measured rate is 34-36%. A wider stop, not a smaller size, "
                        f"is what fixes this."
                    ],
                    checks={
                        "FeeToRisk": {
                            "status": "reject",
                            "detail": (
                                f"fees {fee_r:.3f}R vs limit {max_fee_r:.3f}R "
                                f"(stop {stop_fraction * 100:.2f}%, taker "
                                f"{taker_rate() * 100:.3f}% per side)"
                            ),
                        }
                    },
                )
            }

    # ---- ONE POSITION AT A TIME ------------------------------------------
    #
    # MEASURED FROM THE LIVE LEDGER, 2026-09-12 to 09-16: 3,766 fills, up to
    # THREE symbols held simultaneously, 33 opens in a single hour, and 2,253
    # closed trades that netted +4.15 after paying 288.05 in fees. The agent was
    # not short of opportunities; it was spending its entire gross edge on
    # transaction costs by taking every one of them.
    #
    # `agents/portfolio_agent.MAX_OPEN_POSITIONS = 3` LOOKED like this limit and
    # is not. It counts entries in `api/agents._tasks`, which is the task-runner's
    # registry — not the book, and not what the graph path writes to. Nothing
    # enforced concurrency on this path at all; the observed ceiling of three was
    # simply three watched symbols holding one position each.
    #
    # Counted from `portfolio.open_positions` — the same live book the margin and
    # capital-pool checks below already read — rather than by importing the
    # position monitor, so this node gains no new dependency and stays a pure
    # reader of state.
    #
    # PLACED WITH THE INSTRUMENT GATE, for the identical reason: a refusal that is
    # a property of the PORTFOLIO must not be reachable by making the trade
    # smaller or moving its stop. And AFTER the EXIT branch, because invariant 4
    # is absolute — holding one position must never make it harder to close it.
    held = [
        p for p in (portfolio.open_positions if portfolio else []) or []
        if abs(float(p.get("qty") or 0.0)) > 0
    ]
    limit = max_concurrent_positions()
    if len(held) >= limit:
        symbols_held = ", ".join(str(p.get("symbol")) for p in held[:5]) or "unknown"
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    f"already holding {len(held)} position(s) ({symbols_held}) and the "
                    f"limit is {limit}. No new position opens until "
                    f"one closes."
                ],
                checks={
                    "OnePositionAtATime": {
                        "status": "reject",
                        "detail": (
                            f"{len(held)}/{limit} concurrent positions "
                            f"in use. Concentrating on one trade at a time is what makes "
                            f"the session's capital and daily target mean anything — "
                            f"three simultaneous positions each sized against the same "
                            f"pool is three times the intended exposure."
                        ),
                    }
                },
            )
        }

    # ---- SESSION SCOPE ----------------------------------------------------
    #
    # THE OPERATOR DID NOT START A SESSION AND THE AGENT TRADED FOR FIVE DAYS.
    #
    # That is not a malfunction — `GRAPH_EXECUTION_ENABLED=true` subscribes the
    # execution service to every plan the trigger layer produces, and a session is
    # only ONE of the things that can drive a graph run. But it means the coin,
    # the capital fraction, the leverage, the daily target and the target equity
    # the operator sets when starting a session governed NOTHING for those runs:
    # the trigger path opened BTC, ETH and SOL on its own judgement, including 856
    # closes on BTC, which is on the untradeable list.
    #
    # With `SESSION_ONLY_TRADING` on (the default), an ENTRY requires an active
    # session and must be in that session's instrument. The agent still watches,
    # reasons, records decisions and — critically — still CLOSES, because the EXIT
    # branch above returns before reaching here. What it will not do is open a
    # position nobody asked for.
    #
    # Set `SESSION_ONLY_TRADING=false` to restore the always-on autonomous
    # behaviour. It is a deliberate choice between "the agent trades whenever it
    # sees something" and "the agent trades what I told it to", and the second is
    # what a start/target/daily-target session is FOR.
    session = active_session()
    if session_only_trading():
        if session is None:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[
                        "no trading session is running, and SESSION_ONLY_TRADING is on, "
                        "so no new position may be opened. Start a session to trade."
                    ],
                    checks={
                        "SessionScope": {
                            "status": "reject",
                            "detail": (
                                "Entries are gated on an operator session so the coin, "
                                "capital, leverage and targets that session defines "
                                "actually govern what trades. Exits are unaffected."
                            ),
                        }
                    },
                )
            }
        # THE SESSION'S WHOLE SCAN LIST, NOT JUST ITS PRIMARY SYMBOL.
        #
        # This compared `session.symbol` with the symbol under analysis, so with
        # `SESSION_ONLY_TRADING=true` every ROTATED coin ran all 24 nodes and
        # was then refused here with "the running session is on XRP/USDT, not
        # SOL/USDT" (F21). Four of every five decisions, and their share of a
        # 40/min LLM budget, were spent reaching a refusal that was settled
        # before the run began — and the multi-coin rotation, which exists
        # because one coin is flat most of the time, could never open anything
        # on any coin but the first.
        #
        # `tests/test_session_symbol_rotation.py` never drove `gate()`, which is
        # why the suite stayed green through all of it.
        if not _symbol_in_session(session, symbol):
            scanned = ", ".join(_session_symbols(session)) or session.symbol
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[
                        f"the running session trades {scanned}, not {symbol}."
                    ],
                    checks={
                        "SessionScope": {
                            "status": "reject",
                            "detail": (
                                f"Session {session.id} is working {session.symbol} from "
                                f"{session.start_equity:.2f} toward "
                                f"{session.target_equity:.2f}. Opening {symbol} would "
                                f"spend that capital on an instrument the operator did "
                                f"not choose."
                            ),
                        }
                    },
                )
            }

    # ---- HIGHER-TIMEFRAME ALIGNMENT --------------------------------------
    #
    # 1h and 4h candles have been fetched on every run since the beginning, and
    # `TIMEFRAMES`' own comment says they exist to "cut conviction on a
    # counter-trend read". Nothing ever cut anything: the consensus was computed,
    # written to `TechnicalAnalysis.multi_timeframe_trend`, RECORDED in the entry
    # context, and never gated on.
    #
    # WHAT THE LEDGER SHOWS. 12 closed trades, 3 wins, -57.01 net. The 9 losses
    # average -26.04 and are tightly clustered — stop-outs at a consistent risk,
    # not disasters. All 3 wins landed in one 30-minute window. That is a
    # trend-follower being run in conditions that are not trending, and the lever
    # is selectivity.
    #
    # UNKNOWN AND MIXED DO NOT BLOCK. See `market_context.assess` for why this
    # differs from the volatility gate directly below: an unmeasured
    # higher-timeframe trend costs conviction, whereas an unmeasured volatility
    # means the loss cannot be bounded at all.
    #
    # THIS IS A HYPOTHESIS AND IS LABELLED ONE. It will reduce the number of
    # trades. Whether it raises EXPECTANCY rather than merely win rate depends on
    # how many removed trades would have won, and 12 trades cannot answer that.
    # `strategy_performance` is what will, now that a close records its strategy.
    # BUILT ONCE, here, so the SAME object feeds both this gate and the entry
    # snapshot below. A previous edit built it under a local name `context` and
    # then referenced `market_context` in the rejection branch — a NameError that
    # crashed the counter-trend rejection path instead of returning it, and which
    # no test drove into. Building it unconditionally also restores the market
    # context (HTF trend, BTC benchmark) to `build_entry_context`, which a partial
    # revert had dropped.
    market_context = None
    if snapshot is not None:
        market_context = build_market_context(
            candles=snapshot.candles,
            benchmark_symbol=snapshot.benchmark_symbol,
            benchmark_candles=snapshot.benchmark_candles,
        )

    if REQUIRE_HTF_ALIGNMENT and market_context is not None and thesis is not None:
        alignment = assess_alignment(decision.direction, market_context)
        if alignment.blocks:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[alignment.detail],
                    checks={
                        "HigherTimeframeAlignment": {
                            "status": "reject",
                            "detail": (
                                f"{alignment.detail} Context: "
                                f"{market_context.describe() or 'none measured'}."
                            ),
                        }
                    },
                )
            }

    # ---- EMA TREND: REFUSE A COUNTER-TREND ENTRY (measured 2026-11-13) ----
    #
    # The gate above uses `_trend_of` (price vs EMA9 vs EMA21). It labelled all
    # 15 live trades "aligned" and 13 lost, and its measured effect flips sign
    # between windows. This is the slower rule that separates in every period
    # tested — see `market_context.ema_alignment` and CLAUDE.md for the numbers.
    # It ADDS to the gate above rather than replacing it: both were measured
    # together and that is the combination the result is for.
    #
    # Same placement and reasoning: after EXIT (invariant 4), a property of
    # WHERE THE MARKET IS so not reachable by a smaller trade, and an
    # unmeasurable trend passes. The verdict is computed unconditionally so it
    # can be recorded even with the refusal off.
    ema_trend = None
    if snapshot is not None and thesis is not None:
        try:
            ema_trend = ema_alignment(decision.direction, snapshot.candles)
        except Exception as exc:  # noqa: BLE001 - a measurement, never a crash
            logger.debug("EMA trend could not be measured: %s", exc)
    if ema_trend is not None and ema_trend.blocks and ema_gate_enabled():
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[f"counter to the EMA trend: {ema_trend.detail}"],
                checks={
                    "EmaTrendAlignment": {
                        "status": "reject",
                        "detail": ema_trend.detail,
                    }
                },
            )
        }

    # ---- DAILY TREND: NO LONG WHILE THE DAILY CHART IS FALLING (2026-12-10) --
    #
    # The two gates above read 1h and 4h, and a bounce of two or three days flips
    # both — which is how all 8 longs of the 10 Nov - 10 Dec month got through
    # (8 losses, -7.50R) while every coin fell about a third. See
    # `market_context.daily_trend` for the six-month measurement. LONG only: the
    # mirror for shorts removed the better shorts and is deliberately not built.
    #
    # Same placement and reasoning as the gates above: after EXIT (invariant 4),
    # a property of where the market is, and an unknown trend passes. The state
    # is computed unconditionally so it is recorded with the gate off.
    daily = None
    if snapshot is not None and thesis is not None:
        try:
            _px = snapshot.price
            if not _px:
                _bars = snapshot.candles.get("15m") or []
                _px = float(_bars[-1]["close"]) if _bars else None
            daily = measure_daily_trend(snapshot.candles.get("1d"), _px)
        except Exception as exc:  # noqa: BLE001 - a measurement, never a crash
            logger.debug("Daily trend could not be measured: %s", exc)
    if daily is not None and daily_gate_enabled():
        daily_refusal = daily_long_refusal(decision.direction, daily)
        if daily_refusal is not None:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[daily_refusal],
                    checks={
                        "DailyTrendForLongs": {
                            "status": "reject",
                            "detail": daily.detail,
                        }
                    },
                )
            }

    # ---- CHASING RELATIVE STRENGTH (measured 2026-11-03) -----------------
    #
    # A long on a coin already >1% ahead of BTC over ~6h, or a short on one
    # already >1% behind, returned -0.41R per trade over 559 non-overlapping
    # replayed trades (negative in all three windows measured). See
    # `market_context.chases_relative_strength`. Same placement and reasoning as
    # the HTF gate: a property of WHERE THE MARKET IS, so not reachable by making
    # the trade smaller; after EXIT (invariant 4); an unmeasured strength passes.
    if market_context is not None and thesis is not None and chase_gate_enabled():
        chase = chases_relative_strength(decision.direction, market_context)
        if chase is not None:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[chase],
                    checks={
                        "RelativeStrengthChase": {
                            "status": "reject",
                            "detail": (
                                f"{chase} Context: "
                                f"{market_context.describe() or 'none measured'}."
                            ),
                        }
                    },
                )
            }

    # ---- RIGHT DIRECTION, WRONG MOMENT (review Section 6C) ----------------
    #
    # *"Avoid chasing an extended candle where the stop is too far away or the
    # reward-to-risk ratio has deteriorated."* `strategy_profiles.Breakout` has
    # named this as its own worst condition since it was written — "a market
    # already extended in the breakout direction, the move is over" — and
    # nothing enforced it.
    #
    # NONE OF THE GATES AROUND IT COVERS IT. The HTF gate above refuses a
    # COUNTER-trend entry; chasing is the opposite error, where the entry
    # agrees with the trend and is simply late. The fee gate below refuses a
    # stop too TIGHT; chasing produces one too WIDE. The volatility gate scales
    # SIZE, and a late entry at a smaller size is still a late entry — what
    # deteriorated is the payoff, not the dollar risk.
    #
    # PLACED AFTER THE HTF GATE AND BEFORE SIZING, for the reason the
    # volatility gate gives: a refusal that is a property of WHERE PRICE IS
    # must not be reachable by making the trade smaller.
    #
    # The context is BUILT unconditionally and only the REFUSAL is gated, so
    # turning the gate off does not also stop recording the data that would
    # judge it — the arrangement `REQUIRE_HTF_ALIGNMENT` already uses.
    extension = None
    if thesis is not None and snapshot is not None:
        try:
            extension = assess_entry_extension(
                decision.direction,
                (snapshot.candles.get("15m") if snapshot.candles else None),
                entry_price=getattr(thesis, "entry_price", None),
                stop_loss=getattr(thesis, "stop_loss", None),
                atr=_atr_for(state),
            )
        except Exception as exc:  # noqa: BLE001 - a measurement, never a crash
            logger.debug("Entry extension could not be measured: %s", exc)
            extension = None

    if extension is not None and extension.chasing and entry_proximity_required():
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    f"chasing an extended move: {extension.reason}"
                ],
                checks={
                    "EntryProximity": {
                        "status": "reject",
                        "detail": (
                            f"{extension.reason}. This is NOT a counter-trend refusal "
                            f"— the direction agrees with the move; the entry is late."
                        ),
                    }
                },
            )
        }

    # ---- VOLATILITY GATE, before anything is sized ------------------------
    #
    # Placed FIRST among the entry checks, for the same reason `check_leverage`
    # runs before the stop-distance maths: a refusal that depends on market
    # conditions rather than on the proposed trade should not be reachable by
    # making the trade smaller. If the regime says no, no size is acceptable.
    #
    # An UNKNOWN volatility blocks too. That is deliberate and it is the one place
    # in this graph where a missing input refuses rather than degrades: position
    # size and stop distance are both derived from volatility, and neither has a
    # safe default. "We could not measure how much this market is moving" is not a
    # reason to guess.
    volatility = state.get("volatility")
    if volatility is not None and not volatility.trading_allowed:
        regime = volatility.regime or "unknown"
        detail = (
            f"volatility regime is {regime}"
            + (f" ({volatility.percentile:.0f}th percentile of its own recent range)"
               if volatility.percentile is not None else "")
            + (f", and ATR% expanded {volatility.expansion_ratio:.1f}x its baseline"
               if volatility.volatility_shock and volatility.expansion_ratio else "")
        )
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    f"{detail}. No position size is acceptable in this regime: a stop "
                    f"placed here is as likely to be gapped through as touched, so "
                    f"sizing cannot bound the loss it exists to bound."
                ],
                checks={
                    "Volatility": {"status": "reject", "detail": detail},
                },
            )
        }

    # ---- TRADE: size first, because the checks are functions of size ------
    if thesis is None or thesis.entry_price is None or thesis.stop_loss is None:
        # Should be unreachable: the Supervisor already returns DO_NOT_TRADE for a
        # thesis without a stop. Checked anyway rather than trusted, because the
        # consequence of being wrong is a stopless position (invariant 3).
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    "no entry price or stop-loss on the thesis, so the position "
                    "cannot be sized and must not be opened"
                ],
                checks={
                    "MandatoryStopLoss": {
                        "status": "reject",
                        "detail": "Every position requires a computed stop-loss.",
                    }
                },
            ),
            "unavailable": ["risk gateway sizing (no entry or stop on the thesis)"],
        }

    equity = portfolio.equity if portfolio else None
    if not equity or equity <= 0:
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    "equity is unknown, so the position cannot be sized and no risk "
                    "limit can be expressed as a percentage of it"
                ],
                checks={
                    "PositionSize": {
                        "status": "unavailable",
                        "detail": "No equity figure on the portfolio snapshot.",
                    }
                },
            ),
            "unavailable": ["risk gateway sizing (equity unknown)"],
        }

    bars_15m = (snapshot.candles.get("15m") if snapshot else None) or []
    technical = state.get("technical_analysis")
    atr = technical.atr if technical and technical.atr is not None else None

    if atr is None:
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=["ATR is unavailable, so a stop distance and size cannot be computed"],
                checks={
                    "PositionSize": {
                        "status": "unavailable",
                        "detail": (
                            "Sizing needs a stop distance, which is a function of ATR; "
                            "without it the quantity and the stop would both be guesses."
                        ),
                    }
                },
            ),
            "unavailable": ["risk gateway sizing (no ATR)"],
        }

    # ---- LEVERAGE: the operator's choice, bounded by the hard ceiling -------
    #
    # Invariant 2: the ceiling (3x real / 10x paper) is not raisable by anything.
    # A running session already validated the operator's pick against it at start;
    # it is bounded AGAIN here because a leverage value that reaches sizing from
    # anywhere must never exceed the hard limit. With NO session running this is
    # the autonomous 1x default (`GRAPH_REQUESTED_LEVERAGE`), unchanged — an
    # unattended agent with no validated track record does not amplify.
    ceiling = max_leverage_ceiling(tab)
    session_leverage = active_session_leverage()
    leverage = max(1, min(session_leverage or GRAPH_REQUESTED_LEVERAGE, ceiling))

    # ---- THE STOP MUST FIRE BEFORE LIQUIDATION DOES ------------------------
    #
    # NOTHING IN THIS SYSTEM COMPARED THE TWO. The stop is 2.5 x ATR and the
    # liquidation distance is a function of leverage, so at high enough leverage
    # — or wide enough volatility — the venue liquidates the position BEFORE its
    # stop is touched. Every protective mechanism here is built on that stop: the
    # resting venue order, the tick monitor, the trailing stop, the partial
    # take-profit. All of them are bypassed at once, the loss becomes the ENTIRE
    # margin rather than the risk sized for, and at a 100% capital allocation
    # that margin is the whole account.
    #
    # The volatility regime gate does not catch this. It ranks volatility by
    # PERCENTILE, so a market that has been violent for a while reads NORMAL
    # against its own recent history while its ATR is objectively large.
    #
    # A CAP THAT CAN ONLY LOWER, combined by min() exactly like the absolute
    # ceiling above (invariant 2). It never raises the operator's chosen leverage.
    # Reported in the checks rather than applied silently: an operator who chose
    # 10x and got 4x must be able to see that it happened and why.
    liq_capped = leverage
    if thesis is not None and thesis.entry_price and thesis.stop_loss:
        stop_fraction = abs(thesis.entry_price - thesis.stop_loss) / thesis.entry_price
        liq_capped = liquidation_safe_leverage(stop_fraction, leverage)
        if liq_capped < leverage:
            logger.warning(
                "Leverage reduced %dx -> %dx on %s: a %.2f%% stop would sit outside the "
                "liquidation distance at %dx, so the position would be liquidated before "
                "its stop fired.",
                leverage, liq_capped, symbol, stop_fraction * 100, leverage,
            )
        leverage = liq_capped

    # ---- AND THE VOLATILITY REGIME'S OWN CEILING (F28) ---------------------
    #
    # `algorithms/volatility.MAX_LEVERAGE_BY_REGIME` has always set HIGH 2x,
    # NORMAL 4x, EXTREME 1x. The value landed on `VolatilityState.max_leverage`
    # and NOTHING READ IT — while the docstrings and the evidence text this
    # node emits both said the Risk Gateway applied it. A 10x session in a
    # HIGH-volatility regime traded at 10x, and the trace said it was capped.
    #
    # Same class as F66 below and as the two CLAUDE.md already records: a value
    # carried all the way to the decision point and then not used. Reproduced
    # offline with `VolatilityState(regime="HIGH", max_leverage=2)`, which
    # produced a plan at leverage=10.
    #
    # A CAP, by min(), exactly like the two above: it can only ever lower the
    # operator's chosen leverage, never raise it (invariant 2). Reported rather
    # than applied silently, for the same reason the liquidation cap is — an
    # operator who chose 10x and got 2x has to be able to see why.
    # **AND IT IS OFF BY DEFAULT NOW, AT THE OWNER'S EXPLICIT REQUEST.**
    #
    # The table is NORMAL 4x, HIGH 2x, EXTREME 1x, so an operator who chose 10x
    # got 4x, 2x or 1x depending on which regime the cycle happened to read.
    # Their report was exact: *"i choose the 10x leverage ... but it choose
    # different leverage on every trade"*. That is not a bug in the cap — it is
    # the cap working — but it IS a control that silently delivers something
    # other than what the operator selected, which this codebase treats as worse
    # than a refusal everywhere else (`simulation_mode`, the margin buffer, the
    # allocation).
    #
    # It is a HEURISTIC, not an invariant. Invariant 2 is the absolute ceiling
    # (10x), checked above and untouchable at runtime; this table is a
    # risk-management preference, and the account owner has asked for their
    # chosen leverage to be the one that trades. The same reasoning CLAUDE.md
    # already records for raising the ceiling from 3x to 10x applies: they own
    # the account, they have been told the cost repeatedly, and it is their
    # decision to make.
    #
    # WHAT IS *NOT* OFF IS THE LIQUIDATION CAP ABOVE, and the difference matters.
    # That one is not about appetite for risk: past it the venue liquidates
    # BEFORE the stop is touched, so the stop never fires, every protective
    # mechanism built on it is bypassed at once, and the loss becomes the entire
    # margin rather than the amplified-but-bounded loss the operator chose.
    # Turning that off would not give them more risk, it would give them
    # UNBOUNDED risk, and invariant 3 is what forbids it.
    #
    # `VOLATILITY_LEVERAGE_CAP=true` restores the old behaviour. Read at call
    # time (the `simulation_mode` rule), and the cap that WOULD have applied is
    # reported either way so turning it off does not also stop recording what it
    # would have done.
    vol_state = state.get("volatility")
    vol_cap = getattr(vol_state, "max_leverage", None)
    if vol_cap:
        try:
            vol_cap = int(vol_cap)
        except (TypeError, ValueError):
            vol_cap = None
    vol_cap_note = ""
    if vol_cap and vol_cap < leverage:
        if volatility_leverage_cap_enabled():
            logger.warning(
                "Leverage reduced %dx -> %dx on %s: the %s volatility regime caps leverage "
                "at %dx.",
                leverage, vol_cap, symbol,
                getattr(vol_state, "regime", "?"), vol_cap,
            )
            leverage = max(1, vol_cap)
        else:
            vol_cap_note = (
                f"the {getattr(vol_state, 'regime', '?')} volatility regime would cap "
                f"leverage at {vol_cap}x, and VOLATILITY_LEVERAGE_CAP is off, so the "
                f"session's chosen {leverage}x stands"
            )
            logger.info("Leverage kept at %dx on %s: %s", leverage, symbol, vol_cap_note)

    # ---- SIZING ------------------------------------------------------------
    #
    # Two modes, and which one runs is decided by whether an operator SESSION is
    # driving this trade:
    #
    #   BROKER-STYLE (a session) — the operator's allocation is the MARGIN POOL and
    #     the chosen leverage turns it into notional exposure, exactly as Binance
    #     and Bybit do. "$10,000 at 5x" deploys up to ~$50,000 of position, so a
    #     +2% move is +10% of the account. This is what the operator means by
    #     "trade with my leverage" — and it is the mode risk-based sizing was NOT:
    #     risk-based sizing held the dollar loss of a stop-out constant, so leverage
    #     changed only the locked margin and never the position or the profit, which
    #     is exactly why leverage felt like it did nothing.
    #
    #   RISK-BASED (no session) — the autonomous 1x default, unchanged. Kelly capped
    #     downward, then the margin cap. An unattended agent sizes by risk, not by
    #     leverage.
    #
    # BOTH keep the mandatory ATR stop (invariant 3). Under broker-style the stop is
    # what bounds the amplified downside: a stop-out loses ~= leverage x stop%, well
    # inside the liquidation distance, and that symmetry (a 2% move is +/-10% at 5x)
    # is the risk the operator accepts by choosing leverage.
    if session_leverage is not None:
        fraction = active_capital_fraction()
        deployed = _deployed_margin(portfolio.open_positions if portfolio else [])
        cash = float(portfolio.cash) if (portfolio and portfolio.cash is not None) else None
        account_capital = (cash + deployed) if cash is not None else equity
        pool_margin = fraction * account_capital
        available_margin = max(0.0, pool_margin - deployed)

        # THE ALLOCATION IS HONOURED EXACTLY. 100% MEANS 100%.
        #
        # This used to divide by the 1.2x margin buffer, so an operator choosing
        # "100%" got 83.3% of their balance deployed and no explanation. Their
        # report was exact: "I chose 100% allocation but it only takes some
        # amount." A control that silently delivers five-sixths of what it says is
        # worse than one that refuses.
        #
        # THE BUFFER'S ORIGINAL JOB IS NOW DONE PROPERLY ELSEWHERE. It was a proxy
        # for "make sure the stop is reachable before a margin call", and two
        # things now guarantee that directly rather than by withholding capital:
        # `liquidation_safe_leverage` above caps leverage until the stop provably
        # sits inside the liquidation distance, and `MARGIN_MODE=isolated` bounds
        # each position to its own margin so free cash is not what protects it.
        #
        # ONLY THE ENTRY FEE IS RESERVED. `portfolio_store.apply_paper_fill`
        # refuses a fill when `margin + fee > free_cash`, so sizing to literally
        # the whole balance would produce a position the book then declines — a
        # trade that passes every risk check and silently never opens. The reserve
        # is the fee itself plus a hair, not a fraction of the account.
        # THE RESERVE WAS COMPUTED ON CASH AND THE FEE IS CHARGED ON NOTIONAL,
        # SO AT 10x IT WAS ABOUT SEVEN TIMES TOO SMALL (F2).
        #
        # `apply_paper_fill` refuses when `margin + fee > free_cash`, and its
        # fee is `notional x taker` = `margin x leverage x taker`. Reserving
        # `cash x taker x 1.5` covers that only at 1x. Measured on the live $3
        # book at 10x: margin 2.82 + fee ~0.014 against cash 2.83, so the book
        # refused the fill — while the plan had already passed every risk check
        # and a REAL demo order stood behind it. `_execute_tar` then published
        # ORDER_FILLED anyway (the documented "mirrored -> publish and log
        # CRITICAL" branch), leaving the watch list holding a position the book
        # had never recorded. Equity, the dashboard and the session's progress
        # toward its target were all computed from a book missing the position
        # the agent was managing.
        #
        # Solve it exactly instead of guessing a fraction:
        #
        #     margin + margin x leverage x taker  <=  usable_cash
        #     margin x (1 + leverage x taker)     <=  usable_cash
        #     margin                              <=  usable_cash / (1 + L x t)
        #
        # The 1.5 hair stays on top of the fee term, for rounding and for a
        # venue whose taker differs by a basis point from the modelled one.
        usable_cash = cash if cash is not None else account_capital
        _lev = max(1.0, float(session_leverage or 1))
        _fee_per_margin = _lev * taker_rate() * 1.5
        affordable_margin = usable_cash / (1.0 + _fee_per_margin)
        per_trade_margin = min(available_margin, max(0.0, affordable_margin))

        if per_trade_margin <= 0.0:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[
                        f"the session's {fraction * 100:.0f}% capital pool is fully "
                        f"deployed: {deployed:,.2f} of a {pool_margin:,.2f} margin pool is "
                        f"already in open positions. No new position opens until one closes."
                    ],
                    checks={
                        "CapitalPool": {
                            "status": "reject",
                            "detail": (
                                f"{fraction * 100:.0f}% allocation, "
                                f"{deployed:,.2f}/{pool_margin:,.2f} margin deployed."
                            ),
                        }
                    },
                )
            }

        # A single-symbol session deploys the whole available pool on its one
        # position — that is what "use 100% of my balance" means. Notional is that
        # margin times leverage; quantity follows from the entry price.
        notional = per_trade_margin * leverage

        # ---- SIZE TO THE VaR LIMIT RATHER THAN BE REFUSED BY IT --------------
        #
        # THIS IS WHY THE AGENT WENT TWO DAYS WITHOUT A TRADE.
        #
        # The CRO enforces spec Section 18's "99% 24h VaR must never exceed 5% of
        # equity". This node sized the full allocation and the CRO then refused
        # it — two gates disagreeing over one quantity, and the loser was every
        # trade. Read from the live system on 2026-09-28, a session on XRP/USDT
        # at 100% allocation and 10x:
        #
        #     9,926 cycles, 0 trades
        #     75 risk_events, ALL `GLOBAL_VAR_LIMIT`, verbatim:
        #       "a 1.89% adverse move (stop 1.26% away x1.5 slippage allowance)
        #        on $249812.48 notional is $4709.69, above the 5.0% of $25000.00
        #        equity limit ($1250.00). The largest notional that fits is
        #        $66302.81 (2.65x equity)"
        #
        # The VaR limit is a SIZE limit, and the correct response to a size limit
        # is a smaller size. That is categorically different from the refusals
        # above it — the tradeable-instrument gate, session scope, the HTF
        # alignment check — which are properties of the INSTRUMENT or the SESSION
        # and must never be reachable by proposing a smaller trade. This one is
        # reachable by exactly that, and refusing instead of shrinking turned a
        # risk limit into an outage.
        #
        # THE POLICY IS UNCHANGED AND STILL BINDING. The position is capped at
        # precisely what 5% of equity buys at this stop distance; it is not
        # loosened, it is applied earlier and constructively. The CRO still
        # re-checks independently — it is the authority, and this is not a
        # substitute for its veto. What changes is that the gateway no longer
        # hands it something it is guaranteed to reject.
        #
        # AND IT IS REPORTED, not silent. `position_size_detail` already exists
        # because "a size that ignores the risk setting is visible instead of
        # silent" — the same reasoning applies twice over here, since the
        # operator explicitly chose an allocation this then reduces.
        var_note = ""
        adverse_move, move_basis = cro_adverse_move(
            thesis.entry_price, thesis.stop_loss
        )
        var_budget = account_capital * max_portfolio_var_fraction()
        # HEADROOM, AND IT IS NOT SUPERSTITION — the first version of this cap
        # sized to EXACTLY the budget and the CRO rejected it anyway:
        #
        #   on $66137.57 notional is $1250.00, above the ... limit ($1250.00)
        #
        # Two reasons, and neither is avoidable by being more careful with
        # floats. The CRO never receives a notional: it receives a SIZE and
        # re-derives `size * entry`, so the value it judges has been through
        # `notional -> size -> notional` and differs in the last bits. And
        # `Venue.check_size` quantises to the instrument's step, which can round
        # UP. Sizing to a boundary another component recomputes and compares with
        # a strict `>` is a coin flip on the last bit; 0.5% of the budget buys
        # certainty for a cost nobody can measure.
        max_notional = (
            var_budget * VAR_HEADROOM / adverse_move if adverse_move > 0 else notional
        )
        # THE ALLOCATION GOVERNS A SESSION TRADE (the operator's report: "i
        # choose 100% allocation ... but it only takes some amount").
        #
        # Measured on $5 at 10x before this: a 1.3% stop deployed 3.06 of 5.00.
        # The VaR cap was the last reducer standing after the regime leverage
        # cap and the volatility haircut became the operator's own.
        #
        # The CRO reads the SAME predicate, so skipping here cannot hand it a
        # plan it is guaranteed to veto — the two-gates-disagree outage this
        # block's own comment documents.
        #
        # THE CAP IS STILL COMPUTED AND REPORTED when it is skipped, because
        # turning a reduction off must not also stop recording what it would
        # have done — the arrangement REQUIRE_HTF_ALIGNMENT and the
        # entry-extension gate both use.
        allocation_governs = honour_session_allocation() and session_leverage is not None
        if notional > max_notional > 0 and allocation_governs:
            var_note = (
                f" ALLOCATION HONOURED: the VaR cap would have sized this to "
                f"{max_notional:,.2f} notional ({max_notional / leverage:,.2f} margin, "
                f"{max_notional / leverage / account_capital * 100:.1f}% of the account), "
                f"but {HONOUR_ALLOCATION_VAR} is on and this is an operator session, so "
                f"the chosen {fraction * 100:.0f}% allocation stands. A stop-out on this "
                f"position costs about {notional * adverse_move / account_capital * 100:.1f}% "
                f"of the account."
            )
            logger.warning(
                "Risk Gateway honoured the %.0f%% allocation on %s: %.2f notional "
                "(the VaR cap would have been %.2f). A stop-out costs ~%.1f%% of equity.",
                fraction * 100, symbol, notional, max_notional,
                notional * adverse_move / account_capital * 100,
            )
        elif notional > max_notional > 0:
            capped_margin = max_notional / leverage
            var_note = (
                f" VaR-CAPPED: the {fraction * 100:.0f}% allocation at {leverage}x asks for "
                f"{notional:,.2f} notional, but a {adverse_move * 100:.2f}% adverse move "
                f"({move_basis}) on that is {notional * adverse_move:,.2f} — above the "
                f"{max_portfolio_var_fraction() * 100:.1f}% of {account_capital:,.2f} equity "
                f"limit ({var_budget:,.2f}). Sized down to {max_notional:,.2f} notional "
                f"({capped_margin:,.2f} margin, {capped_margin / account_capital * 100:.1f}% of "
                f"the account). Lower the leverage or raise MAX_PORTFOLIO_VAR_FRACTION to "
                f"deploy the full allocation."
            )
            logger.warning(
                "Risk Gateway VaR-capped %s: %.2f -> %.2f notional (%.2f%% adverse move, "
                "%.1f%% equity budget).",
                symbol, notional, max_notional, adverse_move * 100,
                max_portfolio_var_fraction() * 100,
            )
            per_trade_margin = capped_margin
            notional = max_notional

        # ---- AND THE BOOK'S OWN CAPACITY -------------------------------
        #
        # RISK SIZING IS PROPORTIONAL AND THAT IS ONLY HALF OF "WORKS AT ANY
        # BALANCE". Every trade risks `equity x VaR`, so the percentage at
        # stake is identical at $2 and at $2,000,000 — correct, and blind to
        # the market. At $2m the live VaR sizes an $8,000,000 notional MARKET
        # order on SOL/USDT, and nothing in this system checked whether such an
        # order could fill: there was no maximum size check and no liquidity
        # check anywhere.
        #
        # That order walks the whole visible book and fills percent away from
        # the price the decision was made at — which makes the computed stop a
        # fiction, because the position is already past it on arrival. A stop
        # is a promise about how much a trade can lose, so an order that moves
        # the market breaks that promise before the stop is ever tested. That
        # is why this belongs here, beside the other risk limits, and not in
        # execution.
        #
        # It reads the book the single fetch point already put on the snapshot,
        # so it costs no market-data call and stays replay-safe (Section 39.4).
        # An unreadable book leaves the size ALONE rather than refusing: the
        # VaR cap and the venue minimum still apply, and turning a feed outage
        # into a halt would be a worse failure than the one being prevented.
        depth = _depth_cap(thesis, snapshot)
        if depth.notional is not None and 0 < depth.notional < notional:
            capped_margin = depth.notional / leverage
            var_note += (
                f" DEPTH-CAPPED: the book can only absorb {depth.notional:,.2f} "
                f"notional within the slippage tolerance ({depth.reason}), so the "
                f"order was sized down from {notional:,.2f}. A larger order would "
                f"fill past its own stop."
            )
            logger.warning(
                "Risk Gateway depth-capped %s: %.2f -> %.2f notional (%s).",
                symbol, notional, depth.notional, depth.reason,
            )
            per_trade_margin = capped_margin
            notional = depth.notional

        size = notional / thesis.entry_price
        sizing = {
            "rule": "broker-style",
            "fraction": None,
            "detail": (
                f"{fraction * 100:.0f}% of {account_capital:,.2f} = {per_trade_margin:,.2f} "
                f"margin at {leverage}x = {notional:,.2f} notional (broker-style; a +2% move "
                f"is +{2 * leverage:.0f}% of this pool)." + var_note
            ),
        }
    else:
        # Kelly, capped downward only. `decision.probability` is the ONLY honest win
        # probability this system has, and it is None until 20 trades have resolved —
        # in which case `kelly_risk_fraction` falls back to fixed-fractional and says
        # so. Feeding it the panel confidence instead would be sizing on a number that
        # is not a win rate, which is the fabrication Phase 27 exists to prevent.
        sizing = kelly_risk_fraction(
            win_prob=decision.probability,
            payoff_ratio=2.0,
            fallback=DEFAULT_RISK_FRACTION,
        )

        if sizing["fraction"] <= 0.0:
            return {
                "risk_assessment": RiskAssessment(
                    approved=False,
                    rejection_reasons=[f"sizing returned zero: {sizing['detail']}"],
                    checks={
                        "PositionSize": {"status": "reject", "detail": sizing["detail"]},
                    },
                )
            }

        size = calculate_position_size(
            equity=equity,
            price=thesis.entry_price,
            atr=atr,
            risk_per_trade_percent=sizing["fraction"],
        )

    # VOLATILITY SCALES THE SIZE DOWN, NEVER UP.
    #
    # `RISK_MULTIPLIER` is <= 1.0 for every regime by construction. A multiplier
    # above 1.0 would mean "this market is quiet, so take a bigger position",
    # which converts a risk control into a leverage source — and quiet markets are
    # precisely where the next expansion begins.
    #
    # Applied AFTER the risk-budget calculation rather than folded into
    # `risk_per_trade_percent`, so the trace shows both the budgeted size and what
    # volatility did to it. Folding them would make the reduction invisible.
    # **AND IN BROKER MODE IT NO LONGER DOES, AT THE OWNER'S REQUEST.**
    #
    # This is the SECOND reduction applied to an operator's chosen allocation,
    # after the VaR cap, and the two compound: HIGH volatility multiplies by
    # 0.6, so a 100% allocation already VaR-capped to 62% becomes 37%. The
    # operator's report — *"i choose 100% allocation from my fund but it choose
    # only some amount"* — is the sum of both.
    #
    # THE DISTINCTION IS WHO CHOSE THE SIZE.
    #
    #   RISK-BASED (no session)  nobody chose anything: the agent is unattended
    #                            and sizes itself, so a volatility haircut is
    #                            the system exercising its own judgement. KEPT.
    #   BROKER-STYLE (a session) the operator explicitly selected an allocation
    #                            and a leverage. Scaling that down by a table
    #                            they cannot see is the same "silently delivers
    #                            something other than what was selected" failure
    #                            as the margin buffer and the regime leverage
    #                            cap.
    #
    # The multiplier is still COMPUTED and REPORTED in both modes, so turning
    # the reduction off does not stop recording what it would have done — the
    # arrangement `REQUIRE_HTF_ALIGNMENT` and the entry-extension gate both use.
    #
    # `VOLATILITY_SIZE_HAIRCUT=true` restores it for a session. The VaR cap, the
    # liquidation cap, the depth cap and the mandatory stop are all unaffected:
    # this removes a preference, not a bound.
    volatility_multiplier = 1.0
    volatility_haircut_note = ""
    if volatility is not None:
        volatility_multiplier = max(0.0, min(1.0, volatility.risk_multiplier))
        if volatility_multiplier < 1.0:
            operator_sized = session_leverage is not None
            if operator_sized and not volatility_haircut_enabled():
                volatility_haircut_note = (
                    f"the {getattr(volatility, 'regime', '?')} volatility regime would "
                    f"scale this position to {volatility_multiplier * 100:.0f}% of the "
                    f"size, and VOLATILITY_SIZE_HAIRCUT is off, so the session's own "
                    f"allocation stands"
                )
                logger.info(
                    "Volatility haircut NOT applied to %s (%s): %s",
                    symbol, getattr(volatility, "regime", "?"), volatility_haircut_note,
                )
            else:
                size = size * volatility_multiplier

    if size <= 0:
        budget = (
            f"the {sizing['fraction'] * 100:.2f}% risk budget of ${equity:,.2f}"
            if sizing.get("fraction") is not None
            else f"the {sizing['rule']} pool ({sizing['detail']})"
        )
        return {
            "risk_assessment": RiskAssessment(
                approved=False,
                rejection_reasons=[
                    f"computed size is {size} — {budget} does not support even the "
                    f"smallest position at this stop distance"
                ],
                checks={
                    "PositionSize": {
                        "status": "reject",
                        "detail": f"size {size} at {sizing['rule']} sizing",
                    },
                },
            )
        }

    side = "buy" if decision.direction == "LONG" else "sell"

    # ---- validate the size that was just computed -------------------------
    validation = validate_trade(
        {
            "symbol": symbol,
            "qty": size,
            "price": thesis.entry_price,
            "equityUsd": equity,
            "klines": bars_15m,
            "side": side,
            "tab": tab,
            "requestedLeverage": leverage,
            # 'broker' when an operator session is driving this trade, so the soft
            # notional/exposure/per-trade caps scale with leverage (the pool, the
            # margin buffer and the mandatory stop are the real controls). 'risk' for
            # the autonomous 1x path, which keeps the original 50% / 100% / 3% caps.
            "sizingMode": "broker" if session_leverage is not None else "risk",
            "intent": "open",
            # Supplied so the Phase 28 checks actually run. `openPositions` being a
            # list (even empty) rather than None is what distinguishes "measured, no
            # positions" from "not supplied".
            "openPositions": list(portfolio.open_positions or []),
            "freeMarginUsd": portfolio.cash,
            "tradeLedger": _ledger(tab),
        },
        # See the module docstring: the graph has every input, so a check that
        # cannot run is a bug here, not a caller limitation.
        strict=True,
    )

    assessment = RiskAssessment(
        approved=validation.approved,
        rejection_reasons=list(validation.rejection_reasons),
        caution_notes=[
            *validation.caution_notes,
            f"sizing rule: {sizing['rule']} — {sizing['detail']}",
        ],
        checks={
            **{
                name: {"status": check.status, "detail": check.detail}
                for name, check in validation.checks.items()
            },
            # RECORDED ON EVERY APPROVAL, GATE OR NO GATE (review Issue 14).
            #
            # The whole point of separating "best available candidate" from
            # "approved for real money" is lost if the distinction only exists
            # when a flag is on. `status: "info"` because it is a STATEMENT, not
            # a check that passed — CANDIDATE is the normal state here and must
            # not render beside a passing risk check as though it were one.
            # THE LEVERAGE THE OPERATOR CHOSE, AND WHAT WOULD HAVE MOVED IT.
            # Reported whether or not the regime cap is on, so an operator who
            # selects 10x can always see which number actually traded and why.
            **({
                "AllocationHonoured": {
                    "status": "info",
                    "detail": volatility_haircut_note,
                }
            } if volatility_haircut_note else {}),
            **({
                "LeverageHonoured": {
                    "status": "info",
                    "detail": vol_cap_note,
                }
            } if vol_cap_note else {}),
            **({
                "StrategyApproval": {
                    "status": "info",
                    "detail": (
                        f"{approval.status}: {approval.reason}. This is a statement "
                        f"about EVIDENCE, not a risk check — the trade was sized and "
                        f"validated normally."
                    ),
                }
            } if approval is not None else {}),
        },
        stop_loss=thesis.stop_loss,
        take_profit=thesis.take_profit,
    )

    out: Dict[str, Any] = {"risk_assessment": assessment}

    if not validation.approved:
        logger.info(
            "Risk gateway REJECTED %s %s %.8g on %s: %s",
            decision.direction, thesis.strategy, size, symbol,
            "; ".join(validation.rejection_reasons),
        )
        # No plan on a rejection. An unapproved `ExecutionPlan` sitting in state is
        # an object shaped exactly like an approved one, and the only thing stopping
        # a downstream reader acting on it is that reader remembering to check a
        # separate field. Not producing it removes the question.
        return out

    out["execution_plan"] = ExecutionPlan(
        entry_context=build_entry_context(
            symbol=symbol,
            technical=state.get("technical_analysis"),
            regime_state=state.get("market_regime"),
            volatility=state.get("volatility"),
            strategy=thesis.strategy,
            # Restored: the HTF-trend and BTC-benchmark context, so the trade row
            # records WHY as well as WHAT. Safe when None.
            market_context=market_context,
            entry_extension=extension,
            ema_trend=ema_trend,
            daily_trend=daily,
        ),
        symbol=symbol,
        side=side,
        size=size,
        leverage=leverage,
        stop_loss=thesis.stop_loss,
        take_profit=thesis.take_profit,
        tab=tab,
        idempotency_basis=_idempotency_basis(state, decision, side, size),
    )
    logger.info(
        "Risk gateway APPROVED %s %s %.8g on %s at %.8g (stop %.8g, %gx, %s) — "
        "%d check(s) passed, %d caution(s)",
        decision.direction, thesis.strategy, size, symbol, thesis.entry_price,
        thesis.stop_loss, leverage, sizing["rule"],
        sum(1 for c in validation.checks.values() if c.status == "pass"),
        len(assessment.caution_notes),
    )
    return out


# ---------------------------------------------------------------------------
# Exits
# ---------------------------------------------------------------------------

def _exit_plan(
    state: TradingState,
    decision: Any,
    portfolio: Any,
    symbol: str,
    tab: str,
) -> Dict[str, Any]:
    """An unconditionally-approved close. Invariant 4.

    Routed through `validate_trade(intent='close')` rather than skipping the
    gateway entirely, so the bypass is recorded as a check in the assessment. An
    exit that simply had no `risk_assessment` would be indistinguishable in the
    trace from a gateway that crashed.

    The size is the held quantity, read from the portfolio. If it cannot be read
    the plan is still produced with `size=None` and the reason recorded — a close
    the executor must size itself is far better than no close at all.
    """
    validation = validate_trade({"intent": "close", "symbol": symbol}, strict=False)

    held = 0.0
    # THE DIRECTION COMES FROM `side`, NOT FROM THE SIGN OF `qty` (F27).
    #
    # The book stores a POSITIVE quantity plus an explicit `side` — the field
    # was added precisely because it could not represent a short otherwise. So
    # `"sell" if held > 0 else "buy"` reads every SHORT as a long, and the exit
    # plan for a held short came out as a SELL. On the fallback close path
    # (`execution_service._close`, used when the monitor is not tracking the
    # position) that order ADDS TO THE SHORT instead of closing it.
    #
    # CLAUDE.md records this exact bug being fixed in the Supervisor. This copy
    # was missed, and it is one-sided and therefore invisible from the winning
    # side: longs exit correctly and always did.
    held_side = None
    base = str(symbol).split("/")[0].upper()
    unreadable: List[str] = []
    for pos in (portfolio.open_positions if portfolio else []) or []:
        if str(pos.get("symbol", "")).split("/")[0].upper() != base:
            continue
        try:
            raw_qty = float(pos["qty"])
            held += abs(raw_qty)
            # BOTH REPRESENTATIONS, PREFERRING THE EXPLICIT ONE.
            #
            # The book stores a POSITIVE quantity plus `side` — the field was
            # added because a short could not be represented otherwise. An
            # older row (and several test fixtures) carries a SIGNED quantity
            # and no side. Reading only the sign was F27; reading only `side`
            # would silently turn every legacy short into a long, which is the
            # same bug wearing the fix's clothes.
            explicit = pos.get("side")
            if explicit:
                held_side = str(explicit).lower()
            elif held_side is None:
                held_side = "sell" if raw_qty < 0 else "buy"
        except (KeyError, TypeError, ValueError):
            unreadable.append(str(pos.get("symbol")))
    if held_side is None:
        held_side = "buy"

    caution = list(validation.caution_notes)
    if unreadable:
        caution.append(
            f"could not read the held quantity for {', '.join(unreadable)}; the "
            f"executor must determine the size to close"
        )
    if held == 0.0:
        caution.append(
            "no held quantity could be determined for this symbol, so the plan "
            "carries size=None rather than a guessed quantity"
        )

    assessment = RiskAssessment(
        approved=True,
        rejection_reasons=[],
        caution_notes=caution,
        checks={
            name: {"status": check.status, "detail": check.detail}
            for name, check in validation.checks.items()
        },
    )

    # Opposite side to the held direction: closing a long is a sell, and
    # closing a SHORT is a buy. Derived from the stored `side`, never from the
    # sign of the quantity — see the note above.
    side = "sell" if held_side == "buy" else "buy"

    logger.info(
        "Risk gateway APPROVED EXIT on %s (%s %s) — risk checks NOT applied, "
        "invariant 4: a close is never blocked",
        symbol, side, "unknown size" if held == 0.0 else f"{abs(held):.8g}",
    )

    return {
        "risk_assessment": assessment,
        "execution_plan": ExecutionPlan(
            symbol=symbol,
            side=side,
            size=abs(held) if held != 0.0 else None,
            # Never levered up to close. Reducing an existing position does not
            # require leverage, and requesting it on an exit would be a way for a
            # close to increase exposure.
            leverage=1,
            # No stop or target on a close — it IS the exit.
            stop_loss=None,
            take_profit=None,
            tab=tab,
            idempotency_basis=_idempotency_basis(state, decision, side, held),
        ),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ledger(tab: str) -> Optional[List[Dict[str, Any]]]:
    """Today's realised P&L source for the daily-loss check, FOR ONE BOOK.

    Returns None — not `[]` — when the store cannot be read, because an empty
    ledger means "no trades closed today" and an unreadable one means "unknown".
    In strict mode the first passes the check and the second rejects, which is the
    correct difference.

    FILTERED BY TAB, AND THAT IS A REAL-MONEY DISTINCTION. This used to hand
    `validate_trade` the whole ledger regardless of which book was being gated,
    so a bad day on PAPER counted against the real book's daily-loss limit and
    halted real trading, while a bad day on REAL money halted paper testing.
    Neither is a measurement of the book being gated. It did not bite before only
    because nothing wrote the ledger at all — connecting the close path is what
    turned this reader on.
    """
    try:
        from backend.services.ai_memory import ledger_for_tab

        return ledger_for_tab(tab)
    except Exception as exc:  # noqa: BLE001 - never guess a P&L history
        logger.warning("Risk gateway could not read the trade ledger: %s", exc)
        return None


def _idempotency_basis(
    state: TradingState, decision: Any, side: str, size: Optional[float]
) -> str:
    """A stable key derived from DECISION IDENTITY, never from thread_id.

    Section 39.3. A thread id changes on every run, so a basis derived from it
    would let the same decision be submitted twice after a restart — which for an
    order means opening the position twice.

    `run_id` is included, so a genuinely new run produces a new key even for an
    identical decision. That is the intended tradeoff: the guard is against
    double-submitting ONE decision (a retry, a resumed checkpoint), not against a
    later run reaching the same conclusion, which is a real second decision.
    """
    raw = "|".join(
        str(part) for part in (
            state.get("run_id"),
            state.get("symbol"),
            decision.action,
            decision.direction,
            side,
            f"{size:.10g}" if size is not None else "unsized",
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def register_risk_gateway_node() -> None:
    register_node(
        NodeContract(
            name=RISK_GATEWAY_NODE,
            reads=(
                "decision", "trade_thesis", "portfolio_state", "market_data",
                "technical_analysis", "symbol", "run_id",
                # The volatility layer gates entry and scales size. Declared so a
                # contract check fails loudly if the node is ever removed from the
                # graph, rather than the gateway silently sizing without it.
                "volatility",
            ),
            writes=("risk_assessment", "execution_plan"),
            purpose=(
                "Size the position, then run spec Section 11's nine deterministic "
                "checks. Produces an inert ExecutionPlan on approval. Never places "
                "an order; never blocks a close."
            ),
            deterministic=True,
            phase=28,
        ),
        gate,
    )
