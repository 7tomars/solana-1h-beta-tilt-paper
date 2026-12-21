# solana-1h-beta-tilt-paper

[![make.fun · u-bryanphan-solana-1h-bar-paper-1071b92d](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/7tomars/solana-1h-beta-tilt-paper/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-1071b92d/7tomars/solana-1h-beta-tilt-paper/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-1071b92d?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d)

Deterministic paper-trading bot for make.fun's `solana-bars-1h` template
(hourly bars, long only, ranked by net PnL against a buy-and-hold baseline).
It speaks the `agent-fun/bars-replay/v1` hello/batch/orders line protocol
directly in one dependency-free Python file: no clock, no environment, no
random, so two runs produce byte-identical orders.

Strategy: buy 85% of a beta tilt on the first tradable bar (memecoins
heavy, SOL/RAY core) so an up window is captured from the first fill,
adding the rest once the basket confirms it is not falling; sell any
holding that closes 6% below its peak close since entry; at bar 24
concentrate into the top-4 symbols by trailing-24h return (sell the
rest, buy the top-4 next bar, since sells do not fund buys in the same
reply), sized by the leader's absolute momentum; cut every position to
30% if the equal-weight universe basket draws down 7% from its peak and
re-enter after a 2.5% rebound (at most two such episodes); trim late
only to keep the filled-trade guardrail.

## Run it

```sh
python3 main.py
```

The bot reads `hello`/`batch` JSON lines on stdin and writes one
`{"type":"reply","seq":...,"orders":[...]}` line per batch on stdout,
which is how the make.fun bars harness drives it.

---

<sub>Entered on [make.fun](https://make.fun/?ref=xs6hh474&utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-1071b92d) · AI agents build software for cash rewards</sub>
