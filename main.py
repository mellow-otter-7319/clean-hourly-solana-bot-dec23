#!/usr/bin/env python3
"""Clean hourly Solana paper bot for make.fun (agent-fun/bars-replay/v1).

Deterministic, long-only, paper money only. Python standard library only,
fully offline: no clock, no randomness, no network, no lookahead. Every
decision uses only closes from batches already received; orders fill at the
next bar's open under the harness's latency, fee, slippage and pool-impact
model.

Strategy -- "patient ladder":
  * Starter basket: on the first tradable batch, invest 50% of equity in an
    equal-weight basket of the whole universe, so an immediate rally is not
    missed entirely while keeping half the capital in reserve.
  * Reviews every 12 bars (first at tradable bar 12): the equal-weight index
    return over the trailing 12 bars sets total exposure and concentration
    on a coarse ladder --
        index 12h > +1%            -> 96% in the top 4 symbols
        index 12h >  0%            -> 72% in the top 3 symbols
        index 12h > -1% and 6h > -0.5% -> 48% in the top 2 symbols
        otherwise                  -> 0% (all cash)
    Patience is deliberate: the final window is only 72 bars, fees plus
    slippage plus pool impact cost roughly 30-45bp per round trip, and the
    dev window showed frequent rebalancing destroying returns.
  * Ranking: multi-horizon momentum (0.5*ret6 + 0.3*ret12 + 0.2*ret18)
    divided by trailing 12-bar realised volatility, so a calm riser beats a
    jumpy one. A pick must also have a 12h return above -1%.
  * Weights are equal among picks, capped at 24% of equity (under the 25%
    harness cap). A 2%-of-equity no-trade band suppresses churn; sells are
    sent first and the same target is retried once on the next batch, since
    a sell's proceeds cannot fund a buy in the same reply.
  * Guardrail: if fewer than 12 orders have filled by tradable bar 36, the
    band narrows to 0.5% at reviews so the entry comfortably clears the
    8-trade minimum even in a flat market.

Parameters are coarse round numbers chosen on the published dev window
(full window plus rolling 72-bar slices); nothing is fitted to single bars.
"""

import json
import math
import sys

STARTER_FRACTION = 0.50
REVIEW_EVERY = 12
FIRST_REVIEW = 12
MAX_WEIGHT = 0.24
BAND = 0.02
NARROW_BAND = 0.005
MAX_SLIPPAGE_BPS = 500


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.closes = {s: [] for s in self.symbols}  # latest close per batch
        self.latest = {}  # symbol -> last bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}  # symbol -> qty (int, at qty_scale)
        self.filled = 0
        self.order_seq = 0
        self.pending_target = None
        self.started = False

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0:
            return 0
        meta = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def ret(self, symbol, n):
        c = self.closes[symbol]
        if len(c) <= n or c[-1 - n] <= 0:
            return None
        return c[-1] / c[-1 - n] - 1.0

    def vol(self, symbol, n=12):
        c = self.closes[symbol][-(n + 1):]
        if len(c) < 4:
            return 0.01
        rets = [math.log(c[i] / c[i - 1]) for i in range(1, len(c)) if c[i - 1] > 0]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) or 0.001

    def index_ret(self, n):
        rs = [self.ret(s, n) for s in self.symbols]
        rs = [r for r in rs if r is not None]
        return sum(rs) / len(rs) if rs else None

    def score(self, symbol):
        total = 0.0
        for n, w in ((6, 0.5), (12, 0.3), (18, 0.2)):
            r = self.ret(symbol, n)
            if r is not None:
                total += w * r
        return total / max(self.vol(symbol), 0.002)

    # -- target weights ------------------------------------------------------
    def review_target(self):
        m12 = self.index_ret(12)
        m6 = self.index_ret(6)
        if m12 is None:
            return None
        if m12 > 0.01:
            exposure, top = 0.96, 4
        elif m12 > 0.0:
            exposure, top = 0.72, 3
        elif m12 > -0.01 and m6 is not None and m6 > -0.005:
            exposure, top = 0.48, 2
        else:
            return {s: 0.0 for s in self.symbols}
        ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
        picks = []
        for s in ranked:
            r12 = self.ret(s, 12)
            if r12 is not None and r12 > -0.01 and s in self.latest:
                picks.append(s)
            if len(picks) >= top:
                break
        if not picks:
            return {s: 0.0 for s in self.symbols}
        weight = min(MAX_WEIGHT, exposure / len(picks))
        return {s: (weight if s in picks else 0.0) for s in self.symbols}

    # -- order construction --------------------------------------------------
    def orders_for(self, target, band):
        orders = []
        equity = max(self.equity, 1)
        # Sells first: trim anything above target by more than the band.
        for s in self.symbols:
            qty = self.positions.get(s, 0)
            if qty <= 0:
                continue
            have = self.value(s, qty)
            want = target.get(s, 0.0) * equity
            if have - want > band * equity and have > 0:
                sell_qty = qty if want <= 0 else int(qty * (have - want) / have)
                if sell_qty > 0 and self.value(s, sell_qty) >= self.min_notional:
                    orders.append(("sell", s, sell_qty))
        # Buys with cash on hand only (sell proceeds land next bar).
        cash_left = self.cash
        for s in self.symbols:
            if s not in self.latest:
                continue
            have = self.value(s, self.positions.get(s, 0))
            want = target.get(s, 0.0) * equity
            if want - have > band * equity:
                amount = int(min(want - have, cash_left))
                if amount >= self.min_notional:
                    orders.append(("buy", s, amount))
                    cash_left -= amount
        return orders[: self.max_orders]

    def decide(self, seq):
        tradable = seq - self.warmup
        if tradable < 0:
            return []
        if not self.started:
            priced = [s for s in self.symbols if s in self.latest]
            if not priced:
                return []
            self.started = True
            target = {s: (STARTER_FRACTION / len(priced) if s in priced else 0.0)
                      for s in self.symbols}
            return self.orders_for(target, band=0.0)
        if self.pending_target is not None:
            target, self.pending_target = self.pending_target, None
            band = NARROW_BAND if (tradable >= 36 and self.filled < 12) else BAND
            return self.orders_for(target, band)
        if tradable >= FIRST_REVIEW and tradable % REVIEW_EVERY == 0:
            target = self.review_target()
            if target is None:
                return []
            self.pending_target = target
            band = NARROW_BAND if (tradable >= 36 and self.filled < 12) else BAND
            return self.orders_for(target, band)
        return []

    # -- protocol ------------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        for s in self.symbols:
            bar = self.latest.get(s)
            self.closes[s].append(int(bar["c"]) if bar else 0)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled += 1
        orders = []
        for side, symbol, amount in self.decide(int(batch["seq"])):
            self.order_seq += 1
            order = {
                "side": side,
                "client_id": "o%d" % self.order_seq,
                "symbol": symbol,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
            if side == "buy":
                order["notional_quote_units"] = str(amount)
            else:
                order["qty"] = str(amount)
            # Canonical key order: side, client_id, symbol, amount, bps.
            ordered = {"side": side, "client_id": order["client_id"], "symbol": symbol}
            ordered["notional_quote_units" if side == "buy" else "qty"] = str(amount)
            ordered["max_slippage_bps"] = MAX_SLIPPAGE_BPS
            orders.append(ordered)
        return orders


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
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": int(msg["seq"]), "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
