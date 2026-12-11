"""Admin / human-in-the-loop API (`/api/admin`).

`agents/trading_agent.py:11` already imported `is_system_paused` from here,
and root `ARCHITECTURE.md` already documents `/pause` and
`/emergency-stop` as existing endpoints — but the module was never written,
so that import raised ImportError and took backend startup with it.

All state lives in `core/system_state.py`; this module is only the HTTP
surface over it. See that module's docstring for why the kill switch is not
owned here (short version: two API modules each holding their own copy of
the pause flag means pausing via one does not stop readers of the other).

Spec Section 22.8 frames the worst case as *"the bot goes silent while
holding a leveraged position"*. These endpoints are the operator's answer
to the inverse case — the bot is very much awake and they want it to stop.
"""

import logging
import math
import os
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from backend.core.auth import auth_status, require_write_auth
# `settings` was USED BY THREE ROUTES AND NEVER IMPORTED, so each raised
# NameError -> HTTP 500:
#
#   GET  /trading-mode           the Settings page's mode display
#   POST /live-trading/enable    turning real-money trading ON
#   POST /live-trading/disable   turning it OFF  <-- the dangerous one
#
# The disable route raised on its FIRST statement, so it failed safe (the flag
# never changed) — but the documented way to switch back to paper over HTTP was
# dead. Found by sweeping every endpoint rather than by any test: nothing
# imported these three functions, so an import-time NameError could not surface.
from backend.core.config import settings
from backend.core.db import get_db_pool

