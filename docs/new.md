# TradingOS — one month of live trading, analysed (10 Nov → 10 Dec 2026)

Written 2026-12-10. Read-only analysis. **No code, setting, database row or order was
changed.** Only this file was rewritten, and `TRADE_LOSS_ANALYSIS_2026-11-12.md` was
deleted. Its points that still apply are in section 8.

Leverage (10x) and allocation (100%) are treated as fixed, as you asked. Section 4.2
explains what they do to the account. It does not propose changing them.

**Sources**
- The live Supabase database, through a read-only connection: 52 trade rows (26 round
  trips), the paper book and the recent `decisions` rows.
- Real Binance USDT-M futures 15-minute candles for XRP, SOL, DOGE, ADA, LTC, LINK, SUI,
  ETH, BNB, AVAX and BTC, from 6 Jun to 10 Dec 2026. 1-minute candles were used to check
  four exits.
- The repo's own signal functions and entry gates (commit `ecb3521`), run on a scratch
  copy of the repo over the same 6 months.

---

## 0. Implemented on 2026-12-10 (after this analysis)

Leverage and allocation were **not** touched. Every change below has a setting that
undoes it.

| Issue | What was changed | Files | Setting (default) |
|---|---|---|---|
| 4.1 Longs in a falling market | A LONG is refused while the daily trend is down (price < EMA20 < EMA50 on the daily chart). Shorts are not affected. The daily trend is recorded on every entry as `daily_trend=` | `graphs/nodes/market.py` (fetches the daily chart), `algorithms/market_context.py`, `graphs/nodes/risk_gateway.py`, `services/abstention.py` | `REQUIRE_DAILY_TREND_FOR_LONGS` (on) |
| 4.3 Scalping | Scalping no longer opens trades when the setting is unset. Setting it to empty re-enables every strategy | `graphs/nodes/opportunity.py` | `DISABLED_ENTRY_STRATEGIES` (unset = Scalping) |
| 4.5 Take-profit filled short | On the demo account the take-profit rests as a reduce-only LIMIT at the target. When the target is touched, the limit gets 20 seconds to fill before a market close. A stop is never delayed. **Real money keeps its old trigger order** (see section 0.1) | `services/exit_orders.py` (new), `services/binance_testnet.py`, `services/venue.py`, `agents/position_monitor.py` | `TAKE_PROFIT_ORDER_TYPE` (limit, demo), `TAKE_PROFIT_ORDER_TYPE_REAL` (market), `TAKE_PROFIT_LIMIT_GRACE_S` (20) |
| 4.5 Exchange closed it unnoticed | Once a minute, a position that really exists on the demo exchange is checked. If the exchange is flat, it is closed at once at the exchange's own fill price, labelled by the order that filled, and the exchange's order id is written | `agents/position_monitor.py`, `agents/execution_agent.py`, `services/binance_testnet.py` | `VENUE_CHECK_INTERVAL_S` (60) |
| 4.4 No way past 2R | New mode: no 2R exit and no resting take-profit. Break-even at +1R, then the stop follows 1.2R behind the best price. After +1R the strategy time limit is replaced by a 7-day limit. The wrong `TRAILING_STOP_R` comment was corrected | `agents/position_monitor.py` | `LET_WINNERS_RUN` (**off**; test on demo first), `WINNER_TRAIL_R` (1.2), `WINNER_MAX_HOLD_MIN` (10080) |
| 5.1 Refusal history too short | Keeps 15,000 refusals (about 10 days) instead of 2,000. The switched-off event path writes its constant refusal once per coin per day instead of per hour | `services/retention.py`, `agents/supervisor_agent.py` | `DECISIONS_MIN_KEEP` (15000) |
| 5.4 ADA never trades | ADA was removed from the session panel's coin list | `components/operator/AutonomousSessionPanel.tsx` | — |
| 5.5 Session not reviewable | Each session's start, target, floor, status and end reason is written to a new `session_history` table | `db/schema.sql`, `services/trading_session.py` | — |

**Tests:** `tests/test_review_2026_12_10.py` (37 tests after the 11 Dec review). Five existing tests were updated:

- the deny-list default;
- the daily fetch count (two tests);
- the trigger-order take-profit tests, which now set `TAKE_PROFIT_ORDER_TYPE=market`
  explicitly.

### 0.1 Full local test and review, 2026-12-11

**What was run**

| Check | Result |
|---|---|
| Backend tests (`pytest`) | **2,712 passed**, 2 skipped |
| Frontend type check (`tsc`) | Clean |
| Frontend tests (`vitest`) | 522 of 522 passed |
| Production build (`npm run build`) | Succeeded |
| Full-system exercise (real bus and agents, live candles, no database) | **18 of 18** scenarios passed |
| Real backend on a local Postgres, with a $5 / 10x / 100% paper session on 9 coins for about 12 minutes | Started cleanly; schema applied (including `session_history`); 18 decisions across the rotation, each with its reason; no errors or tracebacks; the session's start and stop recorded in `session_history` |
| The real Risk Gateway on live data for 9 coins, long and short | See below |

The local run used no `.env`: no model keys, no exchange keys, live trading off and the
demo mirror off. Nothing reached an exchange or the live database.

**Bugs found by this testing, and fixed**

| # | Bug | Fix |
|---|---|---|
| 1 | **The daily rule could switch itself off.** Without the demo mirror, candles come through the old futures testnet, which has only about 10 days of daily history, so the daily trend read "unknown" and no long was ever refused. (The live server uses the demo exchange, which has the full 120 days.) | If the source returns fewer than 60 daily candles, the daily chart is read from Binance's public futures endpoint. Checked: all 10 coins now read 119 completed days |
| 2 | **A real-money freeze risk in the new take-profit.** The real-money close cannot handle "the exchange already closed it". A limit take-profit that routinely fills first would leave the agent retrying a close forever, the same freeze that once stopped a session for four days | The limit take-profit is used on the demo account only. Real money keeps its trigger order unless `TAKE_PROFIT_ORDER_TYPE_REAL=limit` |
| 3 | **One wrong "exchange is flat" read could close a real demo position**, because acting on it sends a reduce-only close first | It now acts only when two reads 3 seconds apart agree, and never in the first minute after an entry |
| 4 | **A touched target remembered its time forever**, so a later touch skipped the 20-second wait | The time resets when price leaves the target |
| 5 | **Two older tests wrote fake trades into `backend/data/ai_memory.json`**, the live learning ledger behind the daily-loss check and the win rate. Your local copy already holds that fake −$2.50 SOL trade, dated 4 Nov. If the tests were ever run on the server, its copy has it too | The tests now use a private copy. Verified by checking the file's hash after every test. Your existing file was **not** edited; see the note below |

**The real gate on live data (11 Dec, all gates on, as live)**

| Coin | A long would be... | A short would be... |
|---|---|---|
| LTC | **refused by the new daily rule.** The 1h/4h gate and the EMA gate both let it through: the exact case that lost the 8 longs | refused by the 1h/4h gate |
| XRP, SOL, LINK, BNB, ETH | refused by the 1h/4h gate | XRP and SOL refused as chasing; BNB refused for low liquidity; **LINK and ETH approved** |
| DOGE, SUI, AVAX | refused by the fee gate (stop too tight for the fee) | same |

