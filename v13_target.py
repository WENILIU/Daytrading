"""Search for a configuration that still clears CAGR 100 pct / MDD -5 pct once the
entry has to be paid for.

Frame, and why this frame: the book is pinned at 4_500_000 and every profit is
withdrawn. That is what live actually does with 450 萬, it is scale-invariant (a
bigger account is the same run with a bigger pin), and the drawdown it reports is
the position drawdown - the one you feel - not a wealth curve diluted by
withdrawals. In this frame "CAGR 100 pct" means "each year earns about one full
450 萬 on a 450 萬 book", which is the number the owner can verify against a broker
statement. The wealth-CAGR that v13_onebook prints is a different quantity and is
the reason the same strategy has looked like 22 pct and like 90 pct at once.

What is new here is that the entry cost is a search dimension, not a constant:
  slip_scale 0.33  optimistic, fill ~20s after the open
  slip_scale 1.00  the measured cost at the close of the 09:00 bar, i.e. arm B
The 2026-11-01 A/B test says the truth is 1.00 unless the opening auction turns
out to be reachable, so the target has to be met at 1.00.

Levers, all of which live can act on:
  liq        single-order cap as a share of estimated opening value
  gap_max    skip signals whose gap is larger than this (the A/B test showed the
             whole entry-cost tail sits in |gap| >= 7 pct)
  gap_scale  instead of skipping, shrink those orders
  exposure   gross exposure ceiling (>1 needs margin)
  order_cap  max orders per day
  brake      equity drawdown brake, on/off
Usage: python v13_target.py            # the comparison table
       python v13_target.py --grid     # search
"""
import warnings; warnings.filterwarnings("ignore")
import sys
import numpy as np, pandas as pd
from v13_engine import run_backtest, exit_of_legal, CAP0, COST
import v13_sizing as S
from v13_executable import slip_cost, K_OPEN, FC_COST, SL_COST

CFG = dict(kmode="one", tmode="on", min_weight=0.005, min_range=0.001)
import os as _os; _SIG=_os.environ.get("V13_SIG", "signals_v13.pkl")
_, got, _ = run_backtest(capture=("2014-01-01", "2026-12-31"), capital=CAP0, sig=_SIG, **CFG)
D = got["D"].copy(); D["stock"] = D["stock"].astype(str)
TO1 = pd.read_pickle(r"D:\gapfade_data\zt_turnover.pkl").shift(1)
BASE = {k: v for k, v in S.R9.items() if k not in ("min_turnover_factor", "dv_cap", "dv_skip")}

FCD = pd.DataFrame(pd.read_pickle("_fcd_panel.pkl")); FCD.index = pd.to_datetime(FCD.index)
DTV = pd.DataFrame(pd.read_pickle("_dtvol_panel.pkl")); DTV.index = pd.to_datetime(DTV.index)
FCD.columns = [str(c) for c in FCD.columns]; DTV.columns = [str(c) for c in DTV.columns]
days = sorted(D["date"].unique())
FCD = FCD.reindex(index=days, columns=sorted(D["stock"].unique()))
DTV = DTV.reindex(index=days, columns=sorted(D["stock"].unique()))
fcd = FCD.fillna(False).astype(bool).values; dtv = DTV.values
dp = {d: i for i, d in enumerate(FCD.index.values)}
fp = {c: j for j, c in enumerate(FCD.columns)}; gp = {c: j for j, c in enumerate(DTV.columns)}
ri = np.array([dp[d] for d in D["date"].values])
cj = D["stock"].map(fp).fillna(-1).astype(int).values
gj = D["stock"].map(gp).fillna(-1).astype(int).values
D["blocked"] = ((cj >= 0) & fcd[ri, np.clip(cj, 0, fcd.shape[1] - 1)]) | \
               ((gj >= 0) & (dtv[ri, np.clip(gj, 0, dtv.shape[1] - 1)] == 0))
