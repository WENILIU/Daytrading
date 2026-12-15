# -*- coding: utf-8 -*-
"""v21_leg_revlong.py - mean-reversion LONG second leg: buy the first-hour LOSERS
(bottom-K by 09:00->10:00 return), bet on the intraday bounce, exit 13:25. This is
aligned with the market's mean-reverting nature (unlike momentum) and is LONG, so it
may complement the short-market fade. Reuses the cached 1m features."""
import os, pickle, sys, io
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd
from v13_engine import COST
feats=pickle.load(open("fill_probe/_mom_feat.pkl","rb"))
print(f"features: {len(feats)} stock-days",flush=True)
byday={}
for (c,ds),f in feats.items():
    if f["o0"]<=0 or f["entry"]<=0: continue
    mom=f["p1000"]/f["o0"]-1.0
    byday.setdefault(ds,[]).append((mom,c,f))
def build(K, mode, tp=None, sl=None):
    daily={}
    for ds,lst in byday.items():
        if len(lst)<10: continue
        lst.sort(reverse=(mode=="mom"))
        pick=lst[:K]
        net=0.0; nw=0
        for mom,c,f in pick:
            entry=f["entry"]
            if mode=="rev":  # long the loser: bet up
                ex=f["exit"]; r=ex/entry-1.0
                if tp is not None:  # cap/floor via intraday hi/lo (conservative: assume SL first if both touched)
                    hit_tp=f["hi"]>=entry*(1+tp); hit_sl=f["lo"]<=entry*(1-sl)
                    if hit_sl: r=-sl
                    elif hit_tp: r=tp
            else:
                r=f["exit"]/entry-1.0
            net+=r-2*COST; nw+=1
        if nw>0: daily[ds]=net/nw
    return pd.Series(daily)
def book(ret):
    ds=sorted(ret.index); eq=1.0; peak=1.0; mdd=0.0; yearly={}
    for d in ds:
        eq+=ret[d]; peak=max(peak,eq); mdd=min(mdd,(eq-peak)/peak); yearly[d[:4]]=yearly.get(d[:4],0.0)+ret[d]
    yrs=sorted(yearly); rets=[yearly[y]*100 for y in yrs]
    return (np.mean(rets) if rets else 0.0), mdd*100.0, (100.0*sum(1 for d in ds if ret[d]>0)/len(ds)) if ds else 0.0, len(ds)
print("\n=== mean-reversion LONG (buy first-hour losers) ===",flush=True)
for K in [3,5,10]:
    for tp,sl in [(None,None),(0.03,0.02),(0.05,0.03)]:
        ret=build(K,"rev",tp,sl); c,m,w,n=book(ret)
        tag=f"TP{tp}/SL{sl}" if tp else "hold2close"
        print(f"  K={K} {tag}: 年均 {c:+.1f}%  MDD {m:+.2f}%  獲利日 {w:.1f}%  days {n}",flush=True)
# save best simple (hold to close, K=5) daily returns for combination
pickle.dump(build(5,"rev").to_dict(),open("fill_probe/_revlong_ret.pkl","wb"))
print("saved _revlong_ret.pkl")
print("DONE")
