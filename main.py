"""Washout dip rotation for Solana hourly bars (agent-fun/bars-replay/v1).

Cash is the default position.  Two entry tiers buy washouts: a deep
tier (down >=3.5% over 8 bars or >=5.0% over 24 bars, 24.5% of
equity, held up to 40 bars) and a shallow/calm tier (down >=2.5%
over 6 bars with the last bar not down, 21% of equity, held up to
21 bars, and only while existing exposure is at most 60% of
equity).  Candidates are ranked by drawdown depth adjusted for
recent volatility.  When at least four positions are held and a
fresh deep candidate appears, the least-washed profitable holding
may be rotated out to make room.  Each tier exits on take-profit,
stop-loss, an armed trailing stop, or its time stop, followed by a
short cooldown.  An activity floor places small deep-tier buys on
a quiet tape so a minimum order count is reached.

Deterministic, pure standard library: no clock, environment,
randomness, or network access.
"""

import math
import os
import sys

sys.path.insert(
    0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor")
)
import makefun_bars  # noqa: E402

# --- module-level bookkeeping -------------------------------------------
_closes = {}          # symbol -> list of float closes, warmup included
_t = 0                # bar index counting only non-warmup batches
_track = {}           # symbol -> {entry_t, entry_px, peak, tier}
_cooldown_until = {}  # symbol -> last bar index still cooling down
_orders_sent = 0      # total orders returned before the per-bar cap

_MAX_ORDERS = 16
_MAX_POSITIONS = 6
_MIN_BUY = 10_000_000  # $10 in quote units (1e6 = $1)
_PER_NAME_CAP = 0.245
_EXPOSURE_CAP = 0.97
_SHALLOW_RESERVE = 0.60  # skip shallow buys above this held fraction

# Per-tier parameters.  ``stop`` is a magnitude: exit when
# gain < -stop.  ``arm`` is the peak gain that arms the trailing stop.
_TIER_PARAMS = {
    "deep": {
        "size": 0.245,
        "take_profit": 0.036,
        "stop": 0.040,
        "trail": 0.020,
        "arm": 0.018,
        "hold": 40,
    },
    "shal": {
        "size": 0.21,
        "take_profit": 0.025,
        "stop": 0.030,
        "trail": 0.018,
        "arm": 0.010,
        "hold": 21,
    },
}


def _features(closes):
    """Return the feature dict for one symbol, or None if < 8 closes."""
    n = len(closes)
    if n < 8:
        return None
    last = closes[-1]

    def ret(h):
        if n > h:
            return last / closes[-1 - h] - 1.0
        return last / closes[0] - 1.0

    def drawdown(h):
        return last / max(closes[-h:]) - 1.0

    returns = [
        closes[i] / closes[i - 1] - 1.0
        for i in range(max(1, n - 12), n)
    ]
    if len(returns) <= 2:
        vol12 = 0.0
    else:
        mean = sum(returns) / len(returns)
        vol12 = math.sqrt(
            sum((r - mean) ** 2 for r in returns) / len(returns)
        )
    return {
        "r1": ret(1),
        "r6": ret(6),
        "r8": ret(8),
        "r24": ret(24),
        "dd8": drawdown(8),
        "dd24": drawdown(24),
        "vol12": vol12,
    }


def _is_deep(feat):
    return feat["r8"] <= -0.035 or feat["r24"] <= -0.050


def _gain(state, symbol, holding):
    if not holding.cost:
        return 0.0
    return state.value(symbol, holding.qty) / holding.cost - 1.0


def _close_float(state, symbol):
    close = state.close(symbol)
    if close is not None:
        return float(close)
    history = _closes.get(symbol)
    return history[-1] if history else None


def _sell_order(symbol, qty):
    return {
        "side": "sell",
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": 10000,
    }


def _buy_order(symbol, amount):
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": amount,
        "max_slippage_bps": 10000,
    }


def _buy_amount(size, equity, budget, exposure_room):
    """Buy notional capped by size, cash budget, exposure, per-name cap.

    The held value of the symbol is 0 for every buy this strategy
    places (it never adds to a held symbol), so the per-name cap is
    simply _PER_NAME_CAP * equity.
    """
    return int(
        min(size * equity, budget, exposure_room, _PER_NAME_CAP * equity)
    )


def _record_entry(symbol, t, close, tier):
    if close is not None:
        _track[symbol] = {
            "entry_t": t,
            "entry_px": close,
            "peak": close,
            "tier": tier,
        }


