"""v21_g2_fillrate.py - MEASURE the historical fill rate of the conservative 隔日沖 locked leg from 1m data.
For each queued pick, was there SELL volume traded AT the pinned limit price in 13:15-13:25? If yes a buy queue fills.
Same selection as v21_combine_g2 (high-turnover locks, weights fit <=2019). Replaces the assumed fill rate with a measured one."""
import io,sys,os; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import strategy_core as SC
GC_FEE=0.000238; GCOST=2*GC_FEE+0.003+0.001; GK=5
GF=["upclose_ratio_20","redbody_ratio_20","ret_5","ret_20","dist_ma20","dist_hi60","amp_20","tor_sh_t","vol_ratio","days_since_zt","close_pos","upper_wick","gap_t","冲高_t","mkt_ret_5","net_trust_volshare_t1","net_dealer_volshare_t1","net_foreign_volshare_t1","margin_buy_volshare_t1"]
ONE=r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
ONEF={f[:-8]:os.path.join(ONE,f) for f in os.listdir(ONE) if f.endswith(".parquet")}
gd=pd.read_pickle(r"D:\gapfade_data\g2_panel.pkl")
gd["cohort"]=np.where(gd.zt_locked>0.5,"locked",np.where(gd.zt_touch>0.5,"fell_back","big_up"))
def _xr(s,by): return s.groupby(by).rank(pct=True)
def _gfit(dtr):
    dd=dtr.dropna(subset=GF+["gap_open"])
    X=np.c_[np.ones(len(dd)),pd.DataFrame({f:_xr(dd[f],dd["date"]) for f in GF}).values]
    y=dd.gap_open.clip(dd.gap_open.quantile(.01),dd.gap_open.quantile(.99)).values
    return pd.Series(np.linalg.lstsq(X,y,rcond=None)[0][1:],index=GF)
GB=_gfit(gd[(gd.cohort=="locked")&(gd.year<=2019)])
lk=gd[gd.cohort=="locked"]
thr=lk[lk.year>=2020].vol_ratio.median()
sub=lk[(lk.vol_ratio>=thr)&(lk.year>=2014)].copy()
X=pd.DataFrame({f:_xr(sub[f],sub["date"]) for f in GF}).fillna(0.5)
sub["sc"]=(X*GB.values).sum(axis=1); sub["pnl_net"]=sub.gap_open-GCOST
sub["date_s"]=sub.date.map(lambda d: str(pd.Timestamp(d).date()))
sel=sub.sort_values(["date","sc"]).groupby("date").tail(GK).copy()
win=sel[sel.date_s>=SC.DATE_MIN].copy()
need={}
for _,r in win.iterrows(): need.setdefault(str(r["stock"]),set()).add(r["date_s"])
print(f"measuring fill for {len(win)} picks across {len(need)} stocks ...",flush=True)
def pinned_sell(path,dates):
    try: m=pd.read_parquet(path,columns=["time","close","volume"])
    except Exception: return {}
    t=pd.to_datetime(m["time"]); mins=(t.dt.hour*60+t.dt.minute).values; ds=t.dt.normalize().dt.strftime("%Y-%m-%d").values
    cl=m["close"].values; vv=m["volume"].values; out={}
    want={d for d in dates}
    for dcode in want:
        sel2=(ds==dcode)&(mins>=795)&(mins<=805)
        if not sel2.any(): out[dcode]=(None,0.0); continue
        c=cl[sel2]; v=vv[sel2]; lu=float(c.max())
        pin=c>=lu-1.005; sell=float((c[pin]*v[pin]).sum())*1000.0
        last=bool(c[-1]>=lu-0.005)
        out[dcode]=(last and sell>0.0, sell)
    return out
res=[]
done=0
for stk,dset in need.items():
    p=ONEF.get(stk); done+=1
    if done%200==0: print(f"  {done}/{len(need)}",flush=True)
    if not p:
        for d in dset: res.append((d,stk,None,0.0))
        continue
    fm=pinned_sell(p,dset)
    for d in dset: fm_d=fm.get(d,(None,0.0)); res.append((d,stk,fm_d[0],fm_d[1]))
fr=pd.DataFrame(res,columns=["date_s","stock","fillable","cap"]).drop_duplicates(["date_s","stock"])
m=win.merge(fr,on=["date_s","stock"],how="left")
have=m["fillable"].notna()
print("",flush=True)
print(f"picks with 1m data: {int(have.sum())}/{len(m)}")
print(f"MEASURED fill rate (sell traded at pinned limit): {(m.loc[have,"fillable"].astype(bool)).mean()*100:.1f}%")
m["vr_bin"]=pd.qcut(m["vol_ratio"],4,labels=["Q1低","Q2","Q3","Q4高"],duplicates="drop")
print("fill rate by vol_ratio quartile:"); print(m[have].groupby("vr_bin",observed=True)["fillable"].apply(lambda s:f"{s.astype(bool).mean()*100:.1f}% (n={len(s)})").to_string())
m.to_csv("v21_g2_fillrate.csv",index=False,encoding="utf-8-sig")
print("wrote v21_g2_fillrate.csv")
