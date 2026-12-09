"""BTC Ledger entry v5: selective rotation with a persistence filter.

The bot starts with 1 BTC and trades ETH, SOL and RAY against BTC on
15-minute candles. The score is the final BTC multiplied by one minus
the worst drawdown, so every drawdown is taxed twice: once in the
equity it removes and once in the multiplier it shrinks. Cash is
therefore the default position, and capital is only committed when
volatility-scaled evidence is strong. STRATEGY.md carries the full
reasoning; this header records what v5 changed and why.

v5 keeps v4's architecture (decisive-gap momentum rotation, a
volatility-scaled hard stop, an early equity brake, 36%/60% exposure
caps, an explosive breakout lane, a +4.5% winner trim, a dip lane and
a pyramid rule) and changes exactly one entry condition. In v4 the
rotation lane could buy the top slow-z asset on the very first step
its lead over the runner-up passed 0.8. On the synthetic regime
harness those first-step gaps were frequently transient crossings --
two assets swapping rank in chop or around a jump -- and they were
v4's remaining tail losses. v5 requires the decisive lead to have
held for 3 consecutive steps before the rotation entry is allowed.
The dose was set by the stress gate rather than the selection fold:
a 5-step requirement scored marginally higher on selection but let
one volatility-scaled jump window's drawdown deepen past v4's, while
3 steps keeps the filtering and still enters jump tape early enough
to hold that window. On the selection fold the filter lifts the
worst decile by about 0.17 points at an unchanged median; the gain
survives, smaller, on an untouched confirmation fold and on every
stress variant (tripled fees, 15bp adverse slippage, gap shocks,
4% missing candles, volatility x1.5).
"""

import json
import math
import sys

ASSETS = ("ETH", "SOL", "RAY")
SCALE = 10 ** 12            # pBTC per BTC; quantities use the same scale
STEP_MS = 900_000           # one 15-minute step in milliseconds
FEE_KEEP_NUM = 9970         # a fill keeps 99.70% after the 0.3% fee
FEE_KEEP_DEN = 10000

# Window discipline: no fresh entries late in the 288-step window, and
# a forced 20% buy near the end if nothing has traded yet, because an
# entry with no filled trade ranks below every traded entry.
LAST_ENTRY_STEP = 262
FORCE_TRADE_STEP = 275
MIN_HISTORY = 64            # closes required before any entry signal

# Exposure and sizing.
VOL_ENTRY_CAP = 0.0052      # entries rest when 15m volatility is above this
PER_ASSET_CAP = 0.36
TOTAL_CAP = 0.60
SOFT_TOTAL_CAP = 0.25
VOL_TARGET = 0.0017         # trend size = min(cap, VOL_TARGET / vol)
DIP_VOL_TARGET = 0.0011
DIP_CAP = 0.30
ADD_PCT = 20
MAX_ADDS = 2

# Regime thresholds.
BEAR_MEDIAN_Z = -0.9
GAP_DECISIVE = 0.8          # slow-z lead that counts as decisive
GAP_PERSIST_STEPS = 3       # v5: decisive lead must hold this many steps

# Equity brake: soft past 1.5% drawdown, hard past 3.0%.
SOFT_DD = 0.015
HARD_DD = 0.03
SOFT_STEPS = 8
HARD_PAUSE_STEPS = 10

# Position management.
REST_BASE = 12              # steps an asset rests after a full exit
REST_PER_LOSS = 8           # extra rest per consecutive losing exit
TREND_STOP_CEIL = 0.02      # vol-scaled hard stop clamps to [0.8%, 2%]
TREND_STOP_FLOOR = 0.008
DIP_STOP = 0.024
TRIM_GAIN = 0.045
TRIM_Z = 0.7
STALE_STEPS = 32            # exit a trend position with no new high this long
DIP_MAX_STEPS = 32


