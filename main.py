"""BandRider-4: a disciplined multi-asset momentum bot for the make.fun
stocks race (agent-fun/bars-replay/v1).

Strategy, in brief: for each of the four tokenized stocks we track a fast and
a slow EMA of the 1-minute close plus a rolling per-minute volatility. A
position is opened only when the fast EMA is above the slow EMA, price sits
above the fast EMA, and the 30-minute momentum clears a volatility-scaled
threshold (so a trade must promise a move comfortably larger than the ~40 bps
a round trip costs in fees, slippage and pool impact). Positions are sized as
a fraction of equity, bigger for the two symbols that actually move, and are
closed on a trend break, a trailing stop once in profit, or a hard stop.
A late-window activity valve takes one small position in the strongest
symbol if the run has been unusually quiet, so the bot cannot end tradeless.
Everything is deterministic: no clock, no network, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST = 15            # fast EMA length, bars
SLOW = 75            # slow EMA length, bars
MOM_N = 30           # momentum lookback, bars
SLIP = 150           # max_slippage_bps sent with every order
COOLDOWN = 10        # bars to wait after an exit before re-entering a symbol
MIN_HOLD = 5         # bars before a trend-break exit may fire (stops exempt)

# Per-symbol posture: (target weight of equity, relative aggression).
# NVDAX and TSLAX carry the window's volatility; QQQX and SPYX barely move
# more than the round-trip cost, so they trade smaller and rarer.
POSTURE = {
    "NVDAX": (0.42, 1.0),
    "TSLAX": (0.40, 1.0),
    "QQQX": (0.28, 0.8),
    "SPYX": (0.28, 0.8),
}
DEFAULT_POSTURE = (0.30, 0.9)


class Track:
    """Rolling per-symbol state: EMAs, volatility, position bookkeeping."""

    __slots__ = ("n", "ema_f", "ema_s", "vol", "closes", "peak", "since", "cool")

    def __init__(self):
        self.n = 0
        self.ema_f = None
        self.ema_s = None
        self.vol = None      # EMA of absolute 1-bar returns (a fraction)
        self.closes = []     # recent closes, capped at MOM_N + 2
        self.peak = None     # highest close since the position was opened
        self.since = -1      # seq at which the current position was opened
        self.cool = -1       # seq until which re-entry is blocked

    def update(self, price):
        prev = self.closes[-1] if self.closes else None
        if self.ema_f is None:
            self.ema_f = self.ema_s = float(price)
            self.vol = 0.0005
        else:
            kf = 2.0 / (FAST + 1)
            ks = 2.0 / (SLOW + 1)
            self.ema_f += kf * (price - self.ema_f)
            self.ema_s += ks * (price - self.ema_s)
            if prev:
                r = abs(price / prev - 1.0)
                self.vol += (r - self.vol) / 60.0
        self.closes.append(price)
        if len(self.closes) > MOM_N + 2:
            self.closes.pop(0)
        self.n += 1


tracks = {}
opened_at = {}   # symbol -> seq the current position was opened (mirrors Track.since)


def _bps(x):
    return x * 10000.0


def on_batch(state, batch):
    if state.warming_up:
        for bar in batch["bars"]:
            tracks.setdefault(bar["symbol"], Track()).update(int(bar["c"]))
        return []

    orders = []
    seq = state.seq
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    total_bars = None  # unknown; the valve uses a trade-count heuristic instead

    for bar in batch["bars"]:
        sym = bar["symbol"]
        tr = tracks.setdefault(sym, Track())
        price = int(bar["c"])
        tr.update(price)

        held = state.positions.get(sym)
        weight, aggr = POSTURE.get(sym, DEFAULT_POSTURE)

        # Volatility-scaled yardsticks, in bps of price.
        vol_bps = max(_bps(tr.vol), 1.0)
        trail_bps = min(max(9.0 * vol_bps, 25.0), 110.0)
        stop_bps = max(1.15 * trail_bps, 50.0)
        mom_thr_bps = min(max(1.7 * vol_bps * (MOM_N ** 0.5) * aggr, 9.0), 65.0)

        if held is not None and held.qty > 0:
            if tr.peak is None or price > tr.peak:
                tr.peak = price
            entry_ref = held.cost  # quote units spent, fees included
            value_now = state.value(sym, held.qty, price)
            pnl_bps = _bps(value_now / entry_ref - 1.0) if entry_ref else 0.0
            drop_bps = _bps(1.0 - price / tr.peak) if tr.peak else 0.0
            age = seq - tr.since if tr.since >= 0 else 999

            exit_now = False
            if pnl_bps <= -stop_bps:
                exit_now = True                      # hard stop
            elif tr.peak and pnl_bps > 30.0 and drop_bps >= trail_bps:
                exit_now = True                      # trailing stop, in profit
            elif age >= MIN_HOLD and tr.ema_f < tr.ema_s:
                exit_now = True                      # trend break

            if exit_now:
                orders.append({
                    "side": "sell", "symbol": sym, "qty": held.qty,
                    "max_slippage_bps": SLIP,
                })
                tr.peak = None
                tr.since = -1
                tr.cool = seq + COOLDOWN
            continue

        # Flat: look for an entry.
        tr.peak = None
        if tr.n < SLOW or seq < tr.cool:
            continue
        if tr.ema_f is None or tr.ema_s is None or len(tr.closes) <= MOM_N:
            continue
        mom_bps = _bps(price / tr.closes[-MOM_N - 1] - 1.0)
        if tr.ema_f <= tr.ema_s or price <= tr.ema_f:
            continue
        if mom_bps < mom_thr_bps:
            continue

        target_value = int(state.equity * weight)
        room = state.weight_room(sym)
        spend = min(target_value, room, int(state.cash * 0.97))
        if spend < max(min_notional, 20_000_000):   # at least ~$20
            continue
        orders.append({
            "side": "buy", "symbol": sym, "notional_quote_units": spend,
            "max_slippage_bps": SLIP,
        })
        tr.since = seq
        tr.peak = price

    # Activity valve: well into the run with almost no trades, take one small
    # position in whichever symbol has the strongest 30-minute momentum.
    if not orders and seq > 0 and seq % 180 == 0:
        filled = sum(1 for t in tracks.values() if t.since >= 0)
        if filled == 0 and not state.positions:
            best, best_mom = None, 0.0
            for sym, tr in tracks.items():
                if len(tr.closes) > MOM_N and tr.ema_f and tr.ema_s and tr.ema_f > tr.ema_s:
                    mom = tr.closes[-1] / tr.closes[-MOM_N - 1] - 1.0
                    if mom > best_mom:
                        best, best_mom = sym, mom
            if best is not None and best_mom > 0.001:
                spend = min(int(state.equity * 0.15), int(state.cash * 0.97),
                            state.weight_room(best))
                if spend >= max(min_notional, 20_000_000):
                    orders.append({
                        "side": "buy", "symbol": best,
                        "notional_quote_units": spend, "max_slippage_bps": SLIP,
                    })
                    tracks[best].since = seq
                    tracks[best].peak = tracks[best].closes[-1]

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
