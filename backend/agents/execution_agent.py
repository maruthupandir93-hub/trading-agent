import datetime
import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional

from backend.algorithms.execution import score_execution, twap_order_slicer
from backend.core.agent_base import BaseAgent
from backend.core.config import settings
from backend.core.db import get_db_pool
from backend.core.system_state import may_open_new_position
from backend.models.events import EventType, BaseEvent, TarApprovedEvent, OrderRoutedEvent, OrderFilledEvent
from backend.services.exchange_client import get_exchange_client
from backend.services.fees import modelled_fee, resolve_fee

logger = logging.getLogger(__name__)

# Spec Section 19: "Slippage Circuit Breaker: If slippage on a market order
# > 0.5% (50 bps), halt execution of the remaining split chunks and request a
# new TAR from the Supervisor."
SLIPPAGE_CIRCUIT_BREAKER_BPS = 50.0

# Spec Section 19: TWAP over 15 minutes when an order is large enough to move
# the book. The size threshold is in base units and is a placeholder for the
# spec's "2% of 5-minute average volume" — that volume figure is not carried on
# the TAR, and inventing one would be worse than using an explicit constant.
TWAP_WINDOW_MINUTES = 15
TWAP_INTERVAL_MINUTES = 5
LARGE_ORDER_QTY_THRESHOLD = 10.0


class CloseFill(float):
    """Price-compatible close receipt retaining the venue's identity and size.

    `closed_by_venue` is True when the exchange had ALREADY closed the position
    (a resting stop or take-profit fired) and this receipt carries the exchange's
    own fill rather than an order this process sent. The monitor uses it to
    label the close by the order that actually filled (2026-12-10: two closes of
    the reviewed month carried the monitor's later reason — "take-profit",
    "max-holding-time" — on a fill that was really the break-even stop).
    `fill_time_ms` is when that fill happened, when the exchange said.
    """
    def __new__(cls, price, *, order_id=None, filled_qty=None, exchange=None,
                closed_by_venue=False, fill_time_ms=None):
        value = super().__new__(cls, price)
        value.order_id = order_id
        value.filled_qty = filled_qty
        value.exchange = exchange
        value.closed_by_venue = bool(closed_by_venue)
        value.fill_time_ms = fill_time_ms
        return value



def _configured_venue_name() -> str:
    """The venue this deployment trades, for labelling a fill.

    Falls back to the old literal rather than raising: a label must never stop
    a trade being recorded.
    """
    try:
        from backend.services.venue import configured_venue

        return f"{configured_venue()}_futures"
    except Exception:  # noqa: BLE001
        return "binance_futures"


