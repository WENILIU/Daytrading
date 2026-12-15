# -*- coding: utf-8 -*-
"""v21_xg_round.py - test 小哥 "整數關卡 A轉" (round-number resistance rejection)
as a no-lookahead quality filter on the S3 short book. Observable at 09:00/09:01:
attacked_high = max high of the 09:00 auction bar (gm<=540). A round level R is a
price-scaled grid multiple. "rejection" = attacked_high is just below R (attacked
it) AND entry(09:01) is below attacked_high (got pushed back). Check per-trade edge.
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
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)]
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0] and day_gap(rr["date"])>=MKT]
Dw=BASE.loc[keep].copy()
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
def grid(p):
    # price-scaled round-number grid (approximate TWSE round levels)
    if p<50: return 0.5
    if p<100: return 1.0
    if p<500: return 5.0
    if p<2000: return 10.0
    return 50.0
rows=[]
for _,rr in Dw.iterrows():
    code=str(rr["stock"]).zfill(4); d=str(pd.Timestamp(rr["date"]).date())
    bars=BARS.get((code,d))
    if bars is None: continue
    gm=bars["gm"]; h=bars["h"]
    i541=[j for j in range(len(gm)) if int(gm[j])==541]
    if i541: fill=float(bars["o"][i541[0]]); em=541
    else:
        i540=[j for j in range(len(gm)) if int(gm[j])==540]
        if not i540: continue
        fill=float(bars["c"][i540[-1]]); em=541
    if not (fill>0): continue
    # attacked high observable at 09:00:59 = max high of bars with gm<=540
    a0=[j for j in range(len(gm)) if int(gm[j])<=540]
    if not a0: continue
    att=float(max(h[j] for j in a0))
    g=grid(fill)
    R=np.ceil(att/g)*g            # next round level at/above the attack
    dist_to_round=(R-att)/fill    # how close the attack got to the round level
    rejected = fill < att         # pushed back from the high
    ex,_=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=em)
    r=(fill-ex)/fill-2*COST
    rows.append((d,code,r,att,fill,dist_to_round,rejected))
R=pd.DataFrame(rows,columns=["date","code","r","att","fill","dist_round","rejected"])
R=R.dropna(subset=["r"])
print(f"trades: {len(R)}  overall mean {R['r'].mean()*100:+.3f}%  win {(R['r']>0).mean()*100:.1f}%",flush=True)
# rejection split
for lab,sub in [("rejected( pushed back )",R[R.rejected]),("not rejected",R[~R.rejected])]:
    print(f"{lab}: n={len(sub)} mean {sub['r'].mean()*100:+.3f}% win {(sub['r']>0).mean()*100:.1f}% p5 {np.percentile(sub['r'],5)*100:.2f}%")
# proximity to round level (only among rejected) - closer to round = stronger A轉?
Rj=R[R.rejected].copy()
try:
    Rj["_q"]=pd.qcut(Rj["dist_round"].rank(method="first"),5,labels=False)
    g=Rj.groupby("_q").agg(n=("r","size"),mean_pct=("r",lambda x:x.mean()*100),win_pct=("r",lambda x:(x>0).mean()*100))
    print("\n=== rejected: distance-to-round quintiles (0=closest/attacked round .. 4=farthest) ===")
    print(g.round(3).to_string())
except Exception as e:
    print("qcut fail",e)
print("\nDONE")
