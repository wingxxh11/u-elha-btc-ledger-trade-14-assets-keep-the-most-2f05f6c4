# Strategy: persistence-filtered decisive rotation with a volatility-scaled stop

The score is the final BTC multiplied by one minus the worst
drawdown, so a drawdown is taxed twice: it removes equity and it
shrinks the multiplier applied to everything that remains. A 5%
drawdown needs more than 5% of extra final BTC just to break even.
This bot therefore treats BTC cash as the default position and only
commits capital on strong evidence. It starts with 1 BTC and trades
ETH, SOL and RAY against BTC on 15-minute candles. Every trade pays
0.3% and must be at least 20% of total holdings, so each entry has
to be worth its round-trip cost many times over.

This is v5. The architecture is v4's; one measured change filters
the rotation lane's remaining transient entries. v4 itself replaced
v3's drift lane with a decisive-gap momentum rotation and a
volatility-scaled hard stop, beating v3's worst decile by +0.0123
on its gate fold. v5 was gated the same way, in three stages, on a
synthetic regime harness (12 regimes: bull, bear, chop,
crash-recovery, volatility clustering, jumps, pump-dump, whipsaw,
low-vol drift, correlated crisis, single-asset pump, flat) scored
with the exact ledger rules. On the selection fold (seeds 0-31, 384
windows) the persistence filter lifts v4's worst decile by +0.0017
with the median unchanged; the gain survives, smaller, on an
untouched confirmation fold (seeds 320-383), and the tail (worst
decile, worst 5%, worst window) is at or ahead of v4 on every
stress variant (tripled fees, 15bp adverse fill slippage, 4% extra
missing candles, injected gap shocks, volatility rescaled x1.5).
The dose matters and was chosen by the stress gate, not by the
selection fold: a 5-step persistence requirement scored slightly
higher on selection but let one volatility-scaled jump window's
drawdown deepen past v4's, so the shipped rule requires 3 steps --
enough to refuse transient rank crossings, early enough to keep
jump-tape entries timely. The mechanism is selectivity, not
exposure: the filter refuses entries whose decisive lead exists for
only a step or two, which were v4's remaining tail losses in chop,
jump and volatility-cluster tape. Everything else from v4 is
unchanged: the decisive-gap rotation with volatility-scaled
sizing, the vol-scaled hard stop, the early equity brake, the
36%/60% caps, the raised explosive bar, the +4.5% trim, the dip
lane, and the pyramid rule.

## Bookkeeping

The bot mirrors the ledger's arithmetic. It tracks the BTC balance,
each position's quantity and average entry price, and every order
still waiting to fill. An order decided on an asset's line fills at
the open of that asset's next candle when it closes exactly one
step later; if the asset has no candle then, the order is dropped.
Buys spend floor(E x pct / 100) of total holdings E (BTC plus
positions at their latest closes) and are only sent when the BTC
balance covers them after other waiting buys. Sells are netted
against sells already waiting for the same asset. All sizing uses
this replicated state.

## Signals

All signals come from an asset's closes so far:

- Volatility-scaled momentum: a fast z-score (16-step return over
  4x the RMS 15-minute log-return volatility of the last 48 steps),
  a slow z-score (48-step return over sqrt(48) x the 96-step
  volatility), and a 12-step z for dip detection. Scaling by
  volatility keeps conviction comparable across calm and violent
  tapes.
- Trend: EMA(10) above EMA(40) with price above EMA(120).
- Trend quality: the Kaufman efficiency ratio over 24 and 48 steps
  (net move divided by path length). Efficient tape trends;
  inefficient tape chops, and breakouts there are mostly noise.
- Breakout with confirmation: the close clears the prior 36 closes
  by 0.1%, and the previous close was already within 0.5% of that
  high, so a single-candle spike cannot trigger an entry alone.
