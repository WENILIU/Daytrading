# -*- coding: utf-8 -*-
"""v21_xg_confirm.py - improve the S3 exhaustion confirmation using the FULL 09:00
bar shape/volume (all known at 09:00:59, entry still at 09:01:00 -> no lookahead,
no extra delay). On top of the current price_dir<-0.012 gate, does the bar SHAPE
(upper-wick rejection, close-location-in-range, retrace-from-high, opening-volume
share) predict PnL? If yes, tightening the gate with the best shape raises win/CAGR.
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import COST, snap_price, SLO
BARS=pickle.load(open("fill_probe/_ce_bars.pkl","rb"))["B"]
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)].copy()
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0]]
Dw=BASE.loc[keep].copy()
def causal_short(pr,lu,tk,tp,bars,start_mm=541):
    tpp=snap_price(pr*(1-tp)); slp=min(snap_price(pr*(1+SLO)),round(lu-tk,2))
    h=bars["h"]; l=bars["l"]; o=bars["o"]; c=bars["c"]; gm=bars["gm"]
    for j in range(len(gm)):
        m=int(gm[j])
        if m<start_mm: continue
        if m>805: break
        tp_hit=l[j]<=tpp; sl_hit=h[j]>=slp
        if tp_hit and sl_hit: return slp,"SL"
        if tp_hit: return tpp,"TP"
        if sl_hit: return (max(slp,o[j]) if o[j]>slp else slp),"SL"
    idx=[j for j in range(len(gm)) if 541<=int(gm[j])<=805]
    if not idx: return float(c[-1]),"FC"
    px=float(h[idx[-1]])
    if px>=lu-1e-9:
        no=bars.get("next_open")
        if no==no and no and no>0: return float(no),"PIN"
    return px,"FC"
rows=[]
for _,rr in Dw.iterrows():
    code=str(rr["stock"]).zfill(4); d=str(pd.Timestamp(rr["date"]).date())
    bars=BARS.get((code,d))
    if bars is None: continue
    gm=bars["gm"]; o=bars["o"]; h=bars["h"]; l=bars["l"]; c=bars["c"]; v=bars["v"]
    i0=[j for j in range(len(gm)) if int(gm[j])==540]
    if not i0: continue
    j0=i0[0]; o0=float(o[j0]); h0=float(h[j0]); l0=float(l[j0]); c0=float(c[j0]); v0=float(v[j0])
    vt=float(np.sum(v))
    if not (o0>0 and c0>0 and vt>0): continue
    fill=c0  # 09:01 entry = 09:00 bar close
    rng=h0-l0
    close_loc=(c0-l0)/rng if rng>0 else 0.5
    upper_wick=(h0-max(o0,c0))/o0
    retrace=(h0-c0)/h0
    v0_share=v0/vt
    range0=rng/o0
    ex,_=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=541)
    r=(fill-ex)/fill-2*COST
    rows.append((d,code,r,close_loc,upper_wick,retrace,v0_share,range0,float(rr["price_dir"])))
R=pd.DataFrame(rows,columns=["date","code","r","close_loc","upper_wick","retrace","v0_share","range0","price_dir"])
R=R.dropna(subset=["r"])
print(f"trades {len(R)}  overall mean {R['r'].mean()*100:+.3f}% win {(R['r']>0).mean()*100:.1f}%",flush=True)
for feat in ["close_loc","upper_wick","retrace","v0_share","range0"]:
    S=R.dropna(subset=[feat]).copy()
    if len(S)<200: print(feat,"few"); continue
    S["_q"]=pd.qcut(S[feat].rank(method="first"),5,labels=False)
    g=S.groupby("_q").agg(n=("r","size"),mean_pct=("r",lambda x:x.mean()*100),win_pct=("r",lambda x:(x>0).mean()*100),p5=("r",lambda x:np.percentile(x,5)*100))
    print(f"\n=== {feat} quintiles (0=low .. 4=high) ===")
    print(g.round(3).to_string())
print("\nDONE")
