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


def volatility(closes, lookback=12):
    """Stdev of hourly log returns over the recent window (0.0 if short)."""
    window = closes[-(lookback + 1):]
    if len(window) < 4 or any(price <= 0 for price in window):
        return 0.0
    returns = [math.log(window[i] / window[i - 1])
               for i in range(1, len(window))]
    mean = sum(returns) / len(returns)
    return math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))


def score(closes):
    """Volatility-adjusted blended momentum; None until history is warm.

    Dividing by recent volatility keeps a wild memecoin spike from outranking
    a steadier climb of the same size: the harness charges slippage and pool
    impact on every round trip, so calm trends are worth more per unit risk.
    """
    if len(closes) < MIN_HISTORY:
        return None
    raw = (0.45 * momentum(closes, 6)
           + 0.35 * momentum(closes, 12)
           + 0.20 * momentum(closes, min(24, len(closes) - 1)))
    return raw / (1.0 + 10.0 * volatility(closes))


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
        self.peaks = {}           # symbol -> highest close since entry
        self.cooldown_until = {}  # symbol -> first seq it may re-enter
        self.orders_placed = 0
        self.equity_peak = self.equity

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

    def impact_cap(self, symbol, max_impact_bps=60):
        """Largest spend whose modelled pool impact stays within budget.

        Each bar carries the pool depth per hop (``c_depth``, raw USDC).
        Constant-product impact for a trade worth ``a`` is roughly
        ``a * sum(1/depth)``, so the spend that keeps impact at
        ``max_impact_bps`` is ``bps/10000 / sum(1/depth)``.  Thin memecoin
        pools therefore get small orders automatically instead of paying
        several percent to enter and exit.  Returns None with no depth data.
        """
        bar = self.latest.get(symbol)
        if bar is None or not bar.get("c_depth"):
            return None
        depths = [int(d) for d in bar["c_depth"] if int(d) > 0]
        if not depths:
            return None
        # depth is raw USDC (6 decimals); convert the cap to quote units.
        cap_raw = max_impact_bps / 10000.0 / sum(1.0 / d for d in depths)
        return int(cap_raw * 10 ** (self.quote_scale - 6))

    def slippage_bps(self, symbol):
        """Order slippage bound widened a little for volatile names."""
        extra = int(4000 * volatility(self.closes.get(symbol, [])))
        return max(90, min(MAX_SLIPPAGE_BPS + 120, 90 + extra))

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

        # Market breadth: share of scored names still in an uptrend.  In a
        # narrow tape the entry bar rises and position size shrinks, because
        # a lone green name in a red market is usually noise, not rotation.
        breadth = (sum(1 for s in scores if trend_ok(self.closes[s]))
                   / len(scores)) if scores else 0.0
        entry_bar = ENTRY_SCORE if breadth >= 0.35 else ENTRY_SCORE * 1.8
        size_scale = 1.0 if breadth >= 0.35 else 0.6
        # Guardrail pacing: the harness wants a minimum number of trades, so
        # late in the window a bot that has barely traded accepts the best
        # still-positive trend at reduced size instead of sitting out.
        pacing = self.seq >= 40 and self.orders_placed < 8
        if pacing:
            entry_bar = min(entry_bar, 0.001)
            size_scale = min(size_scale, 0.7)
        # Equity drawdown guard: after a deep give-back, trade smaller so a
        # bad window cannot compound into the harness drawdown limit.
        self.equity_peak = max(self.equity_peak, self.equity)
        drawdown = (1.0 - self.equity / self.equity_peak
                    if self.equity_peak > 0 else 0.0)
        if drawdown > 0.12:
            size_scale *= 0.5
        elif drawdown > 0.07:
            size_scale *= 0.75

        orders = []
        # Exits first: trend break, negative momentum, or a 6% give-back
        # from the highest close seen since entry (trailing stop).
        for symbol in sorted(self.positions):
            closes = self.closes[symbol]
            if closes:
                self.peaks[symbol] = max(self.peaks.get(symbol, closes[-1]),
                                         closes[-1])
            value = scores.get(symbol)
            if value is None or not closes:
                continue
            peak = self.peaks.get(symbol, closes[-1])
            trailing_break = peak > 0 and closes[-1] < peak * 0.94
            if value < EXIT_SCORE or trailing_break \
                    or not trend_ok(closes):
                orders.append({
                    "side": "sell",
                    "client_id": self.next_client_id(),
                    "symbol": symbol,
                    "qty": str(self.positions[symbol]["qty"]),
                    "max_slippage_bps": self.slippage_bps(symbol),
                })
                self.peaks.pop(symbol, None)
                self.cooldown_until[symbol] = self.seq + 3

        exiting = {order["symbol"] for order in orders}
        held = [s for s in self.positions if s not in exiting]
        ranked = sorted(
            (s for s in scores
             if s not in self.positions
             and self.seq >= self.cooldown_until.get(s, 0)
             and scores[s] > entry_bar
             and trend_ok(self.closes[s])),
            key=lambda s: (-scores[s], s),
        )
        slots = min(MAX_HOLDINGS, int(self.caps["max_open_positions"])) - len(held)
        min_notional = int(self.fees["min_notional_quote_units"])
        budget = self.cash

        def buy(symbol, want):
            """Append a buy capped by weight, cash and pool impact."""
            nonlocal budget
            spend = min(want, self.weight_room(symbol), budget)
            cap = self.impact_cap(symbol)
            if cap is not None:
                spend = min(spend, cap)
            if spend < max(min_notional, 1):
                return False
            orders.append({
                "side": "buy",
                "client_id": self.next_client_id(),
                "symbol": symbol,
                "notional_quote_units": str(spend),
                "max_slippage_bps": self.slippage_bps(symbol),
            })
            budget -= spend
            return True

        # New entries, sized in proportion to conviction (score), so the
        # strongest trend carries the most weight within the caps.
        for symbol in ranked[:max(0, slots)]:
            conviction = max(0.7, min(1.15, 0.75 + 4.0 * scores[symbol]))
            target = int(TARGET_WEIGHT_BPS * size_scale * conviction) \
                * self.equity // 10000
            buy(symbol, target)
        # Top up a still-strong holding that sits far below target (for
        # example after an impact-capped first fill), with wide hysteresis
        # so the bot is not paying fees to rebalance every bar.
        for symbol in sorted(held):
            value = scores.get(symbol)
            if value is None or value <= entry_bar * 1.5:
                continue
            target = int(TARGET_WEIGHT_BPS * size_scale) \
                * self.equity // 10000
            held_value = self.position_value(symbol)
            if held_value < target * 0.6:
                buy(symbol, target - held_value)
        orders = orders[:int(self.caps["max_orders_per_bar"])]
        self.orders_placed += len(orders)
        return orders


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
