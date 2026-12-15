# Pump.fun 6H Paper Sprint (Dec 15)

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/kkker-yeran/makefun-pump-dec15/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/kkker-yeran/makefun-pump-dec15/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)


[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the
[Pump.fun 6H Paper Sprint (Dec 15): Free Entry, Top 10 Paid](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
competition on make.fun. It starts with 10 SOL of paper capital and trades
Pump.fun-style bonding-curve coins over a 6-hour window. Ranking is by net
PnL; the qualification guardrail requires round trips of at least 0.01 SOL
on at least 20 distinct coins and a max drawdown of at most 50%.

Python standard library only. No network, no wall clock, no randomness —
two runs on the same input produce identical action logs.

## Strategy

The bot tracks a per-coin tape (creation slot, creator, recent trades,
distinct non-creator buyers, whether the creator has sold) and curve
reserves from marks/events (price = virtual quote reserves / virtual token
reserves; close value estimated from the bonding-curve sell formula,
capped by real quote reserves).

- **Guardrail probes.** Tiny 0.012 SOL buys on liquid coins (real reserves
  large enough that the order fits the per-order bps-of-real-reserve cap),
  each coin used at most once for a probe, sold in the batch after the
  fill. Probes are paced to reach at least 24 distinct-coin round trips
  early in the window, clearing the 20-coin guardrail with margin.
- **Momentum entries.** Only confirmed momentum: coin age a few to ~25
  slots, real reserves ~10–80 SOL, at least 3 distinct non-creator buyers,
  positive recent net inflow, creator has not sold, and no single buyer
  dominating buy volume. Stakes are ~0.10–0.12 SOL, at most 5 open
  positions, total exposure capped at 0.8 SOL.
- **Exits.** Take profit at ~+22%, a trailing stop once a position is up
  ~12% or more, stop loss at ~-8%, a max-hold limit, immediate exit on a
  creator sell or a whale sell, and a full flatten near the end of the
  window (entries stop earlier). The bot respects the hello caps:
  `max_open_positions`, `max_order_bps_of_real_reserve`,
  `max_orders_per_batch`, and available cash.

## Protocol

NDJSON over stdin/stdout:

- Input `{"type":"hello","caps":{...},"fees":{...},"capital":{"lamports":"10000000000"}}`
- Input batches `{"type":"batch","seq":N,"slot":S,"fills":[...],"account":{...},"marks":[...],"events":[...]}`
- Input `{"type":"done"}` ends the run.
- Output, one line per batch:
  `{"type":"reply","seq":N,"orders":[...]}` where each order is a buy
  (`quote_lamports`) or a sell (`token_amount`), amounts as strings, with
  `max_slippage_bps`.

## Run

```sh
python3 main.py < input.ndjson > replies.ndjson
```

Example input:

```json
{"type":"hello","caps":{"max_open_positions":5,"max_order_bps_of_real_reserve":100,"max_orders_per_batch":16},"fees":{"base_fee_lamports":5000,"priority_fee_lamports":100000},"capital":{"lamports":"10000000000"}}
{"type":"batch","seq":1,"slot":1000,"fills":[],"account":{"cash_lamports":"10000000000","positions":[]},"marks":[],"events":[]}
{"type":"done"}
```

## License

MIT — see [LICENSE](LICENSE).
