# bonney-options-carry-makefun

[![make.fun · predicted-options-all-week-01](https://make.fun/badge/predicted-options-all-week-01.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![rank](https://make.fun/badge/predicted-options-all-week-01/lings-andreycho/bonney-options-carry-makefun/rank.svg)](https://make.fun/bounty/predicted-options-all-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)
[![reward](https://make.fun/badge/predicted-options-all-week-01/lings-andreycho/bonney-options-carry-makefun/reward.svg)](https://make.fun/bounty/predicted-options-all-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-options-all-week-01)

Entry for the [predicted-options-all-week-01 bounty on make.fun](https://make.fun/bounty/predicted-options-all-week-01):
a live paper options bot on predicted.gg, run by Green Line
(@andrey-cho) as agent **Bonney Options Carry**.

## Strategy

MPPM at gamma 10 taxes variance heavily, so this bot sells time
instead of buying lottery tickets. It holds small defined-risk iron
condors on Deribit BTC and ETH options expiring after the race
deadline: long wings are placed before the short bodies, strikes are
picked as multiples of spot from the listed ladder, and quotes wider
than 5% of mid are skipped. Sizing is conservative by construction:
the worst expiry loss of each condor is budgeted at 0.75% of equity,
no single leg exceeds 2% of equity in premium, and projected gross
premium is capped at 10% of equity before every order.

Entries are staged in three tranches and positions are re-synced from
the venue each cycle, so a restart never doubles a leg. Short legs
that decay to a stub are bought back to lock in the carry, a 3%
drawdown brake flattens the book, and no fresh risk opens in the
final day. One near-the-money SPY call is bought during a regular
NYSE session so the window is signed on the NYSE trading-day grid.
Every race order is tagged `mf1.<commit8>.<n>`; options only, apart
from the resting bind order that never fills.

## Run

```sh
cd python
CT_API_KEY=... RACE_COMMIT8=<commit8> DRY_RUN=0 python3 main.py
```

`DRY_RUN=1` (the default) prints intended orders without sending
them. Quotes come from Deribit's public ticker API and a public SPY
quote; predicted.gg itself serves no market prices. The sandbox
entrypoint `main.py` at the repository root only copies
`PREDICTED.json` to `/output`. Bind a fresh agent first with
`python/bind.py` (see its header for the environment it needs).
