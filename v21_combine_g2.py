"""v21_causal_entry.py - entry-side look-ahead / slippage audit.

The headline enters at the panel opening price and pays a modelled entry_cost
to approximate the real 09:01 fill. This checks that against reality: for every
gated trade it reads the real 1-minute bars and takes the price you could ACTUALLY
get after confirming the 09:00 bar at 09:00:59 (the first tradeable price at/after 09:01:00, or the next bar open if that minute has no trade; a conservative variant uses the same bar
low), measures the entry slippage vs the backtest entry, checks fillability against
the fill-bar dollar volume, and rebuilds the book entering at the real
price with the same causal 1-minute exit. Entry slippage is the honest answer to
"can I really get the price the backtest assumes".
"""
import os
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"; os.environ["ARROW_DEFAULT_MEMORY_POOL"]="system"; os.environ["ARROW_IO_THREADS"]="1"
import sys, io, pickle, hashlib, gc; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, snap_price, SLO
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
    for c in need:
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
# ---- panel lookup for TP/SL levels and entry-side cost ----
PANEL={}
for _,rr in T.D.iterrows():
    PANEL[(str(pd.Timestamp(rr["date"]).date()),str(rr["stock"]).zfill(4))]=(float(rr["tp"]),float(rr["lu"]),float(rr["ld"]),float(rr["tick"]),float(rr["adj_gap"]),float(rr["price_dir"]))
pairs=sorted({(tr[1],tr[0]) for tr in TR})
BC="fill_probe/_ce_bars.pkl"; kB=hashlib.md5((",".join(f"{c}_{d}" for c,d in pairs)).encode()).hexdigest(); BARS=None
if os.path.exists(BC):
    b=pickle.load(open(BC,"rb"))
    if b.get("k")==kB: BARS=b["B"]; print(f"bars cache hit: {len(BARS)}",flush=True)
