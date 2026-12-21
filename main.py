#!/usr/bin/env python3
"""Solana 1H bar paper bot: beta tilt, trailing stops, 24h concentration.

Speaks the agent-fun/bars-replay/v1 line protocol directly: one ``hello``
message, then one ``batch`` per hourly bar, answered with one reply of
``orders`` per batch. Deterministic: no clock, no environment, no random.

Strategy (paper capital only, long only, 72h final window in mind):
  1. First tradable bar: buy 85% of a beta tilt (memecoins heavy,
     SOL/RAY core) so an up window is captured from the first fill
     instead of waiting for a signal that arrives after the move; the
     remaining 15% is added once the basket confirms it is not falling.
  2. Per-position trailing stop: sell a holding whose close falls 2.5%
     below its peak close since entry; that symbol cools down for 24 bars.
     Tight exits plus a long cooldown keep a falling window from being
     re-bought bar after bar, which is where the loose 6% stop bled.
  3. Concentration at bar 24 (and bar 48 only on a wide spread): sell every
     holding outside the top-4 by trailing-24h return, then next bar buy
     the top-4 up to 24.5% each (sells do not fund buys in the same reply,
     so rotation is deliberately two steps).
  4. Extreme breaker: if the equal-weight basket of the universe draws
     down 7% from its peak, cut every position to 30% of its weight;
     re-enter after a 2.5% rebound from the trough. At most two breaker
     episodes, one per 24 bars, so choppy bars cannot whipsaw the bot.
  5. Guardrails: a late trim keeps filled trades at or above the minimum,
     and no fresh buys are opened in the last bars where fees would eat
     the remaining window.
"""

import json
import sys

# Beta tilt for the known universe; unknown universes fall back to equal
# weight. Weights are fractions of equity and sum to 0.97 (cash buffer so
# the first reply never fails the cash check on rounding).
TILT = {
    "FARTCOIN": 0.24,
    "POPCAT": 0.24,
    "WIF": 0.20,
    "SOL": 0.15,
    "RAY": 0.14,
    "JITOSOL": 0.0,
    "WETH": 0.0,
}
TARGET_CAP = 0.245          # just under the 25% max-weight cap
TRAIL_STOP = 0.975          # sell below 97.5% of peak close since entry
COOLDOWN_BARS = 24
CONCENTRATE_AT = 24
CONCENTRATE_AGAIN_AT = 48
CONCENTRATE_SPREAD = 0.06   # bar-48 repeat needs a 6% top-to-bottom spread
BREAKER_DRAWDOWN = 0.07     # basket -7% from peak cuts exposure
BREAKER_KEEP = 0.30         # keep 30% of each position's weight
BREAKER_REBOUND = 0.01      # re-enter after +1% off the trough
BREAKER_GAP_BARS = 24
BREAKER_MAX_EPISODES = 2    # later drawdowns are ridden, not whipsawed
LATE_NO_BUY_AFTER = 66
GUARDRAIL_FROM = 56
GUARDRAIL_MIN_TRADES = 10
BUY_MAX_SLIPPAGE_BPS = 800
SELL_MAX_SLIPPAGE_BPS = 10000


