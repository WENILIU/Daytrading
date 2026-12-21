# -*- coding: utf-8 -*-
"""validate_recent.py - one-shot out-of-sample live-replay validator.

Reproduces, end to end, the recent-OOS validation of the CURRENT live strategy
(frozen v13_model.pkl, NO retraining):
  Stage A: refresh pred_q on the recent window with the live model, gate the
           real 09:01 fills -> real_strategy_trades.csv / real_strategy_daily.csv
  Stage B: build full-schema recent signal rows -> signals_v13_recent.pkl
  Stage C: run the REAL sizing engine (size, real 09:01 opening-volume cap, brake)
           -> real_strategy_portfolio_daily.csv / real_strategy_portfolio_trades.csv

Numbers are comparable to the +147% headline (same engine, same yardstick).
Running with no --stage runs A, then B, then C as separate subprocesses (each gets
a clean heap; finlab + the engine are memory-heavy). Use --stage A|B|C to run one.
Usage:
  python validate_recent.py [--start YYYY-MM-DD --end YYYY-MM-DD]
                           [--data <by-date 1m dir>] [--trades <real-fill csv>]
                           [--outdir <dir>] [--stage A|B|C]
"""
import os, sys, io, time, argparse
os.chdir(os.path.dirname(os.path.abspath(__file__)))
for k in ["OPENBLAS_NUM_THREADS","OMP_NUM_THREADS","MKL_NUM_THREADS","NUMEXPR_NUM_THREADS"]: os.environ[k]="1"
import warnings; warnings.filterwarnings("ignore")
sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)

_ap=argparse.ArgumentParser()
_ap.add_argument("--start",default="2026-11-23")
_ap.add_argument("--end",default="2026-12-18")
_ap.add_argument("--data",default=r"D:\Codex\2026-12-19\new-chat\outputs\all-stock-1m-by-date\by-date")
_ap.add_argument("--trades",default=r"D:\Codex\2026-12-19\new-chat\outputs\verify_1m_trades.csv")
_ap.add_argument("--outdir",default="")
_ap.add_argument("--stage",default="",choices=["","A","B","C"])
_a=_ap.parse_args()
REPORT_START=_a.start; REPORT_END=_a.end; S=REPORT_START; E=REPORT_END
DATA=_a.data; TRADES_CSV=_a.trades
OUT=_a.outdir or os.path.dirname(os.path.abspath(TRADES_CSV))
HIST="2024-01-01"; WIN_START="2026-09-15"; COST=0.00111

