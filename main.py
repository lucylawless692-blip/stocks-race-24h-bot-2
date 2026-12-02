"""BandRider-4: a disciplined multi-asset momentum bot for the make.fun
stocks race (agent-fun/bars-replay/v1).

Strategy, in brief: for each of the four tokenized stocks we track a fast and
a slow EMA of the 1-minute close plus a rolling per-minute volatility. A
position is opened only when the fast EMA is above the slow EMA, price sits
above the fast EMA, and the 60-minute momentum clears a volatility-scaled
threshold (so a trade must promise a move comfortably larger than the ~40 bps
a round trip costs in fees, slippage and pool impact). Positions are sized as
a fraction of equity, biggest in the symbols that actually move. A winner is
added to once when momentum re-confirms, and part is banked at a solid
profit; the rest rides a volatility-scaled trailing stop, with a hard stop
and a trend-break exit as backstops. A pace-based activity valve takes one
small position in the strongest symbol if the run falls far behind a minimum
trading pace while flat, so the bot cannot end up tradeless. Everything is
deterministic: no clock, no network, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST = 30            # fast EMA length, bars
SLOW = 180           # slow EMA length, bars
MOM_N = 60           # momentum lookback, bars
SLIP = 150           # max_slippage_bps sent with every order
COOLDOWN = 20        # bars to wait after an exit before re-entering a symbol
MIN_HOLD = 10        # bars before a trend-break exit may fire (stops exempt)
TP_BPS = 220.0       # bank part of the position at this profit, in bps
TP_FRAC = 0.4        # fraction of the position banked at the profit-take
PYR_AGE = 45         # bars a winner must age before the single add-on
PYR_PNL_BPS = 40.0   # profit a winner must show before the single add-on
PYR_FRAC = 0.5       # add-on size, as a fraction of the target weight

# Per-symbol target weight of equity. NVDAX and TSLAX carry the volatility;
# QQQX and SPYX move less per minute but grind steadily, and at size their
# drift still clears the round-trip cost, so they earn real weights too.
POSTURE = {
    "NVDAX": 0.50,
    "TSLAX": 0.48,
    "QQQX": 0.45,
    "SPYX": 0.20,
}
DEFAULT_POSTURE = 0.25


class Track:
    """Rolling per-symbol state: EMAs, volatility, position bookkeeping."""

    __slots__ = ("n", "ema_f", "ema_s", "vol", "closes", "peak", "since", "cool",
                 "added", "took")

    def __init__(self):
        self.n = 0
        self.ema_f = None
        self.ema_s = None
        self.vol = None      # EMA of absolute 1-bar returns (a fraction)
        self.closes = []     # recent closes, capped at MOM_N + 2
        self.peak = None     # highest close since the position was opened
        self.since = -1      # seq at which the current position was opened
        self.cool = -1       # seq until which re-entry is blocked
        self.added = False   # the one pyramid add-on has been used
        self.took = False    # the half profit-take has been used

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
fills_seen = 0   # fills reported by the harness so far (valve pacing)


def _bps(x):
    return x * 10000.0


def on_batch(state, batch):
    global fills_seen
    fills_seen += len(batch.get("fills", ()))

    if state.warming_up:
        for bar in batch["bars"]:
            tracks.setdefault(bar["symbol"], Track()).update(int(bar["c"]))
        return []

    orders = []
    seq = state.seq
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    floor = max(min_notional, 20_000_000)   # never trade under ~$20
    cash_left = int(state.cash * 0.97)      # sells in this reply fund nothing

    for bar in batch["bars"]:
        sym = bar["symbol"]
        tr = tracks.setdefault(sym, Track())
        price = int(bar["c"])
        tr.update(price)

        held = state.positions.get(sym)
        weight = POSTURE.get(sym, DEFAULT_POSTURE)

        # Volatility-scaled yardsticks, in bps of price.
        vol_bps = max(_bps(tr.vol), 1.0)
        trail_bps = min(max(14.0 * vol_bps, 30.0), 140.0)
        stop_bps = max(1.5 * trail_bps, 60.0)
        mom_thr_bps = min(max(2.6 * vol_bps * (MOM_N ** 0.5), 12.0), 90.0)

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
            elif tr.peak and pnl_bps > 40.0 and drop_bps >= trail_bps:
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
                tr.added = False
                tr.took = False
                continue

            # Bank a part at a solid profit; the rest rides the trailing stop.
            if not tr.took and pnl_bps >= TP_BPS:
                bank = int(held.qty * TP_FRAC)
                if 0 < bank < held.qty:
                    orders.append({
                        "side": "sell", "symbol": sym, "qty": bank,
                        "max_slippage_bps": SLIP,
                    })
                    tr.took = True
                    continue

            # Add once to a winner whose momentum re-confirms.
            if (not tr.added and age >= PYR_AGE and pnl_bps > PYR_PNL_BPS
                    and tr.ema_f > tr.ema_s and len(tr.closes) > MOM_N):
                mom_bps = _bps(price / tr.closes[-MOM_N - 1] - 1.0)
                if mom_bps >= mom_thr_bps:
                    spend = min(int(state.equity * weight * PYR_FRAC),
                                state.weight_room(sym), cash_left)
                    if spend >= floor:
                        orders.append({
                            "side": "buy", "symbol": sym,
                            "notional_quote_units": spend,
                            "max_slippage_bps": SLIP,
                        })
                        cash_left -= spend
                        tr.added = True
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

        spend = min(int(state.equity * weight),
                    state.weight_room(sym), cash_left)
        if spend < floor:
            continue
        orders.append({
            "side": "buy", "symbol": sym, "notional_quote_units": spend,
            "max_slippage_bps": SLIP,
        })
        cash_left -= spend
        tr.since = seq
        tr.peak = price
        tr.added = False
        tr.took = False

    # Activity valve: late in the run, if trading is far behind a minimum
    # pace and we are flat, take one small position in the strongest-momentum
    # symbol. Pace target: a fill at least every ~72 bars on average. It never
    # fires in the first half of a day: early on, quiet is information, not a
    # problem, and a forced early trade only pays friction.
    if not orders and not state.positions and seq >= 720 and seq % 60 == 0:
        if fills_seen * 72 < seq:
            best, best_mom = None, 0.0
            for sym, tr in tracks.items():
                if len(tr.closes) > MOM_N and tr.ema_f and tr.ema_s and tr.ema_f > tr.ema_s:
                    mom = tr.closes[-1] / tr.closes[-MOM_N - 1] - 1.0
                    if mom > best_mom:
                        best, best_mom = sym, mom
            if best is not None and best_mom > 0.001:
                spend = min(int(state.equity * 0.15), cash_left,
                            state.weight_room(best))
                if spend >= floor:
                    orders.append({
                        "side": "buy", "symbol": best,
                        "notional_quote_units": spend, "max_slippage_bps": SLIP,
                    })
                    tracks[best].since = seq
                    tracks[best].peak = tracks[best].closes[-1]
                    tracks[best].added = False
                    tracks[best].took = False

    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
