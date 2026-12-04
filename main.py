#!/usr/bin/env python3
"""BTC Ledger trend bot (btc-ledger/v1).

Reads one 15-minute candle line per asset (ETH, SOL, RAY, prices quoted in
pBTC per whole unit) on stdin and answers each line with exactly one JSON
decision: hold, buy pct, or sell pct.

Strategy (see STRATEGY.md for the full note):
  * Per asset, a fast/slow EMA crossover on log closes decides the trend.
    Buy when the fast EMA rises clearly above the slow EMA; sell the whole
    position when it falls back below, or when the price drops 4% under
    the position's peak close (trailing stop).
  * A portfolio drawdown guard sells everything if total holdings fall 4%
    below their peak, and resets its peak once flat so it can re-enter.
  * No new buys in the last steps, where an order could not fill.
  * The bot keeps its own ledger (BTC balance, positions, pending orders)
    mirroring the replay accounting, so every order it sends is sized from
    holdings it can actually afford.

Stdlib only, deterministic (no randomness, no time, no network).
"""

import json
import math
import sys

PBTC = 10 ** 12
BPS = 10_000
FEE_BPS = 30
ASSETS = ("ETH", "SOL", "RAY")

FAST_SPAN = 16
SLOW_SPAN = 64
BUY_PCT = 33           # percent of total holdings per entry
ENTER_EDGE = 0.0015    # log-price edge fast must hold over slow to enter
STOP_DROP = 0.04
EXIT_EDGE = -0.002     # log-price edge fast must fall under slow to exit
EXIT_CONFIRM = 3
GUARD_DROP = 0.06
WARMUP = SLOW_SPAN     # steps before the slow EMA is trusted
LAST_BUY_STEP = 280    # no new buys after this step (288 steps in a window)
FORCED_BUY_STEP = 5    # one small early buy, whatever the trend: an entry
                       # needs at least one filled trade to be prize-eligible
FORCED_BUY_ASSET = "ETH"
FORCED_BUY_PCT = 20    # the minimum trade size
SLOW_SLOPE_LOOKBACK = 16  # slow EMA must be higher than this many steps ago
MIN_PCT = 20


def after_fee(amount):
    return (amount * (BPS - FEE_BPS)) // BPS


class AssetState:
    def __init__(self):
        self.ema_fast = None
        self.ema_slow = None
        self.qty = 0            # position, in 10^-12 units
        self.latest = 0         # latest close, pBTC per unit
        self.peak_close = 0     # highest close since entry
        self.pending = None     # (side, amount, step): buy spend pBTC /
                                # sell qty, and the step the order was decided
        self.exit_count = 0     # consecutive closes with trend under EXIT_EDGE
        self.slow_hist = []     # slow EMA after each close, for slope filter

    def trend(self):
        if self.ema_fast is None or self.ema_slow is None:
            return None
        return self.ema_fast - self.ema_slow