def stage_A():
    # ===== refresh pred_q + gate real fills =====
    print("[1] finlab daily",flush=True)
    from finlab import data
    def norm(o):
        df=pd.DataFrame(o); df.index=pd.to_datetime(pd.to_datetime(df.index).astype("str").str[:10]); return df
    cp=norm(data.get("price:收盤價"))
    full_cal=pd.DatetimeIndex(sorted(cp.index))
    i50=list(cp.columns).index("0050")
    mcl_full=pd.Series(cp.values[:,i50].astype(float),index=full_cal)
    MT=pd.DataFrame(index=full_cal)
    MT["mkt_vol_5d"]=mcl_full.pct_change().rolling(5).std().shift(1)
    MT["mkt_drawdown"]=(mcl_full/mcl_full.cummax()-1).shift(1)
    MT["prev3_market_ret"]=mcl_full.pct_change().rolling(3).sum().shift(1)
    sgn=np.sign(mcl_full.pct_change().values); cd=np.zeros(len(full_cal)); cur=0
    for i in range(len(full_cal)):
        if sgn[i]<0: cur+=1
        elif sgn[i]>0: cur=0
        cd[i]=cur
    MT["consec_down_days"]=pd.Series(cd,full_cal).shift(1)
    del cp, mcl_full; gc.collect()
    print("   market features done (full 0050) t=",round(time.time()-t0),flush=True)

    def load(name):
        d=norm(data.get(name)); d=d.reindex(index=full_cal)
        return d
    op=load("price:開盤價"); hp=load("price:最高價"); lp=load("price:最低價")
    amt=load("price:成交金額"); sh=load("price:成交股數"); cp=load("price:收盤價")
    cal=pd.DatetimeIndex(sorted(full_cal[full_cal>=pd.Timestamp(HIST)]))
    cols=list(cp.columns); stocks=np.array([str(c) for c in cols])
    def arr(M): return M.reindex(index=cal,columns=cols).values.astype(np.float32)
    OP,CP,AMT=arr(op),arr(cp),arr(amt)
    print("   sliced",OP.shape,"date_max",cal[-1],"t=",round(time.time()-t0),flush=True)

    print("[2] base universe (v13_build)",flush=True)
    pc=np.roll(CP,1,axis=0); pc[0]=np.nan; ptv=np.roll(AMT,1,axis=0); ptv[0]=np.nan
    j50=list(cols).index("0050")
    mo=OP[:,j50]; pmc=np.roll(CP[:,j50],1); pmc[0]=np.nan
    mktgap=np.nan_to_num(mo/pmc-1.0,nan=0.0); mv=mktgap[:,None]
    gap=OP/pc-1.0; adj=gap-mv
    def tsz(p):
        if p<10: return 0.01
        if p<50: return 0.05
        if p<100: return 0.1
        if p<500: return 0.5
        if p<1000: return 1.0
        return 5.0
    RU=pc*1.10; RD=pc*0.90
    tvv=np.vectorize(tsz)(RU); tdv=np.vectorize(tsz)(RD)
    LU=np.round(np.floor(np.round(RU/tvv,9))*tvv,4); LD=np.round(np.ceil(np.round(RD/tdv,9))*tdv,4)
    A=np.abs(adj); short=adj>0
    TK=np.vectorize(tsz)(np.where(short,LU,LD))
    ztd=np.where(short,(LU-OP)/np.where(OP==0,1,OP),(OP-LD)/np.where(OP==0,1,OP))
    base=(A>=0.015)&(OP>=30)&(ptv>=1e7)&np.isfinite(pc)&np.isfinite(OP)&(ztd>0)
    base&=~((OP>=LU-1e-6)|(OP<=LD+1e-6))
    base&=np.where(short,A>=0.015,A>=0.05)
    base_nb=base.copy()
    try:
        LQ=norm(data.get("security_lending_sell:借券賣出限額")).reindex(index=full_cal,columns=cols).shift(1).reindex(index=cal)
        can=(LQ.values>0); base&=np.where(short,can,True); print("   borrow filter applied",flush=True)
    except Exception as e:
        print("   borrow SKIPPED:",repr(e)[:120],flush=True)
    wmask=(cal>=pd.Timestamp(WIN_START))&(cal<=pd.Timestamp(REPORT_END))
    b2=base&np.repeat(wmask[:,None],len(cols),axis=1)
    ri,ci=np.nonzero(b2)
    out=pd.DataFrame({"date":cal[ri],"stock":stocks[ci],
        "direction":np.where(short[ri,ci],"SHORT","LONG"),
        "adj_gap":adj[ri,ci].astype(float),"market_ret":mv[ri,0].astype(float),"entry":OP[ri,ci].astype(float),
        "prev_close":pc[ri,ci].astype(float),"lu":LU[ri,ci].astype(float),"ld":LD[ri,ci].astype(float),
        "tick":TK[ri,ci].astype(float),"zt_dist":ztd[ri,ci].astype(float)})
    out["abs_gap"]=out["adj_gap"].abs()
    out=out.sort_values(["date","stock"]).reset_index(drop=True)
    _nbri,_nbci=np.nonzero(base_nb&np.repeat(wmask[:,None],len(cols),axis=1))
    _nbdf=pd.DataFrame({"d":cal[_nbri],"s":stocks[_nbci]}).astype({"s":str})
    _nbset=set(zip(_nbdf["d"].dt.strftime("%Y-%m-%d"),_nbdf["s"]))
    _bdf=pd.DataFrame({"d":cal[ri],"s":stocks[ci]}).astype({"s":str})
    _bset=set(zip(_bdf["d"].dt.strftime("%Y-%m-%d"),_bdf["s"]))
    out["month"]=out["date"].dt.month; out["weekday"]=out["date"].dt.weekday
    print("   universe rows:",len(out),out["direction"].value_counts().to_dict(),"t=",round(time.time()-t0),flush=True)
    del OP,CP,AMT,pc,ptv,gap,adj,LU,LD,TK,ztd,A,base,b2; gc.collect()

    print("[3] signal-count features",flush=True)
    c30=np.zeros(len(out)); hy=np.zeros(len(out),bool)
    dv=out["date"].values; sv=out["stock"].values
    calD=np.sort(np.unique(dv)); pos={d:i for i,d in enumerate(calD)}
    order=np.argsort(sv,kind="stable")
    for st,idx0 in pd.Series(order).groupby(sv[order]):
        idx=idx0.values; ds=np.array([pos[x] for x in dv[idx]],dtype=np.int64)
        for k in range(1,len(idx)):
            i=idx[k]; w=ds[:k]; c30[i]=int(((ds[k]-w)<=30).sum()); hy[i]=bool((ds[k]-w[-1])==1)
    out["stock_signals_30d"]=c30; out["had_signal_yesterday"]=hy.astype(int)
    out["signals_today"]=out.groupby("date")["stock"].transform("size")
    for c in MT.columns: out[c]=MT[c].reindex(out["date"]).values
    out["price"]=out["prev_close"]

    print("[4] zt_factors for candidate stocks only",flush=True)
    cand=sorted(set(out["stock"].values))
    sub=[c for c in cand if c in cols]
    def arr2(M): return M.reindex(index=cal,columns=sub).values.astype(np.float32)
    C=arr2(cp); H=arr2(hp); L=arr2(lp); O=arr2(op); V=arr2(sh)
    del op,hp,lp,amt,sh,cp; gc.collect()
    sc=pd.Index(sub)
    PCc=pd.DataFrame(C,index=cal,columns=sc).shift(1); valid=PCc.notna()&(PCc>0)
    tickv=np.select([PCc.values<10,PCc.values<100,PCc.values<500,PCc.values<1000,PCc.values<5000],
        [0.05,0.1,0.5,1.0,5.0],10.0)
    LUf=np.floor(PCc.values*1.10/tickv)*tickv; LDf=np.ceil(PCc.values*0.90/tickv)*tickv
    up_t=(H>=LUf-1e-9)&valid.values; up_l=(C>=LUf-1e-9)&valid.values
    dn_t=(L<=LDf+1e-9)&valid.values; dn_l=(C<=LDf+1e-9)&valid.values
    gu=(O>=PCc.values*1.05)&valid.values; gd=(O<=PCc.values*0.95)&valid.values
    def mk(a): return pd.DataFrame(np.asarray(a,dtype=np.float32),index=cal,columns=sc)
    def rate(n,d,w,md):
        a=mk(n).rolling(w).sum(); b=mk(d).rolling(w).sum(); return (a/b).where(b>=md)
    ZF={}
    for w,md in [(250,3),(500,5)]:
        ZF["lock_rate_up_%d"%w]=rate(up_t,up_t,w,md); ZF["touch_rate_up_%d"%w]=rate(up_t&gu,gu,w,md)
        ZF["lock_rate_dn_%d"%w]=rate(dn_t,dn_t,w,md); ZF["touch_rate_dn_%d"%w]=rate(dn_t&gd,gd,w,md)
    ZF["zt_close_20"]=mk(up_l).rolling(20).sum(); ZF["zt_close_60"]=mk(up_l).rolling(60).sum()
    ZF["gapup_60"]=mk(gu).rolling(60).sum(); ZF["gapdn_60"]=mk(gd).rolling(60).sum()
    ZF["vol_ratio"]=mk(V)/mk(V).rolling(20).mean(); ZF["ret_20"]=mk(C)/mk(C).shift(20)-1
    ZF["dist_hi60"]=mk(C)/mk(C).rolling(60).max()-1
    for k in list(ZF): ZF[k]=ZF[k].shift(1)
    print("   zt_factors",len(ZF),"for",len(sub),"stocks t=",round(time.time()-t0),flush=True)
    ov=out["stock"].values; odv=out["date"].values
    for c in ["lock_rate_up_500","touch_rate_up_500","lock_rate_dn_500","touch_rate_dn_500",
              "zt_close_20","zt_close_60","gapup_60","gapdn_60","vol_ratio","ret_20","dist_hi60"]:
        W=ZF[c]; wi={d:i for i,d in enumerate(W.index.values)}; wc={s:j for j,s in enumerate([str(x) for x in W.columns])}
        A2=W.values
        ridx=np.fromiter((wi.get(x,-1) for x in odv),dtype=np.int64,count=len(out))
        cidx=np.fromiter((wc.get(x,-1) for x in ov),dtype=np.int64,count=len(out))
        ok=(ridx>=0)&(cidx>=0); vals=np.full(len(out),np.nan)
        if ok.any(): vals[ok]=A2[ridx[ok],cidx[ok]]
        out[c]=vals
    del C,H,L,O,V,PCc; gc.collect()

    print("[5] score with frozen model -> pred_q",flush=True)
    m=pickle.load(open("v13_model.pkl","rb"))
    need=sorted({c for e in list(m["prod_models"].values())+list(m["prod_models2"].values()) for c in e["cols"]})
    X=out.copy(); miss=[c for c in need if c not in X.columns]
    X=X.reindex(columns=list(X.columns)+miss)
    print("   model needs",len(need),"cols; missing:",miss,flush=True)
    def qtl(pool,vals):
        p=np.sort(np.asarray(pool,dtype=float)); return np.searchsorted(p,np.asarray(vals,dtype=float),side="left")/len(p)
    pr1=np.full(len(X),np.nan); pr2=np.full(len(X),np.nan); dirs=out["direction"].values
    for direc in ("SHORT","LONG"):
        mask=dirs==direc
        if not mask.any(): continue
        for key,tg in (("prod_models",1),("prod_models2",2)):
            e=m[key][direc]; XX=X.loc[mask,e["cols"]].apply(pd.to_numeric,errors="coerce").values
            pv=e["model"].predict(XX)
            if tg==1: pr1[mask]=pv
            else: pr2[mask]=pv
    out["pred_q"]=qtl(m["pool2"],np.nan_to_num(pr2,nan=0.0)); out["pred"]=pr2
    rep=out[(out["date"]>=pd.Timestamp(REPORT_START))&(out["date"]<=pd.Timestamp(REPORT_END))]
    print("   candidates",len(rep),"pred_q>=0.20:",int((rep["pred_q"]>=0.20).sum()),"t=",round(time.time()-t0),flush=True)

    out.to_pickle("_scored_universe_recent.pkl")
    print("[6] gate existing real-fill trades",flush=True)
    tr=pd.read_csv(TRADES_CSV,encoding="utf-8-sig",dtype={"股票":str}); tr["股票"]=tr["股票"].str.zfill(4)
    key=rep[["date","stock","pred_q"]].copy(); key["date"]=key["date"].dt.strftime("%Y-%m-%d")
    key=key.rename(columns={"date":"日期","stock":"股票"}).drop_duplicates(["日期","股票"])
    tr=tr.merge(key,on=["日期","股票"],how="left")
    n_noq=int(tr["pred_q"].isna().sum())
    _tk=list(zip(tr["日期"],tr["股票"]))
    _in_nb=sum(1 for k in _tk if k in _nbset); _in_b=sum(1 for k in _tk if k in _bset)
    print("   381 raw 拆解: 通過base(不含融券)=%d | 可借券(進策略)=%d | 因不可借券被擋=%d"%(_in_nb,_in_b,_in_nb-_in_b),flush=True)
    kept=tr[tr["pred_q"].fillna(-1)>=PRED_Q_MIN].copy()
    print("   raw %d | no-pred_q %d | kept %d"%(len(tr),n_noq,len(kept)),flush=True)
    os.makedirs(OUT,exist_ok=True)
    kept=kept.sort_values(["日期","真實淨pct"])
    kept.to_csv(os.path.join(OUT,"real_strategy_trades.csv"),index=False,encoding="utf-8-sig")
    daily=kept.groupby("日期").agg(筆數=("真實淨pct","size"),勝率pct=("真實淨pct",lambda s:100*(s>0).mean()),
        平均淨pct=("真實淨pct","mean"),中位淨pct=("真實淨pct","median"),合計pct等權=("真實淨pct","sum"),
        最差pct=("真實淨pct","min"),最好pct=("真實淨pct","max")).round(3).reset_index()
    daily.to_csv(os.path.join(OUT,"real_strategy_daily.csv"),index=False,encoding="utf-8-sig")
    print("\n=== 真實策略版 (pred_q>=0.20 + S3 + 真實09:01成交) 逐日 ===")
    print(daily.to_string(index=False))
    print("\n=== 總計 ===")
    print("筆數 %d 勝率 %.1f%% 平均 %.3f%% 中位 %.3f%% 等權合計 %.1f%%"%(
        len(kept),100*(kept["真實淨pct"]>0).mean(),kept["真實淨pct"].mean(),kept["真實淨pct"].median(),kept["真實淨pct"].sum()))
    print("出場:",dict(kept["出場原因"].value_counts()))
    print("\n=== 對照 原始訊號版(未套pred_q) ===")
    print("筆數 %d 勝率 %.1f%% 平均 %.3f%% 等權合計 %.1f%%"%(
        len(tr),100*(tr["真實淨pct"]>0).mean(),tr["真實淨pct"].mean(),tr["真實淨pct"].sum()))
    drop=tr[tr["pred_q"].fillna(-1)<PRED_Q_MIN]
    print("被pred_q濾掉 %d 筆 平均 %.3f%% (模型有效則被濾者較差)"%(len(drop),drop["真實淨pct"].mean() if len(drop) else float("nan")))
    print("pred_q 分位 vs 真實淨pct Spearman:",round(pd.Series(kept["pred_q"]).corr(kept["真實淨pct"],method="spearman"),3) if len(kept)>2 else "n/a")
    print("DONE t=",round(time.time()-t0))