Every one of the 10 coins is in a daily downtrend today, so the rule refuses longs on all of
them. It does not touch shorts.

**What the current code would have done over six months (replay)**

The same entries as section 4, with the repo's real functions and every live gate:

| Average per trade, net of fees | 26 Jun–10 Aug | 10 Aug–25 Sep | 25 Sep–10 Nov | 10 Nov–10 Dec |
|---|---|---|---|---|
| Before these changes | −0.192R | +0.050R | −0.108R | −0.031R |
| **Now** (Scalping off, no longs in a daily downtrend) | −0.182R | +0.060R | −0.092R | **+0.115R** |
| Now + `LET_WINNERS_RUN` | −0.214R | +0.091R | −0.058R | +0.230R |

| One position at a time, $5 start, 10x × 100% | Before | Now |
|---|---|---|
| 10 Nov – 10 Dec | $0.13 (peak $16.88) | **$14.02** (peak $18.70) |
| 10 Oct – 10 Nov | $0.94 | $1.58 |
| 10 Sep – 10 Oct | $1.01 | $0.53 |
| 10 Aug – 10 Sep | $4.93 | $4.91 |

**How to read this honestly.**

- The changes improve the average trade in all four periods, which is what was asked of
  them.
- They do **not** make every period profitable. Two of the four are still negative,
  because the strategies have no reliable edge in every market (section 4.3).
- Other filters were tested and rejected because they were not better in every period:
  only trading with the daily trend, refusing a "mixed" daily trend, shorts only, and
  switching off Arbitrage.
- These replays do not include the live specialist panel, which picks far fewer trades
  than the rules alone.
- The dollar paths swing by 74–99% in every month and every setting. That is the 10x ×
  100% sizing, which was left unchanged (section 4.2).

**Still not verified**

- A limit take-profit actually resting on the Binance demo exchange. Placing one means a
  small order on the demo account the live server also trades. It is worth doing once,
  with your go-ahead.
- The real-money close path still cannot settle a close the exchange made by itself. That
  is a gap from before these changes. It matters only for live trading, and real money is
  not switched to the limit order for this reason.

### 0.2 Is the learning connected to the trading? (checked 2026-12-11)

**Short answer: every learning agent runs and records correctly, but none of them
changes which trade is taken next.** Part of that is deliberate (a safety rule), and part
is that there are not yet enough trades. That is why the same kind of loss repeated all
month.

| Learning part | Live state (read from the database) | Does it change the next trade? |
|---|---|---|
| Reflection (a lesson per close) | 20 of the 22 closes since 20 Nov got a lesson from the model; the other 2 got the fallback line. The lessons are specific and sensible | **No.** The lessons are loaded into memory, and only the reflection step reads them. This is safety rule 5: a model's lesson must never change trading on its own |
| Hypotheses (lessons turned into claims to test) | Written to `.data/hypotheses.json` on the server, waiting for you | **No.** They wait for a human, and approving one does not change any rule |
| Strategy win rates (`strategy_performance`) | Breakout 10 closed trades, MeanReversion 8, Scalping 7, VolatilityBreakout 1 | **No, not yet.** A strategy needs 20 closed trades before its win rate counts, and even then it is 20% of the score |
| Backtest priors (used until then) | From the September and October backtests, before fees; none at all for MeanReversion or Scalping | Only as a small tie-breaker, and it had nothing to say about the month's two losing strategies |
| Win-rate / Kelly / daily-loss figures (`ai_memory`) | Recorded | Kelly is read only by the switched-off event path. The daily-loss stop and the re-entry cooldown are switched off by your `RUN_UNTIL_TARGET=true`. The probability estimate needs 20 resolved trades, so it is empty |

**Would acting on the lessons have helped?** The lesson repeated most often, on more than
10 trades, was "entered late, about 2.4–3.0 ATR into a move that was already extended". I
tested it over six months:

| Refuse entries 2.5 ATR or more into the move | 26 Jun–10 Aug | 10 Aug–25 Sep | 25 Sep–10 Nov | 10 Nov–10 Dec |
|---|---|---|---|---|
| Trades kept | −0.149R | +0.069R | −0.093R | +0.099R |
| Trades refused | −0.282R | +0.028R | −0.085R | **+0.168R** |

It helps in two periods and hurts in two. In the last month the "late" entries were the
best ones. If the lessons had steered trading automatically, this one would have cut the
month's profit. That is why the safety rule exists: a lesson is a plausible story drawn
from a few trades, and it has to be measured on a long history before it becomes a rule.

**What the lessons missed.** No lesson named the real cause, longs taken against a falling
daily trend, because the model was never shown the daily trend. Since 10 Dec every entry
records `daily_trend=`, so future lessons can see it.

**So why do losses still happen?** The agents work. The losses come from the entries: no
strategy has an edge that holds in every market (section 4.3), and the learning loop is
not designed to find one by itself. The way learning improves trading here is:

1. A lesson repeats.
2. It is measured on months of data.
3. A rule is added if it holds in every period.

That is exactly how the daily-trend rule was found and added. 10x × 100% sizing then
turns small per-trade differences into large swings in the balance (section 4.2).

### 0.3 The profit lock, and a bug in `RUN_UNTIL_TARGET` (2026-12-11)

**Your problem:** a trade reaches good profit, for example entry 70, target 72, price at
71.40. It never hits the target, comes back, and closes at 0.00 or a loss. In the live
ledger this happened on **10 of 26 trades, costing −$5.80**.

**The fix: a profit lock you control on the Settings page** (Settings → Exit rules).

- **Profit lock:** off / on. It ships **off**; you switch it on.
- **Starts at:** how far toward the target before it acts. 35% means 70.70 in your example.
- **Keeps:** how much of the best profit is protected. 80% means that at 71.40 the stop moves
  to 71.10.
- Under the inputs, a live example line shows what your numbers do before you save.
- A change applies from the next price tick. No restart is needed.

**What it would have done**

| Test | Without the lock | With the lock (35% / 80%) |
|---|---|---|
| The 10 trades that went from profit to a loss | −$5.80 | **+$2.31**; 7 of the 10 close in profit |
| All 26 live trades, real-market 1-minute prices | +$1.06, 10 winners | **+$5.29, 17 winners** |
| Six months, account change per trade at 10x | −1.75% (kind) / −2.01% (strict) | **−1.03% / −1.34%** |
| Six months, win rate | 31–32% | 58% |

- **The cost:** in strong trends fewer trades reach the full target. In the last month's
  strict replay the average trade fell from +0.085R to +0.024R.
- **Choosing "keeps":** keeping 50–60% was worse than no lock in the strict replay, so 80% is
  the suggested value.
- **What it doesn't fix:** this cuts losses. It does not make the entries profitable by
  itself.

**Bug found while testing: `RUN_UNTIL_TARGET=true` did not do what it says.** It is meant to
stop the "risk-consistency" check from refusing a session. The code logged "not enforced" and
then refused the session anyway, a few lines later. With your own settings (VaR 0.12,
drawdown limit 30%) the local session could not start. Fixed, with a test that actually
starts a session.

