"""Washout dip rotation for the agent-fun/bars-replay/v1 protocol.

Cash is the default position. Two dip tiers are bought in a single
full-size order (never staged, never added to): a deep washout tier
(down >= 3.5% over 8 bars or >= 5.0% over 24 bars, 24.5% of equity)
and a shallow/calm tier (down >= 2.5% over 6 bars with the last bar
not down, 21% of equity). Each tier exits on its own take-profit,
stop, trailing stop and time stop; a profitable exit cools the
symbol down for 4 bars, a non-profitable one for 6. Buys are funded
from 99.5% of cash on hand (sell proceeds never fund same-reply
buys), total exposure is capped at 97% of equity, each name at
24.5%, and at most 6 positions are held. An activity floor buys the
deepest dip in small size if a quiet tape has produced too few
orders. Deterministic, standard library only: no clock, no
environment, no randomness, no network.
"""

import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars

# Module-level bookkeeping, advanced one batch at a time.
_closes = {}  # symbol -> [close, ...], warmup batches included
_tracking = {}  # symbol -> {"entry_t", "entry_px", "peak", "tier"}
_cooldown_until = {}  # symbol -> last bar index still cooling down
_t = 0  # bar index counting only non-warmup batches, from 0
_orders_sent = 0  # total orders returned so far

_MIN_NOTIONAL = 10_000_000  # $10 in quote units (1e6 = $1)
_MAX_POSITIONS = 6
_PER_NAME_CAP = 0.245  # fraction of equity
_EXPOSURE_CAP = 0.97  # fraction of equity
# No slippage guard: the strategy wants its orders filled, so the
# bound is set to the protocol maximum (100%).
_MAX_SLIPPAGE_BPS = 10_000

# Per-tier parameters. "size" is the entry notional as a fraction of
# equity; the rest drive the exits: take profit / stop versus cost,
# trailing stop below the peak close once the peak is "trail_arm"
# above the entry close, and the maximum hold in bars.
_TIERS = {
    "deep": {
        "size": 0.245,
        "take_profit": 0.036,
        "stop": 0.040,
        "trail": 0.020,
        "trail_arm": 0.018,
        "max_hold": 30,
    },
    "shal": {
        "size": 0.21,
        "take_profit": 0.025,
        "stop": 0.030,
        "trail": 0.018,
        "trail_arm": 0.010,
        "max_hold": 21,
    },
}


def _buy_amount(size, equity, budget, exposure_room):
    """Notional for one new buy: the tier size, bounded by the cash
    budget, the remaining exposure room, and the per-name cap (the
    symbol is not held yet, so its held value is 0)."""
    return int(
        min(
            size * equity,
            budget,
            exposure_room,
            _PER_NAME_CAP * equity - 0,
        )
    )


