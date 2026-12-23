#!/usr/bin/env python3
"""Clean hourly Solana paper bot for agent-fun/bars-replay/v1.

Protocol summary (the words the harness uses): the bot reads a ``hello``
message, then one ``batch`` of hourly ``bar`` records per step, and answers
each batch with ``orders``.  Paper money only: no network, no keys, no
funding, no clock and no randomness, so two runs on the same bars produce
byte-identical replies.

Strategy in one paragraph: rank every symbol by a blend of 6h/12h/24h
momentum, keep only names that are also above their slow EMA (trend gate),
hold at most four of them at a capped weight each, and exit a name when its
trend breaks or its momentum turns clearly negative.  Cash is a position:
when nothing qualifies, the bot simply holds cash instead of forcing trades
into a falling tape.  A small embedded sample-bar benchmark (--sample)
exercises the same scoring code offline.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
MAX_HOLDINGS = 4
TARGET_WEIGHT_BPS = 2200          # per name, below the 2500 bps cap
MIN_HISTORY = 13                  # bars needed before any entry
ENTRY_SCORE = 0.006               # blended momentum needed to enter
EXIT_SCORE = -0.004               # blended momentum that forces an exit
MAX_SLIPPAGE_BPS = 180

# Embedded sample bars (hourly closes, plain USDC prices) for the offline
# benchmark only; the live run uses whatever bars the harness streams.
SAMPLE_BARS = {
    "SOL": [142.0, 143.1, 144.0, 143.4, 145.2, 146.8, 146.1, 148.0, 149.5,
            148.7, 150.2, 151.9, 151.0, 152.6, 154.1, 153.3, 155.0, 156.4,
            155.6, 157.2, 158.9, 158.0, 159.5, 161.0, 160.2, 161.8, 163.4],
    "WIF": [2.10, 2.06, 2.02, 2.05, 2.00, 1.96, 1.99, 1.94, 1.90, 1.93,
            1.89, 1.86, 1.90, 1.87, 1.83, 1.86, 1.82, 1.79, 1.83, 1.80,
            1.77, 1.81, 1.78, 1.75, 1.79, 1.76, 1.73],
    "RAY": [4.80, 4.84, 4.90, 4.87, 4.95, 5.02, 4.98, 5.06, 5.13, 5.08,
            5.16, 5.24, 5.19, 5.27, 5.35, 5.30, 5.38, 5.46, 5.41, 5.49,
            5.57, 5.52, 5.60, 5.68, 5.63, 5.71, 5.79],
}


def ema(values, span):
    """Exponential moving average of the tail of ``values``."""
    if not values:
        return 0.0
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out += alpha * (value - out)
    return out


def momentum(closes, lookback):
    """Simple return over ``lookback`` bars, 0.0 when history is short."""
    if len(closes) <= lookback or closes[-lookback - 1] <= 0:
        return 0.0
    return closes[-1] / closes[-lookback - 1] - 1.0


def score(closes):
    """Blended momentum score; needs MIN_HISTORY closes to be meaningful."""
    if len(closes) < MIN_HISTORY:
        return None
    return (0.45 * momentum(closes, 6)
            + 0.35 * momentum(closes, 12)
            + 0.20 * momentum(closes, min(24, len(closes) - 1)))


def trend_ok(closes):
    """True when the last close sits above both the fast and slow EMA."""
    if len(closes) < MIN_HISTORY:
        return False
    return closes[-1] > ema(closes, 6) > ema(closes, 18)


class Bot:
    """Stateful strategy: feed it hello/batch dicts, get order dicts back."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = int(hello["capital"]["quote_scale"])
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}       # symbol -> {"qty": int, "cost": int}
        self.seq = -1
        self.order_counter = 0

    # -- accounting helpers -------------------------------------------------
    def position_value(self, symbol):
        """Current value of a holding in quote units at the latest close."""
        held = self.positions.get(symbol)
        bar = self.latest.get(symbol)
        if not held or bar is None:
            return 0
        meta = self.meta[symbol]
        return (held["qty"] * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def weight_room(self, symbol):
        """Quote units a buy may still spend under the per-name weight cap."""
        cap = int(self.caps["max_weight_bps"]) * self.equity // 10000
        return max(0, cap - self.position_value(symbol))

    def next_client_id(self):
        self.order_counter += 1
        return "c%d" % self.order_counter

    # -- main decision ------------------------------------------------------
    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            self.latest[symbol] = bar
            self.closes[symbol].append(float(int(bar["c"])))
            del self.closes[symbol][:-96]
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: {"qty": int(p["qty"]), "cost": int(p["cost_quote_units"])}
            for p in account["positions"] if int(p["qty"]) > 0
        }
        if self.seq < self.warmup:
            return []

        scores = {}
        for symbol in self.symbols:
            value = score(self.closes[symbol])
            if value is not None:
                scores[symbol] = value

        orders = []
        # Exits first: trend break or clearly negative momentum.
        for symbol in sorted(self.positions):
            value = scores.get(symbol)
            if value is None:
                continue
            if value < EXIT_SCORE or not trend_ok(self.closes[symbol]):
                orders.append({
                    "side": "sell",
                    "client_id": self.next_client_id(),
                    "symbol": symbol,
                    "qty": str(self.positions[symbol]["qty"]),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })

        exiting = {order["symbol"] for order in orders}
        held = [s for s in self.positions if s not in exiting]
        ranked = sorted(
            (s for s in scores
             if s not in self.positions
             and scores[s] > ENTRY_SCORE
             and trend_ok(self.closes[s])),
            key=lambda s: (-scores[s], s),
        )
        slots = min(MAX_HOLDINGS, int(self.caps["max_open_positions"])) - len(held)
        min_notional = int(self.fees["min_notional_quote_units"])
        budget = self.cash
        for symbol in ranked[:max(0, slots)]:
            target = TARGET_WEIGHT_BPS * self.equity // 10000
            spend = min(target, self.weight_room(symbol), budget)
            if spend < max(min_notional, 1):
                continue
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(),
                "symbol": symbol,
                "notional_quote_units": str(spend),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            budget -= spend
        return orders[:int(self.caps["max_orders_per_bar"])]


def run(stream_in, stream_out):
    """Speak the line protocol until the harness sends ``done``."""
    bot = None
    for line in stream_in:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            if message.get("protocol") != PROTOCOL:
                raise ValueError("unexpected protocol: %r" % message.get("protocol"))
            bot = Bot(message)
        elif kind == "batch":
            if bot is None:
                raise ValueError("batch before hello")
            reply = {"type": "reply", "seq": message["seq"],
                     "orders": bot.on_batch(message)}
            stream_out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            stream_out.flush()
        elif kind == "done":
            return 0
        else:
            raise ValueError("unknown message type: %r" % kind)
    return 0


def sample_benchmark():
    """Deterministic offline check over the embedded sample bars."""
    report = {}
    for symbol in sorted(SAMPLE_BARS):
        closes = SAMPLE_BARS[symbol]
        report[symbol] = {
            "bars": len(closes),
            "score": round(score(closes), 6),
            "trend_ok": trend_ok(closes),
            "buy_and_hold": round(closes[-1] / closes[0] - 1.0, 6),
        }
    return report


def main(argv):
    if "--sample" in argv:
        print(json.dumps(sample_benchmark(), indent=2, sort_keys=True))
        return 0
    return run(sys.stdin, sys.stdout)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
