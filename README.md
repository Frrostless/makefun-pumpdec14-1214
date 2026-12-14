# Pump.fun 6H Paper Sprint (Dec 14)

[![make.fun](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Frrostless/makefun-pumpdec14-1214/rank.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2/Frrostless/makefun-pumpdec14-1214/reward.svg)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2)

Entry for the make.fun bounty [Pump.fun 6H Paper Sprint (Dec 14)](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-14-0391a3c2): a deterministic paper-trading bot for the `pumpfun-replay/v2` harness. Paper money only.

Strategy: depth-capped confirmed momentum. Small fixed tranches (0.04 SOL,
at most three per coin, 1.2 SOL total exposure of the 10 SOL bankroll),
entries only on accelerating multi-buyer inflow near the window high, and
exits on creator sells, flow fade, a tight -12% stop, a trailing stop once
in profit, a half sale at +50%, and a time stop. A hard 5% portfolio
drawdown budget stops new risk, and small guardrail probes keep the
round-trip coin count ahead of pace. No clock, no randomness, no network:
the same tape always produces the same orders.