class ExecutionAgent(BaseAgent):
    def __init__(self, simulation_mode: Optional[bool] = None):
        """The sole gateway to the exchange.

        `simulation_mode` DEFAULTS TO SIMULATION, NOT LIVE.

        It previously defaulted to `False` — meaning live `binance_futures`
        routing — and `main.py` constructed the agent with no arguments, so
        the running system placed real orders by default. Meanwhile
        `settings.LIVE_TRADING` existed and was read by nobody, so setting
        `LIVE_TRADING=false` in .env changed nothing.

        Now: passing an explicit bool still wins (the backtest engine passes
        `simulation_mode=True`), but omitting it derives the mode from
        `settings.LIVE_TRADING`, which itself defaults to false. Every path
        that doesn't deliberately ask for live trading gets simulation.
        """
        super().__init__()
        # TARs this agent actually filled, so the submission record can tell a
        # fill from a refusal (see handle_event). Each id lives only for the
        # duration of its own `_execute_tar` call, so this cannot grow.
        self._filled_tars: set = set()
        # An EXPLICIT argument pins the mode for the life of this agent (the
        # backtest engine passes `simulation_mode=True` and must never be able to
        # go live because someone flipped a setting mid-backtest). `None` means
        # "follow LIVE_TRADING", and that is resolved on every read — see the
        # `simulation_mode` property.
        self._simulation_override = simulation_mode
        self._last_prices = {}
        if self.simulation_mode:
            logger.info("ExecutionAgent started in SIMULATION mode — no real orders will be placed.")
        else:
            logger.warning(
                "ExecutionAgent started in LIVE mode (LIVE_TRADING=true). Orders will be routed "
                "to a real exchange. USE_TESTNET=%s.",
                settings.USE_TESTNET,
            )

    def routes_to_venue(self, tab: str) -> bool:
        """Does an order for THIS position go to a real exchange?

        THE BUG THIS FIXES: every routing decision in this file used to be
        `if self.simulation_mode:` — a PROCESS-WIDE flag — while `tab` was
        carried on the very same call and ignored. So the venue an order reached
        was decided by the operator's current global setting rather than by which
        book the position belongs to, and the two can disagree the moment the
        setting is changed while something is open.

        Measured consequence, on the close path and with real money:

            operator opens a PAPER position          (LIVE_TRADING off)
            operator turns LIVE_TRADING on
            the monitor's stop fires on that paper position
            -> `close_position` takes the LIVE branch, because the flag flipped
            -> a reduce-only market order is sent to MAINNET

        Reduce-only bounds it — it cannot OPEN anything — but it is not harmless:
        if the operator holds a real position in the same symbol, that order
        closes part of the REAL one to satisfy a paper stop. The paper book then
        also books its own simulated close, so both books move on one event and
        neither is right.

        The rule is now BOTH conditions, and each is load-bearing:

          * `tab == "real"` — a paper position has no venue counterpart, so a
            paper order must never reach one.
          * `not self.simulation_mode` — the backtest engine pins
            `simulation_mode=True` and must never place an order however a
            position is labelled.

        FOR AN ENTRY. A CLOSE USES `close_routes_to_venue`, AND CONFLATING THE
        TWO STRANDED REAL POSITIONS -- see that method.
        """
        return tab == "real" and not self.simulation_mode

    def close_routes_to_venue(self, tab: str) -> bool:
        """Does a CLOSE for THIS position go to a real exchange?

        SEPARATE FROM `routes_to_venue` BECAUSE THE SECOND CONDITION IS AN
        ENTRY QUESTION, AND USING IT HERE STRANDED REAL POSITIONS:

            a REAL position is open, real money at the exchange
            the operator turns LIVE_TRADING OFF
            -> `simulation_mode` becomes True
            -> the stop fires and the close takes the SIMULATED branch
            -> the local book records a close and a realised P&L
            -> THE EXCHANGE POSITION IS STILL OPEN and the operator believes
               they are flat

        Turning live trading off is what an operator does when they want LESS
        exposure. It must never be the thing that leaves a position stranded,
        and it must never report a close that did not happen -- the same
        failure as the partial fill this file already refuses to call a close.

        What each condition actually means:

          `tab == "real"`      WHERE THE MONEY IS. Unchanged by any setting.
          `_simulation_override`  NO EXCHANGE EXISTS. The backtest engine pins
                               this explicitly and has no venue behind it, so
                               it is the one thing that may stop a close.

        `LIVE_TRADING` is deliberately NOT consulted. Invariant 4: "Closes/exits
        are never blocked. Not by pause, not by risk checks, not by a Debate
        veto. This holds for real money more, not less."
        """
        if self._simulation_override is True:
            return False
        return tab == "real"

    @property
    def simulation_mode(self) -> bool:
        """Whether orders are simulated. READ AT CALL TIME, NOT AT CONSTRUCTION.

        THE BUG THIS FIXES IS THE DANGEROUS DIRECTION OF A SAFETY TOGGLE
        ----------------------------------------------------------------
        This used to be a plain attribute assigned once in `__init__`:

            self.simulation_mode = (not settings.LIVE_TRADING) if ... else ...

        while `config.set_live_trading`'s docstring asserted the opposite:

            "`ExecutionAgent` reads `settings.LIVE_TRADING` at call time, not
             import time, so the next trade attempt sees the new value."

        It did not. `main.py` constructs one agent at startup and subscribes it to
        the bus, so that instance's mode was frozen at whatever LIVE_TRADING was
        when the process booted. Toggling from the Settings page updated the
        setting, persisted it to .env, reported success — and changed nothing
        about what the running executor actually did.

        Both directions are wrong, and one of them is severe:

          OFF -> ON   the operator believes they are live; orders are simulated,
                      so they think they hold positions they do not hold.
          ON -> OFF   the operator presses "disable live trading", is told it
                      worked, and REAL ORDERS KEEP BEING PLACED with real funds
                      until the process is restarted.

        The second is a safety control that reports success while doing nothing,
        which is worse than not having the control.

        Reading at call time is the same rule `services/execution_service.
        execution_enabled()` already documents for `GRAPH_EXECUTION_ENABLED`, and
        for the same reason: a module-level constant freezes the value at import
        and makes the operator's toggle a no-op until a restart.
        """
        if self._simulation_override is not None:
            return self._simulation_override
        return not settings.LIVE_TRADING

    @property
    def name(self) -> str:
        return "Execution Engine"

    @property
    def purpose(self) -> str:
        return (
            "The sole gateway to the exchange. Handles idempotency and slippage "
            "measurement. Order splitting (TWAP/VWAP) is COMPUTED BUT NOT APPLIED — "
            "see `_execute_tar`; market impact is bounded by the Risk Gateway's "
            "depth cap instead."
        )

    @property
    def permissions(self) -> List[str]:
        return ["ROUTE_ORDERS", "CANCEL_ORDERS"]

    @property
    def inputs(self) -> List[str]:
        return [
            "TAR_APPROVED events (the ONLY authorization it acts on)",
            "TICK_RECEIVED events (last observed price, used as the slippage reference)",
            "Operator kill switch via core/system_state",
            "settings.LIVE_TRADING to decide simulation vs live routing",
        ]

    @property
    def outputs(self) -> List[str]:
        return [
            "ORDER_ROUTED events",
            "ORDER_FILLED events with measured slippage",
            "Rows in the `trades` table, tagged with the TAR's tab (paper or real)",
            "Exchange orders via services/exchange_client — the only component that does this",
        ]

    @property
    def category(self) -> str:
        return "execution"

    @property
    def events_consumed(self) -> List[EventType]:
        return ["TAR_APPROVED", "TICK_RECEIVED"]

    @property
    def events_published(self) -> List[EventType]:
        return ["ORDER_ROUTED", "ORDER_FILLED"]


    @property
    def responsibilities(self) -> List[str]:
        return ["Execute core duties as assigned."]

    @property
    def dependencies(self) -> List[str]:
        return ["MessageBus"]

    @property
    def memory_ttl(self) -> str:
        return "Ephemeral (process lifetime)"

    @property
    def knowledge_sources(self) -> List[str]:
        return ["Internal state"]

    @property
    def prompt_reference(self) -> str:
        return "EXECUTION_DETERMINISTIC_V1"

    @property
    def apis_used(self) -> List[str]:
        return ["None"]

    @property
    def database_tables(self) -> List[str]:
        return ["None"]

    @property
    def metrics_reported(self) -> List[str]:
        return ["Uptime", "Events Processed"]

    @property
    def failure_recovery_strategy(self) -> str:
        return "Restart agent process"

    @property
    def health_status(self) -> str:
        return "Active"


    async def handle_event(self, event: BaseEvent) -> None:
        if event.event_type == "TICK_RECEIVED":
            from backend.models.events import TickReceivedEvent
            if isinstance(event, TickReceivedEvent):
                self._last_prices[event.symbol] = event.price
                
        if event.event_type == "TAR_APPROVED":
            if isinstance(event, TarApprovedEvent):
                # The submission's TERMINAL outcome. `_execute_tar` has many
                # refusal returns and ONE fill (the ORDER_FILLED publish, which
                # records `filled`); anything else that ends the call is a
                # refusal. Recorded here rather than at each return so a future
                # refusal path cannot forget to. Never raises.
                self._filled_tars.discard(str(event.tar_id))
                try:
                    await self._execute_tar(event)
                finally:
                    filled = str(event.tar_id) in self._filled_tars
                    self._filled_tars.discard(str(event.tar_id))
                    if not filled:
                        from backend.services.execution_service import (
                            record_submission_outcome,
                            resolve_graph_decision,
                        )

                        await resolve_graph_decision(
                            str(event.tar_id), filled=False,
                            detail="the executor did not fill this approved TAR",
                        )
                        await record_submission_outcome(
                            tar_id=str(event.tar_id), outcome="not-filled",
                            detail="approved by the CRO; the executor did not fill it "
                                   "(see the execution agent log for the refusal)",
                        )

    async def _execute_tar(self, tar: TarApprovedEvent) -> None:
        logger.info(f"Execution Engine received approved TAR {tar.tar_id}")

        # Operator kill switch, checked at the last possible moment.
        #
        # This check did not exist. `POST /api/dashboard/emergency-stop` set a
        # flag that only `trading_agent.py` read, so the Execution Engine —
        # the one component that actually places orders — carried on routing
        # approved TARs straight through an active emergency stop. A kill
        # switch that the executor doesn't consult is not a kill switch.
        if not may_open_new_position():
            logger.warning(
                "TAR %s NOT executed: system is paused or emergency-stopped by the operator.",
                tar.tar_id,
            )
            return

        side = "buy" if tar.direction == "LONG" else "sell"

        # 1. Idempotency key (spec Section 19).
        #    Derived from tar_id alone, so a retry after a lost response
        #    reuses the same key and the exchange rejects the duplicate
        #    instead of filling twice. It must NOT include a timestamp or
        #    random component — that would make every retry look like a new
        #    order, which is exactly the double-fill this prevents.
        #    Truncated to 36 chars: Binance rejects longer clientOrderIds,
        #    and a rejected order on a retry path would be its own failure.
        idempotency_key = f"exec_{tar.tar_id}"[:36]

        # 2. Order splitting (spec Section 19).
        #
        #    The spec's trigger is "order_size > 2% of the 5-minute average
        #    volume". That volume figure is not on this event, so the trigger
        #    used here is the estimated slippage from
        #    `algorithms/execution.estimate_slippage` against observed depth —
        #    which is the quantity the split is meant to reduce anyway.
        #
        #    Previously this logged "Engaging TWAP execution logic" on a bare
        #    `size > 10.0` threshold while doing nothing at all: the log claimed
        #    a risk control was active when none was.
        # AND THE LOG SAYS WHAT THIS ACTUALLY IS: A MEASUREMENT, NOT A CONTROL.
        #
        # The slices are computed and then NOT EXECUTED — a single market order
        # for the full size is placed below, and there is no scheduler
        # anywhere. The previous line said "splitting %s into %d TWAP slices
        # over %d minutes", which states that a risk control ran.
        #
        # That is the SECOND time this file has claimed an inactive TWAP: the
        # comment above records the first, where "Engaging TWAP execution
        # logic" was logged on a bare `size > 10.0` threshold "while doing
        # nothing at all: the log claimed a risk control was active when none
        # was". Computing real slices and still not placing them is the same
        # claim with better arithmetic behind it.
        #
        # IT IS NOT IMPLEMENTED RATHER THAN SILENTLY DROPPED, and that is a
        # deliberate choice: a real schedule needs partial-fill handling,
        # cancellation, and an answer for the fifteen minutes during which the
        # position exists at a size neither the monitor nor the stop knows
        # about. Half of that is worse than none.
        #
        # WHAT DOES BOUND MARKET IMPACT TODAY is `algorithms/liquidity_cap`,
        # applied in the Risk Gateway: it sizes the order DOWN to what the book
        # can absorb within a slippage tolerance, rather than spreading an
        # oversized one over time. Different mechanism, same purpose, and it is
        # actually applied.
        slices = self._plan_slices(tar.approved_size)
        if len(slices) > 1:
            logger.info(
                "TAR %s: this order would want %d slices of ~%.8g over %d minutes to "
                "limit impact. NOT APPLIED — the full size is sent as one market "
                "order. Impact is bounded instead by the Risk Gateway's depth cap, "
                "which sizes the order to what the book can absorb.",
                tar.tar_id, len(slices), slices[0], TWAP_WINDOW_MINUTES,
            )

        # 3. Route. BY THE POSITION'S OWN BOOK, not by the global flag — see
        # `routes_to_venue`. A paper TAR arriving while LIVE_TRADING is on is
        # simulated, which is what "paper" means.
        to_venue = self.routes_to_venue(tar.tab)
        # THE CONFIGURED VENUE, not a hardcoded Binance (F89). A Bybit
        # deployment recorded every fill as `binance_futures`, so the execution
        # record named a venue the order never reached. The mirror branch below
        # overrides this with its own name.
        exchange_name = (
            _configured_venue_name() if to_venue else "simulated_exchange"
        )
        logger.info(f"Routing order to {exchange_name} with idempotency key {idempotency_key}")

        # Reference price for slippage measurement, captured before routing.
        expected_price = self._last_prices.get(tar.symbol, 0.0)

        order_id = str(uuid.uuid4())
        fill_price = 0.0
        fee = 0.0
        # Filled quantity, tracked separately from the requested size.
        #
        # THE BUG THIS FIXES: `OrderFilledEvent.fill_quantity` was set to
        # `tar.approved_size` — the REQUESTED size. A partial fill was therefore
        # published and persisted as a complete one, so the position on our
        # books differed from the position at the exchange, and the Position
        # Monitor would later try to close a quantity we did not hold.
        filled_qty = 0.0
        # Did a REAL venue order stand behind this fill? True for a live order
        # and for a testnet-mirrored paper order; false for a modelled one. This
        # is what `trades.exchange_order_id` is supposed to encode.
        venue_backed = to_venue

        # Latency measured around the actual exchange round-trip (spec Section
        # 19 requires execution to optimise for latency; it was never measured).
        started_at = time.monotonic()

        if not to_venue:
            fill_price = expected_price
            if fill_price <= 0:
                # No tick seen for this symbol yet. A simulated fill at 0
                # would poison every downstream P&L figure with a
                # meaningless number, so abort instead.
                logger.error(
                    "TAR %s NOT simulated: no observed price for %s yet, so there is no honest "
                    "fill price to simulate against.",
                    tar.tar_id,
                    tar.symbol,
                )
                return
            # ---- TESTNET MIRROR: make the paper fill a REAL fill ------------
            #
            # A simulated fill is booked at the last observed price, instantly,
            # in full — honest bookkeeping and also the most flattering possible
            # execution. No spread crossed, no slippage, no partial fill, no
            # minimum size, no leverage rejection. Every one of those is a real
            # cost that appears on day one of real money and on none of the paper
            # days before it.
            #
            # With the mirror on, this places a real market order on Bybit's
            # TESTNET and books the price the exchange returned. The trade stays
            # paper — same book, same P&L, same panels — but the fill is no
            # longer a model of one.
            #
            # PROPERTY 1 — UNREACHABLE WHILE LIVE_TRADING IS ON — IS NOW AN
            # EXPLICIT TERM IN THIS CONDITION, and it had to become one.
            #
            # It used to be a consequence of the branch's SHAPE: the mirror sat
            # inside `if self.simulation_mode:`, which is false whenever live
            # trading is on. The branch is now chosen by the position's TAB
            # (see `routes_to_venue`), so a paper order reaches here even with
            # LIVE_TRADING on — correctly, since paper is paper. But a structural
            # guarantee that survives only as long as nobody restructures the
            # branch is not a guarantee, so `self.simulation_mode` is spelled out.
            #
            # Connected demo mode must not turn a rejected/unknown venue order
            # into a simulated success. Offline simulation remains explicit.
            from backend.services import paper_testnet

            mirrored = None
            if tar.tab == "paper" and self.simulation_mode and paper_testnet.active():
                mirrored = await paper_testnet.place(
                    symbol=tar.symbol,
                    side=side,
                    qty=tar.approved_size,
                    leverage=tar.approved_leverage,
                    client_order_id=f"pt_{tar.tar_id}"[:36],
                )
                if mirrored is None:
                    logger.error("Demo entry for %s was not confirmed; no fill booked", tar.symbol)
                    return

            if (tar.tab == "paper" and self.simulation_mode
                    and paper_testnet.enabled() and not paper_testnet.active()):
                logger.error("Demo connection requested but unavailable; no fill booked for %s", tar.symbol)
                return

            if mirrored:
                exchange_name = f"{paper_testnet.venue_choice()}_testnet"
                venue_backed = True
                order_id = mirrored["order_id"] or order_id
                fill_price = mirrored["price"]
                filled_qty = mirrored["filled_qty"]
                # The venue's own fee is not read back here: Bybit reports it on
                # the trade record, not the order ack, and a testnet fee schedule
                # is not the mainnet one anyway. The modelled taker rate is the
                # honest figure for a paper book, and `fee_measured=False`
                # already records that no venue confirmed it.
                fee_result = modelled_fee(fill_price * filled_qty)
            else:
                # A simulated order fills completely by definition.
                filled_qty = tar.approved_size
                # Modelled at the configured TAKER rate, via the one module that
                # owns fee arithmetic. This used to be a bare `* 0.0004` — a
                # second, lower fee rate hardcoded here and nowhere else, so the
                # paper book and the backtest disagreed about what a trade costs
                # while both reported the result as P&L. `services/fees` is now
                # the only place the number lives, and `measured=False` records
                # that no venue confirmed it.
                fee_result = modelled_fee(fill_price * tar.approved_size)
        else:
            from backend.services.venue import get_venue

            venue = get_venue()

            # LEVERAGE IS SET ON THE VENUE BEFORE THE ORDER, AND A FAILURE ABORTS.
            #
            # The Risk Gateway sized this position for `approved_leverage`. The
            # exchange applies whatever was last set in its own UI — possibly 20x
            # when the agent sized for 3x. Every margin and liquidation figure the
            # system then computes describes a position that does not exist, and
            # the real one liquidates far closer to entry than anything here
            # believes. Placing the order anyway would be trading on a number we
            # know to be wrong, so this returns instead.
            if not await venue.ensure_leverage(tar.symbol, tar.approved_leverage):
                logger.error(
                    "TAR %s NOT executed: %s would not accept %sx leverage on %s. The position "
                    "was sized for that leverage, so filling it at the venue's current setting "
                    "would stake a different amount of margin than the Risk Gateway approved.",
                    tar.tar_id, venue.id, tar.approved_leverage, tar.symbol,
                )
                return

            # MARGIN MODE, BEFORE LEVERAGE IS COMMITTED TO AND BEFORE THE ORDER.
            #
            # Nothing used to set this, so the venue used whatever its UI was last
            # left on. Under CROSS margin the entire account balance backs every
            # position — one liquidation can reach funds that were never allocated
            # to that trade, which at the 10x ceiling is the difference between
            # losing a position's margin and losing the account.
            #
            # Aborts on an unexplained refusal for the same reason leverage does:
            # opening a real position whose risk containment could not be
            # established is trading on a number we know we do not have. The two
            # cases that are NOT failures — already correct, or pinned by an
            # existing position — are handled inside `ensure_margin_mode`.
            if not await venue.ensure_margin_mode(tar.symbol):
                logger.error(
                    "TAR %s NOT executed: %s would not confirm the margin mode on %s. The "
                    "position's maximum loss would not be bounded by the margin the Risk "
                    "Gateway allocated to it.",
                    tar.tar_id, venue.id, tar.symbol,
                )
                return

            result = await venue.market_order(
                symbol=tar.symbol,
                side=side,
                qty=tar.approved_size,
                reduce_only=False,
                client_order_id=idempotency_key,
                expected_price=expected_price,
            )

            if not result.ok:
                # `ok=False` carries no price by construction, so this cannot be
                # mistaken for a fill the way a fabricated order dict once was.
                logger.error(
                    "TAR %s was NOT filled — %s rejected or failed the order: %s. "
                    "No position was opened and nothing is being recorded as a trade.",
                    tar.tar_id, venue.id, result.error,
                )
                return

            # The venue's step size may have trimmed the size. Booking what was
            # ASKED FOR rather than what filled would leave the local book holding
            # a quantity the exchange does not have, and the reconciler would then
            # report a phantom discrepancy on every tick.
            if result.adjusted_qty is not None and result.requested_qty is not None:
                if abs(result.adjusted_qty - result.requested_qty) > 1e-12:
                    logger.warning(
                        "TAR %s: %s rounded the size from %s to %s to meet %s's step. "
                        "The fill is being booked at the rounded size.",
                        tar.tar_id, venue.id, result.requested_qty, result.adjusted_qty, tar.symbol,
                    )

            order = result.raw or {}
            order_id = result.order_id or order_id
            raw_fill = result.average_price
            if not raw_fill or float(raw_fill) <= 0:
                # An accepted order with no usable fill price. Recording 0.0
                # here would silently book a position at zero cost, showing
                # the entire notional as profit.
                logger.error(
                    "TAR %s: exchange accepted order %s but returned no usable fill price "
                    "(average=%s price=%s). NOT recording a trade — reconcile this order "
                    "against the exchange manually.",
                    tar.tar_id,
                    order_id,
                    order.get("average"),
                    order.get("price"),
                )
                return
            fill_price = float(raw_fill)

            # The ACTUAL filled amount from the exchange. ccxt reports it as
            # `filled`; fall back to `amount` only if absent, and treat a
            # missing/zero value as a non-fill rather than assuming success.
            raw_filled = order.get("filled")
            if raw_filled is None:
                raw_filled = order.get("amount")
            filled_qty = float(raw_filled or 0.0)

            if filled_qty <= 0:
                logger.error(
                    "TAR %s: exchange accepted order %s but reports zero filled quantity. "
                    "NOT recording a trade — reconcile manually.",
                    tar.tar_id, order_id,
                )
                return

            if filled_qty < tar.approved_size * 0.999:
                # Surfaced loudly, and everything downstream uses filled_qty.
                # A partial fill silently recorded as complete leaves the book
                # out of sync with the exchange.
                logger.warning(
                    "PARTIAL FILL on TAR %s: %.8g of %.8g requested (%.2f%%). The remainder was "
                    "NOT re-submitted — downstream records reflect the filled amount only.",
                    tar.tar_id, filled_qty, tar.approved_size,
                    filled_qty / tar.approved_size * 100,
                )

            # The venue's own commission when it reported one, the modelled taker
            # rate when it did not. Resolved AFTER `filled_qty` is known so a
            # partial fill is costed on what actually filled, not on what was
            # requested — a fee modelled on the requested size would overstate the
            # cost of every partial fill.
            #
            # Never fetched with a second HTTP call when absent: that would sit
            # between the fill and the position reaching the stop-loss watch list.
            # An unwatched position is a safety problem; an unmeasured fee is an
            # accounting one. See `services/fees`.
            fee_result = resolve_fee(order, qty=filled_qty, price=fill_price)

        fee = fee_result.cost

        latency_ms = (time.monotonic() - started_at) * 1000.0

        # 4. Slippage, measured rather than reported as zero.
        #    This was hardcoded `slippage_bps=0.0` with the comment
        #    "Calculate if we have expected price" — so the Evaluation layer
        #    received a perfect execution score for every trade, including
        #    badly slipped ones (spec Section 22.4 requires execution to be
        #    scored and that score persisted).
        slippage_bps = self._slippage_bps(expected_price, fill_price, side)

        logger.info(
            "Order %s FILLED on %s at %s (expected %s, slippage %s bps)",
            order_id,
            exchange_name,
            fill_price,
            expected_price or "unknown",
            f"{slippage_bps:.1f}" if slippage_bps is not None else "unmeasurable",
        )

        if slippage_bps is not None and slippage_bps > SLIPPAGE_CIRCUIT_BREAKER_BPS:
            # The fill already happened — this cannot undo it. It flags the
            # execution so the operator and the Evaluation layer see it, and
            # is the hook point for halting remaining chunks once order
            # splitting exists.
            logger.warning(
                "SLIPPAGE CIRCUIT BREAKER: order %s slipped %.1f bps, above the %.0f bps limit. "
                "The fill stands; no further chunks would be sent for this TAR.",
                order_id,
                slippage_bps,
                SLIPPAGE_CIRCUIT_BREAKER_BPS,
            )

        # 5. Score the execution (spec Section 22.4). Computed before the
        #    events so the score can be persisted alongside them.
        quality = score_execution(
            requested_qty=tar.approved_size,
            filled_qty=filled_qty,
            slippage_bps=slippage_bps,
            latency_ms=latency_ms,
        )
        if quality["notes"]:
            logger.info("Execution quality for %s: score=%s. %s",
                        order_id, quality["score"], "; ".join(quality["notes"]))

        await self.publish(OrderRoutedEvent(
            tar_id=tar.tar_id,
            exchange=exchange_name,
            order_id=order_id,
            order_type="MARKET",
            price=fill_price,
            # The requested quantity is correct here — ORDER_ROUTED describes
            # what was sent, ORDER_FILLED describes what came back.
            quantity=tar.approved_size
        ))

        await self._persist_trade(
            str(tar.tar_id),
            tar.symbol,
            side,
            # filled_qty, not approved_size: the trade log must record what
            # actually happened at the exchange.
            filled_qty,
            fill_price,
            # `exchange_order_id` IS THE SYSTEM'S SIMULATED-VS-VENUE
            # DISCRIMINATOR, AND IT WAS NOT DISCRIMINATING.
            #
            # `order_id` is a uuid4 minted at the top of this method and only
            # REPLACED when a venue returns its own id. So it was non-NULL on
            # every row, simulated or not — while this file, the testnet
            # mirror's four documented safety properties, CLAUDE.md and the
            # Settings panel all told the operator that NULL means "no venue
            # order stood behind this row". A property asserted in four places
            # and true in none is worse than an undocumented one: it is the
            # thing you reach for to decide whether a paper result was real.
            #
            # The uuid is still the CORRELATION id on the bus and in
            # `execution_quality` — a simulated fill needs one to be traceable.
            # It simply stops being written into the column that means "the
            # venue acknowledged this".
            (order_id if venue_backed else None),
            tar.tab,
            getattr(tar, "run_id", None),
            getattr(tar, "strategy", None),
            getattr(tar, "entry_context", None),
            # The opening leg's own cost. The close records its own, and
            # `position_monitor` nets BOTH into the realized figure — so this row
            # carries the fee without carrying a pnl, which is what keeps the
            # "a row with a pnl is a realized close" rule intact.
            fee_result.cost,
            fee_result.measured,
        )
        await self._persist_execution_quality(
            str(tar.tar_id), order_id, tar.symbol, exchange_name, quality,
            tab=tar.tab,
        )

        # APPLY THE FILL TO THE PAPER BOOK.
        #
        # THIS WAS MISSING ENTIRELY AND IT IS THE BUG BEHIND HALF THE DASHBOARD.
        # This agent wrote a row to `trades`, handed the position to the monitor,
        # and never touched the book. On the paper account that meant:
        #
        #   * cash sat at its starting figure forever, however many trades filled
        #   * `positions` stayed empty, so there was no unrealized P&L to move
        #     when price moved, and "Open positions" read 0
        #   * `current_equity()` is cash plus marked positions, so a session's
        #     progress toward its target never moved either
        #
        # Three separate "broken panels" for one absent write.
        #
        # PAPER ONLY. A real position lives at the venue and the venue's own
        # balance is the book — writing a second copy here would create exactly
        # the two-disagreeing-books problem reconciliation exists to detect.
        if tar.tab == "paper":
            booked = await self._apply_paper_fill(
                symbol=tar.symbol, side=side, qty=filled_qty, price=fill_price,
                leverage=tar.approved_leverage, reduce_only=False,
            )
            # A REFUSED BOOK WRITE USED TO BE FOLLOWED BY ORDER_FILLED ANYWAY.
            #
            # `apply_paper_fill` refuses an open the account cannot fund — not
            # enough free cash for the margin. That refusal was logged and then
            # ignored: the row was already in `trades`, ORDER_FILLED went out,
            # the monitor began watching a position, and the paper book held
            # nothing. Three components then disagreed about whether a position
            # existed, and the one holding the MONEY was the one that said no.
            #
            # WHAT HAPPENS NEXT DEPENDS ON WHETHER ANYTHING REAL HAPPENED, and
            # the two cases are genuinely different:
            #
            #   modelled fill  — nothing happened anywhere. Stopping here leaves
            #                    the system consistent: no book entry, no watched
            #                    position, no fill event. The `trades` row is
            #                    corrected below rather than left as a phantom.
            #   mirrored fill  — a REAL order stands at the testnet. Suppressing
            #                    the event would leave that position open with
            #                    nothing watching it, which is strictly worse
            #                    than a book that disagrees. So it is published,
            #                    loudly, and reconciliation is the operator's.
            if not booked:
                if not venue_backed:
                    logger.error(
                        "TAR %s NOT opened: the paper book refused the fill (%s %.8g %s @ %.8g). "
                        "No ORDER_FILLED is being published and the trade row is being removed — "
                        "a position the book will not fund must not become one the monitor "
                        "watches.",
                        tar.tar_id, side, filled_qty, tar.symbol, fill_price,
                    )
                    await self._unpersist_trade(str(tar.tar_id))
                    return
                logger.critical(
                    "TAR %s: a REAL order stands at %s for %s but the paper book REFUSED it. "
                    "Publishing the fill anyway so the position is watched — an unwatched real "
                    "position is worse than a book that disagrees. RECONCILE THIS MANUALLY.",
                    tar.tar_id, exchange_name, tar.symbol,
                )

        self._filled_tars.add(str(tar.tar_id))
        from backend.services.execution_service import (
            record_submission_outcome,
            resolve_graph_decision,
        )

        # After `_persist_trade` (above), so the decision's foreign key into
        # `trades` (same id) resolves.
        await resolve_graph_decision(
            str(tar.tar_id), filled=True,
            detail=f"filled {side} {filled_qty} @ {fill_price} on {exchange_name}",
        )

        await record_submission_outcome(
            tar_id=str(tar.tar_id), outcome="filled",
            detail=f"{side} {tar.symbol} at {fill_price} on {exchange_name}",
        )
        await self.publish(OrderFilledEvent(
            tar_id=tar.tar_id,
            exchange=exchange_name,
            order_id=order_id,
            # Carried so downstream consumers don't have to guess. The
            # Reflection agent used to hardcode "BTC/USDT" because these
            # weren't here.
            symbol=tar.symbol,
            side=side,
            tab=tar.tab,
            fill_price=fill_price,
            fill_quantity=filled_qty,
            slippage_bps=slippage_bps if slippage_bps is not None else 0.0,
            fee=fee
        ))

        # 6. Attach the protective stop that Risk approved.
        await self._attach_stop_loss(tar, fill_price, side)

    @staticmethod
    def _plan_slices(total_qty: float) -> List[float]:
        """Split a large order into TWAP slices, or return it whole.

        Uses `algorithms/execution.twap_order_slicer` rather than reimplementing
        the arithmetic. The slices always sum to the original quantity — a
        slicer that lost or invented quantity would under- or over-fill.

        HONEST LIMITATION: the slices are computed and reported, but the
        Execution Engine still submits ONE market order for the full size. Spec
        Section 19's TWAP requires scheduling the chunks over
        TWAP_WINDOW_MINUTES, which needs a scheduler this agent does not have —
        `handle_event` is a single async call that must return. The plan is
        surfaced so the gap is visible and the schedule is ready to drive once a
        scheduler exists, rather than the log claiming a control that isn't
        running.
        """
        if total_qty <= LARGE_ORDER_QTY_THRESHOLD:
            return [total_qty]
        return twap_order_slicer(
            total_qty,
            execution_window_minutes=TWAP_WINDOW_MINUTES,
            interval_minutes=TWAP_INTERVAL_MINUTES,
        )

    async def close_position(
        self, symbol: str, entry_side: str, qty: float, tab: str, reason: str,
        observed_price: Optional[float] = None,
        # The resting stop / take-profit ids the monitor holds, so a
        # close that finds the venue already flat can read the fill those
        # orders produced instead of inventing one. Optional: a caller
        # that does not have them still gets the flat-account handling,
        # just with a recency match instead of an exact one.
        venue_order_ids: Optional[List[str]] = None,
        # The watched position's own id, so a close key cannot be inherited
        # by a LATER position of the same size (F26). Optional: a caller
        # without one keeps the old, position-agnostic key.
        position_id: Optional[str] = None,
        # When THIS position opened, in epoch milliseconds. Bounds the search
        # for a venue-executed exit so a fill from an EARLIER trade on the
        # same symbol can never be blended into this one's price -- a -$5 loss
        # was measured booked as -$37.7 before this. Optional: without it the
        # search still refuses to blend fills more than one close apart.
        opened_ms: Optional[int] = None,
    ) -> Optional[float]:
        """Close an open position. Returns the fill price, or None on failure.

        DELIBERATELY NOT GATED BY `may_open_new_position()`.

        CLAUDE.md invariant 4: closes and exits are never blocked — not by
        pause, not by risk checks, not by an emergency stop, not by a debate
        veto. Refusing to let an operator out of a position they are already in
        is actively harmful, and more so with real money, not less. A stop-loss
        that stops firing the moment the system is paused is not a stop-loss.

        It still routes through this agent rather than letting the Monitor talk
        to the exchange directly, so spec Section 8's rule holds: *"the
        Execution API is a hard chokepoint — no agent talks to an exchange
        directly, ever."* One gateway, two policies — opens are gated, closes
        are not.

        No TAR is required. Requiring one would make an exit dependent on the
        Supervisor and CRO being healthy and unpaused, which is precisely when
        an exit matters most.

        `observed_price` IS THE PRICE THE CALLER DECIDED ON, and passing it fixes
        a real, ordering-dependent bug on the money path.

        A simulated close used to fill at `self._last_prices[symbol]` — this
        agent's own cache, fed by TICK_RECEIVED. The position monitor decides on
        a close from the tick IT received, and both agents subscribe to the same
        event, so whether the two prices agree depends entirely on which agent
        the bus reaches first — which is the order they were constructed in
        `main.py`. CLAUDE.md already says of that ordering: *"Do NOT fix a future
        instance of this by reordering construction in main.py. That works until
        the next reorder and no test can see it."*

        Measured, with the monitor constructed first:

            monitor decided profit-target at 122.0587 (a +0.667% move)
            close filled at 121.25 — the entry price, the executor's stale tick
            booked P&L -18.80 on a WINNING move, almost exactly the round-trip fee

        A target that fires and books a loss the size of the fees is
        indistinguishable from the scratch exits this system spent weeks removing.

        REAL FILLS ARE UNAFFECTED. Below, a live close is a market order and its
        price comes back from the venue; `observed_price` is not consulted, and
        the "realized P&L from the ACTUAL fill, not the trigger price" rule in
        `position_monitor._close` still holds there. For a SIMULATED fill there
        is no separate reality to defer to: the observed price at the moment of
        the decision IS the honest fill, and it is the one the decision was made
        against.

        Falls back to the cache when not supplied, so every existing caller keeps
        working, and refuses when neither is available rather than inventing a
        price (invariant 6).
        """
        exit_side = "sell" if entry_side == "buy" else "buy"
        # THE IDEMPOTENCY KEY MUST NOT OUTLIVE THE POSITION IT BELONGS TO (F26).
        #
        # The key is `(tab, symbol, side, qty, reason)` and the entry was popped
        # only on SUCCESS. So a take-profit close that failed left its id behind,
        # and when the position then exited by stop-loss instead, the
        # take-profit key stayed in the map forever. A LATER position with the
        # same quantity — likely on a minimum-size account, where every position
        # is the same size — then reused that id:
        #
        #   * Bybit rejects it as a duplicate `orderLinkId`.
        #   * On the Binance demo mirror an "unknown" error looks the id up and
        #     can return THE PREVIOUS POSITION'S FILL as this one's.
        #
        # Scoping the key to the position's own identity fixes it at the root:
        # two different positions can no longer collide however they exit, and
        # a genuine retry of THE SAME close still gets the same id, which is
        # what the key is for.
        requests = self.__dict__.setdefault("_close_request_ids", {})
        request_key = (
            str(position_id) if position_id else None,
            tab, symbol, entry_side, float(qty), reason,
        )
        close_id = requests.setdefault(request_key, f"close_{uuid.uuid4().hex[:28]}")
        # BY THE POSITION'S BOOK, not the global flag — and for a CLOSE that
        # means `close_routes_to_venue`, which does NOT consult LIVE_TRADING.
        #
        # Two failures, opposite directions, and this one predicate decides both:
        #
        #   paper closed through the live branch -> a reduce-only order reaches
        #       MAINNET and trims the operator's REAL position in the same
        #       symbol if they hold one.
        #   REAL closed through the simulated branch -> the local book records
        #       a close and a realised P&L WHILE THE EXCHANGE POSITION STAYS
        #       OPEN. That is what happened whenever the operator turned
        #       LIVE_TRADING off with something open: `simulation_mode` flipped
        #       and the close stopped reaching the venue where the money was.
        #
        # Invariant 4 settles it: an exit is never blocked, "for real money
        # more, not less". Only the backtest's explicit override can stop a
        # close, because it has no exchange behind it at all.
        to_venue = self.close_routes_to_venue(tab)
        # THE CONFIGURED VENUE, not a hardcoded Binance (F89). A Bybit
        # deployment recorded every fill as `binance_futures`, so the execution
        # record named a venue the order never reached. The mirror branch below
        # overrides this with its own name.
        exchange_name = (
            _configured_venue_name() if to_venue else "simulated_exchange"
        )

        if not to_venue:
            # The caller's observed price wins. See the note above: the cache is
            # a beat behind whenever the bus reaches this agent after the one
            # that decided to close.
            fill_price = observed_price if (observed_price or 0) > 0 else 0.0
            if fill_price <= 0:
                fill_price = self._last_prices.get(symbol, 0.0)
            if fill_price <= 0:
                logger.error(
                    "Cannot simulate closing %s: no observed price. The position remains OPEN.",
                    symbol,
                )
                return None
            # THE CLOSE IS MIRRORED TOO, and it must be: a mirrored entry that
            # closes only locally leaves a real position open on the testnet
            # account, which then drifts from the paper book and makes every
            # subsequent mirrored trade start from a state nobody recorded.
            # `reduce_only=True` for the same reason the live path sets it —
            # without it a close is just an opposite-side order and any surplus
            # OPENS a position the other way.
            from backend.services import paper_testnet

            close_order_id = None
            close_exchange = None
            closed_by_venue = False
            venue_fill_ms = None
            if (tab == "paper" and self.simulation_mode and paper_testnet.enabled()
                    and not paper_testnet.active()):
                logger.error("Demo close unavailable for %s; keeping position tracked", symbol)
                return None
            if tab == "paper" and self.simulation_mode and paper_testnet.active():
                mirrored = await paper_testnet.place(
                    symbol=symbol,
                    side=exit_side,
                    qty=qty,
                    reduce_only=True,
                    client_order_id=close_id,
                )
                if mirrored:
                    fill_price = mirrored["price"]
                    close_order_id = mirrored.get("order_id")
                    close_exchange = f"{paper_testnet.venue_choice()}_testnet"
                    qty = min(qty, float(mirrored["filled_qty"]))
                else:
                    # THE EXCHANGE MAY HAVE CLOSED IT ALREADY, AND THAT IS NOT
                    # AN ERROR -- IT IS WHAT A RESTING STOP DOING ITS JOB LOOKS
                    # LIKE FROM IN HERE.
                    #
                    # This branch used to `return None` for every refusal, and
                    # the caller reads None as "did not close, retry next
                    # tick". The operator's session sat on that loop for FOUR
                    # DAYS (F1): Binance's resting stop filled the XRP short at
                    # 1.3985 for +0.089, the demo account went flat, and the
                    # monitor then sent a reduce-only order to an account with
                    # no position every twelve seconds. The session never
                    # decided again, because it believed it was holding.
                    #
                    # Two closers exist -- the in-process monitor and the
                    # orders resting at the venue -- and only one of them was
                    # ever heard from. So ASK.
                    flat = await paper_testnet.venue_flat(symbol)
                    if flat is not True:
                        # False = still holding, None = could not ask. Neither
                        # licenses forgetting the position; a timeout that read
                        # as "flat" would abandon a real order with no stop
                        # behind it, which is worse than the retry.
                        return None

                    # It is genuinely flat. Prefer the venue's OWN fill: booking
                    # the monitor's trigger price would invent a number, and the
                    # gap is real money (the live incident's trigger price was
                    # far past where it actually filled).
                    # `since_ms` BOUNDS THE SEARCH TO THIS TRADE.
                    #
                    # Without it the unmatched fallback blended every reducing
                    # fill in a seven-day window into one average -- a -$5 loss
                    # was measured as -$37.7. A fill that predates this position
                    # cannot be its exit.
                    venue_fill = await paper_testnet.exit_fill(
                        symbol,
                        order_ids=venue_order_ids or [],
                        since_ms=opened_ms,
                    )
                    close_exchange = f"{paper_testnet.venue_choice()}_testnet"
                    closed_by_venue = True
                    if venue_fill and (venue_fill.get("price") or 0) > 0:
                        fill_price = float(venue_fill["price"])
                        if (venue_fill.get("qty") or 0) > 0:
                            qty = min(qty, float(venue_fill["qty"]))
                        # The exchange's own order id, so the closing row says a
                        # venue order stood behind it (it was NULL on every
                        # resting-order close before 2026-12-10).
                        close_order_id = venue_fill.get("order_id") or None
                        venue_fill_ms = venue_fill.get("time_ms") or None
                        logger.warning(
                            "%s was ALREADY FLAT at %s -- its resting order closed it at "
                            "%.8g across %d fill(s)%s. Settling the book at the venue's "
                            "own price. This is the normal outcome of a stop or "
                            "take-profit firing, not a failure.",
                            symbol, close_exchange, fill_price,
                            int(venue_fill.get("fills") or 1),
                            "" if venue_fill.get("matched_order")
                            else " (matched by recency, not by order id)",
                        )
                    else:
                        # INVARIANT 6: say which price this is. The position
                        # really did close -- the venue holds nothing -- but the
                        # fill price is ours, not the exchange's, and a reader
                        # comparing this row with the venue's statement must be
                        # able to tell.
                        logger.warning(
                            "%s was ALREADY FLAT at %s and its exit fill could not be "
                            "read, so the book is settled at the price the monitor "
                            "decided on (%.8g). The realised P&L on this row is "
                            "ours, not the exchange's.",
                            symbol, close_exchange, fill_price,
                        )
                if mirrored:
                    logger.info(
                        "Testnet-mirrored close of %s %s %s at %s (%s) — the exchange's "
                        "price, not a modelled one.",
                        exit_side, qty, symbol, fill_price, reason,
                    )

            logger.info(
                "Simulated close of %s %s %s at %s (%s)", exit_side, qty, symbol, fill_price, reason
            )
            # The close has to reach the book too, or cash never receives the
            # realized P&L and the position stays open in the book forever while
            # the monitor has already let it go.
            if tab == "paper":
                await self._apply_paper_fill(
                    symbol=symbol, side=exit_side, qty=qty, price=fill_price,
                    leverage=1.0, reduce_only=True,
                )
            requests.pop(request_key, None)
            return CloseFill(fill_price, order_id=close_order_id,
                             filled_qty=qty, exchange=close_exchange,
                             closed_by_venue=closed_by_venue,
                             fill_time_ms=venue_fill_ms)

        from backend.services.venue import get_venue

        venue = get_venue()
        # Idempotency key includes the reason so a stop-triggered close and a
        # later manual close of the same symbol are distinct orders, while a
        # retry of the SAME close reuses its key.
        client_order_id = close_id

        # `reduce_only=True` IS WHAT MAKES THIS A CLOSE.
        #
        # Without it this is merely an opposite-side market order. If `qty` is even
        # slightly larger than what the venue actually holds — a partial fill, a
        # fee taken in the base asset, a stop that already trimmed the position —
        # the surplus does not close anything. It OPENS a position the other way.
        # The operator asked to flatten and is now short.
        #
        # `Venue._order_params` translates this per venue: Binance hedge mode
        # rejects `reduceOnly` and expresses the same intent through `positionSide`.
        result = await venue.market_order(
            symbol=symbol,
            side=exit_side,
            qty=qty,
            reduce_only=True,
            client_order_id=client_order_id,
            expected_price=self._last_prices.get(symbol, 0.0),
        )
        order = result.raw or {}
        if not result.ok:
            # Loud, because the position is still open and still exposed.
            logger.critical(
                "FAILED TO CLOSE %s (%s %s, reason=%s): %s. THE POSITION IS STILL OPEN and "
                "still carries risk. Manual intervention required.",
                symbol, exit_side, qty, reason, result.error,
            )
            return None

        raw = result.average_price
        if not raw or float(raw) <= 0:
            logger.error(
                "Close order %s for %s was accepted but returned no usable fill price. "
                "Realized P&L cannot be computed — reconcile manually.",
                order.get("id"), symbol,
            )
            return None

        fill = float(raw)

        # A PRICE IS NOT A CLOSE. The checks above prove the venue ACCEPTED the
        # order and told us a price; neither proves it moved the whole position.
        #
        # This returned `fill` — a truthy float — on any accepted order, and the
        # caller (`position_monitor._close`) reads a non-None return as "the
        # position is flat". So a reduce-only close that filled 0 (no liquidity,
        # the position already gone from under us, a venue that acks then does
        # nothing) or filled 30 of 100 was recorded as a completed exit: the
        # watch row was deleted, POSITION_CLOSED was published, a realized P&L
        # was booked against a quantity that never traded — and the residual
        # stayed open at the exchange with NOTHING enforcing its stop. That is
        # the precise failure the resting stop and the monitor both exist to
        # prevent, reached by reporting success.
        #
        # A SHORTFALL RETURNS None, which is the retryable answer. The monitor
        # keeps the position, keeps watching it, and closes again on the next
        # tick; `reduce_only=True` means that retry can only ever shrink what is
        # actually there, so a self-healing retry cannot overshoot into a
        # reversed position. Booking a partial as complete is not recoverable.
        filled = result.filled_qty
        if filled is None:
            # Unknown is not zero and not full. Refusing to guess (invariant 6):
            # an unverifiable close is reported as unfinished so it is retried
            # and reconciled, rather than assumed complete.
            logger.critical(
                "Close order %s for %s was accepted at %s but the venue reported NO filled "
                "quantity. Treating it as INCOMPLETE — the position stays watched and the "
                "close will be retried. Reconcile against the exchange.",
                order.get("id"), symbol, fill,
            )
            return None
        filled = float(filled)
        if filled <= 0:
            return None
        filled = min(filled, qty)

        # A paper-tab position can no longer reach this branch — `routes_to_venue`
        # sends every paper order to the simulated path — but the settle stays so
        # a future caller that passes a real tab for a book-backed position is not
        # silently left with cash that never received its realized P&L.
        if tab == "paper":
            await self._apply_paper_fill(
                symbol=symbol, side=exit_side, qty=filled, price=fill,
                leverage=1.0, reduce_only=True,
            )
        requests.pop(request_key, None)
        return CloseFill(fill, order_id=getattr(result, "order_id", None) or order.get("id"),
                         filled_qty=filled, exchange=getattr(venue, "id", None))

    async def _apply_paper_fill(
        self, *, symbol: str, side: str, qty: float, price: float,
        leverage: float, reduce_only: bool,
    ) -> Optional[Dict[str, Any]]:
        """Move the paper book. Returns the book's own result, or None on failure.

        RETURNS THE RESULT RATHER THAN THE REALIZED P&L, and the change matters:
        an OPEN has no realized P&L, so the old `Optional[float]` return was
        `None` both when the book had happily funded the position and when it had
        REFUSED it. A caller could not tell the two apart, and the open path
        therefore published ORDER_FILLED over a refusal — the trade log, the
        monitor and the book then disagreed about whether a position existed.

        `None` now means exactly one thing: the book did not apply this fill.
        Realized P&L is `result["realized"]` for the callers that want it.

        Never raises. A book write that failed must not unwind a fill that has
        already happened at a venue; it is logged loudly instead, because a book
        that has drifted from the trade log is a real problem — just not one to
        solve by pretending the trade did not happen.
        """
        from backend.services.portfolio_store import apply_paper_fill

        try:
            result = await apply_paper_fill(
                symbol=symbol, side=side, qty=qty, price=price,
                leverage=leverage or 1.0, reduce_only=reduce_only,
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "Paper book NOT updated for %s %s %s @ %s: %s. The trade log and the book "
                "now disagree; cash and equity will be wrong until this is reconciled.",
                side, qty, symbol, price, exc,
            )
            return None

        if not result.get("ok"):
            logger.error(
                "Paper book refused the %s of %s %s @ %s: %s",
                "close" if reduce_only else "open", qty, symbol, price, result.get("reason"),
            )
            return None

        if result.get("unmatchedQty"):
            # An over-sized close. Visible rather than silently clamped: it means
            # the monitor thinks the position is bigger than the book does.
            logger.warning(
                "Close of %s was larger than the book held; %.8g was left unmatched. "
                "The monitor and the paper book disagree on this position's size.",
                symbol, result["unmatchedQty"],
            )

        return result

    async def _unpersist_trade(self, trade_id: str) -> None:
        """Remove a trade row for a fill that did not happen anywhere.

        Used on exactly one path: a MODELLED open that the paper book refused.
        Nothing was sent to any venue and no position exists, so the row is not
        a record of anything — leaving it would put a phantom opening leg in the
        ledger that `annotateTrades` would carry as OPEN forever, and that
        `strategy_performance` would count as an entry with no exit.

        DELIBERATELY NOT REACHABLE FOR A VENUE-BACKED FILL. There the order is
        real and the row is the only local record of it; deleting it would leave
        a real position with no trace at all, which is the failure
        `_persist_trade` already logs an error about when the pool is missing.
        """
        pool = get_db_pool()
        if not pool:
            return
        try:
            async with pool.acquire() as conn:
                await conn.execute("DELETE FROM trades WHERE id = $1", trade_id)
        except Exception as exc:  # noqa: BLE001 - never raise over bookkeeping
            logger.error(
                "Could not remove the trade row for the refused open %s: %s. The ledger now "
                "holds an opening leg for a position that was never funded.",
                trade_id, exc,
            )

    @staticmethod
    def _slippage_bps(expected_price: float, fill_price: float, side: str) -> Optional[float]:
        """Slippage in basis points, signed so that positive is always a COST.

        Returns None when there is no reference price — an unmeasurable
        slippage is reported as unknown, not as zero.

        Side-aware because a fill above the expected price is bad for a buy
        and good for a sell. Taking the absolute difference would report a
        favourable fill as slippage and make execution quality look worse
        than it is; ignoring side entirely would let a systematically bad
        buy-side fill average out against a good sell-side one.
        """
        if expected_price <= 0 or fill_price <= 0:
            return None
        diff = (fill_price - expected_price) if side == "buy" else (expected_price - fill_price)
        return (diff / expected_price) * 10_000

    async def _attach_stop_loss(self, tar: TarApprovedEvent, fill_price: float, side: str) -> None:
        """Place the approved stop as a resting exchange order.

        NOT IMPLEMENTED for live trading, and it says so rather than
        pretending. `stop_loss` now travels all the way here on the approved
        TAR (it previously didn't exist anywhere in the event chain), but
        turning it into a resting `STOP_MARKET` order needs a
        `create_order`-with-`stopPrice` path on the exchange client that does
        not exist yet.

        This matters more than it looks: until it exists, the stop is only
        enforced by this process staying alive and watching the price. If the
        backend dies while a leveraged position is open, there is nothing at
        the exchange to close it — which is the exact failure spec Section
        22.8 says to design against ("the bot goes silent while holding a
        leveraged position"). Logged at WARNING on every live fill so it
        cannot be forgotten.
        """
        exit_side = "sell" if side == "buy" else "buy"
        if self.simulation_mode:
            logger.info(
                "TAR %s simulated: stop-loss %.6g (%s to exit) is tracked in-process only.",
                tar.tar_id,
                tar.stop_loss,
                exit_side,
            )
            return

        # The resting stop IS placed now — by `PositionMonitorAgent._place_resting_stop`
        # when it registers the fill, not here. This used to warn that they were
        # "NOT IMPLEMENTED", which is no longer true and would send a reader
        # looking for a gap that has been closed.
        logger.info(
            "TAR %s filled at %s with an approved stop-loss of %.6g. The position monitor "
            "places the resting reduce-only stop at the venue when it registers this fill.",
            tar.tar_id,
            fill_price,
            tar.stop_loss,
        )

    async def _persist_execution_quality(
        self,
        tar_id: str,
        order_id: str,
        symbol: str,
        exchange: str,
        quality: Dict[str, Any],
        # THE TRADE'S OWN BOOK (F89). This read `settings.execution_tab`, a
        # process-wide setting, so a PAPER fill recorded while LIVE_TRADING was
        # on was labelled `real` — and the rows that say how well execution
        # performed then described the wrong account. Same class as the routing
        # bug the audit found in this file: a value carried on the call and
        # then not used.
        tab: Optional[str] = None,
    ) -> None:
        """Write the execution score to the `execution_quality` table.

        Spec Section 22.4: the score must be *"written back to
        docs/13_DATABASE_SCHEMA.md so the Evaluation layer can use it."* There
        was no such table and no score to write.

        `score` may be NULL. A NULL score means "not measurable", which the
        Evaluation layer must exclude from averages rather than treat as zero —
        a fill with no reference price is not a bad fill.
        """
        pool = get_db_pool()
        if not pool:
            logger.debug("No database pool — execution quality for %s not persisted.", order_id)
            return
        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO execution_quality (
                      tar_id, order_id, ts, symbol, exchange, tab,
                      requested_qty, filled_qty, fully_filled,
                      slippage_bps, latency_ms, score,
                      components_measured, components_total, notes
                    )
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15)
                    ON CONFLICT (order_id) DO NOTHING
                    """,
                    tar_id,
                    order_id,
                    datetime.datetime.utcnow(),
                    symbol,
                    # The venue that actually filled it, not a hardcoded
                    # "binance_futures" — the caller knows which one, including
                    # the testnet mirror and the simulated book.
                    exchange,
                    tab or settings.execution_tab,
                    quality["requestedQty"],
                    quality["filledQty"],
                    quality["fullyFilled"],
                    quality["slippageBps"],
                    quality["latencyMs"],
                    quality["score"],
                    quality["componentsMeasured"],
                    quality["componentsTotal"],
                    json.dumps(quality["notes"]),
                )
        except Exception as e:
            # Logged, not raised: the order already executed. Losing the score
            # costs the Evaluation layer one data point; unwinding the caller
            # would skip the stop-loss attachment that follows.
            logger.error("Failed to persist execution quality for %s: %s", order_id, e)

    async def _persist_trade(
        self,
        trade_id: str,
        symbol: str,
        side: str,
        qty: float,
        price: float,
        exchange_order_id: str,
        tab: str,
        run_id: Optional[str] = None,
        strategy: Optional[str] = None,
        entry_context: Optional[str] = None,
        fee: Optional[float] = None,
        fee_measured: Optional[bool] = None,
    ):
        pool = get_db_pool()
        if not pool:
            # Worth saying out loud: the order is already on the exchange.
            # Silently skipping the write leaves a real position with no
            # local record of it.
            logger.error(
                "Trade %s (%s %s %s @ %s) executed but NOT persisted: no database pool. "
                "This position exists at the exchange with no local record.",
                trade_id, side, qty, symbol, price,
            )
            return

        try:
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO trades
                        (id, ts, tab, symbol, side, qty, price, origin_tag,
                         exchange_order_id, run_id, strategy, entry_context,
                         fee, fee_measured)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14)
                    """,
                    # `tab` comes from the TAR instead of the hardcoded 'real'
                    # this used to pass. Simulated fills were being written
                    # into the trade log as real trades, permanently mixing
                    # simulated and real history in one table.
                    trade_id, datetime.datetime.utcnow(), tab, symbol, side, qty, price,
                    "agent-plan", exchange_order_id,
                    # The graph run that decided this trade, so the detail page
                    # can show the analysis, regime and specialist votes rather
                    # than only the entry and the outcome.
                    run_id,
                    # Attribution. A realised win rate cannot be assigned to a
                    # strategy that was never recorded against the fill.
                    strategy,
                    # What the agent saw. The trade row could otherwise only ever
                    # record WHAT happened, never WHY.
                    entry_context,
                    # THE COST OF THIS FILL, and whether the venue confirmed it.
                    # Every P&L figure in this system was gross before these two
                    # columns — see `services/fees`. `fee_measured` is kept beside
                    # the cost so a modelled paper fee can never be mistaken for a
                    # commission the exchange actually charged.
                    fee, fee_measured,
                )
        except Exception as e:
            logger.error(f"Failed to persist trade {trade_id}: {e}")


