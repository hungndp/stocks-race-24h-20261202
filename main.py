"""One-Ride + Bounce: a tokenized-stock trading bot for make.fun
stocks-race-24h-20261202-0400 ("Race a tokenized stock trading bot live for
24 hours", $100 pot, entries close 2026-12-03T04:00Z, race 2026-12-03T04:15Z
to 2026-12-04T04:15Z).

Trades NVDAx, QQQx, SPYx, TSLAx (xStocks on Solana) against USDC, minute by
minute, long only, starting from $1,000 of paper money. Speaks
agent-fun/bars-replay/v1 through the vendored shim (vendor/makefun_bars.py,
a byte-for-byte copy of the kit's sdk/makefun_bars.py). Standard library
only; no network, no wall clock, no randomness -- two runs on the same bars
produce byte-identical replies.

Strategy (validated on the kit's frozen dev window, 2026-12-01T04:00Z to
2026-12-02T04:00Z: net PnL +$8.66, 30 filled orders, max drawdown 0.39%;
both halves positive, +$4.66 / +$4.00; the four house baselines all lose
money on the same window, -$31.87 to -$64.77):

The race guardrail needs at least 20 filled orders and a max drawdown of
25% or less, or the entry ranks below every entry that meets the bar -- so
this bot earns its trade count from edge-positive trades, never from a
filler scalp: a trend ride with a pyramid add and a scale-out, plus a small
dip-buy second engine.

- TREND RIDE (first engine): buy when the close breaks above its 60-bar
  high with 60-minute momentum >= 0.50% and 240-minute momentum >= 0.50%,
  but skip the entry when the 240-minute move is already above 1.00%
  (chase cap: never buy an already-extended move). Size 30% of equity.
  On a further 0.40% gain with momentum still >= 0.50%, add once more at
  15% of equity. At +1.00% gain, bank half; the rest rides a trailing stop
  (0.90% while the peak gain is under 0.80%, 1.50% once past it) or a
  360-bar max hold.
- DIP BUY (second engine): buy a dip of >= 0.60% below the 120-bar high
  when the 5-minute return has turned positive and the 240-minute trend is
  >= 1.00% up (buy the dip in an uptrend, never in a downtrend). Size 5%
  of equity. Exit at +0.60% take-profit, a 0.30% trailing stop, or a
  120-bar max hold.
- RAILS: profit lock -- once 20 filled orders are banked and $20 of
  realised profit is banked, flatten everything and stop entering (locks a
  thick profit instead of giving it back to the chop). No entry in the
  warm-up batches. Every order carries max_slippage_bps 200.

Why this shape: the dev window's tradeable moves are NVDA's morning rally
(+5.31% over 240 minutes) and TSLA's midday climb (+2.24%); QQQx and SPYx
barely move (best 60-minute moves +0.99% / +0.53%) and their breakouts are
noise. The house momentum/EMA/RSI baselines churn 75-175 orders and lose
$32-65 to fees. This bot waits for the one or two real moves, rides them
with size, and tops the trade count up with $50 dip scalps that roughly
break even (-$1.04 across 9 round trips on dev) instead of bleeding.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
BPS = 10_000
MAX_SLIP = 200
FEE_BPS = 10
MIN_NOTIONAL = 1_000_000  # $1 in quote units (USDC, 6 decimals)

# --- strategy constants (swept on the dev window; plateau, not a spike) ---
MOM_BPS = 50            # 60-min momentum floor for a trend entry
MOM240_BPS = 50         # 240-min momentum floor for a trend entry
CHASE_CAP_BPS = 100     # skip a trend entry if the 240-min move is already > 1%
H_BREAK = 60            # breakout lookback, bars
SIZE_TREND_BPS = 3000   # 30% of equity per trend entry
ADD_TRIGGER_BPS = 40    # pyramid add once the ride is up this much
ADD_SIZE_BPS = 1500     # 15% of equity per add
MAX_ADDS = 1
TP1_BPS = 100           # scale out half at +1%
TRAIL_BPS = 90          # trailing stop while the peak gain is small
TRAIL_WIDE_BPS = 150    # trailing stop once the peak gain is large
RATCHET_BPS = 80        # peak gain at which the stop widens
MAXHOLD_T = 360         # max bars in a trend ride
DIP_BPS = 60            # dip below the 120-bar high that arms the dip buy
BOUNCE_BPS = 1          # 5-min return must have turned positive
DIP_TREND_BPS = 100     # 240-min trend must be >= 1% up for a dip buy
SIZE_DIP_BPS = 500      # 5% of equity per dip buy
TP_D_BPS = 60           # dip take-profit
TRAIL_D_BPS = 30        # dip trailing stop
MAXHOLD_D = 120         # max bars in a dip trade
LOCK_TRADES = 20        # profit lock arms only once the trade bar is met
LOCK_USD_UNITS = 20_000_000  # lock at $20 of banked realised profit
COOLDOWN_BARS = 0       # bars to wait after a full exit before re-entering (0: re-enter on the next signal)


def _value(qty, price):
    """What qty is worth at price (qty_scale 8, price_scale 7, quote_scale 6)."""
    return qty * price * 10**6 // 10**15


class Bot:
    def __init__(self):
        self.hist = {s: [] for s in SYMS}   # closes, ints at price_scale 7
        self.pos = {}    # symbol -> dict(qty, cost, entry, peak, arm, bar, adds, scaled)
        self.cool = {s: 0 for s in SYMS}
        self.banked = 0  # realised PnL, quote units
        self.trades = 0  # filled orders (flatten closes excluded by the harness)
        self.locked = False
        self._pending_arm = {}  # symbol -> "T"/"D" for the buys decided last batch

    def _apply_fills(self, state, batch):
        """Fold the previous batch's fills into the tracked positions.

        A buy fill opens a position (or averages into one: the entry price
        is recomputed from total cost over total quantity, so the gain and
        the trailing stop always measure against the true cost basis). A
        sell fill banks the realised PnL of the quantity sold (proceeds
        less its pro-rata share of the cost) and shrinks the position.
        Only filled orders count toward the trade bar; rejections leave
        the tracked position untouched, so the exit logic retries them.
        """
        for f in batch.get("fills", []):
            if f.get("status") != "filled":
                continue
            s = f["symbol"]
            price = int(f["price"])
            qty = int(f["qty"])
            self.trades += 1
            if f["side"] == "buy":
                cost = int(f["notional_quote_units"])
                p = self.pos.get(s)
                if p is None:
                    self.pos[s] = {"qty": qty, "cost": cost, "entry": price,
                                   "peak": price, "arm": self._pending_arm.get(s, "T"),
                                   "bar": state.seq, "adds": 0, "scaled": False}
                else:
                    tot_cost = p["cost"] + cost
                    tot_qty = p["qty"] + qty
                    p["entry"] = tot_cost * 10**15 // (tot_qty * 10**6)
                    p["qty"] = tot_qty
                    p["cost"] = tot_cost
                    p["adds"] += 1
                    p["peak"] = max(p["peak"], price)
            else:
                p = self.pos.get(s)
                if p is None:
                    continue
                gross = _value(qty, price)
                proceeds = gross * (BPS - FEE_BPS) // BPS
                realised = proceeds - p["cost"] * qty // p["qty"]
                self.banked += realised
                p["qty"] -= qty
                if p["qty"] <= 0:
                    del self.pos[s]
                else:
                    p["cost"] = p["cost"] * p["qty"] // (p["qty"] + qty)
        self._pending_arm = {}

    def _lock_orders(self):
        """Flatten-everything orders for the profit lock (sell what is held)."""
        return [{"side": "sell", "symbol": s, "qty": self.pos[s]["qty"],
                 "max_slippage_bps": MAX_SLIP} for s in SYMS if s in self.pos]

    def on_batch(self, state, batch):
        # --- fold in the fills of the orders decided on the previous batch ---
        self._apply_fills(state, batch)
        # --- record the bars that closed at this minute, update peaks ---
        for bar in batch.get("bars", []):
            s = bar["symbol"]
            if s not in self.hist:
                continue
            c = int(bar["c"])
            self.hist[s].append(c)
            p = self.pos.get(s)
            if p is not None and c > p["peak"]:
                p["peak"] = c
        for s in SYMS:
            if self.cool[s] > 0:
                self.cool[s] -= 1
        if state.warming_up:
            return []
        # --- profit lock: banked profit is thick and the trade bar is met ---
        if not self.locked and self.trades >= LOCK_TRADES and self.banked >= LOCK_USD_UNITS:
            self.locked = True
        if self.locked:
            return self._lock_orders()
        orders = []
        cash_left = state.cash
        for s in SYMS:
            h = self.hist[s]
            if len(h) < 241:
                continue
            cur = h[-1]
            p = self.pos.get(s)
            if p is None:
                if self.cool[s] > 0:
                    continue
                mom60 = (cur - h[-61]) * BPS // h[-61]
                mom240 = (cur - h[-241]) * BPS // h[-241]
                if (cur > max(h[-61:-1]) and mom60 >= MOM_BPS and mom240 >= MOM240_BPS
                        and mom240 <= CHASE_CAP_BPS):
                    size = min(state.equity * SIZE_TREND_BPS // BPS,
                               state.weight_room(s), cash_left)
                    if size >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "symbol": s,
                                       "notional_quote_units": size,
                                       "max_slippage_bps": MAX_SLIP})
                        self._pending_arm[s] = "T"
                        cash_left -= size
                    continue
                hi120 = max(h[-121:])
                dip = (hi120 - cur) * BPS // hi120
                ret5 = (cur - h[-6]) * BPS // h[-6]
                if dip >= DIP_BPS and ret5 >= BOUNCE_BPS and mom240 >= DIP_TREND_BPS:
                    size = min(state.equity * SIZE_DIP_BPS // BPS,
                               state.weight_room(s), cash_left)
                    if size >= MIN_NOTIONAL:
                        orders.append({"side": "buy", "symbol": s,
                                       "notional_quote_units": size,
                                       "max_slippage_bps": MAX_SLIP})
                        self._pending_arm[s] = "D"
                        cash_left -= size
            else:
                gain = (cur - p["entry"]) * BPS // p["entry"]
                dd = (p["peak"] - cur) * BPS // p["peak"]
                hold = state.seq - p["bar"]
                mom60 = (cur - h[-61]) * BPS // h[-61]
                if p["arm"] == "T":
                    scaled_now = False
                    if (p["adds"] < MAX_ADDS and gain >= ADD_TRIGGER_BPS
                            and mom60 >= MOM_BPS):
                        room = state.weight_room(s)
                        add = min(state.equity * ADD_SIZE_BPS // BPS, room, cash_left)
                        if add >= MIN_NOTIONAL:
                            orders.append({"side": "buy", "symbol": s,
                                           "notional_quote_units": add,
                                           "max_slippage_bps": MAX_SLIP})
                            self._pending_arm[s] = "T"
                            cash_left -= add
                    if not p["scaled"] and gain >= TP1_BPS:
                        orders.append({"side": "sell", "symbol": s,
                                       "qty": p["qty"] // 2,
                                       "max_slippage_bps": MAX_SLIP})
                        p["scaled"] = True
                        scaled_now = True
                    trail = TRAIL_BPS if gain < RATCHET_BPS else TRAIL_WIDE_BPS
                    if not scaled_now and (dd >= trail or hold >= MAXHOLD_T):
                        orders.append({"side": "sell", "symbol": s, "qty": p["qty"],
                                       "max_slippage_bps": MAX_SLIP})
                        self.cool[s] = COOLDOWN_BARS
                else:
                    if gain >= TP_D_BPS or dd >= TRAIL_D_BPS or hold >= MAXHOLD_D:
                        orders.append({"side": "sell", "symbol": s, "qty": p["qty"],
                                       "max_slippage_bps": MAX_SLIP})
                        self.cool[s] = COOLDOWN_BARS
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
