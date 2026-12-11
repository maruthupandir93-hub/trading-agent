"""ONE end-to-end test of the profit lock on a REAL trade's REAL price path.

Trade 26 of the live ledger: ETH LONG opened 2026-12-10 02:17:32 UTC at 1477.36,
stop placed 1458.2322 (1R = 19.1278), target 1515.6156. Live it reached +0.67R and
then fell to the full stop: -0.63. Here the REAL ExecutionAgent (paper fill), the
REAL PositionMonitorAgent and the REAL paper book run it on Binance's 1-minute
prices for that window, once with the lock OFF and once ON (35% / 80%).
Inside each minute the price is fed best-first, then worst (the strict order).
No database, no exchange, no orders. Needs network for Binance's PUBLIC 1-minute
candles (no key). Run from the repo root:

    python scripts/profit_lock_replay.py

Expected (2026-12-11): lock OFF -> stop-loss about -0.76; lock ON -> profit-lock
about +0.23 after the stop moved 1458.23 -> 1486.92. Exit prices sit slightly past
their levels because a paper fill uses the tick that crossed the level.
"""
import asyncio, json, os, sys, urllib.request
sys.path.insert(0, os.getcwd()); sys.path.insert(0, os.path.join(os.getcwd(), "scripts"))
import full_system_exercise as fse           # pins a dead DATABASE_URL and paper mode
from backend.core.message_bus import get_message_bus

SYM, ENTRY, STOP, QTY = "ETH/USDT", 1477.36, 1458.2322, 0.034
TARGET = ENTRY + 2 * (ENTRY - STOP)
import datetime as _dt
_u = _dt.timezone.utc
A = int(_dt.datetime(2026, 12, 10, 2, 17, 32, tzinfo=_u).timestamp() * 1000)
Z = int(_dt.datetime(2026, 12, 10, 8, 49, 51, tzinfo=_u).timestamp() * 1000)
url = f"https://fapi.binance.com/fapi/v1/klines?symbol=ETHUSDT&interval=1m&startTime={A}&endTime={Z}&limit=1500"
BARS = json.load(urllib.request.urlopen(url, timeout=30))[1:]

async def run(lock: bool):
    if lock:
        os.environ.update(PROFIT_LOCK_ENABLED="on", PROFIT_LOCK_START_PCT="35", PROFIT_LOCK_KEEP_PCT="80")
    else:
        os.environ["PROFIT_LOCK_ENABLED"] = "off"
    executor, monitor = await fse.fresh()
    closed = []
    get_message_bus().subscribe("POSITION_CLOSED", lambda e: closed.append(e))
    await fse.open_position(symbol=SYM, direction="LONG", size=QTY, entry=ENTRY,
                            stop=STOP, target=TARGET, leverage=10)
    pos = next(iter(monitor._open.values()))
    stops, peak_r = [pos.stop_loss], 0.0
    for b in BARS:
        for px in (float(b[2]), float(b[3]), float(b[4])):          # high, low, close
            await fse.tick(SYM, px)
            await asyncio.sleep(0)
            if closed: break
            peak_r = max(peak_r, (px - ENTRY) / (ENTRY - STOP))
            if monitor._open and pos.stop_loss != stops[-1]:
                stops.append(pos.stop_loss)
        if closed: break
    e = closed[0] if closed else None
    print(f"\nLOCK {'ON  (35% / 80%)' if lock else 'OFF'}")
    print(f"  best reached   +{peak_r:.2f}R  (price {ENTRY + peak_r*(ENTRY-STOP):.2f})")
    print(f"  stop moves     {' -> '.join(f'{s:.2f}' for s in stops)}")
    if e:
        print(f"  closed by      {e.exit_reason} at {e.exit_price:.2f}")
        print(f"  realised P&L   {e.realized_pnl:+.4f} (after fees)")
    else:
        print("  still open at the end of the window")
    return e

async def main():
    print(f"Trade 26: ETH LONG entry {ENTRY}, stop {STOP:.2f}, target {TARGET:.2f}; "
          f"{len(BARS)} one-minute candles of real prices. Live result: stop-loss, -0.63")
    off = await run(False)
    on = await run(True)
    ok = (off is not None and off.exit_reason == "stop-loss" and off.realized_pnl < 0
          and on is not None and on.exit_reason == "profit-lock" and on.realized_pnl > 0)
    print("\nRESULT:", "PASS — the lock turned this losing trade into a profit"
          if ok else "FAIL — see above")
    return 0 if ok else 1
sys.exit(asyncio.run(main()))