from backend.core.system_state import (
    is_emergency_stopped,
    is_in_observation_mode,
    is_system_paused,
    observation_reason,
    pause,
    resume,
    snapshot,
    trigger_emergency_stop,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Re-exported so `from backend.api.admin import is_system_paused` (the
# existing call site in agents/trading_agent.py) keeps working. The real
# implementation is in core.system_state.
__all__ = ["router", "is_system_paused", "is_emergency_stopped"]


@router.get("/status")
async def get_status() -> Dict[str, Any]:
    """Current kill-switch state, for the dashboard's status indicator."""
    state = snapshot()
    return {
        "status": "success",
        "isPaused": state["is_paused"],
        "emergencyStop": state["emergency_stop"],
        # OBSERVATION MODE WAS THE ONE HALT THIS ROUTE DID NOT REPORT, and it
        # is the one that fired. The operator's agent stopped opening positions
        # for days while this endpoint answered `isPaused: false,
        # emergencyStop: false` — a dashboard showing green over a halted
        # system, which is worse than no indicator because it actively argues
        # against looking further.
        #
        # `may_open_new_position()` is false for all THREE states, so a status
        # route that names two of them is describing a different system from
        # the one the gate reads.
        "observationMode": is_in_observation_mode(),
        "observationReason": observation_reason() or None,
        # Stated explicitly so a UI can't imply that a pause also blocks
        # exits — it does not, by design (CLAUDE.md invariant 4).
        "exitsAllowed": True,
        # Surfaced so an operator can confirm the service is protected rather
        # than assume it. When TRADES_API_KEY is unset this reports it plainly,
        # because "I thought auth was on" is how an open port stays open.
        "auth": auth_status(),
    }


@router.post("/pause", dependencies=[Depends(require_write_auth)])
async def pause_system() -> Dict[str, Any]:
    """Halt new position entries. Open positions stay monitored and closable."""
    pause("POST /api/admin/pause")
    return {
        "status": "success",
        "message": "New entries halted. Open positions are still monitored and can still be closed.",
    }


@router.post("/resume", dependencies=[Depends(require_write_auth)])
async def resume_system() -> Dict[str, Any]:
    """Clear pause and emergency stop."""
    resume("POST /api/admin/resume")
    return {"status": "success", "message": "System resumed."}


@router.post("/emergency-stop", dependencies=[Depends(require_write_auth)])
async def emergency_stop() -> Dict[str, Any]:
    """Halt all new entries and mark every running task stopped.

    IMPORTANT — what this does NOT do: it does not market-close open
    positions. It stops the system from acting further and hands control
    back to the operator, who then closes positions deliberately.

    That restraint is intentional. An automatic "close everything at
    market" triggered by a panic button is itself a large, irreversible,
    slippage-bearing trade fired during exactly the conditions (fast market,
    possibly a broken data feed) where it is most likely to execute badly —
    and it would run on the same code path the operator has just declared
    untrustworthy by hitting the emergency stop.

    `ARCHITECTURE.md` and the old dashboard docstring both claimed this
    endpoint "market orders out of positions". It never did, and the
    docstrings are corrected rather than the behaviour, because stopping is
    the safe half and closing is the operator's call.
    """
    trigger_emergency_stop("POST /api/admin/emergency-stop")

    # Imported here rather than at module scope: api/agents.py imports
    # nothing from this module, but keeping the dependency inside the
    # function avoids any future import cycle between the two API modules.
    from backend.api.agents import _tasks, save_tasks

    stopped = []
    still_open = []
    for task_id, task in _tasks.items():
        if task.get("status") == "running":
            task["status"] = "stopped"
            stopped.append(task_id)
            if task.get("currentEntryPrice"):
                still_open.append(
                    {
                        "taskId": task_id,
                        "symbol": task.get("symbol"),
                        "qty": task.get("currentQty"),
                        "entryPrice": task.get("currentEntryPrice"),
                    }
                )
    save_tasks()

    if still_open:
        logger.critical(
            "EMERGENCY STOP: %d task(s) stopped, but %d still hold OPEN positions "
            "which were NOT closed: %s",
            len(stopped),
            len(still_open),
            still_open,
        )

    return {
        "status": "success",
        "message": "Emergency stop executed. New entries halted and all running tasks stopped.",
        "tasksStopped": stopped,
        # Surfaced, not buried in a log line: the operator needs to know
        # exactly what risk is still on the book after hitting the button.
        "positionsStillOpen": still_open,
        "warning": (
            "Open positions were NOT closed. Stopping the system does not flatten "
            "the book — close these positions deliberately."
            if still_open
            else None
        ),
    }


# ---------------------------------------------------------------------------
# Live-trading runtime toggle
#
# The settings page originally said "Not togglable from a browser by design."
# That constraint is now relaxed: the toggle EXISTS but requires an explicit
# confirmation string so it cannot be flipped by a stray click, a browser
# extension, or a test runner hitting every endpoint.
# ---------------------------------------------------------------------------

class ResetPaperRequest(BaseModel):
    """Everything defaults to the safe thing; nothing is reset implicitly."""

    # `gt=0` ADMITS INFINITY, because `inf > 0` is True (F80). An infinite
    # starting cash or target makes every percentage, every progress bar and
    # every floor comparison meaningless, and `1e400` parses to inf.
    # `allow_inf_nan=False` is the Pydantic v2 switch that refuses both inf
    # and NaN at the boundary, which is where a nonsense number costs least.
    startingCash: float = Field(10_000.0, gt=0, allow_inf_nan=False)
    # Off by default. The trade log is the audit trail of what the agent did, and
    # wiping it is a separate decision from resetting the book.
    clearTradeLog: bool = False
    # Required, and checked against the literal string. A reset is irreversible
    # and this route is reachable over HTTP; a stray POST should not be able to
    # erase a book.
    confirm: str = Field(..., description="must be exactly 'RESET PAPER'")


@router.post("/reset-paper", dependencies=[Depends(require_write_auth)])
async def reset_paper(req: ResetPaperRequest) -> Dict[str, Any]:
    """Reset the PAPER book: cash back to a chosen figure, no positions, watch list empty.

    WHY DELETING THE DATABASE ROWS DID NOT WORK
    -------------------------------------------
    This endpoint exists because the obvious approach silently fails. Truncating
    `agent_positions` / `agent_paper_account` / `monitored_positions` while the
    backend is RUNNING does nothing lasting:

      * `portfolio_store` holds the book in a module-level `_portfolio` dict and
        `_persist()` REPLACES the rows from memory after every fill. The next
        write puts the deleted position straight back.
      * `PositionMonitorAgent` holds its watch list in `self._open` and calls
        `save_watch_list`, which is a `DELETE` + re-`INSERT` of everything it is
        holding. Same result.

    So a reset has to clear the IN-MEMORY state first and let it persist itself
    down to empty. That ordering is the whole point of this route, and it is why
    "I reset the DB but the position is still there" is the expected outcome of
    doing it by hand against a live process.

    PAPER ONLY, AND REFUSED WHEN LIVE_TRADING IS ON
    -----------------------------------------------
    The real book is the exchange's, not ours; there is nothing here that could
    reset it and pretending otherwise would be dangerous. With `LIVE_TRADING=true`
    the agent's positions may be REAL, and clearing the watch list would stop the
    stop-loss monitor watching a live position while leaving it open on the venue.
    That is the single worst thing this file could do, so it refuses outright
    rather than resetting "just the paper part" of a live process.

    WHAT IT DOES NOT TOUCH
    ----------------------
    Decisions, reflections, graph traces and the volatility history are all
    observability, not the book. Wiping them would delete the record of how the
    agent reached the state being reset — which is the part worth keeping.
    """
    if req.confirm != "RESET PAPER":
        raise HTTPException(
            status_code=400,
            detail="confirm must be exactly 'RESET PAPER'. This erases the paper book.",
        )

    if settings.LIVE_TRADING:
        raise HTTPException(
            status_code=409,
            detail=(
                "LIVE_TRADING is ON, so open positions may be REAL. Clearing the "
                "watch list would stop the stop-loss monitor watching a position "
                "that is still open on the exchange. Turn live trading off first."
            ),
        )

    from backend.agents.position_monitor import get_position_monitor
    from backend.services import portfolio_store

    report: Dict[str, Any] = {}

    # 1. THE WATCH LIST FIRST. It is the safety-critical structure, and clearing
    #    it before the book means there is no window where the monitor is watching
    #    a position the book no longer has.
    monitor = get_position_monitor()
    watched_before = len(monitor.snapshot_open())
    cleared = await monitor.clear_all("operator reset the paper book")
    report["watchedCleared"] = watched_before
    report["watchListPersisted"] = cleared

    # 2. The book in memory, then straight down to the database through the
    #    module's own writer — so the rows match what the process believes.
    positions_before = len(portfolio_store._portfolio.get("paper", {}).get("positions") or [])
    await portfolio_store.update_portfolio(
        {
            "paper": {"cash": float(req.startingCash), "positions": []},
            "real": portfolio_store._portfolio.get("real", {"positions": []}),
        }
    )
    report["positionsCleared"] = positions_before
    report["cash"] = float(req.startingCash)

    # 2b. RE-ANCHOR THE DRAWDOWN MARK TO THE NEW BOOK (F56).
    #
    # The CEO's kill switch measures drawdown from a MONTHLY high-water mark.
    # Resetting a $10,000 book to $3 without moving the mark means the first
    # close computes a 99.97% drawdown and observation mode latches — halting
    # a book that has not lost anything. The reset is precisely the event that
    # invalidates the old mark.
    #
    # It does not fail the reset: a stale mark is a halt the operator can
    # clear, while a refused reset leaves them stuck with the state they were
    # trying to leave.
    # 2c. THE LEARNING STATS BELONG TO THE BOOK THAT EARNED THEM (F68).
    #
    # `/api/memory` reported 12 trades, a 25% win rate and +$769.19 of P&L on
    # an account holding $2.83 — an older $10,000 book's record, which the
    # probability calibrator, the Confidence Agent and Kelly sizing all read.
    # A reset account was sizing its first trade against another account's
    # history.
    try:
        from backend.services.ai_memory import reset_tab_stats

        report["learningStatsCleared"] = (await reset_tab_stats("paper")).get("cleared")
    except Exception as exc:  # noqa: BLE001
        report["learningStatsCleared"] = f"could not clear: {exc}"
        logger.warning("Paper book reset, but the learning stats were not cleared: %s", exc)

    try:
        from backend.agents.ceo_agent import rearm_high_water_mark

        report["highWaterMark"] = rearm_high_water_mark(float(req.startingCash))
    except Exception as exc:  # noqa: BLE001
        report["highWaterMark"] = f"could not re-anchor: {exc}"
        logger.warning("Paper book reset, but the drawdown mark was not re-anchored: %s", exc)

    # 3. The trade log, only if asked.
    report["tradesDeleted"] = None
    if req.clearTradeLog:
        pool = get_db_pool()
        if pool is None:
            report["tradesDeleted"] = "no database — the trade log was not touched"
        else:
            async with pool.acquire() as conn:
                deleted = await conn.fetchval(
                    "WITH d AS (DELETE FROM trades WHERE tab = 'paper' RETURNING 1) "
                    "SELECT count(*) FROM d"
                )
            report["tradesDeleted"] = int(deleted or 0)

    logger.warning(
        "OPERATOR RESET THE PAPER BOOK: cash=%.2f, %s position(s) cleared, "
        "%s watched position(s) cleared, trades deleted=%s",
        req.startingCash, positions_before, watched_before, report["tradesDeleted"],
    )

    return {
        "status": "success",
        **report,
        "meaning": (
            "The paper book is now empty at the chosen cash figure and the stop-loss "
            "watch list holds nothing. Decisions, reflections and graph traces are "
            "deliberately untouched — they are the record of how the agent reached "
            "the state you just reset."
        ),
        "note": (
            "Deleting these rows in SQL while the backend is running does NOT work: "
            "the in-memory book and watch list are re-persisted over the top on the "
            "next write. This route clears memory first, which is why it sticks."
        ),
    }


@router.get("/venue")
async def venue_status() -> Dict[str, Any]:
    """Which exchange the agent trades on, and what switching would cost.

    Reports credentials PER VENUE and whether a switch is currently safe, so the
    operator sees the blocker before pressing anything rather than after.
    """
    from backend.services.venue import SUPPORTED, Venue, configured_venue, get_venue

    current = configured_venue()
    live = get_venue()

    # Credentials are read per venue WITHOUT building a full client for each —
    # constructing one opens a ccxt session, and this endpoint is polled.
    from backend.services.venue import _credentials, key_variable

    # The NETWORK decides which key pair each venue reads, so the panel must
    # report the variable that is actually in force. Naming the mainnet one while
    # the process signs testnet requests sends the operator to set a key that
    # will never be read.
    testnet = live.testnet

    venues = []
    for name in SUPPORTED:
        key, secret = _credentials(name, testnet=testnet)
        venues.append({
            "id": name,
            "current": name == current,
            "credentialsConfigured": bool(key and secret),
            "keyVariable": key_variable(name, testnet=testnet),
        })

    # THE BLOCKER. Switching venue while a position is open orphans it: the
    # monitor would go on enforcing a stop against an account we are no longer
    # talking to, and reconciliation would compare the local book to the WRONG
    # exchange and report every real position as a phantom.
    from backend.agents.position_monitor import get_position_monitor

    open_positions = get_position_monitor().snapshot_open()
    real_open = [p for p in open_positions if p.get("tab") == "real"]

    return {
        "current": current,
        "venues": venues,
        "liveTrading": settings.LIVE_TRADING,
        "openPositions": len(open_positions),
        "realOpenPositions": len(real_open),
        "canSwitch": not real_open,
        "blockedReason": (
            f"{len(real_open)} REAL position(s) are open on {current}. Switching venue "
            f"would leave them at that exchange with this process watching a different "
            f"account — the stop would stop being enforced and reconciliation would "
            f"report them as phantoms. Close them first."
        ) if real_open else None,
        "meaning": (
            "These are DIFFERENT ACCOUNTS holding DIFFERENT MONEY. Switching changes "
            "which exchange every order, balance read and position query goes to. It "
            "does not move funds, and it does not close anything."
        ),
    }


class SwitchVenueRequest(BaseModel):
    venue: str = Field(..., min_length=2)
    # Required, and checked against the venue name. Switching accounts from a
    # stray POST is not something a confirmation flag should be able to miss.
    confirm: str = Field(..., description="must equal the venue being switched to")


@router.post("/venue", dependencies=[Depends(require_write_auth)])
async def switch_venue(req: SwitchVenueRequest) -> Dict[str, Any]:
    """Switch the exchange the agent trades on. Persists to `.env`.

    REFUSES WHILE A REAL POSITION IS OPEN, and that refusal is the point of the
    route. Binance and Bybit are different accounts holding different money — a
    position opened on one does not exist on the other. Switching underneath an
    open position would leave it at the old venue while:

      * `PositionMonitorAgent` keeps enforcing its stop by placing orders on the
        NEW venue, where the position does not exist;
      * the resting stop this process left behind stays live and uncancellable
        through the new client;
      * reconciliation compares the local book against the wrong exchange and
        reports every real position as a phantom.

    Paper positions do not block it: they have no venue counterpart at all.

    THE CLIENT IS REBUILT, not reconfigured. `reset_venue()` drops the singleton
    so the next call re-reads the environment — the old instance holds the other
    venue's markets, credentials and cached position mode, and reusing it would
    place orders with one venue's parameters against the other's API.
    """
    from backend.services.venue import SUPPORTED, configured_venue, get_venue, reset_venue

    target = req.venue.strip().lower()
    if target not in SUPPORTED:
        raise HTTPException(
            status_code=400,
            detail=f"{req.venue!r} is not supported. Choose one of: {', '.join(SUPPORTED)}.",
        )
    if req.confirm.strip().lower() != target:
        raise HTTPException(
            status_code=400,
            detail=f"confirm must equal {target!r}. This switches which exchange account trades.",
        )

    current = configured_venue()
    if target == current:
        return {"status": "unchanged", "current": current, "note": f"already trading on {current}"}

    from backend.agents.position_monitor import get_position_monitor

    real_open = [p for p in get_position_monitor().snapshot_open() if p.get("tab") == "real"]
    if real_open:
        held = ", ".join(str(p.get("symbol")) for p in real_open[:5])
        raise HTTPException(
            status_code=409,
            detail=(
                f"cannot switch venue: {len(real_open)} REAL position(s) open on {current} "
                f"({held}). They exist at that exchange and not at {target}; switching would "
                f"leave them unwatched while this process places orders on a different "
                f"account. Close them first."
            ),
        )

    settings._persist_env("EXCHANGE_ID", target)
    os.environ["EXCHANGE_ID"] = target
    reset_venue()

    from backend.services.venue import _credentials, key_variable

    testnet = get_venue().testnet
    key, secret = _credentials(target, testnet=testnet)
    configured = bool(key and secret)
    variable = key_variable(target, testnet=testnet)

    logger.warning(
        "OPERATOR SWITCHED VENUE: %s -> %s. LIVE_TRADING=%s, credentials %s.",
        current, target, settings.LIVE_TRADING,
        "configured" if configured else "MISSING",
    )

    return {
        "status": "success",
        "previous": current,
        "current": target,
        "credentialsConfigured": configured,
        # Said plainly rather than left to fail at the first order.
        "warning": None if configured else (
            f"{target} has no API credentials configured "
            f"({variable} / its _SECRET are empty). "
            f"Market data still works — it needs no key — but every order, balance read "
            f"and position query will be refused until they are set."
        ),
        "meaning": (
            "Every order, balance read and position query now goes to "
            f"{target}. No funds moved and nothing was closed — this changed which "
            "account the agent talks to, not what it holds."
        ),
    }


@router.get("/trading-mode")
async def get_trading_mode() -> Dict[str, Any]:
    """All three execution gates in one response."""
    from backend.services.execution_service import execution_enabled
    from backend.workers.position_worker import monitoring_enabled

    client = None
    try:
        from backend.services.exchange_client import get_exchange_client
        client = get_exchange_client()
    except Exception:
        pass

    return {
        "status": "success",
        "liveTradingEnabled": settings.LIVE_TRADING,
        "graphExecutionEnabled": execution_enabled(),
        "positionMonitoringEnabled": monitoring_enabled(),
        "credentialsConfigured": client.has_credentials() if client else False,
        "executionTab": settings.execution_tab,
        "ordersRoutedTo": (
            "simulation (no exchange orders)"
            if not settings.LIVE_TRADING
            else ("binance futures LIVE — REAL FUNDS" if not settings.USE_TESTNET else "binance futures TESTNET")
        ),
    }


@router.get("/observation")
async def get_observation() -> Dict[str, Any]:
    """Whether the drawdown killswitch is holding the system, and on what.

    Separate from `/status` so a panel can show the arithmetic — the limit, the
    mark and the gap — rather than only a boolean. An operator who can see
    "11.04% below a $1.95 mark against a 10% limit" can act; one who sees
    "halted" can only guess.
    """
    from backend.agents.ceo_agent import (
        DRAWDOWN_LIMIT_VAR,
        get_ceo_agent,
        max_drawdown_fraction,
    )

    agent = get_ceo_agent()
    hwm = agent._high_water_mark
    equity = agent._last_equity
    drawdown = None
    if hwm and equity is not None and hwm > 0:
        drawdown = max(0.0, (hwm - equity) / hwm)

    return {
        "observationMode": is_in_observation_mode(),
        "reason": observation_reason() or None,
        "highWaterMark": hwm,
        "lastEquity": equity,
        "drawdownPct": round(drawdown * 100, 2) if drawdown is not None else None,
        "limitPct": round(max_drawdown_fraction() * 100, 2),
        "limitVariable": DRAWDOWN_LIMIT_VAR,
        "note": (
            "The limit and the per-trade risk have to be compatible. A stop-out "
            "costs roughly leverage x stop%, so at 10x with a 2.5-ATR stop each "
            "loss is ~2.7% of the account and FOUR in a row trip a 10% limit — "
            "which at this system's ~36% break-even win rate happens about one "
            "run in six. Raise the limit, or lower the leverage or the VaR "
            "budget; they are one decision, not two."
        ),
    }


@router.post("/observation/resume", dependencies=[Depends(require_write_auth)])
async def resume_from_observation(body: Dict[str, Any] = {}) -> Dict[str, Any]:
    """Leave observation mode and RE-ANCHOR the high-water mark.

    BOTH HALVES ARE REQUIRED, AND DOING ONLY THE FIRST IS A NO-OP. The mark is
    the month's peak, so an account that halted 11% below it is still 11% below
    it the instant it resumes: the CEO re-evaluates on the next closed trade and
    halts again. Equity can only climb by trading and trading is what the halt
    forbids, so without re-anchoring the account cannot recover inside the
    month. That is a deadlock, not a safety property.

    `core/system_state.exit_observation_mode` has existed the whole time and
    its docstring calls leaving "a deliberate acknowledgement" — but NO ROUTE
    CALLED IT, so there was no way to make that acknowledgement short of
    restarting the process, which clears the in-memory mark as a side effect
    nobody documented.

    Re-anchoring is the operator accepting the drawdown as the new baseline. It
    is NOT automatic: a mark that followed equity down would never trip at all,
    which is the failure `HWM_WINDOW` warns about.
    """
    from backend.agents.ceo_agent import rearm_high_water_mark
    from backend.core.system_state import exit_observation_mode

    was = is_in_observation_mode()
    prior = observation_reason() or None

    # VALIDATE BEFORE CLEARING THE HALT (F75).
    #
    # This cleared observation mode FIRST and then re-anchored, so a bad value
    # left the system resumed with a mark it had refused — `"abc"` returned a
    # 500 only after the halt was already gone. An input that cannot be used
    # must change nothing.
    requested = body.get("equity") if isinstance(body, dict) else None
    if requested is not None:
        try:
            _candidate = float(requested)
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail=f"equity must be a number, got {requested!r}.",
            )
        if not math.isfinite(_candidate) or _candidate <= 0:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"equity must be a finite positive number, got {requested!r}. "
                    f"A non-finite high-water mark disables the drawdown kill switch: "
                    f"every comparison against it is false, so a 99% drawdown would "
                    f"report 0% and never halt."
                ),
            )

    exit_observation_mode("operator acknowledgement via /api/admin/observation/resume")
    new_mark = rearm_high_water_mark(requested)

    logger.warning(
        "OBSERVATION MODE CLEARED BY THE OPERATOR. Was halted: %s. Prior reason: %s. "
        "High-water mark re-anchored to %s.", was, prior, new_mark,
    )
    return {
        "ok": True,
        "wasHalted": was,
        "priorReason": prior,
        "highWaterMark": new_mark,
        "observationMode": is_in_observation_mode(),
        "note": (
            "Trading can resume. If the drawdown limit and your leverage are "
            "still incompatible this will halt again within a few trades — see "
            "GET /api/admin/observation for the arithmetic."
        ),
    }