**Local run on live prices** (your agent, paper only):

- About 1.5 hours over nine coins: 153 analyses and no trade.
- The specialists disagreed and netted a confidence of 0.02–0.16, below the 0.18 needed.
- That is the agent correctly staying out of a sideways market. It is still running, now
  with the lock on, and the results of its trades will be added here.

**To apply on the server:**

1. Deploy.
2. Restart the backend, so `db/schema.sql` creates `session_history`.
3. Start a **new** session. A running session keeps its coin list.

`LET_WINNERS_RUN` stays off until you turn it on.

---

## 1. Short answer

**What happened.** The account started this run at **$5.00** and reached **$10.38** on
21 Nov after 6 trades. Twenty more trades took it to **$4.58**, the cash balance now.
Nothing is open.

**Why it went up.** From 14 to 21 Nov every coin fell 13–26% in one direction. The agent
was short on all 6 trades, mostly Breakout, and won 4 at or near the full 2R target. Each
win added 20–40% to the account.

**Why it came back down.** There are six causes. The first two explain almost all of it.

1. **It bought into a falling market (main cause).** After the peak it took 8 long trades.
   **All 8 lost**: −7.5R, −$6.49. Over the month every coin fell 27–36%. The 1h/4h trend
   gate read "Bullish" during each 2–3 day bounce, so it allowed these longs. Nothing in
   the system looks at the daily trend. On the daily chart every one of the 26 entries was
   in a downtrend. In 6 months of replay, longs taken against a falling daily trend lost
   in every period tested (section 4.1). **The 18 shorts made +7.1R.** Shorts only would
   have ended near **$12.9**, not $4.58.
2. **Each trade risks 8–29% of the account (average 15%).** That follows from 10x and 100%
   allocation. A 2R win adds 20–50%; a stop removes 10–29%. In R units the month was about
   break-even (−0.44R over 26 trades). But the wins came while the account was $5–7 and the
   losses while it was $8–10. The first loss after the peak alone took **−$2.40 (−23%)**.
   At this size, with a 2:1 payoff, the account only grows if more than about 42% of
   trades win. The six-month simulations show the same rise-then-fall in every month
   tested (section 4.2).
3. **The strategy mix got worse after the peak.** Before the peak, 5 of 6 trades were
   Breakout. After it, 14 of 20 were MeanReversion or Scalping, together −6.4R. Scalping
   loses in both the 5-month and the 1-month replay (section 4.3).
4. **Winning trades gave their profit back.** 13 of 26 trades were at +1R or better at
   some point. Only 4 were booked near +2R. Five ended at zero or below after being +1.1R
   to +1.9R in profit. The exits have a fixed 2R ceiling, a break-even scratch and time
   limits. **No current setting lets a winner run past 2R** (section 4.4).
5. **The demo exchange booked worse prices than the real market.** Take-profits filled
   0.2–1.1R short of the target. One trade missed its break-even move by 0.02R and took a
   full stop (−$1.20). Two positions were closed at the exchange without the agent
   noticing, which blocked the only position slot for hours. Replaying the same 26 entries
   with the same rules on real candles gives +1.05R, against −0.44R booked (section 4.5).
6. **It missed most of the big moves.** There were 121 moves of 6% or more across the 11
   coins. The agent was in a position 28% of the time and on the right side of 13 of those
   moves. Each trade can only take about 2–3% of price (2R), even when the move was 20–30%
   (section 4.6).

**What to do** (section 7): switch off Scalping (a setting), refuse longs when the daily
trend is down (a small measured code change), fix the take-profit and venue-close handling,
and test an exit that lets winners run on the demo account first. None of these changes
leverage or allocation.

**What cannot be promised.** None of this makes every trade profitable, and the account
will keep swinging by tens of percent at 10x and 100%. Section 9 gives the honest
expectations.

---

## 2. The account, trade by trade

"Risk" is what a full stop would have cost, as a share of the account at entry. "Best" is
the highest open profit the trade reached, in R, as the agent recorded it (on demo prices).
"Booked" is the result after fees. "Real-market replay" is the same entry with the same
stop and target, break-even move and time limit, replayed on real Binance candles.

| # | Opened (UTC) | Coin | Side | Strategy | Risk | Best | Closed by | Booked | P&L $ | Balance | Real-market replay |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 1 | 11-14 13:28 | LINK | SHORT | Breakout | 14% | +2.01R | take-profit | +1.43R | +0.98 | 5.98 | +1.93R |
| 2 | 11-15 04:32 | ETH | SHORT | MeanReversion | 21% | +1.11R | breakeven-stop | +0.03R | +0.03 | 6.01 | −0.05R |
| 3 | 11-15 14:53 | SOL | SHORT | Breakout | 19% | +0.72R | max-holding-time | −0.43R | −0.49 | 5.52 | −1.04R |
| 4 | 11-18 10:12 | LINK | SHORT | Breakout | 10% | +1.95R | take-profit | +0.84R | +0.46 | 5.98 | +1.90R |
| 5 | 11-20 09:35 | SOL | SHORT | Breakout | 15% | +1.70R | take-profit | +1.60R | +1.45 | 7.43 | +1.94R |
| 6 | 11-20 20:47 | AVAX | SHORT | Breakout | 23% | +2.02R | take-profit | +1.73R | +2.95 | **10.38** | +1.96R |
| 7 | 11-21 07:48 | SOL | SHORT | MeanReversion | 21% | +0.70R | stop-loss | −1.09R | **−2.40** | 7.97 | −1.05R |
| 8 | 11-22 04:14 | AVAX | SHORT | Scalping | 14% | +0.54R | max-holding-time | +0.21R | +0.23 | 8.20 | +0.22R |
| 9 | 11-23 19:18 | XRP | LONG | MeanReversion | 20% | +0.09R | max-holding-time | −0.94R | −1.53 | 6.67 | −1.04R |
| 10 | 11-24 15:15 | ETH | SHORT | Breakout | 13% | +1.99R | take-profit | +1.92R | +1.65 | 8.32 | +1.92R |
| 11 | 11-25 11:50 | LTC | SHORT | Breakout | 12% | +1.39R | breakeven-stop | −0.08R | −0.08 | 8.24 | −0.08R |
| 12 | 11-26 00:32 | SOL | LONG | VolatilityBreakout | 12% | +0.54R | max-holding-time | −0.50R | −0.49 | 7.75 | −0.14R |
| 13 | 11-27 12:43 | LTC | LONG | Scalping | 11% | +0.02R | stop-loss | −1.08R | −0.89 | 6.86 | −1.09R |
| 14 | 11-27 14:35 | XRP | LONG | MeanReversion | 8% | +0.14R | stop-loss | −1.17R | −0.61 | 6.26 | −1.13R |
| 15 | 11-28 13:51 | LINK | SHORT | Scalping | 10% | +0.06R | max-holding-time | −0.74R | −0.47 | 5.79 | −0.54R |
| 16 | 11-29 20:39 | SOL | LONG | Scalping | 11% | +0.01R | stop-loss | −1.12R | −0.70 | 5.09 | −1.09R |
| 17 | 11-29 22:00 | SOL | LONG | MeanReversion | 12% | +1.77R | max-holding-time | −0.72R | −0.44 | 4.65 | −1.08R |
| 18 | 11-30 10:09 | LTC | SHORT | Breakout | 10% | +1.72R | breakeven-stop | −0.10R | −0.05 | 4.60 | −0.10R |
| 19 | 11-30 17:42 | ETH | SHORT | Scalping | 11% | +1.08R | max-holding-time | +0.99R | +0.49 | 5.09 | +0.91R |
| 20 | 11-30 20:36 | XRP | SHORT | Scalping | 10% | +0.00R | stop-loss | −1.05R | −0.52 | 4.57 | −1.10R |
| 21 | 12-01 21:20 | LINK | SHORT | Breakout | 15% | +1.33R | max-holding-time | +0.57R | +0.39 | 4.96 | +0.69R |
| 22 | 12-02 22:46 | AVAX | SHORT | Scalping | 11% | +1.09R | max-holding-time | +0.38R | +0.21 | 5.17 | +0.32R |
| 23 | 12-03 16:06 | SOL | SHORT | MeanReversion | 29% | +0.89R | thesis-invalidated | +0.87R | +1.29 | 6.46 | −0.03R |
| 24 | 12-03 22:47 | XRP | SHORT | MeanReversion | 23% | +1.92R | take-profit (see 4.5) | −0.03R | −0.05 | 6.41 | −0.04R |
| 25 | 12-07 02:18 | AVAX | LONG | Breakout | 19% | +0.98R | stop-loss | −1.00R | −1.20 | 5.21 | −0.05R |
| 26 | 12-10 02:17 | ETH | LONG | MeanReversion | 12% | +0.67R | stop-loss | −0.96R | −0.63 | **4.58** | −1.08R |

