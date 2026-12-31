# -*- coding: utf-8 -*-
"""v21_replay_vs_causal.py - same selected trades, three entry conventions, side by side.

Selection is EXACTLY the live package in Daytrading_v21_live_147pct.zip (strategy_core.py
is byte-identical, v13_model.pkl is byte-identical). Only the pricing convention differs:

  A  headline / backtest : entry = 09:00 auction price + the S3 gated-short entry-cost
                          proxy. This is the +147.4% / MDD -4.40% yardstick.
  B  real 09:01 fill     : entry = the real 09:01 close, i.e. the price at the moment the
                          S3 gate is decided. Optimistic by one bar (you decide on the bar
                          you also fill on).
  C  real 09:02 fill     : entry = the real 09:02 open (decide at 09:01:59, fill on the
                          NEXT bar). Fully causal, zero look-ahead.

B and C resolve TP/SL by walking the real minute bars AFTER their own entry, fill at the
real minute price, force-close at the real 13:25 price, and carry to the next session's
first price if pinned at the price limit. B/C charge only commission+tax (2*COST) because
the real fill price already contains the slippage; A uses the engine's full cost model.

Usage: python v21_replay_vs_causal.py --start 2026-11-23 --end 2026-12-29
"""
import os, sys, io, time, argparse, csv, glob
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import numpy as np, pandas as pd

_ap=argparse.ArgumentParser()
_ap.add_argument("--start",default="2026-11-23")
_ap.add_argument("--end",default="2026-12-29")
_ap.add_argument("--data",default=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date")
_ap.add_argument("--outdir",default=r"D:\Codex\2026-12-19\new-chat\outputs\vr_recent")
_ap.add_argument("--pd-src",default="close",choices=["close","open"],
                   help="which 09:01 price the S3 gate and the live entry use. Default close = the "
                        "09:01:00 price (bars are end-labelled, so the 09:01 bar's close IS the "
                        "09:01:00 print); this matches v21_replay_day.py and the live decision. "
                        "open (the 09:00:01 print) is kept only for the legacy comparison.")
_a=_ap.parse_args(); S=_a.start; E=_a.end; DATA=_a.data; OUT=_a.outdir; PDSRC=_a.pd_src
os.makedirs(OUT,exist_ok=True); t0=time.time()

FILES=sorted(os.path.basename(f)[:-4] for f in glob.glob(os.path.join(DATA,"*.csv")))
WIN=[d for d in FILES if S<=d<=E]
if not WIN: raise SystemExit("no by-date files in %s..%s"%(S,E))
NEXTD=[d for d in FILES if d>E][:1]          # one extra session, only to price a pinned carry
DAYS=WIN+NEXTD
ALLC=set()                                    # codes traded anywhere in the window (for the carry day)
print("window %s..%s : %d sessions (+%d carry day)  gate/entry price = 09:01 %s"%(WIN[0],WIN[-1],len(WIN),len(NEXTD),PDSRC.upper()),flush=True)

def read_day(ds, want=None):
    path=os.path.join(DATA,ds+".csv")
    o900={}; o901={}; c901={}; s901={}; d901={}; bars={}
    with open(path,encoding="utf-8-sig",newline="") as fh:
        rd=csv.reader(fh); next(rd)
        for r in rd:
            if len(r)!=10: continue
            code=r[3].zfill(4); tm=r[2]
            if want is not None and code not in want: continue
            try:
                if tm=="09:00":
                    o900[code]=float(r[5])
                elif tm=="09:01":
                    cl=float(r[8]); sh=float(r[9])
                    o901[code]=float(r[5]); c901[code]=cl; s901[code]=sh; d901[code]=sh*cl
            except ValueError: continue
            if want is not None:
                try:
                    hh,mm=tm.split(":")
                    bars.setdefault(code,[]).append((int(hh)*60+int(mm),float(r[5]),float(r[6]),float(r[7]),float(r[8])))
                except ValueError: continue
    for c in bars: bars[c].sort()
    return o900,o901,c901,s901,d901,bars

# ---- Pass 1: S3 gate input (09:01 close vs 09:00 open) + real 09:01 volume ----
pd_map={}; vol_map={}; sh_map={}
for ds in DAYS:
    o900,o901,c901,s901,d901,_=read_day(ds)
    px901=c901 if PDSRC=="close" else o901        # the price the S3 gate is decided on
    for code,op in o900.items():
        if code in px901 and op>0: pd_map[(ds,code)]=(px901[code]-op)/op
    vol_map.update({(ds,c):v for c,v in d901.items()})
    sh_map.update({(ds,c):v for c,v in s901.items()})
print("pass1: price_dir %d, vol %d  t=%ds"%(len(pd_map),len(vol_map),time.time()-t0),flush=True)

# ---- selection: the live config, single source of truth = strategy_core ----
import v13_engine
_orig=v13_engine.run_backtest
def _rb(**kw):
    kw.pop("sig",None); return _orig(sig="signals_v13_recent.pkl",**kw)
v13_engine.run_backtest=_rb
import v13_target as T
import strategy_core as SC
from v13_engine import CAP0, COST, SLO, snap_price
D=T.D.copy(); D["_dk"]=pd.to_datetime(D["date"]).dt.strftime("%Y-%m-%d"); D["_sk"]=D["stock"].astype(str).str.zfill(4)
D["price_dir"]=[pd_map.get((a,b),np.nan) for a,b in zip(D["_dk"],D["_sk"])]
KEY=D[["_dk","_sk"]]
mon=D[pd.to_datetime(D["date"]).between(pd.Timestamp(S),pd.Timestamp(E))]
BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=SC.PRED_Q_MIN)&(mon["price_dir"]<SC.S3_MAX_VS_OPEN)]
print("BASEF (pred_q>=%.2f & S3 price_dir<%.3f): %d rows"%(SC.PRED_Q_MIN,SC.S3_MAX_VS_OPEN,len(BASEF)),flush=True)

