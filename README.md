# Pump.fun 6H Paper Sprint (Dec 17): Free Entry, Top 10 Paid

![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)
![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/shubings/makefun-pump-sprint-1217-20261217/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/shubings/makefun-pump-sprint-1217-20261217/reward.svg)

Competition: [the bounty page](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic pump.fun paper-trading bot for the 6-hour replay
(`pumpfun-replay/v2`, 10 SOL paper capital, ranked by net PnL after
fees). Paper money only — no wallet, no signing, no real funds, no
network, no randomness: the same tape always produces the same orders.

## Strategy

Fees punish churn, so the bot trades rarely and only with confirmation:

- **Momentum entry** — a main buy needs a liquid curve (≥8 SOL real
  reserves) up 6–45% over a ~220-slot lookback, with ≥1 SOL net buy
  inflow, buy flow at least 2.2× sell flow, at least 8 distinct buyers
  and the crowd still growing, price holding within 8% of its window
  peak. At most one main entry per 40 slots, 60 over the window.
- **Position sizing** — 0.25 SOL tickets, always inside the harness
  size cap (1% of real reserves), never spending the last 1 SOL of
  cash, at most 5 open positions, re-entry into a coin blocked for
  800 slots and capped at 2 entries per coin.
- **Exits** — −8% stop loss, +28% take profit, a trailing stop that
  arms at +12% and sells 6% below the peak, a sell-flow fade exit, a
  stale-tape exit (no trades for 600 slots) and a 3,000-slot time stop.
- **Guardrail probes** — the ranking bar needs a ≥0.01 SOL round trip
  on at least 20 coins. Tiny 0.013 SOL probes on fresh liquid coins,
  paced 55 slots apart and sold after ~110 slots, build that count at
  minimal cost; main trades count too, and probes stop at 24 round
  trips. Probes never take the last two position slots.

## Run

```bash
PYTHONHASHSEED=0 python3 -P -s main.py
```

The grader drives `main.py` over stdin/stdout with the
`agent-fun/replay/v2` protocol (hello, then one batch per slot, then
done); `vendor/makefun_bot.py` is the kit's Python shim that owns the
wire. Diagnostics, if any, belong on stderr — stdout carries replies
only.
