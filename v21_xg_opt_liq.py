# -*- coding: utf-8 -*-
"""v21_xg_opt_liq.py - further optimization on the SAME +147% ruler (v21_report
engine-native book). The only legitimate "improve the existing strategy" levers are
risk knobs, not new signals. Test the participation cap (liq, currently a
conservative 10%) and the drawdown brake: for each, find the best size that still
holds MDD>=-5% and report CAGR. liq=0.10/brake=current must reproduce +147.4%."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from v13_engine import CAP0
import v13_target as T
TH=-0.012; QMIN=0.20; GAPMAX=0.08; ZTMIN=0.014; SLIP=1.0
BRAKE_CUR=((-0.03,0.30),(-0.06,0.12)); BRAKE_TIGHT=((-0.02,0.20),(-0.04,0.08)); BRAKE_OFF=None
S,E="2023-05-23","2026-12-31"
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
_pairs=[(str(s).zfill(4),str(pd.Timestamp(d).date())) for d,s in zip(BASEF["date"],BASEF["stock"])]
T.TO1=T.build_open_volume_matrix(_pairs); T.K_OPEN=1.0
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
print(f"gate rows {len(BASEF)}; real-09:01 cap base={T.REAL_OPEN_CAP:.0%}",flush=True)
def run(ss, liq, brake):
    r=T.run(slip_scale=SLIP,date_min=S,s3=False,size_scale=ss,exposure=1.0,gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=liq,brake=brake,capture=True)
    yrs=sorted(r["yearly"]); rets=[r["yearly"][k]/CAP0*100 for k in yrs]
    return (np.mean(rets) if rets else 0.0), r["mdd"], len(r["trades"])
SIZES=[2.6,3.0,3.5,4.0,4.5,5.0]
def best(liq, brake, tag):
    b=None
    for ss in SIZES:
        c,m,n=run(ss,liq,brake)
        if m>=-5.0 and (b is None or c>b[1]): b=(ss,c,m,n)
    if b: print(f"  [{tag}] best size={b[0]} -> 年均 {b[1]:+.1f}%  MDD {b[2]:+.2f}%  筆 {b[3]}",flush=True)
    else: print(f"  [{tag}] no size holds MDD>=-5%",flush=True)
print("\n=== participation cap (liq) sweep, brake=current ===",flush=True)
for liq in [0.10,0.15,0.20,0.25]:
    best(liq,BRAKE_CUR,f"liq={liq:.0%}")
print("\n=== drawdown brake sweep, liq=0.10 (conservative) ===",flush=True)
for bk,tag in [(BRAKE_CUR,"brake=current"),(BRAKE_TIGHT,"brake=tighter"),(BRAKE_OFF,"brake=off")]:
    best(0.10,bk,tag)
print("\nDONE")
