# -*- coding: utf-8 -*-
"""v21_replay_delay_32.py - honest overall number for delay mode: 09:02 entry vs skip.

Step 21 established the ONLY executable result for a single 0050-late-open day
(v21_replay_delay_full.py): enter at 09:02 real open, exit on 09:03..13:25 1m,
S3 gate decided at 09:02, liquidity cap = 10% of the 09:02 dollar volume,
cost_mode="auction". It also said the +2.6pp headline gain was wrong (it used an
unreachable 09:01 as the baseline) and that the real value of delay mode must be
measured by replaying ALL delayed days and comparing 09:02 vs skip.

This does exactly that. For each 0050-delayed day it runs the same per-day engine
rebuild (sourced from the fugle_1m parquet, since the by-date CSVs do not cover
2025), aggregates the executable net, and folds it back into the full-window
headline book (same尺: book compounds down, CAGR=mean(yearly)/CAP0).

Run from this data dir:
  python v21_replay_delay_32.py --start 2023-05-23 --end 2026-12-31
  python v21_replay_delay_32.py --only-day 2025-03-04   # fast single-day check, no baseline
"""
import os, sys, io, time, argparse
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd

ap=argparse.ArgumentParser()
ap.add_argument("--start",default="2023-05-23"); ap.add_argument("--end",default="2026-12-31")
ap.add_argument("--year",type=int,default=2025)
ap.add_argument("--only-day",default=None,help="replay one day and stop (no baseline/fold)")
ap.add_argument("--outdir",default=None)
a=ap.parse_args(); S,E,YR=a.start,a.end,a.year
OUT=a.outdir or os.getcwd(); os.makedirs(OUT,exist_ok=True)
t0=time.time()

ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
_ONE={f[:-8]:os.path.join(ONE,f) for f in os.listdir(ONE)}

import v13_target as T
import strategy_core as SC
QMIN=SC.PRED_Q_MIN; TH=SC.S3_MAX_VS_OPEN; GAPMAX=SC.GAP_MAX_SHORT; ZTMIN=SC.ZT_MIN_DIST; SS=SC.SIZE_SCALE

# ---- per-stock 1m maps (cached), keyed by date STRING ----
_cache={}
def maps_for(code):
    code=str(code).zfill(4)
    if code in _cache: return _cache[code]
    out={}
    p=_ONE.get(code)
    if p:
        try: m=pd.read_parquet(p,columns=["time","open","high","low","close","volume"])
        except Exception: m=None
        if m is not None:
            t=pd.to_datetime(m["time"]); mins=(t.dt.hour*60+t.dt.minute).values
            ds=t.dt.strftime("%Y-%m-%d").values
            for dstr,g in m.assign(_m=mins,_ds=ds).groupby("_ds"):
                gm=g["_m"].values; o={}
                b0=g[gm==540]; b1=g[gm==541]; b2=g[gm==542]; af=g[(gm>=543)&(gm<=805)]
                if len(b0) and len(b1) and float(b0["open"].iloc[0])>0:
                    o9=float(b0["open"].iloc[0]); o["pd0901"]=(float(b1["close"].iloc[0])-o9)/o9
                if len(b2) and float(b2["open"].iloc[0])>0:
                    o["entry_px"]=float(b2["open"].iloc[0]); o["entry_vol"]=float(b2["volume"].iloc[0])*1000.0*float(b2["close"].iloc[0])
                if len(af):
                    o["hi"]=float(af["high"].max()); o["lo"]=float(af["low"].min()); o["lastcl"]=float(af["close"].iloc[-1])
                if o: out[dstr]=o
    _cache[code]=out; return out

