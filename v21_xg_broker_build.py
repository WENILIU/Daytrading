# -*- coding: utf-8 -*-
"""v21_xg_broker_build.py - consolidate per-branch (分點) CSVs into a single
(date, stock) -> total buy/sell/net panel for the 小哥 出貨股/關鍵分點 factor.
Accumulate into a dict keyed by (date,stock) to stay memory-light (only ~2M pairs).
Keep 4-digit numeric stock_ids (common stocks). Cache to fill_probe/_broker_net.pkl.
"""
import os, glob, sys, io, time, pickle
from collections import defaultdict
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import pandas as pd, numpy as np
SRC=r"D:\AI專案\StockAgent\finlab\database\broker_separated"
OUT=r"fill_probe/_broker_net.pkl"
files=sorted(glob.glob(os.path.join(SRC,"*.csv")))
print(f"files={len(files)}",flush=True)
acc=defaultdict(lambda:[0.0,0.0])  # (date,stock)->[buy,sell]
t0=time.time()
for i,f in enumerate(files):
    try:
        df=pd.read_csv(f,usecols=["date","stock_id","buy","sell"],dtype={"stock_id":str})
    except Exception as e:
        print("skip",os.path.basename(f),e,flush=True); continue
    df["stock_id"]=df["stock_id"].str.strip()
    m=df["stock_id"].str.fullmatch(r"\d{4}")
    df=df[m]
    if df.empty: 
        if i%100==0: print(f"{i}/{len(files)} elapsed {time.time()-t0:.0f}s",flush=True)
        continue
    g=df.groupby(["date","stock_id"],sort=False)[["buy","sell"]].sum()
    for (d,s),(b,sl) in g.iterrows():
        a=acc[(d,s)]; a[0]+=float(b); a[1]+=float(sl)
    if i%100==0: print(f"{i}/{len(files)} pairs={len(acc)} elapsed {time.time()-t0:.0f}s",flush=True)
print(f"done parse pairs={len(acc)} elapsed {time.time()-t0:.0f}s",flush=True)
keys=list(acc.keys())
buy=np.array([acc[k][0] for k in keys]); sell=np.array([acc[k][1] for k in keys])
P=pd.DataFrame({"date":[k[0] for k in keys],"stock":[k[1] for k in keys],"buy":buy,"sell":sell})
P["net"]=P["sell"]-P["buy"]  # >0 = net selling (出貨)
P["stock"]=P["stock"].str.zfill(4)
P.to_pickle(OUT)
print(f"saved {OUT} rows={len(P)} date_min={P['date'].min()} date_max={P['date'].max()}",flush=True)
print("DONE")
