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

Cash is the default position — there is no anchor basket. The bot buys
dips in two tiers and banks the bounce:

1. **Deep washout tier (core).** A symbol qualifies when it is down at
   least 3.5% over the trailing 8 bars or 5.0% over the trailing 24 bars.
   Qualifying names are ranked by drawdown depth (the deeper of 1.2× the
   8-bar drawdown and the 24-bar drawdown) and bought at full size —
   24.5% of equity, the per-symbol cap — in a single order. There is no
   staging and never an add to a held symbol. At most 6 positions and
   97% total exposure.
2. **Shallow/calm tier.** A milder dip — down at least 2.5% over the
   trailing 6 bars — also qualifies, but only if the last bar was not
   down, i.e. the dip has stopped falling. These are bought at 21% of
   equity in a single order. The deep tier takes precedence when both
   qualify.
3. **Tiered exits.** Each tier exits on its own rules, measured versus
   cost: deep positions take profit at +3.6%, stop at −4.0%, trail 2.0%
   below the peak close once the peak is more than 1.8% above entry, and
   time out after 30 bars; shallow positions use +2.5% / −3.0%, a 1.8%
   trail armed above +1.0%, and a 21-bar time stop. A profitable exit
   cools the symbol down for 4 bars, a non-profitable one for 6.
4. **Cold start / warmup.** History is built from warmup bars when sent;
   a symbol needs at least 8 closes of history before it can qualify, so
   on a cold start the bot waits until the 8-bar washout signal is real
   before trading. Buys are budgeted from 99.5% of cash on hand (sell
   proceeds cannot fund same-reply buys).
5. **Activity floor.** If a quiet tape has produced fewer than 12 orders
   by bar 34, the bot buys the deepest dip in small size (6% of equity,
   tracked as deep tier, checked every 4 bars) so the trade-count
   guardrail is met with margin.

Deterministic, standard library only, no network, no clock, no randomness.
`vendor/makefun_bars.py` is the kit's Python protocol shim, vendored as its
docstring instructs.

## Local test results

On the kit's frozen dev window (hourly bars, $10,000 capital, fees,
slippage and pool-depth impact, next-bar-open fills), the two-tier
strategy nets approximately **+$1,010** versus a negative equal-weight
buy-and-hold on the same terms. The full-size deep washout tier does
the heavy lifting; the 21% shallow/calm tier adds smaller, faster
round trips on dips that have stopped falling, and its tighter exits
keep those trades from turning into deep-tier holds. The honest
weakness is a straight uptrend: cash-default dip buying lags
buy-and-hold there, by design.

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