def rebuild_day(DS):
    """Canonical 09:02 engine rebuild for one day. Returns (net_yuan, trades_rows)."""
    D=T.D.copy(); D["_ds"]=pd.to_datetime(D["date"]).dt.strftime("%Y-%m-%d"); D["_sk"]=D["stock"].astype(str).str.zfill(4)
    m=D["_ds"]==DS
    if not m.any(): return 0.0,[]
    cand=sorted(set(D.loc[m,"_sk"]))
    mp={c:maps_for(c).get(DS,{}) for c in cand}
    entry_px={c:v["entry_px"] for c,v in mp.items() if "entry_px" in v}
    pdmap={c:v["pd0901"] for c,v in mp.items() if "pd0901" in v}
    him={c:v["hi"] for c,v in mp.items() if "hi" in v}
    lom={c:v["lo"] for c,v in mp.items() if "lo" in v}
    clm={c:v["lastcl"] for c,v in mp.items() if "lastcl" in v}
    volm={c:v["entry_vol"] for c,v in mp.items() if "entry_vol" in v}
    sk=D.loc[m,"_sk"]
    D.loc[m,"entry"]=sk.map(entry_px); D.loc[m,"day_high"]=sk.map(him)
    D.loc[m,"day_low"]=sk.map(lom); D.loc[m,"day_close"]=sk.map(clm)
    mm=D[m].copy()
    BF=mm[(~mm["blocked"].values)&(mm["pred_q"].fillna(-1)>=QMIN)&(mm["price_dir"]<TH)]
    BF=BF[BF["entry"].notna()&BF["day_high"].notna()]
    if BF.empty: return 0.0,[]
    codes=sorted({str(s).zfill(4) for s in BF["stock"]}); dkeys=sorted(BF["date"].unique())
    FV=pd.DataFrame(0.0,index=dkeys,columns=codes)
    for dk,s in zip(BF["date"],BF["stock"]): FV.at[dk,str(s).zfill(4)]=volm.get(str(s).zfill(4),0.0)
    T.GROUPS={d:g for d,g in BF.groupby("date")}; T.days=sorted(BF["date"].unique())
    T.TO1=FV; T.K_OPEN=1.0
    r=T.run(slip_scale=1.0,date_min=DS,s3=False,size_scale=SS,exposure=1.0,
            gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,
            cost_mode="auction",capture=True)
    rows=[]; tot=0.0
    for (dd,code,side,notional,gross,reason,pr,ex) in r["trades"]:
        tot+=notional*gross
        rows.append(dict(日期=DS,股票=str(code).zfill(4),方向=side,口數=int(round(notional/1000.0/pr)) if pr>0 else 0,
            名目=round(notional),進場0902=round(pr,3),出場=round(ex,3),出場原因=reason,
            淨pct=round(gross*100,3),淨額元=round(notional*gross)))
    return tot,rows

# ---- single-day test mode ----
if a.only_day:
    tot,rows=rebuild_day(a.only_day)
    print("only-day %s: %d 筆 淨額 %+d"%(a.only_day,len(rows),int(tot)))
    for x in rows[:20]: print("  ",x["股票"],x["方向"],x["進場0902"],x["淨pct"],x["淨額元"],x["出場原因"])
    sys.exit(0)

# ---- baseline headline (identical to v21_report) ----
D0=T.D.copy(); D0["_d"]=pd.to_datetime(D0["date"])
mon=D0[(D0["_d"]>=pd.Timestamp(S))&(D0["_d"]<=pd.Timestamp(E))]
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
_pairs=[(str(s).zfill(4),str(pd.Timestamp(d).date())) for d,s in zip(BASEF["date"],BASEF["stock"])]
T.TO1=T.build_open_volume_matrix(_pairs); T.K_OPEN=1.0
rb=T.run(slip_scale=1.0,date_min=S,s3=False,size_scale=SS,exposure=1.0,
         gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,capture=True)
base_daily={d[0]:d[1] for d in rb["daily"]}
print("baseline: %d trades, %d days, t=%ds"%(rb["n"],len(base_daily),time.time()-t0),flush=True)

