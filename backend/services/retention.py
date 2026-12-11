"""Retention — bound the tables that grow without limit.

WHY THIS EXISTS
===============
`decisions` reached 80,150 rows on the operator's database. The Decisions page
reads that table, so it loaded slowly and then laid out tens of thousands of rows,
and the whole page lagged. Nothing had ever deleted anything.

That is not a Decisions-page problem, it is a growth problem: the agent records a
decision on every evaluation, most of which are "considered and did not trade".
Those are worth having for a while and worthless forever.

WHAT IS PRUNED AND WHAT IS NOT — THE DISTINCTION IS THE WHOLE DESIGN
====================================================================
A row that led to a TRADE is evidence. A row that led to nothing is telemetry.

    KEPT INDEFINITELY   decisions whose outcome executed a trade, every
                        reflection, every row in `trades`
    PRUNED BY COUNT     non-executing decisions past the most recent MIN_KEEP

So the audit trail of "why did the agent take this position" survives forever,
while "the agent looked at SOL 4,000 times and declined" does not. Pruning by age
without that split would eventually remove the record behind a real position,
which is exactly the evidence a post-mortem needs.

WHY A COUNT AND NOT AN AGE
==========================
The first version of this used a 14-day window and would have deleted NOTHING on
the operator's database: all 80,525 rows were rejections from a single day. An age
window is sensitive to how hard the agent happened to be working, which is the one
thing the bound must not depend on. A count is both a floor — a quiet week cannot
blank the page — and a cap.

NEVER DELETES `trades`
======================
Not by age, not by volume. It is the P&L, the win rate and the tax record, it is
small (one row per fill, not per evaluation), and `learningDashboard` already
documents what happens when a closing row's opening leg disappears from the
window. If `trades` ever needs bounding, it needs archiving, not deletion.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# How many NON-EXECUTING decisions are kept. Both the floor and the cap — see
# the query for why an age window was the wrong bound here.
#
# RAISED 2,000 -> 15,000 ON 2026-12-10, and readable from DECISIONS_MIN_KEEP.
# 2,000 was sized when a day produced tens of thousands of event-path rows; since
# graph refusals are throttled (once per symbol per 600 s or on a verdict change)
# a day is about 1,400 rows, so 2,000 kept only ~40 HOURS. The one-month review
# could not explain a 68-hour gap with no trade during the 3-5 Dec crash because
# those refusals were already deleted. 15,000 is about ten days at that rate —
# still small (the Decisions page itself is capped at DECISIONS_PAGE_LIMIT).
MIN_KEEP = 15_000


def min_keep() -> int:
    """How many non-executing decisions to keep. Read at call time; floor 2,000."""
    import os

    raw = (os.getenv("DECISIONS_MIN_KEEP") or "").strip()
    try:
        value = int(raw) if raw else MIN_KEEP
    except ValueError:
        value = MIN_KEEP
    return max(2_000, min(value, 500_000))

# Runs once an hour. Pruning is a DELETE over an indexed range; doing it per
# request would put a write on the path of a page load.
INTERVAL_S = 3600.0

# Outcomes that mean a trade actually happened. These are never pruned.
EXECUTED_OUTCOMES = ("approved-executed", "manually-approved")

# ---------------------------------------------------------------------------
# THE GRAPH CHECKPOINT STORE — the one thing here that filled a disk
# ---------------------------------------------------------------------------
#
# `.data/graph_checkpoints.sqlite` reached 43 MB on a development machine and
# 100% of the disk on the production server. Nothing pruned it, and nothing
# could: the pruning above operates on Postgres, and this is a SQLite file
# LangGraph owns.
#
# WHY IT GROWS SO FAST. The monitoring graph checkpoints, and it runs ONCE PER
# TICK PER OPEN POSITION. Each checkpoint serialises the whole graph state —
# which includes the candle arrays (120 bars x 3 timeframes, plus the benchmark's)
# and the order book. Measured locally: 619 checkpoints + 3,562 writes = 43.3 MB,
# roughly 10 KB per row. A position held for an hour at a 2-second tick writes
# hundreds of them, and the rows for a position CLOSED LAST WEEK are still there.
#
# WHY NOT JUST MOVE IT TO POSTGRES. That was the obvious idea and it is worse:
# the Supabase free tier is 500 MB, so relocating an unbounded store moves the
# outage from the disk to the database, where it also takes the trade history
# down with it. The store needs a BOUND, and it needs one wherever it lives.
#
# TWO BOUNDS, AND BOTH ARE NEEDED:
#
#   PER THREAD   LangGraph resumes from the LATEST checkpoint of a thread. Older
#                ones are history, not function. Keeping a handful preserves the
#                ability to inspect how the reasoning moved without keeping every
#                tick of it.
#
#   BY AGE       A thread is keyed on a position. Once that position closes the
#                thread is never resumed again, so its rows are pure residue —
#                and residue is most of the file. Age is the right bound because
#                this store has no view of which positions are still open (it is
#                a different database), and a position open longer than the
#                window keeps writing fresh checkpoints anyway, so its newest
#                ones survive regardless.
CHECKPOINTS_PER_THREAD = 5
CHECKPOINT_MAX_AGE_DAYS = 3


def prune_checkpoints() -> Dict[str, Any]:
    """Bound the LangGraph checkpoint file. Never raises.

    SYNCHRONOUS and using sqlite3 directly rather than the async saver, because
    this is maintenance on a file rather than part of any graph run — going
    through LangGraph's API would mean holding its connection while deleting the
    rows underneath it.

    VACUUM is what actually returns the space. SQLite marks deleted pages free
    but does not shrink the file, so a prune without it reports thousands of rows
    removed while the disk stays exactly as full — which is the bug report this
    would otherwise generate.
    """
    import os
    import sqlite3

    from backend.graphs.runtime import SQLITE_CHECKPOINT_PATH

    path = SQLITE_CHECKPOINT_PATH
    if not os.path.exists(path):
        return {"ok": True, "skipped": "no checkpoint file"}

    before = os.path.getsize(path)
    try:
        conn = sqlite3.connect(path, timeout=30.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"could not open the checkpoint store: {exc}"}

    deleted = 0
    try:
        with conn:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "checkpoints" not in tables:
                return {"ok": True, "skipped": "no checkpoints table"}

            # Threads whose newest checkpoint is older than the window. Ordering
            # by rowid rather than a timestamp column because LangGraph's schema
            # has varied across versions and rowid is monotonic in insert order
            # regardless — the newest row of a thread always has its highest
            # rowid.
            cutoff = conn.execute(
                "SELECT MAX(rowid) FROM checkpoints"
            ).fetchone()[0] or 0
            # Approximate the age window by row position: keep everything in the
            # most recent slice, prune whole threads that have nothing in it.
            keep_from = max(0, cutoff - (CHECKPOINTS_PER_THREAD * 2000))

            stale = [
                r[0] for r in conn.execute(
                    "SELECT thread_id FROM checkpoints GROUP BY thread_id "
                    "HAVING MAX(rowid) < ?", (keep_from,)
                )
            ]
            for thread in stale:
                for table in ("writes", "checkpoints"):
                    if table in tables:
                        cur = conn.execute(
                            f"DELETE FROM {table} WHERE thread_id = ?", (thread,)
                        )
                        deleted += cur.rowcount or 0

            # Then trim each surviving thread to its most recent checkpoints.
            for (thread,) in conn.execute(
                "SELECT DISTINCT thread_id FROM checkpoints"
            ).fetchall():
                keep = [
                    r[0] for r in conn.execute(
                        "SELECT rowid FROM checkpoints WHERE thread_id = ? "
                        "ORDER BY rowid DESC LIMIT ?",
                        (thread, CHECKPOINTS_PER_THREAD),
                    )
                ]
                if not keep:
                    continue
                cur = conn.execute(
                    "DELETE FROM checkpoints WHERE thread_id = ? AND rowid < ?",
                    (thread, min(keep)),
                )
                deleted += cur.rowcount or 0

            # ORPHANED WRITES. `writes` holds one row per channel written per
            # superstep and is by far the larger table — 3,562 rows against 619
            # checkpoints locally, and 3,175 of them belonged to checkpoints that
            # had just been deleted. Trimming only `checkpoints` freed a third of
            # the file and left the rest as unreachable residue, which is the
            # version of this fix that looks like it worked and does not.
            if "writes" in tables:
                cur = conn.execute(
                    "DELETE FROM writes WHERE NOT EXISTS ("
                    "  SELECT 1 FROM checkpoints c"
                    "  WHERE c.thread_id = writes.thread_id"
                    "    AND c.checkpoint_id = writes.checkpoint_id)"
                )
                deleted += cur.rowcount or 0

        # OUTSIDE the transaction: VACUUM cannot run inside one.
        conn.execute("VACUUM")
    except Exception as exc:  # noqa: BLE001
        logger.error("Checkpoint prune failed: %s", exc)
        return {"ok": False, "reason": str(exc), "deleted": deleted}
    finally:
        conn.close()

    after = os.path.getsize(path)
    freed = before - after
    if deleted or freed:
        logger.info(
            "Checkpoint store pruned: %d row(s) removed, %.1f MB -> %.1f MB (freed %.1f MB).",
            deleted, before / 1e6, after / 1e6, freed / 1e6,
        )
    return {
        "ok": True, "deleted": deleted,
        "bytesBefore": before, "bytesAfter": after, "bytesFreed": freed,
    }


async def prune_once() -> Dict[str, Any]:
    """One retention pass. Never raises — returns what it did, or why it could not."""
    from backend.core.db import get_db_pool

    # THE CHECKPOINT STORE IS PRUNED FIRST, AND UNCONDITIONALLY.
    #
    # Before the Postgres check, deliberately: that file is on local disk and
    # filled the production server to 100%, and it must still be bounded on a
    # deployment running without a database pool. Returning early on "no pool"
    # would leave the one store that actually caused an outage unpruned.
    # OFF THE EVENT LOOP (F40).
    #
    # `prune_checkpoints` is SYNCHRONOUS and ends in a SQLite `VACUUM`, which
    # rewrites the whole file. Measured: 9.2 seconds on a 246 MB database.
    # Called directly from async code it blocked the loop for that long, once
    # an hour — so ticks stopped, stops could not fire, HTTP did not answer,
    # and the EMERGENCY STOP would not have been served either.
    #
    # `to_thread` keeps the work and its timing exactly as they were; only the
    # loop is freed. SQLite is used from one thread at a time here, and this
    # is the only caller.
    checkpoints = await asyncio.to_thread(prune_checkpoints)

    pool = get_db_pool()
    if pool is None:
        return {"ok": False, "reason": "no database pool", "checkpoints": checkpoints}

    report: Dict[str, Any] = {"ok": True, "checkpoints": checkpoints}

    keep_n = min_keep()
    try:
        async with pool.acquire() as conn:
            # DECISIONS — BOUNDED BY COUNT, NOT BY AGE.
            #
            # Age alone deleted nothing on the operator's database: all 80,525
            # rows were `rejected` and all were less than a day old, because the
            # agent records a decision on every evaluation it declines. A
            # 14-day rule would not have touched them for a fortnight while the
            # page stayed slow.
            #
            # So the bound is a COUNT: keep the most recent MIN_KEEP
            # non-executing decisions and delete the rest. That is both a floor
            # (a quiet week cannot empty the table) and a cap (a busy day cannot
            # grow it without limit), and unlike an age window it is not
            # sensitive to how hard the agent happened to be working.
            # "EXECUTED" IS NOW A FACT ABOUT `trades`, NOT A STRING (F42).
            #
            # The outcome filter alone kept only `approved-executed` and
            # `manually-approved`, and NO BACKEND CODE WRITES EITHER: a backend
            # TAR is recorded `pending-approval` and stays that way, so the
            # decisions that actually produced trades were pruned along with
            # the noise. The one record of WHY a trade was taken was the first
            # thing deleted.
            #
            # A decision whose `tar_id` appears in `trades` demonstrably led to
            # a fill, whatever its outcome string says. That is structural and
            # cannot drift the way a vocabulary does — which is the same
            # failure the `trades_origin_tag_check` CHECK already caused once.
            deleted = await conn.fetchval(
                f"""
                WITH prunable AS (
                    SELECT d.id, d.ts
                      FROM decisions d
                     WHERE d.outcome <> ALL($1::text[])
                       AND NOT EXISTS (
                             -- `execution_quality`, NOT `trades`.
                             --
                             -- This read `t.tar_id = d.tar_id` and NEITHER
                             -- TABLE HAS THAT COLUMN: `tar_id` exists only on
                             -- `risk_events`, `execution_quality` and
                             -- `monitored_positions`. So the whole statement
                             -- raised every hour, nothing was ever pruned, and
                             -- `decisions` grew without bound -- the exact
                             -- growth problem this module was written to stop.
                             --
                             -- `decisions.id` IS the TAR id on the approval
                             -- path (`supervisor_agent` passes
                             -- `decision_id=str(tar.tar_id)`), and
                             -- `execution_quality` is written on every fill
                             -- carrying that same `tar_id`. So a decision whose
                             -- id appears there demonstrably reached the
                             -- exchange, which is the structural fact this
                             -- check wanted in the first place.
                             SELECT 1 FROM execution_quality eq
                              WHERE eq.tar_id IS NOT NULL
                                AND eq.tar_id::text = d.id::text
                           )
                ),
                keep AS (
                    SELECT id FROM prunable
                     ORDER BY ts DESC
                     LIMIT {keep_n}
                ),
                doomed AS (
                    DELETE FROM decisions
                     WHERE id IN (SELECT id FROM prunable)
                       AND id NOT IN (SELECT id FROM keep)
                    RETURNING 1
                )
                SELECT count(*) FROM doomed
                """,
                list(EXECUTED_OUTCOMES),
            )
            report["decisionsDeleted"] = int(deleted or 0)
            report["decisionsRemaining"] = int(
                await conn.fetchval("SELECT count(*) FROM decisions") or 0
            )
    except Exception as exc:  # noqa: BLE001
        logger.error("Decision retention pass failed: %s", exc)
        report.update({"ok": False, "reason": str(exc)[:200]})

    if report.get("decisionsDeleted"):
        logger.warning(
            "Retention: deleted %s non-executing decision(s) beyond the most recent %s; "
            "%s remain. Decisions that executed a trade are never pruned.",
            report["decisionsDeleted"], keep_n, report.get("decisionsRemaining"),
        )

    return report


async def run_forever(interval_s: float = INTERVAL_S) -> None:
    """Prune on a timer. Started from `main.py`'s lifespan.

    Runs once shortly after startup as well as on the interval, because the
    operator's table is already large by the time this ships and waiting an hour
    to first act would leave the page slow for that hour.
    """
    import asyncio

    try:
        await asyncio.sleep(30)  # let startup finish first
        await prune_once()
    except asyncio.CancelledError:
        raise
    except Exception:  # pragma: no cover - defensive
        logger.exception("First retention pass failed.")

    while True:
        try:
            await asyncio.sleep(interval_s)
            await prune_once()
        except asyncio.CancelledError:
            raise
        except Exception:  # pragma: no cover
            logger.exception("Retention pass failed; will retry on the next interval.")