def on_batch(state, batch):
    global _t, _orders_sent

    # Record history for every symbol on every batch, warmup included.
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is not None:
            _closes.setdefault(symbol, []).append(float(close))

    if state.warming_up:
        return []

    t = _t
    _t += 1

    # Clear tracking for symbols no longer held (checked at bar start).
    for symbol in list(_track):
        if symbol not in state.positions and _track[symbol]["entry_t"] < t:
            del _track[symbol]

    feats = {}
    for symbol in state.symbols:
        feat = _features(_closes.get(symbol, []))
        if feat is not None:
            feats[symbol] = feat

    sells = []
    buys = []
    selling = set()

    # --- exits first, sorted symbol order -------------------------------
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        close = _close_float(state, symbol)
        if close is None:
            continue
        track = _track.get(symbol)
        if track is None:
            track = {
                "entry_t": t,
                "entry_px": close,
                "peak": close,
                "tier": "deep",
            }
            _track[symbol] = track
        else:
            track["peak"] = max(track["peak"], close)

        gain = _gain(state, symbol, holding)
        params = _TIER_PARAMS[track["tier"]]

        peak_gain = track["peak"] / track["entry_px"] - 1.0 if track["entry_px"] else 0.0
        should_exit = (
            gain < -params["stop"]
            or gain > params["take_profit"]
            or (
                close < track["peak"] * (1.0 - params["trail"])
                and peak_gain > params["arm"]
            )
            or (t - track["entry_t"]) >= params["hold"]
        )
        if should_exit:
            sells.append(_sell_order(symbol, holding.qty))
            selling.add(symbol)
            _cooldown_until[symbol] = t + (4 if gain > 0 else 6)
            # Tracking intentionally kept; the bar-start rule clears it
            # once the position is gone, and a rejected sell re-triggers.

    # --- swap rotation ---------------------------------------------------
    held_ns = [s for s in state.positions if s not in selling]
    deep_candidates = [
        s
        for s in state.symbols
        if s in feats
        and s not in state.positions
        and s not in selling
        and t > _cooldown_until.get(s, -1)
        and _is_deep(feats[s])
    ]
    if deep_candidates and len(held_ns) >= 4:
        def r24_of(symbol):
            return feats[symbol]["r24"] if symbol in feats else -9.0

        # Largest r24 (least washed); tie-break by symbol name.  A
        # featureless symbol sorts last via r24 = -9, so it is not
        # chosen while any other held symbol exists.
        worst = sorted(held_ns, key=lambda s: (-r24_of(s), s))[0]
        gain_worst = _gain(state, worst, state.positions[worst])
        freshest = min(feats[s]["r24"] for s in deep_candidates)
        if gain_worst > 0 and r24_of(worst) > freshest + 0.02:
            sells.append(_sell_order(worst, state.positions[worst].qty))
            selling.add(worst)
            _cooldown_until[worst] = t + 4
            # Tracking intentionally kept, as for ordinary exits.

    # --- entries ----------------------------------------------------------
    candidates = []
    for symbol in state.symbols:
        if (
            symbol in state.positions
            or symbol in selling
            or t <= _cooldown_until.get(symbol, -1)
            or symbol not in feats
        ):
            continue
        feat = feats[symbol]
        if _is_deep(feat):
            tier = "deep"
        elif feat["r6"] <= -0.025 and feat["r1"] >= 0:
            tier = "shal"
        else:
            continue
        size = _TIER_PARAMS[tier]["size"]
        key = min(feat["dd8"] * 1.2, feat["dd24"]) / (0.004 + feat["vol12"])
        candidates.append((key, symbol, tier, size))
    candidates.sort(key=lambda item: (item[0], item[1]))

    budget = int(state.cash * 0.995)
    held_val = sum(
        state.value(s, state.positions[s].qty)
        for s in state.positions
        if s not in selling
    )
    exposure_room = _EXPOSURE_CAP * state.equity - held_val
    effective = len([s for s in state.positions if s not in selling])
    bought = set()

    for _key, symbol, tier, size in candidates:
        if effective >= _MAX_POSITIONS:
            break
        # Shallow reserve: held_val is the pre-buy value, not updated
        # during this loop, so shallow buys cannot consume the room
        # kept for a later deep washout.
        if tier == "shal" and held_val > _SHALLOW_RESERVE * state.equity:
            continue
        amount = _buy_amount(size, state.equity, budget, exposure_room)
        if amount < _MIN_BUY:
            continue
        close = _close_float(state, symbol)
        buys.append(_buy_order(symbol, amount))
        bought.add(symbol)
        budget -= amount
        exposure_room -= amount
        effective += 1
        _record_entry(symbol, t, close, tier)

    # --- activity floor ----------------------------------------------------
    orders = sells + buys
    if (
        t >= 34
        and (_orders_sent + len(orders)) < 12
        and t % 4 == 0
        and effective < _MAX_POSITIONS
    ):
        floor_candidates = [
            s
            for s in state.symbols
            if s in feats
            and s not in state.positions
            and s not in selling
            and s not in bought
            and t > _cooldown_until.get(s, -1)
        ]
        if floor_candidates:
            symbol = sorted(
                floor_candidates,
                key=lambda s: (min(feats[s]["dd8"], feats[s]["dd24"]), s),
            )[0]
            amount = _buy_amount(0.06, state.equity, budget, exposure_room)
            # No fall-through to the next symbol if below the minimum.
            if amount >= _MIN_BUY:
                close = _close_float(state, symbol)
                buys.append(_buy_order(symbol, amount))
                bought.add(symbol)
                budget -= amount
                exposure_room -= amount
                effective += 1
                _record_entry(symbol, t, close, "deep")
                orders = sells + buys

    _orders_sent += len(orders)
    return orders[:_MAX_ORDERS]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