# --- S3 exhaustion feature: by the close of the 09:00 bar (09:01), has price already
# fallen >0.5% from the open? Only 2023-05+ has 1-min data; rows without coverage fail.
# This is a pre-trade gate applied inside run() only when s3=True, so the published
# (date_min=None, s3=False) books are unchanged.
try:
    _s3 = pd.read_pickle("v20_features_cache.pkl")[["date", "stock_str", "price_dir"]].copy()
    _s3["_dk"] = pd.to_datetime(_s3["date"]).dt.strftime("%Y-%m-%d")
    _s3 = _s3.drop_duplicates(subset=["_dk", "stock_str"])
    D["_dk"] = pd.to_datetime(D["date"]).dt.strftime("%Y-%m-%d")
    D = D.merge(_s3[["_dk", "stock_str", "price_dir"]].rename(columns={"stock_str": "stock"}),
                on=["_dk", "stock"], how="left")
    D["s3_pass"] = (D["price_dir"] < -0.005).fillna(False)
    D = D.drop(columns=["_dk"])
except FileNotFoundError:
    D["s3_pass"] = False
# --- GMC (隔日沖 fade) feature: a stock whose 主力分點 (最大買超分點) net-bought hard
# AND rose on the PREVIOUS trading day (T-1). Entering such a name SHORT when it opens
# up on T is the "隔日沖 fade" leg. Flag merged by (date, stock); only 2023-05+ seats.
try:
    _gmc = pd.read_pickle("gmc_signals.pkl").copy()
    _gmc["_gk"] = pd.to_datetime(_gmc["date"]).dt.strftime("%Y-%m-%d")
    _gmc = _gmc.drop_duplicates(subset=["_gk", "stock"])
    D["_gk"] = pd.to_datetime(D["date"]).dt.strftime("%Y-%m-%d")
    D = D.merge(_gmc[["_gk", "stock"]].assign(gmc_pass=True), on=["_gk", "stock"], how="left")
    D["gmc_pass"] = D["gmc_pass"].fillna(False)
    D = D.drop(columns=["_gk"])
except FileNotFoundError:
    D["gmc_pass"] = False
GROUPS = {d: g[~g["blocked"]] for d, g in D.groupby("date")}

# Entry cost measured on 2026-11-01 by re-walking the whole exit path from a 09:01
# entry on 1,907 real orders (v13_entry_ab.py / v13_entry_wait.py). Fraction of
# notional; negative means entering at 09:01 is BETTER than the opening print.
#
# This replaces v13_executable.CURVE for this search, because that curve turned out
# to be close to a no-op: running the same book at slip_scale 0.33 and 1.00 changed
# the 2022-2026 return by 0.2 pct. Its negative value below 2 pct participation
# (65 pct of orders) cancels the positive value above 10 pct (8 pct of orders). The
# numbers below are notional-weighted, so they carry the concentration honestly.
#
# Not included: the participation surcharge. Orders above 10 pct of the real first
# minute cost +1.29 pct (SHORT 7-10 pct gap), but live cannot see the real first
# minute at 09:00 - its proxy is about 2x optimistic - so charging it through that
# proxy would be false precision. The fix is to size against the 09:00 bar itself,
# which is only knowable after the open, i.e. it is an argument for the 09:01 entry,
# not a cost of it.
ENTRY_COST = {
    ("SHORT", 0.00): -0.000942, ("SHORT", 0.05): 0.000270,
    ("SHORT", 0.07): 0.003530, ("SHORT", 0.10): 0.009944,
    ("LONG", 0.00): 0.003778, ("LONG", 0.05): 0.003778,
    ("LONG", 0.07): 0.002304, ("LONG", 0.10): 0.007244,
}
SPREAD = 0.00105   # closing half-spread, median of 11 names measured 2026-10-30

