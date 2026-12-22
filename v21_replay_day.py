# -*- coding: utf-8 -*-
"""v21_replay_day.py - replay the CURRENT live strategy on specific recent days using
only by-date 1m data (no broker real-fill file needed).

validate_recent.py stage C injects the S3 price_dir from the broker real-fill CSV, so
it cannot run on a day with no real-fill file (e.g. 2026-12-21). This script computes
price_dir directly from the 1m bars: price_dir = (09:01 close - 09:00 open)/09:00 open,
which is exactly the S3 gate input (raw = (price-open)/open). Same frozen model, same
sizing engine, same yardstick as the +147% headline.

Usage: python v21_replay_day.py --start 2026-12-21 --end 2026-12-21
"""
import os, sys, io, time, argparse, csv, glob
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd

_ap=argparse.ArgumentParser()
_ap.add_argument("--start",default="2026-12-21")
_ap.add_argument("--end",default="2026-12-21")
_ap.add_argument("--data",default=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date")
_ap.add_argument("--outdir",default=r"D:\Codex\2026-12-19\new-chat\outputs\vr_1221")
_a=_ap.parse_args(); S=_a.start; E=_a.end; DATA=_a.data; OUT=_a.outdir
os.makedirs(OUT,exist_ok=True)
t0=time.time()

# 1m bars for the window: price_dir (09:01 close vs 09:00 open) + 09:01 dollar volume
pd_map={}; vol_map={}
for f in sorted(glob.glob(os.path.join(DATA,"*.csv"))):
    ds=os.path.basename(f)[:-4]
    if not (S<=ds<=E): continue
    with open(f,encoding="utf-8-sig",newline="") as fh:
        rdr=csv.reader(fh); next(rdr)
        o900={}; c901={}
        for r in rdr:
            if len(r)!=10: continue
            code=r[3].zfill(4); tm=r[2]
            if tm=="09:00":
                try: o900[code]=float(r[5])
                except: pass
            elif tm=="09:01":
                try:
                    c901[code]=float(r[8]); vol_map[(ds,code)]=float(r[9])*float(r[8])
                except: pass
        for code,op in o900.items():
            if code in c901 and op>0:
                pd_map[(ds,code)]=(c901[code]-op)/op
print("1m parsed: price_dir %d pairs, 09:01 vol %d pairs t=%d"%(len(pd_map),len(vol_map),time.time()-t0),flush=True)

# engine on extended recent signals
import v13_engine
_orig=v13_engine.run_backtest
def _rb(**kw):
    kw.pop("sig",None); return _orig(sig="signals_v13_recent.pkl",**kw)
v13_engine.run_backtest=_rb
import v13_target as T
import strategy_core as SC
T.D["_dk"]=pd.to_datetime(T.D["date"]).dt.strftime("%Y-%m-%d"); T.D["_sk"]=T.D["stock"].astype(str).str.zfill(4)
T.D["price_dir"]=[pd_map.get((a,b),np.nan) for a,b in zip(T.D["_dk"],T.D["_sk"])]
T.D=T.D.drop(columns=["_dk","_sk"])

D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
QMIN=SC.PRED_Q_MIN; TH=SC.S3_MAX_VS_OPEN; GAPMAX=SC.GAP_MAX_SHORT; ZTMIN=SC.ZT_MIN_DIST; SS=SC.SIZE_SCALE
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
print("BASEF rows (pred_q>=%.2f & S3 price_dir<%.3f): %d"%(QMIN,TH,len(BASEF)),flush=True)

pairs=[(str(pd.Timestamp(x).date()),str(s).zfill(4)) for x,s in zip(BASEF["date"],BASEF["stock"])]
codes=sorted({c for _,c in pairs}); dts=sorted({pd.Timestamp(dd) for dd,_ in pairs})
FV=pd.DataFrame(0.0,index=dts,columns=codes)
for dd,c in pairs:
    v=vol_map.get((str(pd.Timestamp(dd).date()),c))
    if v is not None: FV.at[pd.Timestamp(dd),c]=v
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
T.TO1=FV; T.K_OPEN=1.0
r=T.run(slip_scale=1.0,date_min=S,s3=False,size_scale=SS,exposure=1.0,
        gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,capture=True)

tt=[]
for (dd,code,side,notional,gross,reason,pr,ex) in r["trades"]:
    tt.append(dict(日期=dd,股票=code,方向=side,口數=int(round(notional/1000.0/pr)) if pr>0 else 0,
        名目=round(notional),進場=round(pr,3),出場=round(ex,3),出場原因=reason,
        引擎淨pct=round(gross*100,3),引擎淨額元=round(notional*gross),
        price_dir_pct=round(pd_map.get((dd,code),float("nan"))*100,3)))
tdf=pd.DataFrame(tt).sort_values(["日期","股票"])
tp=os.path.join(OUT,"replay_trades_%s_%s.csv"%(S,E)); tdf.to_csv(tp,index=False,encoding="utf-8-sig")
print("\n=== 重播交易 %s~%s ==="%(S,E))
if len(tdf):
    print(tdf.to_string(index=False))
    win=100.0*(tdf["引擎淨pct"]>0).mean()
    print("\n筆數 %d 勝率 %.1f%% 平均 %+.3f%% 合計 %+.1f%% 淨額 %.0f元"%(
        len(tdf),win,tdf["引擎淨pct"].mean(),tdf["引擎淨pct"].sum(),tdf["引擎淨額元"].sum()))
else:
    print("(無交易 - 當日無標的通過 pred_q + S3 衰竭閘值)")
print("WROTE",tp)