@router.post("/live-trading/enable", dependencies=[Depends(require_write_auth)])
async def enable_live_trading(body: Dict[str, Any] = {}) -> Dict[str, Any]:
    """Enable real-money trading. Requires explicit confirmation.

    The body must contain `"confirm": "I understand this uses real funds"`.
    Without that exact string, the request is rejected. This is not security
    theatre — it is the difference between a toggle that can be flipped by
    a curl one-liner pasted from a README and one that requires reading.
    """
    confirm = (body.get("confirm") or "").strip()
    if confirm != "I understand this uses real funds":
        return {
            "status": "error",
            "message": (
                'Confirmation required. Send {"confirm": "I understand this uses real funds"} '
                "in the request body to enable live trading."
            ),
        }

    # Check credentials before enabling — live mode without keys means every
    # order attempt fails at the exchange, which is worse than staying in paper.
    #
    # IT ASKS THE VENUE LAYER, WHICH IS WHAT PLACES THE ORDERS. It used to ask
    # `exchange_client`, the older Binance-only client, and name
    # BINANCE_API_KEY / BINANCE_SECRET in the refusal. The agent's real order
    # path is `services/venue`, whose credentials are PER VENUE — a Bybit
    # deployment with a full set of BYBIT_* keys was refused for the absence of
    # Binance ones, and the message sent the operator to set a variable that
    # nothing on their configured venue would ever read. The mirror of that is
    # the dangerous direction: leftover Binance keys would have PASSED the check
    # on a Bybit deployment with no Bybit keys at all.
    try:
        from backend.services.venue import get_venue

        venue = get_venue()
        if not venue.has_credentials():
            return {
                "status": "error",
                "message": (
                    f"Cannot enable live trading: no credentials for the configured venue "
                    f"'{venue.id}'. Set {venue.key_variable} and {venue.secret_variable} in "
                    f".env first — credentials are per venue, because Binance and Bybit are "
                    f"different accounts holding different money."
                ),
            }
    except Exception as e:
        # FAILS CLOSED. This used to log a warning and FALL THROUGH to
        # `set_live_trading(True)`, so any unexpected error while checking
        # readiness -- an import failure, a venue id typo, a ccxt change, a
        # transient network fault inside `get_venue()` -- still turned real
        # money on, and the response said "success".
        #
        # The whole purpose of this check is to refuse live trading that
        # cannot place an order. "I could not determine whether it can" is not
        # a pass; it is the one answer that must stop the switch. That is the
        # same rule `require_write_auth` follows with an unset key, and the
        # opposite of the True/False/None rule used for MEASUREMENTS -- here
        # the cost of a wrong allow is real orders against a venue this
        # process could not even describe.
        logger.error(
            "REFUSING to enable live trading: the venue credential check could "
            "not be completed (%s: %s).", type(e).__name__, e,
        )
        return {
            "status": "error",
            "message": (
                f"Cannot enable live trading: the venue readiness check could not "
                f"be completed ({type(e).__name__}: {e}). Live trading stays OFF — "
                f"a check that cannot run is not a check that passed. Fix the "
                f"configuration and try again."
            ),
            "liveTradingEnabled": settings.LIVE_TRADING,
        }

    settings.set_live_trading(True)
    logger.critical(
        "LIVE TRADING ENABLED via API. Orders will now route to the exchange. "
        "Tab is '%s'. This change has been persisted to .env.",
        settings.execution_tab,
    )
    return {
        "status": "success",
        "message": "Live trading ENABLED. Orders will now route to the real exchange.",
        "liveTradingEnabled": True,
        "executionTab": settings.execution_tab,
    }


