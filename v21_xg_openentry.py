# -*- coding: utf-8 -*-
"""v21_xg_openentry.py - is the 09:00 (open) entry achievable, or is >200% lookahead?
Three arms, identical causal exit, only selection + fill price differ:
  L  lookahead : select WITH price_dir<-0.012 (09:01 signal), fill at 09:00 OPEN  -> the user's >200%
  H  honest    : select WITH price_dir<-0.012, fill at 09:01                       -> the 147% headline
  C  real-09:00: select WITHOUT price_dir (09:00-observable: model+gap+zt only), fill at 09:00 OPEN
Arm C is the only one a live trader can actually do at 09:00. Report CAGR/MDD per size.
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price, SLO
BARS=pickle.load(open("fill_probe/_ce_bars.pkl","rb"))["B"]
FV=pickle.load(open("fill_probe/_fv_cache.pkl","rb"))["FV"]
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)].copy()
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
def gate(rr, use_price_dir):
    pq=None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])
    if pq is None or pq<SC.PRED_Q_MIN: return False
    ag=abs(float(rr["adj_gap"])) if rr["adj_gap"]==rr["adj_gap"] else 0.0
    if ag>SC.GAP_MAX_SHORT: return False
    if float(rr["_zt"])<SC.ZT_MIN_DIST: return False
    if use_price_dir:
        pd_=float(rr["price_dir"]) if rr["price_dir"]==rr["price_dir"] else 0.0
        if not (pd_<SC.S3_MAX_VS_OPEN): return False
    return True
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
def fill_at(bars, which):
    gm=bars["gm"]
    if which=="open0900":
        i=[j for j in range(len(gm)) if int(gm[j])==540]
        return float(bars["o"][i[0]]) if i else None
    else:
        i=[j for j in range(len(gm)) if int(gm[j])==541]
        if i: return float(bars["o"][i[0]])
        i=[j for j in range(len(gm)) if int(gm[j])==540]
        return float(bars["c"][i[-1]]) if i else None
def run_arm(use_price_dir, fillwhich):
    keep=[i for i,rr in Bt.iterrows() if gate(rr, use_price_dir)]
    Dw=BASE.loc[keep]
    prs=[]
    for _,rr in Dw.iterrows():
        code=str(rr["stock"]).zfill(4); d=str(pd.Timestamp(rr["date"]).date())
        bars=BARS.get((code,d))
        if bars is None: continue
        fill=fill_at(bars, fillwhich)
        if fill is None or not (fill>0): continue
        ex,_=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=541)
        r=(fill-ex)/fill-2*COST
        # notional: 10% of real 09:01 fill value (same cap as headline), capped by account
        prs.append((d,r))
    return prs
def book(prs, size):
    # equal notional per trade scaled by size, capped so daily deployed <= CAP0 (proxy)
    agg={}
    for d,r in prs: agg[d]=agg.get(d,0.0)+r
    ds=sorted(agg); bk=float(CAP0); peak=float(CAP0); mdd=0.0; yearly={}
    per_day=CAP0*min(size,4.0)/max(1.0, (max(len([1 for dd,r in prs if dd==x]) for x in set(d for d,_ in prs)) if prs else 1))
    for d in ds:
        day_r=agg[d]*size*0.5  # scale daily return by size (rough exposure proxy)
        bk+=bk*min(day_r,0.5)
        if bk>CAP0: bk=float(CAP0)
        peak=max(peak,bk); mdd=min(mdd,(bk-peak)/peak)
        y=d[:4]; yearly[y]=yearly.get(y,0.0)
    # simpler: report per-trade mean, win, and daily-return distribution tail
    rs=np.array([r for _,r in prs])
    return len(prs), rs.mean()*100, (rs>0).mean()*100, np.percentile(rs,5)*100
print("arm  trades  mean%/trade  win%  p5%")
for tag,upd,fw in [("L lookahead(09:01選+09:00價)",True,"open0900"),("H honest(09:01選+09:01價)",True,"0901"),("C real-09:00(無price_dir+09:00價)",False,"open0900")]:
    prs=run_arm(upd,fw)
    n,m,w,p5=book(prs,1.0)
    print(f"{tag}: n={n} mean {m:+.3f}% win {w:.1f}% p5 {p5:.2f}%",flush=True)
print("DONE")