# ---- delayed days ----
m0=pd.read_parquet(os.path.join(ONE,"0050.parquet"),columns=["time"])
tt=pd.to_datetime(m0["time"]); first=tt.groupby(tt.dt.normalize()).min()
delayed=sorted({str(dt.date()) for dt in first[(first.dt.hour*60+first.dt.minute)>541]
                if pd.Timestamp(S)<=dt<=pd.Timestamp(E) and dt.year==YR})
print("delayed %d days (year %d)"%(len(delayed),YR),flush=True)

net0902={}; rows=[]
for DS in delayed:
    tot,rr=rebuild_day(DS); net0902[DS]=tot; rows+=rr
    print("  %s: %d 筆 淨額 %+d"%(DS,len(rr),int(tot)),flush=True)

def headline(dmap):
    book=float(T.CAP0); peak=float(T.CAP0); worst=0.0; yearly={}
    for (dstr,_,_,_) in rb["daily"]:
        amt=dmap.get(dstr,0.0); book+=amt
        if book>T.CAP0: book=T.CAP0
        peak=max(peak,book); worst=min(worst,(book-peak)/peak)
        yr=int(pd.Timestamp(dstr).year); yearly[yr]=yearly.get(yr,0.0)+amt
    rets={k:yearly[k]/T.CAP0*100 for k in sorted(yearly)}
    return float(np.mean(list(rets.values()))), worst*100, rets

dset=set(delayed)
skip={d:(0.0 if d in dset else base_daily[d]) for d in base_daily}
comb={d:(net0902.get(d,0.0) if d in dset else base_daily[d]) for d in base_daily}
cb,mb,yb=headline(base_daily); cs,ms,ys=headline(skip); cd,md,yd=headline(comb)
trading=[d for d in delayed if any(x["日期"]==d for x in rows)]
ntr=len(rows); win=sum(1 for x in rows if x["淨pct"]>0); tot=sum(x["淨額元"] for x in rows)
base_on_delayed=sum(base_daily.get(d,0.0) for d in delayed)

print("\n"+"="*92)
print("0050 延遲日 誠實重播（canonical：09:02 真實進場 + 09:02 量能 10%% cap + auction）")
print("區間 %s~%s | size=%.1f | 僅 %d 年延遲日"%(S,E,SS,YR))
print("="*92)
print("延遲日 %d 天，其中有成交 %d 天，共 %d 筆"%(len(delayed),len(trading),ntr))
print("  09:02 進場 勝率 %.1f%%  合計淨額 %+d 元"%(100.0*win/max(ntr,1),int(tot)))
print("  跳過這些日 = 0 元")
print("  （對照：headline 把這些天按 09:01 計價 = %+d 元，偏樂觀）"%int(base_on_delayed))
print("\n全窗口 headline（同一把尺）:")
print("  現行 headline(延遲日按 09:01, 偏樂觀): CAGR %+.1f%%  MDD %+.2f%%"%(cb,mb))
print("  跳過延遲日(保守下限)                  : CAGR %+.1f%%  MDD %+.2f%%"%(cs,ms))
print("  延遲模式(09:02 真實+量能 cap)         : CAGR %+.1f%%  MDD %+.2f%%"%(cd,md))
print("\n  延遲模式 vs 跳過 真實整體增益: CAGR %+.2fpp  MDD %+.2fpp  (取代 +2.6pp)"%(cd-cs,md-ms))
print("\n逐年 CAGR:")
for y in sorted(yb): print("  %d  現行 %+7.1f%%  跳過 %+7.1f%%  09:02 %+7.1f%%"%(y,yb[y],ys[y],yd[y]))

df=pd.DataFrame(rows).sort_values(["日期","淨額元"],ascending=[True,False])
tag="%s_%s_size%s_year%d"%(S,E,("%g"%SS),YR)
p1=os.path.join(OUT,r"v21_delay32_trades_%s.csv"%tag); df.to_csv(p1,index=False,encoding="utf-8-sig")
print("\nWROTE",p1,len(df),"筆  t=%ds"%(time.time()-t0))
