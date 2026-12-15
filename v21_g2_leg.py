"""v21_g2_leg.py - dump the conservative 隔日沖 locked leg per-trade + per-day for real-world queue validation.
Same selection as v21_combine_g2 (high-turnover locks, weights fit <=2019). Window 2023-05+ (matches the combined headline).
CSVs are data, not committed to repo."""
import io,sys; sys.stdout=io.TextIOWrapper(sys.stdout.buffer,encoding="utf-8",line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd
import strategy_core as SC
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
GB=_gfit(gd[(gd.cohort=="locked")&(gd.year<=2019)])
lk=gd[gd.cohort=="locked"]
thr=lk[lk.year>=2020].vol_ratio.median()
sub=lk[(lk.vol_ratio>=thr)&(lk.year>=2014)].copy()
X=pd.DataFrame({f:_xr(sub[f],sub["date"]) for f in GF}).fillna(0.5)
sub["sc"]=(X*GB.values).sum(axis=1); sub["pnl_net"]=sub.gap_open-GCOST
sel=sub.sort_values(["date","sc"]).groupby("date").tail(GK).copy()
cal=pd.DatetimeIndex(sorted(gd.date.unique())); nxt=pd.Series(cal,index=cal).shift(-1).dropna()
exitmap={str(k.date()):str(v.date()) for k,v in nxt.items()}
sel["exit_date"]=sel.date.map(lambda d: exitmap.get(str(pd.Timestamp(d).date()),""))
sel["date_s"]=sel.date.map(lambda d: str(pd.Timestamp(d).date()))
win=sel[sel.date_s>=SC.DATE_MIN].copy()
cols=["date_s","exit_date","stock","lu","vol_ratio","gap_open","pnl_net","sc","amp_20","tor_sh_t"]
out=win[cols].sort_values(["date_s","sc"],ascending=[True,False])
out.to_csv("v21_g2_leg_trades.csv",index=False,encoding="utf-8-sig")
day=win.assign(y=win.pnl_net*GW).groupby("date_s").agg(n=("stock","size"),day_pnl_frac=("y","sum")).reset_index()
day.to_csv("v21_g2_leg_daily.csv",index=False,encoding="utf-8-sig")
print(f"window {SC.DATE_MIN}+  trades={len(win)}  days={win.date_s.nunique()}  per-trade net={win.pnl_net.mean()*100:+.2f}%  WR={(win.pnl_net>0).mean()*100:.1f}%")
print(f"vol_ratio of queued: median={win.vol_ratio.median():.2f}  min={win.vol_ratio.min():.2f}")
print(f"sellable-at-open (gap_open<0.099): {(win.gap_open<0.099).mean()*100:.1f}%")
print("wrote v21_g2_leg_trades.csv, v21_g2_leg_daily.csv")