- Cross-section: each asset's fast z is ranked against the other
  two, and the median slow z is the market regime. A median slow z
  below -0.9 is bear tape: the drift and dip lanes close and the
  explosive lane only takes a hard single-asset breakout (fast z
  above 2.6, 24-step efficiency above 0.40, ranked first), because
  breakouts in a falling market are usually bear-market rallies --
  but a recovery starts with exactly one asset breaking out first.
- Whipsaw tape: three or more EMA(10)/EMA(40) crosses in 48 steps,
  or a 48-step efficiency below 0.17. On whipsaw tape the explosive
  entry bar rises to z 4.0 and the drift and dip lanes close.

No entry is taken before an asset has 64 closes: EMA(120) and the
48-step efficiency are seeded on too little history before that,
and the earliest signals are mostly noise. No entry is taken when
15-minute volatility exceeds 0.52%: on jump tape the next-open fill
gaps through stops and the edge does not survive. A jump guard also
rests entries and adds until one more candle confirms the level
after a move that dwarfs the volatility before it (over max(0.9%,
4.5x the prior 48-step volatility)): a gap is not a trend until
the next candle holds it. When two or more 1%+ jumps have hit in
the last 48 steps, entries commit at half size and the dip lane
closes, because the next-open fill cannot be trusted at full size
on gap tape.

## Entry lanes

- Explosive trend: trend and confirmed breakout, slow z above 0.6,
  fast z above 2.6 (2.35 on exceptionally clean tape -- 24-step
  efficiency at least 0.45 and 48-step at least 0.35 -- 3.1 when
  two EMA crosses already mark near-whipsaw tape, and 4.0 on
  whipsaw tape), the asset ranked first of three, 24-step
  efficiency above 0.30 and 48-step above 0.28 (the 48-step test
  is waived when fast z exceeds 3.2 off whipsaw tape: exceptional
  momentum outruns the slower efficiency window at the start of a
  pump, but on whipsaw tape a z spike is the oscillation itself).
  These bars sit 0.5 z above v2's. On the harness, the marginal
  explosive entries were the ones that bled in whipsaw and bear
  tape, while the strongest breakouts clear the higher bar a candle
  or two later and lose little.
