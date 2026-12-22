# -*- coding: utf-8 -*-
"""v21_replay_delay.py - replay a 0050-LATE-OPEN day in DELAYED MODE from by-date 1m.

On a day where 0050's first trade prints at 09:02, the live strategy (enable_benchmark_
delay) waits for 0050's real open, then decides and enters one bar later. This script
reproduces exactly that from by-date 1m:
  - S3 exhaustion price_dir = (09:01 close - 09:00 open)/09:00 open   (decide at 09:02)
  - entry = 09:02 open (the real price one bar later)
  - exit  = exit_of_legal on the 09:03..13:25 1m high/low/close (causal, no lookahead)
  - size cap = 10% of the 09:02 dollar volume
Compare with the normal-mode (09:01 entry) replay to see the delayed-mode effect.
Usage: python v21_replay_delay.py --date 2026-12-21
"""
import os, sys, io, time, argparse, csv
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd
from v13_engine import exit_of_legal, CAP0
import strategy_core as SC

_ap=argparse.ArgumentParser()
_ap.add_argument("--date",default="2026-12-21")
_ap.add_argument("--data",default=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date")
_ap.add_argument("--entry-min",default="09:02",help="delayed mode 09:02; pass 09:01 for normal mode")
_ap.add_argument("--outdir",default=r"D:\Codex\2026-12-19\new-chat\outputs\vr_1221")
_a=_ap.parse_args(); DS=_a.date; DATA=_a.data; OUT=_a.outdir; os.makedirs(OUT,exist_ok=True)
EMIN=_a.entry_min
# entry minute and the first bar after it (for causal exit)
def nxt(m):
    h,mi=m.split(":"); t=int(h)*60+int(mi)+1; return "%02d:%02d"%(t//60,t%60)
AFTER=nxt(EMIN)
t0=time.time()

# per-stock 1m for the day: 09:00 open, price_dir, entry open, entry-bar dollar vol, post-entry hi/lo/cl
f=os.path.join(DATA,DS+".csv")
o900={}; pdmap={}; entry_px={}; entry_vol={}; hi={}; lo={}; cl={}; lastcl={}
with open(f,encoding="utf-8-sig",newline="") as fh:
    rdr=csv.reader(fh); next(rdr)
    for r in rdr:
        if len(r)!=10: continue
        code=r[3].zfill(4); tm=r[2]
        try: op=float(r[5]); hi_=float(r[6]); lo_=float(r[7]); c_=float(r[8]); v_=float(r[9])
        except: continue
        if tm=="09:00": o900[code]=op
        elif tm=="09:01":
            if code in o900 and o900[code]>0: pdmap[code]=(c_-o900[code])/o900[code]
        if tm==EMIN:
            entry_px[code]=op; entry_vol[code]=v_*c_
        elif tm>=AFTER:  # post-entry bars only (causal)
            hi[code]=max(hi.get(code,hi_),hi_); lo[code]=min(lo.get(code,lo_),lo_); lastcl[code]=c_
print("1m %s: price_dir %d, entry(%s) %d, post(%s) %d t=%d"%(DS,len(pdmap),EMIN,len(entry_px),AFTER,len(hi),time.time()-t0),flush=True)

# candidates from frozen-model signals
d=pd.read_pickle("signals_v13_recent.pkl")
d["ds"]=pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
cand=d[(d["ds"]==DS)&(d["pred_q"].fillna(-1)>=SC.PRED_Q_MIN)].copy()
cand["stock"]=cand["stock"].astype(str).str.zfill(4)
QMIN=SC.PRED_Q_MIN; TH=SC.S3_MAX_VS_OPEN
rows=[]
for _,r in cand.iterrows():
    code=r["stock"]
    pdv=pdmap.get(code)
    if pdv is None or not (pdv<TH): continue          # S3 exhaustion gate
    if code not in entry_px or code not in hi: continue
    entry=entry_px[code]
    ex,slp,tpp,reason,gross=exit_of_legal(r["direction"],entry,hi[code],lo[code],lastcl[code],
                                          float(r["lu"]),float(r["ld"]),float(r["tick"]),float(r["tp"]))
    rows.append(dict(日期=DS,股票=code,方向=r["direction"],進場=round(entry,3),出場=round(ex,3),
        出場原因=reason,引擎淨pct=round(gross*100,3),price_dir_pct=round(pdv*100,3),
        pred_q=round(float(r["pred_q"]),3),adj_gap_pct=round(float(r["adj_gap"])*100,3),
        進場分鐘=EMIN,入場後成交額=round(entry_vol.get(code,0))))
tdf=pd.DataFrame(rows).sort_values("引擎淨pct",ascending=False)
tag="delay_%s"%EMIN.replace(":","")
tp=os.path.join(OUT,"replay_%s_%s.csv"%(tag,DS)); tdf.to_csv(tp,index=False,encoding="utf-8-sig")
print("\n=== 延遲模式重播 %s 進場=%s 回放起=%s ==="%(DS,EMIN,AFTER))
if len(tdf):
    print(tdf[["股票","方向","進場","出場","出場原因","引擎淨pct","price_dir_pct","pred_q"]].to_string(index=False))
    win=100.0*(tdf["引擎淨pct"]>0).mean()
    print("\n筆數 %d 勝率 %.1f%% 平均 %+.3f%% 合計 %+.1f%%"%(len(tdf),win,tdf["引擎淨pct"].mean(),tdf["引擎淨pct"].sum()))
else:
    print("(無交易)")
print("WROTE",tp)