@router.post("/live-trading/disable", dependencies=[Depends(require_write_auth)])
async def disable_live_trading() -> Dict[str, Any]:
    """Switch back to paper trading. No confirmation needed — this is always safe."""
    settings.set_live_trading(False)
    logger.info(
        "Live trading DISABLED via API. Orders now route to simulation. "
        "Tab is '%s'. Persisted to .env.",
        settings.execution_tab,
    )
    return {
        "status": "success",
        "message": "Live trading DISABLED. Back to paper/simulation mode.",
        "liveTradingEnabled": False,
        "executionTab": settings.execution_tab,
    }



# ---------------------------------------------------------------------------
# EXIT RULES — the numbers that decide when a position is closed
# ---------------------------------------------------------------------------
#
# These were environment variables only, which meant changing how the agent
# takes profit required an SSH session, an editor and a restart. They are the
# settings an operator most wants to tune while watching the thing run, so they
# belong on the Settings page.
#
# EVERY ONE IS READ AT CALL TIME by its consumer (`position_monitor` reads
# `PROFIT_TARGET_PCT` per tick, `trade_scope` reads the session rules per
# entry), so a change here takes effect on the NEXT TICK with no restart. That
# is the whole reason those reads were written that way — see the
# `simulation_mode` note in CLAUDE.md for what a frozen setting costs.

