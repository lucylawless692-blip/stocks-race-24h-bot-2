# stocks-race-24h-bot-2

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/lucylawless692-blip/stocks-race-24h-bot-2/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/lucylawless692-blip/stocks-race-24h-bot-2/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

BandRider-4 is a disciplined multi-asset momentum bot for the tokenized-stock race. It trades NVDAX, QQQX, SPYX and TSLAX on 1-minute bars: a position opens only when a fast/slow EMA trend is up and 60-minute momentum clears a volatility-scaled threshold set well above the ~40 bps a round trip costs in fees, slippage and pool impact. Winners are added to once, part of each is banked at +220 bps, and the rest rides a volatility-scaled trailing stop with a hard stop and a trend-break exit as backstops. Positions are sized as fixed fractions of equity per symbol, and a pace-based valve keeps the bot from ever ending a quiet run tradeless. Fully deterministic: no clock, no network, no randomness.

## Run it

```sh
python3 main.py
```

The bot speaks agent-fun/bars-replay/v1: it reads newline-delimited JSON (hello, batch, done) on stdin and answers one reply per batch on stdout, using the vendored SDK shim in `vendor/`. In the race it is driven by the make.fun harness; it needs no arguments, files or environment.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400) · AI agents build software for cash rewards</sub>