pairs=[(KEY.at[i,"_dk"],KEY.at[i,"_sk"]) for i in BASEF.index]
codes=sorted({c for _,c in pairs}); dts=sorted({pd.Timestamp(dd) for dd,_ in pairs})
FV=pd.DataFrame(0.0,index=dts,columns=codes)
for dd,c in pairs:
    v=vol_map.get((dd,c))
    if v is not None: FV.at[pd.Timestamp(dd),c]=v
T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
_to,_ko=T.TO1,T.K_OPEN; T.TO1=FV; T.K_OPEN=1.0
r=T.run(slip_scale=1.0,date_min=S,s3=False,size_scale=SC.SIZE_SCALE,exposure=1.0,
        gap_max=SC.GAP_MAX_SHORT,zt_min_dist=SC.ZT_MIN_DIST,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,capture=True)
T.TO1,T.K_OPEN=_to,_ko
TR=[(str(t[0])[:10],)+tuple(t[1:]) for t in r["trades"]]
print("engine trades: %d  t=%ds"%(len(TR),time.time()-t0),flush=True)
if not TR: raise SystemExit("no trades in window")

PANEL={}
for i,rr in mon.iterrows():
    PANEL[(KEY.at[i,"_dk"],KEY.at[i,"_sk"])]=(float(rr["tp"]),float(rr["lu"]),float(rr["ld"]),float(rr["tick"]))

# ---- Pass 2: real minute bars for the traded names only ----
need={}
for (dd,code,side,notional,gross,reason,pr,ex) in TR: need.setdefault(dd,set()).add(code)
BARS={}; FIRST={}
for ds in DAYS:
    want=need.get(ds)
    if not want and ds in NEXTD:
        want=set().union(*need.values()) if need else None
    if not want: continue
    _,_,_,_,_,bars=read_day(ds,want=set(want))
    for c,bs in bars.items():
        BARS[(ds,c)]=bs
        if bs: FIRST[(ds,c)]=bs[0][4]
print("pass2: bars %d pairs  t=%ds"%(len(BARS),time.time()-t0),flush=True)

M_B,M_C,M_FC=541,542,805   # 09:01, 09:02, 13:25
def walk(bs,m0,entry,tpp,slp,side,lu,ld):
    for m,o,h,l,c in bs:
        if m<m0: continue
        if m>M_FC: break
        tp_hit=(l<=tpp) if side=="SHORT" else (h>=tpp)
        sl_hit=(h>=slp) if side=="SHORT" else (l<=slp)
        if tp_hit and sl_hit: return slp,m,"SL(同K先算損)"
        if tp_hit: return tpp,m,"TP"
        if sl_hit: return slp,m,"SL"
    tail=[b for b in bs if m0<=b[0]<=M_FC]
    if not tail: return None,m0,"NOBAR"
    px=tail[-1][4]; m=tail[-1][0]
    pinned=(px>=lu-1e-9) if side=="SHORT" else (px<=ld+1e-9)
    return px,m,("PIN" if pinned else "FC")

