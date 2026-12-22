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
# shipped selection: pred_q>=0.20 AND S3 price_dir < -0.012 (strategy_core.S3_MAX_VS_OPEN)
Dw=BASE[(BASE["pred_q"]>=0.20)&(BASE["price_dir"]<-0.012)]
T.GROUPS={d:g for d,g in Dw.groupby("date")}; T.days=sorted(Dw["date"].unique())
r=T.run(slip_scale=1.0, date_min=DMIN, s3=False, size_scale=2.6, exposure=1.0,
        liq=0.10, capture=True)
yrs=sorted(r["yearly"]); rets=[r["yearly"][k]/T.CAP0*100 for k in yrs]
tr=r["trades"]
win=sum(1 for t in tr if t[3]*t[4]>0); wr=100.0*win/len(tr) if tr else float("nan")
# 38-day subset
sub=[t for t in tr if t[0] in defer]
sub_y=sum(t[3]*t[4] for t in sub); sub_win=sum(1 for t in sub if t[3]*t[4]>0)
tag=os.environ.get("V13_SIG","signals_v13.pkl")
print("SIG=%s"%tag)
print("  headline: MDD %+.2f%%  annual %+.1f%%  win %.1f%%  trades %d  per_day %.1f"%(
    r["mdd"], np.mean(rets), wr, len(tr), r["per_day"]))
print("  yearly:", " ".join("%d %+.0f"%(k,v) for k,v in zip(yrs,rets)))
print("  38-deferred-day subset: trades %d  win %d (%.1f%%)  netYuan %+.0f  (%.3f%% of 450w)"%(
    len(sub), sub_win, 100.0*sub_win/len(sub) if sub else 0, sub_y, sub_y/4_500_000*100))
