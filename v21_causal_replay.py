# -*- coding: utf-8 -*-
"""v21_causal_replay.py - exit-side look-ahead study (step 2b).

Same gated trades and the same position sizing as the conservative headline
(v21_conservative B: +147.4% / MDD -4.40%), but every exit is replayed minute
-by-minute from the real 1-minute bars with NO full-day OHLC:
  - TP/SL resolved by the FIRST minute that actually crosses the level (the
    engine assumes TP-before-SL by branch order, which is intra-day look-ahead);
  - the fill is the real minute price, not the idealised stop/target/close;
  - force-close is the real 13:25 minute price; if pinned at the limit, carry to
    the next open (the price you would really have got).
Entry price and sizing are held identical to the headline, so the ONLY difference
is the exit look-ahead. The gap between the two books is the honest answer to
"how much of the backtest is look-ahead I cannot trade".
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import sys, io, pickle, hashlib; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price
ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
ONEF={f[:-8]:os.path.join(ONE,f) for f in os.listdir(ONE)} if os.path.isdir(ONE) else {}
DMIN=SC.DATE_MIN; SS=SC.SIZE_SCALE; CAP=SC.OPEN_PARTICIPATION; BRAKE=SC.BRAKE
D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
BASE=D[(D["_d"]>=pd.Timestamp(DMIN))&(~D["blocked"].values)]
Bt=BASE.copy()
Bt["_zt"]=np.where(Bt["direction"].values=="SHORT",(Bt["lu"].values-Bt["entry"].values)/Bt["entry"].values,(Bt["entry"].values-Bt["ld"].values)/Bt["entry"].values)
_keep=[i for i,rr in Bt.iterrows() if SC.passes_gate(str(rr["direction"]),(None if pd.isna(rr["pred_q"]) else float(rr["pred_q"])),float(rr["price_dir"]),float(rr["adj_gap"]),float(rr["_zt"]))[0]]
Dw=BASE.loc[_keep]
# ---- 09:01 dollar volume (reuse v21_conservative PassA cache) ----
ctx={}
for _,rr in Dw.iterrows():
    ctx[(str(pd.Timestamp(rr["date"]).date()),str(rr["stock"]).zfill(4),rr["direction"])]=dict(pr=float(rr["entry"]),lu=float(rr["lu"]),ld=float(rr["ld"]),tk=float(rr["tick"]))
need={}
for (d,s,side) in ctx: need.setdefault(s,set()).add(d)
FVC="fill_probe/_fv_cache.pkl"; kA=hashlib.md5((",".join(sorted(need))+str(len(ctx))).encode()).hexdigest(); FV=None
if os.path.exists(FVC):
    b=pickle.load(open(FVC,"rb"))
    if b.get("k")==kA: FV=b["FV"]; print(f"PassA cache hit: FV {len(FV.columns)}x{len(FV.index)}",flush=True)
if FV is None:
    print(f"PassA re-reading 09:01 volume: {len(need)} files...",flush=True); fv={}
    for i,c in enumerate(need,1):
        p=ONEF.get(c)
        if not p: continue
        try: m=pd.read_parquet(p, columns=["time","close","volume"])
        except Exception: continue
        t=pd.to_datetime(m["time"]); mm=(t.dt.hour*60+t.dt.minute).values; dd=t.dt.normalize()
        for ds in need[c]:
            sel=((dd==pd.Timestamp(ds)).values)&(mm==541)
            if sel.any(): fv[(c,ds)]=float((m["volume"].values[sel]*1000.0*m["close"].values[sel]).sum())
    FV=pd.DataFrame(0.0,index=sorted({pd.Timestamp(k[1]) for k in fv}),columns=sorted({k[0] for k in fv}))
    for (c,d),v in fv.items:
        if c in FV.columns: FV.at[pd.Timestamp(d),c]=v
    pickle.dump({"k":kA,"FV":FV},open(FVC,"wb"))
T.GROUPS={d:g for d,g in Dw.groupby("date")}; T.days=sorted(Dw["date"].unique())
o1,ok=T.TO1,T.K_OPEN; T.TO1=FV; T.K_OPEN=1.0
R=T.run(slip_scale=1.0,date_min=DMIN,s3=False,size_scale=SS,exposure=1.0,gap_max=None,zt_min_dist=None,liq=CAP,brake=BRAKE,capture=True); T.TO1,T.K_OPEN=o1,ok
TR=R["trades"]; print(f"engine B trades: {len(TR)}",flush=True)
from v13_engine import SLO
# ---- panel lookup for TP/SL levels and entry-side cost ----
PANEL={}
for _,rr in T.D.iterrows():
    PANEL[(str(pd.Timestamp(rr["date"]).date()),str(rr["stock"]).zfill(4))]=(float(rr["tp"]),float(rr["lu"]),float(rr["ld"]),float(rr["tick"]),float(rr["adj_gap"]),float(rr["price_dir"]))
pairs=sorted({(tr[1],tr[0]) for tr in TR})
BC="fill_probe/_cr_bars.pkl"; kB=hashlib.md5((",".join(f"{c}_{d}" for c,d in pairs)).encode()).hexdigest(); BARS=None
if os.path.exists(BC):
    b=pickle.load(open(BC,"rb"))
    if b.get("k")==kB: BARS=b["B"]; print(f"bars cache hit: {len(BARS)}",flush=True)
if BARS is None:
    print(f"reading bars: {len(set(c for c,_ in pairs))} files / {len(pairs)} pairs...",flush=True); BARS={}; byc={}
    for c,d in pairs: byc.setdefault(c,set()).add(d)
    for c,dset in byc.items():
        p=ONEF.get(c)
        if not p: continue
        try: m=pd.read_parquet(p, columns=["time","open","high","low","close"])
        except Exception: continue
        t=pd.to_datetime(m["time"]); m=m.assign(_d=t.dt.normalize(),_m=(t.dt.hour*60+t.dt.minute)).sort_values("time")
        grp={dt:g for dt,g in m.groupby("_d")}; ud=sorted(grp); pos={dt:i for i,dt in enumerate(ud)}
        for ds in dset:
            g=grp.get(pd.Timestamp(ds))
            if g is None: continue
            no=np.nan
            i=pos[pd.Timestamp(ds)]
            if i+1<len(ud):
                ng=grp[ud[i+1]]; n9=ng[ng["_m"].values==541]
                if len(n9): no=float(n9["open"].values[0])
            BARS[(c,ds)]=dict(o=g["open"].values,h=g["high"].values,l=g["low"].values,c=g["close"].values,gm=g["_m"].values,next_open=no)
    pickle.dump({"k":kB,"B":BARS},open(BC,"wb"))
def causal_short(pr,lu,tk,tp,bars):
    tpp=snap_price(pr*(1-tp)); slp=min(snap_price(pr*(1+SLO)),round(lu-tk,2))
    gm=bars["gm"]; h=bars["h"]; l=bars["l"]; o=bars["o"]; c=bars["c"]
    for j in range(len(gm)):
        m=int(gm[j])
        if m<542: continue
        if m>805: break
        tp_hit=l[j]<=tpp; sl_hit=h[j]>=slp
        if tp_hit and sl_hit: return slp,"SL"
        if tp_hit: return tpp,"TP"
        if sl_hit: return (max(slp,o[j]) if o[j]>slp else slp),"SL"
    idx=[j for j in range(len(gm)) if 542<=int(gm[j])<=805]
    if not idx: return float(c[-1]),"FC"
    px=float(h[idx[-1]])  # SHORT 保守：以 13:25 分K高點回補
    if px>=lu-1e-9:
        no=bars.get("next_open")
        if no==no and no and no>0: return float(no),"PIN"
    return px,"FC"
def bucket_engine(reason):
    s=str(reason)
    if "停利" in s or "TP" in s: return "TP"
    if "停損" in s or "SL" in s: return "SL"
    return "FC"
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
eng_pairs=[]; cau_pairs=[]; trans={}; n_nobar=0; n_flip=0; n_pin=0
for tr in TR:
    d,code,dirn,notional,gross_e,reason,pr,ex = tr
    eng_pairs.append((d, notional*gross_e))
    pv=PANEL.get((d,code)); bars=BARS.get((code,d))
    if pv is None or bars is None:
        n_nobar+=1; cau_pairs.append((d, notional*gross_e)); continue
    tp,lu,ld,tk,adj_gap,price_dir = pv
    ex_c,rc = causal_short(pr,lu,tk,tp,bars)
    gc = (pr-ex_c)/pr - 2*COST - T.entry_cost("SHORT", adj_gap, price_dir=price_dir)
    cau_pairs.append((d, notional*gc))
    be=bucket_engine(reason); trans[(be,rc)]=trans.get((be,rc),0)+1
    if be=="TP" and rc=="SL": n_flip+=1
    if rc=="PIN": n_pin+=1
am_e,mdd_e,win_e,yr_e = book(eng_pairs)
am_c,mdd_c,win_c,yr_c = book(cau_pairs)
print("\\n=== 同一進場/部位，只把出場換成因果 1 分 K 回放（出場無整日OHLC前視）===",flush=True)
print(f"[引擎 整日OHLC]  年均 {am_e:+.1f}%  MDD {mdd_e:+.2f}%  獲利日 {win_e:.1f}%  筆 {len(TR)}",flush=True)
print(f"[因果 1分K出場]  年均 {am_c:+.1f}%  MDD {mdd_c:+.2f}%  獲利日 {win_c:.1f}%",flush=True)
print(f"[差異 因果-引擎]  年均 {am_c-am_e:+.1f}pp  MDD {mdd_c-mdd_e:+.2f}pp",flush=True)
print(f"無1分K資料(保留引擎值): {n_nobar}/{len(TR)}",flush=True)
print(f"引擎假設停利、因果其實先觸停損: {n_flip}",flush=True)
print(f"因果 13:25 鎖漲停 carry 到隔日開盤: {n_pin}",flush=True)
print("出場原因轉移 (引擎 -> 因果):",flush=True)
for k in sorted(trans): print(f"  {k[0]:>3} -> {k[1]:<4}: {trans[k]}",flush=True)
print("引擎逐年:",yr_e,flush=True); print("因果逐年:",yr_c,flush=True)
print("DONE",flush=True)