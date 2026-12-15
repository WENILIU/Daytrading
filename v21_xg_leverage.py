# -*- coding: utf-8 -*-
"""v21_xg_leverage.py - the "add leverage" path. For BOTH the live config (no
market filter) and the market-filter variant, scan size UP from the current live
size (2.6 = 1.0x) and report CAGR/MDD at each, marking the max CAGR that still
holds MDD>=-5%. Everything is the honest 09:01 fill + causal exit book."""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price, SLO
MKT=-0.010; CUR=SC.SIZE_SCALE
PD=r"D:\gapfade_data"
po=pd.DataFrame(pd.read_pickle(PD+r"\price_open.pkl")); pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl"))
po.index=pd.to_datetime(po.index); pc.index=pd.to_datetime(pc.index)
_mg=(po["0050"]/pc["0050"].shift(1)-1.0)
MG={d.normalize():float(v) for d,v in _mg.items() if v==v}
def day_gap(d): return MG.get(pd.Timestamp(d).normalize(), 0.0)
BARS=pickle.load(open("fill_probe/_ce_bars.pkl","rb"))["B"]
FV=pickle.load(open("fill_probe/_fv_cache.pkl","rb"))["FV"]
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)].copy()
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
GATE=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0]]
LIVE=BASE.loc[GATE].copy()
MKTSET=BASE.loc[[i for i in GATE if day_gap(BASE.at[i,"date"])>=MKT]].copy()
print(f"live gated={len(LIVE)}  market-filter gated={len(MKTSET)}  current size={CUR}",flush=True)
PANEL={}
for _,rr in T.D.iterrows():
    PANEL[(str(pd.Timestamp(rr["date"]).date()),str(rr["stock"]).zfill(4))]=(float(rr["tp"]),float(rr["lu"]),float(rr["ld"]),float(rr["tick"]))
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
def entry_fill(bars):
    gm=bars["gm"]
    i541=[j for j in range(len(gm)) if int(gm[j])==541]
    if i541: return float(bars["o"][i541[0]]),541
    i540=[j for j in range(len(gm)) if int(gm[j])==540]
    if i540: return float(bars["c"][i540[-1]]),541
    return None,None
def book(pairs):
    agg={}
    for d,y in pairs: agg[d]=agg.get(d,0.0)+y
    ds=sorted(agg); bk=float(CAP0); peak=float(CAP0); mdd=0.0; yearly={}
    for d in ds:
        bk+=agg[d]
        if bk>CAP0: bk=float(CAP0)
        peak=max(peak,bk); mdd=min(mdd,(bk-peak)/peak)
        y=d[:4]; yearly[y]=yearly.get(y,0.0)+agg[d]
    rets=[yearly[y]/CAP0*100 for y in sorted(yearly)]
    win=(100.0*sum(1 for d in ds if agg[d]>0)/len(ds)) if ds else 0.0
    return (np.mean(rets) if rets else 0.0), mdd*100.0, win
def real_book(sub, ss):
    o1,ok=T.TO1,T.K_OPEN; T.TO1=FV; T.K_OPEN=1.0
    R=T.run(slip_scale=1.0,date_min=SC.DATE_MIN,s3=False,size_scale=ss,exposure=1.0,gap_max=None,zt_min_dist=None,liq=SC.OPEN_PARTICIPATION,brake=SC.BRAKE,capture=True); T.TO1,T.K_OPEN=o1,ok
    TRr=R["trades"]; prs=[]
    for tr in TRr:
        d,code,dirn,notional,gross_e,reason,pr,ex=tr
        pv=PANEL.get((d,code)); bars=BARS.get((code,d))
        if pv is None or bars is None: prs.append((d,notional*gross_e)); continue
        tp,lu,ld,tk=pv
        fill,em=entry_fill(bars)
        if fill is None or not (fill>0): prs.append((d,notional*gross_e)); continue
        exx,_=causal_short(fill,lu,tk,tp,bars,start_mm=em)
        prs.append((d, notional*((fill-exx)/fill - 2*COST)))
    return book(prs), len(TRr)
GRID=[2.6,3.0,3.5,4.0,4.5,5.0,5.5,6.0,7.0,8.0,9.0,10.0]
def scan(name, sub):
    T.GROUPS={d:g for d,g in sub.groupby("date")}; T.days=sorted(sub["date"].unique())
    print(f"\n=== {name} (gated {len(sub)}) ===",flush=True)
    best=None
    for ss in GRID:
        (am,md,wn),n=real_book(sub,ss)
        mult=ss/CUR
        flag=""
        if md>=-5.0:
            flag="OK"
            if best is None or am>best[1]: best=(ss,am,md,wn,n)
        print(f"  size={ss:>4} ({mult:>4.2f}x) 年均 {am:+7.1f}% MDD {md:+6.2f}% 獲利日 {wn:5.1f}% 筆 {n}  {flag}",flush=True)
    if best: print(f"  >>> MAX holding MDD>=-5%: {best[1]:+.1f}% at {best[0]/CUR:.2f}x size (MDD {best[2]:+.2f}%)",flush=True)
scan("LIVE (no market filter, your current strategy)", LIVE)
scan("MARKET-FILTER variant", MKTSET)
print("\nDONE")