# The ONE execution engine. See `get_execution_agent`.
_execution_agent: Optional["ExecutionAgent"] = None


def get_execution_agent() -> ExecutionAgent:
    """The process-wide execution engine. Simulation unless LIVE_TRADING=true.

    A SINGLETON NOW, AND THE REASON IS STATE THIS AGENT ACCUMULATES.
    This used to construct a new agent per call. `main.py` builds one, subscribes
    it to the bus and attaches it to the position monitor — and that instance is
    the only one that ever sees a TICK_RECEIVED, so it is the only one whose
    `_last_prices` is populated.

    Any other caller got an agent that had seen no ticks, and simulating a fill
    through it fails with:

        TAR ... NOT simulated: no observed price for BTC/USDT yet, so there is no
        honest fill price to simulate against.

    which reads as a market-data problem and is actually a second, empty object.
    Spec Section 8 calls this "a hard chokepoint — no agent talks to an exchange
    directly, ever"; a chokepoint that can be instantiated freely is a chokepoint
    in name only.
    """
    global _execution_agent
    if _execution_agent is None:
        _execution_agent = ExecutionAgent()
    return _execution_agent


def reset_execution_agent() -> None:
    """Drop the singleton. For tests only.

    A LIVE_TRADING toggle does NOT need this: `simulation_mode` is a property
    resolved on every read, so the running agent follows the setting without
    being rebuilt. Rebuilding it would also drop `_last_prices` and leave the old
    instance subscribed to the bus.
    """
    global _execution_agent
    # DETACH BEFORE DROPPING. The bus holds a bound method, so releasing the
    # reference alone leaves the old agent subscribed and still receiving
    # events forever — see `BaseAgent.detach`.
    if _execution_agent is not None:
        _execution_agent.detach()
    _execution_agent = None
