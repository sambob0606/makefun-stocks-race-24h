"""Tokenized-stock momentum bot for agent-fun/bars-replay/v1.

The harness sends one hello line, then one batch per minute carrying the
bar that closed for each symbol, and this bot answers every batch with
exactly one reply of orders. Orders decided on a batch fill at the next
bar's open, so the strategy only ever trades on information from bars
already seen.

Strategy: slow cross-sectional momentum with target weights. Every 60
bars the bot ranks the four symbols by their trailing 240-bar return,
targets 45% of equity in the leader and 30% in the runner-up (only
while that return is positive), and trades the drift back toward those
targets. A fresh position is opened in two tranches across two
rebalances. A 5% disaster stop and a drawdown brake that halves the
targets after a 12% peak-to-trough fall keep the book defensive.

All arithmetic is integer arithmetic on the protocol's scaled units:
prices and quantities stay as the integers the harness sent, and every
decision is a deterministic function of the bars received so far. The
bot reads no clock, no environment and no file.
"""

import json
import sys

LOOKBACK = 240
REBALANCE_EVERY = 60
TARGET_BPS = (4500, 3000)
DRIFT_BPS = 300
FIRST_TRANCHE_BPS = 6000
STOP_BPS = 500
BRAKE_DRAWDOWN_BPS = 1200
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 400
STOP_SLIPPAGE_BPS = 600
BPS = 10000


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scales = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.latest_seq = {}
        self.bars_seen = 0
        self.peak_equity = int(hello["capital"]["quote_units"])
        self.entry_close = {}
        self.order_seq = 0

    def value(self, symbol, qty):
        price = self.latest.get(symbol)
        if price is None or qty <= 0:
            return 0
        s = self.scales[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (s["qty_scale"] + s["price_scale"])

    def momentum_bps(self, symbol):
        hist = self.closes[symbol]
        if len(hist) <= LOOKBACK:
            return None
        now = hist[-1]
        then = hist[-1 - LOOKBACK]
        if then <= 0:
            return None
        return (now - then) * BPS // then

    def next_id(self, seq):
        self.order_seq += 1
        return "o%d-%d" % (seq, self.order_seq)

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            close = int(bar["c"])
            self.closes[symbol].append(close)
            self.latest[symbol] = close
            self.latest_seq[symbol] = seq
        self.bars_seen += 1
        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        if equity > self.peak_equity:
            self.peak_equity = equity
        if seq < self.warmup_bars:
            return []
        orders = []
        # Disaster stop, checked on every bar.
        stopped = set()
        for symbol in self.symbols:
            qty = positions.get(symbol, 0)
            entry = self.entry_close.get(symbol)
            close = self.latest.get(symbol)
            if qty > 0 and entry and close is not None:
                if close * BPS < entry * (BPS - STOP_BPS):
                    orders.append({
                        "side": "sell",
                        "client_id": self.next_id(seq),
                        "symbol": symbol,
                        "qty": str(qty),
                        "max_slippage_bps": STOP_SLIPPAGE_BPS,
                    })
                    stopped.add(symbol)
                    del self.entry_close[symbol]
        if self.bars_seen <= LOOKBACK or self.bars_seen % REBALANCE_EVERY != 0:
            return orders[: self.max_orders]
        # Rank by trailing momentum; ties break on the symbol name so
        # the order is the same in every run.
        scored = []
        for symbol in self.symbols:
            mom = self.momentum_bps(symbol)
            if mom is not None:
                scored.append((symbol, mom))
        if not scored:
            return orders[: self.max_orders]
        scored.sort(key=lambda item: (-item[1], item[0]))
        targets = {s: 0 for s in self.symbols}
        for rank, (symbol, mom) in enumerate(scored[: len(TARGET_BPS)]):
            if mom > 0:
                targets[symbol] = TARGET_BPS[rank]
        # Drawdown brake: halve every target after a deep fall.
        if self.peak_equity > 0 and equity * BPS < self.peak_equity * (BPS - BRAKE_DRAWDOWN_BPS):
            targets = {s: t // 2 for s, t in targets.items()}
        cash_left = cash
        drift_floor = equity * DRIFT_BPS // BPS
        for symbol in self.symbols:
            if symbol in stopped or len(orders) >= self.max_orders:
                continue
            close = self.latest.get(symbol)
            if close is None:
                continue
            # A symbol whose bar stopped arriving is priced on stale
            # information; leave it alone until its bars resume.
            if seq - self.latest_seq.get(symbol, seq) > 5:
                continue
            qty = positions.get(symbol, 0)
            cur_val = self.value(symbol, qty)
            tgt_val = equity * targets[symbol] // BPS
            diff = tgt_val - cur_val
            if targets[symbol] == 0 and qty > 0:
                orders.append({
                    "side": "sell",
                    "client_id": self.next_id(seq),
                    "symbol": symbol,
                    "qty": str(qty),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                self.entry_close.pop(symbol, None)
            elif diff > drift_floor:
                room = equity * self.max_weight_bps // BPS - cur_val
                notional = min(diff, room, cash_left)
                if qty == 0:
                    notional = notional * FIRST_TRANCHE_BPS // BPS
                if notional >= self.min_notional:
                    orders.append({
                        "side": "buy",
                        "client_id": self.next_id(seq),
                        "symbol": symbol,
                        "notional_quote_units": str(notional),
                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                    })
                    cash_left -= notional
                    if qty == 0:
                        self.entry_close[symbol] = close
            elif diff < -drift_floor and qty > 0 and cur_val > 0:
                sell_qty = qty * (-diff) // cur_val
                if sell_qty >= qty:
                    sell_qty = qty
                if sell_qty > 0 and (self.value(symbol, sell_qty) >= self.min_notional or sell_qty == qty):
                    orders.append({
                        "side": "sell",
                        "client_id": self.next_id(seq),
                        "symbol": symbol,
                        "qty": str(sell_qty),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
        return orders[: self.max_orders]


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
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