**Totals**

| Group | Trades | Wins | Booked R | Booked $ |
|---|---|---|---|---|
| All | 26 | 10 | −0.44R | −0.42 |
| Trades 1–6 (to the peak) | 6 | 4 | +5.20R | +5.38 |
| Trades 7–26 (after the peak) | 20 | 6 | −5.64R | −5.80 |
| Shorts | 18 | 10 | **+7.06R** | +6.07 |
| Longs | 8 | **0** | **−7.50R** | −6.49 |
| Breakout | 10 | 6 | +6.49R | +6.06 |
| MeanReversion | 8 | 1 | −4.02R | −3.39 |
| Scalping | 7 | 3 | −2.41R | −1.65 |
| VolatilityBreakout | 1 | 0 | −0.50R | −0.49 |

**The same trades with some removed.** These use the booked R and each trade's actual risk
share, compounded from $5.00:

| Kept | Final balance | Peak |
|---|---|---|
| All 26 (what happened) | $4.58 | $10.38 |
| Shorts only | **$12.93** | $13.03 |
| Breakout only | $11.13 | $13.70 |
| Without Scalping and MeanReversion | $10.47 | $12.89 |

"Breakout only" looks good for this month, but it is **not** a fix. Breakout lost money
over the five months before this one (section 4.3). "Shorts only" works here because the
month was a downtrend. Section 4.1 turns that into a rule that also holds in the other
months.

---

## 3. The month on the chart

### 3.1 Every coin fell about a third

| Coin | 10 Nov | 10 Dec | Change | Biggest fall | Biggest rally |
|---|---|---|---|---|---|
| BTC | 75,327 | 48,212 | **−36.0%** | −45.9% | +25.3% |
| BNB | 691.9 | 447.4 | −35.3% | −42.5% | +17.7% |
| AVAX | 8.650 | 5.716 | −33.9% | −43.0% | +20.3% |
| ETH | 2,134 | 1,472 | −31.0% | −41.8% | +24.1% |
| DOGE | 0.0700 | 0.0484 | −30.9% | −40.9% | +22.9% |
| LTC | 51.39 | 35.49 | −30.9% | −40.1% | +22.0% |
| LINK | 10.658 | 7.363 | −30.9% | −35.8% | +21.9% |
| SOL | 86.69 | 59.96 | −30.8% | −40.4% | +22.2% |
| SUI | 0.845 | 0.594 | −29.7% | −42.0% | +24.8% |
| XRP | 1.0984 | 0.8012 | −27.1% | −41.9% | +29.7% |
| ADA | 0.1774 | 0.1298 | −26.8% | −39.1% | +21.3% |

### 3.2 The phases of the month, and what the agent did in each

All coins moved together, so one timeline describes the month.

| Dates (UTC) | Market | What the agent did | Balance |
|---|---|---|---|
| 10 → 21 Nov | **Falling.** BTC −26%; alts −13% to −26%, with one +7–11% bounce on 15–18 Nov | 6 shorts, 5 of them Breakout. 4 at or near the target, 1 break-even, 1 time-limit loss | $5.00 → **$10.38** |
| 21 → 23 Nov | **Short squeeze.** Every coin +13% to +20% in 2.5 days | Shorted SOL (MeanReversion, RSI 70) as the squeeze started. Stopped out: **−$2.40** | → $7.97 |
| 23 Nov → 2 Dec | **Choppy.** Swings of 7–14% every 2–3 days, still falling overall | 14 trades. **6 longs, all lost.** 6 Scalping trades | → $5.17 (low $4.57) |
| 3 Dec | One-day bounce, +6% to +10% | SOL short closed early on a panel exit at +$1.29 | → $6.46 |
| 3 → 5 Dec | **Crash.** −19% to −28% in about 40 hours | XRP short reached +1.96R on the real market. It was booked at break-even (section 4.5). Then **no trade for 68 hours** (4 Dec 06:00 → 7 Dec 02:18), right through the rest of the crash | $6.41 |
| 5 → 9 Dec | **Rally.** +13% to +23% | One late AVAX long (Breakout, 2.87 ATR into the move): full stop, −$1.20. On 9 Dec an ETH long was refused for chasing ("8.07 ATR"). 67% of refusals were "panel NEUTRAL" | → $5.21 |
| 10 Dec | Falling again | ETH long (MeanReversion, RSI 22) in a daily downtrend: stop, −$0.63 | → **$4.58** |

### 3.3 The big moves, counted

A move here means a swing of 6% or more on 1-hour closes.

- 121 such moves across the 11 coins in 30 days. Most coins had 8–12 each.
- The agent was in a position on the right side of **13** of them, usually for a few hours
  of a move that lasted 2–5 days.
- It held a position **172 of 623 hours (28%)**. It holds one position at a time, so while
  it held one coin it could not act on the other nine.
- When it was in a move, the 2R target took about 2–3% of price. The moves were 10–30%.

The full move-by-move list, with what the agent held during each one, is in
`month_out.txt` (section 10).

---

## 4. The causes, with evidence and solutions

### 4.1 Longs against the daily downtrend (the main cause)

**What happened.** All 8 longs lost: trades 9, 12, 13, 14, 16, 17, 25 and 26. Together
they lost −7.50R and −$6.49, which is more than the whole drop from the peak ($10.38 →
$4.58 is −$5.80).

**Why the gates let them through.** Each long was taken during a bounce of a few days. On
every one of the 8:

- the entry snapshot says `1h/4h trend=Bullish`, so the higher-timeframe gate
  (`REQUIRE_HTF_ALIGNMENT`) agreed with the long;
- the EMA gate (`REQUIRE_EMA_TREND_ALIGNMENT`) said `mixed` on 7 and `aligned` on 1, so it
  did not refuse any;
- on the **daily** chart the price was below its 20-day average, and the 20-day average was
  below the 50-day average. For example, ETH on 10 Dec was at 1,479 against 1,606 and
  1,857, and AVAX on 7 Dec at 5.73 against 6.50 and 7.43.

The 1h and 4h charts flip on a 2–3 day bounce. The daily chart does not, and the system
never looks at it. All 26 entries this month were taken in a daily downtrend. The 18
shorts went with it (+7.06R); the 8 longs went against it (−7.50R).

**Evidence from six months.** I replayed every strategy's real signal function with all the
live entry gates: chasing, relative strength, fee, the 1h/4h gate and the EMA gate. That is
10 coins, 26 Jun – 10 Dec, 16,636 trades. The trades do not overlap within a coin and
strategy, and the result is net of fees. Each trade was labelled with its daily trend:
price vs EMA20 vs EMA50 of completed daily closes, so nothing looks ahead.

| Period | Longs in a daily downtrend (would be refused) | All other trades |
|---|---|---|
| 26 Jun – 10 Aug | 56 trades, **−0.730R** each | 833 trades, −0.236R |
| 10 Aug – 25 Sep | 24 trades, **−0.136R** each | 4,311 trades, +0.059R |
| 25 Sep – 10 Nov | 324 trades, **−0.337R** each | 4,352 trades, −0.098R |
| 10 Nov – 10 Dec | 1,037 trades, **−0.361R** each | 2,985 trades, **+0.070R** |

In all four periods the refused longs were the worst group. In three of the four they lost
a third of R or more per trade.

**The same rule for shorts is not supported.** I checked refusing shorts when the daily
trend is up. In two of three periods the refused shorts did *better* than the shorts that
were kept (−0.068R vs −0.171R, and −0.009R vs −0.217R). So the evidence supports the rule
for longs only. A symmetric rule is not supported.

**Solution — a daily trend rule for longs.** This is a code change, made the way this
project already adds gates.

1. Add `"1d"` to `TIMEFRAMES` in `backend/graphs/nodes/market.py`. That is the single point
   where candles are fetched, so the rule stays replay-safe. About 60 daily candles are
   needed.
2. Add a pure function in `backend/algorithms/market_context.py`: `daily_trend(candles)`
   returns `down` when price < EMA20(daily) < EMA50(daily), `up` for the mirror, `mixed`
   otherwise, and `unknown` when there is too little data.
3. In `risk_gateway.gate`, after the EXIT branch (exits are never blocked), refuse a LONG
   when `daily_trend == "down"`. Read a switch at call time, for example
   `REQUIRE_DAILY_TREND_FOR_LONGS` with default **on**. `unknown` passes, as the 1h/4h gate
   already does.
4. Add `daily_trend=` to the entry-context snapshot after the existing fields, so the
   frontend's parsers keep working and the learning loop can judge the rule later.
5. Add tests in the style of `tests/test_trade_logic_2026_11_13.py`: the refusal, the
   pass-through on `unknown`, the switch, and exits never being blocked.
6. Commit the measurement under `backtests/2026-12-10/`.

**Expected effect.** This month it refuses all 8 losing longs and nothing else, which
means fewer trades. In a rising market it changes nothing, because the daily trend would
not be down.

---

### 4.2 Each trade is very large compared with the account

You asked to keep 10x and 100% allocation, and nothing here changes them. They are the
reason the balance goes up and comes down so sharply, and that should be understood.

**The arithmetic.** At 100% allocation and 10x, every position is 10 times the account.
A full stop therefore costs 10 × the stop distance. The stop is 2.5 × the 15-minute ATR,
which was 0.8% to 2.9% from entry this month. So:

- each trade risked **7.6% to 28.6%** of the account, 14.8% on average;
- the trade with the widest stop risked the most. The highest was the SOL short on 3 Dec,
  with 29% at risk.

**Why the same R lost money.** Added up without compounding, the 26 trades come to about
**+20%** of the account. Compounded, they come to **−8.4%**. The sequence decides it:

- the wins came early, when $1 was 15–20% of the account;
- the losses came later, when the account was larger and each 1R loss was worth twice the
  dollars;
- trade 7 risked 21% of $10.38 and lost $2.40. Trade 1 risked 14% of $5.00 and won $0.98.

**How often trades must win before the account grows.** At about 15% risk per trade and a
2:1 payoff, after fees:

| Win rate | Change per trade, compounded | Largest risk per trade that still grows the account |
|---|---|---|
| 33% | −3.5% | none |
| 38% | −1.5% | 6.4% |
| 40% | −0.5% | 10% |
| 45% | +1.7% | 17.5% |

This month the win rate was 10 of 26 (38%). Even 38% winners, which in R terms is a real
edge, shrinks the account at 15% per trade. Five wins in a row multiply it by about 3.5.
Four losses in a row halve it. Both are normal at a 38% win rate.

**The same pattern in every month.** I took the gated trades from the six-month replay and
ran them one at a time from $5, at 100% and 10x. Every month rises and then falls:

| Month | Rules as live today: peak → end | With the daily rule for longs: peak → end |
|---|---|---|
| 10 Aug – 10 Sep | $25.61 → $4.93 | $19.96 → $3.84 |
| 10 Sep – 10 Oct | $11.18 → $1.01 | $11.18 → $1.01 |
| 10 Oct – 10 Nov | $6.25 → $0.94 | $6.25 → $1.61 |
| 10 Nov – 10 Dec | $16.88 → $0.11 | $17.68 → $5.49 |

These simulations do not include the live specialist panel, which cannot be replayed
offline, so they take about 4–5 times more trades than the agent did. The point is the
shape, not the dollars. In every month, with every filter, the deepest fall from the peak
was 79–99%. That is what this position size does to any strategy without a large,
reliable edge.

**Solution (your decision; not proposed).** Nothing in sections 4.1 or 4.3–4.6 removes
this swing. It makes losses less frequent; it does not make each loss smaller. The only
thing that makes each loss smaller is a smaller position, which is a change to allocation
or leverage. You have said to keep them, so that is where this stays. Expect the balance
to keep moving by 20–50% within days, in both directions. A target such as "$10" will be
touched and then lost again many times unless the session stops when it is reached. The
target only ends a session; it has no effect on which trades are taken.

---

### 4.3 The strategy mix after the peak, and Scalping

**What happened.** Before the peak, Breakout made 5 of 6 trades. After it, the mix was
MeanReversion 7, Scalping 7, Breakout 5 and VolatilityBreakout 1. Results this month:
Breakout +6.49R, MeanReversion −4.02R, Scalping −2.41R.

**What the six-month replay says per strategy** (live exit, daily rule for longs applied):