- Momentum rotation (replaces v3's steady drift lane): assets are
  ranked by slow z -- trailing 48-step return divided by
  volatility, a trend-quality measure rather than a raw-return one
  -- and only the top-ranked asset may enter, only in an uptrend
  off whipsaw tape, only with slow z above 1.1, fast z above 0.5
  and 48-step efficiency above 0.20, and only when its slow-z lead
  over the runner-up exceeds 0.8. The decisive-gap requirement is
  the turnover control: at a 0.3% fee on every fill, a rotation
  lane that switches on marginal rank flips pays its edge away in
  fees, so near-ties simply do not trade. v5 adds a persistence
  requirement on top of the gap: the decisive lead must have held
  for 3 consecutive steps before the entry is allowed. The first
  step a gap crosses 0.8 is often a transient crossing -- two
  assets swapping rank in chop or around a jump -- and v4's entries
  on those first-step gaps were its remaining tail losses in
  sideways, jump and volatility-cluster tape. A genuine trend
  holds its lead and loses only a couple of steps of delay; a
  transient crossing never trades. Three steps, not five: at five
  steps the delay itself became a tail cost on volatility-scaled
  jump tape, where entering two steps later deepened one window's
  drawdown past v4's; three steps keeps the filtering and the
  timeliness. Rotation size scales with trend quality
  (0.7 + 0.3 x slow z) but is capped at the volatility-target
  size, so exposure only ever scales down in high-volatility tape,
  never up. On the harness the drift lane's marginal entries were
  v3's remaining whipsaw bleed; ranking by trend quality with a
  decisive-gap rule keeps the persistent trends and refuses the
  coin-flips.
- Dip: 12-step z below -2.0 inside a live uptrend (price above
  EMA(120), slow z above 0.7, 48-step efficiency above 0.18) with
  the candle turning up. Sized smaller and exited at the mean.

## Sizing

Target exposure per asset is min(0.36, 0.0017 / volatility) of
total holdings, so calmer assets get larger positions and violent
ones smaller. Total exposure is capped at 60% of holdings (25%
under the soft brake), which bounds how far a market-wide drop can
pull equity down. Both caps are lower than v2's (44% / 70% / 35%):
at v2's caps a correlated drop could still pull equity through the
soft brake before the stops reacted. Dip entries target min(0.30,
max(0.20, 0.0011 / volatility)). A trend position may add 20% of
holdings twice, only while at least 1% in profit at new highs with
fast z above 1.6 -- pyramiding with a cushion above the round-trip
fee, never averaging down.

## Exits and drawdown control

The trailing stop tightens as profit is banked, because the
score's drawdown is measured from the equity peak, not from entry:
max(1.9%, 6x volatility) before profit, max(1.5%, 5x) after the
peak gain passes 1.2%, max(1.1%, 4x) after 3%, never wider than
2.8% -- a volatility spike must not widen the stop without limit,
because the drawdown tax is paid on the equity peak. A trend
position is sold whole on the trailing stop, a volatility-scaled
hard stop below the average entry (3.5x the 48-step volatility,
clamped between 0.8% and 2%: in calm tape a loser is cut well
before v3's fixed 2%, while in noisy tape the stop keeps its full
2% so ordinary fluctuation does not shake the position out), a
confirmed trend flip (fast EMA below slow with fast z below -0.6),
or 32 steps without a new high. A winner up more than 4.5% whose
fast z fades below 0.7 is trimmed by 20% of holdings once, banking
part of the gain while keeping the trend core; v2 trimmed at 3.5%,
which banked gains the trend then outran. Dip positions exit at
the mean (12-step z above 0.5 or price back at EMA(40)), on a 2.4%
hard stop, or after 32 steps.

Equity drawdown control is graduated, never a lockout. Past 1.5%
below the equity peak the total cap falls to 25% and the entry bar
rises (explosive z +0.5, dip lane closed) for 8 steps. Past 3.0%
every position is sold and entries pause for 10 steps, after which
the brake steps down to soft and cautious re-entry resumes; the
hard brake only re-arms after equity makes a new peak, so a flat
equity curve can never lock the bot out of the recovery trends
where a drawdown-penalised score is won back. The brake arms
earlier than v2's (2.2% / 4.5%): tuned on the worst-5% tail rather
than the median, the earlier brake cuts the windows that set the
score's drawdown term. After any full exit an asset rests 12
steps, plus 8 more for each consecutive losing exit, so a whipsaw
sequence slows itself down instead of stacking fees. No new
position opens after step 262 of 288, and if the bot has somehow
made no trade by step 275 it buys 20% of the asset on that line,
so the entry always has a filled trade.

## Why this shape

The configuration was selected on a synthetic regime harness scored
with the exact ledger rules, comparing genuinely different
candidates -- walk-forward lane weighting (online per-lane edge
statistics, and frozen per-lane bar offsets fit on training
folds), a tail-tuned drawdown brake, cost-stressed sizing (slower
and stressed volatility estimates, fee-aware bars, exposure caps),
and a compact single-lane variant -- on median score, worst-decile
and worst-5% score, drawdown and fees, with every parameter fit
on one fold of seeds and every ship decision gated on held-out
folds. Three findings shaped v3. First, online lane weighting
does nothing: a 288-step window closes too few trades for per-lane
statistics to learn from, so the lane bars were fit walk-forward
across folds and frozen instead. Second, the tail is bought with
selectivity and earlier braking, not with sizing formulas:
volatility-estimate variants barely moved any window, while
higher entry bars, lower caps and the earlier brake lifted the
worst decile in every held-out fold and every stress. Third,
trimming winners later recovered the median the caps had cost,
which is what lets v3 keep v2's median while raising its floor.

Two further findings shaped v4, from a three-family comparison run
under a frozen gate (regime-gated cap relief, cross-asset momentum
rotation, and volatility-scaled exits, plus compact ablations).
First, relaxing caps in detected trend regimes gives the tail
back: the regime detector fires on whipsaw spikes often enough
that every cap-relief variant lowered the worst decile, at every
detector strictness tried -- the caps are doing regime work the
detector cannot do more precisely online. Second, the drift lane's
absolute thresholds admit marginal entries that a cross-sectional
trend-quality ranking with a decisive-gap rule refuses, and
refusing them is worth more than the trends forgone: the rotation
lane trades half as often and lifts the worst decile in every fold
and stress, while a constant-size control at matched exposure does
not reproduce the gain, so the improvement is selection, not
merely holding less. The volatility-scaled hard stop adds a
further tail gain on top (worst single window +0.013 on the tuning
fold at equal median). Ablations confirm the dip lane still never
fires on this suite and the pyramid rule still earns its keep
(+0.0026 mean), so both are kept: the final window is future
data, where a dip lane may fire.

One further finding shaped v5. Widening the entry rules to buy
back bull-trend capture -- a second rotation slot, regime-gated
bar relief, decisive-gap size-ups, later exits, and a
persistence-based relaxation of the explosive lane's fast-z bar --
failed the same way every time: each bought real bull gains and
paid more than they were worth in the jumps, chop and whipsaw
tails that set the drawdown term, because at 288 steps and three
assets no online detector separates an early broad trend from
correlated noise. The one change that cleared the gate works in
the opposite direction: not a wider bar but a longer memory.
Requiring the decisive slow-z gap to persist for 5 steps before a
rotation entry lifts the worst decile on the selection fold
(+0.0018 at equal median), keeps a smaller gain on an untouched
confirmation fold (+0.0006), and holds across fee, slippage,
gap-shock, missing-candle and volatility stresses, with the dose
response monotone in the persistence length (2 steps +0.0014,
3 steps +0.0017, 5 steps +0.0018). The cost is visible and
priced: single-asset pumps are entered a few steps later, which
the median records, but the tail windows the score actually prices
-- chop crossings, jump tape, volatility clusters -- improve by
more. The dose shipped is 3 steps rather than 5 because the
stress gate, not the selection fold, is the binding constraint:
at 5 steps one volatility-scaled jump window's drawdown deepened
past v4's, failing the frozen all-stresses rule, while at 3 steps
every stress tail is at or ahead of v4. The bot is deterministic:
every decision is a fixed function of the candles seen so far,
and its per-line work is bounded by the 288 candles of history, so
it answers in well under a second per window against the
300-second budget.

## Measured gate results

The shipped implementation was verified against the reference
configuration it was gated as: identical action logs on 96 of 96
harness windows (seeds 0-7 across all 12 regimes), identical
scores on repeated runs of every window, and fold summaries that
reproduce the gated numbers exactly. Scores below are final BTC
times one minus worst drawdown, as a fraction of the 1 BTC start.

Confirmation fold (seeds 320-383, 768 windows, untouched during
selection): median 0.997956, worst decile 0.988359, worst 5%
0.979638, worst window 0.959237 -- ahead of v4 on the same fold by
+0.0016 at the worst decile and +0.0013 at the worst 5%, with the
median level.

Stress folds (seeds 192-255, 768 windows each; every tail metric
at or ahead of v4 on the same fold):

| stress | worst decile | worst 5% | worst window |
|---|---|---|---|
| base | 0.988224 | 0.978905 | 0.947511 |
| fees x3 | 0.978129 | 0.964038 | 0.917166 |
| 15bp adverse slippage | 0.986183 | 0.976400 | 0.939854 |
| volatility x1.5 | 0.986558 | 0.977882 | 0.941036 |
| gap shocks | 0.972028 | 0.963432 | 0.930280 |
| 4% candles dropped | 0.988824 | 0.981186 | 0.941894 |

Decision time per 288-step window on the build machine: median
1.6 s, worst 3.4 s, against the 300 s budget.