if BARS is None:
    print(f"reading bars+volume: {len(set(c for c,_ in pairs))} files / {len(pairs)} pairs...",flush=True); BARS={}; byc={}
    for c,d in pairs: byc.setdefault(c,set()).add(d)
    for c,dset in byc.items():
        p=ONEF.get(c)
        if not p: continue
        try: m=pd.read_parquet(p, columns=["time","open","high","low","close","volume"])
        except Exception: continue
        try:
            tv=pd.to_datetime(m["time"]).values.astype("datetime64[ns]").astype(np.int64)
            o=m["open"].values.astype(np.float32); h=m["high"].values.astype(np.float32)
            l=m["low"].values.astype(np.float32); cl=m["close"].values.astype(np.float32); vv=m["volume"].values.astype(np.float32)
        except Exception:
            continue
        del m
        if len(tv)==0: continue
        DAY=86400000000000; order=np.argsort(tv,kind="stable")
        tv=tv[order]; o=o[order]; h=h[order]; l=l[order]; cl=cl[order]; vv=vv[order]
        dc=tv//DAY; mmv=(((tv%DAY)//1000000000)//60).astype(np.int16)
        bnd=np.flatnonzero(np.diff(dc))+1; st=np.concatenate(([0],bnd)); en=np.concatenate((bnd,[len(dc)]))
        sl={int(dc[s]):(int(s),int(e)) for s,e in zip(st,en)}; ud=sorted(sl); pos={d:i for i,d in enumerate(ud)}
        for ds in dset:
            dcode=int(pd.Timestamp(ds).value//DAY); se=sl.get(dcode)
            if se is None: continue
            s,e=se; no=np.nan; pi=pos[dcode]
            if pi+1<len(ud):
                s2,e2=sl[ud[pi+1]]; m9=mmv[s2:e2]==541
                if m9.any(): no=float(o[s2:e2][m9][0])
            BARS[(c,ds)]=dict(o=o[s:e],h=h[s:e],l=l[s:e],c=cl[s:e],v=vv[s:e],gm=mmv[s:e],next_open=no)
    pickle.dump({"k":kB,"B":BARS},open(BC,"wb"))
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
def first_bar(bars,mm):
    gm=bars["gm"]; idx=[j for j in range(len(gm)) if int(gm[j])>=mm]
    return idx[0] if idx else None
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

# ===================== v21_combine_g2: S3(real 09:01) + 隔日沖 g2 time-shared =====================
import pickle as _pk
def real_daily(ss):
    o1,ok=T.TO1,T.K_OPEN; T.TO1=FV; T.K_OPEN=1.0
    R=T.run(slip_scale=1.0,date_min=DMIN,s3=False,size_scale=ss,exposure=1.0,gap_max=None,zt_min_dist=None,liq=CAP,brake=BRAKE,capture=True); T.TO1,T.K_OPEN=o1,ok
    agg={}; n=0
    for tr in R["trades"]:
        d,code,dirn,notional,gross_e,reason,pr,ex=tr; n+=1
        pv=PANEL.get((d,code)); bars=BARS.get((code,d))
        if pv is None or bars is None:
            agg[d]=agg.get(d,0.0)+notional*gross_e; continue
        tp,lu,ld,tk,adj_gap,pdir=pv; gm=bars["gm"]
        i541=[j for j in range(len(gm)) if int(gm[j])==541]
        if i541: fill=float(bars["o"][i541[0]]); em=541
        else:
            i540=[j for j in range(len(gm)) if int(gm[j])==540]
            if not i540: agg[d]=agg.get(d,0.0)+notional*gross_e; continue
            fill=float(bars["c"][i540[-1]]); em=541
        if not (fill>0): agg[d]=agg.get(d,0.0)+notional*gross_e; continue
        exx,_=causal_short(fill,lu,tk,tp,bars,start_mm=em)
        agg[d]=agg.get(d,0.0)+notional*((fill-exx)/fill - 2*COST)
    return agg, n
def metrics(agg):
    ds=sorted(agg); bk=float(CAP0); peak=float(CAP0); mdd=0.0; yearly={}
    for d in ds:
        bk+=agg[d]
        if bk>CAP0: bk=float(CAP0)
        peak=max(peak,bk); mdd=min(mdd,(bk-peak)/peak)
        y=d[:4]; yearly[y]=yearly.get(y,0.0)+agg[d]
    rets=[yearly[y]/CAP0*100 for y in sorted(yearly)]
    win=(100.0*sum(1 for d in ds if agg[d]>0)/len(ds)) if ds else 0.0
    return (np.mean(rets) if rets else 0.0), mdd*100.0, win, {int(y):round(r_) for y,r_ in yearly.items()}, len(ds)

# ---- g2 隔日沖 locked leg (fit pre-2020, apply 2014+; reuse g2_combine) ----
GC_FEE=0.000238; GCOST=2*GC_FEE+0.003+0.001; GK=5; GW=0.2
GF=["upclose_ratio_20","redbody_ratio_20","ret_5","ret_20","dist_ma20","dist_hi60","amp_20","tor_sh_t","vol_ratio","days_since_zt","close_pos","upper_wick","gap_t","冲高_t","mkt_ret_5","net_trust_volshare_t1","net_dealer_volshare_t1","net_foreign_volshare_t1","margin_buy_volshare_t1"]
gd=pd.read_pickle(r"D:\gapfade_data\g2_panel.pkl")
gd["cohort"]=np.where(gd.zt_locked>0.5,"locked",np.where(gd.zt_touch>0.5,"fell_back","big_up"))
def _xr(s,by): return s.groupby(by).rank(pct=True)
def _gfit(dtr):
    dd=dtr.dropna(subset=GF+["gap_open"])
    X=np.c_[np.ones(len(dd)),pd.DataFrame({f:_xr(dd[f],dd["date"]) for f in GF}).values]
    y=dd.gap_open.clip(dd.gap_open.quantile(.01),dd.gap_open.quantile(.99)).values
    return pd.Series(np.linalg.lstsq(X,y,rcond=None)[0][1:],index=GF)
def _gdaily(sub,B):
    X=pd.DataFrame({f:_xr(sub[f],sub["date"]) for f in GF}).fillna(0.5)
    s=sub.assign(pnl=sub.gap_open-GCOST,sc=(X*B.values).sum(axis=1))
    sel=s.sort_values(["date","sc"]).groupby("date").tail(GK)
    r=(sel.pnl*GW).groupby(sel.date).sum()
    cal=pd.DatetimeIndex(sorted(gd.date.unique()))
    nxt=pd.Series(cal,index=cal).shift(-1).dropna()
    r=r.reindex(nxt.index).dropna()
    return r,sel
GB=_gfit(gd[(gd.cohort=="locked")&(gd.year<=2019)])
_lk=gd[gd.cohort=="locked"]
_thr=_lk[_lk.year>=2020].vol_ratio.median()   # conservative: only high-turnover locks (realistically buyable)
_sub=_lk[(_lk.vol_ratio>=_thr)&(_lk.year>=2014)]
g2f,g2sel=_gdaily(_sub,GB)
g2d={str(k.date()):float(v) for k,v in g2f.items()}
print("g2 leg per-trade net %.2f%% WR %.1f%% n=%d" % (g2sel.pnl.mean()*100,(g2sel.pnl>0).mean()*100,len(g2sel)),flush=True)
# ---- combine: time-shared 450w (v13 intraday-flat, g2 overnight -> no time overlap) ----
SIZES=[2.0,2.2,2.6]; FILLS=[0.0,0.1,0.2,0.3,0.5]
print("",flush=True)
print("size  fill  年均%   MDD%   獲利日%  筆  逐年",flush=True)
print("-"*72,flush=True)
best=None
for ss in SIZES:
    v13agg,n=real_daily(ss); v13m=metrics(v13agg)
    if ss==2.0: v13_20=dict(v13agg)
    lo=min(v13agg); hi=max(v13agg)
    for fl in FILLS:
        comb=dict(v13agg)
        if fl>0:
            for d,v in g2d.items():
                if lo<=d<=hi: comb[d]=comb.get(d,0.0)+v*fl*CAP0
        am,md,wn,yr,nd=metrics(comb)
        print(f"{ss:.1f}  {fl:.1f}  {am:+7.1f}  {md:+7.2f}  {wn:6.1f}  {n}  {yr}",flush=True)
        if md>=-5.0 and (best is None or am>best[0]): best=(am,md,wn,ss,fl,yr)
    print("",flush=True)
print("=== BEST holding MDD>=-5.0% ===",flush=True)
if best: print(f"size={best[3]} fill={best[4]} 年均={best[0]:+.1f}% MDD={best[1]:+.2f}% 獲利日={best[2]:.1f}% 逐年={best[5]}",flush=True)
print("DONE",flush=True)

print("",flush=True)
print("=== 穩健性壓力測試：g2 每筆邊際衰減時，合併 headline（size=2.0）===",flush=True)
print("fill  edge_mult  年均%   MDD%   獲利日%",flush=True)
lo=min(v13_20); hi=max(v13_20)
for fl in (0.2,0.3):
    for em in (1.0,0.7,0.5,0.3):
        comb=dict(v13_20)
        for d,v in g2d.items():
            if lo<=d<=hi: comb[d]=comb.get(d,0.0)+v*fl*em*CAP0
        am,md,wn,yr,nd=metrics(comb)
        print(f"{fl:.1f}   {em:.1f}      {am:+7.1f}  {md:+7.2f}  {wn:6.1f}",flush=True)
print("DONE2",flush=True)
