# -*- coding: utf-8 -*-
"""v21_xg_lev_headline.py - leverage table on the SAME ruler as the +147.4% headline.
Replicates v21_report.py exactly (same gate, same liq=REAL_OPEN_CAP 10% 09:01 cap,
same gap/zt/brake) and reads the ENGINE native r["mdd"]/r["yearly"]. Only size_scale
is varied. size 2.6 must reproduce +147.4%/-4.40%."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from v13_engine import CAP0
import v13_target as T
TH=-0.012; QMIN=0.20; GAPMAX=0.08; ZTMIN=0.014; BRAKE=((-0.03,0.30),(-0.06,0.12)); SLIP=1.0
S,E="2023-05-23","2026-12-31"; MKT=-0.010
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
print(f"headline gate rows: {len(BASEF)}",flush=True)
_pairs=[(str(s).zfill(4),str(pd.Timestamp(d).date())) for d,s in zip(BASEF["date"],BASEF["stock"])]
T.TO1=T.build_open_volume_matrix(_pairs); T.K_OPEN=1.0; LIQ=T.REAL_OPEN_CAP
print(f"open-volume matrix built; liq cap={LIQ:.0%}",flush=True)
PD=r"D:\gapfade_data"
po=pd.DataFrame(pd.read_pickle(PD+r"\price_open.pkl")); pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl"))
po.index=pd.to_datetime(po.index); pc.index=pd.to_datetime(pc.index)
_mg=(po["0050"]/pc["0050"].shift(1)-1.0); MG={d.normalize():float(v) for d,v in _mg.items() if v==v}
def day_gap(d): return MG.get(pd.Timestamp(d).normalize(),0.0)
def run(sub, ss):
    T.GROUPS={d:g for d,g in sub.groupby("date")}; T.days=sorted(sub["date"].unique())
    r=T.run(slip_scale=SLIP,date_min=S,s3=False,size_scale=ss,exposure=1.0,gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=LIQ,brake=BRAKE,capture=True)
    yrs=sorted(r["yearly"]); rets=[r["yearly"][k]/CAP0*100 for k in yrs]
    return (np.mean(rets) if rets else 0.0), r["mdd"], len(r["trades"])
GRID=[1.0,1.5,2.0,2.6,3.0,3.5,4.0,5.0,6.0,8.0]
def table(name, sub):
    print(f"\n=== {name} (gate rows {len(sub)}) ===",flush=True)
    best=None
    for ss in GRID:
        c,m,n=run(sub,ss)
        mult=ss/2.6
        tag="OK" if m>=-5.0 else ""
        if m>=-5.0 and (best is None or c>best[1]): best=(ss,c,m,n)
        star=" <== your current (+147%)" if abs(ss-2.6)<1e-9 else ""
        print(f"  size={ss:>4} ({mult:>4.2f}x) 年均 {c:+7.1f}%  MDD {m:+6.2f}%  筆 {n}  {tag}{star}",flush=True)
    if best: print(f"  >>> MAX holding MDD>=-5%: size={best[0]} ({best[0]/2.6:.2f}x) -> 年均 {best[1]:+.1f}% (MDD {best[2]:+.2f}%)",flush=True)
table("LIVE headline (no market filter, = your +147% version)", BASEF)
MKTSET=BASEF[[day_gap(d)>=MKT for d in BASEF["date"]]]
table("MARKET-FILTER variant (same headline ruler)", MKTSET)
print("\nDONE")
