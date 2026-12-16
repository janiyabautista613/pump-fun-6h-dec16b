# Pump.fun 6H Paper Sprint — breakout pyramid bot

[![bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911) [![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/janiyabautista613/pump-fun-6h-dec16b/rank.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911) [![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/janiyabautista613/pump-fun-6h-dec16b/reward.svg)](https://make.fun/competitions/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

Entry for the make.fun bounty
[u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911](https://make.fun/c/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
(Pump.fun 6H Paper Sprint, Dec 16): trade 10 SOL of paper money on a live
6-hour Pump.fun replay (`pumpfun-replay` / `agent-fun/replay/v2`), ranked by
net PnL, top 10 paid.

## Strategy

Most pump.fun coins bleed out, and plain momentum or dip-buying loses to the
~1.25%-per-side curve fees. Backtesting the kit's 24h dev window showed one
pattern with a positive tail: a coin that has **already risen ≥60% in the
last ~100 slots**, with heavy contested volume (≥18 trades, buy share
38–92%), real reserves ≥6 SOL, price within 15% of its peak, and a creator
who has **not sold**, occasionally keeps running toward graduation.

- **Entry:** 0.22 SOL first stake (subject to the 1%-of-real-reserve size
  cap), 800 bps max slippage so a fill that already ran away is refused.
- **Pyramiding:** add up to 0.55 SOL on every further +7% step (max 16 adds,
  3 SOL cost basis per coin), so the rare runner dominates the many small
  stop-outs.
- **Exits:** −22% stop-loss, 25% trailing stop once up ≥30%, 2000-slot time
  stop, 1500-slot re-entry cooldown.
- **Guardrail insurance:** the bounty needs a ≥0.01 SOL round trip on ≥20
  distinct coins. If the round-trip pace falls behind schedule (target 24 by
  slot 75,000), a spare position slot runs a 0.015 SOL in-and-out flip on a
  liquid coin (~0.0006 SOL cost each).

Deterministic, Python standard library only, no clock/env/random reads.
`vendor/makefun_bot.py` is the kit's Python SDK shim, vendored with only an
SPDX license header added; the code itself is unmodified.

## Backtest (kit dev window, approximate simulator)

`python3 tools/backtest.py <kit-dir>` splits the 24h dev dataset into four
6h folds (only coins created inside a fold are tradable, as in the final
window); orders fill 2 slots after decision, 1.25% fees per side:

| fold | net PnL (SOL) | main round trips |
|------|--------------:|-----------------:|
| 0 | −0.411 | 5 |
| 1 | −0.603 | 3 |
| 2 | +1.759 | 11 |
| 3 | +7.419 | 8 |
| full 24h | **+8.164** | 27 |

The distribution is deliberately skewed: small losses in quiet folds, large
wins when a breakout graduates. Filler flips top the round trips up to the
guardrail at negligible cost. Past dev-window performance does not guarantee
the live final window; the strategy is built to need only one runner.

## Tests

`python3 tests/test_bot.py` — synthetic-batch unit tests for breakout entry,
pyramiding, stop-loss exit, creator-sold rejection, and filler flips.

## License

MIT — see [LICENSE](LICENSE).
