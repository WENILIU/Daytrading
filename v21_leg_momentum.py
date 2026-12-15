# -*- coding: utf-8 -*-
"""v21_leg_momentum.py - test an INDEPENDENT day-trading second leg: intraday
momentum LONG. Each day rank a liquid universe by 09:00->10:00 return (known at
10:00, no lookahead), long the top-K at 10:01, exit 13:25. Real 1m fills. Standalone
CAGR/MDD, correlation with the gap-fade short, and the combined book. This is the
complement the diagnostic pointed to (the short loses on up/momentum days)."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io, pickle, hashlib; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
from v13_engine import CAP0, COST
ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
ONEF={f[:-8]:os.path.join(ONE,f) for f in os.listdir(ONE)} if os.path.isdir(ONE) else {}
S,E="2023-05-23","2026-12-31"; N=120; K=5
PD=r"D:\gapfade_data"
pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl")); pv=pd.DataFrame(pd.read_pickle(PD+r"\price_vol.pkl"))
pc.index=pd.to_datetime(pc.index); pv.index=pd.to_datetime(pv.index)
sel=[d for d in pc.index if pd.Timestamp(S)<=d<=pd.Timestamp(E)]
dv=(pc.loc[sel].astype(float)*pv.loc[sel].astype(float)*1000.0)  # dollar volume
med=dv.median()
uni=[c for c in med.sort_values(ascending=False).index if c in ONEF and not c.endswith("R") and len(c)==4 and c[0].isdigit()][:N]
print(f"universe: top {len(uni)} liquid stocks by dollar volume",flush=True)
# extract per (stock,day): open0900, px1000, entry1001, exit1325, hi/lo 1001..1325
CACHE="fill_probe/_mom_feat.pkl"; feats={}
if os.path.exists(CACHE):
    feats=pickle.load(open(CACHE,"rb")); print(f"feature cache hit: {len(feats)} stock-days",flush=True)
if len(feats)<len(uni)*50:
    feats={}
    for i,c in enumerate(uni):
        p=ONEF.get(c)
        if not p: continue
        try: m=pd.read_parquet(p, columns=["time","open","high","low","close"])
        except Exception: continue
        t=pd.to_datetime(m["time"]); mm=(t.dt.hour*60+t.dt.minute).values; dd=t.dt.normalize()
        o=m["open"].values.astype(float); h=m["high"].values.astype(float); l=m["low"].values.astype(float); cl=m["close"].values.astype(float)
        for dt,g in m.assign(_m=mm,_d=dd).groupby("_d"):
            if not (pd.Timestamp(S)<=dt<=pd.Timestamp(E)): continue
            gm=g["_m"].values; idx_o=np.where(gm==540)[0]; idx_1000=np.where(gm==600)[0]; idx_1001=np.where(gm==601)[0]
            af=np.where((gm>=601)&(gm<=805))[0]
            if len(idx_o)==0 or len(idx_1000)==0 or len(idx_1001)==0 or len(af)==0: continue
            ds=str(dt.date())
            feats[(c,ds)]=dict(o0=float(o[idx_o[0]]), p1000=float(cl[idx_1000[-1]]), entry=float(o[idx_1001[0]]),
                exit=float(cl[af[-1]]), hi=float(h[af].max()), lo=float(l[af].min()))
        if (i+1)%30==0: print(f"  read {i+1}/{len(uni)}...",flush=True)
    pickle.dump(feats,open(CACHE,"wb")); print(f"features built: {len(feats)} stock-days",flush=True)
# build daily momentum book
byday={}
for (c,ds),f in feats.items():
    if f["o0"]<=0: continue
    mom=f["p1000"]/f["o0"]-1.0
    byday.setdefault(ds,[]).append((mom,c,f))
daily={}
for ds,lst in byday.items():
    if len(lst)<10: continue
    lst.sort(reverse=True)
    top=lst[:K]; net=0.0; nw=0
    for mom,c,f in top:
        entry=f["entry"]
        if entry<=0: continue
        r=f["exit"]/entry-1.0-2*COST
        net+=r; nw+=1
    if nw>0: daily[ds]=net/nw  # equal weight, full capital across K
ds_s=sorted(daily); mom_ret=pd.Series({d:daily[d] for d in ds_s})
def book(ret):
    ds=sorted(ret.index); eq=1.0; peak=1.0; mdd=0.0; yearly={}
    for d in ds:
        eq+=ret[d]; peak=max(peak,eq); mdd=min(mdd,(eq-peak)/peak); yearly[d[:4]]=yearly.get(d[:4],0.0)+ret[d]
    yrs=sorted(yearly); rets=[yearly[y]*100 for y in yrs]
    return (np.mean(rets) if rets else 0.0), mdd*100.0, (100.0*sum(1 for d in ds if ret[d]>0)/len(ds)) if ds else 0.0, len(ds)
c,m,w,n=book(mom_ret)
print(f"\nMOMENTUM LONG standalone: 年均 {c:+.1f}%  MDD {m:+.2f}%  獲利日 {w:.1f}%  active {n} days",flush=True)
for lev in [1.0,1.5,2.0,2.5,3.0]:
    cc,mm,_,_=book(mom_ret*lev); print(f"  x{lev}: 年均 {cc:+.1f}%  MDD {mm:+.2f}%",flush=True)
pickle.dump({"mom":mom_ret.to_dict()},open("fill_probe/_mom_ret.pkl","wb"))
print("DONE")
