#!/usr/bin/env python3
"""Hourly SOL/USDC paper-trading bot for agent-fun/bars-replay/v1.

Protocol: read a hello line, then one batch line per bar; reply to every
batch with exactly one JSON line {"type":"reply","seq":N,"orders":[...]}.
Orders decided on a bar fill at the next bar's open. Long only, no leverage.

Strategy (deterministic, stdlib only, no network, no clock):
  1. First tradable bar: buy every priced symbol in equal slices, mirroring
     the buy-and-hold baseline so no upside is missed while history is thin.
  2. Every 6 bars thereafter, rank symbols by a volatility-damped momentum
     score (6h/12h/24h returns, EMA trend gap) and rotate toward the top 4
     with positive scores: sell weak/non-target holdings, top winners up to
     rank weights (24/22/20/18% of equity, under the 25% weight cap).
     Sell proceeds never fund same-reply buys, so buys queue to the next bar.
  3. If no symbol has a positive score (broad weakness), exit to cash.
  4. A -6% stop versus cost is checked on every bar, between rebalances.
  Hysteresis (keep a holding ranked 5th, top up only past a 3% deficit)
  limits turnover and therefore fees.
"""
import json
import math
import sys

REBALANCE_EVERY = 6
TOP_N = 4
RANK_WEIGHTS = (0.24, 0.22, 0.20, 0.18)
STOP_LOSS = 0.95          # sell if value < 95% of cost
MIN_SCORE = 0.0015        # minimum momentum score to hold
TOPUP_DEFICIT = 0.03      # only top up if >3% of equity below target
MAX_SLIPPAGE_BPS = 500