| Strategy | 26 Jun – 10 Nov | 10 Nov – 10 Dec | Reading |
|---|---|---|---|
| **Scalping** | −0.068R (927) | −0.128R (415) | **Loses in both windows** |
| **Arbitrage** | −0.085R (564) | −0.043R (297) | Loses in both windows (not traded live) |
| Breakout | −0.137R (161) | +0.338R (76) | Won this month and lost before. Not stable |
| MeanReversion | −0.070R (639) | +0.010R (228) | About zero once losing longs are removed |
| Trend | −0.016R (1,099) | +0.220R (371) | Zero before, positive in this trending month |
| Swing | +0.018R (995) | +0.164R (353) | Same pattern |
| Momentum | −0.058R (892) | +0.123R (348) | Same pattern |
| Grid | −0.001R (1,166) | +0.131R (367) | Same pattern |
| Range | −0.035R (1,185) | +0.044R (419) | About zero |
| VWAP | −0.010R (129) | −0.095R (97) | About zero |
| VolatilityBreakout | +0.154R (26) | +0.497R (14) | Too few trades to judge |

Without the daily rule, Scalping is −0.089R (z −4.9) before this month and −0.134R
(z −4.2) this month.

**Why Scalping in particular.** Its profile says positions last "seconds to minutes" (30
minutes). The minimum holding floor stretches that to 2 hours, but the target is still
2R. Four of the 7 live Scalping trades were closed by the 2-hour limit before they could
reach the target. The result is a full-size stop with a capped upside, which is what the
numbers show.

**Solution (a setting, no code).** In the server `.env`, set
`DISABLED_ENTRY_STRATEGIES=Scalping` and restart the session. The switch already exists
(commit `ecb3521`) and is read at call time. Do **not** switch to "Breakout only": this
month it would have helped, and over the five months before it would have lost.

---

### 4.4 Winners give back their profit, and no setting lets a winner run

**What happened.** 13 of the 26 trades were at +1R or better at some point:

| What happened after +1R | Trades | Booked |
|---|---|---|
| Closed at or near +2R | 1, 5, 6, 10 | +1.43R to +1.92R |
| Closed with part of the profit (time limit, or a take-profit fill short of target) | 4, 19, 21, 22 | +0.38R to +0.99R |
| Fell back to break-even or below | 2, 11, 18, 24, 17 | −0.72R to +0.03R, after reaching +1.11R to +1.92R |

The XRP short on 3 Dec (trade 24) shows the problem. On the real market it reached +1.96R,
came back to the entry price at 01:08 (the break-even stop), and was then 1.85R in profit
again by 05:58. It was booked at −0.03R. The crash went on for another 20–30 hours.

**Why.** There are three exit rules, and each is reasonable on its own:

- **A fixed 2R target.** A trade can never make more than about +2R, even in a 25% move.
- **Break-even at +1R** (`GRAPH_BREAKEVEN_AT_R=1.0`). This is measured as slightly
  helpful (+0.017R per trade over 4,214 trades) and should stay. Combined with the 2R
  ceiling, though, a trade's choices are 0 or +2R.
- **Time limits per strategy:** Scalping 2h, MeanReversion 8h, Breakout 24h. Three of the
  trades above were cut by them.

**The existing trailing stop does not remove the ceiling.** `TRAILING_STOP_R` (off by
default) moves the stop behind the best price after +1R. Its comment in
`backend/agents/position_monitor.py` says "the target is no longer a ceiling". The code
says otherwise: `_check_price` still closes at `take_profit`, the 2R target, whenever
price reaches it, trail or not. So no setting today lets a trade continue past 2R. The
comment is wrong and should be corrected.

**Evidence for an exit that lets winners run.** On the six-month replay I scored every
entry under several exits. Every exit was applied to the *same* entries, so the comparison
is like for like:

