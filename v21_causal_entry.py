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
del T.D, D, BASE, Bt, Dw; gc.collect()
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
eng=[]; ce=[]; real=[]; cons=[]; slips=[]; parts=[]; n_nobar=0; n_nofill=0
for tr in TR:
    d,code,dirn,notional,gross_e,reason,pr,ex = tr
    eng.append((d, notional*gross_e))
    pv=PANEL.get((d,code)); bars=BARS.get((code,d))
    if pv is None or bars is None:
        n_nobar+=1; ce.append((d,notional*gross_e)); real.append((d,notional*gross_e)); cons.append((d,notional*gross_e)); continue
    tp,lu,ld,tk,adj_gap,price_dir = pv
    ex_m,_ = causal_short(pr,lu,tk,tp,bars)
    gm_ = (pr-ex_m)/pr - 2*COST - T.entry_cost("SHORT", adj_gap, price_dir=price_dir)
    ce.append((d, notional*gm_))
    j541=first_bar(bars,541)
    if j541 is None:
        n_nofill+=1; real.append((d,notional*gross_e)); cons.append((d,notional*gross_e)); continue
    ro=float(bars["o"][j541]); rl=float(bars["l"][j541]); rc=float(bars["c"][j541]); rv=float(bars["v"][j541]); em=int(bars["gm"][j541])
    if not (ro>0) or not (rl>0):
        n_nofill+=1; real.append((d,notional*gross_e)); cons.append((d,notional*gross_e)); continue
    slips.append((pr-ro)/pr)
    vol0901=rv*1000.0*rc
    if vol0901>0: parts.append(notional/vol0901)
    ex_r,_ = causal_short(ro,lu,tk,tp,bars,start_mm=em)
    real.append((d, notional*((ro-ex_r)/ro - 2*COST)))
    ex_c2,_ = causal_short(rl,lu,tk,tp,bars,start_mm=em+1)
    cons.append((d, notional*((rl-ex_c2)/rl - 2*COST)))
am_e,mdd_e,win_e,yr_e = book(eng)
am_m,mdd_m,win_m,yr_m = book(ce)
am_r,mdd_r,win_r,yr_r = book(real)
am_c,mdd_c,win_c,yr_c = book(cons)
print("\\n=== 進場端因果稽核：引擎進場價 vs 真實首筆可成交價（09:01:00 起，缺 09:01 順延下一筆）===",flush=True)
print(f"[引擎 整日OHLC+entry_cost]   年均 {am_e:+.1f}%  MDD {mdd_e:+.2f}%  獲利日 {win_e:.1f}%  筆 {len(TR)}",flush=True)
print(f"[因果出場+模型進場(=2b)]    年均 {am_m:+.1f}%  MDD {mdd_m:+.2f}%  獲利日 {win_m:.1f}%",flush=True)
print(f"[因果出場+真實首筆可成交]    年均 {am_r:+.1f}%  MDD {mdd_r:+.2f}%  獲利日 {win_r:.1f}%",flush=True)
print(f"[保守:首筆分K低點進場]    年均 {am_c:+.1f}%  MDD {mdd_c:+.2f}%  獲利日 {win_c:.1f}%",flush=True)
print(f"無1分K資料(保留引擎值): {n_nobar}/{len(TR)}   無>=09:01可成交(保留引擎值): {n_nofill}",flush=True)
if slips:
    s=np.array(slips)
    print(f"\\n進場滑價 (引擎價-真實首筆可成交)/引擎價  n={len(s)}",flush=True)
    print(f"  平均 {s.mean()*100:+.3f}%   中位 {np.median(s)*100:+.3f}%   引擎偏樂觀(>0) {100.0*(s>0).mean():.1f}%",flush=True)
    print(f"  真實明顯更差(>0.3%): {int((s>0.003).sum())}   真實更好(<0): {int((s<0).sum())}",flush=True)
if parts:
    p=np.array(parts)
    print(f"\\n首筆成交分K 可成交性 (下單額/該分K美元額)  n={len(p)}",flush=True)
    print(f"  中位 {np.median(p)*100:.2f}%   平均 {p.mean()*100:.2f}%   >10%: {int((p>0.10).sum())} ({100.0*(p>0.10).mean():.1f}%)   >20%: {int((p>0.20).sum())}",flush=True)
print("\\n引擎逐年:",yr_e,flush=True)
print("模型進場逐年:",yr_m,flush=True)
print("真實首筆可成交逐年:",yr_r,flush=True)
print("DONE",flush=True)
