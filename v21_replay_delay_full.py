# -*- coding: utf-8 -*-
"""v21_replay_delay_full.py - the ONLY executable result for a 0050-LATE-OPEN day.

On a day 0050 first trades at 09:02, the live strategy cannot select at 09:01; it
enters at 09:02 on 0050's real open. This runs the FULL headline engine (position
sizing + 10% real-open liquidity cap + brake) on that reality:
  - entry  = 09:02 open (real price)              -> cost_mode="auction" charges no extra
  - exit   = 09:03..13:25 1m high/low/close       -> day_high/low/close replaced causally
  - S3 gate price_dir = (09:01 close - 09:00 open)/09:00 open  (decide at 09:02)
  - liquidity cap = 10% of the 09:02 dollar volume
This is the honest, executable number for the day (not the 09:01 counterfactual).
Usage: python v21_replay_delay_full.py --date 2026-12-21
"""
import os, sys, io, time, argparse, csv
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd

_ap=argparse.ArgumentParser()
_ap.add_argument("--date",default="2026-12-21")
_ap.add_argument("--data",default=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date")
_ap.add_argument("--entry-min",default="09:02")
_ap.add_argument("--outdir",default=r"D:\Codex\2026-12-19\new-chat\outputs\vr_1221")
_a=_ap.parse_args(); DS=_a.date; DATA=_a.data; OUT=_a.outdir; os.makedirs(OUT,exist_ok=True)
EMIN=_a.entry_min
def nxt(m):
    h,mi=m.split(":"); t=int(h)*60+int(mi)+1; return "%02d:%02d"%(t//60,t%60)
AFTER=nxt(EMIN)
t0=time.time()

o900={}; pdmap={}; entry_px={}; entry_vol={}; hi={}; lo={}; lastcl={}
with open(os.path.join(DATA,DS+".csv"),encoding="utf-8-sig",newline="") as fh:
    rdr=csv.reader(fh); next(rdr)
    for r in rdr:
        if len(r)!=10: continue
        code=r[3].zfill(4); tm=r[2]
        try: op=float(r[5]); h_=float(r[6]); l_=float(r[7]); c_=float(r[8]); v_=float(r[9])
        except: continue
        if tm=="09:00": o900[code]=op
        elif tm=="09:01" and code in o900 and o900[code]>0: pdmap[code]=(c_-o900[code])/o900[code]
        if tm==EMIN: entry_px[code]=op; entry_vol[code]=v_*c_
        elif tm>=AFTER:
            hi[code]=max(hi.get(code,h_),h_); lo[code]=min(lo.get(code,l_),l_); lastcl[code]=c_
print("1m %s: entry(%s)=%d post(%s)=%d t=%d"%(DS,EMIN,len(entry_px),AFTER,len(hi),time.time()-t0),flush=True)

import v13_engine
_orig=v13_engine.run_backtest
def _rb(**kw):
    kw.pop("sig",None); return _orig(sig="signals_v13_recent.pkl",**kw)
v13_engine.run_backtest=_rb
import v13_target as T
import strategy_core as SC

D=T.D.copy()
D["_ds"]=pd.to_datetime(D["date"]).dt.strftime("%Y-%m-%d"); D["_sk"]=D["stock"].astype(str).str.zfill(4)
m=(D["_ds"]==DS)
sk=D.loc[m,"_sk"]
D.loc[m,"entry"]=sk.map(entry_px)
D.loc[m,"day_high"]=sk.map(hi)
D.loc[m,"day_low"]=sk.map(lo)
D.loc[m,"day_close"]=sk.map(lastcl)
D.loc[m,"price_dir"]=sk.map(pdmap)

mon=D[m].copy()
QMIN=SC.PRED_Q_MIN; TH=SC.S3_MAX_VS_OPEN; GAPMAX=SC.GAP_MAX_SHORT; ZTMIN=SC.ZT_MIN_DIST; SS=SC.SIZE_SCALE
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
BASEF=BASEF[BASEF["entry"].notna()&BASEF["day_high"].notna()]
print("BASEF (pred_q>=%.2f & S3 price_dir<%.3f & has %s entry): %d"%(QMIN,TH,EMIN,len(BASEF)),flush=True)

codes=sorted({str(s).zfill(4) for s in BASEF["stock"]}); dts=[pd.Timestamp(DS)]
FV=pd.DataFrame(0.0,index=dts,columns=codes)
for s in BASEF["stock"]:
    FV.at[pd.Timestamp(DS),str(s).zfill(4)]=entry_vol.get(str(s).zfill(4),0.0)
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
T.TO1=FV; T.K_OPEN=1.0
r=T.run(slip_scale=1.0,date_min=DS,s3=False,size_scale=SS,exposure=1.0,
        gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,
        cost_mode="auction",capture=True)

tt=[]
for (dd,code,side,notional,gross,reason,pr,ex) in r["trades"]:
    tt.append(dict(日期=dd,股票=str(code).zfill(4),方向=side,
        口數=int(round(notional/1000.0/pr)) if pr>0 else 0,名目=round(notional),
        進場=round(pr,3),出場=round(ex,3),出場原因=reason,引擎淨pct=round(gross*100,3),
        引擎淨額元=round(notional*gross),price_dir_pct=round(pdmap.get(str(code).zfill(4),float("nan"))*100,3)))
tdf=pd.DataFrame(tt).sort_values("引擎淨pct",ascending=False)
tp=os.path.join(OUT,"replay_delayFULL_%s_%s.csv"%(EMIN.replace(":",""),DS)); tdf.to_csv(tp,index=False,encoding="utf-8-sig")
print("\n=== 延遲模式完整引擎 %s 進場=%s 回放起=%s cost=auction ==="%(DS,EMIN,AFTER))
if len(tdf):
    print(tdf[["股票","方向","口數","進場","出場","出場原因","引擎淨pct","引擎淨額元"]].to_string(index=False))
    win=100.0*(tdf["引擎淨pct"]>0).mean()
    print("\n筆數 %d 勝率 %.1f%% 平均 %+.3f%% 合計 %+.1f%% 淨額 %.0f元"%(
        len(tdf),win,tdf["引擎淨pct"].mean(),tdf["引擎淨pct"].sum(),tdf["引擎淨額元"].sum()))
else:
    print("(無交易)")
print("WROTE",tp)
