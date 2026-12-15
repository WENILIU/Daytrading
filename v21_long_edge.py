# -*- coding: utf-8 -*-
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS"]: os.environ[k]="1"
import sys, io; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
from v13_engine import COST
out=io.StringIO()
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
D=D[D["_d"]>=pd.Timestamp("2023-05-23")]
L=D[(D["direction"]=="LONG")].copy()
# gap-down long gate: meaningful gap down + bounced up by 09:01 (seller exhaustion) + not near limit + model likes it
GAPDN=-0.02; BOUNCE=0.005
L["e0901"]=L["entry"]*(1.0+L["price_dir"])
sel=L[(L["adj_gap"]<GAPDN)&(L["price_dir"]>BOUNCE)&(L["zt_dist"]>0.014)&(L["pred_q"]>=0.2)&(~L["blocked"].values)]
sel=sel.copy(); sel["long_ret"]=sel["day_close"]/sel["e0901"]-1.0-2*COST
print("gap-down-long candidates:", len(sel), " days:", sel["_d"].nunique(), file=out)
print("long_ret mean %.3f%%  median %.3f%%  win %.1f%%  std %.2f%%"%(sel["long_ret"].mean()*100, sel["long_ret"].median()*100, (sel["long_ret"]>0).mean()*100, sel["long_ret"].std()*100), file=out)
# daily aggregate of the long leg
ld=sel.groupby("_d").agg(n=("long_ret","size"), mean=("long_ret","mean"), sum=("long_ret","sum"))
# S3 daily book from real trades CSV
s3=pd.read_csv("v21_trades_2023-05-23_2026-12-31_size2.6_real.csv")
s3.columns=["date","code","dir","rank","status","notional","o1","h1","l1","c1","v1","o2","h2","l2","c2","v2","src_min","real_entry","exit_min","real_exit","exit_reason","xo","xh","xl","xc","xv","real_pct","real_yuan","bt_entry","bt_exit","bt_reason","bt_pct","bt_yuan","bt_minus_real"]
s3["date"]=pd.to_datetime(s3["date"])
s3d=s3.groupby("date").agg(s3_sum=("real_pct","sum"), s3_n=("real_pct","size"))
j=ld.join(s3d, how="outer")
both=j.dropna(subset=["mean","s3_sum"])
print("\ncorr(long_daily_mean, S3_daily_sum)=", round(np.corrcoef(both["mean"],both["s3_sum"])[0,1],3), file=out)
# does the long fire on days S3 is idle/weak?
j["s3_n"]=j["s3_n"].fillna(0)
print("long signals on days S3_n<=2:", int((j[(j['s3_n']<=2)]["n"].fillna(0)>0).sum()), "of", int((j['n'].fillna(0)>0).sum()), "long-active days", file=out)
print("long mean_ret on S3-idle days (s3_n<=2):", round(j[(j['s3_n']<=2)&(j['n'].fillna(0)>0)]["mean"].mean()*100,3), "%", file=out)
print("long mean_ret on S3-active days (s3_n>2):", round(j[(j['s3_n']>2)&(j['n'].fillna(0)>0)]["mean"].mean()*100,3), "%", file=out)
open("_long_edge.txt","w",encoding="utf-8").write(out.getvalue()); print("done")