_EXIT_RULES: Dict[str, Dict[str, Any]] = {
    # DEFAULT CHANGED 2.0 -> 0.0 ON 2026-09-28, at the operator's instruction and
    # on measured arithmetic. A fixed percentage target does not scale with
    # leverage the way the ATR stop does, so the two collide: the target is
    # `PROFIT_TARGET_PCT / leverage` as a PRICE move, while the stop stays at
    # 2.5x ATR. On the operator's live XRP/USDT session (ATR 0.504%, stop 1.26%):
    #
    #     setting            target    stop     win/marg  loss/marg  break-even
    #     2.0% at 10x         0.20%   1.26%        +1.0%     -13.6%      93.2%
    #     2.0% at  3x         0.67%   1.26%        +1.7%      -4.1%      70.6%
    #     0 (ATR target)      2.52%   1.26%       +24.2%     -13.6%      36.0%
    #
    # Measured live win rate at the time: 54.5% (6 of 11). A 93% break-even is
    # losing by construction; the ATR target is 2:1 BY CONSTRUCTION
    # (ATR_TARGET_MULTIPLIER 5.0 / ATR_STOP_MULTIPLIER 2.5) at every leverage.
    #
    # 0 DOES NOT MEAN 'NO TARGET' and the help text now says so. `_check_price`
    # tests `pos.take_profit` on every tick regardless; this setting only adds a
    # NEARER exit that overrides it. Turning it off hands the exit back to the
    # per-trade ATR level, which adapts to each instrument's own volatility.
    "PROFIT_TARGET_PCT": {
        "label": "Take profit at",
        "unit": "% of margin",
        "default": "0",
        "min": 0.0,
        "max": 50.0,
        "help": (
            "An EXTRA exit, nearer than the ATR target, that closes the whole "
            "position. 0 does NOT mean no target — every position always has an "
            "ATR target (5x ATR) and stop (2.5x ATR), checked on every tick, and 0 "
            "simply lets that 2:1 pair decide. Set above 0 and the price move "
            "needed is this / leverage, while the stop does NOT shrink: at 10x, 2% "
            "is a 0.20% move against a 1.26% stop, which needs a 93% win rate to "
            "break even. To keep 2:1 with a fixed target, use ~3.6 x leverage."
        ),
    },
    "TRAILING_STOP_R": {
        "label": "Trailing stop distance",
        "unit": "R",
        "default": "1.0",
        "min": 0.0,
        "max": 10.0,
        "help": (
            "How far behind the best price the stop follows, in units of the "
            "position's initial risk. 0 disables trailing."
        ),
    },
    "TRAILING_ACTIVATE_R": {
        "label": "Trailing arms at",
        "unit": "R",
        "default": "1.0",
        "min": 0.0,
        "max": 10.0,
        "help": "Profit, in R, before the trail starts following. Below this the original stop holds.",
    },
    # DEFAULT CHANGED 0.5 -> 0.0 ON 2026-09-28, AND IT HAD TO MOVE WITH THE ONE
    # ABOVE. The scale-out is gated on `PROFIT_TARGET_PCT <= 0`, so it was dormant
    # only BECAUSE the profit target was on. Setting that to 0 without this would
    # have woken it up and reintroduced exactly the failure the profit target was
    # added to remove: bank half at +1R, move the runner's stop to break-even,
    # price drifts back, the runner scratches. Measured before: of 4,003 closed
    # trades, 2,136 (53.4%) realised less than 0.001.
    "PARTIAL_TP_FRACTION": {
        "label": "Scale out fraction",
        "unit": "",
        "default": "0",
        "min": 0.0,
        "max": 1.0,
        "help": (
            "Bank this fraction at +1R and run the rest from break-even. 0 disables "
            "it, giving one clean exit per trade: +2R at the ATR target or -1R at "
            "the stop. IGNORED while a profit target is set. Turning BOTH on is "
            "what produced trades closing at 0.00."
        ),
    },
    # THE PROFIT LOCK (2026-12-11, `algorithms/profit_lock.py`). The operator
    # asked for it after watching trades reach good profit and close at 0.00 or
    # a loss; 10 of 26 live closes did exactly that. Off by default; the operator
    # switches it on here and chooses both percentages.
    "PROFIT_LOCK_ENABLED": {
        "label": "Profit lock",
        "unit": "",
        "default": "off",
        "min": 0.0,
        "max": 0.0,
        "choices": ["off", "on"],
        "help": (
            "When on, a trade that has gone far enough toward its target can no "
            "longer close at zero or a loss: the stop moves up behind it and keeps "
            "a share of the best profit. Example with 35% / 80%: entry 70, target "
            "72 — at 71.40 the stop moves to 71.10, so a fall from there closes in "
            "profit. The target and the original stop are unchanged. Measured over "
            "six months: win rate 31% -> 58% and smaller account losses at 10x, but "
            "in strong trends fewer trades reach the full target."
        ),
    },
    "PROFIT_LOCK_START_PCT": {
        "label": "Profit lock starts at",
        "unit": "% of the way to target",
        "default": "35",
        "min": 5.0,
        "max": 95.0,
        "help": (
            "How far the price must go from entry toward the target before the "
            "lock starts. 35% = +0.7R on the usual 2R target (entry 70, target 72: "
            "starts at 70.70)."
        ),
    },
    "PROFIT_LOCK_KEEP_PCT": {
        "label": "Profit lock keeps",
        "unit": "% of the best profit",
        "default": "80",
        "min": 10.0,
        "max": 95.0,
        "help": (
            "How much of the best profit reached is protected. Higher keeps more "
            "but leaves less room for a normal pullback. Measured: 80% did best; "
            "50-60% was worse than no lock in the strict replay."
        ),
    },
    "PROFIT_TARGET_BASIS": {
        "label": "Target is a % of",
        "unit": "",
        "default": "account",
        "min": 0.0,
        "max": 0.0,
        "choices": ["account", "price"],
        "help": (
            "account: the target is a share of the MARGIN used, so the price only "
            "has to move target/leverage (2% at 10x = a 0.2% move). price: the "
            "target is the price move itself, so leverage multiplies the account "
            "effect (2% at 10x = a 20% gain)."
        ),
    },
    "RESTING_STOP_MODE": {
        "label": "Stop-loss at the venue",
        "unit": "",
        "default": "always",
        "min": 0.0,
        "max": 0.0,
        "choices": ["always", "on_adverse", "never"],
        "help": (
            "always: both legs rest from entry. on_adverse: only the take-profit "
            "rests; the stop is placed once the trade moves against you. never: no "
            "venue stop. The venue copy only matters while this process is DOWN — "
            "the monitor fires first while it is up."
        ),
    },
    "RESTING_STOP_ARM_R": {
        "label": "Place the stop after",
        "unit": "R against",
        "default": "0.5",
        "min": 0.0,
        "max": 1.0,
        "help": "How far the trade must move against you before on_adverse places the venue stop.",
    },
    "MAX_CONCURRENT_POSITIONS": {
        "label": "Positions at once",
        "unit": "",
        "default": "1",
        "min": 1.0,
        "max": 20.0,
        "help": "How many positions may be open across all instruments.",
    },
}


