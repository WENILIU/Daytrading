# -*- coding: utf-8 -*-
"""v21_mkt_filter.py - add a 09:00-observable market-regime filter to S3.

Hypothesis (data-driven): the gap-up-fade SHORT book loses its worst days when
the MARKET gaps DOWN (0050 open < prev close). On those days the few stocks that
still gapped up show relative strength and keep rallying -> shorts get run over.
Filter = skip all entries on days where 0050 opening gap < THRESH (observable at
the 09:00 auction, before the 09:01 entry; no look-ahead, market-order feasible).
Reuses the existing 1m caches (filtered set is a subset of the cached pairs).
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price, SLO
THRESH=float(sys.argv[1]) if len(sys.argv)>1 else -0.010   # -99 => no filter (baseline)
SIZES=[float(x) for x in (sys.argv[2].split(",") if len(sys.argv)>2 else ["2.6","2.4","2.2","2.0","1.8","1.6","1.4"])]
# optional: override the S3 exhaustion threshold (milder = more signals)
if len(sys.argv)>3:
    SC.S3_MAX_VS_OPEN=float(sys.argv[3]); print(f"OVERRIDE S3_MAX_VS_OPEN={SC.S3_MAX_VS_OPEN}",flush=True)
# ---- market gap from 0050 (observable at 09:00 auction) ----
PD=r"D:\gapfade_data"
po=pd.DataFrame(pd.read_pickle(PD+r"\price_open.pkl")); pc=pd.DataFrame(pd.read_pickle(PD+r"\price_close.pkl"))
po.index=pd.to_datetime(po.index); pc.index=pd.to_datetime(pc.index)
_mg=(po["0050"]/pc["0050"].shift(1)-1.0)
MG={d.normalize():float(v) for d,v in _mg.items() if v==v}
def day_gap(d): return MG.get(pd.Timestamp(d).normalize(), 0.0)
ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
DMIN=SC.DATE_MIN; CAP=SC.OPEN_PARTICIPATION; BRAKE=SC.BRAKE
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(DMIN))&(~D["blocked"].values)]
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
_keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0]]
Dw=BASE.loc[_keep]
n0=len(Dw)
if THRESH>-90:
    Dw=Dw[[day_gap(rr["date"])>=THRESH for _,rr in Dw.iterrows()]]
print(f"THRESH={THRESH}  gated={n0}  kept={len(Dw)}  dropped_days_trades={n0-len(Dw)}",flush=True)
# ---- load existing caches (superset) ----
FV=pickle.load(open("fill_probe/_fv_cache.pkl","rb"))["FV"]
BARS=pickle.load(open("fill_probe/_ce_bars.pkl","rb"))["B"]
print(f"cache loaded: FV {FV.shape}  BARS {len(BARS)}",flush=True)
PANEL={}
for _,rr in T.D.iterrows():
    PANEL[(str(pd.Timestamp(rr["date"]).date()),str(rr["stock"]).zfill(4))]=(float(rr["tp"]),float(rr["lu"]),float(rr["ld"]),float(rr["tick"]),float(rr["adj_gap"]),float(rr["price_dir"]))
T.GROUPS={d:g for d,g in Dw.groupby("date")}; T.days=sorted(Dw["date"].unique())
def causal_short(pr,lu,tk,tp,bars,start_mm=542):
    tpp=snap_price(pr*(1-tp)); slp=min(snap_price(pr*(1+SLO)),round(lu-tk,2))
    gm=bars["gm"]; h=bars["h"]; l=bars["l"]; o=bars["o"]; c=bars["c"]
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
    return (np.mean(rets) if rets else 0.0), mdd*100.0, win, {int(y):round(r_) for y,r_ in yearly.items()}
def real_book(ss):
    o1,ok=T.TO1,T.K_OPEN; T.TO1=FV; T.K_OPEN=1.0
    R=T.run(slip_scale=1.0,date_min=DMIN,s3=False,size_scale=ss,exposure=1.0,gap_max=None,zt_min_dist=None,liq=CAP,brake=BRAKE,capture=True); T.TO1,T.K_OPEN=o1,ok
    TRr=R["trades"]; prs=[]
    for tr in TRr:
        d,code,dirn,notional,gross_e,reason,pr,ex=tr
        pv=PANEL.get((d,code)); bars=BARS.get((code,d))
        if pv is None or bars is None: prs.append((d,notional*gross_e)); continue
        tp,lu,ld,tk,adj_gap,pdir=pv
        gm=bars["gm"]
        i541=[j for j in range(len(gm)) if int(gm[j])==541]
        if i541: fill=float(bars["o"][i541[0]]); em=541
        else:
            i540=[j for j in range(len(gm)) if int(gm[j])==540]
            if not i540: prs.append((d,notional*gross_e)); continue
            fill=float(bars["c"][i540[-1]]); em=541
        if not (fill>0): prs.append((d,notional*gross_e)); continue
        exx,_=causal_short(fill,lu,tk,tp,bars,start_mm=em)
        prs.append((d, notional*((fill-exx)/fill - 2*COST)))
    return book(prs), len(TRr)
print("size  年均%  MDD%  獲利日%  筆",flush=True)
for f in SIZES:
    (am,md,wn,yr),n=real_book(f)
    print(f"size={f:.1f}  年均 {am:+.1f}%  MDD {md:+.2f}%  獲利日 {wn:.1f}%  筆 {n}  yearly={yr}",flush=True)
print("DONE")
