# -*- coding: utf-8 -*-
"""v21_xg_broker_test.py - test 小哥 出貨股/關鍵分點 as a no-lookahead factor.
Factor (observable before 09:01 on day T, uses T-1 and earlier only):
  net_intensity_N = sum_{T-N..T-1}(sell-buy) / sum_{T-N..T-1}(sell+buy)  in [-1,1]
  positive = net branch SELLING (出貨). 小哥: 出貨 at high level = best short.
Test per-trade real edge by net_intensity decile, and interaction with high price level.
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
# ---- build broker net_intensity matrices (shift(1) => prior days only) ----
BN=pd.read_pickle("fill_probe/_broker_net.pkl")
BN["date"]=pd.to_datetime(BN["date"])
netM=BN.pivot_table(index="date",columns="stock",values="net",aggfunc="sum").sort_index()
totM=BN.pivot_table(index="date",columns="stock",values="buy",aggfunc="sum").add(BN.pivot_table(index="date",columns="stock",values="sell",aggfunc="sum")).sort_index()
def nint(N):
    rn=netM.rolling(N).sum().shift(1); rt=totM.rolling(N).sum().shift(1)
    return (rn/rt)  # net selling intensity, prior N days
NI5=nint(5); NI10=nint(10)
# high-level: prev_close / rolling60max(prev closes)  (shift(1) => observable)
hi60=pc.rolling(60).max().shift(1)
LEVEL=(pc.shift(1)/hi60)  # ~1 = at 60d high (high level)
def get_ni(M,d,code):
    ts=pd.Timestamp(d).normalize()
    if ts in M.index and code in M.columns:
        v=M.at[ts,code]; return float(v) if v==v else np.nan
    return np.nan
def get_lvl(d,code):
    ts=pd.Timestamp(d).normalize()
    if ts in LEVEL.index and code in LEVEL.columns:
        v=LEVEL.at[ts,code]; return float(v) if v==v else np.nan
    return np.nan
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
    ex,_=causal_short(fill,float(rr["lu"]),float(rr["tick"]),float(rr["tp"]),bars,start_mm=em)
    r=(fill-ex)/fill-2*COST
    rows.append((d,code,r,get_ni(NI5,d,code),get_ni(NI10,d,code),get_lvl(d,code)))
R=pd.DataFrame(rows,columns=["date","code","r","ni5","ni10","level"])
R=R.dropna(subset=["r"])
cov=R["ni5"].notna().mean()*100
print(f"trades {len(R)}  ni5 coverage {cov:.1f}%  overall mean {R['r'].mean()*100:+.3f}% win {(R['r']>0).mean()*100:.1f}%",flush=True)
for feat in ["ni5","ni10"]:
    S=R.dropna(subset=[feat]).copy()
    if len(S)<200: print(feat,"too few"); continue
    S["_q"]=pd.qcut(S[feat].rank(method="first"),5,labels=False)
    g=S.groupby("_q").agg(n=("r","size"),mean_pct=("r",lambda x:x.mean()*100),win_pct=("r",lambda x:(x>0).mean()*100),p5=("r",lambda x:np.percentile(x,5)*100),ni_med=(feat,"median"))
    print(f"\n=== {feat} quintiles (0=most net BUY .. 4=most net SELL/出貨) ===")
    print(g.round(3).to_string())
# interaction: 出貨(ni5 high) AND high level
S=R.dropna(subset=["ni5","level"]).copy()
if len(S)>200:
    S["出货"]=S["ni5"]>=S["ni5"].median()
    S["高位"]=S["level"]>=S["level"].median()
    g=S.groupby(["出货","高位"]).agg(n=("r","size"),mean_pct=("r",lambda x:x.mean()*100),win_pct=("r",lambda x:(x>0).mean()*100))
    print("\n=== 出貨(出货) x 高位 interaction ===")
    print(g.round(3).to_string())
print("\nDONE")
