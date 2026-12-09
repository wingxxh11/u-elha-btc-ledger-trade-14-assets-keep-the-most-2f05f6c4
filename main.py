"""BTC Ledger bot v5: persistence-filtered decisive rotation.

Reads one JSON candle line per asset on stdin and answers each with one
JSON decision line. Starts with 1 BTC and trades ETH, SOL and RAY
against BTC on 15-minute candles. The score is the final BTC times one
minus the worst drawdown, so this bot treats BTC cash as the default
position and only commits capital on strong, volatility-scaled
evidence. See STRATEGY.md for the reasoning behind the rules.

What changed from v4 (measured on a synthetic regime harness under a
frozen selection + confirmation + stress gate; see STRATEGY.md): the
rotation lane's decisive-gap entry now also requires the gap to have
persisted. In v4 the top slow-z asset could enter the first step its
lead over the runner-up exceeded 0.8. That first-step gap is often a
transient crossing — two assets swapping rank in chop or around a
jump — rather than a trend asserting itself, and those entries were
v4's remaining tail losses in sideways and jump tape. v5 requires the
decisive lead to hold for 3 consecutive steps before a rotation entry
is allowed. A real trend loses only a couple of steps of delay; a
transient crossing never trades. The dose was chosen by measurement:
a 5-step requirement matched or beat v4 on every stress fold except
volatility-scaled jump tape, where the extra two steps of delay let
one window's drawdown deepen past v4's; the 3-step requirement keeps
the chop/jump filtering while entering early enough to hold that
window. On the selection fold the change lifts the worst decile of
scores by about 0.17 points with the median unchanged, and the gain
survives (smaller) on an untouched confirmation fold and across fee,
slippage, gap, missing-candle and volatility stresses.
Everything else from v4 is unchanged: the decisive-gap rotation with
volatility-scaled sizing, the vol-scaled hard stop, the early equity
brake, the 36%/60% caps, the explosive breakout lane, the +4.5% trim,
the dip lane, and the pyramid rule.

Ship gate (frozen before measuring): the 3-step rule ships only
because it is at or ahead of v4 on the worst decile, worst 5% and
worst window of every stress fold (base, tripled fees, 15bp
slippage, volatility x1.5, gap shocks, 4% missing candles), and
ahead on an untouched confirmation fold. The 5-step dose failed
that gate on one volatility-scaled jump window and was not
shipped. The bot is deterministic: identical candle input always
produces identical decisions, and a full 288-step window decides
in about a second, far inside the 300-second budget.
"""

import json
import math
import sys

ASSETS = ["ETH", "SOL", "RAY"]
P = 10 ** 12
STEP_MS = 900000
FEE_NUM = 9970
FEE_DEN = 10000

LAST_ENTRY_STEP = 262
FORCE_STEP = 275
VOL_ENTRY_CAP = 0.0052
BEAR_MEDIAN_Z = -0.9
PER_ASSET_CAP = 0.36
TOTAL_CAP = 0.60
SOFT_TOTAL_CAP = 0.25
VOL_TARGET = 0.0017
DIP_VOL_TARGET = 0.0011
DIP_CAP = 0.30
ADD_PCT = 20
MAX_ADDS = 2
SOFT_DD = 0.015
HARD_DD = 0.03
SOFT_STEPS = 8
HARD_PAUSE = 10
REST_BASE = 12
REST_PER_LOSS = 8
TREND_HARD_STOP = 0.02
DIP_HARD_STOP = 0.024
TRIM_GAIN = 0.045
TRIM_Z = 0.7
NO_PROGRESS_STEPS = 32
MIN_ENTRY_HISTORY = 64
DIP_MAX_STEPS = 32
# v5 persistence dose: consecutive steps the decisive slow-z lead
# must hold before a rotation entry. Chosen by the stress gate,
# not the selection fold: k=5 deepened one volatility-scaled jump
# window's drawdown past v4's, k=3 holds that window (see
# STRATEGY.md). Named so the dose is tunable in one place.
ROT_PERSIST_K = 3


