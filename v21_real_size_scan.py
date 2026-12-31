import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k] = "1"
import sys, io, argparse
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd

# same champion config as v21_report.py (conservative default)
TH = -0.012; QMIN = 0.20; GAPMAX = 0.08; ZTMIN = 0.014; EXPO = 1.0
BRAKE = ((-0.03, 0.30), (-0.06, 0.12)); SLIP = 1.0
ONE = r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
_ONE = {f[:-8]: os.path.join(ONE, f) for f in os.listdir(ONE)} if os.path.isdir(ONE) else {}

def _paths(stk):
    p = _ONE.get(str(stk))
    if not p:
        return {}
    try:
        m = pd.read_parquet(p, columns=["time", "open", "high", "low", "close"])
    except Exception:
        return {}
    t = pd.to_datetime(m["time"]); mins = (t.dt.hour * 60 + t.dt.minute).values; d = t.dt.normalize()
    out = {}
    for dt, g in m.assign(_m=mins).groupby(d):
        gm = g["_m"].values; fb = g[gm == 541]
        if len(fb) == 0:
            continue
        fill = float(fb["open"].iloc[0]); af = g[(gm >= 542) & (gm <= 805)]
        if len(af) == 0 or not (np.isfinite(fill) and fill > 0):
            continue
        out[dt] = (fill, float(af["high"].max()), float(af["low"].min()), float(af["close"].iloc[-1]))
    return out

ap = argparse.ArgumentParser()
ap.add_argument("--start", default="2023-05-23"); ap.add_argument("--end", default="2026-12-31")
ap.add_argument("--sizes", default="1.4,1.6,1.8,2.0,2.2,2.4,2.6")
a = ap.parse_args(); S, E = a.start, a.end
SIZES = [float(x) for x in a.sizes.split(",")]

from v13_engine import exit_of_legal, CAP0, COST
from v13_executable import FC_COST, SL_COST
import v13_target as T
D = T.D.copy(); D["_d"] = pd.to_datetime(D["date"])
mon = D[(D["_d"] >= pd.Timestamp(S)) & (D["_d"] <= pd.Timestamp(E))]
BASEF = mon[(~mon["blocked"].values) & (mon["pred_q"].fillna(-1) >= QMIN) & (mon["price_dir"] < TH)]

ctx = {}
for _, rr in BASEF.iterrows():
    pr = float(rr["entry"])
    ctx[(str(pd.Timestamp(rr["date"]).date()), str(rr["stock"]), rr["direction"])] = dict(
        direction=rr["direction"], lu=float(rr["lu"]), ld=float(rr["ld"]), tk=float(rr["tick"]), tp=float(rr["tp"]))

def real_exit(c, fill, phi, plo, pcl, ps, pl):
    ex, _, _, reason, gross = exit_of_legal(c["direction"], fill, phi, plo, pcl, c["lu"], c["ld"], c["tk"], c["tp"])
    if reason == "13:25 強制平倉":
        gross -= FC_COST
    elif reason.startswith("停損"):
        gross -= SL_COST
    gross -= 2 * COST
    if (c["direction"] == "SHORT" and pcl >= float(c["lu"]) - 1e-9) or \
       (c["direction"] == "LONG" and pcl <= float(c["ld"]) + 1e-9):
        gross -= (ps if c["direction"] == "SHORT" else pl)
    return gross

print("building real-return cache (size-independent) ...", flush=True)
rgcache = {}; pcache = {}
for key, c in ctx.items():
    dd, code, side = key
    if code not in pcache:
        pcache[code] = _paths(code)
    pt = pcache[code].get(pd.Timestamp(dd))
    if pt is not None:
        f, phi, plo, pcl = pt
        rgcache[key] = real_exit(c, float(f), phi, plo, pcl, T.PIN_SHORT_MEASURED, T.PIN_LONG_MEASURED)
print("real-return cache: %d / %d trades have 1m (rest fall back to engine)" % (len(rgcache), len(ctx)), flush=True)

def book(dmap):
    bk = float(CAP0); pk = float(CAP0); worst = 0.0; yr = {}
    for d in sorted(dmap):
        y = dmap[d]; bk += y
        if bk > CAP0:
            bk = CAP0
        pk = max(pk, bk); dd = (bk - pk) / pk; worst = min(worst, dd)
        yy = int(pd.Timestamp(d).year); yr[yy] = yr.get(yy, 0.0) + y
    rets = [yr[k] / CAP0 * 100 for k in sorted(yr)]
    return (float(np.mean(rets)) if rets else 0.0), worst * 100

def run_size(sz):
    T.GROUPS = {d: g for d, g in BASEF.groupby("date")}; T.days = sorted(BASEF["date"].unique())
    pairs = [(str(s).zfill(4), str(pd.Timestamp(d).date())) for d, s in zip(BASEF["date"], BASEF["stock"])]
    T.TO1 = T.build_open_volume_matrix(pairs); T.K_OPEN = 1.0
    r = T.run(slip_scale=SLIP, date_min=S, s3=False, size_scale=sz, exposure=EXPO, gap_max=GAPMAX,
              zt_min_dist=ZTMIN, liq=T.REAL_OPEN_CAP, brake=BRAKE, capture=True)
    rd = {}; en = []; nr = 0; nf = 0; mr = []; me = []
    for (dd, code, side, notional, gross, reason, pr, ex) in r["trades"]:
        key = (dd, code, side); hit = key in rgcache
        g = rgcache.get(key, gross)
        rd[dd] = rd.get(dd, 0.0) + notional * g; en.append(g); mr.append(g); me.append(gross)
        nr += 1 if hit else 0; nf += 0 if hit else 1
    rc, rm = book(rd)
    if abs(sz - 2.6) < 1e-9:
        _cum = 0.0; _rows = []
        for _d in sorted(rd):
            _cum += rd[_d]
            _rows.append(dict(date=_d, real_yuan=round(rd[_d], 2), cum=round(_cum, 2)))
        pd.DataFrame(_rows).to_csv("v21_daily_scan_real.csv", index=False, encoding="utf-8-sig")
        _tr = []
        for (dd, code, side, notional, gross, reason, pr, ex) in r["trades"]:
            key = (dd, code, side); hit = key in rgcache
            _tr.append(dict(date=dd, code=code, side=side, notional=round(notional, 1),
                            g_real=round(rgcache.get(key, gross), 6), hit=int(hit), g_eng=round(gross, 6)))
        pd.DataFrame(_tr).to_csv("v21_trades_scan_real.csv", index=False, encoding="utf-8-sig")
    eb = {}
    for (dd, code, side, notional, gross, reason, pr, ex) in r["trades"]:
        eb[dd] = eb.get(dd, 0.0) + notional * gross
    ec, em = book(eb)
    win = 100.0 * sum(1 for g in en if g > 0) / max(len(en), 1)
    return rc, rm, win, ec, em, len(en), nr, nf, (np.mean(mr) * 100 if mr else 0.0), (np.mean(me) * 100 if me else 0.0)

print("\n size | real CAGR | real MDD | real win | engine CAGR | engine MDD")
print("------+-----------+----------+----------+-------------+-----------")
for sz in SIZES:
    rc, rm, win, ec, em, n, nr, nf, mreal, meng = run_size(sz)
    flag = "OK    " if rm >= -5.0 else "BREACH"
    print("%4.1f | %+8.1f%% | %+7.2f%% | %6.1f%% | %+9.1f%% | %+8.2f%%  %s (n=%d real=%d fb=%d meanR=%+.3f meanE=%+.3f)" % (sz, rc, rm, win, ec, em, flag, n, nr, nf, mreal, meng), flush=True)