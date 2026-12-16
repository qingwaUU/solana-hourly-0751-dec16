# Washout Dip Rotation — Solana Hourly Bars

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

Cash is the default position — there is no anchor basket. The bot only buys
genuine washouts, at near-maximum size, and banks the bounce:

1. **Washout entry.** A symbol qualifies when it is down at least 3.5% over
   the trailing 8 bars or 5.5% over the trailing 24 bars. Qualifying names
   are ranked by drawdown depth and bought up to a 24.5% target weight
   (the per-symbol cap is 25%), at most 6 positions and 95% total exposure.
2. **Staged sizing.** 80% of the target is bought immediately; the remaining
   20% is added only if price falls a further 1.8% while still washed out —
   averaging down into a deeper washout, never chasing strength.
3. **Bounce exits.** Take profit at +3.3%, a 2.6% trailing stop armed after
   the position has been up 1.8%, a −4.5% hard stop versus cost, and a
   30-bar time stop that rotates stale capital back to cash. Each exit
   starts a 4-bar cooldown for that symbol.
4. **Cold start / warmup.** History is built from warmup bars when sent; on
   a cold start the bot waits 8 bars so the 8-bar washout signal is real
   before trading. Buys are budgeted from cash on hand (sell proceeds cannot
   fund same-reply buys) and respect the weight cap via `weight_room`.
5. **Activity floor.** If a quiet tape has produced fewer than 12 orders by
   bar 34, the bot buys the deepest dip in small size so the 8-trade
   guardrail is met with margin.

Deterministic, standard library only, no network, no clock, no randomness.
`vendor/makefun_bars.py` is the kit's Python protocol shim, vendored as its
docstring instructs.

## Local test results

Simulated locally on the kit's frozen dev window (136 hourly bars, $10,000
capital, 10 bps fee + 5 bps slippage + pool-depth impact, next-bar-open
fills), against an equal-weight buy-and-hold on the same terms. The
simulator first reproduced the previous version's dev result exactly
(−$410.75) before being used for this rebuild, and the kit's own
`grade-local` (process driver, `--worktree`) confirms the headline row:
net PnL +$838.08, 36 trades, max drawdown 3.70%, 0 rejected orders,
guardrails met, reproduced byte for byte across two executions. Trade
counts in the table include final flattening sells; the grader's count
excludes them.

| Window | Bot net PnL | Buy-and-hold | Trades |
| --- | ---: | ---: | ---: |
| Dev, full 136 bars | +$838 | −$869 | 39 |
| Dev, first 72 bars | +$756 | −$686 | 33 |
| Dev, first half (68) | +$759 | −$660 | 33 |
| Dev, second half (68) | +$13 | −$247 | 14 |
| Rolling 72-bar windows (17, step 4) | median excess +$298, mean +$361, win rate 71% | — | ~20 |
| Mirror image of dev (prices inverted), full | +$234 | +$872 | 26 |
| Mirror rolling 72-bar windows | median excess −$200, win rate 41% | — | — |

Max drawdown on the full dev window is 3.7%. Parameters are a plateau
centre, not the dev argmax: neighbouring settings (washout thresholds
±0.5–1pt, take-profit 2.8–3.8%, stop 4–5%, hold 24–36 bars, stage fraction
0.65–0.95) keep full-dev PnL roughly in the +$690 to +$900 range with
similar rolling-window medians, and the same settings were checked on
block-bootstrap resampled tapes (joint hourly returns, 160 paths of 72
bars, cold and warmup starts), where trade counts stayed at 13+ on every
path. The honest weakness is a straight uptrend: cash-default dip buying
lags buy-and-hold there, as the mirror-image rows show.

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
