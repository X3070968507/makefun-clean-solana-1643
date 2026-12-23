import io
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import main as bot_module


def hello(symbols=("SOL", "WIF")):
    return {
        "type": "hello",
        "protocol": "agent-fun/bars-replay/v1",
        "seed": "7",
        "symbols": [
            {"symbol": s, "mint": "So11111111111111111111111111111111111111112",
             "price_scale": 6, "qty_scale": 6}
            for s in symbols
        ],
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": "10000000000"},
        "bar_interval": "1h",
        "first_close_ms": 0,
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 2500, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }


def batch(seq, prices, positions=(), cash="10000000000"):
    return {
        "type": "batch", "seq": seq, "t": seq * 3600000,
        "bars": [
            {"symbol": s, "t": seq * 3600000, "o": str(p), "h": str(p),
             "l": str(p), "c": str(p), "v": None,
             "o_depth": ["100000000000"], "c_depth": ["100000000000"]}
            for s, p in prices.items()
        ],
        "fills": [],
        "account": {"cash_quote_units": cash,
                    "positions": list(positions),
                    "equity_quote_units": "10000000000"},
    }


class StrategyTest(unittest.TestCase):
    def test_sample_benchmark_is_deterministic(self):
        first = bot_module.sample_benchmark()
        self.assertEqual(first, bot_module.sample_benchmark())
        self.assertTrue(first["SOL"]["trend_ok"])
        self.assertFalse(first["WIF"]["trend_ok"])

    def test_uptrend_buys_downtrend_waits(self):
        bot = bot_module.Bot(hello())
        orders = []
        for seq in range(27):
            sol = int(bot_module.SAMPLE_BARS["SOL"][seq] * 1_000_000)
            wif = int(bot_module.SAMPLE_BARS["WIF"][seq] * 1_000_000)
            orders = bot.on_batch(batch(seq, {"SOL": sol, "WIF": wif}))
        buys = [o for o in orders if o["side"] == "buy"]
        # Once history is warm the rising name is bought, the falling one not.
        bot2 = bot_module.Bot(hello())
        seen = []
        for seq in range(27):
            sol = int(bot_module.SAMPLE_BARS["SOL"][seq] * 1_000_000)
            wif = int(bot_module.SAMPLE_BARS["WIF"][seq] * 1_000_000)
            seen += bot2.on_batch(batch(seq, {"SOL": sol, "WIF": wif}))
        self.assertTrue(any(o["symbol"] == "SOL" for o in seen))
        self.assertFalse(any(o["symbol"] == "WIF" for o in seen))
        self.assertTrue(all(int(o["notional_quote_units"]) <= 2_500_000_000
                            for o in seen if o["side"] == "buy"))

    def test_impact_cap_shrinks_thin_pool_orders(self):
        bot = bot_module.Bot(hello())
        thin = batch(0, {"SOL": 150_000_000, "WIF": 2_000_000})
        thin["bars"][0]["c_depth"] = ["1000000000"]  # $1k pool depth
        bot.on_batch(thin)
        cap = bot.impact_cap("SOL")
        self.assertIsNotNone(cap)
        self.assertLess(cap, 10_000_000)  # well under a full-size order

    def test_protocol_round_trip(self):
        lines = [json.dumps(hello())]
        for seq in range(3):
            lines.append(json.dumps(batch(seq, {"SOL": 150_000_000,
                                                "WIF": 2_000_000})))
        lines.append(json.dumps({
            "type": "done", "seq": 3, "reason": "end_of_data",
            "account": {"cash_quote_units": "10000000000", "positions": [],
                        "equity_quote_units": "10000000000"}}))
        out = io.StringIO()
        self.assertEqual(bot_module.run(io.StringIO("\n".join(lines)), out), 0)
        replies = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["seq"] for r in replies], [0, 1, 2])
        self.assertTrue(all(r["type"] == "reply" for r in replies))


if __name__ == "__main__":
    unittest.main()