# A trade that ends pinned on a price limit cannot be cleared at 13:20, and the
# backtest settles it at the limit - the price nobody traded. The real exit is the
# next day's open. Measured on the 893 price-limit-bound trades walked through the
# 1-minute bars (v19_overnight.py / v19_pincalc.py, 2023-06..2026-10): 32.3 pct were
# still pinned at 13:25, and carrying THOSE cost SHORT -3.149 pct (n=219, 85.8 pct
# gapped up at the next open, p05 -10.08, worst -54.72) and LONG +0.349 pct (n=69).
# These are the CONDITIONAL values, which is what the charge in run() needs, because
# that branch only runs on trades that are pinned. The flat 0.00747 used before this
# is 0.323 x 2.311 - the mean over everything that TOUCHED a limit - and was ~3x too
# small on the side that actually pays it.
#
# LONG is charged 0, not the measured +0.349 credit: n=69 and it swings by year
# (2024 -3.90, 2025 +1.63, 2026 +0.28), so a credit there would be fitting noise.
#
# They are the DEFAULT now. Every number in this file's history before 2026-11-02
# was measured on a cost about a third of the real one, and a default of 0 meant
# every new script had to remember to ask.
PIN_SHORT_MEASURED = 0.03149
PIN_LONG_MEASURED = 0.0


# S3 real-entry slippage. A SHORT gated by price_dir has already fallen by 09:01,
# but the backtest books it at the open. Measured on 1m bars 2025-02..10 two ways
# (v21_lookahead_audit.py): the raw open->09:01 price drift is ~1.05 pct, but TP/SL
# are %-relative to entry, so a full 1m replay that re-derives exits from the real
# 09:01 fill (post-entry bars only, no pre-entry look-ahead) gives the honest
# per-trade cost of the real fill: mean -0.85 pct, median -0.90 (n=567). The
# gap-bucket ENTRY_COST table is NOT conditioned on price_dir, so it under-charges
# exactly these trades. ON by default: the headline is the realistic 09:01 entry.
# Pass price_dir=None (arm A / auction) or S3_REAL_ENTRY=False for open-entry.
S3_REAL_TH = -0.005           # price_dir at/below which a short has "already fallen"
S3_REAL_SHORT_ENTRY = 0.009   # extra cost vs open entry, causal 1m replay n=567: mean -0.85pct/trade
S3_REAL_ENTRY = True          # master switch; False reproduces the pre-audit open-entry numbers

def entry_cost(direction, gap, spread=SPREAD, price_dir=None):
    g = abs(float(gap))
    edge = 0.10 if g >= 0.10 else (0.07 if g >= 0.07 else (0.05 if g >= 0.05 else 0.00))
    base = ENTRY_COST[(direction, edge)] + spread
    if (S3_REAL_ENTRY and direction == "SHORT" and price_dir is not None
            and np.isfinite(price_dir) and price_dir < S3_REAL_TH):
        # Price the gated short at its real 09:01 fill, but never below what the
        # gap bucket already charges (a 10 pct gap is genuinely more expensive).
        return max(base, S3_REAL_SHORT_ENTRY)
    return base

print("signals %d, blocked by executability %d" % (len(D), int(D["blocked"].sum())), flush=True)