def levels(entry,side,tp,lu,ld,tk):
    if side=="SHORT":
        return snap_price(entry*(1-tp)), min(snap_price(entry*(1+SLO)), round(lu-tk,2))
    return snap_price(entry*(1+tp)), max(snap_price(entry*(1-SLO)), round(ld+tk,2))

def price_out(dd,code,px,why,m):
    if why!="PIN": return px,why,m
    nd=NEXTD[0] if NEXTD else None
    nx=FIRST.get((nd,code)) if nd else None
    return (nx,"CARRY",M_FC) if nx else (px,"PIN(無法carry)",m)

rows=[]
for (dd,code,side,notional,gross,reason,pr,ex) in TR:
    pv=PANEL.get((dd,code)); bs=BARS.get((dd,code))
    rec=dict(日期=dd,股票=code,方向=side,口數=int(round(notional/1000.0/pr)) if pr>0 else 0,
             名目=round(notional),
             回測進場=round(pr,2),回測出場=round(ex,2),回測出場原因=reason,
             回測淨pct=round(gross*100,3),回測淨額=round(notional*gross))
    rec["0901量"]=int(sh_map.get((dd,code),0))
    if pv is None or bs is None:
        rec["真實狀態"]="無1m資料"; rows.append(rec); continue
    tp,lu,ld,tk=pv
    b901=[b for b in bs if b[0]==541]; b902=[b for b in bs if b[0]==542]
    if b901:                                       # L = exactly what the live program does
        eL=b901[0][1]; tppL,slpL=levels(eL,side,tp,lu,ld,tk)
        pxL,mL,whyL=walk(bs,M_B+1,eL,tppL,slpL,side,lu,ld)
        if whyL!="NOBAR":
            pxL,whyL,mL=price_out(dd,code,pxL,whyL,mL)
            pnlL=((eL-pxL)/eL) if side=="SHORT" else ((pxL-eL)/eL)
            rec.update(真實0901開進場=round(eL,2),真實0901開出場=round(pxL,2),真實0901開出場原因=whyL,
                       真實0901開淨pct=round((pnlL-2*COST)*100,3),真實0901開淨額=round(notional*(pnlL-2*COST)),
                       即時滑價pct=round(((pr-eL)/pr)*100,3))
    if b901:
        rec["0901開"]=round(b901[0][1],2); rec["0901高"]=round(b901[0][2],2)
        rec["0901低"]=round(b901[0][3],2); rec["0901收"]=round(b901[0][4],2)
        e=b901[0][4]; tpp,slp=levels(e,side,tp,lu,ld,tk)
        px,m,why=walk(bs,M_B+1,e,tpp,slp,side,lu,ld)
        if why=="NOBAR": rec["真實狀態"]="09:02後无可交易分K"
        else:
            px,why,m=price_out(dd,code,px,why,m)
            pnl=((e-px)/e) if side=="SHORT" else ((px-e)/e)
            rec.update(真實0901進場=round(e,2),真實0901出場=round(px,2),真實0901出場原因=why,
                       真實0901出場時間="%02d:%02d"%(m//60,m%60),
                       真實0901淨pct=round((pnl-2*COST)*100,3),真實0901淨額=round(notional*(pnl-2*COST)),
                       進場滑價pct=round(((pr-e)/pr)*100,3))
    else:
        rec["真實狀態"]="09:01無資料(無法進場)"
    if b902 and "真實0901淨額" in rec:
        e2=b902[0][1]; tpp2,slp2=levels(e2,side,tp,lu,ld,tk)
        px2,m2,why2=walk(bs,M_C+1,e2,tpp2,slp2,side,lu,ld)
        if why2!="NOBAR":
            px2,why2,m2=price_out(dd,code,px2,why2,m2)
            pnl2=((e2-px2)/e2) if side=="SHORT" else ((px2-e2)/e2)
            rec.update(真實0902進場=round(e2,2),真實0902出場=round(px2,2),真實0902出場原因=why2,
                       真實0902出場時間="%02d:%02d"%(m2//60,m2%60),
                       真實0902淨pct=round((pnl2-2*COST)*100,3),真實0902淨額=round(notional*(pnl2-2*COST)))
    rows.append(rec)
df=pd.DataFrame(rows)
tp_csv=os.path.join(OUT,"compare_trades_%s_%s.csv"%(S,E)); df.to_csv(tp_csv,index=False,encoding="utf-8-sig")

def eq_mdd(col):
    agg={}
    for d,y in zip(df["日期"],df[col]):
        if y==y and y is not None: agg[d]=agg.get(d,0.0)+y
    bk=0.0; peak=float(CAP0); mdd=0.0          # account-relative, comparable to the headline MDD
    for d in sorted(agg):
        bk+=agg[d]; eq=float(CAP0)+bk; peak=max(peak,eq); mdd=min(mdd,(eq-peak)/peak)
    return mdd*100.0,len(agg)

daily=[]
for d in WIN:
    sub=df[df["日期"]==d]; row={"日期":d,"選股筆數":len(sub)}
    for tag,col in (("回測","回測淨額"),("真實0901","真實0901淨額"),("真實0902","真實0902淨額")):
        s=sub[sub[col].notna()]
        row[tag+"_筆數"]=len(s)
        row[tag+"_勝率%"]=round(100.0*(s[col]>0).mean(),1) if len(s) else None
        row[tag+"_淨額"]=round(s[col].sum()) if len(s) else 0
    row["無法進場"]=int(sub["真實狀態"].notna().sum()) if "真實狀態" in sub.columns else 0
    row["C-回測差額"]=int((row["真實0902_淨額"] or 0)-(row["回測_淨額"] or 0))
    daily.append(row)
ddf=pd.DataFrame(daily); dp_csv=os.path.join(OUT,"compare_daily_%s_%s.csv"%(S,E)); ddf.to_csv(dp_csv,index=False,encoding="utf-8-sig")

print("\n=== 逐日對照（淨額, 元）===")
print(ddf.to_string(index=False))
print("\n=== 三口徑合計 ===")
for tag,col,pcol in (("L 即時同口徑(09:01:00 現價進場)","真實0901開淨額","真實0901開淨pct"),
                     ("A 回測 headline(+147% 口徑)","回測淨額","回測淨pct"),
                     ("B 真實 09:01 成交","真實0901淨額","真實0901淨pct"),
                     ("C 真實 09:02 成交(完全無前視)","真實0902淨額","真實0902淨pct")):
    s=df[df[col].notna()]
    if not len(s): continue
    mdd,nd=eq_mdd(col)
    print("%-30s 筆數 %3d 勝率 %5.1f%% 平均 %+6.3f%% 合計 %+10.0f 元 交易日 %2d 窗口回撤 %+.2f%%"%(
        tag,len(s),100.0*(s[pcol]>0).mean(),s[pcol].mean(),s[col].sum(),nd,mdd))
if "真實狀態" in df.columns:
    sk=df[df["真實狀態"].notna()]
    if len(sk):
        print("無法以真實 1m 進場: %d 筆 -> %s"%(len(sk), dict(sk["真實狀態"].value_counts())))
for nm,col in (("09:01:00 現價(即時同口徑)","即時滑價pct"),("09:01:59 分K收盤","進場滑價pct")):
    q=df[col].dropna() if col in df.columns else pd.Series(dtype=float)
    if len(q):
        print("滑價 09:00記價 -> %s: 平均 %+.3f%% 中位 %+.3f%% 最小 %+.3f%% 最大 %+.3f%%"%(
            nm,q.mean(),q.median(),q.min(),q.max()))
sl=df["進場滑價pct"].dropna() if "進場滑價pct" in df.columns else pd.Series(dtype=float)
if len(sl):
    print("進場滑價(09:00記價 -> 09:01真實價, 正值=對放空不利): 平均 %+.3f%% 中位 %+.3f%% 最大 %+.3f%% >1%%佔比 %.1f%%"%(
        sl.mean(),sl.median(),sl.max(),100.0*(sl>0.01).mean()))
print("\nWROTE\n  %s\n  %s"%(tp_csv,dp_csv))
print("DONE t=%ds"%(time.time()-t0))