def ema(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out += k * (v - out)
    return out


def ret(closes, bars):
    if len(closes) <= bars or closes[-1 - bars] <= 0:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def score(closes):
    """Volatility-damped momentum score; None without enough history."""
    if len(closes) < 4:
        return None
    parts = []
    for bars, weight in ((6, 0.5), (12, 0.3), (24, 0.2)):
        r = ret(closes, bars)
        if r is None:
            r = ret(closes, len(closes) - 1)
        if r is not None and math.isfinite(r):
            parts.append(weight * r)
    if not parts:
        return None
    mom = sum(parts)
    fast, slow = ema(closes[-24:], 6), ema(closes[-24:], 18)
    trend = (fast / slow - 1.0) if fast and slow else 0.0
    rets = [closes[i] / closes[i - 1] - 1.0
            for i in range(max(1, len(closes) - 12), len(closes))
            if closes[i - 1] > 0]
    vol = 0.0
    if len(rets) >= 3:
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
    return mom + 0.5 * trend - 0.25 * vol


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello.get("symbols", [])]
        self.meta = {s["symbol"]: s for s in hello.get("symbols", [])}
        self.warmup = int(hello.get("warmup_bars", 0) or 0)
        caps = hello.get("caps", {})
        self.max_orders = int(caps.get("max_orders_per_bar", 16))
        self.max_weight_bps = int(caps.get("max_weight_bps", 2500))
        fees = hello.get("fees", {})
        self.min_notional = int(fees.get("min_notional_quote_units", "0") or 0)
        self.quote_scale = int(hello.get("capital", {}).get("quote_scale", 6))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.started = False
        self.first_seq = None
        self.pending_buys = None   # list[(symbol, weight)] for next bar
        self.counter = 0

    def order_id(self):
        self.counter += 1
        return "o%d" % self.counter

    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        meta = self.meta.get(symbol)
        if bar is None or meta is None:
            return 0
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            int(meta["qty_scale"]) + int(meta["price_scale"]))

    def buy_orders(self, targets, cash, equity, positions):
        """targets: [(symbol, weight)] -> buy orders within cash/weight caps."""
        orders = []
        budget = cash * 99 // 100
        for symbol, weight in targets:
            if symbol not in self.latest or budget <= 0:
                continue
            held = positions.get(symbol)
            held_value = self.value(symbol, held[0]) if held else 0
            want = int(equity * weight) - held_value
            room = self.max_weight_bps * equity // 10000 - held_value
            amount = min(want, room, budget)
            if amount < max(self.min_notional, 1):
                continue
            if held and amount < equity * TOPUP_DEFICIT and held_value > 0:
                continue
            orders.append({"side": "buy", "client_id": self.order_id(),
                           "symbol": symbol,
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            budget -= amount
        return orders

    def on_batch(self, batch):
        seq = int(batch["seq"])
        for bar in batch.get("bars", []):
            sym = bar.get("symbol")
            if sym in self.closes:
                try:
                    close = int(bar["c"])
                except (KeyError, TypeError, ValueError):
                    continue
                if close > 0:
                    self.closes[sym].append(float(close))
                    self.latest[sym] = bar
        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", "0") or 0)
        equity = int(account.get("equity_quote_units", "0") or 0) or cash
        positions = {}
        for p in account.get("positions", []):
            positions[p["symbol"]] = (int(p["qty"]), int(p["cost_quote_units"]))
        if seq < self.warmup:
            return []
        if self.first_seq is None:
            self.first_seq = seq

        # Queued buys from a rebalance whose sells filled at this bar's open.
        if self.pending_buys is not None:
            targets, self.pending_buys = self.pending_buys, None
            return self.buy_orders(targets, cash, equity, positions)[:self.max_orders]

        # First tradable bar: equal-weight entry across priced symbols.
        if not self.started:
            priced = [s for s in self.symbols if s in self.latest]
            if not priced:
                return []
            self.started = True
            weight = 0.98 / len(priced)
            return self.buy_orders([(s, weight) for s in priced],
                                   cash, equity, positions)[:self.max_orders]

        elapsed = seq - self.first_seq
        if elapsed <= 0 or elapsed % REBALANCE_EVERY != 0:
            # Between rebalances only the stop-loss may act.
            sells = []
            for sym, (qty, cost) in sorted(positions.items()):
                if cost > 0 and qty > 0 and self.value(sym, qty) < STOP_LOSS * cost:
                    sells.append({"side": "sell", "client_id": self.order_id(),
                                  "symbol": sym, "qty": str(qty),
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
            return sells[:self.max_orders]

        # Rebalance bar: rank by momentum score.
        scored = []
        for sym in self.symbols:
            s = score(self.closes[sym])
            if s is not None and math.isfinite(s):
                scored.append((s, sym))
        if not scored:
            return []
        scored.sort(key=lambda x: (-x[0], x[1]))
        rank = {sym: i for i, (_, sym) in enumerate(scored)}
        # Breadth gate: when most symbols trend down, scale gross exposure
        # down instead of concentrating fully into the least-weak names.
        breadth = sum(1 for s, _ in scored if s > MIN_SCORE) / len(scored)
        gross = 0.45 + 0.55 * breadth
        targets = [(sym, RANK_WEIGHTS[i] * gross)
                   for i, (s, sym) in enumerate(scored[:TOP_N]) if s > MIN_SCORE]
        target_syms = {sym for sym, _ in targets}

        sells = []
        for sym, (qty, cost) in sorted(positions.items()):
            if qty <= 0:
                continue
            s = dict((sym2, sc) for sc, sym2 in scored).get(sym)
            stopped = cost > 0 and self.value(sym, qty) < STOP_LOSS * cost
            weak = sym not in target_syms and (
                s is None or s <= MIN_SCORE or rank.get(sym, 99) > TOP_N)
            if stopped or weak:
                sells.append({"side": "sell", "client_id": self.order_id(),
                              "symbol": sym, "qty": str(qty),
                              "max_slippage_bps": MAX_SLIPPAGE_BPS})
        if sells:
            if targets:
                self.pending_buys = targets
            return sells[:self.max_orders]
        return self.buy_orders(targets, cash, equity, positions)[:self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