def run(liq=0.25, slip_scale=1.0, gap_max=None, gap_scale=1.0, exposure=1.0,
        order_cap=30, brake=((-0.03, 0.30), (-0.06, 0.12)), nozt=False, nosl=False,
        cost_mode="measured", spread=SPREAD, gap_max_long=None,
        part_delta=False, liq_ref=0.10, cap_pct=None, capture=False,
        pin_penalty=None, max_lock_rate=None, dir_cap=None,
        pin_short=None, pin_long=None, zt_min_dist=None, size_scale=1.0,
        date_min=None, s3=False, gmc=False):
    # Pin cost resolution. Defaults are the measured per-side values (see
    # PIN_SHORT_MEASURED above). pin_penalty is the legacy single-number override and
    # still means what it always did: pin_penalty=0 turns the charge off, which is how
    # the pre-2026-11-02 numbers are reproduced. pin_short / pin_long override one
    # side each.
    both = PIN_SHORT_MEASURED if pin_penalty is None else float(pin_penalty)
    ps = both if pin_short is None else float(pin_short)
    pl = (PIN_LONG_MEASURED if pin_penalty is None else both) if pin_long is None \
        else float(pin_long)
    rule = dict(BASE); rule["dv_cap"] = K_OPEN * liq
    # size_scale multiplies the model weight, so it is "the same signals, bigger".
    # It is not the same lever as `exposure`, which is a ceiling on the day's total:
    # scale raises the size of orders that were never near a ceiling, and leaves the
    # concentrated days where the cash is already gone exactly where they were. With
    # mean deployment at 36 pct of the book and the worst day at 99 pct, that
    # asymmetry is the only remaining way to buy return without buying the tail.
    if size_scale != 1.0:
        rule["scale"] = float(size_scale)
    # cap_pct is the per-order share of the book. Stage B showed the participation
    # cap is not what limits order size, so the only remaining size knob is this one.
    if cap_pct is not None:
        rule["cap_pct"] = cap_pct
        rule["floor_lot_pct"] = cap_pct
    # brake is (t1, s1, t2, s2): below t1 scale to s1, below t2 scale to s2.
    # None disables it. Note what pinning the book does to this rule: the book is
    # capped at CAP0 every day, so peak is always CAP0 and cdd is the cumulative
    # loss since the book was last full. With daily PnL of +-several 萬 on 450 萬,
    # a -0.6 pct trigger (27,000 TWD) is effectively always pulled. That is why the
    # default thresholds below are much wider than live's; live's are calibrated for
    # a compounding book and do not survive a pinned one.
    b1, b2 = (brake if brake is not None else (0.0, 0.0))
    book = float(CAP0); peak = float(CAP0); withdrawn = 0.0
    yearly = {}; worst_dd = 0.0; n_all = 0; brake_days = 0; expo = []; parts = []
    daily = []  # (date, yuan, book, dd) - the per-day path, for combining books
    n_pin = 0  # trades charged a pin cost; see pin_short / pin_long
    n_pin_dir = {"SHORT": 0, "LONG": 0}  # pinned population by side, charged or not
    n_lockskip = 0  # signals skipped by max_lock_rate; see the lock filter
    n_dircap = 0  # signals skipped because that direction was already full
    n_ztskip = 0  # signals skipped by zt_min_dist; see below
    # monthly[y, m] = [yuan, trades, winners]. The yearly book is what the headline
    # numbers are quoted from, but a single year is too coarse to tell "the strategy
    # decayed" from "one bad month". Same yuan, same filters, one level finer.
    monthly = {}
    # capture=True keeps every trade with the costs already netted off, so the
    # risk questions yearly totals cannot answer - worst single trade, the shape of
    # the loss tail, how often the exit is a force close - can be asked of the same
    # book the headline numbers come from, not of a second implementation that drifts.
    trades = []
    # deployment against the BOOK, not against the ceiling. This is the
    # number that decides whether margin is needed at all: if the maximum
    # stays under 100 pct the exposure ceiling only stops the capital check
    # from starving later signals, and no borrowing happens.
    expo_book = []
    dir_n = {"SHORT": 0, "LONG": 0}
    dir_y = {"SHORT": 0.0, "LONG": 0.0}
    sdays = [d for d in days if (date_min is None or pd.Timestamp(d) >= pd.Timestamp(date_min))]
    for d in sdays:
        cdd = (book - peak) / peak
        rs = 1.0
        if b1:
            # deepest tier first. b2[0] < b1[0], so testing b1 first made the
            # deep tier unreachable: cdd < b2[0] always implies cdd < b1[0]. The
            # backtest was therefore simulating a LOOSER brake than live runs -
            # gap_fade_auto.py:2664 checks dd_th2 before dd_th1 and is correct.
            # Every brake number quoted before 2026-11-02 was measured against the
            # single-tier version. (found while re-tuning against the pin cost)
            rs = b2[1] if (b2 and cdd < b2[0]) else (b1[1] if cdd < b1[0] else 1.0)
        if rs < 1.0:
            brake_days += 1
        rem = book * exposure; n_day = 0; yuan = 0.0
        # The only drawdown this strategy actually has is a single one-sided day
        # (2021-05-18: 29 of 30 trades SHORT, 447 wan notional, -5.00 pct in one
        # session while the market rose 1.46 pct). An equity-drawdown brake cannot
        # act on it - that morning the book was at its peak, so full size was the
        # designed answer, and the brake only reacts the next day. Direction
        # concentration does not predict it either (corr 0.026), so the lever has
        # to be a pre-trade cap on how much one direction may hold. dir_cap is that
        # fraction of the line; None leaves the old behaviour of one shared budget.
        rem_dir = {"SHORT": rem if dir_cap is None else book * dir_cap,
                   "LONG": rem if dir_cap is None else book * dir_cap}
        g = GROUPS[d]
        if s3:
            g = g[g["s3_pass"]]
        if gmc:
            g = g[g["gmc_pass"] & (g["direction"] == "SHORT")]
        for _, r in g.sort_values("_rank").iterrows():
            if n_day >= order_cap:
                break
            ag = abs(float(r["adj_gap"]))
            # The two directions have different minimum gaps (SHORT 1.5 pct, LONG 5 pct)
            # and different measured entry costs, so one cap conflates them: gap_max 0.04
            # silently deletes every LONG. Cap them separately.
            cap = gap_max_long if r["direction"] == "LONG" else gap_max
            if cap is not None and ag > cap:
                continue
            # The pin cost is not uniform across names: a stock that locks at the
            # price limit often is a stock that will not let the clear order fill.
            # The panel already carries each name's own historical lock rate, so the
            # cost we just learned to price can be avoided where it is predictable.
            if max_lock_rate is not None:
                lr = float(r["lock_rate_up_250"] if r["direction"] == "SHORT"
                           else r["lock_rate_dn_250"])
                if np.isfinite(lr) and lr > max_lock_rate:
                    n_lockskip += 1
                    continue
            pr = float(r["entry"]); code = str(r["stock"])
            # The gap ceiling only reaches the pin cost indirectly. What actually
            # decides whether a trade can end pinned is how far the price limit is
            # from the entry: a SHORT entered 1 pct under the upper limit has almost
            # no room before the exit becomes unfillable, and the honest price for
            # that (v19_pincalc.py) is the next day's open, not the limit. gap_max
            # is a proxy for this on a market-adjusted scale, and the two are not the
            # same number - adj_gap subtracts the market move, the limit does not
            # care about the market move. zt_min_dist is the quantity itself, and
            # live can compute it at 09:00 because the limit is set by T close.
            if zt_min_dist is not None:
                if r["direction"] == "SHORT":
                    zdist = (float(r["lu"]) - pr) / pr
                else:
                    zdist = (pr - float(r["ld"])) / pr
                if zdist < zt_min_dist:
                    n_ztskip += 1
                    continue
            w = float(r["_weight"]) / (float(r["_rs"]) or 1.0) * rs
            if gap_scale != 1.0 and ag >= 0.07:
                w *= gap_scale
            dv1 = float(TO1.at[d, code]) if (code in TO1.columns and d in TO1.index) else np.nan
            if dir_cap is not None and rem_dir[r["direction"]] <= 0.0:
                n_dircap += 1
                continue
            n = S.lots_for(rule, w, pr, min(rem, rem_dir[r["direction"]]), dv1,
                           capital=book)
            if n <= 0:
                continue
            notional = n * 1000.0 * pr
            ex, slp, tpp, reason, gross = exit_of_legal(
                r["direction"], pr, float(r["day_high"]), float(r["day_low"]),
                float(r["day_close"]), float(r["lu"]), float(r["ld"]),
                float(r["tick"]), float(r["tp"]))
            # nozt drops the stop only where the PRICE LIMIT sets it; nosl drops
            # every stop. Both settle at the 13:25 price, which is what a force
            # close costs, so they are charged FC_COST instead of SL_COST - except
            # under nozt alone, which keeps paying SL_COST exactly as before so the
            # published B numbers do not move when this parameter is added.
            rewritten = (nozt and reason.startswith("停損(觸")) or (nosl and reason.startswith("停損"))
            reason_eff = reason
            if rewritten:
                dcl = float(r["day_close"])
                gross = ((pr - dcl) / pr if r["direction"] == "SHORT" else (dcl - pr) / pr) - FC_COST
                # The label has to follow the settlement, not the order that was
                # cancelled. Drivers count exit reasons off `trades`, so the old label
                # made the no-stop book still report 6,354 stop-loss exits (2026-11-02,
                # same class of bug as the feea715 price-limit label fix).
                reason_eff = "13:25 ping-cang(no stop)" if nosl else "13:25 ping-cang(limit-bound stop not executable)"
            elif reason == "13:25 強制平倉":
                gross -= FC_COST
            if reason.startswith("停損") and not (nosl and reason.startswith("停損")):
                gross -= SL_COST
            pred = notional / (K_OPEN * dv1) if (np.isfinite(dv1) and dv1 > 0) else np.nan
            gross -= 2 * COST
            if part_delta and np.isfinite(dv1) and dv1 > 0:
                # cost of THIS order's participation minus what the shipped cap would
                # have produced. Zero unless the raised cap is what made it bigger.
                p_new = notional / (K_OPEN * dv1)
                gross -= slip_cost(p_new, 1.0) - slip_cost(min(p_new, liq_ref), 1.0)
            if cost_mode == "measured":
                gross -= entry_cost(r["direction"], r["adj_gap"], spread, price_dir=r["price_dir"])
            elif cost_mode == "auction":
                # Arm A: the order was already in the opening auction, so the fill IS
                # the exchange opening print - which is the price this row already
                # carries in r["entry"]. There is no late-entry cost to pay, so this
                # branch charges nothing. It is the UPPER BOUND on the auction path,
                # not the auction path: it assumes the 08:59 decision was made on an
                # indicative price that matched the open. The gap between the two is
                # exactly what preopen_probe.py measures (nRef vs nOpen), and until
                # that is answered this number is a ceiling, not a forecast.
                pass
            else:
                gross -= slip_cost(pred, slip_scale)
            # A trade that ends pinned on a price limit cannot be cleared at 13:20,
            # and the backtest has been settling it at the limit price - the price
            # nobody traded. Measured on 893 price-limit-bound trades walked through
            # the 1-minute bars (v19_overnight.py / v19_pincalc.py, 2023-06..2026-10):
            # 32.3 pct were still pinned at 13:25, and carrying THOSE to the next open
            # cost SHORT -3.149 pct and LONG +0.349 pct of notional. That conditional
            # value is what belongs here, because this branch only runs on trades that
            # ARE pinned - the earlier flat 0.00747 was the unconditional average over
            # everything that touched a limit, so it was ~3x too small on the side that
            # actually pays it and charged the other side for nothing. It is a
            # return-side cost, not a fee: the difference between the price the
            # backtest assumed (the limit, which nobody traded) and the price it would
            # really have got (the next day's open).
            if ps or pl:
                cl_ = float(r["day_close"])
                if ((r["direction"] == "SHORT" and cl_ >= float(r["lu"]) - 1e-9)
                        or (r["direction"] == "LONG" and cl_ <= float(r["ld"]) + 1e-9)):
                    n_pin_dir[r["direction"]] += 1
                    pen = ps if r["direction"] == "SHORT" else pl
                    if pen:
                        gross -= pen
                        n_pin += 1
            if np.isfinite(pred):
                parts.append(pred)
            rem -= notional; rem_dir[r["direction"]] -= notional
            yuan += notional * gross; n_day += 1; n_all += 1
            if capture:
                trades.append((str(pd.Timestamp(d).date()), code, r["direction"],
                               notional, gross, reason_eff, pr, ex))
            mk = (int(pd.Timestamp(d).year), int(pd.Timestamp(d).month))
            mm = monthly.setdefault(mk, [0.0, 0, 0])
            mm[0] += notional * gross; mm[1] += 1
            mm[2] += 1 if notional * gross > 0 else 0
            dir_n[r["direction"]] += 1; dir_y[r["direction"]] += notional * gross
        book += yuan
        if book > CAP0:
            withdrawn += book - CAP0; book = CAP0
        peak = max(peak, book)
        dd = (book - peak) / peak
        worst_dd = min(worst_dd, dd)
        daily.append((str(pd.Timestamp(d).date()), float(yuan), float(book), float(dd)))
        yearly[int(pd.Timestamp(d).year)] = yearly.get(int(pd.Timestamp(d).year), 0.0) + yuan
        expo.append((book * exposure - rem) / (book * exposure))
        expo_book.append((book * exposure - rem) / book)
    return dict(daily=daily, yearly=yearly, monthly=monthly, mdd=worst_dd * 100, n=n_all,
                per_day=n_all / len(sdays), n_days=len(sdays), brake_pct=brake_days / len(sdays) * 100,
                expo=float(np.mean(expo)) * 100, expo_max=float(np.max(expo_book)) * 100,
                expo_pct={q: float(np.percentile(expo_book, q)) * 100
                          for q in (50, 75, 90, 95, 99)} if expo_book else {}, part90=float(np.percentile(parts, 90)) * 100 if parts else 0.0,
                withdrawn=withdrawn, dir_n=dir_n, dir_y=dir_y, trades=trades,
                n_pin=n_pin, n_pin_dir=n_pin_dir, n_lockskip=n_lockskip,
                n_ztskip=n_ztskip,
                n_dircap=n_dircap)

