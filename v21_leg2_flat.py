# -*- coding: utf-8 -*-
"""v21_leg2_flat.py - second SHORT trigger for the primary's FLAT days, on the
+147% headline ruler. Primary = price_dir<-0.012 (unchanged). Second leg = the
mild-fade names the primary skips (price_dir in [-0.012, relaxed)), but ONLY on
days the primary has zero trades (disjoint -> adds return on flat days, cannot
dilute the primary's good days). Both run in ONE engine book so brake/cap apply
to the combined. Compare combined vs primary-only (+147.4%)."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from v13_engine import CAP0
import v13_target as T
QMIN=0.20; GAPMAX=0.08; ZTMIN=0.014; SLIP=1.0; BRAKE=((-0.03,0.30),(-0.06,0.12)); PTH=-0.012
S,E="2023-05-23","2026-12-31"
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
CAND=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)]  # all model-flagged, any price_dir
def runbook(rows, ss=2.6):
    _pairs=[(str(s).zfill(4),str(pd.Timestamp(d).date())) for d,s in zip(rows["date"],rows["stock"])]
    T.TO1=T.build_open_volume_matrix(_pairs); T.K_OPEN=1.0
    T.GROUPS={d:g for d,g in rows.groupby("date")}; T.days=sorted(rows["date"].unique())
    r=T.run(slip_scale=SLIP,date_min=S,s3=False,size_scale=ss,exposure=1.0,gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=BRAKE,capture=True)
    yrs=sorted(r["yearly"]); rets=[r["yearly"][k]/CAP0*100 for k in yrs]
    act=sorted({str(pd.Timestamp(t[0]).date()) for t in r["trades"]})
    return (np.mean(rets) if rets else 0.0), r["mdd"], len(r["trades"]), act
PRIM=CAND[CAND["price_dir"]<PTH]
c0,m0,n0,act=runbook(PRIM)
print(f"PRIMARY only: 年均 {c0:+.1f}%  MDD {m0:+.2f}%  筆 {n0}  active {len(act)} days",flush=True)
flat=set(str(pd.Timestamp(d).date()) for d in CAND["date"].unique())-set(act)
print(f"flat days available: {len(flat)}",flush=True)
for rth in [-0.008,-0.005,-0.002]:
    inc=CAND[(CAND["price_dir"]>=PTH)&(CAND["price_dir"]<rth)]
    inc=inc[[str(pd.Timestamp(d).date()) in flat for d in inc["date"]]]
    comb=pd.concat([PRIM,inc])
    c,m,n,act2=runbook(comb)
    print(f"  +2nd trigger price_dir[{PTH},{rth}) on flat days: 新增 {len(inc)} 筆 -> 年均 {c:+.1f}%  MDD {m:+.2f}%  筆 {n}  (vs {c0:+.1f}%/{m0:+.2f}%)",flush=True)
print("DONE")