# ---------------------------------------------------------------------------
# RISK CONFIGURATION — the pair that refused to start a session
# ---------------------------------------------------------------------------
#
# WHY THIS ROUTE EXISTS, AND IT IS NOT CONVENIENCE.
#
# `services/risk_coherence` refuses a session whose VaR budget and drawdown
# limit cannot survive an ordinary losing streak. That refusal is correct and
# it stays. What was wrong is that the ONLY way to act on it was to SSH into
# the server, edit `.env` by hand and restart — and `.env` is gitignored, so a
# `git pull` carries the code fix and leaves the configuration exactly as it
# was. An operator hit the refusal three times, redeployed twice, and was still
# blocked, because the one thing that needed changing was not reachable from
# anything they could click.
#
# A control the operator cannot reach is the same failure as a value computed
# and never used, and this codebase is full of both. So the pair is settable
# here, through the same `settings._persist_env` the venue switch and the exit
# rules already use, and the coherence check runs BEFORE the write.
#
# IT REFUSES AN INCOHERENT PAIR RATHER THAN SAVING IT. Persisting a setting
# that would then refuse every session puts the operator back where they
# started with no idea why. The refusal names the largest VaR fraction that
# WOULD fit, because a limit that only says "no" is what made this feel
# arbitrary in the first place.
class RiskConfigRequest(BaseModel):
    # Both optional: an operator may move either lever alone, and the pair is
    # judged together whichever one arrived.
    varFraction: Optional[float] = Field(default=None, gt=0, le=1)
    drawdownLimit: Optional[float] = Field(default=None, gt=0, lt=1)


@router.get("/risk-config")
async def get_risk_config() -> Dict[str, Any]:
    """The risk pair, its verdict, and what would make it coherent.

    Read by the Settings panel so the operator sees the blocker BEFORE they
    press anything — the rule `VenueSwitchPanel` already follows and the one
    `writeBlocker` follows for the auth gates. Discovering a refusal from a
    toast after clicking Start is worse than never being offered the action.
    """
    from backend.agents.ceo_agent import max_drawdown_fraction
    from backend.agents.cro_agent import max_portfolio_var_fraction
    from backend.services import risk_coherence as rc

    var_fraction = max_portfolio_var_fraction()
    drawdown = max_drawdown_fraction()
    verdict = rc.assess(var_fraction=var_fraction, drawdown_limit=drawdown)
    required = rc.min_losses_before_halt()

    # The largest VaR budget that still survives the required streak at the
    # CURRENT drawdown limit, and the smallest drawdown limit that would accept
    # the CURRENT budget. Derived rather than guessed, so the number the panel
    # offers is the one the guard will actually accept.
    largest_var = (
        drawdown * rc.DEFAULT_STOP_SLIPPAGE_MULTIPLIER / required
        if drawdown and required else None
    )
    smallest_drawdown = (
        var_fraction * required / rc.DEFAULT_STOP_SLIPPAGE_MULTIPLIER
        if var_fraction and required else None
    )

    return {
        "varFraction": var_fraction,
        "drawdownLimit": drawdown,
        "verdict": verdict.verdict,
        "sessionAllowed": verdict.ok,
        "realMoneyAllowed": verdict.live_ok,
        "lossPerStopPct": (
            round(verdict.loss_fraction_per_stop * 100, 3)
            if verdict.loss_fraction_per_stop is not None else None
        ),
        "lossesToHalt": (
            round(verdict.losses_to_trip, 2)
            if verdict.losses_to_trip is not None else None
        ),
        "requiredLosses": required,
        "reason": verdict.reason,
        "suggestions": {
            # TWO LEVERS, AND THEY ARE NOT EQUIVALENT — which the panel has to
            # say, because picking the wrong one feels like the same fix.
            "largestVarFractionThatFits": (
                round(largest_var, 4) if largest_var else None
            ),
            "smallestDrawdownThatAccepts": (
                round(smallest_drawdown, 4) if smallest_drawdown else None
            ),
            "note": (
                "Lowering the VaR fraction is the only one of these that reduces "
                "risk; raising the drawdown limit accepts a deeper loss instead. "
                "Funding the account is what lets a safe fraction still clear the "
                "venue's minimum order size."
            ),
        },
    }


