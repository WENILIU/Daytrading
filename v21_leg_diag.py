# -*- coding: utf-8 -*-
"""v21_leg_diag.py - diagnose the current gap-fade short to design a complementary
DAY-TRADING second leg. Get the strategy daily P&L (headline ruler, size 2.6),
correlate with 0050, profile losing days, and measure flat-day capacity (days with
no trades = room for a second leg)."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from v13_engine import CAP0
import v13_target as T
TH=-0.012; QMIN=0.20; GAPMAX=0.08; ZTMIN=0.014; SLIP=1.0; BRAKE=((-0.03,0.30),(-0.06,0.12))
S,E="2023-05-23","2026-12-31"
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
_pairs=[(str(s).zfill(4),str(pd.Timestamp(d).date())) for d,s in zip(BASEF["date"],BASEF["stock"])]
T.TO1=T.build_open_volume_matrix(_pairs); T.K_OPEN=1.0
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
r=T.run(slip_scale=SLIP,date_min=S,s3=False,size_scale=2.6,exposure=1.0,gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=BRAKE,capture=True)
# strategy daily P&L (yuan) + trade count per day
dp={}
for (dd,code,side,notional,gross,reason,pr,ex) in r["trades"]:
    e=dp.setdefault(str(pd.Timestamp(dd).date()),[0.0,0]); e[0]+=notional*gross; e[1]+=1
sdays=sorted(dp); pnl=pd.Series({d:dp[d][0] for d in sdays}); ntr=pd.Series({d:dp[d][1] for d in sdays})
print(f"strategy active days: {len(sdays)}; avg trades/day {ntr.mean():.1f}; max/day {int(ntr.max())}",flush=True)
# all trading days in window (from 0050 index)
PD=r"D:\gapfade_data"
po=pd.DataFrame(pd.read_pickle(PD+r"\price_open.pkl")); pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl"))
po.index=pd.to_datetime(po.index); pc.index=pd.to_datetime(pc.index)
alld=[d for d in pc.index if pd.Timestamp(S)<=d<=pd.Timestamp(E)]
print(f"total trading days in window: {len(alld)}; strategy FLAT days: {len(alld)-len(sdays)} ({100*(len(alld)-len(sdays))/len(alld):.0f}%)",flush=True)
# 0050 daily return
mkt=(pc["0050"]/po["0050"]-1.0)  # intraday 0050 return (open->close)
mkt_d=pd.Series({str(d.date()):float(mkt.get(d,np.nan)) for d in alld}).dropna()
sret=(pnl/CAP0)
common=sorted(set(sret.index)&set(mkt_d.index))
a=sret[common]; b=mkt_d[common]
print(f"\ncorr(strategy daily ret, 0050 intraday ret) = {a.corr(b):+.3f}",flush=True)
# also next-day market (overnight gap) correlation
mg=(po["0050"]/pc["0050"].shift(1)-1.0); mg_d=pd.Series({str(d.date()):float(mg.get(d,np.nan)) for d in alld}).dropna()
c2=sorted(set(sret.index)&set(mg_d.index)); print(f"corr(strategy, 0050 overnight gap) = {sret[c2].corr(mg_d[c2]):+.3f}",flush=True)
# profile: strategy P&L by 0050 intraday up/down
up=[d for d in common if b[d]>0]; dn=[d for d in common if b[d]<=0]
print(f"\n0050 UP days: n={len(up)}  strategy avg {100*a[up].mean():+.3f}%/day  win {100*(a[up]>0).mean():.0f}%",flush=True)
print(f"0050 DOWN days: n={len(dn)}  strategy avg {100*a[dn].mean():+.3f}%/day  win {100*(a[dn]>0).mean():.0f}%",flush=True)
# worst days: what did market do
worst=pnl.sort_values().head(15).index
print("\nworst 15 strategy days -> 0050 intraday ret:",flush=True)
for d in worst: print(f"  {d}  strat {100*sret[d]:+.3f}%  0050 {100*mkt_d.get(d,np.nan):+.2f}%  trades {int(ntr[d])}",flush=True)
print("\nDONE")