def ema_last(h, span):
    k = 2.0 / (span + 1)
    v = float(h[0])
    for x in h[1:]:
        v = x * k + v * (1.0 - k)
    return v


def ema_cross_count(h, window=48):
    kf = 2.0 / 11.0
    ks = 2.0 / 41.0
    vf = float(h[0])
    vs = float(h[0])
    diffs = []
    for x in h:
        vf = x * kf + vf * (1.0 - kf)
        vs = x * ks + vs * (1.0 - ks)
        diffs.append(vf - vs)
    recent = diffs[-(window + 1):]
    count = 0
    for i in range(1, len(recent)):
        a, b = recent[i - 1], recent[i]
        if (a <= 0 < b) or (a >= 0 > b):
            count += 1
    return count


def rms_vol(h, end, window):
    start = max(1, end - window + 1)
    if end - start + 1 < 8:
        return 0.0
    total = 0.0
    n = 0
    for i in range(start, end + 1):
        r = math.log(h[i] / h[i - 1])
        total += r * r
        n += 1
    return math.sqrt(total / n)


def z_fast(h, end=None):
    if end is None:
        end = len(h) - 1
    if end < 16:
        return 0.0
    vol = rms_vol(h, end, 48)
    if vol <= 0:
        return 0.0
    return (h[end] / h[end - 16] - 1.0) / (4.0 * vol)


def z_slow(h):
    end = len(h) - 1
    if end < 48:
        return 0.0
    vol = rms_vol(h, end, 96)
    if vol <= 0:
        return 0.0
    return (h[end] / h[end - 48] - 1.0) / (math.sqrt(48.0) * vol)


def z_twelve(h):
    end = len(h) - 1
    if end < 12:
        return 0.0
    vol = rms_vol(h, end, 48)
    if vol <= 0:
        return 0.0
    return (h[end] / h[end - 12] - 1.0) / (math.sqrt(12.0) * vol)


def efficiency(h, n):
    if len(h) <= n:
        return 0.0
    net = abs(h[-1] - h[-1 - n])
    path = 0
    for i in range(len(h) - n, len(h)):
        path += abs(h[i] - h[i - 1])
    if path <= 0:
        return 0.0
    return net / path


def breakout_confirmed(h):
    if len(h) < 37:
        return False
    high = max(h[-37:-1])
    return h[-1] > high * 1.001 and h[-2] >= high * 0.995