@router.post("/risk-config", dependencies=[Depends(require_write_auth)])
async def set_risk_config(req: RiskConfigRequest) -> Dict[str, Any]:
    """Set the risk pair. Takes effect immediately — no restart.

    Persisted to `.env` AND written to `os.environ`, for the reason the exit
    rules give: without the first the change is lost on restart, without the
    second the operator is told it worked while the running agent keeps the old
    number. Both values are read at CALL time by their owners, so the next
    session start sees this one.
    """
    from backend.agents.ceo_agent import DRAWDOWN_LIMIT_VAR, max_drawdown_fraction
    from backend.agents.cro_agent import max_portfolio_var_fraction
    from backend.services import risk_coherence as rc

    if req.varFraction is None and req.drawdownLimit is None:
        raise HTTPException(status_code=400, detail="no risk setting supplied")

    var_fraction = (
        req.varFraction if req.varFraction is not None else max_portfolio_var_fraction()
    )
    drawdown = (
        req.drawdownLimit if req.drawdownLimit is not None else max_drawdown_fraction()
    )

    # CHECKED BEFORE IT IS WRITTEN. Saving a pair that would then refuse every
    # session leaves the operator exactly where they started.
    verdict = rc.assess(var_fraction=var_fraction, drawdown_limit=drawdown)
    if not verdict.ok:
        required = rc.min_losses_before_halt()
        largest = drawdown * rc.DEFAULT_STOP_SLIPPAGE_MULTIPLIER / required
        raise HTTPException(
            status_code=400,
            detail=(
                f"NOT SAVED - this pair would refuse every session. {verdict.reason} "
                f"At a {drawdown * 100:.0f}% drawdown limit the largest VaR fraction "
                f"that survives {required} losses is {largest:.4f}. Lowering the VaR "
                f"fraction reduces risk; raising the drawdown limit accepts a deeper "
                f"one. They are not equivalent."
            ),
        )

    changed: Dict[str, str] = {}
    if req.varFraction is not None:
        text = str(float(req.varFraction))
        os.environ["MAX_PORTFOLIO_VAR_FRACTION"] = text
        settings._persist_env("MAX_PORTFOLIO_VAR_FRACTION", text)
        changed["MAX_PORTFOLIO_VAR_FRACTION"] = text
    if req.drawdownLimit is not None:
        text = str(float(req.drawdownLimit))
        os.environ[DRAWDOWN_LIMIT_VAR] = text
        settings._persist_env(DRAWDOWN_LIMIT_VAR, text)
        changed[DRAWDOWN_LIMIT_VAR] = text

    logger.warning(
        "RISK CONFIGURATION CHANGED BY THE OPERATOR: %s. A stop-out now costs about "
        "%.2f%% of equity and %.1f consecutive losses would halt the account.",
        changed, verdict.loss_fraction_per_stop * 100, verdict.losses_to_trip,
    )
    return {
        "ok": True,
        "changed": changed,
        "verdict": verdict.verdict,
        "lossPerStopPct": round(verdict.loss_fraction_per_stop * 100, 3),
        "lossesToHalt": round(verdict.losses_to_trip, 2),
        "reason": verdict.reason,
        "appliesFrom": "the next session start - no restart needed",
    }


class ExitRulesRequest(BaseModel):
    profitTargetPct: float | None = Field(None, ge=0, le=50)
    profitTargetBasis: str | None = Field(None, pattern="^(account|price)$")
    restingStopMode: str | None = Field(None, pattern="^(always|on_adverse|never)$")
    restingStopArmR: float | None = Field(None, ge=0, le=1)
    trailingStopR: float | None = Field(None, ge=0, le=10)
    trailingActivateR: float | None = Field(None, ge=0, le=10)
    partialTpFraction: float | None = Field(None, ge=0, le=1)
    maxConcurrentPositions: int | None = Field(None, ge=1, le=20)
    profitLockEnabled: str | None = Field(None, pattern="^(on|off)$")
    profitLockStartPct: float | None = Field(None, ge=5, le=95)
    profitLockKeepPct: float | None = Field(None, ge=10, le=95)


_REQUEST_TO_ENV = {
    "profitTargetPct": "PROFIT_TARGET_PCT",
    "profitTargetBasis": "PROFIT_TARGET_BASIS",
    "restingStopMode": "RESTING_STOP_MODE",
    "restingStopArmR": "RESTING_STOP_ARM_R",
    "trailingStopR": "TRAILING_STOP_R",
    "trailingActivateR": "TRAILING_ACTIVATE_R",
    "partialTpFraction": "PARTIAL_TP_FRACTION",
    "maxConcurrentPositions": "MAX_CONCURRENT_POSITIONS",
    "profitLockEnabled": "PROFIT_LOCK_ENABLED",
    "profitLockStartPct": "PROFIT_LOCK_START_PCT",
    "profitLockKeepPct": "PROFIT_LOCK_KEEP_PCT",
}


@router.get("/exit-rules")
async def get_exit_rules() -> Dict[str, Any]:
    """The current exit rules and what each one means."""
    out = {}
    for env_key, meta in _EXIT_RULES.items():
        raw = os.getenv(env_key)
        out[env_key] = {
            **meta,
            "value": raw if raw not in (None, "") else meta["default"],
            "isDefault": raw in (None, ""),
        }
    return {
        "rules": out,
        # Surfaced so the panel can warn rather than let the operator set a
        # combination that silently disables one of the two.
        "partialIgnored": float(os.getenv("PROFIT_TARGET_PCT") or 0) > 0,
    }


