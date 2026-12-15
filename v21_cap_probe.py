# -*- coding: utf-8 -*-
"""Probe: is the 4.5M exposure cap the binding constraint? Deployed notional/day."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T, strategy_core as SC
from v13_engine import CAP0
ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
DMIN=SC.DATE_MIN; CAP=SC.OPEN_PARTICIPATION; BRAKE=SC.BRAKE
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(DMIN))&(~D["blocked"].values)]
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
_keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0]]
Dw=BASE.loc[_keep]
FV=pickle.load(open("fill_probe/_fv_cache.pkl","rb"))["FV"]
def deployed(ss):
    o1,ok=T.TO1,T.K_OPEN; T.GROUPS={d:g for d,g in Dw.groupby("date")}; T.days=sorted(Dw["date"].unique())
    T.TO1=FV; T.K_OPEN=1.0
    R=T.run(slip_scale=1.0,date_min=DMIN,s3=False,size_scale=ss,exposure=1.0,gap_max=None,zt_min_dist=None,liq=CAP,brake=BRAKE,capture=True); T.TO1,T.K_OPEN=o1,ok
    agg={}
    for tr in R["trades"]:
        d=tr[0]; agg[d]=agg.get(d,0.0)+float(tr[3])
    return pd.Series(agg)
out=io.StringIO()
for ss in [2.0,4.0,5.0,8.0]:
    s=deployed(ss)
    frac_cap=(s>=0.98*CAP0).mean()
    print(f"size={ss}: days={len(s)}  mean_deploy={s.mean()/1e6:.2f}M  median={s.median()/1e6:.2f}M  p90={s.quantile(.9)/1e6:.2f}M  max={s.max()/1e6:.2f}M  %days_at_cap(>=98%)={frac_cap*100:.1f}%", file=out)
open("_cap_probe.txt","w",encoding="utf-8").write(out.getvalue()); print("done")
