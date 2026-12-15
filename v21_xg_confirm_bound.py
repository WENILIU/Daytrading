# -*- coding: utf-8 -*-
"""v21_xg_confirm_bound.py - UPPER BOUND on the value of better exhaustion
confirmation. Base = current gate + market filter (the +138% honest book).
For each trade, ask: one minute AFTER entry, is price still going my way
(down)? That is exactly what tick/sub-minute data would let you confirm.
These filters are LOOKAHEAD (not tradeable) - they measure the theoretical
ceiling so we can decide if getting tick data is worth it."""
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
BASE=D[(D["_d"]>=pd.Timestamp(SC.DATE_MIN))&(~D["blocked"].values)].copy()
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0] and day_gap(rr["date"])>=MKT]
Dw=BASE.loc[keep].copy()
print(f"base gated+market trades: {len(Dw)}",flush=True)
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
def conf_flags(code,d):
    """Return (c1,c2): c1 = 1 bar after entry still below entry price;
    c2 = 2 bars after entry still below entry price. None if undecidable."""
    bars=BARS.get((code,d))
    if bars is None: return (None,None)
    fill,em=entry_fill(bars)
    if fill is None or not (fill>0): return (None,None)
    gm=bars["gm"]; c=bars["c"]
    after=[j for j in range(len(gm)) if int(gm[j])>em]
    if len(after)<1: return (None,None)
    c1=bool(float(c[after[0]])<fill)
    c2=bool(c1 and len(after)>=2 and float(c[after[1]])<fill)
    return (c1,c2)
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
# attach confirmation flags to each gated row
fl=[conf_flags(str(rr["stock"]).zfill(4),str(pd.Timestamp(rr["date"]).date())) for _,rr in Dw.iterrows()]
Dw["_c1"]=[a for a,b in fl]; Dw["_c2"]=[b for a,b in fl]
n1=int(sum(1 for a in Dw["_c1"] if a is True)); n2=int(sum(1 for b in Dw["_c2"] if b is True))
print(f"confirmable: c1(1min down)={n1} ({100*n1/len(Dw):.0f}%)  c2(2min down)={n2} ({100*n2/len(Dw):.0f}%)",flush=True)
def run_variant(name, sub):
    T.GROUPS={d:g for d,g in sub.groupby("date")}; T.days=sorted(sub["date"].unique())
    best=None
    for ss in [1.4,1.6,1.8,2.0,2.2,2.4,2.6,3.0,3.5,4.0,4.5,5.0]:
        (am,md,wn),n=real_book(sub,ss)
        if md>=-5.0 and (best is None or am>best[1]): best=(ss,am,md,wn,n)
    if best: print(f"[{name}] size={best[0]} 年均 {best[1]:+.1f}% MDD {best[2]:+.2f}% 獲利日 {best[3]:.1f}% 筆 {best[4]}",flush=True)
    else: print(f"[{name}] no size holds MDD>=-5%",flush=True)
run_variant("baseline (current +138%)", Dw)
run_variant("C1 oracle: 1min-after still down", Dw[Dw["_c1"]==True])
run_variant("C2 oracle: 2min-after still down", Dw[Dw["_c2"]==True])
print("DONE")
