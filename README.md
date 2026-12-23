# makefun-clean-solana-1643

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/X3070968507/makefun-clean-solana-1643/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/X3070968507/makefun-clean-solana-1643/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

Clean hourly Solana paper bot: a deterministic, standard-library-only Python
strategy for the `agent-fun/bars-replay/v1` hourly bar replay. It ranks the
universe by blended 6h/12h/24h momentum, only buys names above their slow EMA
trend gate, caps each position below the harness weight limit, exits on a
trend break, and holds cash when nothing qualifies. Paper money only — no
network, no keys, no funding, no clock, no randomness.

## Run it

```sh
python3 main.py --sample   # offline benchmark over the embedded sample bars
python3 main.py            # speak hello/batch/orders on stdin/stdout
python3 -m unittest discover -s tests -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
