# Strategy: slow EMA trend-following with a drawdown guard

## The game

The bot starts with 1 BTC of paper money and answers one 15-minute candle
line per asset (ETH, SOL, RAY, each quoted in pBTC per whole unit) with
`hold`, `buy pct`, or `sell pct`. Every trade pays a 0.3% fee, must be at
least 20% of total holdings, and fills at the open of the asset's next
candle. The score is **final BTC x (1 - worst drawdown)**, so a strategy
that gains 10% but suffers a 10% drawdown scores the same as one that
simply holds BTC. Returns only count if they survive the drawdown
multiplier — and an entry with no filled trade at all takes no prize, even
if it would otherwise rank first.

## Rules of thumb that follow from the scoring

1. **Drawdown is as expensive as lost return.** A 1% deeper worst
   drawdown costs exactly 1% of score, whatever the final BTC. So the bot
   must cut losers quickly and never let a position bleed.
2. **Fees punish churn.** A round trip costs ~0.6% of the traded amount.
   A signal that flips every few candles bleeds the entry dry even when
   its direction is right half the time. Signals must be slow and
   confirmed.
3. **The final window is unknown.** The practice window (1–4 Dec 2026)
   trended up about 7–10% per asset against BTC, but the final window
   (11–14 Dec) is recorded later and could trend either way. The strategy
   must be symmetric: ride uptrends, sit out downtrends, and never assume
   the practice direction repeats.

## The strategy

**Trend filter (per asset).** The bot tracks a fast EMA (16 steps = 4h)
and a slow EMA (64 steps = 16h) of log closes. It buys only when the fast
EMA sits at least 0.15% above the slow EMA *and* the slow EMA itself is
rising over the last 16 steps — a bounce inside a downtrend is not enough
to enter. The slow filter is what keeps the bot out of falling markets:
in the practice window it enters after the uptrend is established; in a
mirrored downtrend test it stays mostly flat.

**Position sizing.** Each entry buys 33% of total holdings, so at most
about 99% of equity is ever invested (three assets x 33%). Sizing is a
percent of total holdings, not of cash, so a position is sized relative
to the whole portfolio including open positions. The bot keeps its own
ledger (BTC balance, positions, pending orders) mirroring the replay
accounting, so it never orders more than it can afford and never sends an
order the replay would reject for insufficient funds.

**Exits.** A position is sold in full (sell 100%) when any of these fire:
- the fast EMA falls 0.2% below the slow EMA for 3 consecutive closes
  (a confirmed trend turn, not one noisy candle);
- the close falls 4% below the position's peak close since entry
  (trailing stop);
- the portfolio drawdown guard fires (below).

**Portfolio drawdown guard.** The bot tracks total holdings against
their peak. If holdings fall 6% below peak, every position is sold and
no new entry is taken until the bot is flat again, at which point the
peak re-baselines. This caps the worst drawdown the score can suffer
from open positions; in the practice window it never fired, in a
downtrend test it limits the damage to the forced trade plus a few
whipsaws.

**Prize eligibility.** One small forced buy (20% of holdings in ETH at
step 5, the minimum trade size) guarantees at least one filled trade in
any market regime, so the entry is always prize-eligible. The position is
then managed by the same exit rules as any other.

**End of window.** No new buys after step 280 of 288, and no orders at
all on the last two steps, where an order could not fill (or would fill
only to be force-sold at the final close for another fee).

## Backtest (practice window, 1–4 Dec 2026, exact replay accounting)

| bot | final BTC | score | worst drawdown | trades |
| --- | --- | --- | --- | --- |
| hold (never trades) | 1.0000 | 1.0000 | 0.00% | 0 |
| kit momentum baseline | 0.7880 | 0.6209 | 21.20% | 440 |
| this bot | 1.0498 | 1.0231 | 2.54% | 11 |

The momentum baseline churns every candle and loses a fifth of the
account to fees and drawdown. This bot makes 11 trades, rides the
uptrend, and finishes with a score about 2.3% above holding BTC — while
in a mirrored downtrend test it stays near 1.0 BTC with its one forced
trade, instead of riding the market down.

## Implementation notes

- Python 3 stdlib only, no network, no randomness, no wall-clock use:
  the same candles always produce the same decisions (verified: two runs
  over the practice window give byte-identical answers).
- One pass over stdin, one JSON decision per line, ~0.06 s for all 864
  practice lines — far inside the 300 s wall budget.
- Integer pBTC math for all money (balances, spends, quantities); floats
  are used only for the log-price EMAs, which never touch money.