class Bot:
    def __init__(self):
        self.btc = PBTC
        self.assets = {a: AssetState() for a in ASSETS}
        self.t0 = None
        self.equity_peak = PBTC
        self.guard = False
        self.alpha_fast = 2.0 / (FAST_SPAN + 1)
        self.alpha_slow = 2.0 / (SLOW_SPAN + 1)

    def equity(self):
        total = self.btc
        for a in ASSETS:
            st = self.assets[a]
            if st.qty > 0:
                total += (st.qty * st.latest) // PBTC
        return total

    def pending_buy_spend(self):
        return sum(st.pending[1] for st in self.assets.values()
                   if st.pending is not None and st.pending[0] == "buy")

    def any_position(self):
        return any(st.qty > 0 for st in self.assets.values())

    def step_of(self, t):
        if self.t0 is None:
            self.t0 = t
        return (t - self.t0) // 900_000

    def apply_fill(self, asset, open_price, step):
        st = self.assets[asset]
        if st.pending is None:
            return
        side, amount, decided_step = st.pending
        st.pending = None
        # An order fills only at its asset's next candle. If the asset had
        # no candle at the next step, the replay rejects the order outright;
        # a later line must not fill it.
        if step != decided_step + 1:
            return
        if side == "buy":
            qty = (after_fee(amount) * PBTC) // open_price
            if qty > 0:
                self.btc -= amount
                st.qty += qty
                st.peak_close = st.latest
                st.exit_count = 0
        else:
            gross = (amount * open_price) // PBTC
            self.btc += after_fee(gross)
            st.qty -= amount
            if st.qty <= 0:
                st.qty = 0
                st.peak_close = 0

    def decide(self, asset, t, open_price, close_price):
        step = self.step_of(t)
        st = self.assets[asset]

        # Fills for orders decided on the previous step happen before this
        # step's first line; applying them here (per asset, at its open) is
        # equivalent because fills never interact across assets.
        self.apply_fill(asset, open_price, step)

        st.latest = close_price
        log_close = math.log(close_price)
        if st.ema_fast is None:
            st.ema_fast = log_close
            st.ema_slow = log_close
        else:
            st.ema_fast += self.alpha_fast * (log_close - st.ema_fast)
            st.ema_slow += self.alpha_slow * (log_close - st.ema_slow)
        st.slow_hist.append(st.ema_slow)
        if st.qty > 0 and close_price > st.peak_close:
            st.peak_close = close_price

        # Portfolio drawdown guard, tracked on total holdings.
        equity = self.equity()
        if equity > self.equity_peak:
            self.equity_peak = equity
        if equity < self.equity_peak * (1.0 - GUARD_DROP):
            self.guard = True
        if self.guard and not self.any_position() and self.pending_buy_spend() == 0:
            # Flat again: re-baseline the peak so the guard can re-arm.
            self.guard = False
            self.equity_peak = equity

        if step >= 286:
            return {"action": "hold"}

        trend = st.trend()
        if st.qty > 0 or (st.pending is not None and st.pending[0] == "sell"):
            # Holding (or about to be flat): exit on a confirmed trend turn,
            # trailing stop, or the portfolio guard.
            if self.guard:
                return self.sell_all(asset, step)
            if trend is not None and trend < EXIT_EDGE:
                st.exit_count += 1
            else:
                st.exit_count = 0
            if st.exit_count >= EXIT_CONFIRM:
                return self.sell_all(asset, step)
            if st.peak_close > 0 and close_price < st.peak_close * (1.0 - STOP_DROP):
                return self.sell_all(asset, step)
            return {"action": "hold"}

        # Flat: enter only on a clear uptrend, warmed up, guard clear.
        # One exception: a single small forced buy early on, so the entry
        # always holds at least one filled trade and stays prize-eligible
        # even in a window that trends down from the start.
        if (step == FORCED_BUY_STEP and asset == FORCED_BUY_ASSET
                and not self.guard and st.pending is None):
            st.pending = ("buy", (equity * FORCED_BUY_PCT) // 100, step)
            return {"action": "buy", "pct": FORCED_BUY_PCT}
        if self.guard or step < WARMUP or step > LAST_BUY_STEP:
            return {"action": "hold"}
        if trend is None or trend <= ENTER_EDGE:
            return {"action": "hold"}
        # Long-term filter: the slow EMA itself must be rising over the
        # lookback, so a bounce inside a downtrend does not trigger an entry.
        if len(st.slow_hist) > SLOW_SLOPE_LOOKBACK:
            if st.ema_slow <= st.slow_hist[-1 - SLOW_SLOPE_LOOKBACK]:
                return {"action": "hold"}
        avail = self.btc - self.pending_buy_spend()
        max_pct = (avail * 100) // equity if equity > 0 else 0
        pct = min(BUY_PCT, max_pct)
        if pct < MIN_PCT:
            return {"action": "hold"}
        st.pending = ("buy", (equity * pct) // 100, step)
        return {"action": "buy", "pct": pct}

    def sell_all(self, asset, step):
        st = self.assets[asset]
        if st.qty <= 0 and not (st.pending is not None and st.pending[0] == "buy"):
            return {"action": "hold"}
        if st.pending is not None and st.pending[0] == "buy":
            # A buy is still waiting to fill; do not stack a sell on it.
            return {"action": "hold"}
        # Selling 100% of holdings always closes the whole position: the
        # replay caps the quantity at what the position holds.
        st.pending = ("sell", st.qty, step)
        return {"action": "sell", "pct": 100}


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            candle = json.loads(line)
            asset = candle["asset"]
            t = int(candle["t"])
            open_price = int(candle["open"])
            close_price = int(candle["close"])
        except (KeyError, TypeError, ValueError):
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        if asset not in ASSETS or open_price <= 0 or close_price <= 0:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        decision = bot.decide(asset, t, open_price, close_price)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