class LedgerBot:
    def __init__(self):
        self.btc = P
        self.qty = {a: 0 for a in ASSETS}
        self.latest = {}
        self.hist = {a: [] for a in ASSETS}
        self.pending = []
        self.pos = {
            a: {
                "avg_entry": 0.0,
                "peak": 0,
                "entry_step": 0,
                "last_high": 0,
                "adds": 0,
                "trimmed": False,
                "kind": "trend",
            }
            for a in ASSETS
        }
        self.cool_until = {a: 0 for a in ASSETS}
        self.jump_until = {a: 0 for a in ASSETS}
        self.loss_streak = {a: 0 for a in ASSETS}
        # v5: consecutive observed steps each asset's slow-z lead over
        # the runner-up has stayed decisive (gap above 0.8). Updated
        # every step before any entry logic reads it.
        self.gap_streak = {a: 0 for a in ASSETS}
        self.t0 = None
        self.eq_peak = P
        self.soft_until = -1
        self.hard_until = -1
        self.hard_peak_mark = 0
        self.trades = 0

    def equity(self):
        e = self.btc
        for a in ASSETS:
            if self.qty[a] and a in self.latest:
                e += self.qty[a] * self.latest[a] // P
        return e

    def total_exposure(self, e):
        if e <= 0:
            return 0.0
        held = 0
        for a in ASSETS:
            if self.qty[a] and a in self.latest:
                held += self.qty[a] * self.latest[a] // P
        return held / e

    def asset_exposure(self, a, e):
        if e <= 0 or not self.qty[a]:
            return 0.0
        return (self.qty[a] * self.latest[a] // P) / e

    def pending_buy(self, a):
        return any(o["asset"] == a and o["side"] == "buy" for o in self.pending)

    def process_fills(self, a, t, op, close, step):
        keep = []
        for order in self.pending:
            if order["asset"] != a:
                keep.append(order)
                continue
            if t == order["t"] + STEP_MS:
                if order["side"] == "buy":
                    self.apply_buy_fill(a, order, op, close, step)
                else:
                    self.apply_sell_fill(a, order, op, step)
            elif t > order["t"] + STEP_MS:
                pass  # no candle at the next step: the order is dropped
            else:
                keep.append(order)
        self.pending = keep

    def apply_buy_fill(self, a, order, op, close, step):
        spend = order["amt"]
        q = (spend * FEE_NUM // FEE_DEN) * P // op
        if q <= 0:
            return
        self.btc -= spend
        old_qty = self.qty[a]
        pos = self.pos[a]
        if old_qty > 0:
            pos["avg_entry"] = (pos["avg_entry"] * old_qty + op * q) / (old_qty + q)
            pos["adds"] += 1
        else:
            pos["avg_entry"] = float(op)
            pos["peak"] = close
            pos["entry_step"] = step
            pos["last_high"] = step
            pos["adds"] = 0
            pos["trimmed"] = False
            pos["kind"] = order["kind"]
        self.qty[a] = old_qty + q
        self.trades += 1

    def apply_sell_fill(self, a, order, op, step):
        sell_q = min(order["amt"], self.qty[a])
        if sell_q <= 0:
            return
        self.btc += (sell_q * op // P) * FEE_NUM // FEE_DEN
        self.qty[a] -= sell_q
        self.trades += 1
        if self.qty[a] == 0:
            pos = self.pos[a]
            breakeven = pos["avg_entry"] * 1.006
            if op < breakeven:
                self.loss_streak[a] += 1
            else:
                self.loss_streak[a] = 0
            rest = REST_BASE + REST_PER_LOSS * self.loss_streak[a]
            self.cool_until[a] = step + rest
            pos["avg_entry"] = 0.0
            pos["peak"] = 0
            pos["adds"] = 0
            pos["trimmed"] = False
            pos["kind"] = "trend"

    def try_buy(self, a, t, pct_want, kind, e, total_cap):
        room = total_cap - self.total_exposure(e)
        pct = min(pct_want, int(room * 100))
        waiting = sum(o["amt"] for o in self.pending if o["side"] == "buy")
        if e > 0:
            afford = int((self.btc - waiting) * 100 // e)
            pct = min(pct, afford)
        if pct < 20:
            return None
        spend = e * pct // 100
        if spend <= 0 or spend > self.btc - waiting:
            return None
        self.pending.append(
            {"asset": a, "side": "buy", "amt": spend, "t": t, "kind": kind}
        )
        return {"action": "buy", "pct": pct}

    def try_sell(self, a, t, pct, close, e):
        want = (e * pct // 100) * P // close
        amt = min(want, self.qty[a])
        amt -= sum(
            o["amt"]
            for o in self.pending
            if o["side"] == "sell" and o["asset"] == a
        )
        if amt <= 0:
            return None
        self.pending.append(
            {"asset": a, "side": "sell", "amt": amt, "t": t, "kind": "trend"}
        )
        return {"action": "sell", "pct": pct}

    def median_slow_z(self):
        vals = [z_slow(self.hist[a]) for a in ASSETS if len(self.hist[a]) >= 49]
        if not vals:
            return 0.0
        vals.sort()
        mid = len(vals) // 2
        if len(vals) % 2 == 1:
            return vals[mid]
        return 0.5 * (vals[mid - 1] + vals[mid])

    def decide(self, candle):
        a = candle["asset"]
        t = candle["t"]
        op = candle["o"]
        close = candle["c"]
        if self.t0 is None:
            self.t0 = t
        step = (t - self.t0) // STEP_MS + 1

        self.process_fills(a, t, op, close, step)
        self.latest[a] = close
        h = self.hist[a]
        h.append(close)
        n = len(h)

        e = self.equity()
        if e > self.eq_peak:
            self.eq_peak = e
        dd = 1.0 - e / self.eq_peak if self.eq_peak > 0 else 0.0

        hard_now = False
        if dd > HARD_DD and self.eq_peak != self.hard_peak_mark:
            self.hard_peak_mark = self.eq_peak
            self.hard_until = step + HARD_PAUSE
            hard_now = True
        if dd > SOFT_DD:
            self.soft_until = step + SOFT_STEPS
        soft = step <= self.soft_until or dd > SOFT_DD
        hard_pause = step <= self.hard_until
        total_cap = SOFT_TOTAL_CAP if soft else TOTAL_CAP

        held = self.qty[a] > 0
        pos = self.pos[a]
        if held and close > pos["peak"]:
            pos["peak"] = close
            pos["last_high"] = step

        hold = {"action": "hold"}

        # Prize eligibility needs at least one filled trade.
        if (
            self.trades == 0
            and step >= FORCE_STEP
            and not held
            and not any(o["side"] == "buy" for o in self.pending)
        ):
            forced = self.try_buy(a, t, 20, "trend", e, 1.0)
            return forced if forced else hold

        if n < 17:
            return hold

        end = n - 1
        vol = rms_vol(h, end, 48)
        zf = z_fast(h)
        zs = z_slow(h)
        z12 = z_twelve(h)
        e10 = ema_last(h, 10)
        e40 = ema_last(h, 40)
        e120 = ema_last(h, 120)
        er24 = efficiency(h, 24)
        er48 = efficiency(h, 48)
        crosses = ema_cross_count(h)
        whipsaw = crosses >= 3 or (n > 48 and er48 < 0.17)
        trend = e10 > e40 and close > e120
        # Jump guard: a candle that dwarfs the volatility before it is
        # a gap, not a trend; entries and adds rest until one more
        # candle has confirmed the new level.
        vol_prev = rms_vol(h, end - 1, 48)
        last_ret = abs(math.log(close / h[-2]))
        if vol_prev > 0 and last_ret > max(0.009, 4.5 * vol_prev):
            self.jump_until[a] = step + 1
        jumps48 = 0
        for i in range(max(1, end - 47), end + 1):
            if abs(math.log(h[i] / h[i - 1])) > 0.01:
                jumps48 += 1
        med_zs = self.median_slow_z()
        rank = 1
        for x in ASSETS:
            if x != a and len(self.hist[x]) >= 17 and z_fast(self.hist[x]) > zf:
                rank += 1

        # v5 persistence bookkeeping: how long has this asset's
        # slow-z lead over the best runner-up been decisive? The
        # streak counts consecutive observed steps with the gap
        # above 0.8 and resets the first step it is not. It is
        # updated here, before held/entry branching, so it tracks
        # the tape itself rather than the bot's position state; the
        # rotation lane below requires a streak of 3.
        zs_others_now = [
            z_slow(self.hist[x])
            for x in ASSETS
            if x != a and len(self.hist[x]) >= 49
        ]
        if zs_others_now and zs - max(zs_others_now) > 0.8:
            self.gap_streak[a] += 1
        else:
            self.gap_streak[a] = 0

        if held:
            return self.decide_held(
                a, t, close, e, step, pos, vol, zf, z12, e10, e40,
                trend, med_zs, total_cap, hard_now, hard_pause,
            )

        if self.pending_buy(a):
            return hold
        if n < MIN_ENTRY_HISTORY:
            # EMA(120) and the 48-step efficiency are seeded on too
            # little history before this; early signals are noise.
            return hold
        if step > LAST_ENTRY_STEP or step < self.cool_until[a] or hard_pause:
            return hold
        if step <= self.jump_until[a]:
            return hold
        if vol <= 0 or vol > VOL_ENTRY_CAP:
            return hold
        # Bear tape blocks entries, with one exception: a single asset
        # breaking out hard against a falling market is how recoveries
        # start, so the explosive lane may still take it at a higher
        # bar. The drift and dip lanes stay closed in bear tape.
        bear_tape = med_zs < BEAR_MEDIAN_Z
        recovery = (
            bear_tape
            and trend
            and breakout_confirmed(h)
            and zs > 0.6
            and zf > 2.6
            and er24 > 0.40
            and rank == 1
        )
        if bear_tape and not recovery:
            return hold

        target_pct = int(round(min(PER_ASSET_CAP, VOL_TARGET / vol) * 100))
        if jumps48 >= 2:
            # Repeated gaps: the next-open fill cannot be trusted at
            # full size, so commit half and skip the dip lane.
            target_pct = max(20, target_pct // 2)

        # Explosive trend lane. The bars sit 0.5 z above v2's: on the
        # regime harness the marginal explosive entries were the ones
        # that bled in whipsaw and bear tape, while the strongest
        # breakouts clear the higher bar a candle or two later.
        if whipsaw:
            thr = 4.0
        elif er24 >= 0.45 and er48 >= 0.35:
            thr = 2.35
        else:
            thr = 2.6
        if crosses == 2:
            thr = max(thr, 3.1)
        if soft:
            thr += 0.5
        if recovery:
            thr = max(thr, 3.1)
        if (
            trend
            and breakout_confirmed(h)
            and zs > 0.6
            and zf > thr
            and rank == 1
            and er24 > 0.30
            and (er48 > 0.28 or (zf > 3.2 and not whipsaw))
        ):
            buy = self.try_buy(a, t, target_pct, "trend", e, total_cap)
            if buy:
                return buy
        if bear_tape:
            return hold

        # Cross-asset momentum rotation lane (replaces v3's drift
        # lane). Rank by slow-z, trailing return per unit of
        # volatility: a trend-quality ranking, not a raw-return one.
        # Only the top-ranked asset may enter, and only with a
        # decisive lead (slow-z gap above 0.8 over the runner-up and
        # slow-z above 1.1). The gap requirement is the turnover
        # control: at a 0.3% fee per fill, rotating on marginal rank
        # flips churns the edge away, so near-ties simply do not
        # trade. v5 adds one more requirement: the decisive lead
        # must have persisted for 3 consecutive steps. A gap that
        # appears for a step or two is usually two assets crossing
        # in chop, not a trend asserting itself; requiring the lead
        # to hold filters those transient crossings while costing a
        # real trend only a few steps of delay. Size scales with
        # trend quality but is capped at the volatility-target size:
        # exposure scales down in noisy tape, never up.
        zs_others = [
            z_slow(self.hist[x])
            for x in ASSETS
            if x != a and len(self.hist[x]) >= 49
        ]
        rank_zs = 1 + sum(1 for v in zs_others if v > zs)
        gap_zs = zs - (max(zs_others) if zs_others else zs)
        rot_mult = min(1.0, 0.7 + 0.3 * zs)
        rot_pct = max(20, min(100, int(round(target_pct * rot_mult))))
        if (
            not whipsaw
            and trend
            and rank_zs == 1
            and gap_zs > 0.8
            and self.gap_streak[a] >= ROT_PERSIST_K
            and zs > 1.1
            and zf > 0.5
            and er48 > 0.20
        ):
            buy = self.try_buy(a, t, rot_pct, "trend", e, total_cap)
            if buy:
                return buy

        # Dip lane inside a live uptrend.
        if (
            not whipsaw
            and not soft
            and jumps48 < 2
            and z12 < -2.0
            and close > e120
            and zs > 0.7
            and er48 > 0.18
            and close > h[-2]
        ):
            dip_pct = int(round(min(DIP_CAP, max(0.20, DIP_VOL_TARGET / vol)) * 100))
            buy = self.try_buy(a, t, dip_pct, "dip", e, total_cap)
            if buy:
                return buy

        return hold

    def decide_held(
        self, a, t, close, e, step, pos, vol, zf, z12, e10, e40,
        trend, med_zs, total_cap, hard_now, hard_pause,
    ):
        hold = {"action": "hold"}
        avg = pos["avg_entry"]
        if avg <= 0:
            return hold
        profit = close / avg - 1.0

        if hard_now or hard_pause:
            sold = self.try_sell(a, t, 100, close, e)
            return sold if sold else hold

        if pos["kind"] == "dip":
            if (
                z12 > 0.5
                or close >= e40
                or close < avg * (1.0 - DIP_HARD_STOP)
                or step - pos["entry_step"] >= DIP_MAX_STEPS
            ):
                sold = self.try_sell(a, t, 100, close, e)
                return sold if sold else hold
            return hold

        peak_gain = pos["peak"] / avg - 1.0 if pos["peak"] else 0.0
        if peak_gain >= 0.03:
            stop_dist = max(0.011, 4.0 * vol)
        elif peak_gain >= 0.012:
            stop_dist = max(0.015, 5.0 * vol)
        else:
            stop_dist = max(0.019, 6.0 * vol)
        # A volatility spike must not widen the stop without limit:
        # the drawdown tax is paid on the equity peak, not the asset.
        stop_dist = min(stop_dist, 0.028)
        flipped = e10 < e40 and zf < -0.6
        # Volatility-scaled hard stop: 3.5 times the 48-step
        # volatility, clamped to [0.8%, 2%]. In calm tape a loser is
        # cut well before the old fixed 2%; in noisy tape the stop
        # keeps its full 2% so ordinary fluctuation does not shake
        # the position out.
        hard_stop_dist = min(TREND_HARD_STOP, max(0.008, 3.5 * vol))
        if (
            close < pos["peak"] * (1.0 - stop_dist)
            or close < avg * (1.0 - hard_stop_dist)
            or flipped
            or step - pos["last_high"] >= NO_PROGRESS_STEPS
        ):
            sold = self.try_sell(a, t, 100, close, e)
            return sold if sold else hold

        # Bank part of a fading winner once, keep the trend core. The
        # trim waits for +4.5% (v2: +3.5%): trimming earlier banked
        # gains that the trend then outran, costing median upside.
        if (
            not pos["trimmed"]
            and profit > TRIM_GAIN
            and zf < TRIM_Z
            and self.asset_exposure(a, e) > 0.20
        ):
            sold = self.try_sell(a, t, 20, close, e)
            if sold:
                pos["trimmed"] = True
                return sold

        # Pyramid only with a profit cushion at new highs.
        if (
            pos["adds"] < MAX_ADDS
            and step <= LAST_ENTRY_STEP
            and step > self.jump_until[a]
            and not self.pending_buy(a)
            and vol > 0
            and vol <= VOL_ENTRY_CAP
            and med_zs >= BEAR_MEDIAN_Z
            and profit >= 0.01
            and close >= pos["peak"] * 0.999
            and zf > 1.6
            and trend
            and self.total_exposure(e) + 0.20 <= total_cap + 1e-9
        ):
            buy = self.try_buy(a, t, ADD_PCT, "trend", e, total_cap)
            if buy:
                return buy

        return hold


def main():
    bot = LedgerBot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
            candle = {
                "asset": d["asset"],
                "t": int(d["t"]),
                "o": int(d["open"]),
                "c": int(d["close"]),
            }
            answer = bot.decide(candle)
        except Exception:
            answer = {"action": "hold"}
        out.write(json.dumps(answer) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
