"""Washout dip rotation for Solana hourly bars (agent-fun/bars-replay/v1).

Two-tier, cash-default dip buying over seven Solana-ecosystem symbols:

* Deep tier -- a genuine washout (down >= 3.5% over 8 bars or >= 5.5% over
  24 bars) is bought toward a 24.5% of equity target, staged: 85% of the
  target immediately, the remaining 15% only as an average-down add if
  price falls a further 1.8% below the entry close while still washed out.
* Shallow/calm tier -- a milder dip (down >= 2.5% over 6 bars) whose last
  bar was not down is bought at 18% of equity in a single order, with
  tighter exits.

Each tier has its own hard stop, take-profit, armed trailing stop and time
stop, all measured versus cost; every exit starts a 4-bar cooldown for that
symbol. At most 6 positions, 95% total exposure, 24.5% per name; buys are
budgeted from cash on hand (sell proceeds never fund same-bar buys). An
activity floor tops up order count on a quiet tape.

Deterministic, standard library only: no clock, no environment, no random.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- sizing / risk constants -------------------------------------------------
MIN_ORDER = 10_000_000          # $10 in quote units (6 decimals)
MAX_ORDERS = 16                 # protocol cap per bar
MAX_POSITIONS = 6
EXPOSURE_CAP = 0.95             # total held + new buys, fraction of equity
PER_NAME_CAP = 0.245            # per-symbol cap, fraction of equity
CASH_BUDGET_FRAC = 0.995        # spend at most this fraction of cash per bar

DEEP_TARGET = 0.245             # deep-tier target weight
DEEP_FIRST = 0.85 * 0.245       # first staged buy, fraction of equity
DEEP_ADD = 0.245 * 0.15         # average-down add, fraction of equity
SHALLOW_SIZE = 0.18             # shallow-tier single buy, fraction of equity
ADD_DROP = 0.018                # add only if close < entry_px * (1 - this)

MIN_HIST = 8                    # closes of history required to be a candidate
COOLDOWN_BARS = 4               # no re-entry while t <= exit_t + this

ACTIVITY_START_T = 34           # activity floor arms at this tradable bar
ACTIVITY_MIN_ORDERS = 12        # ...if fewer orders than this sent so far
ACTIVITY_SIZE = 0.06            # floor buy size, fraction of equity

# Per-tier exit rules, all versus cost except the trailing stop, which is
# versus the peak close since entry and only arms once the peak is `arm`
# above the entry close. `hold` is a time stop in bars since the entry
# decision bar.
TIERS = {
    "deep": {"stop": -0.045, "take_profit": 0.033, "trail": 0.026,
             "arm": 0.018, "hold": 30},
    "shal": {"stop": -0.03, "take_profit": 0.025, "trail": 0.018,
             "arm": 0.01, "hold": 18},
}

# --- mutable bot state (module level; one process per run) -------------------
_history = {}       # symbol -> list of closes (floats), warmup included
_track = {}         # symbol -> {entry_t, entry_px, peak, kind, stage_done}
_cooldown = {}      # symbol -> last bar index (inclusive) with no re-entry
_tradable_seen = 0  # non-warmup batches seen; bar index t = this - 1
_orders_sent = 0    # total orders returned so far


def _features(closes):
    """Trailing returns r_h and drawdowns dd_h from the close history."""
    last = closes[-1]
    feats = {}
    for h in (1, 6, 8, 24):
        base = closes[-1 - h] if len(closes) > h else closes[0]
        feats["r%d" % h] = last / base - 1.0
    for h in (8, 24):
        feats["dd%d" % h] = last / max(closes[-h:]) - 1.0
    return feats


def _is_deep(feats):
    """Deep washout signal: -3.5% over 8 bars or -5.5% over 24 bars."""
    return feats["r8"] <= -0.035 or feats["r24"] <= -0.055


def _buy(symbol, amount):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": amount,
        "max_slippage_bps": 10000,
    }


def _sell(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": 10000,
    }


def on_batch(state, batch):
    global _tradable_seen, _orders_sent

    # Universe: the symbols the harness says exist (dict keys or a sequence),
    # falling back to whatever has a latest bar.
    raw_symbols = getattr(state, "symbols", None)
    if isinstance(raw_symbols, dict):
        symbols = list(raw_symbols.keys())
    elif raw_symbols:
        symbols = list(raw_symbols)
    else:
        symbols = list(state.latest.keys())

    # Record closes every batch, warmup included, so signals are warm by the
    # first tradable bar.
    closes_now = {}
    for symbol in symbols:
        bar = state.latest.get(symbol)
        if bar is None:
            continue
        close = float(bar["c"])
        closes_now[symbol] = close
        _history.setdefault(symbol, []).append(close)

    if state.warming_up:
        return []

    _tradable_seen += 1
    t = _tradable_seen - 1  # first tradable bar is t=0, any warmup length
    equity = state.equity
    cash = state.cash
    positions = state.positions

    # Drop tracking for symbols no longer held (exit filled, or a buy that
    # never filled); the entry bar itself is exempt so a just-placed buy
    # keeps its tracking until it can appear in positions.
    for symbol in list(_track):
        if symbol not in positions and _track[symbol]["entry_t"] < t:
            del _track[symbol]

    # Peak close since entry, for the trailing stop.
    for symbol, track in _track.items():
        if symbol in positions and symbol in closes_now:
            if closes_now[symbol] > track["peak"]:
                track["peak"] = closes_now[symbol]

    feats = {
        symbol: _features(_history[symbol])
        for symbol in symbols
        if symbol in closes_now and len(_history.get(symbol, ())) >= MIN_HIST
    }

    # --- exits ---------------------------------------------------------------
    sells = []
    selling = set()
    for symbol in sorted(positions):
        holding = positions[symbol]
        qty = holding.qty
        cost = holding.cost
        track = _track.get(symbol)
        if track is None:
            # Held but untracked (should not happen): adopt deep-tier exits
            # anchored at the current close rather than holding blind.
            close = closes_now.get(symbol, 0.0)
            track = {
                "entry_t": t,
                "entry_px": close,
                "peak": close,
                "kind": "deep",
                "stage_done": True,
            }
            _track[symbol] = track
        if qty <= 0 or cost <= 0:
            continue
        gain = state.value(symbol, qty) / cost - 1.0
        close = closes_now.get(symbol)
        rules = TIERS[track["kind"]]
        trailing_hit = (
            close is not None
            and track["entry_px"] > 0
            and close < track["peak"] * (1.0 - rules["trail"])
            and track["peak"] / track["entry_px"] - 1.0 > rules["arm"]
        )
        if (
            gain < rules["stop"]
            or gain > rules["take_profit"]
            or trailing_hit
            or t - track["entry_t"] >= rules["hold"]
        ):
            sells.append(_sell(symbol, qty))
            selling.add(symbol)
            _cooldown[symbol] = t + COOLDOWN_BARS
            # Tracking is left in place: it is cleared above once the symbol
            # leaves positions, and if the sell is rejected the exit simply
            # re-triggers next bar.

    # --- entry / add candidates ----------------------------------------------
    # (sort_key, symbol, kind, size_frac_of_equity, is_add); deepest first.
    candidates = []
    for symbol, f in feats.items():
        deep = _is_deep(f)
        if symbol in positions:
            track = _track.get(symbol)
            if symbol in selling or track is None:
                continue
            if (
                track["kind"] == "deep"
                and not track["stage_done"]
                and deep
                and closes_now[symbol] < track["entry_px"] * (1.0 - ADD_DROP)
            ):
                candidates.append(
                    (min(f["dd8"], f["dd24"]), symbol, "deep", DEEP_ADD, True)
                )
        else:
            if t <= _cooldown.get(symbol, -1):
                continue
            if deep:
                candidates.append(
                    (min(f["dd8"] * 1.2, f["dd24"]), symbol, "deep", DEEP_FIRST, False)
                )
            elif f["r6"] <= -0.025 and f["r1"] >= 0.0:
                candidates.append(
                    (min(f["dd8"] * 1.2, f["dd24"]), symbol, "shal", SHALLOW_SIZE, False)
                )
    candidates.sort(key=lambda cand: (cand[0], cand[1]))

    # --- size and place buys ---------------------------------------------------
    buys = []
    bought = set()
    budget = int(cash * CASH_BUDGET_FRAC)  # sells do not add to this
    spent = 0
    exposure_used = sum(
        state.value(symbol, positions[symbol].qty)
        for symbol in positions
        if symbol not in selling
    )
    n_positions = len(positions) - len(selling)

    for _key, symbol, kind, size_frac, is_add in candidates:
        if not is_add and n_positions >= MAX_POSITIONS:
            continue
        held_value = (
            state.value(symbol, positions[symbol].qty) if symbol in positions else 0
        )
        amount = int(
            min(
                size_frac * equity,
                budget - spent,
                EXPOSURE_CAP * equity - exposure_used,
                PER_NAME_CAP * equity - held_value,
            )
        )
        if amount < MIN_ORDER:
            continue
        buys.append(_buy(symbol, amount))
        bought.add(symbol)
        spent += amount
        exposure_used += amount
        if is_add:
            _track[symbol]["stage_done"] = True
        else:
            n_positions += 1
            _track[symbol] = {
                "entry_t": t,
                "entry_px": closes_now[symbol],
                "peak": closes_now[symbol],
                "kind": kind,
                "stage_done": kind != "deep",
            }

    # --- activity floor --------------------------------------------------------
    # Quiet tape: from bar 34, every 4th bar, if fewer than 12 orders have
    # gone out in total, buy the deepest current dip in small size (tracked
    # as deep tier) so the trade-count guardrail is met with margin.
    if (
        t >= ACTIVITY_START_T
        and _orders_sent + len(sells) + len(buys) < ACTIVITY_MIN_ORDERS
        and t % 4 == 0
        and n_positions < MAX_POSITIONS
    ):
        pool = [
            symbol
            for symbol in feats
            if symbol not in positions
            and symbol not in bought
            and t > _cooldown.get(symbol, -1)
        ]
        if pool:
            symbol = min(
                pool,
                key=lambda s: (min(feats[s]["dd8"], feats[s]["dd24"]), s),
            )
            amount = int(
                min(
                    ACTIVITY_SIZE * equity,
                    budget - spent,
                    EXPOSURE_CAP * equity - exposure_used,
                    PER_NAME_CAP * equity,
                )
            )
            if amount >= MIN_ORDER:
                buys.append(_buy(symbol, amount))
                bought.add(symbol)
                spent += amount
                exposure_used += amount
                n_positions += 1
                _track[symbol] = {
                    "entry_t": t,
                    "entry_px": closes_now[symbol],
                    "peak": closes_now[symbol],
                    "kind": "deep",
                    "stage_done": False,
                }

    orders = (sells + buys)[:MAX_ORDERS]
    _orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
