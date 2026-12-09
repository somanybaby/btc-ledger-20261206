# Strategy

The score is `final BTC × (1 − worst drawdown)` over 288 fifteen-minute steps, with
the drawdown read off the step-close equity curve. That formula punishes a deep dip
exactly as much as it rewards the same percentage gained, so this bot is built
defence-first: it only risks BTC on confirmed uptrends, caps every position, gets
out slowly but surely when a trend breaks, and has two independent crash guards.

## What it trades on

Per asset (ETH, SOL, RAY, all quoted in BTC) it keeps the close history and two
exponential moving averages (2h and 12h) plus two momentum readings (6h for
entries, 12h for exits). All signal math is floating point over the closes; all
money math is exact integer pBTC, mirroring the official ledger.

## Entries (strict, fast to arm)

An asset is bought only when all three agree:

- 6h momentum above **+2.0%**,
- the 2h EMA above the 12h EMA,
- the close above the 12h EMA.

The buy sizes the position to **34% of total holdings** (a percent of holdings is
the protocol's own unit, so sizing is one `buy` at that pct). Entries are blocked
during the first 24 steps (6h warm-up), during a brake cooldown, in the last 12
steps of the window, and for 4 steps after the asset's last exit.

## Exits (slow, hard to shake)

A position is sold in full only when the trend itself breaks:

- 12h momentum below **−1.8%**, or
- the close under the 12h EMA by more than **0.3%**,

and only after an 8-step minimum hold. A single bad candle therefore never closes
a position; the mid-trend pullbacks that whipsaw faster systems are ridden out.

## Guards

- **Trailing stop**: a close 3.5% under the highest close since entry sells at
  once, minimum hold or not.
- **Drawdown brake**: the bot runs an exact replica of the official ledger
  (balances, quantities, pending fills), so at every step close it knows the true
  equity curve. If equity falls **3.0%** under its peak while anything is held, it
  liquidates everything at each asset's next line and cools down for 48 steps. A
  second brake parks the bot in BTC for the rest of the window.
- **Rescue trade**: an entry with no filled trade ranks below every entry that
  traded. If nothing has filled by step 180, the bot buys 20% of whichever asset
  has the best 6h momentum (provided it is not clearly falling), purely to be a
  trading entry; the position then follows the normal exit rules.

## Why it should travel to the final window

Nothing in the bot is fitted to the practice window's prices: no dates, no price
levels, no per-asset switches — the same thresholds face any 288-step window.
On the practice window it scores 1.0343 (final 1.0550 BTC, drawdown 1.96%); on a
geometrically mirrored copy of that window (the same path inverted into a
downtrend) it scores 0.9621 with a 1.96% worst drawdown, where a buy-and-hold of
the same assets scores about 0.82. It gives up a little of a clean uptrend to
avoid ever riding a downtrend.
