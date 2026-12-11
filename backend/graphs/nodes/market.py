"""Phase 24 — Market State Graph nodes (spec Section 7).

    Market Event -> Data Validation -> Feature Generation -> Market Analysis
                 -> Regime Detection -> Market State

    Example result:
    { "regime": "TRENDING_BULL", "volatility": "MEDIUM", "liquidity": "HIGH",
      "trend_strength": 0.82, "confidence": 0.87 }

ALL FIVE NODES ARE DETERMINISTIC. NONE CALLS A MODEL.
----------------------------------------------------
Every field in the spec's example output is a computed number. There is nothing
here for a model to judge, and making any of it an LLM call would mean the same
candles could produce a different regime on a re-run — which would make the
regime gate in `algorithms/strategy_profiles` non-reproducible and destroy the
ability to backtest a strategy's own eligibility.

`contracts.py` enforces this: these nodes declare `deterministic=True`, and
`market_regime`/`technical_analysis`/`market_data` are all in
`DETERMINISTIC_ONLY_FIELDS`, so an LLM node could not write them even if one
were added later.

THESE NODES ARE THIN WRAPPERS
-----------------------------
The computation already exists and is already tested — `market_intelligence`'s
EMA/ATR/support-resistance helpers, `regime_agent.detect_market_regime`,
`sentiment_agent.fetch_macro_data`. A node's job is to read state, call that, and
write named fields. If a node here contained new trading logic, the logic would
be in the wrong place and would drift from the version the event-driven agents
use.

SECTION 39.4 — WHY `run_multi_timeframe_analysis` IS NOT CALLED HERE
-------------------------------------------------------------------
`market_intelligence.run_multi_timeframe_analysis()` fetches its own klines
internally. Calling it from a node would re-fetch market data mid-graph, so a
resumed run would reason over a DIFFERENT market than the decision it is meant to
be continuing. Instead `validate_market_data` fetches every timeframe ONCE into
`state['market_data']`, and the later nodes call `analyze_market_structure()` on
those stored candles.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

import numpy as np

from backend.agents.market_intelligence import (
    analyze_market_structure,
    calculate_atr,
    calculate_ema,
)
from backend.agents.regime_agent import detect_market_regime
from backend.graphs.contracts import NodeContract
from backend.graphs.registry import register_node
from backend.graphs.state import (
    VolatilityState,
    MarketRegimeState,
    MarketSnapshot,
    SentimentAnalysis,
    TechnicalAnalysis,
    TradingState,
)
from backend.services.market_data import fetch_klines, get_price

from backend.services import volatility_journal

logger = logging.getLogger(__name__)

# Timeframes fetched once per run. 15m drives the decision; 1h and 4h give the
# higher-timeframe context the debate uses to cut conviction on a
# counter-trend read.
TIMEFRAMES = ("15m", "1h", "4h")
PRIMARY_TIMEFRAME = "15m"

# THE DAILY CHART, fetched for the traded symbol only (2026-12-10 review).
#
# NOT added to TIMEFRAMES on purpose: `_multi_timeframe_trend` votes over that
# tuple, and adding a fourth timeframe would silently change the 1h/4h gate and
# the structure trend every snapshot records. The daily candles are read by ONE
# consumer, `market_context.daily_trend`, which the Risk Gateway uses to refuse a
# LONG while the daily trend is down — measured as the worst group of entries in
# all four periods of a six-month replay. 120 completed days covers the EMA50 it
# needs with room to spare. Fetched here, at the single fetch point, so the gate
# stays replay-safe (Section 39.4).
DAILY_TIMEFRAME = "1d"

# FOUND BY RUNNING IT, NOT BY READING IT (2026-12-11): with the paper mirror OFF
# and USE_TESTNET=true, `fetch_klines` goes through ccxt's sandbox, which serves
# only ~10 daily candles (and ~56 4h ones). The daily trend then reads "unknown"
# on every run and the long refusal silently never fires — a gate that reports
# itself switched on while measuring nothing. With the mirror on (the live
# server) the demo host serves the full 120 and this is never used.
#
# So when the configured source is too short, the daily chart is read from
# Binance's PUBLIC futures endpoint (no key). A daily trend is a property of the
# market over months; the demo exchange's daily closes match mainnet's (checked:
# ETH 1443.75 / 1443.75, XRP 0.7787 / 0.7782), so this is the same evidence, not
# a different market. Best-effort: a failure leaves the short series in place and
# the trend reads "unknown", exactly as before.
DAILY_MIN_CANDLES = 60
_MAINNET_DAILY_URL = "https://fapi.binance.com/fapi/v1/klines?symbol={sym}&interval=1d&limit=120"


async def _public_daily_candles(symbol: str) -> List[Dict[str, Any]]:
    from backend.services.upstream import fetch_json

    sym = symbol.split(":")[0].replace("/", "").upper()
    try:
        res = await fetch_json(_MAINNET_DAILY_URL.format(sym=sym),
                               label=f"daily candles {symbol}", retries=0)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Public daily candles for %s unavailable: %s", symbol, exc)
        return []
    if not res.ok or not isinstance(res.data, list):
        logger.warning("Public daily candles for %s unavailable: %s", symbol, res.error)
        return []
    out: List[Dict[str, Any]] = []
    for r in res.data:
        try:
            out.append({"openTime": int(r[0]), "open": float(r[1]), "high": float(r[2]),
                        "low": float(r[3]), "close": float(r[4]), "volume": float(r[5]),
                        "closeTime": int(r[6])})
        except (TypeError, ValueError, IndexError):
            continue
    return out

# The market's beta. Every alt follows it, so its trend is context for a decision
# on any OTHER symbol. Deliberately the same constant `triggers.BTC_SYMBOL` uses:
# BTC is the benchmark whether or not it is itself tradeable, and
# `tradeable_universe` excluding it as an INSTRUMENT must not remove it as a
# SIGNAL. That separation is the whole point of that module.
BENCHMARK_SYMBOL = "BTC/USDT"

# Minimums, and what each one gates. Stated as constants because a node that
# silently proceeds on thin data produces a confident-looking regime derived
# from almost nothing.
MIN_CANDLES_FOR_STRUCTURE = 21   # analyze_market_structure's own floor
MIN_CANDLES_FOR_REGIME = 20      # detect_market_regime's floor
MIN_CANDLES_FOR_ATR = 15

# Volatility banding, as a per-candle stdev of returns. 1% per 15m candle is
# already brisk for a major pair.
VOL_MEDIUM_THRESHOLD = 0.004
VOL_HIGH_THRESHOLD = 0.010


# ===========================================================================
# 1. Data Validation
# ===========================================================================

async def validate_market_data(state: TradingState) -> Optional[Dict[str, Any]]:
    """Fetch and VALIDATE market data. The only node that writes `market_data`.

    IT REJECTS BAD DATA RATHER THAN REPAIRING IT.

    A validation node that forward-fills a gap, or substitutes the last good
    candle, produces a snapshot that looks complete and is not. Every downstream
    node would then compute confidently over invented bars. So each check either
    passes the data through or records the reason it cannot be used, and the
    graph continues with `market_data=None` — which the later nodes handle by
    reporting themselves unavailable.

    Section 39.4: this is the single fetch point. Everything downstream reads
    `state['market_data']`.
    """
    symbol = state["symbol"]
    problems: List[str] = []

    # Fetch independent timeframes and specialist feeds concurrently. All bars
    # use the same run-start cutoff, so a candle closing mid-fetch cannot leak
    # into some of the indicators but not others.
    keys = [(symbol, tf) for tf in TIMEFRAMES] + [(symbol, DAILY_TIMEFRAME)]
    if symbol != BENCHMARK_SYMBOL:
        keys += [(BENCHMARK_SYMBOL, tf) for tf in TIMEFRAMES]
    fetched = await asyncio.gather(
        *(fetch_klines(sym, tf, limit=120) for sym, tf in keys),
        _fetch_specialist_feeds(symbol), return_exceptions=True,
    )
    candles: Dict[str, List[Dict[str, Any]]] = {}
    benchmark_candles: Dict[str, List[Dict[str, Any]]] = {}
    benchmark_symbol = BENCHMARK_SYMBOL if symbol != BENCHMARK_SYMBOL else None
    for (sym, tf), bars in zip(keys, fetched[:-1]):
        if isinstance(bars, BaseException):
            problems.append(f"{sym} {tf} klines failed: {type(bars).__name__}")
            continue
        clean, rejected = _validate_candles(bars or [], tf)
        clean = _closed_candles(clean, state["started_at"])
        if rejected:
            problems.append(f"{sym} {tf}: {len(rejected)} malformed candles discarded")
        if not clean:
            problems.append(f"{sym} {tf}: no completed candles available")
            continue
        (candles if sym == symbol else benchmark_candles)[tf] = clean
    # The daily chart's fallback (see DAILY_MIN_CANDLES). Only when the
    # configured source returned too little to measure an EMA50.
    # Never on a run whose primary candles failed: that run must stay "no market
    # data", not become a snapshot made of daily bars alone.
    if candles.get(PRIMARY_TIMEFRAME) and len(candles.get(DAILY_TIMEFRAME) or []) < DAILY_MIN_CANDLES:
        public = _closed_candles(
            _validate_candles(await _public_daily_candles(symbol), DAILY_TIMEFRAME)[0],
            state["started_at"],
        )
        if len(public) > len(candles.get(DAILY_TIMEFRAME) or []):
            candles[DAILY_TIMEFRAME] = public
        else:
            problems.append(f"{symbol} 1d: only {len(candles.get(DAILY_TIMEFRAME) or [])} "
                            f"daily candles; the daily trend will read unknown")
    # Read after I/O, including on the no-candles path so its diagnostic survives.
    price = get_price(symbol)
    if price <= 0:
        problems.append(f"no live price for {symbol} (feed returned {price})")
    if not candles:
        return {"unavailable": [f"market_data ({'; '.join(problems)})"]}
    feeds = fetched[-1]
    if isinstance(feeds, BaseException):
        book_bids, book_asks, tape, headlines = [], [], [], []
        feed_problems = {"specialists": type(feeds).__name__}
    else:
        book_bids, book_asks, tape, headlines, feed_problems = feeds

    snapshot = MarketSnapshot(
        symbol=symbol,
        price=price if price > 0 else None,
        candles=candles,
        # Read from state, not from time.time(). Section 39.4: a wall-clock read
        # inside a node returns a different value on replay.
        fetched_at=state["started_at"],
        source="websocket+rest",
        order_book_bids=book_bids,
        order_book_asks=book_asks,
        trade_tape=tape,
        headlines=headlines,
        benchmark_symbol=benchmark_symbol,
        benchmark_candles=benchmark_candles,
        feed_problems=feed_problems,
    )

    out: Dict[str, Any] = {"market_data": snapshot}
    if problems:
        out["unavailable"] = [f"market_data partial ({'; '.join(problems)})"]
    return out


async def _fetch_specialist_feeds(symbol: str):
    """Depth, tape and headlines for the specialist panel. NEVER raises.

    Returns `(bids, asks, tape, headlines, problems)`. Anything that could not be
    fetched comes back empty with its reason in `problems`, keyed by the
    specialist that will have to explain the absence.

    WHY THIS SWALLOWS EVERYTHING
    ----------------------------
    `validate_market_data` is the node every other node depends on. If a slow RSS
    feed could raise out of it, `wrap_node` would record the whole node as errored
    and the run would lose its candles — trading a degraded news specialist for a
    dead graph. The three feeds here are additive evidence; none of them is a
    precondition for reasoning about price.
    """
    import asyncio as _asyncio

    problems: Dict[str, str] = {}
    bids: List[Dict[str, float]] = []
    asks: List[Dict[str, float]] = []
    tape: List[Dict[str, Any]] = []
    headlines: List[Dict[str, Any]] = []

    try:
        from backend.services.microstructure_feed import fetch_headlines, fetch_microstructure

        micro_result, news_result = await _asyncio.gather(
            fetch_microstructure(symbol),
            fetch_headlines(),
            return_exceptions=True,
        )
    except Exception as exc:  # noqa: BLE001
        reason = f"specialist feed fetch failed entirely: {type(exc).__name__}: {exc}"
        logger.warning("%s (%s)", reason, symbol)
        return [], [], [], [], {"orderflow": reason, "liquidity": reason, "news": reason}

    if isinstance(micro_result, Exception):
        reason = f"depth/tape fetch raised {type(micro_result).__name__}: {micro_result}"
        problems["orderflow"] = reason
        problems["liquidity"] = reason
    else:
        bids = list(micro_result.bids)
        asks = list(micro_result.asks)
        tape = list(micro_result.trades)
        if micro_result.reason:
            # A PARTIAL fetch still populates what arrived. The book and the tape
            # fail independently, and refusing both because one failed would
            # discard evidence that is sitting right there.
            if not bids or not asks:
                problems["liquidity"] = micro_result.reason
            if not tape:
                problems["orderflow"] = micro_result.reason

    if isinstance(news_result, Exception):
        problems["news"] = f"headline fetch raised {type(news_result).__name__}: {news_result}"
    else:
        headlines, failed_sources = news_result
        if failed_sources and not headlines:
            problems["news"] = "every headline feed failed: " + "; ".join(failed_sources)
        elif failed_sources:
            # Recorded but NOT a blocker. Some headlines arrived, and the
            # specialist should say which sources are missing rather than refuse.
            problems["news_partial"] = "; ".join(failed_sources)

    return bids, asks, tape, headlines, problems


def _closed_candles(bars: List[Dict[str, Any]], as_of: float) -> List[Dict[str, Any]]:
    """Filter exchange bars against the recorded run time (seconds UTC).

    Production adapters include closeTime in milliseconds. Untimed historical
    fixtures remain supported; no wall-clock reads occur during replay.
    """
    result = []
    for bar in bars:
        end = bar.get("closeTime")
        if end is None:
            result.append(bar)
            continue
        try:
            if float(end) < as_of * 1000:
                result.append(bar)
        except (ValueError, TypeError):
            continue
    return result


def _validate_candles(
    bars: List[Dict[str, Any]], timeframe: str
) -> tuple[List[Dict[str, Any]], List[str]]:
    """Drop structurally invalid candles, and say which were dropped.

    A candle is invalid when it cannot be arithmetic — a non-positive price, or a
    high below its low. Those are not edge cases to tolerate: `high < low` makes
    every range and ATR calculation meaningless, and a zero close makes every
    return calculation divide by zero.

    Deliberately does NOT drop outliers. A 20% candle is not invalid data, it is
    a 20% move, and discarding it would hide exactly the event the system should
    be reasoning about.
    """
    clean: List[Dict[str, Any]] = []
    rejected: List[str] = []

    for i, bar in enumerate(bars):
        try:
            o, h, l, c = float(bar["open"]), float(bar["high"]), float(bar["low"]), float(bar["close"])
            v = float(bar.get("volume", 0.0))
        except (KeyError, TypeError, ValueError):
            rejected.append(f"{timeframe}[{i}] missing or non-numeric OHLC")
            continue

        if min(o, h, l, c) <= 0:
            rejected.append(f"{timeframe}[{i}] non-positive price")
            continue
        if h < l:
            rejected.append(f"{timeframe}[{i}] high {h} below low {l}")
            continue
        if v < 0:
            rejected.append(f"{timeframe}[{i}] negative volume")
            continue

        clean.append(bar)

    return clean, rejected


# ===========================================================================
# 2. Feature Generation
# ===========================================================================

def generate_features(state: TradingState) -> Optional[Dict[str, Any]]:
    """EMA / ATR / RSI / support / resistance from the stored candles.

    Reads `state['market_data']`; never fetches. If the snapshot is missing or
    too thin it reports unavailable and writes no features, rather than emitting
    zeros — a zero ATR would be read downstream as "no volatility" and would make
    `compute_stop_loss_take_profit` refuse, which is the right outcome but for
    the wrong stated reason.
    """
    snapshot = state.get("market_data")
    if snapshot is None:
        return {"unavailable": ["features (no market data)"]}

    bars = snapshot.candles.get(PRIMARY_TIMEFRAME, [])
    if len(bars) < MIN_CANDLES_FOR_STRUCTURE:
        return {
            "unavailable": [
                f"features ({len(bars)} {PRIMARY_TIMEFRAME} candles, "
                f"need {MIN_CANDLES_FOR_STRUCTURE})"
            ]
        }

    closes = np.array([float(b["close"]) for b in bars])
    highs = np.array([float(b["high"]) for b in bars])
    lows = np.array([float(b["low"]) for b in bars])

    structure = analyze_market_structure(bars)

    atr_series = calculate_atr(highs, lows, closes, 14)
    atr = float(atr_series[-1]) if len(atr_series) and atr_series[-1] > 0 else None

    ema9 = calculate_ema(closes, 9)
    ema21 = calculate_ema(closes, 21)

    rsi = _rsi(closes)

    # Volume: relative volume and sudden-surge detection. Recorded here so the
    # signal that moved (or did not move) a trade is visible in the trace and the
    # feature set, not only inside the debate's Volume argument. Pure read of the
    # candles already fetched — no I/O.
    from backend.algorithms.volume_analysis import analyze_volume

    vol = analyze_volume(bars)

    # `analyze_market_structure` returns support/resistance as LISTS of levels.
    # The nearest below/above the current price is what a stop or target would
    # use; taking min/max of the whole list would give the extremes of the
    # window, which are not actionable levels.
    price = float(closes[-1])
    supports = [s for s in (structure.get("support") or []) if s < price]
    resistances = [r for r in (structure.get("resistance") or []) if r > price]

    technical = TechnicalAnalysis(
        trend=structure.get("trend"),
        multi_timeframe_trend=_multi_timeframe_trend(snapshot),
        support=max(supports) if supports else None,
        resistance=min(resistances) if resistances else None,
        atr=atr,
        rsi=rsi,
        features={
            "ema9": float(ema9[-1]) if len(ema9) else None,
            "ema21": float(ema21[-1]) if len(ema21) else None,
            "candles_used": len(bars),
            "timeframe": PRIMARY_TIMEFRAME,
            # Counts, so a caller can see the levels were found rather than
            # assuming the single nearest one is all there was.
            "support_levels_found": len(structure.get("support") or []),
            "resistance_levels_found": len(structure.get("resistance") or []),
            # Volume metrics — the sudden-move read. `rvol` is the latest candle vs
            # the prior 20-bar average; `volume_surge` fires when that is >= 1.5x;
            # `volume_direction` is the price direction the surge confirms.
            "rvol": round(vol.rvol, 3) if vol.rvol is not None else None,
            "volume_surge": vol.surge,
            "volume_direction": vol.direction,
            "volume_detail": vol.detail,
        },
    )

    out: Dict[str, Any] = {"technical_analysis": technical}
    missing = []
    if atr is None:
        missing.append("ATR")
    if rsi is None:
        missing.append("RSI")
    if missing:
        out["unavailable"] = [f"features partial (no {', '.join(missing)})"]
    return out


def _rsi(closes: np.ndarray, period: int = 14) -> Optional[float]:
    """Wilder-style RSI, or None when there is not enough history.

    None rather than 50. A neutral-looking 50 is indistinguishable from a
    measured neutral reading — the same class of bug as `fetch_macro_data`
    returning `fng: 50` on a failed request.
    """
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for i in range(len(closes) - period, len(closes)):
        change = float(closes[i] - closes[i - 1])
        if change >= 0:
            gains += change
        else:
            losses -= change
    avg_gain, avg_loss = gains / period, losses / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _multi_timeframe_trend(snapshot: MarketSnapshot) -> Optional[str]:
    """Consensus trend across the fetched timeframes.

    Returns None when fewer than two timeframes could be assessed — a
    "multi-timeframe" trend derived from one timeframe is just that timeframe's
    trend wearing a more authoritative name.
    """
    votes: List[str] = []
    for tf in TIMEFRAMES:
        bars = snapshot.candles.get(tf, [])
        if len(bars) < MIN_CANDLES_FOR_STRUCTURE:
            continue
        votes.append(analyze_market_structure(bars).get("trend") or "Neutral")

    if len(votes) < 2:
        return None

    bullish = votes.count("Bullish")
    bearish = votes.count("Bearish")
    if bullish > bearish:
        return "Bullish"
    if bearish > bullish:
        return "Bearish"
    return "Mixed"


# ===========================================================================
# 3. Market Analysis (macro / sentiment context)
# ===========================================================================

async def analyse_market(state: TradingState) -> Optional[Dict[str, Any]]:
    """Fear & Greed, funding and open interest.

    Uses `sentiment_agent.fetch_macro_data`, which returns None for anything it
    could not fetch plus an `unavailable` list — it was fixed to stop returning
    plausible neutral defaults. Those Nones are carried through rather than
    filled in.
    """
    from backend.agents.sentiment_agent import fetch_macro_data

    try:
        # THE SYMBOL UNDER ANALYSIS (F37). Without it the funding and
        # open-interest fields described BTC while the panel voted on SOL.
        macro = await fetch_macro_data(state.get("symbol"))
    except Exception as e:
        return {"unavailable": [f"sentiment (fetch failed: {e})"]}

    unavailable_fields = list(macro.get("unavailable") or [])

    sentiment = SentimentAnalysis(
        fear_greed=macro.get("fng"),
        classification=macro.get("fng_classification"),
        funding_rate=macro.get("funding_rate"),
        open_interest=macro.get("oi"),
        risk_level=_risk_level(macro),
        unavailable=unavailable_fields,
    )

    out: Dict[str, Any] = {"sentiment_analysis": sentiment}
    if unavailable_fields:
        out["unavailable"] = [f"sentiment partial (no {', '.join(unavailable_fields)})"]
    return out


def _risk_level(macro: Dict[str, Any]) -> str:
    """'unknown' when nothing could be measured, never 'normal'.

    'normal' would be read downstream as a measured all-clear. Same derivation as
    `MarketIntelligenceAgent._risk_level`, kept consistent so the graph and the
    event-driven agent cannot disagree about the same market.
    """
    fng, funding = macro.get("fng"), macro.get("funding_rate")
    if fng is None and funding is None:
        return "unknown"
    if fng is not None and (fng <= 20 or fng >= 80):
        return "elevated"
    if funding is not None and abs(funding) > 0.001:
        return "elevated"
    return "normal"


# ===========================================================================
# 4. Regime Detection
# ===========================================================================

def detect_regime(state: TradingState) -> Optional[Dict[str, Any]]:
    """Produce the spec Section 7 result: regime, volatility, liquidity,
    trend_strength, confidence.

    `confidence` HERE IS DATA COVERAGE, NOT A PREDICTION.

    The spec's example shows `"confidence": 0.87` without saying what it measures.
    It is defined here as the fraction of the five output fields that could
    actually be computed. That makes it verifiable and honest: a regime derived
    from 3 of 5 inputs reports 0.6, and a consumer can weight it accordingly.
    Defining it as a model's belief about the regime being correct would be a
    number nobody could check.
    """
    snapshot = state.get("market_data")
    technical = state.get("technical_analysis")

    if snapshot is None:
        return {
            "market_regime": MarketRegimeState(unavailable=["all (no market data)"]),
            "unavailable": ["regime (no market data)"],
        }

    bars = snapshot.candles.get(PRIMARY_TIMEFRAME, [])
    unavailable: List[str] = []

    # --- regime ---------------------------------------------------------
    regime: Optional[str] = None
    if len(bars) >= MIN_CANDLES_FOR_REGIME:
        classified = detect_market_regime(bars)
        # 'Unknown' is a real answer from the classifier meaning "not enough
        # history", so it is reported as unavailable rather than as a regime name.
        if classified and classified != "Unknown":
            regime = classified
        else:
            unavailable.append("regime")
    else:
        unavailable.append(f"regime ({len(bars)} candles, need {MIN_CANDLES_FOR_REGIME})")

    # --- volatility -----------------------------------------------------
    volatility, stdev = _volatility_band(bars)
    if volatility is None:
        unavailable.append("volatility")

    # --- liquidity ------------------------------------------------------
    liquidity, liq_detail = _liquidity_proxy(bars)
    if liquidity is None:
        unavailable.append("liquidity")

    # --- trend strength -------------------------------------------------
    trend_strength = _trend_strength(bars, technical)
    if trend_strength is None:
        unavailable.append("trend_strength")

    computed = sum(
        1 for v in (regime, volatility, liquidity, trend_strength) if v is not None
    )
    # 4 measurable fields; confidence is the fraction of them obtained.
    confidence = round(computed / 4.0, 3) if computed else 0.0

    state_out = MarketRegimeState(
        regime=regime,
        volatility=volatility,
        liquidity=liquidity,
        trend_strength=trend_strength,
        confidence=confidence,
        unavailable=unavailable,
    )

    out: Dict[str, Any] = {"market_regime": state_out}
    if unavailable:
        out["unavailable"] = [f"regime detection: {', '.join(unavailable)}"]
    logger.info(
        "Market state for %s: regime=%s vol=%s liq=%s strength=%s confidence=%.2f%s",
        state["symbol"], regime, volatility, liquidity, trend_strength, confidence,
        f" ({liq_detail})" if liq_detail else "",
    )
    return out


def _volatility_band(bars: List[Dict[str, Any]]) -> tuple[Optional[str], Optional[float]]:
    """LOW / MEDIUM / HIGH from realised per-candle return stdev."""
    if len(bars) < MIN_CANDLES_FOR_ATR:
        return None, None
    closes = [float(b["close"]) for b in bars]
    returns = [
        (closes[i] - closes[i - 1]) / closes[i - 1]
        for i in range(1, len(closes))
        if closes[i - 1]
    ]
    if not returns:
        return None, None
    mean = sum(returns) / len(returns)
    stdev = (sum((r - mean) ** 2 for r in returns) / len(returns)) ** 0.5
    if stdev >= VOL_HIGH_THRESHOLD:
        return "HIGH", stdev
    if stdev >= VOL_MEDIUM_THRESHOLD:
        return "MEDIUM", stdev
    return "LOW", stdev


def _liquidity_proxy(bars: List[Dict[str, Any]]) -> tuple[Optional[str], Optional[str]]:
    """Liquidity band from traded VOLUME — explicitly a proxy, not depth.

    The spec's example output includes `"liquidity": "HIGH"`. True liquidity is an
    order-book property (depth, spread) and there is no order-book feed, so this
    is derived from recent volume relative to its own baseline.

    Labelled as a proxy in the returned detail string so a consumer is not misled
    into treating it as measured depth. `LiquidityAnalysis` in the state schema
    remains `available=False` for the same reason — that field is reserved for
    real depth data and this does not satisfy it.
    """
    if len(bars) < 20:
        return None, None
    volumes = [float(b.get("volume", 0.0)) for b in bars]
    recent = volumes[-5:]
    baseline = volumes[-20:]
    if not any(baseline):
        return None, "no volume reported"

    avg_recent = sum(recent) / len(recent)
    avg_baseline = sum(baseline) / len(baseline)
    if avg_baseline <= 0:
        return None, "zero baseline volume"

    ratio = avg_recent / avg_baseline
    detail = f"volume proxy, recent/baseline={ratio:.2f} — NOT order-book depth"
    if ratio >= 1.3:
        return "HIGH", detail
    if ratio >= 0.7:
        return "MEDIUM", detail
    return "LOW", detail


def _trend_strength(
    bars: List[Dict[str, Any]], technical: Optional[TechnicalAnalysis]
) -> Optional[float]:
    """0.0-1.0 directional strength from EMA separation.

    Normalised by price so it is comparable across an instrument at $0.02 and one
    at $60,000 — an absolute EMA gap would make every high-priced asset look
    strongly trending.

    Unsigned on purpose: this is *strength*, and direction is already carried by
    `technical_analysis.trend`. Returning a signed value here would give two
    fields that could disagree about direction.
    """
    if len(bars) < MIN_CANDLES_FOR_STRUCTURE:
        return None
    closes = np.array([float(b["close"]) for b in bars])
    ema9 = calculate_ema(closes, 9)
    ema21 = calculate_ema(closes, 21)
    if not len(ema9) or not len(ema21) or ema21[-1] <= 0:
        return None
    price = float(closes[-1])
    if price <= 0:
        return None
    separation = abs(float(ema9[-1]) - float(ema21[-1])) / price
    # A 2% EMA separation is a strong trend on a 15m chart, so that maps to 1.0.
    return round(min(1.0, separation / 0.02), 3)


# ===========================================================================
# 5. Market State (assembly)
# ===========================================================================

def assemble_market_state(state: TradingState) -> Optional[Dict[str, Any]]:
    """Terminal node. Writes nothing new; records that the graph completed.

    Deliberately does not synthesise a summary field. Every value the spec's
    Section 7 output names is already in `market_regime`, and duplicating it into
    a second "market state" object would create two representations that can
    disagree — the exact problem `TradingState` exists to prevent.

    Its value is the completion marker in `nodes_visited`, which distinguishes "the
    graph ran to the end" from "the graph stopped after regime detection".
    """
    regime = state.get("market_regime")
    if regime is None or regime.regime is None:
        return {"unavailable": ["market_state (no regime was determined)"]}
    return None
# ===========================================================================
# Volatility analysis — a regime/risk layer, not another indicator
# ===========================================================================

def analyse_volatility_node(state: TradingState) -> Optional[Dict[str, Any]]:
    """Measure volatility and derive the risk policy it implies.

    DETERMINISTIC AND NEVER AN LLM CALL. Every number is arithmetic over the
    candles already on `market_data`. CLAUDE.md is explicit that maths with a
    real answer must not be delegated to a model; the model may INTERPRET this
    output alongside trend, funding and news, and must never produce it.

    WHY IT RUNS AFTER regime_detection AND BEFORE strategy scoring
    -------------------------------------------------------------
    It needs the same validated candles the regime used, and everything
    downstream needs its verdict:

        strategy scoring   a breakout profile is a different proposition in a
                           compressed market than in an expanding one
        Risk Gateway       size multiplier, leverage cap and stop distance
        Supervisor         `trading_allowed` can refuse the trade outright

    READS market_data ONLY, so it is replay-safe (Section 39.4). It performs no
    fetch of its own: a node that fetched would reason over a different series on
    a resumed checkpoint than it did on the original run.

    AN UNMEASURABLE VOLATILITY BLOCKS TRADING RATHER THAN DEFAULTING TO CALM.
    That is the one asymmetry worth stating plainly. Every other "unavailable" in
    this graph degrades a vote; this one refuses, because position size and stop
    distance are both derived from it and neither has a safe default.
    """
    from backend.algorithms.volatility import analyse_volatility

    snapshot = state.get("market_data")
    if snapshot is None:
        return {
            "volatility": VolatilityState(
                trading_allowed=False,
                risk_multiplier=0.0,
                unavailable=["no market data in state"],
                evidence=[
                    "trading blocked: without candles there is no volatility "
                    "measurement, and a stop cannot be placed against one that "
                    "was never taken"
                ],
            ),
            "unavailable": ["volatility analysis (no market data)"],
        }

    # 15m is the base timeframe every other node in this graph reasons over, so
    # the volatility regime describes the same bars the decision is made on.
    timeframe = "15m"
    candles = snapshot.candles.get(timeframe) or []

    reading = analyse_volatility(candles, symbol=state["symbol"], timeframe=timeframe)

    out: Dict[str, Any] = {
        "volatility": VolatilityState(
            regime=reading.regime,
            basis=reading.basis,
            score=reading.score,
            atr=reading.atr,
            atr_percent=reading.atr_percent,
            realized_volatility=reading.realized_volatility,
            bollinger_width=reading.bollinger_width,
            candle_range_percent=reading.candle_range_percent,
            percentile=reading.percentile,
            volatility_shock=reading.volatility_shock,
            expansion_ratio=reading.expansion_ratio,
            trading_allowed=reading.trading_allowed,
            risk_multiplier=reading.risk_multiplier,
            max_leverage=reading.max_leverage,
            stop_atr_multiple=reading.stop_atr_multiple,
            candles_used=reading.candles_used,
            unavailable=list(reading.unavailable),
            evidence=list(reading.evidence),
        )
    }

    # Surfaced on the run's own unavailable list too, so "why did nothing trade?"
    # names the volatility block rather than leaving the operator to infer it.
    if not reading.trading_allowed:
        out["unavailable"] = [
            f"volatility gate ({reading.regime or 'unknown'}): trading is blocked this cycle"
        ]
    elif reading.unavailable:
        out["unavailable"] = [f"volatility partial ({'; '.join(reading.unavailable)})"]

    logger.debug(
        "Volatility for %s: %s (basis=%s, ATR%%=%s, shock=%s, risk x%s)",
        state["symbol"], reading.regime, reading.basis,
        reading.atr_percent, reading.volatility_shock, reading.risk_multiplier,
    )

    # WRITE-ONLY TELEMETRY, and that is what keeps this node replay-safe.
    #
    # Nothing in the graph ever reads this buffer back, so a resumed checkpoint
    # recomputes the identical reading from the identical candles whether or not
    # a previous run also appended here. Same category as the logger call above.
    #
    # It is IN MEMORY and NOT a database table on purpose — this node runs on
    # every analysis cycle and every monitoring tick per open position, which is
    # thousands of rows a day for a handful of readings that ever attach to a
    # trade. The durable record is the frontend's 15-entry file; see
    # `backend/services/volatility_journal.py` for the full reasoning.
    #
    # Wrapped, because telemetry must never be able to fail a graph run.
    try:
        volatility_journal.record(
            run_id=state["run_id"],
            symbol=state["symbol"],
            timeframe=timeframe,
            ts=time.time(),
            reading=reading.as_dict(),
        )
    except Exception:  # pragma: no cover - defensive
        logger.debug("volatility journal append failed", exc_info=True)

    return out




# ===========================================================================
# Registration
# ===========================================================================

def register_market_nodes() -> None:
    """Register all five Phase 24 nodes. Idempotent-safe to call once at import
    of the graph module; a second call raises by design (see registry.py)."""

    register_node(
        NodeContract(
            name="data_validation",
            reads=("symbol", "started_at"),
            writes=("market_data",),
            purpose="Fetch every timeframe ONCE and reject unusable candles rather than repairing them",
            deterministic=True,
            phase=24,
        ),
        validate_market_data,
    )

    register_node(
        NodeContract(
            name="feature_generation",
            reads=("market_data",),
            writes=("technical_analysis",),
            purpose="EMA, ATR, RSI, support and resistance from the stored candles",
            deterministic=True,
            phase=24,
        ),
        generate_features,
    )

    register_node(
        NodeContract(
            name="market_analysis",
            reads=("market_data",),
            writes=("sentiment_analysis",),
            purpose="Fear & Greed, funding and open interest context",
            deterministic=True,
            phase=24,
        ),
        analyse_market,
    )

    register_node(
        NodeContract(
            name="regime_detection",
            reads=("market_data", "technical_analysis", "symbol"),
            writes=("market_regime",),
            purpose="Regime, volatility band, liquidity proxy, trend strength and data-coverage confidence",
            deterministic=True,
            phase=24,
        ),
        detect_regime,
    )

    register_node(
        NodeContract(
            name="volatility_analysis",
            reads=("market_data", "symbol"),
            writes=("volatility", "unavailable"),
            purpose=(
                "ATR%, realized volatility, Bollinger width and a PERCENTILE-ranked "
                "volatility regime, plus the size, leverage and stop policy it implies"
            ),
            # Deterministic on purpose. The maths has a real answer; a model
            # asked to produce it would add hallucination risk to position sizing.
            deterministic=True,
            phase=24,
        ),
        analyse_volatility_node,
    )

    register_node(
        NodeContract(
            name="market_state",
            reads=("market_regime",),
            writes=(),
            purpose="Terminal marker — records that the graph reached the end",
            deterministic=True,
            phase=24,
        ),
        assemble_market_state,
    )
