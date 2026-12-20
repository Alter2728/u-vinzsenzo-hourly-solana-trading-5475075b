"""Hourly Solana paper bot: dip rotation with a trend gate.

The final window is three UTC days of hourly bars that do not exist
yet when entries close, so this bot is built to be causal and boring
rather than fitted to the dev window.  After the hello handshake it
answers every batch with orders decided only from bars already seen:

* Scores blend a 6-bar dip (mean reversion) with a 24-bar trend leg
  while the universe is flat or falling; in a strong uptrend
  (median 24-bar return above +2%) the score flips to plain
  momentum so a rising tape is ridden, not faded.
* Every 8 bars, starting at local bar 2, it rebalances into the
  three best-scoring symbols at 25% of equity each (the weight cap),
  keeping the last quarter in cash.  A symbol needs a score above
  +0.5% to be bought; everything else is sold back to cash.
* Trend gate: when the median 12-bar return of the universe is
  negative and the tape is not in a strong uptrend, exposure drops
  to a single 6% probe position in the best-scoring symbol instead
  of riding a falling market at full weight.
* A held symbol whose 6-bar return falls below -5% is exited on the
  next bar, without waiting for the rebalance.
* Late in the window, if fewer than twelve orders have been sent,
  small probe orders keep the minimum-trade guardrail satisfied
  even in a dead tape.  This guardrail probe (a fixed small buy,
  throttled to at most one every four bars) is separate from the
  trend-gate probe above, which is a reduced 6% rebalance target
  chosen by score, not by order count.

Orders fill at the next bar's open (one-bar latency), so sells in a
reply never fund buys in the same reply; the bot sizes buys from
cash actually on hand.  No shorts, no leverage, deterministic: no
clock, no randomness, no network.  Paper money only.
"""

import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

REBALANCE_EVERY = 8
FIRST_DECISION = 2
TOP_K = 3
TARGET_WEIGHT = 0.24  # one point under the 25% cap, for fill-price drift
PROBE_WEIGHT = 0.06
MIN_SCORE = 0.005
UPTREND_MEDIAN_24 = 0.02
STOP_RET_6 = -0.05
BAND_FRACTION = 0.005
MIN_ORDER_USD = 20.0
MAX_SLIPPAGE_BPS = 800
LATE_BAR = 44
MIN_ORDERS = 12
PROBE_USD = 150.0

history = {}
orders_sent = 0
last_probe_bar = -10
present = set()


def record(state, batch):
    global present
    present = set()
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        present.add(symbol)
        history.setdefault(symbol, []).append(int(bar["c"]))


def ret(symbol, lookback):
    closes = history.get(symbol, [])
    if len(closes) < 3:
        return None
    start = closes[max(0, len(closes) - 1 - lookback)]
    if start <= 0:
        return None
    return closes[-1] / start - 1.0


def scores(symbols):
    median_24 = statistics.median([ret(s, 24) or 0.0 for s in symbols])
    result = {}
    for symbol in symbols:
        r6 = ret(symbol, 6) or 0.0
        r12 = ret(symbol, 12) or 0.0
        r24 = ret(symbol, 24) or 0.0
        if median_24 > UPTREND_MEDIAN_24:
            result[symbol] = 0.2 * r6 + 0.3 * r12 + 0.5 * r24
        else:
            result[symbol] = -r6 + 0.3 * r24
    return result, median_24


def position_value(state, symbol):
    holding = state.positions.get(symbol)
    if holding is None:
        return 0
    return state.value(symbol, holding.qty)


def rebalance_orders(state, symbols):
    global orders_sent
    equity = state.equity
    if equity <= 0:
        return []
    score, median_24 = scores(symbols)
    median_12 = statistics.median([ret(s, 12) or 0.0 for s in symbols])
    ranked = sorted((s for s in symbols if s in present), key=lambda s: (-score[s], s))
    if not ranked:
        return []
    targets = {s: 0.0 for s in symbols}
    if median_12 < 0 and median_24 <= UPTREND_MEDIAN_24:
        best = ranked[0]
        if score[best] > MIN_SCORE:
            targets[best] = PROBE_WEIGHT
    else:
        picks = [s for s in ranked[:TOP_K] if score[s] > MIN_SCORE]
        for symbol in picks:
            targets[symbol] = TARGET_WEIGHT
    orders = []
    cash = state.cash
    band = max(MIN_ORDER_USD * 1_000_000, int(BAND_FRACTION * equity))
    # Sells first in the reply; their proceeds settle next bar and
    # are not counted as buying power here.
    for symbol in symbols:
        if symbol not in present:
            continue
        current = position_value(state, symbol)
        want = int(targets[symbol] * equity)
        if current - want > band and current > 0:
            holding = state.positions[symbol]
            sell_fraction = min(1.0, (current - want) / current)
            qty = int(holding.qty * sell_fraction)
            if qty > 0:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
    for symbol in symbols:
        current = position_value(state, symbol)
        want = int(targets[symbol] * equity)
        if want - current > band:
            spend = min(want - current, int(cash * 0.99))
            if spend > MIN_ORDER_USD * 1_000_000:
                orders.append({
                    "side": "buy",
                    "symbol": symbol,
                    "notional_quote_units": spend,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                cash -= spend
    orders_sent += len(orders)
    return orders


def stop_orders(state, symbols):
    global orders_sent
    orders = []
    for symbol in symbols:
        if symbol not in present:
            continue
        holding = state.positions.get(symbol)
        if holding is None or holding.qty <= 0:
            continue
        r6 = ret(symbol, 6)
        if r6 is not None and r6 < STOP_RET_6:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
    orders_sent += len(orders)
    return orders


def probe_order(state, symbols, local_bar):
    global orders_sent, last_probe_bar
    if orders_sent >= MIN_ORDERS or local_bar < LATE_BAR:
        return []
    if local_bar - last_probe_bar < 4:
        return []
    score, _ = scores(symbols)
    ranked = sorted((s for s in symbols if s in present), key=lambda s: (-score[s], s))
    amount = int(PROBE_USD * 1_000_000)
    for symbol in ranked:
        weight = position_value(state, symbol) / state.equity if state.equity else 0
        if weight < 0.24 and state.cash > amount:
            last_probe_bar = local_bar
            orders_sent += 1
            return [{
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }]
    return []


def on_batch(state, batch):
    record(state, batch)
    if state.warming_up:
        return []
    symbols = sorted(state.symbols.keys())
    local_bar = state.seq - state.warmup_bars
    if local_bar == FIRST_DECISION or (
        local_bar > FIRST_DECISION and (local_bar - FIRST_DECISION) % REBALANCE_EVERY == 0
    ):
        orders = rebalance_orders(state, symbols)
        if orders:
            return orders
    orders = stop_orders(state, symbols)
    if orders:
        return orders
    return probe_order(state, symbols, local_bar)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
