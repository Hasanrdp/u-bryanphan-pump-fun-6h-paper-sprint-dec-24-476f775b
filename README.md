# Graduation-Lane Paper Bot — Pump.fun 6H Paper Sprint (Dec 24)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/Hasanrdp/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/Hasanrdp/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-24-476f775b)

A deterministic paper-trading bot for make.fun's `pumpfun-replay` harness
(`agent-fun/replay/v2`), written in Python against the vendored SDK shim in
`vendor/makefun_bot.py`. Entry point: `main.py`.

## Strategy

Offline analysis of the dev window plus a local replay simulator (2-slot
latency, curve fees, price impact, order caps) drove the design. Most
pump.fun coins die: dip-buying signals had deeply negative median forward
returns, and every form of adding to a position (ratio rungs, reserve
rungs, dip ladders) lost heavily in simulation, because a rug gaps through
the stop exactly when size is largest.

- **Graduation lane (only lane):** a coin already deep in its bonding curve
  (52–84 SOL real reserve, near the ~85 SOL completion), at least 50
  distinct non-creator buyers, holding within 10% of its peak while recent
  buy flow beats sell flow. One cap-sized entry (0.85 SOL max), no adds,
  one entry per coin.
- **Exits:** −10% hard stop, full take-profit at +35% (partial banks left
  the remainder to rug in testing), a trailing backstop at 80% of the
  post-entry peak, and a time stop that recycles slots. Sells accept any
  price — a slippage-capped sell reject-loops through a rug to zero.
- **Quota lane:** late in the window, tiny 0.03 SOL probes on crowded coins
  if the 20-coin round-trip guardrail is still short.

## Local validation

Dev-window `grade-local` (process driver): net PnL −0.193 SOL over 36
coins / 72 fills, win rate 33%, max drawdown 8.6%, guardrails met
(36 round trips ≥ 0.01 SOL, drawdown well under 50%), reproduced byte for
byte on regrade. The final window is fresh data, so this is a sanity
check on behaviour and guardrails, not a forecast.

## License

MIT — see `LICENSE`.