def stage_B():
    # ===== build recent full-schema signals =====
    out=pd.read_pickle("_scored_universe_recent.pkl")
    print("scored rows",len(out),"t=",round(time.time()-t0),flush=True)

    # model outputs pr1/q1/tp/base_pos from features already in `out`
    m=pickle.load(open("v13_model.pkl","rb"))
    need=sorted({c for e in list(m["prod_models"].values())+list(m["prod_models2"].values()) for c in e["cols"]})
    X=out.copy(); miss=[c for c in need if c not in X.columns]; X=X.reindex(columns=list(X.columns)+miss)
    def qtl(pool,vals):
        p=np.sort(np.asarray(pool,dtype=float)); return np.searchsorted(p,np.asarray(vals,dtype=float),side="left")/len(p)
    pr1=np.full(len(X),np.nan); pr2=np.full(len(X),np.nan); dirs=out["direction"].values
    for direc in ("SHORT","LONG"):
        mask=dirs==direc
        if not mask.any(): continue
        for key,tg in (("prod_models",1),("prod_models2",2)):
            e=m[key][direc]; XX=X.loc[mask,e["cols"]].apply(pd.to_numeric,errors="coerce").values
            pv=e["model"].predict(XX)
            if tg==1: pr1[mask]=pv
            else: pr2[mask]=pv
    out["pred1"]=pr1; out["pred"]=pr2
    out["q1"]=qtl(m["pool1"],np.nan_to_num(pr1,nan=0.0))
    out["pred_q"]=qtl(m["pool2"],np.nan_to_num(pr2,nan=0.0))
    out["tp"]=np.where(out["q1"].values>=0.85,0.20,0.12)
    lad=[0.04,0.05,0.07,0.09,0.12]
    out["base_pos"]=pd.cut(out["pred_q"],[0,.20,.42,.61,.78,1.0],labels=lad).astype(float)
    print("model outputs set t=",round(time.time()-t0),flush=True)

    # day OHLC + prev_turnover from finlab
    from finlab import data
    def norm(o):
        df=pd.DataFrame(o); df.index=pd.to_datetime(pd.to_datetime(df.index).astype("str").str[:10]); return df
    hp=norm(data.get("price:最高價")); lp=norm(data.get("price:最低價")); cp=norm(data.get("price:收盤價")); amt=norm(data.get("price:成交金額"))
    cal=pd.DatetimeIndex(sorted(cp.index)); pos={d:i for i,d in enumerate(cal)}
    dv=out["date"].values; sv=out["stock"].astype(str).values
    dh=np.full(len(out),np.nan); dl=np.full(len(out),np.nan); dc=np.full(len(out),np.nan); ptv=np.full(len(out),np.nan)
    hiv=hp.values; lv=lp.values; cv=cp.values; av=amt.values
    hcols={s:j for j,s in enumerate([str(x) for x in hp.columns])}
    for i,(d,s) in enumerate(zip(dv,sv)):
        di=pos.get(pd.Timestamp(d)); j=hcols.get(s,-1)
        if di is None or j<0: continue
        dh[i]=hiv[di,j]; dl[i]=lv[di,j]; dc[i]=cv[di,j]
        if di>0: ptv[i]=av[di-1,j]
    out["day_high"]=dh; out["day_low"]=dl; out["day_close"]=dc; out["prev_turnover"]=ptv
    out["raw_gap"]=out["adj_gap"]+out["market_ret"]
    out["year"]=out["date"].dt.year

    # realized pnl p12/p exactly as v13_train.pnl
    def pnl(d,tp,sl):
        e=d["entry"].values; hi=d["day_high"].values; lo=d["day_low"].values; cl=d["day_close"].values
        lu=d["lu"].values; ld=d["ld"].values; tk=d["tick"].values
        s=(d["direction"]=="SHORT").values; o=np.zeros(len(d))
        for sh in [True,False]:
            msk=s==sh
            if not msk.any(): continue
            ee=e[msk]
            if sh:
                tpp=ee*(1-tp); slp=np.minimum(ee*(1+sl), np.round(lu[msk]-tk[msk],2))
                r=(ee-cl[msk])/ee; h=hi[msk]>=slp; r[h]=-(slp[h]-ee[h])/ee[h]; hp2=lo[msk]<=tpp; r[hp2]=tp
            else:
                tpp=ee*(1+tp); slp=np.maximum(ee*(1-sl), np.round(ld[msk]+tk[msk],2))
                r=(cl[msk]-ee)/ee; h=lo[msk]<=slp; r[h]=-(ee[h]-slp[h])/ee[h]; hp2=hi[msk]>=tpp; r[hp2]=tp
            o[msk]=r
        return o-2*COST
    out["p12"]=pnl(out,0.12,0.04)
    out["p"]=np.where(out["tp"].values>=0.20, pnl(out,0.20,0.04), pnl(out,0.12,0.04))
    print("pnl set t=",round(time.time()-t0),flush=True)

    base=pd.read_pickle("signals_v13.pkl")
    cols=list(base.columns)
    rec=out.copy()
    for c in cols:
        if c not in rec.columns: rec[c]=np.nan
    rec=rec[cols]
    rec["stock"]=rec["stock"].astype(str)
    comb=pd.concat([base,rec],ignore_index=True)
    comb=comb.sort_values(["date","stock"]).reset_index(drop=True)
    comb.to_pickle("signals_v13_recent.pkl")
    print("SAVED signals_v13_recent.pkl rows",len(comb),"orig",len(base),"added",len(rec),
          "date_max",str(comb['date'].max()),"t=",round(time.time()-t0))
    print("recent pred_q>=0.20:",int((rec['pred_q']>=0.20).sum()),"of",len(rec))

