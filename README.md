# Washout-and-Regime Basket — Solana Hourly Bars

![make.fun bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)
![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/qingwaUU/solana-hourly-0751-dec16/rank.svg)
![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/qingwaUU/solana-hourly-0751-dec16/reward.svg)

Entry for the make.fun bounty
[Free Solana Hourly Bars Sprint: 72h Net PnL (10 Paid Places)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972):
a Python bot for the `agent-fun/bars-replay/v1` protocol that trades seven
Solana hourly-bar symbols (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF)
against USDC over a 72-hour forward window, scored on net PnL versus the house
buy-and-hold baseline.

## Strategy

The seven symbols are essentially one correlated beta at different
volatilities, so the bot's edge is mostly *how much* beta to hold and *which*
names are washed out versus extended:

1. **Anchor core.** On the first tradable bar it buys an equal-weight basket
   with 55% of capital — close enough to buy-and-hold that a strong up-window
   is not missed while signals form, with dry powder left for the tilt.
2. **Regime gate.** Every 18 bars a market-trend signal (median 6/12/24-bar
   returns plus breadth) sets target exposure: 90% hot, 35% neutral, 15%
   cold. A deep washout that has stopped falling (median 24-bar return below
   −6%, median 3-bar return stabilising) overrides cold back up to 70% — the
   bounce sleeve. A 5% portfolio drawdown brakes exposure to the cold level.
3. **Dip tilt.** Within the basket (top 5 names), score favours names trading
   below their 24-bar mean (negative z-score) that have stopped falling,
   penalises extended names (z > 1.6), and weights by score rank and inverse
   volatility, capped at the 25% per-symbol limit.
4. **Risk exits.** A 14% hard stop versus cost and a 16% trailing stop per
   position, with a 16-bar cooldown before a stopped name can re-enter.
5. **Fee discipline.** Rebalances are slow (18 bars) with an 8%-of-equity
   no-trade band; sell proceeds are redeployed on the next bar (they cannot
   fund same-reply buys). An activity floor guarantees the 8-trade guardrail.

Deterministic, standard library only, no network, no clock, no randomness.
`vendor/makefun_bars.py` is the kit's Python protocol shim, vendored as its
docstring instructs.

## Local test results

Simulated locally on the kit's frozen dev window (136 hourly bars, $10,000
capital, 10 bps fee + 5 bps slippage + pool-depth impact, next-bar-open
fills), against an equal-weight buy-and-hold on the same terms:

| Window | Bot net PnL | Buy-and-hold | Trades |
| --- | ---: | ---: | ---: |
| Dev, full 136 bars (kit `grade-local`) | −$411 | −$869 | 15 |
| Dev, first 72 bars | −$373 | −$686 | 17 |
| Dev, first half (68) | −$359 | −$660 | — |
| Dev, second half (68) | −$129 | −$247 | — |
| Rolling 72-bar windows (17, step 4) | median excess +$134, win rate 71% | — | ~18 |
| Mirror image of dev (prices inverted) | +$968 full window | +$872 | 43 |

The dev window is a crash-then-bounce tape, so the honest reading is: the bot
loses far less than buy-and-hold when the market falls, stays invested enough
to capture most of an up-window, and does not depend on one lucky slice —
both halves and the median rolling window beat the baseline. Parameters came
from a coarse grid scored on rolling windows of both the dev tape and its
mirror, to avoid fitting a single direction.

## How to run

The grader runs the entrypoint directly:

```sh
python3 -P -s main.py   # speaks bars-replay/v1 JSON lines on stdin/stdout
```

To grade it locally with the competition kit:

```sh
node cli/makefun.mjs grade-local --kit <kit-dir> --bot <this-repo> --driver docker
```

## License

MIT — see [LICENSE](LICENSE).
