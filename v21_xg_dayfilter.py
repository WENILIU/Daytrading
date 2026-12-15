# -*- coding: utf-8 -*-
"""v21_xg_dayfilter.py - after the validated market-gap filter, is there any OTHER
09:01-observable DAY-level condition that marks the worst (high-SL-cluster) days?
Cheap diagnostic: per-day aggregate real return + day-level panel features.
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import COST, snap_price, SLO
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
rows=[]
for _,rr in Dw.iterrows():
    code=str(rr["stock"]).zfill(4); d=str(pd.Timestamp(rr["date"]).date())
    bars=BARS.get((code,d))
    if bars is None: continue
    gm=bars["gm"]
    i541=[j for j in range(len(gm)) if int(gm[j])==541]
    if i541: fill=float(bars["o"][i541[0]]); em=541
    else:
        i540=[j for j in range(len(gm)) if int(gm[j])==540]
        if not i540: continue
        fill=float(bars["c"][i540[-1]]); em=541
    if not (fill>0): continue
    ex,reason=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=em)
    r=(fill-ex)/fill-2*COST
    rows.append((d,code,r,reason,float(rr["mkt_vol_5d"]),float(rr["mkt_drawdown"]),float(rr["prev3_market_ret"]),float(rr["consec_down_days"]),float(rr["signals_today"]),float(rr["adj_gap"]),float(rr["price_dir"])))
R=pd.DataFrame(rows,columns=["date","code","r","reason","mktvol5","mktdd","prev3ret","consecdn","sigstoday","adj_gap","price_dir"])
R=R.dropna(subset=["r"])
# per-day aggregate
day=R.groupby("date").agg(n=("r","size"),sum_r=("r","sum"),mean_r=("r","mean"),sl_rate=("reason",lambda x:(x=="SL").mean()),mktvol5=("mktvol5","first"),mktdd=("mktdd","first"),prev3ret=("prev3ret","first"),consecdn=("consecdn","first"),sigstoday=("sigstoday","first")).reset_index()
day["date_dt"]=pd.to_datetime(day["date"]); day=day.sort_values("date_dt")
print(f"days={len(day)}  trades={len(R)}  overall mean/day {day['sum_r'].mean()*100:+.3f}%",flush=True)
# running drawdown of equal-weight daily sum_r (proxy for book path shape)
eq=(1+day["sum_r"].values).cumprod(); peak=np.maximum.accumulate(eq); dd=(eq-peak)/peak
print(f"proxy book: final {eq[-1]:.2f}x  worstDD {dd.min()*100:.1f}%  worst day {day['sum_r'].min()*100:.2f}%  best day {day['sum_r'].max()*100:.2f}%",flush=True)
# worst-decile days: what features mark them?
day["_q"]=pd.qcut(day["sum_r"].rank(method="first"),5,labels=False)
g=day.groupby("_q").agg(n=("date","size"),sum_r_mean=("sum_r",lambda x:x.mean()*100),sl_rate=("sl_rate","mean"),mktvol5=("mktvol5","median"),mktdd=("mktdd","median"),prev3ret=("prev3ret","median"),consecdn=("consecdn","median"),sigstoday=("sigstoday","median"))
print("\n=== daily-PnL quintiles (0=worst .. 4=best) vs day-level features ===")
print(g.round(4).to_string())
# correlation of daily sum_r with features
print("\ncorr(daily_sum_r, feature):")
for f in ["mktvol5","mktdd","prev3ret","consecdn","sigstoday"]:
    print(f"  {f}: {np.corrcoef(day['sum_r'],day[f])[0,1]:+.3f}")
print("\nDONE")