def ema_series_end(values, span):
    """Exponential moving average seeded on the first value."""
    k = 2.0 / (span + 1)
    acc = float(values[0])
    for v in values[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def ema_crossings(values, window=48):
    """Count EMA(10)/EMA(40) sign changes across the recent window."""
    kf = 2.0 / 11.0
    ks = 2.0 / 41.0
    fast = float(values[0])
    slow = float(values[0])
    gaps = []
    for v in values:
        fast = v * kf + fast * (1.0 - kf)
        slow = v * ks + slow * (1.0 - ks)
        gaps.append(fast - slow)
    recent = gaps[-(window + 1):]
    crossings = 0
    for i in range(1, len(recent)):
        prev, cur = recent[i - 1], recent[i]
        if (prev <= 0 < cur) or (prev >= 0 > cur):
            crossings += 1
    return crossings


def log_vol(values, end, window):
    """RMS of log returns over the window ending at index `end`."""
    start = max(1, end - window + 1)
    if end - start + 1 < 8:
        return 0.0
    sq = 0.0
    count = 0
    for i in range(start, end + 1):
        r = math.log(values[i] / values[i - 1])
        sq += r * r
        count += 1
    return math.sqrt(sq / count)


def z_fast(values):
    """16-step return scaled by 4x the 48-step volatility."""
    end = len(values) - 1
    if end < 16:
        return 0.0
    vol = log_vol(values, end, 48)
    if vol <= 0:
        return 0.0
    return (values[end] / values[end - 16] - 1.0) / (4.0 * vol)


def z_slow(values):
    """48-step return scaled by sqrt(48) x the 96-step volatility."""
    end = len(values) - 1
    if end < 48:
        return 0.0
    vol = log_vol(values, end, 96)
    if vol <= 0:
        return 0.0
    return (values[end] / values[end - 48] - 1.0) / (math.sqrt(48.0) * vol)


def z_dip(values):
    """12-step return scaled by sqrt(12) x the 48-step volatility."""
    end = len(values) - 1
    if end < 12:
        return 0.0
    vol = log_vol(values, end, 48)
    if vol <= 0:
        return 0.0
    return (values[end] / values[end - 12] - 1.0) / (math.sqrt(12.0) * vol)


def efficiency_ratio(values, n):
    """Kaufman efficiency: net move divided by path length."""
    if len(values) <= n:
        return 0.0
    net = abs(values[-1] - values[-1 - n])
    path = 0.0
    for i in range(len(values) - n, len(values)):
        path += abs(values[i] - values[i - 1])
    if path <= 0:
        return 0.0
    return net / path


def confirmed_breakout(values):
    """Close clears the prior 36 closes, with the prior close near the high."""
    if len(values) < 37:
        return False
    high = max(values[-37:-1])
    return values[-1] > high * 1.001 and values[-2] >= high * 0.995


class Bot:
    """Mirrors the ledger exactly, then layers the entry/exit rules on top."""

    def __init__(self):
        self.cash = SCALE                       # BTC balance in pBTC
        self.qty = {a: 0 for a in ASSETS}       # held quantity per asset
        self.last_close = {}                    # latest close per asset
        self.closes = {a: [] for a in ASSETS}   # close history per asset
        self.waiting = []                       # orders awaiting their fill step
        self.position = {
            a: {
                "avg_entry": 0.0,
                "peak_close": 0,
                "entry_step": 0,
                "last_high_step": 0,
                "adds": 0,
                "trimmed": False,
                "kind": "trend",
            }
            for a in ASSETS
        }
        self.rest_until = {a: 0 for a in ASSETS}
        self.jump_rest_until = {a: 0 for a in ASSETS}
        self.loss_run = {a: 0 for a in ASSETS}
        # v5 bookkeeping: consecutive steps each asset's slow-z lead
        # over the best runner-up has stayed decisive. Tracked from
        # the tape itself, independent of position state.
        self.decisive_run = {a: 0 for a in ASSETS}
        self.first_t = None
        self.equity_peak = SCALE
        self.soft_until = -1
        self.hard_until = -1
        self.hard_marked_peak = 0
        self.filled_trades = 0

    # -- ledger mirror -------------------------------------------------

    def equity(self):
        total = self.cash
        for a in ASSETS:
            if self.qty[a] and a in self.last_close:
                total += self.qty[a] * self.last_close[a] // SCALE
        return total

    def held_value(self):
        total = 0
        for a in ASSETS:
            if self.qty[a] and a in self.last_close:
                total += self.qty[a] * self.last_close[a] // SCALE
        return total

    def exposure(self, equity_now):
        if equity_now <= 0:
            return 0.0
        return self.held_value() / equity_now

    def asset_share(self, asset, equity_now):
        if equity_now <= 0 or not self.qty[asset]:
            return 0.0
        return (self.qty[asset] * self.last_close[asset] // SCALE) / equity_now

    def has_waiting_buy(self, asset):
        return any(o["asset"] == asset and o["side"] == "buy" for o in self.waiting)

    def settle_fills(self, asset, t, open_px, close_px, step):
        """Fill this asset's orders due at this candle; drop stale ones."""
        still_waiting = []
        for order in self.waiting:
            if order["asset"] != asset:
                still_waiting.append(order)
                continue
            if t == order["t"] + STEP_MS:
                if order["side"] == "buy":
                    self._fill_buy(asset, order, open_px, close_px, step)
                else:
                    self._fill_sell(asset, order, open_px, step)
            elif t > order["t"] + STEP_MS:
                pass  # the asset had no candle at the fill step: dropped
            else:
                still_waiting.append(order)
        self.waiting = still_waiting

    def _fill_buy(self, asset, order, open_px, close_px, step):
        spend = order["amount"]
        bought = (spend * FEE_KEEP_NUM // FEE_KEEP_DEN) * SCALE // open_px
        if bought <= 0:
            return
        self.cash -= spend
        pos = self.position[asset]
        held_before = self.qty[asset]
        if held_before > 0:
            pos["avg_entry"] = (
                pos["avg_entry"] * held_before + open_px * bought
            ) / (held_before + bought)
            pos["adds"] += 1
        else:
            pos["avg_entry"] = float(open_px)
            pos["peak_close"] = close_px
            pos["entry_step"] = step
            pos["last_high_step"] = step
            pos["adds"] = 0
            pos["trimmed"] = False
            pos["kind"] = order["kind"]
        self.qty[asset] = held_before + bought
        self.filled_trades += 1

    def _fill_sell(self, asset, order, open_px, step):
        sold = min(order["amount"], self.qty[asset])
        if sold <= 0:
            return
        self.cash += (sold * open_px // SCALE) * FEE_KEEP_NUM // FEE_KEEP_DEN
        self.qty[asset] -= sold
        self.filled_trades += 1
        if self.qty[asset] == 0:
            pos = self.position[asset]
            # A round trip must clear the fee twice to count as a win;
            # losing exits lengthen the asset's rest so a whipsaw
            # sequence slows itself down instead of stacking fees.
            if open_px < pos["avg_entry"] * 1.006:
                self.loss_run[asset] += 1
            else:
                self.loss_run[asset] = 0
            self.rest_until[asset] = step + REST_BASE + REST_PER_LOSS * self.loss_run[asset]
            pos["avg_entry"] = 0.0
            pos["peak_close"] = 0
            pos["adds"] = 0
            pos["trimmed"] = False
            pos["kind"] = "trend"

    def place_buy(self, asset, t, pct_want, kind, equity_now, total_cap):
        room = total_cap - self.exposure(equity_now)
        pct = min(pct_want, int(room * 100))
        committed = sum(o["amount"] for o in self.waiting if o["side"] == "buy")
        if equity_now > 0:
            pct = min(pct, int((self.cash - committed) * 100 // equity_now))
        if pct < 20:
            return None
        spend = equity_now * pct // 100
        if spend <= 0 or spend > self.cash - committed:
            return None
        self.waiting.append(
            {"asset": asset, "side": "buy", "amount": spend, "t": t, "kind": kind}
        )
        return {"action": "buy", "pct": pct}

    def place_sell(self, asset, t, pct, close_px, equity_now):
        want = (equity_now * pct // 100) * SCALE // close_px
        amount = min(want, self.qty[asset])
        amount -= sum(
            o["amount"]
            for o in self.waiting
            if o["side"] == "sell" and o["asset"] == asset
        )
        if amount <= 0:
            return None
        self.waiting.append(
            {"asset": asset, "side": "sell", "amount": amount, "t": t, "kind": "trend"}
        )
        return {"action": "sell", "pct": pct}

    # -- cross-asset readings ------------------------------------------

    def market_slow_z(self):
        """Median slow z across assets with enough history: the regime."""
        vals = sorted(
            z_slow(self.closes[a]) for a in ASSETS if len(self.closes[a]) >= 49
        )
        if not vals:
            return 0.0
        mid = len(vals) // 2
        if len(vals) % 2 == 1:
            return vals[mid]
        return 0.5 * (vals[mid - 1] + vals[mid])

    def rival_slow_zs(self, asset):
        return [
            z_slow(self.closes[x])
            for x in ASSETS
            if x != asset and len(self.closes[x]) >= 49
        ]

    # -- decision -------------------------------------------------------

    def decide(self, candle):
        asset = candle["asset"]
        t = candle["t"]
        open_px = candle["o"]
        close_px = candle["c"]
        if self.first_t is None:
            self.first_t = t
        step = (t - self.first_t) // STEP_MS + 1

        self.settle_fills(asset, t, open_px, close_px, step)
        self.last_close[asset] = close_px
        hist = self.closes[asset]
        hist.append(close_px)
        n = len(hist)

        equity_now = self.equity()
        if equity_now > self.equity_peak:
            self.equity_peak = equity_now
        drawdown = (
            1.0 - equity_now / self.equity_peak if self.equity_peak > 0 else 0.0
        )

        # Graduated equity brake. The hard brake fires once per equity
        # peak and only re-arms on a new peak, so a flat curve can
        # never lock the bot out of the recovery trends.
        hard_fired = False
        if drawdown > HARD_DD and self.equity_peak != self.hard_marked_peak:
            self.hard_marked_peak = self.equity_peak
            self.hard_until = step + HARD_PAUSE_STEPS
            hard_fired = True
        if drawdown > SOFT_DD:
            self.soft_until = step + SOFT_STEPS
        soft = step <= self.soft_until or drawdown > SOFT_DD
        hard_pause = step <= self.hard_until
        total_cap = SOFT_TOTAL_CAP if soft else TOTAL_CAP

        pos = self.position[asset]
        held = self.qty[asset] > 0
        if held and close_px > pos["peak_close"]:
            pos["peak_close"] = close_px
            pos["last_high_step"] = step

        hold = {"action": "hold"}

        # Prize eligibility needs at least one filled trade of our own.
        if (
            self.filled_trades == 0
            and step >= FORCE_TRADE_STEP
            and not held
            and not any(o["side"] == "buy" for o in self.waiting)
        ):
            forced = self.place_buy(asset, t, 20, "trend", equity_now, 1.0)
            return forced if forced else hold

        if n < 17:
            return hold

        end = n - 1
        vol = log_vol(hist, end, 48)
        zf = z_fast(hist)
        zs = z_slow(hist)
        z12 = z_dip(hist)
        ema10 = ema_series_end(hist, 10)
        ema40 = ema_series_end(hist, 40)
        ema120 = ema_series_end(hist, 120)
        er24 = efficiency_ratio(hist, 24)
        er48 = efficiency_ratio(hist, 48)
        crossings = ema_crossings(hist)
        whipsaw = crossings >= 3 or (n > 48 and er48 < 0.17)
        uptrend = ema10 > ema40 and close_px > ema120

        # Jump guard: a candle that dwarfs the volatility before it is
        # a gap, not a trend; entries and adds rest one candle so the
        # new level has to hold before capital follows it.
        vol_before = log_vol(hist, end - 1, 48)
        last_move = abs(math.log(close_px / hist[-2]))
        if vol_before > 0 and last_move > max(0.009, 4.5 * vol_before):
            self.jump_rest_until[asset] = step + 1
        jumps48 = 0
        for i in range(max(1, end - 47), end + 1):
            if abs(math.log(hist[i] / hist[i - 1])) > 0.01:
                jumps48 += 1

        regime_z = self.market_slow_z()
        fast_rank = 1
        for x in ASSETS:
            if x != asset and len(self.closes[x]) >= 17 and z_fast(self.closes[x]) > zf:
                fast_rank += 1

        # v5 persistence bookkeeping, updated from the tape before any
        # position logic reads it: how many consecutive steps has this
        # asset's slow-z lead over the best rival stayed decisive?
        rivals = self.rival_slow_zs(asset)
        if rivals and zs - max(rivals) > GAP_DECISIVE:
            self.decisive_run[asset] += 1
        else:
            self.decisive_run[asset] = 0

        if held:
            return self._decide_held(
                asset, t, close_px, equity_now, step, pos, vol, zf, z12,
                ema10, ema40, uptrend, regime_z, total_cap, hard_fired,
                hard_pause,
            )
        return self._decide_flat(
            asset, t, close_px, equity_now, step, hist, n, vol, zf, zs,
            z12, ema120, er24, er48, crossings, whipsaw, uptrend,
            jumps48, regime_z, fast_rank, soft, hard_pause, total_cap,
        )

    def _decide_held(
        self, asset, t, close_px, equity_now, step, pos, vol, zf, z12,
        ema10, ema40, uptrend, regime_z, total_cap, hard_fired, hard_pause,
    ):
        hold = {"action": "hold"}
        avg = pos["avg_entry"]
        if avg <= 0:
            return hold
        profit = close_px / avg - 1.0

        if hard_fired or hard_pause:
            sold = self.place_sell(asset, t, 100, close_px, equity_now)
            return sold if sold else hold

        if pos["kind"] == "dip":
            if (
                z12 > 0.5
                or close_px >= ema40
                or close_px < avg * (1.0 - DIP_STOP)
                or step - pos["entry_step"] >= DIP_MAX_STEPS
            ):
                sold = self.place_sell(asset, t, 100, close_px, equity_now)
                return sold if sold else hold
            return hold

        # Trailing stop tightens as profit is banked: the drawdown is
        # measured from the equity peak, so a winner's give-back room
        # shrinks as its peak gain grows. The cap keeps a volatility
        # spike from widening the stop without limit.
        peak_gain = pos["peak_close"] / avg - 1.0 if pos["peak_close"] else 0.0
        if peak_gain >= 0.03:
            trail = max(0.011, 4.0 * vol)
        elif peak_gain >= 0.012:
            trail = max(0.015, 5.0 * vol)
        else:
            trail = max(0.019, 6.0 * vol)
        trail = min(trail, 0.028)
        # Volatility-scaled hard stop below the average entry: calm
        # tape cuts a loser early, noisy tape keeps the full 2% so
        # ordinary fluctuation does not shake the position out.
        hard_stop = min(TREND_STOP_CEIL, max(TREND_STOP_FLOOR, 3.5 * vol))
        trend_flipped = ema10 < ema40 and zf < -0.6
        if (
            close_px < pos["peak_close"] * (1.0 - trail)
            or close_px < avg * (1.0 - hard_stop)
            or trend_flipped
            or step - pos["last_high_step"] >= STALE_STEPS
        ):
            sold = self.place_sell(asset, t, 100, close_px, equity_now)
            return sold if sold else hold

        # Bank part of a fading winner once, keep the trend core.
        if (
            not pos["trimmed"]
            and profit > TRIM_GAIN
            and zf < TRIM_Z
            and self.asset_share(asset, equity_now) > 0.20
        ):
            sold = self.place_sell(asset, t, 20, close_px, equity_now)
            if sold:
                pos["trimmed"] = True
                return sold

        # Pyramid only with a profit cushion, at new highs, in trend.
        if (
            pos["adds"] < MAX_ADDS
            and step <= LAST_ENTRY_STEP
            and step > self.jump_rest_until[asset]
            and not self.has_waiting_buy(asset)
            and vol > 0
            and vol <= VOL_ENTRY_CAP
            and regime_z >= BEAR_MEDIAN_Z
            and profit >= 0.01
            and close_px >= pos["peak_close"] * 0.999
            and zf > 1.6
            and uptrend
            and self.exposure(equity_now) + 0.20 <= total_cap + 1e-9
        ):
            buy = self.place_buy(asset, t, ADD_PCT, "trend", equity_now, total_cap)
            if buy:
                return buy

        return hold

    def _decide_flat(
        self, asset, t, close_px, equity_now, step, hist, n, vol, zf,
        zs, z12, ema120, er24, er48, crossings, whipsaw, uptrend,
        jumps48, regime_z, fast_rank, soft, hard_pause, total_cap,
    ):
        hold = {"action": "hold"}
        if self.has_waiting_buy(asset):
            return hold
        if n < MIN_HISTORY:
            return hold
        if step > LAST_ENTRY_STEP or step < self.rest_until[asset] or hard_pause:
            return hold
        if step <= self.jump_rest_until[asset]:
            return hold
        if vol <= 0 or vol > VOL_ENTRY_CAP:
            return hold

        # Bear tape closes the lanes, with one exception: a single
        # asset breaking out hard against a falling market is how
        # recoveries start, so the explosive lane may still take it.
        bear_tape = regime_z < BEAR_MEDIAN_Z
        recovery = (
            bear_tape
            and uptrend
            and confirmed_breakout(hist)
            and zs > 0.6
            and zf > 2.6
            and er24 > 0.40
            and fast_rank == 1
        )
        if bear_tape and not recovery:
            return hold

        target_pct = int(round(min(PER_ASSET_CAP, VOL_TARGET / vol) * 100))
        if jumps48 >= 2:
            # Repeated gaps: the next-open fill cannot be trusted at
            # full size, so commit half and skip the dip lane.
            target_pct = max(20, target_pct // 2)

        # Explosive breakout lane. The bars sit 0.5 z above v2's: the
        # marginal explosive entries were the ones that bled in
        # whipsaw and bear tape, while real breakouts clear the
        # higher bar a candle or two later and lose little.
        if whipsaw:
            bar = 4.0
        elif er24 >= 0.45 and er48 >= 0.35:
            bar = 2.35
        else:
            bar = 2.6
        if crossings == 2:
            bar = max(bar, 3.1)
        if soft:
            bar += 0.5
        if recovery:
            bar = max(bar, 3.1)
        if (
            uptrend
            and confirmed_breakout(hist)
            and zs > 0.6
            and zf > bar
            and fast_rank == 1
            and er24 > 0.30
            and (er48 > 0.28 or (zf > 3.2 and not whipsaw))
        ):
            buy = self.place_buy(asset, t, target_pct, "trend", equity_now, total_cap)
            if buy:
                return buy
        if bear_tape:
            return hold

        # Momentum rotation lane. Assets are ranked by slow z --
        # trailing return per unit of volatility, a trend-quality
        # ranking -- and only the top-ranked asset may enter, only
        # with a decisive lead over the runner-up. The gap rule is
        # the turnover control: at a 0.3% fee per fill, rotating on
        # marginal rank flips pays the edge away, so near-ties do
        # not trade. v5 adds persistence: the decisive lead must
        # have held for 3 consecutive steps, which refuses transient
        # rank crossings while costing a real trend only a few steps
        # of delay. Size scales with trend quality but never above
        # the volatility-target size.
        rivals = self.rival_slow_zs(asset)
        slow_rank = 1 + sum(1 for v in rivals if v > zs)
        gap = zs - (max(rivals) if rivals else zs)
        quality_mult = min(1.0, 0.7 + 0.3 * zs)
        rotation_pct = max(20, min(100, int(round(target_pct * quality_mult))))
        if (
            not whipsaw
            and uptrend
            and slow_rank == 1
            and gap > GAP_DECISIVE
            and self.decisive_run[asset] >= GAP_PERSIST_STEPS
            and zs > 1.1
            and zf > 0.5
            and er48 > 0.20
        ):
            buy = self.place_buy(asset, t, rotation_pct, "trend", equity_now, total_cap)
            if buy:
                return buy

        # Dip lane inside a live uptrend, exited at the mean.
        if (
            not whipsaw
            and not soft
            and jumps48 < 2
            and z12 < -2.0
            and close_px > ema120
            and zs > 0.7
            and er48 > 0.18
            and close_px > hist[-2]
        ):
            dip_pct = int(round(min(DIP_CAP, max(0.20, DIP_VOL_TARGET / vol)) * 100))
            buy = self.place_buy(asset, t, dip_pct, "dip", equity_now, total_cap)
            if buy:
                return buy

        return hold


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
            candle = {
                "asset": data["asset"],
                "t": int(data["t"]),
                "o": int(data["open"]),
                "c": int(data["close"]),
            }
            answer = bot.decide(candle)
        except Exception:
            answer = {"action": "hold"}
        out.write(json.dumps(answer) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
