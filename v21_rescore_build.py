# Re-score test: replace 0050 market-gap with the synthetic (cap-weighted all) gap
# on the 38 TWSE opening-deferral days in 2025, then re-derive pred_q via the SAME
# walk-forward pipeline as v13_train.py. Only market_ret/adj_gap/abs_gap change on
# those days; candidate own-gap (raw_gap) and prior-close market features are untouched.
import pandas as pd, numpy as np, warnings, time; warnings.filterwarnings("ignore")
from sklearn.ensemble import HistGradientBoostingRegressor
COST=0.00111
d=pd.read_pickle("universe15_nola.pkl").reset_index(drop=True)
print("universe",len(d),flush=True)

# --- perturb the 38 deferred days to the synthetic market gap ---
syn=pd.read_pickle(r"D:\Codex\2026-12-19\new-chat\outputs\_synthetic_cap.pkl")
syn["dk"]=pd.to_datetime(syn.index).strftime("%Y-%m-%d")
cap=syn.set_index("dk")["cap_all"]
defer=pd.read_csv(r"D:\Codex\2026-12-19\new-chat\outputs\_defer_2025.csv")["date"].tolist()
d["dk"]=pd.to_datetime(d["date"]).dt.strftime("%Y-%m-%d")
mask=d["dk"].isin(defer)
print("deferred rows touched:",int(mask.sum()),"days:",d.loc[mask,"dk"].nunique(),flush=True)
new_mkt=d.loc[mask,"dk"].map(cap).astype(float).values
print("synthetic gap on those days: mean %+.4f%%  |x|>1%% %.1f%%"%(
    new_mkt.mean()*100,(np.abs(new_mkt)>0.01).mean()*100),flush=True)
print("real market_ret on those days: mean %+.4f%%"%(d.loc[mask,"market_ret"].mean()*100),flush=True)
d.loc[mask,"market_ret"]=new_mkt
d.loc[mask,"adj_gap"]=d.loc[mask,"raw_gap"].values-new_mkt
d.loc[mask,"abs_gap"]=np.abs(d.loc[mask,"adj_gap"].values)

def pnl(d,tp,sl):
    e=d["entry"].values; hi=d["day_high"].values; lo=d["day_low"].values; cl=d["day_close"].values
    lu=d["lu"].values; ld=d["ld"].values; tk=d["tick"].values
    s=(d["direction"]=="SHORT").values; out=np.zeros(len(d))
    for sh in [True,False]:
        m=s==sh
        if not m.any(): continue
        ee=e[m]
        if sh:
            tpp=ee*(1-tp); slp=np.minimum(ee*(1+sl), np.round(lu[m]-tk[m],2))
            r=(ee-cl[m])/ee
            h=hi[m]>=slp; r[h]=-(slp[h]-ee[h])/ee[h]
            hp=lo[m]<=tpp; r[hp]=tp
        else:
            tpp=ee*(1+tp); slp=np.maximum(ee*(1-sl), np.round(ld[m]+tk[m],2))
            r=(cl[m]-ee)/ee
            h=lo[m]<=slp; r[h]=-(ee[h]-slp[h])/ee[h]
            hp=hi[m]>=tpp; r[hp]=tp
        out[m]=r
    return out-2*COST
d["p12"]=pnl(d,0.12,0.04)
CAND=["adj_gap","abs_gap","zt_dist","market_ret","mkt_vol_5d","mkt_drawdown","prev3_market_ret",
 "consec_down_days","signals_today","stock_signals_30d","had_signal_yesterday",
 "month","weekday","dist_hi60","ret_20","vol_ratio","price","zt_close_20","zt_close_60",
 "gapup_60","gapdn_60","lock_rate_up_500","lock_rate_dn_500","touch_rate_up_500","touch_rate_dn_500"]
def keep(sub,cols):
    return [c for c in cols if pd.to_numeric(sub[c],errors="coerce").dropna().nunique()>=8]
def mkpred(target):
    pred=pd.Series(np.nan,index=d.index)
    for direc in ["SHORT","LONG"]:
        dd=d[d["direction"]==direc]
        y=dd[target].values; yr=dd["year"].values
        for Y in range(2013,2027):
            tr=(yr<Y)&np.isfinite(y); te=(yr==Y)
            if tr.sum()<800 or te.sum()<20: continue
            cols=keep(dd[tr],CAND)
            X=dd[cols].apply(pd.to_numeric,errors="coerce").values
            mdl=HistGradientBoostingRegressor(max_iter=250,learning_rate=0.06,max_depth=5,
                min_samples_leaf=60,l2_regularization=1.0,random_state=0).fit(X[tr],y[tr])
            pred.loc[dd.index[te]]=mdl.predict(X[te])
            print(f"   {direc} {Y} train={int(tr.sum())} test={int(te.sum())} cols={len(cols)} t={round(time.time()-t0)}s",flush=True)
    return pred
def causal_q(pred, minpool=500):
    q=pd.Series(0.5,index=d.index)
    order=sorted(d["date"].unique()); buf=[]
    for dt in order:
        idx=d.index[d["date"]==dt].values
        pv=pred.loc[idx].values
        if len(buf)>=minpool:
            pool=np.sort(np.asarray(buf,dtype=float))
            q.loc[idx]=np.searchsorted(pool,pv,side="left")/len(pool)
        buf.extend(pred.loc[idx].values.tolist())
        if len(buf)>60000: buf=buf[-60000:]
    return q
t0=time.time()
print("pass1...",flush=True); d["pred1"]=mkpred("p12")
d["q1"]=causal_q(d["pred1"])
d["tp"]=np.where(d["q1"].values>=0.85,0.20,0.12)
d["p"]=np.where(d["tp"].values>=0.20, pnl(d,0.20,0.04), pnl(d,0.12,0.04))
print("pass2...",flush=True); d["pred"]=mkpred("p")
d["pred_q"]=causal_q(d["pred"])
lad=[0.04,0.05,0.07,0.09,0.12]
d["base_pos"]=pd.cut(d["pred_q"],[0,.20,.42,.61,.78,1.0],labels=lad).astype(float)
d.drop(columns=["dk"]).to_pickle("signals_v13_syn.pkl")
print("done",round(time.time()-t0))
