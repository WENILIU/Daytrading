import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8")
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
DMIN="2023-05-23"
DEF=r"D:\Codex\2026-12-19\new-chat\outputs\_defer_2025.csv"
defer=set(pd.read_csv(DEF)["date"])
BASE=T.D[(pd.to_datetime(T.D["date"])>=pd.Timestamp(DMIN))&(~T.D["blocked"].values)]
Dw=BASE[(BASE["pred_q"]>=0.20)&(BASE["price_dir"]<-0.012)]
T.GROUPS={d:g for d,g in Dw.groupby("date")}; T.days=sorted(Dw["date"].unique())
r=T.run(slip_scale=1.0, date_min=DMIN, s3=False, size_scale=2.6, exposure=1.0, liq=0.10, capture=True)
tr=r["trades"]
per={}
for t in tr:
    if t[0] in defer: per[t[0]]=per.get(t[0],0.0)+t[3]*t[4]
tag=os.environ.get("V13_SIG","signals_v13.pkl").replace(".pkl","")
pd.Series(per).sort_index().to_csv("_rescore_subset_%s.csv"%tag)
print("wrote _rescore_subset_%s.csv  days=%d  total=%+.0f"%(tag,len(per),sum(per.values())))