def main():
    def show(label, cfg):
        r = run(**cfg)
        y = r["yearly"]; yrs = sorted(y)
        rets = [y[k] / CAP0 * 100 for k in yrs]
        print("  %-46s 部位MDD %+6.2f%%  年均 %+7.1f%%  中位 %+7.1f%%  最差年 %+7.1f%%  "
              "筆/日 %4.1f  曝險 %5.1f%%  參與p90 %5.1f%%" %
              (label, r["mdd"], np.mean(rets), np.median(rets), min(rets),
               r["per_day"], r["expo"], r["part90"]))
        return r, rets, yrs


    def line(r, yrs, rets):
        print("      逐年%：", " ".join("%d %+.0f" % (k, v) for k, v in zip(yrs, rets)))


    print()
    print("=" * 150)
    print("釘在 450 萬、每筆獲利出金。年均 = 每年在 450 萬上的報酬。部位MDD 是交易帳戶自己的回撤。")
    print("slip_scale 0.33 = 開盤後 20 秒成交（樂觀）；1.00 = 09:00 那根結束才成交（= 09:01 進場，實測）")
    print("=" * 150)
    base = {}
    for tag, sc in (("A 開盤價(20s 成交)", 0.33), ("B 09:01 成交(實測成本)", 1.00)):
        r, rets, yrs = show("%s 現行 live 流動性 25%%" % tag, dict(liq=0.25, slip_scale=sc))
        line(r, yrs, rets)
        base[tag] = r

    print()
    print("目標：年均 >= 100%% 且 部位MDD 不劣於 -5%%。以下在 slip_scale=1.00（必須付的進場成本）下搜尋。")
    print()
    GRID = []
    for liq in (0.10, 0.25, 0.50, 1.0):
        for gap_max in (None, 0.10, 0.07):
            for exposure in (1.0, 1.5, 2.0, 3.0):
                GRID.append(dict(liq=liq, slip_scale=1.0, gap_max=gap_max, exposure=exposure))
    for gap_scale in (0.5, 0.25):
        for exposure in (1.5, 2.0, 3.0):
            GRID.append(dict(liq=0.25, slip_scale=1.0, gap_scale=gap_scale, exposure=exposure))

    res = []
    for cfg in GRID:
        r = run(**cfg)
        y = r["yearly"]; rets = [y[k] / CAP0 * 100 for k in sorted(y)]
        res.append((cfg, r, np.mean(rets), np.median(rets), min(rets)))

    ok = [x for x in res if x[1]["mdd"] >= -5.0]
    print("  符合 MDD >= -5%% 的組合：%d / %d" % (len(ok), len(res)))
    ok.sort(key=lambda x: -x[2])
    print("  %-10s %-9s %-9s %-9s %9s %9s %9s %7s %7s %7s" %
          ("liq", "gap_max", "gap_scale", "exposure", "部位MDD%", "年均%", "中位%", "最差年%", "筆/日", "曝險%"))
    for cfg, r, mean, med, worst in ok[:18]:
        print("  %-10s %-9s %-9s %-9s %+9.2f %+9.1f %+9.1f %+9.1f %7.1f %7.1f" %
              (cfg["liq"], cfg.get("gap_max", "-"), cfg.get("gap_scale", "-"), cfg["exposure"],
               r["mdd"], mean, med, worst, r["per_day"], r["expo"]))
    print()
    hit = [x for x in ok if x[2] >= 100.0]
    print("  同時達成 年均>=100%% 且 MDD>=-5%%：%d 個" % len(hit))