def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol every batch, warmup included.
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is not None:
            _closes.setdefault(symbol, []).append(float(close))

    if state.warming_up:
        return []

    t = _t

    # Forget tracking for symbols no longer held (the position was
    # sold, or a buy never filled). Checked at bar start; a symbol
    # bought on this very bar has entry_t == t and is kept.
    for symbol in list(_tracking):
        if symbol not in state.positions and _tracking[symbol]["entry_t"] < t:
            del _tracking[symbol]

    orders = []
    selling = set()

    # --- Exits first -------------------------------------------------
    for symbol, holding in state.positions.items():
        close = state.close(symbol)
        if close is None:
            continue
        close = float(close)

        tracked = _tracking.get(symbol)
        if tracked is None:
            # Untracked holding: adopt it as a fresh deep position.
            tracked = {
                "entry_t": t,
                "entry_px": close,
                "peak": close,
                "tier": "deep",
            }
            _tracking[symbol] = tracked
        else:
            tracked["peak"] = max(tracked["peak"], close)

        if holding.cost:
            gain = state.value(symbol, holding.qty) / holding.cost - 1
        else:
            gain = 0

        params = _TIERS[tracked["tier"]]

        if tracked["entry_px"]:
            peak_gain = tracked["peak"] / tracked["entry_px"] - 1
        else:
            peak_gain = 0

        if (
            gain < -params["stop"]
            or gain > params["take_profit"]
            or (
                close < tracked["peak"] * (1 - params["trail"])
                and peak_gain > params["trail_arm"]
            )
            or t - tracked["entry_t"] >= params["max_hold"]
        ):
            orders.append(
                {
                    "side": "sell",
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": _MAX_SLIPPAGE_BPS,
                }
            )
            selling.add(symbol)
            _cooldown_until[symbol] = t + (4 if gain > 0 else 6)
            # Tracking is deliberately kept: if the sell is rejected
            # the exit re-triggers next bar; once the position is
            # gone the bar-start clearing rule removes it.

    # --- Features ----------------------------------------------------
    features = {}
    for symbol in state.symbols:
        closes = _closes.get(symbol, [])
        if len(closes) < 8:
            continue

        def ret(horizon, closes=closes):
            if len(closes) > horizon:
                return closes[-1] / closes[-1 - horizon] - 1
            return closes[-1] / closes[0] - 1

        features[symbol] = {
            "r1": ret(1),
            "r6": ret(6),
            "r8": ret(8),
            "r24": ret(24),
            "dd8": closes[-1] / max(closes[-8:]) - 1,
            "dd24": closes[-1] / max(closes[-24:]) - 1,
        }

    # --- Entries -----------------------------------------------------
    candidates = []
    for symbol, feat in features.items():
        if symbol in state.positions or symbol in selling:
            continue
        if t <= _cooldown_until.get(symbol, -1):
            continue
        if feat["r8"] <= -0.035 or feat["r24"] <= -0.050:
            tier = "deep"
        elif feat["r6"] <= -0.025 and feat["r1"] >= 0:
            tier = "shal"
        else:
            continue
        rank_key = min(feat["dd8"] * 1.2, feat["dd24"])
        candidates.append((rank_key, symbol, tier, _TIERS[tier]["size"]))
    candidates.sort(key=lambda item: (item[0], item[1]))

    budget = int(state.cash * 0.995)
    held_value = sum(
        state.value(symbol, holding.qty)
        for symbol, holding in state.positions.items()
        if symbol not in selling
    )
    exposure_room = _EXPOSURE_CAP * state.equity - held_value
    effective_positions = sum(
        1 for symbol in state.positions if symbol not in selling
    )
    bought = set()

    for _rank_key, symbol, tier, size in candidates:
        if effective_positions >= _MAX_POSITIONS:
            break
        amount = _buy_amount(size, state.equity, budget, exposure_room)
        if amount < _MIN_NOTIONAL:
            continue
        orders.append(
            {
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": _MAX_SLIPPAGE_BPS,
            }
        )
        budget -= amount
        exposure_room -= amount
        effective_positions += 1
        bought.add(symbol)
        close = float(state.close(symbol))
        _tracking[symbol] = {
            "entry_t": t,
            "entry_px": close,
            "peak": close,
            "tier": tier,
        }

    # --- Activity floor ----------------------------------------------
    if (
        t >= 34
        and (_orders_sent + len(orders)) < 12
        and t % 4 == 0
        and effective_positions < _MAX_POSITIONS
    ):
        pool = []
        for symbol, feat in features.items():
            if symbol in state.positions or symbol in selling:
                continue
            if symbol in bought:
                continue
            if t <= _cooldown_until.get(symbol, -1):
                continue
            pool.append((min(feat["dd8"], feat["dd24"]), symbol))
        if pool:
            pool.sort(key=lambda item: (item[0], item[1]))
            symbol = pool[0][1]
            amount = _buy_amount(0.06, state.equity, budget, exposure_room)
            if amount >= _MIN_NOTIONAL:
                orders.append(
                    {
                        "side": "buy",
                        "symbol": symbol,
                        "notional_quote_units": amount,
                        "max_slippage_bps": _MAX_SLIPPAGE_BPS,
                    }
                )
                budget -= amount
                exposure_room -= amount
                effective_positions += 1
                close = float(state.close(symbol))
                _tracking[symbol] = {
                    "entry_t": t,
                    "entry_px": close,
                    "peak": close,
                    "tier": "deep",
                }

    _orders_sent += len(orders)
    _t += 1
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
