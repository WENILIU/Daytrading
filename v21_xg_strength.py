# -*- coding: utf-8 -*-
"""v21_xg_strength.py - test 小哥 "隔日沖最怕的對象/秒鎖漲停" as a no-lookahead
NEGATIVE filter on the S3 short book. Hypothesis: the worst shorts (the MDD
drivers) are the stocks that most often lock limit-up / are strongest. Excluding
them should cut tail losses -> lower MDD -> allow bigger size -> higher CAGR.
Stage 1 (cheap): per-trade real edge by strength-feature decile. No engine sizing.
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price, SLO
MKT=-0.010
PD=r"D:\gapfade_data"
po=pd.DataFrame(pd.read_pickle(PD+r"\price_open.pkl")); pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl"))
po.index=pd.to_datetime(po.index); pc.index=pd.to_datetime(pc.index)
_mg=(po["0050"]/pc["0050"].shift(1)-1.0)
MG={d.normalize():float(v) for d,v in _mg.items() if v==v}
def day_gap(d): return MG.get(pd.Timestamp(d).normalize(), 0.0)
BARS=pickle.load(open("fill_probe/_ce_bars.pkl","rb"))["B"]
FV=pickle.load(open("fill_probe/_fv_cache.pkl","rb"))["FV"]
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)]
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0] and day_gap(rr["date"])>=MKT]
Dw=BASE.loc[keep].copy()
print(f"gated+marketkept trades: {len(Dw)}",flush=True)
def causal_short(pr,lu,tk,tp,bars,start_mm=542):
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
    idx=[j for j in range(len(gm)) if 542<=int(gm[j])<=805]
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
    gm=bars["gm"]
    i541=[j for j in range(len(gm)) if int(gm[j])==541]
    if i541: fill=float(bars["o"][i541[0]]); em=541
    else:
        i540=[j for j in range(len(gm)) if int(gm[gj:=j])==540] if False else [j for j in range(len(gm)) if int(gm[j])==540]
        if not i540: continue
        fill=float(bars["c"][i540[-1]]); em=541
    if not (fill>0): continue
    ex,_=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=em)
    r=(fill-ex)/fill-2*COST
    rows.append((d,code,r,rr["lock_rate_up_250"],rr["touch_rate_up_250"],rr["vol_ratio"],rr["gapup_60"],rr["ret_20"],rr["dist_hi60"],rr["lock_rate_up_500"]))
R=pd.DataFrame(rows,columns=["date","code","r","lock250","touch250","volr","gapup60","ret20","disthi60","lock500"])
R=R.dropna(subset=["r"])
print(f"trades with real fill+exit: {len(R)}  overall mean {R['r'].mean()*100:+.3f}%  win {(R['r']>0).mean()*100:.1f}%",flush=True)
for feat in ["lock250","touch250","volr","gapup60","ret20","disthi60","lock500"]:
    try:
        R["_q"]=pd.qcut(R[feat].rank(method="first"),5,labels=False)
    except Exception as e:
        print(feat,"qcut fail",e); continue
    g=R.groupby("_q").agg(n=("r","size"),mean_pct=("r",lambda x:x.mean()*100),win_pct=("r",lambda x:(x>0).mean()*100),p5_pct=("r",lambda x:np.percentile(x,5)*100))
    print(f"\n=== {feat} quintiles (0=low .. 4=high) ===")
    print(g.round(3).to_string())
print("\nDONE")