if __name__ == "__main__":
    main()


# ---- 保守版：真實開盤量能上限 (2026-11-19) ---------------------------------------------
# 單檔部位以「真實 09:01(第二分鐘)成交額」的 REAL_OPEN_CAP 為上限，取代舊的 T-1 proxy
# (K_OPEN×liq)。要舊口徑用 --aggressive / AGGRESSIVE_LIQ。理由見 RESEARCH_conservative.md。
REAL_OPEN_CAP = 0.10        # 保守預設：單檔 ≤ 真實 09:01 成交額的 10%
AGGRESSIVE_LIQ = 0.25       # 舊口徑：T-1 代理(高估小盤可成交性)
_ONE_DIR = r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"

def build_open_volume_matrix(pairs, cache=r"fill_probe\_fv_cache.pkl"):
    """回傳可餵給 run() 作為 dv1 來源(真實 09:01 分鐘成交額 TWD)的 DataFrame(索引=date, 欄=code)。
    pairs: 可迭代的 (code, date)。用真實 1m 的 09:01 分鐘 Σ(close×股數)。以 pairs 集合為 key 快取。
    用法(保守): T.TO1=build_open_volume_matrix(pairs); T.K_OPEN=1.0; run(..., liq=REAL_OPEN_CAP)。"""
    import os, pickle, hashlib
    need = {}
    for c, d in pairs:
        need.setdefault(str(c).zfill(4), set()).add(str(pd.Timestamp(d).date()))
    key = hashlib.md5("#".join("%s:%s" % (c, ",".join(sorted(v))) for c, v in sorted(need.items())).encode()).hexdigest()
    if cache and os.path.exists(cache):
        try:
            b = pickle.load(open(cache, "rb"))
            if b.get("k") == key:
                return b["FV"]
        except Exception:
            pass
    files = {f[:-8]: os.path.join(_ONE_DIR, f) for f in os.listdir(_ONE_DIR)} if os.path.isdir(_ONE_DIR) else {}
    fv = {}
    for c, dset in need.items():
        p = files.get(c)
        if not p:
            continue
        try:
            m = pd.read_parquet(p, columns=["time", "close", "volume"])
        except Exception:
            continue
        t = pd.to_datetime(m["time"]); mm = (t.dt.hour * 60 + t.dt.minute).values; dd = t.dt.normalize()
        vol = m["volume"].values * 1000.0 * m["close"].values
        for ds in dset:
            sel = ((dd == pd.Timestamp(ds)).values) & (mm == 541)
            if sel.any():
                fv[(c, ds)] = float(vol[sel].sum())
    codes = sorted({k[0] for k in fv}); dts = sorted({pd.Timestamp(k[1]) for k in fv})
    FV = pd.DataFrame(0.0, index=dts, columns=codes)
    for (c, d), v in fv.items():
        if c in FV.columns:
            FV.at[pd.Timestamp(d), c] = v
    if cache:
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            pickle.dump({"k": key, "FV": FV}, open(cache, "wb"))
        except Exception:
            pass
    return FV