@router.post("/exit-rules", dependencies=[Depends(require_write_auth)])
async def set_exit_rules(req: ExitRulesRequest) -> Dict[str, Any]:
    """Change the exit rules. Takes effect on the NEXT TICK — no restart.

    Persisted to `.env` through the same `_persist_env` the live-trading toggle
    uses, so a restart keeps the change; and written to `os.environ` so the
    running process sees it immediately. Both halves are needed: without the
    first the setting is lost on restart, without the second the operator is
    told it worked while the running agent keeps the old value.
    """
    changed: Dict[str, str] = {}
    for field, env_key in _REQUEST_TO_ENV.items():
        value = getattr(req, field, None)
        if value is None:
            continue
        if isinstance(value, str):
            # The choice settings (`PROFIT_TARGET_BASIS`, `RESTING_STOP_MODE`) are
            # words, not numbers. Coercing them through float() would raise and
            # take the whole request with it — the Pydantic pattern above has
            # already restricted them to the accepted values.
            text = value
        elif env_key == "MAX_CONCURRENT_POSITIONS":
            text = str(int(value))
        else:
            text = str(float(value))
        os.environ[env_key] = text
        settings._persist_env(env_key, text)
        changed[env_key] = text

    if not changed:
        raise HTTPException(status_code=400, detail="no exit rule supplied")

    logger.warning("EXIT RULES CHANGED BY THE OPERATOR: %s", changed)
    return {"ok": True, "changed": changed, "appliesFrom": "the next price tick"}


# ---------------------------------------------------------------------------
# BYBIT TESTNET MIRROR — make a paper fill a real fill
# ---------------------------------------------------------------------------
#
# The operator's ask: a switch that routes PAPER trades through Bybit's testnet
# so the fill is the exchange's rather than a model of one, before any real money
# is involved. `services/paper_testnet` holds the safety argument; these two
# routes are the control surface.
#
# The GET is deliberately cheap — it reads configuration and the LAST check, and
# does not hit the venue. The Settings page polls it, and a panel that
# authenticated against an exchange on every poll would spend the key's rate
# budget rendering a form nobody had submitted. That is the same reasoning behind
# `operator_trade`'s 30s balance cache.
class TestnetRequest(BaseModel):
    enabled: bool
    # WHICH SANDBOX. Optional — omitted leaves the current choice alone, so an
    # operator toggling the mirror off and on does not silently move venues.
    #
    # Both values are SANDBOXES; neither can reach mainnet. Bybit is a ccxt
    # `Venue(testnet=True)`; Binance is NOT ccxt, because `set_sandbox_mode` is
    # hard-refused for binanceusdm and a hand-rolled url override silently
    # reaches mainnet (`fetch_balance` dialled api.binance.com/sapi/v1/...).
    # See `services/binance_testnet` for the measurement.
    venue: str | None = Field(None, pattern="^(binance|bybit)$")
    # Verifying makes a REAL authenticated call, so it is opt-in per request
    # rather than implied by enabling. Defaults on, because enabling without
    # checking is how an operator ends up believing orders are being mirrored
    # when every one of them is being refused.
    verify: bool = True


@router.get("/testnet")
async def get_testnet() -> Dict[str, Any]:
    """Current mirror configuration. Never returns a key or a secret."""
    from backend.services import paper_testnet

    return paper_testnet.status()


@router.post("/testnet", dependencies=[Depends(require_write_auth)])
async def set_testnet(req: TestnetRequest) -> Dict[str, Any]:
    """Turn the testnet mirror on or off, and prove the credentials work.

    ENABLING WITHOUT CREDENTIALS IS REFUSED rather than accepted-and-broken. The
    alternative is a switch that reports success while every order it routes is
    rejected, which is the class of failure `simulation_mode` already taught this
    project: a control that reports success while doing nothing is worse than no
    control.

    Routing changes require a flat paper book so an existing demo position
    cannot be orphaned by switching its close path to another venue or simulation.
    """
    from backend.services import paper_testnet

    routing_changes = (req.enabled != paper_testnet.enabled()
                       or (req.venue is not None and req.venue != paper_testnet.venue_choice()))
    if routing_changes:
        from backend.services.portfolio_store import get_portfolio
        from backend.agents.position_monitor import get_position_monitor
        portfolio = await get_portfolio()
        paper_positions = ((portfolio or {}).get("paper") or {}).get("positions") or []
        watched = get_position_monitor().snapshot_open()
        if paper_positions or any(p.get("tab") == "paper" for p in watched):
            raise HTTPException(status_code=409, detail="Close paper positions before changing demo routing.")

    # THE VENUE IS SET FIRST, because `credentials_present()` below asks the
    # CHOSEN venue. Checking Bybit's variables and then switching to Binance
    # would refuse a perfectly configured Binance mirror, or accept one with no
    # keys at all.
    if req.venue:
        os.environ[paper_testnet.VENUE_CHOICE_VAR] = req.venue
        settings._persist_env(paper_testnet.VENUE_CHOICE_VAR, req.venue)
        paper_testnet.reset()

    if req.enabled and not paper_testnet.credentials_present():
        raise HTTPException(
            status_code=400,
            detail=(
                "No Bybit testnet credentials. Set BYBIT_TESTNET_API_KEY and "
                "BYBIT_TESTNET_SECRET in .env and restart, then enable this. They are "
                "SEPARATE from the mainnet pair on purpose: verifying on testnet must "
                "never require pasting a testnet key over a live one, because putting "
                "the live one back is where a real key ends up in play by accident."
            ),
        )

    text = "true" if req.enabled else "false"
    os.environ[paper_testnet.ENV_VAR] = text
    settings._persist_env(paper_testnet.ENV_VAR, text)
    # Drop the cached client so a credential change made alongside this is picked
    # up without a restart.
    paper_testnet.reset()

    check = None
    if req.enabled and req.verify:
        check = await paper_testnet.verify()
        if not check.get("ok"):
            # The setting STAYS ON and the failure is reported. Reverting it here
            # would hide a real, fixable problem (a revoked key, a mainnet key in
            # the testnet slot) behind a switch that silently refused to move —
            # and connected mode refuses unconfirmed fills until repaired.
            logger.warning(
                "Testnet mirror enabled but verification FAILED: %s", check.get("reason")
            )

    logger.warning(
        "BYBIT TESTNET MIRROR %s BY THE OPERATOR. Paper fills %s.",
        "ENABLED" if req.enabled else "DISABLED",
        "now come from the testnet exchange" if req.enabled else "are simulated again",
    )
    return {"ok": True, "enabled": req.enabled, "verification": check,
            "status": paper_testnet.status()}