- `live`: the 2R target, break-even at +1R and the strategy time limit (today's rules).
- `trail`: no fixed target. Break-even at +1R; after that the stop follows 3 × ATR(15m)
  behind the best price (about 1.2R). Capped at 7 days.
- `3R`: a 3R target instead of 2R.
- `half`: half closed at 2R, and the rest trailed as in `trail`.

Change per trade compared with `live`, on trades that pass the daily rule:

| Period | `trail` | `3R` | `half` |
|---|---|---|---|
| 26 Jun – 10 Aug | +0.003R | −0.001R | −0.034R |
| 10 Aug – 25 Sep | **+0.099R** | +0.052R | +0.043R |
| 25 Sep – 10 Nov | +0.024R | +0.008R | +0.023R |
| 10 Nov – 10 Dec | **+0.149R** | +0.030R | +0.143R |

- `trail` was never worse than `live` and was clearly better in the two trending periods.
- With the daily rule plus `trail`, the average trade was +0.019R before this month and
  +0.219R this month. This is the only combination tested that was not negative in either
  window.
- The earlier window's +0.019R cannot be told apart from zero. The z-scores overstate the
  certainty, because the 10 coins move together, so there are fewer independent trades
  than the count suggests.
- On the 26 live trades, `trail` would have kept something on four of the five
  give-backs: trade 2 +0.51R, 11 +0.15R, 18 +0.59R and 24 +0.16R. It would also have
  turned trade 1 into +4.89R.

**A caution from section 4.2.** In the one-position, 10x, 100% dollar simulation, `trail`
did not reliably finish higher. It ended lower in 3 of 4 months: trades last longer, so
there are fewer of them, and a few large swings dominate. Per trade it is better; for the
account, sizing still decides the outcome.

**Solution (code, then a demo test).** Add a "let winners run" exit mode. Make it a
setting read at call time, default **off**.

1. When it is on, a new position gets no 2R target, either in the monitor or as a resting
   take-profit at the exchange. The resting stop-loss stays, as invariant 3 requires.
2. Keep break-even at +1R, as today.
3. From +1R, ratchet the stop to the best price minus 3 × ATR(15m at entry). Use the
   existing `tighten_stop`, which already moves the exchange's resting stop and can never
   widen a stop.
4. Once the trade is past +1R, skip the strategy time limit. Keep a 7-day ceiling.
5. Fix the `TRAILING_STOP_R` comment, or make that trail optionally drop the target, so a
   comment and the code no longer disagree.
6. Run it on the demo account for at least 30 closed trades. Compare per-trade R with the
   previous 30 before turning it on for real money.

---

### 4.5 The demo exchange books worse prices than the real market

The paper account mirrors every trade on the Binance demo exchange. Its order book is thin
and partly synthetic, and its prices drift from the real market. That cost real R this
month. The 26 entries, replayed with exactly the live rules on real candles, come to
**+1.05R**. The booked total is **−0.44R**. The gap is 1.49R:

| Trade | What the demo did | Real market (1-minute candles) | Cost |
|---|---|---|---|
| 1 LINK | Target 9.2457; booked at 9.311 | Target reached | −0.50R |
| 4 LINK | Target 9.0056; booked at 9.104 | Reached 9.004 (+2.18R) | **−1.06R** |
| 5 SOL | Target 69.79; booked at 70.16 | Target reached | −0.34R |
| 6 AVAX | Target 6.154; booked at 6.189 | Target reached | −0.23R |
| 25 AVAX long | Best +0.98R on the demo, so the break-even move never fired; full stop at −1.00R (−$1.20) | Reached +1.02R at 08:36, so break-even would have closed it near 0 | −0.95R |
| 24 XRP short | See the next list | | Slot blocked about 5h |
| 17 SOL long | See the next list | | Slot blocked |

**Two positions closed at the exchange without the agent noticing.**

- **Trade 24 (XRP short).** On the real market the price returned to the entry at 01:08.
  The break-even stop resting at the exchange fired around then, at 0.8700. The agent did
  not notice. It kept the position "open" until 05:58, when its own price check hit the
  target. It then found the exchange already flat and booked the exchange's earlier fill
  under the label **take-profit**.
- **Trade 17 (SOL long).** It was booked as **max-holding-time** at 70.15, which is
  *below* its own break-even stop at 70.69. A position whose price was under its stop
  would have been labelled stop-loss. So the exchange's stop had fired earlier and the row
  carries the monitor's later reason.

In both cases the single position slot was held by a position that no longer existed, and
the label is wrong. That misleads the learning loop and the reflection model.

**A pattern in the order ids.** 17 of 26 closes have `exchange_order_id` NULL. They are
exactly the closes done by a resting order at the exchange: every take-profit, stop-loss
and break-even close. The 9 closes the agent started itself (time limit, panel exit) all
have an id.

**Solutions.**

1. **Make the take-profit a limit order.** Place it as a reduce-only LIMIT at the target
   (`services/binance_testnet.py` for the demo, `Venue.place_take_profit` for real
   trading). It cannot fill worse than the target and pays the maker fee instead of the
   taker fee. The stop stays a market order, because a stop must always fill. If the
   "let winners run" mode is on, no take-profit is placed at all.
2. **Notice an exchange-side close within a minute.** While a resting stop or take-profit
   exists, check once a minute whether the position is still open at the exchange. Two
   ways to do it: `paper_testnet.venue_flat`, which already exists, or reading the order
   status of the resting algo orders. When the exchange is flat:
   - close the local record at once;
   - use the label of the order that actually filled (stop-loss, breakeven-stop or
     take-profit);
   - write that order's id and fill price to the closing row.

   This frees the slot hours earlier and makes every label honest.
3. **Judge strategies on real-market prices, and execution on demo prices.** The replay
   column in section 2 is the better measure of whether an entry was good. The booked
   column also includes the demo's execution.

---

### 4.6 It misses most of the big moves

**What happened.** Section 3.3 counted 121 moves of 6% or more and 13 caught. The largest
misses:

- **3 → 5 Dec crash, −19% to −28%.** The agent's XRP short was scratched at break-even
  (section 4.5). It then made **no trade for 68 hours**. The refusal records for those days
  have already been deleted by retention (section 5, item 1), so I cannot show why. On
  earlier fast falls the refusals were "chasing an extended move" and "panel NEUTRAL",
  which is probably what happened here.
- **5 → 9 Dec rally, +13% to +23%.** One late AVAX long, a full stop on demo. After that,
  refusals: chasing ("8.07 ATR in the LONG direction" on ETH, 9 Dec) and panel NEUTRAL
  (67% of all refusals on 8–10 Dec).
- **21 → 23 Nov squeeze, +13% to +20%.** The agent was short SOL at the start and was
  stopped out.

**Why.**

- **One position at a time.** While it holds one coin it ignores the other nine. This is
  right at 100% allocation, because a second position would have no margin.
- **The 2R target** takes about 2–3% of price out of a 10–30% move (section 4.4).
- **The chasing gates refuse entry once a move is under way.** The extension gate refuses
  past 3 ATR, and the relative-strength gate refuses past 1%. Both were measured on long
  samples and remove losing entries, so **they should stay.** They do mean the agent
  cannot join a move late.

**Solution.** The measured way to profit more from big moves is to *stay in* the moves the
agent does catch: the trailing exit in section 4.4. Joining moves late is not supported by
the measurements. Removing the chasing gates was measured as worse. A "pullback into the
trend" entry was tried on 13 Nov and was inconclusive on 7–11 trades. It needs a proper
long-window measurement before it is built.

---

## 5. Smaller issues found this time

| # | Finding | Evidence | Solution |
|---|---|---|---|
| 1 | **Refusal history covers only about 40 hours.** Retention keeps 2,000 `decisions` rows by count. That reaches back only to 8 Dec 19:54. 447 of those 2,032 rows (22%) are refusals from the event path, which is switched off. They say "entries are originated by the 24-node analysis graph", and 40 of them are about BTC, which is not tradeable. The missed crash (3–5 Dec) cannot be investigated | `decisions` table, read today | Stop writing event-path refusals while `GRAPH_EXECUTION_ENABLED=true`, or leave them out of the count. Keep graph refusals for at least 14 days; an hourly summary per coin and reason is enough |
| 2 | The `TRAILING_STOP_R` comment says the target stops being a ceiling; the code still closes at the 2R target | `position_monitor.py` around line 160 and line 2338 | Section 4.4, step 5 |
| 3 | Scalping's 30-minute profile is stretched to 2 hours, with a 2R target that rarely fits in 2 hours | 4 of 7 live Scalping trades closed by the time limit | Section 4.3 (switch it off) |
| 4 | ADA is still in the rotation and has never traded. Its one-tick spread (about 6.5 bps) cuts confidence by about 68% | 194 ADA decisions in 40 hours, 0 trades ever | Replace ADA in the session's coin list with a coin whose spread is under 2 bps. No code needed |
| 5 | The session's target and starting amount are kept only in `.data/trading_sessions.json` on the server, not in the database, so a past target cannot be checked from here | No session table in Supabase; `missions` is empty | Store each session's start time, start equity, target and end reason in a small table, so a review can see when a target was reached (done, section 0) |
| 6 | If the target was $10, the session should have stopped at $10.38. It kept trading, so the target was higher or a new session was started | Ledger | A target ends a session; it does not change trading. If "stop when I reach X" is what you want, set the target to X and do not restart the session |

---

## 6. What not to do (each one measured)

- **Do not lower `MIN_CONFIDENCE_TO_TRADE` (0.18).** Setups just under it lost −0.71R per
  trade (17 Nov analysis).
- **Do not build a "trade the panel's direction" entry.** It won one week and lost the
  next: 22 trades, 5% winners, −0.90R.
- **Do not remove the chasing gates** (extension and relative strength). Both remove
  losing entries over long samples.
- **Do not set `PROFIT_TARGET_PCT`** or the partial take-profit at 10x. A 2% target at 10x
  needs a 93% win rate to break even.
- **Do not go "Breakout only".** It lost over the five months before this one.
- **Do not add the daily rule for shorts** until it is measured positive. In two of three
  periods it removed the better shorts.
- **Do not raise `MAX_CONCURRENT_POSITIONS`** at 100% allocation. A second position would
  have no margin.
- **Do not trust one month.** This month was one strong downtrend, and every coin moved
  together.

---

## 7. The plan, in order

| Step | Change | Type | Expected effect | Evidence |
|---|---|---|---|---|
| 1 | `DISABLED_ENTRY_STRATEGIES=Scalping` in the server `.env`, then restart the session | Setting | Removes a strategy that lost in both windows. About 1 in 4 trades fewer | Section 4.3 |
| 2 | Replace ADA in the session's coin list | Setting | One more coin in the rotation that can actually trade | Section 5, item 4 |
| 3 | Daily trend rule: no long when price < EMA20 < EMA50 on the daily chart | Small code change, with tests | Removes the group that lost in all 4 periods; this month, all 8 losing longs | Section 4.1 |
| 4 | Take-profit as a reduce-only limit order; notice exchange-side closes within a minute; correct label and order id on every close | Code change, with tests | Winners keep their full target; the slot frees hours earlier; honest labels for learning | Section 4.5 |
| 5 | "Let winners run" exit mode, default off; test on demo for 30+ trades | Code change, then a measurement | +0.02R to +0.15R per trade in the replay, mostly in trending periods | Section 4.4 |
| 6 | Keep refusal history for 14+ days; stop counting event-path rows | Small code change | The next missed move can be explained | Section 5, item 1 |
| 7 | Store session start, target and end reason | Small code change | Targets and resets can be reviewed | Section 5, items 5–6 |
| — | Position size (10x × 100%) | **Your decision; not proposed** | The only lever that makes each loss smaller | Section 4.2 |

Steps 1 and 2 are settings and can be done today. Step 3 has the strongest evidence of any
change measured in this project so far: four periods, the same direction every time. Step
5 is the answer to "why doesn't it make big profit in big moves", and it must be tested on
the demo account before it is trusted.

---

## 8. Points carried over from the 12 Nov and 17 Nov analyses

`TRADE_LOSS_ANALYSIS_2026-11-12.md` was deleted at your request. These are its points, and
the 17 Nov points, that still apply:

1. **No strategy has a stable edge after fees.** Results flip between windows; section
   4.3 shows this again. Only Scalping and Arbitrage are consistently negative.
2. **The entry signals are simple rules.** Grid trades 0.1% around a 20-bar median, and
   Range sells the top 20% of 20 bars. This is why "which trades are entered" matters more
   than the exit.
3. **The stop is 2.5 × ATR(15m), about 1% from entry, while positions are held for hours.**
   Fees cost 0.03R to 0.13R per trade, 0.07R on average this month. The 1-hour stop was
   tested on 13 Nov and did not help, so leave it.
4. **The break-even move at +1R stays.** It was measured slightly positive over 4,214
   trades. On this month's 26 trades, removing it was worse: −0.80R against +1.05R.
5. **The trend gate's 1h/4h classifier is weak.** The 13 Nov measurement found the EMA
   gate alone kept 35% more trades with a smaller loss per trade (−0.038R vs −0.103R).
   `REQUIRE_HTF_ALIGNMENT=false` remains an option for you to try on demo. This month the
   1h/4h gate approved all 8 losing longs as "Bullish". The daily rule (section 4.1) covers
   the gap that hurt.
6. **The learning loop needs 20 closed trades per strategy** before win rates affect
   selection. After this month: Breakout 10, MeanReversion 8, Scalping 7. It still affects
   nothing. Reflection lessons do not steer entries, by design.
7. **Closes done by the exchange have no order id** (section 4.5). Last month's open
   question is now answered.
8. **Results on the demo exchange are not real-market results.** Judge entries on
   real-market candles and execution on the demo.
9. **Do not move to real money until at least 30 closed demo trades with the new rules
   show a net profit.**

Since 12 Nov these were fixed and are working: honest stop labels (`breakeven-stop`),
the stop-path note on each close, the EMA trend gate, `GRAPH_BREAKEVEN_AT_R`, the
`DISABLED_ENTRY_STRATEGIES` switch, the reflection retry, and the test harness no longer
depending on the local `.env`.

---

## 9. What to expect, honestly

- **With steps 1–3 applied to this month's actual trades**, the 8 losing longs and the
  Scalping trades go. The remaining 13 trades, at their actual risk shares, would have
  finished at **$13.12** instead of $4.58. That is a replay of one month, not a forecast.
- **Over six months**, the daily rule turned the average trade from clearly negative to
  about −0.035R before this month and +0.070R this month. Adding the trailing exit gave
  +0.019R and +0.219R. These are small edges, and the first is not proven.
- **At 10x and 100% the balance will keep rising and falling by tens of percent.** A small
  edge per trade does not stop that (section 4.2). Losing streaks of 4–6 trades are normal
  and halve the account.
- **No system makes every trade profitable.** At a 2:1 payoff, 38–45% winners is a good
  result, and that means more losing trades than winning ones.

---

## 10. How this was verified

| Check | Result |
|---|---|
| Live database, read-only (`set_session(readonly=True)`) | 52 trade rows (26 round trips), paper cash $4.5818, no open position, 2,032 `decisions` rows (8 Dec 19:54 → 10 Dec 12:02) |
| Balance rebuilt from the trades | $5.00 + the sum of P&L = $4.58, which matches the book |
| Every entry's stop and target | Stop placed 2.5 ATR from entry; target 2R; size about 10 × equity. All 26 match |
| Market data | Binance USDT-M futures 15m candles, 6 Jun → 10 Dec, 11 coins. 1m candles for trades 4, 17, 24 and 25 |
| Trade replay | The 26 entries under the live rules and five other exit rules on real candles (`month.py`) |
| Six-month replay | 16,636 trades; the repo's real signal functions and all live entry gates (extension, relative strength, fee, 1h/4h, EMA); no overlap per coin and strategy; net of taker fees (`bt.py`, `analyze.py`, `port.py`) |
| Code read | `position_monitor.py` (trail, target, time limit), `execution_agent.py` (exchange-flat settlement), `market.py` (timeframes), `retention.py`, `strategy_profiles.py` |

**Limits.**

- The live specialist panel needs an order book, a tape and news, so it cannot be replayed.
  The six-month replay therefore covers the rules, not the panel, and takes about 4–5
  times more trades than the live agent.
- The 10 coins move together, so the z-scores overstate certainty. Where a result is called
  reliable here, it is because it repeated in every period, not because of one z-score.
- The replay ignores funding. Funding was 0.02R per trade or less this month.
- The demo exchange's own prices and order history were not read. Sections 4.5 and 4.6 rest
  on the database rows and real-market candles.
- The server's `.env`, logs and the session's target cannot be read from this machine.

**The scripts and outputs** are in the session scratchpad, which is temporary. Copy them
into `scripts/` and `backtests/2026-12-10/` if you want to keep them:

- `/private/tmp/claude-501/-Users-maruthu-Documents-Personal-trading-agent/1f0b8eab-c6a2-4303-b3ed-d9797e92cc39/scratchpad/month.py`
  and `month_out.txt`: the market, the move list and the 26-trade replay
- `/private/tmp/claude-501/-Users-maruthu-Documents-Personal-trading-agent/1f0b8eab-c6a2-4303-b3ed-d9797e92cc39/scratchpad/bt.py`:
  the six-month replay
- `/private/tmp/claude-501/-Users-maruthu-Documents-Personal-trading-agent/1f0b8eab-c6a2-4303-b3ed-d9797e92cc39/scratchpad/analyze_out.txt`
  and `port_out.txt`: the result tables
