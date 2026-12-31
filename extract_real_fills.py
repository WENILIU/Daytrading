# -*- coding: utf-8 -*-
"""Rebuild verify_1m_trades (real 09:01 fills) for the full recent window from
_scored_universe_recent.pkl + by-date 1m. Reproduces the original methodology:
base-universe SHORT + S3(price_dir<-1.2%) + real-fill sim via v13_engine.exit_of_legal."""
import os, sys, io, csv, glob, pickle
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd
from v13_engine import exit_of_legal
from v13_executable import FC_COST, SL_COST
from v13_target import PIN_SHORT_MEASURED, PIN_LONG_MEASURED, COST

DATA=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date"
OUT=r"D:\Codex\2026-12-19\new-chat\outputs\verify_1m_trades_full.csv"
S,E="2026-11-23","2026-12-30"
S3=-0.012; TP=0.12; ENTRY_MIN,FC_MIN=541,805

sc=pd.read_pickle("_scored_universe_recent.pkl")
sc["date"]=pd.to_datetime(sc["date"]).dt.strftime("%Y-%m-%d")
sc["stock"]=sc["stock"].astype(str).str.zfill(4)
sc=sc[(sc["date"]>=S)&(sc["date"]<=E)&(sc["direction"]=="SHORT")]
print("scored SHORT candidates in window:",len(sc),flush=True)

def load_day(ds):
    f=os.path.join(DATA,ds+".csv")
    if not os.path.exists(f): return {}
    d={}
    with open(f,encoding="utf-8-sig",newline="") as fh:
        rdr=csv.reader(fh); next(rdr)
        for r in rdr:
            if len(r)!=10: continue
            code=r[3].zfill(4); t=r[2]
            try:
                o=float(r[5]); h=float(r[6]); l=float(r[7]); c=float(r[8])
            except: continue
            hh,mm=t.split(":"); mn=int(hh)*60+int(mm)
            d.setdefault(code,[]).append((mn,o,h,l,c))
    for k in d: d[k]=sorted(d[k])
    return d

rows=[]
for ds, day in ((ds, load_day(ds)) for ds in sorted(sc["date"].unique())):
    g=sc[sc["date"]==ds]
    for _,r in g.iterrows():
        code=r["stock"]; bars=day.get(code)
        if not bars: continue
        b0=[b for b in bars if b[0]==540]; b1=[b for b in bars if b[0]==541]
        if not b0 or not b1: continue
        OP=b0[0][1]; entry=b1[0][1]; c01=b1[0][4]
        if not(np.isfinite(OP) and OP>0 and np.isfinite(entry) and entry>0): continue
        pdir=(c01-OP)/OP
        if not (pdir < S3): continue
        post=[b for b in bars if ENTRY_MIN < b[0] <= FC_MIN]
        if not post: continue
        hi=max(b[2] for b in post); lo=min(b[3] for b in post); cl=post[-1][4]
        lu=float(r["lu"]); ld=float(r["ld"]); tk=float(r["tick"])
        ex,_,_,reason,gross=exit_of_legal("SHORT",entry,hi,lo,cl,lu,ld,tk,TP)
        if reason=="13:25 強制平倉": gross-=FC_COST
        elif reason.startswith("停損"): gross-=SL_COST
        gross-=2*COST
        if cl>=lu-1e-9: gross-=PIN_SHORT_MEASURED
        rows.append(dict(日期=ds,股票=code,開盤價OP=round(OP,3),
            adj_gap_pct=round(float(r["adj_gap"])*100,2),price_dir_pct=round(pdir*100,2),
            zt_dist_pct=round(float(r["zt_dist"])*100,2),真實進場0901=round(entry,3),
            真實出場價=round(ex,3),出場原因=reason,真實淨pct=round(gross*100,3),
            開盤到0901逆勢pct=round((OP-entry)/OP*100,3)))

df=pd.DataFrame(rows).sort_values(["日期","真實淨pct"]).reset_index(drop=True)
df.to_csv(OUT,index=False,encoding="utf-8-sig")
print("WROTE",OUT,len(df),"rows /",df["日期"].nunique(),"days")
print("per-date counts:"); print(df["日期"].value_counts().sort_index().to_string())