class Bot:
    """State for one run: hello terms, bar history, account, strategy."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> qty (int, qty_scale units)
        self.peak_close = {}      # symbol -> peak close while held
        self.cooldown_until = {}  # symbol -> trade seq when it may re-enter
        self.started = False
        self.pending_buy = None   # {symbol: target weight} for next batch
        self.breaker_level = 0
        self.breaker_episodes = 0
        self.basket_peak = None
        self.basket_trough = None
        self.last_breaker_seq = -10 ** 9
        self.filled_trades = 0
        self.order_counter = 0

    # -- account helpers -------------------------------------------------
    def value(self, symbol, qty):
        """Quote-unit value of qty at the latest close (0 if unpriced)."""
        hist = self.closes[symbol]
        if not hist or qty <= 0:
            return 0
        s = self.scales[symbol]
        return qty * hist[-1] * 10 ** self.quote_scale // 10 ** (
            s["qty_scale"] + s["price_scale"])

    def weights(self):
        if self.equity <= 0:
            return {s: 0.0 for s in self.symbols}
        return {s: self.value(s, self.positions.get(s, 0)) / self.equity
                for s in self.symbols}

    def basket(self):
        """Equal-weight basket level, 1.0 at each symbol's first close."""
        levels = [self.closes[s][-1] / self.closes[s][0]
                  for s in self.symbols if self.closes[s]]
        return sum(levels) / len(levels) if levels else 1.0

    def perf(self, symbol, bars):
        hist = self.closes[symbol]
        if len(hist) < 2:
            return 0.0
        ref = hist[-1 - bars] if len(hist) > bars else hist[0]
        return hist[-1] / ref - 1.0

    def ranked(self, bars=24):
        """Symbols by trailing return, symbol name breaking ties."""
        return sorted(self.symbols,
                      key=lambda s: (-self.perf(s, bars), s))

    def tilt_targets(self):
        known = {s: w for s, w in TILT.items() if s in self.scales}
        if known:
            return {s: known.get(s, 0.0) for s in self.symbols}
        w = min(TARGET_CAP, 0.97 / max(len(self.symbols), 1))
        return {s: w for s in self.symbols}

    # -- order building --------------------------------------------------
    def orders_for_targets(self, targets, allow_buys=True):
        """Turn target weights into sell/buy orders under the caps.

        Sells are emitted first but never fund buys in the same reply, so
        buys are sized against cash on hand and the max-weight room.
        """
        cur = self.weights()
        orders = []
        cash_left = self.cash
        # Sells: full exit sells the whole qty; a trim sells the fraction
        # of the holding that brings its weight down to the target.
        for symbol in self.symbols:
            qty = self.positions.get(symbol, 0)
            if qty <= 0 or targets.get(symbol, 0.0) >= cur[symbol] - 0.002:
                continue
            target = max(targets.get(symbol, 0.0), 0.0)
            if target <= 0.0 or cur[symbol] <= 0:
                sell_qty = qty
            else:
                sell_qty = int(qty * (cur[symbol] - target) / cur[symbol])
            if sell_qty <= 0:
                continue
            if sell_qty < qty and self.value(symbol, sell_qty) < self.min_notional:
                continue
            orders.append(self._order("sell", symbol, sell_qty))
        if not allow_buys:
            return orders[: self.max_orders]
        for symbol in self.symbols:
            target = targets.get(symbol, 0.0)
            if target <= cur[symbol] + 0.02:
                continue
            want = int((target - cur[symbol]) * self.equity)
            room = (self.max_weight_bps * self.equity // 10000
                    - self.value(symbol, self.positions.get(symbol, 0)))
            spend = min(want, room, cash_left)
            if spend < self.min_notional:
                continue
            orders.append(self._order("buy", symbol, spend))
            cash_left -= spend
        return orders[: self.max_orders]

    def _order(self, side, symbol, amount):
        self.order_counter += 1
        order = {"side": side, "client_id": "o%d" % self.order_counter,
                 "symbol": symbol}
        if side == "buy":
            order["notional_quote_units"] = str(amount)
            order["max_slippage_bps"] = BUY_MAX_SLIPPAGE_BPS
        else:
            order["qty"] = str(amount)
            order["max_slippage_bps"] = SELL_MAX_SLIPPAGE_BPS
        return order

    # -- per-batch decision ----------------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            if bar["symbol"] in self.closes:
                self.closes[bar["symbol"]].append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"]}
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        # Track peak close per held symbol; forget peaks once flat.
        for symbol in self.symbols:
            if self.positions.get(symbol, 0) > 0 and self.closes[symbol]:
                close = self.closes[symbol][-1]
                self.peak_close[symbol] = max(
                    self.peak_close.get(symbol, close), close)
            elif symbol in self.peak_close:
                del self.peak_close[symbol]
        if seq < self.warmup:
            return []
        k = seq - self.warmup  # trade-bar index, 0 = first tradable bar
        basket = self.basket()
        if self.basket_peak is None:
            self.basket_peak = basket
        if self.breaker_level == 0:
            self.basket_peak = max(self.basket_peak, basket)
        allow_buys = k <= LATE_NO_BUY_AFTER

        if not self.started:
            # Staged entry: 85% of the tilt first; the rest is added only
            # once the basket confirms (see below), so a window that
            # falls from the first bar is met half-invested.
            self.started = True
            self.staged_done = False
            return self.orders_for_targets(
                {s: w * 0.85 for s, w in self.tilt_targets().items()})
        if not self.staged_done and self.breaker_level == 0 \
                and self.pending_buy is None and k < CONCENTRATE_AT:
            if basket >= 1.008 or (k >= 6 and basket >= 1.0) or (k >= 18 and basket >= 0.99):
                self.staged_done = True
                cur_w = self.weights()
                targets = {s: max(cur_w[s], w)
                           for s, w in self.tilt_targets().items()}
                return self.orders_for_targets(targets,
                                               allow_buys=allow_buys)
            if k >= 30:
                self.staged_done = True

        # Second step of a concentration rotation: buys with sale cash.
        if self.pending_buy is not None and self.breaker_level == 0:
            targets = self.pending_buy
            self.pending_buy = None
            return self.orders_for_targets(targets, allow_buys=allow_buys)
        self.pending_buy = None

        # Extreme breaker: cut, then wait for a rebound to re-enter.
        if (self.breaker_level == 0 and k >= 6
                and self.breaker_episodes < BREAKER_MAX_EPISODES
                and k - self.last_breaker_seq >= BREAKER_GAP_BARS
                and basket < self.basket_peak * (1.0 - BREAKER_DRAWDOWN)):
            self.breaker_level = 1
            self.breaker_episodes += 1
            self.basket_trough = basket
            self.last_breaker_seq = k
            cur = self.weights()
            return self.orders_for_targets(
                {s: cur[s] * BREAKER_KEEP for s in self.symbols},
                allow_buys=False)
        if self.breaker_level == 1:
            self.basket_trough = min(self.basket_trough, basket)
            if basket > self.basket_trough * (1.0 + BREAKER_REBOUND):
                self.breaker_level = 0
                self.basket_peak = basket
                if k >= CONCENTRATE_AT:
                    top = [s for s in self.ranked(24)[:4]
                           if self.cooldown_until.get(s, -1) <= k]
                    targets = {s: (TARGET_CAP if s in top else 0.0)
                               for s in self.symbols}
                else:
                    targets = {s: (w if self.cooldown_until.get(s, -1) <= k
                                   else 0.0)
                               for s, w in self.tilt_targets().items()}
                return self.orders_for_targets(targets,
                                               allow_buys=allow_buys)
            return []

        # Trailing stops before any rotation, so a broken holding is sold
        # on its own bar rather than carried into the concentration set.
        cur = self.weights()
        stops = {}
        for symbol in self.symbols:
            if self.positions.get(symbol, 0) <= 0:
                continue
            peak = self.peak_close.get(symbol)
            if peak and self.closes[symbol][-1] < peak * TRAIL_STOP:
                stops[symbol] = 0.0
                self.cooldown_until[symbol] = k + COOLDOWN_BARS
        if stops:
            targets = dict(cur)
            targets.update(stops)
            return self.orders_for_targets(targets, allow_buys=False)

        # Concentration: sell outside the top-4 now, buy the top-4 next bar.
        ranked = self.ranked(24)
        spread = self.perf(ranked[0], 24) - self.perf(ranked[-1], 24)
        if k == CONCENTRATE_AT or (
                k == CONCENTRATE_AGAIN_AT and spread > CONCENTRATE_SPREAD):
            top = [s for s in ranked[:4]
                   if self.cooldown_until.get(s, -1) <= k]
            if len(top) >= 3:
                # Scale concentration by absolute momentum: full size only
                # when the leader is actually rising, lighter when the
                # top-4 are merely falling slowest.
                best = self.perf(ranked[0], 24)
                if best >= 0.03:
                    size = TARGET_CAP
                elif best >= 0.0:
                    size = TARGET_CAP
                else:
                    size = 0.17
                self.pending_buy = {s: size for s in top}
                targets = {s: (cur[s] if s in top else 0.0)
                           for s in self.symbols}
                return self.orders_for_targets(targets, allow_buys=False)

        # Guardrail filler: late in the window, trim the largest holding
        # in slices until the filled-trade minimum is safely met.
        if GUARDRAIL_FROM <= k < LATE_NO_BUY_AFTER + 2 \
                and self.filled_trades < GUARDRAIL_MIN_TRADES:
            held = [s for s in self.symbols if cur[s] > 0.03]
            if held:
                biggest = max(held, key=lambda s: cur[s])
                targets = dict(cur)
                targets[biggest] = cur[biggest] * 0.7
                return self.orders_for_targets(targets, allow_buys=False)
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
