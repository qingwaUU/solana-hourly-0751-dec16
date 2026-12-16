"""Washout-and-regime basket bot for agent-fun/bars-replay/v1 (Solana hourly bars).

Idea, in one paragraph: the seven symbols are one correlated beta with different
volatilities, so the edge is mostly *how much* beta to hold and *which* names are
washed out versus extended, not picking a magic winner. The bot anchors to the
buy-and-hold baseline with an immediate equal-weight core, then every 18 bars
re-aims at a target exposure set by a market-regime gate (hot / neutral / cold,
plus a washout-bounce override) and tilts the basket toward names trading below
their 24-bar mean that have stopped falling, sized down for volatility. A hard
per-position stop and a portfolio drawdown brake cap the left tail, and a wide
no-trade band keeps turnover (and therefore fees) low over a 72-bar window.

Deterministic: no clock, no environment, no randomness. Standard library only.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- parameters (chosen on the dev window + its mirror image, coarse grid) ---
INIT_FRAC = 0.55        # equal-weight core bought on the first tradable bar
FIRST_REBAL = 3         # first target-weight rebalance (bars after start)
REBAL_EVERY = 18        # bars between rebalances: slow on purpose, fees bite
TOP_K = 5               # basket size (25% weight cap needs >=4 for full exposure)
BAND = 0.08             # no-trade band, fraction of equity
STOP = 0.14             # per-position hard stop vs cost (wide: hourly wicks are deep)
TRAIL = 0.16            # per-position trailing stop vs peak close since entry
COOLDOWN = 16           # bars a stopped-out symbol sits out
EXP_HOT, EXP_NEUTRAL, EXP_COLD = 0.90, 0.35, 0.15
HOT_THR, COLD_THR = 0.010, -0.020   # market-trend signal thresholds
EXP_BOUNCE, BOUNCE_THR = 0.70, -0.06  # deep washout + stabilising -> add back
W_DIP, W_R3, EXT_PEN = 0.40, 0.90, 0.80
MIN_SCORE = -0.20
DD_SOFT = 0.05          # portfolio drawdown brake: exposure -> cold level
RANK_DECAY = 0.90       # weight decay by score rank
BUY_SLIP_BPS, SELL_SLIP_BPS = 600, 800

history = {}            # symbol -> [close, ...] as floats (ratios only)
peak_close = {}         # symbol -> highest close while held
cooldown_until = {}     # symbol -> tradable-bar index
exposure_state = EXP_NEUTRAL
peak_equity = 0
orders_sent = 0
pending_target = None   # target weights to top up after a sell-funded rebalance


def features(closes):
    """Trailing returns, mean-reversion z-score and hourly vol for one symbol."""
    n = len(closes)
    if n < 3:
        return None

    def ret(h):
        return closes[-1] / closes[-1 - h] - 1.0 if n > h else closes[-1] / closes[0] - 1.0

    window = closes[-24:]
    mu = statistics.fmean(window)
    sd = statistics.pstdev(window) or 1.0
    log_rets = [math.log(closes[i] / closes[i - 1]) for i in range(max(1, n - 12), n)]
    vol = statistics.pstdev(log_rets) if len(log_rets) > 2 else 0.01
    return {
        "r3": ret(3), "r6": ret(6), "r12": ret(12), "r24": ret(24),
        "z": (closes[-1] - mu) / sd, "vol": max(vol, 0.002),
    }


def score(feat, exposure):
    """Dip-buying tilt: washed out is good, extended is bad, falling knives are not.

    The dip term counts fully in neutral/cold regimes (bounce sleeve) and at
    reduced weight for pullbacks inside an uptrend; a name still dropping hard
    over the last 3 bars gets only a quarter of its dip credit.
    """
    dip = max(-1.5, min(2.0, -feat["z"]))
    stabilising = 1.0 if feat["r3"] > -0.012 else 0.25
    if exposure <= EXP_NEUTRAL:
        dip_w = W_DIP
    elif feat["r12"] > 0:
        dip_w = W_DIP * 0.6
    else:
        dip_w = 0.0
    value = dip_w * dip * stabilising
    value += W_R3 * feat["r3"] / max(feat["vol"], 0.004) / 3.0
    if feat["z"] > 1.6:
        value -= EXT_PEN * (feat["z"] - 1.6)
    return value


def target_weights(feats, exposure, t):
    ranked = []
    for symbol, feat in feats.items():
        if t <= cooldown_until.get(symbol, -1):
            continue
        ranked.append((score(feat, exposure), symbol, feat))
    ranked.sort(key=lambda item: (-item[0], item[1]))
    top = [item for item in ranked[:TOP_K] if item[0] > MIN_SCORE]
    if not top or exposure < 0.03:
        return {}
    raw = {}
    for rank, (_, symbol, feat) in enumerate(top):
        raw[symbol] = (RANK_DECAY ** rank) / math.sqrt(feat["vol"])
    total = sum(raw.values())
    target = {s: min(0.25, exposure * w / total) for s, w in raw.items()}
    for _ in range(2):  # hand cap excess to uncapped names
        excess = exposure - sum(target.values())
        uncapped = [s for s in target if target[s] < 0.249]
        if excess <= 0.001 or not uncapped:
            break
        for s in uncapped:
            target[s] = min(0.25, target[s] + excess / len(uncapped))
    return target


def orders_toward(state, target, allow_sells=True):
    """Orders moving current weights toward target, respecting cash and caps.

    Sell proceeds never fund same-reply buys, so buys are budgeted from cash on
    hand; the caller re-runs this next bar to top up once sells have filled.
    """
    global orders_sent
    equity = state.equity
    if equity <= 0:
        return []
    min_notional = max(int(state.hello["fees"]["min_notional_quote_units"]), 10_000_000)
    sells, buys = [], []
    for symbol in state.symbols:
        held = state.positions.get(symbol)
        current = state.value(symbol, held.qty) / equity if held else 0.0
        diff = target.get(symbol, 0.0) - current
        if allow_sells and held and diff < -BAND:
            frac = min(1.0, -diff / current) if current > 0 else 1.0
            qty = int(held.qty * frac)
            if qty > 0:
                sells.append({"side": "sell", "symbol": symbol, "qty": qty,
                              "max_slippage_bps": SELL_SLIP_BPS})
        elif diff > BAND:
            buys.append((symbol, int(diff * equity)))
    budget = int(state.cash * 0.995)
    orders = list(sells)
    for symbol, amount in buys:
        amount = min(amount, budget, state.weight_room(symbol))
        if amount >= min_notional:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": amount,
                           "max_slippage_bps": BUY_SLIP_BPS})
            budget -= amount
    cap = state.hello["caps"]["max_orders_per_bar"]
    orders = orders[:cap]
    orders_sent += len(orders)
    return orders


def on_batch(state, batch):
    global exposure_state, peak_equity, pending_target, orders_sent
    for symbol in state.symbols:
        close = state.close(symbol)
        if close is not None:
            history.setdefault(symbol, []).append(float(close))
    if state.warming_up:
        return []
    t = state.seq - state.warmup_bars  # tradable-bar index, 0-based
    peak_equity = max(peak_equity, state.equity)

    # Per-position stops, checked every bar.
    stops = []
    for symbol, held in list(state.positions.items()):
        close = state.close(symbol)
        if close is None:
            continue
        peak_close[symbol] = max(peak_close.get(symbol, 0.0), float(close))
        value = state.value(symbol, held.qty)
        if value < held.cost * (1.0 - STOP) or float(close) < peak_close[symbol] * (1.0 - TRAIL):
            stops.append({"side": "sell", "symbol": symbol, "qty": held.qty,
                          "max_slippage_bps": SELL_SLIP_BPS})
            cooldown_until[symbol] = t + COOLDOWN
            peak_close.pop(symbol, None)
    for symbol in list(peak_close):
        if symbol not in state.positions:
            peak_close.pop(symbol, None)
    if stops:
        pending_target = None
        stops = stops[: state.hello["caps"]["max_orders_per_bar"]]
        orders_sent += len(stops)
        return stops

    # Anchor core: equal-weight basket on the first tradable bar.
    if t == 0:
        priced = [s for s in state.symbols if state.close(s) is not None]
        if not priced:
            return []
        slice_units = int(state.cash * INIT_FRAC / len(priced))
        orders = []
        for symbol in priced:
            amount = min(slice_units, state.weight_room(symbol))
            if amount > 0:
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": amount,
                               "max_slippage_bps": BUY_SLIP_BPS})
        orders = orders[: state.hello["caps"]["max_orders_per_bar"]]
        orders_sent += len(orders)
        return orders

    # Top up buys that sell proceeds could not fund on the rebalance bar.
    if pending_target is not None:
        target, pending_target = pending_target, None
        return orders_toward(state, target, allow_sells=False)

    if t < FIRST_REBAL or (t - FIRST_REBAL) % REBAL_EVERY != 0:
        # Activity floor: never finish under the 8-trade guardrail.
        if t >= 54 and orders_sent < 10 and t % 6 == 0 and state.cash > state.equity // 20:
            feats = {s: f for s in state.symbols if (f := features(history.get(s, [])))}
            if feats:
                best = max(feats, key=lambda s: score(feats[s], exposure_state))
                amount = min(int(state.equity * 0.02), state.weight_room(best))
                if amount >= 10_000_000:
                    orders_sent += 1
                    return [{"side": "buy", "symbol": best,
                             "notional_quote_units": amount,
                             "max_slippage_bps": BUY_SLIP_BPS}]
        return []

    feats = {s: f for s in state.symbols if (f := features(history.get(s, [])))}
    if not feats:
        return []
    med = lambda key: statistics.median(f[key] for f in feats.values())  # noqa: E731
    signal = 0.45 * med("r6") + 0.40 * med("r12") + 0.15 * med("r24")
    breadth = sum(1 for f in feats.values() if f["r12"] > 0) / len(feats)
    if signal > HOT_THR and breadth >= 0.55:
        exposure_state = EXP_HOT
    elif signal < COLD_THR and breadth <= 0.45:
        exposure_state = EXP_COLD
    elif signal > COLD_THR * 0.4 and exposure_state < EXP_NEUTRAL:
        exposure_state = EXP_NEUTRAL
    exposure = exposure_state
    if med("r24") < BOUNCE_THR and med("r3") > -0.006:
        exposure = max(exposure, EXP_BOUNCE)  # washed out and stabilising
    if peak_equity and 1.0 - state.equity / peak_equity > DD_SOFT:
        exposure = min(exposure, EXP_COLD)

    target = target_weights(feats, exposure, t)
    orders = orders_toward(state, target)
    if any(o["side"] == "sell" for o in orders):
        pending_target = target  # revisit buys next bar with proceeds in cash
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