def stage_C():
    # ===== run real sizing engine on recent OOS =====
    # monkeypatch run_backtest to read the extended signals, THEN import v13_target
    import v13_engine
    _orig=v13_engine.run_backtest
    def _rb(**kw):
        kw.pop("sig",None); return _orig(sig="signals_v13_recent.pkl",**kw)
    v13_engine.run_backtest=_rb
    import v13_target as T
    import strategy_core as SC
    print("v13_target imported, D rows",len(T.D),"t=",round(time.time()-t0),flush=True)

    # inject price_dir for S3-passing recent rows (from the real-fill trades)
    tr=pd.read_csv(os.path.join(OUT,"real_strategy_trades.csv"),encoding="utf-8-sig",dtype={"股票":str})
    tr["股票"]=tr["股票"].str.zfill(4)
    pd_map={(d,s):float(p)/100.0 for d,s,p in zip(tr["日期"],tr["股票"],tr["price_dir_pct"])}
    T.D["_dk"]=pd.to_datetime(T.D["date"]).dt.strftime("%Y-%m-%d"); T.D["_sk"]=T.D["stock"].astype(str).str.zfill(4)
    T.D["price_dir"]=[pd_map.get((a,b),np.nan) for a,b in zip(T.D["_dk"],T.D["_sk"])]
    T.D=T.D.drop(columns=["_dk","_sk"])

    D=T.D.copy(); D["_d"]=pd.to_datetime(D["date"])
    mon=D[(D["_d"]>=pd.Timestamp(S))&(D["_d"]<=pd.Timestamp(E))]
    QMIN=SC.PRED_Q_MIN; TH=SC.S3_MAX_VS_OPEN; GAPMAX=SC.GAP_MAX_SHORT; ZTMIN=SC.ZT_MIN_DIST; SS=SC.SIZE_SCALE
    BASEF=mon[(~mon["blocked"].values)&(mon["pred_q"].fillna(-1)>=QMIN)&(mon["price_dir"]<TH)]
    print("BASEF recent rows",len(BASEF),"t=",round(time.time()-t0),flush=True)

    # build opening-dollar-volume matrix (09:01) from by-date 1m
    def read0901(f):
        ds=os.path.basename(f)[:-4]; out={}
        with open(f,encoding="utf-8-sig",newline="") as fh:
            rdr=csv.reader(fh); next(rdr)
            for r in rdr:
                if len(r)!=10: continue
                if r[2]!="09:01": continue
                try: v=float(r[9]); c=float(r[8])
                except: continue
                out[r[3].zfill(4)]=v*c
        return ds,out
    fv={}
    for f in sorted(glob.glob(os.path.join(DATA,"*.csv"))):
        ds,d=out=read0901(f)
        for code,val in d.items(): fv[(pd.Timestamp(ds),code)]=val
    pairs=[(str(pd.Timestamp(x).date()),str(s).zfill(4)) for x,s in zip(BASEF["date"],BASEF["stock"])]
    codes=sorted({c for _,c in pairs}); dts=sorted({pd.Timestamp(dd) for dd,_ in pairs})
    FV=pd.DataFrame(0.0,index=dts,columns=codes)
    miss=0
    for dd,c in pairs:
        v=fv.get((pd.Timestamp(dd),c))
        if v is None: miss+=1; continue
        FV.at[pd.Timestamp(dd),c]=v
    print("TO1 built",FV.shape,"missing 09:01 vol:",miss,"t=",round(time.time()-t0),flush=True)

    T.GROUPS={d:g for d,g in BASEF.groupby("date")}; T.days=sorted(BASEF["date"].unique())
    T.TO1=FV; T.K_OPEN=1.0
    r=T.run(slip_scale=1.0,date_min=S,s3=False,size_scale=SS,exposure=1.0,
            gap_max=GAPMAX,zt_min_dist=ZTMIN,liq=T.REAL_OPEN_CAP,brake=SC.BRAKE,capture=True)
    print("run done t=",round(time.time()-t0),flush=True)

    CAP0=T.CAP0
    yrs=sorted(r["yearly"]); rets=[r["yearly"][k]/CAP0*100 for k in yrs]
    win=100.0*sum(1 for t in r["trades"] if t[3]*t[4]>0)/max(len(r["trades"]),1)
    print("\n=== 組合(引擎口徑, 可比 +147%% 口徑) 近期 OOS %s~%s ==="%(S,E))
    print("交易筆=%d  淨勝率=%.1f%%  筆/日=%.1f"%(len(r["trades"]),win,r["per_day"]))
    print("區間組合報酬(對450萬)=%+.1f%%  部位MDD=%+.2f%%  煞車日=%s"%(
        sum(rets), r["mdd"], r.get("brake_days","?")))
    print("逐年:",{y:round(x,1) for y,x in zip(yrs,rets)})

    # portfolio daily path
    dp=pd.DataFrame(r["daily"],columns=["date","yuan","book","dd"])
    dp["date"]=pd.to_datetime(dp["date"]).dt.strftime("%Y-%m-%d")
    dp["當日pct_對450萬"]=(dp["yuan"]/CAP0*100).round(3); dp["book"]=dp["book"].round(0); dp["dd_pct"]=(dp["dd"]*100).round(2)
    dp[["date","yuan","當日pct_對450萬","book","dd_pct"]].to_csv(os.path.join(OUT,"real_strategy_portfolio_daily.csv"),index=False,encoding="utf-8-sig")
    print("\n逐日組合(引擎):")
    print(dp[["date","當日pct_對450萬","dd_pct"]].to_string(index=False))
    # per-trade engine
    tt=[]
    for (dd,code,side,notional,gross,reason,pr,ex) in r["trades"]:
        tt.append(dict(日期=dd,股票=code,方向=side,口數=int(round(notional/1000.0/pr)) if pr>0 else 0,
            名目=round(notional),進場=round(pr,3),出場=round(ex,3),原因=reason,引擎淨pct=round(gross*100,3)))
    pd.DataFrame(tt).to_csv(os.path.join(OUT,"real_strategy_portfolio_trades.csv"),index=False,encoding="utf-8-sig")
    print("\nWROTE real_strategy_portfolio_daily.csv / real_strategy_portfolio_trades.csv")
    print("DONE t=",round(time.time()-t0))
if __name__=="__main__":
    if _a.stage:
        import numpy as np, pandas as pd, pickle, gc, csv, glob
        import strategy_core as SC
        PRED_Q_MIN=SC.PRED_Q_MIN
        t0=time.time()
        {"A":stage_A,"B":stage_B,"C":stage_C}[_a.stage]()
    else:
        import subprocess
        base=[sys.executable, os.path.abspath(__file__),
              "--start",REPORT_START,"--end",REPORT_END,"--data",DATA,"--trades",TRADES_CSV]
        if _a.outdir: base+=["--outdir",_a.outdir]
        for st in ("A","B","C"):
            print("\n########## STAGE",st,"##########",flush=True)
            rc=subprocess.call(base+["--stage",st])
            if rc!=0:
                print("STAGE",st,"FAILED rc=",rc,flush=True); sys.exit(rc)
        print("\nALL STAGES DONE -> real_strategy_*.csv in",OUT,flush=True)
