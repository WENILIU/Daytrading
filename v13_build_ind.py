import pandas as pd, numpy as np, pickle, time, warnings; warnings.filterwarnings("ignore")
t0=time.time()
# Same pipeline as v13_build.py, but the RELATIVE BENCHMARK is the stock's OWN INDUSTRY
# (median open-gap of liquid peers in the same TWSE industry) instead of 0050.
# Hypothesis: a stock gapping up while its industry is flat is a cleaner (idiosyncratic)
# fade than one gapping up with its whole sector. Market-regime MT features stay 0050-based.
# Calendar clipped to <=2026-10-30 to match the frozen 0050 baseline for a clean A/B.
from finlab import data
BORROW_FILTER=True
CLIP=pd.Timestamp("2026-10-30")
MIN_PEERS=5
op=data.get("price:開盤價"); hp=data.get("price:最高價"); lp=data.get("price:最低價"); cp=data.get("price:收盤價"); tv=data.get("price:成交金額")
op=op[op.index<=CLIP]; hp=hp[hp.index<=CLIP]; lp=lp[lp.index<=CLIP]; cp=cp[cp.index<=CLIP]; tv=tv[tv.index<=CLIP]
stocks=op.columns.astype(str); op.columns=stocks; cp.columns=stocks; tv.columns=stocks; hp.columns=stocks; lp.columns=stocks
cal=pd.DatetimeIndex(sorted(op.index))
pc=cp.shift(1); ptv=tv.shift(1)
gap_stock=op/pc-1.0
# 0050 market gap (fallback + market-regime features)
mo=op["0050"].values; mc=cp["0050"].values
pmc=np.roll(mc,1,axis=0); pmc[0]=np.nan
mktgap0050=np.nan_to_num(mo/pmc-1.0,nan=0.0)
# --- industry map ---
sc=data.get("security_categories"); sc["symbol"]=sc["symbol"].astype(str)
cat=dict(zip(sc["symbol"],sc["category"]))
EXCL={c for c in set(sc["category"]) if ("etf" in str(c).lower()) or c in ("存託憑證",)}
colcat=pd.Series([cat.get(s,"__none__") for s in stocks], index=stocks)
# liquid peers only (same thresholds as the universe gate)
liquid=(np.isfinite(gap_stock.values)&np.isfinite(op.values)&(op.values>=30)&(ptv.values>=1e7))
LG=pd.DataFrame(liquid, index=cal, columns=stocks)
GS=gap_stock.where(LG)   # NaN where not liquid
# industry median per (date, industry) over liquid peers; count peers
ind_gap_np=np.full((len(cal),len(stocks)),np.nan)
GS_np=GS.values
cv=colcat.values
for c in pd.unique(cv):
    if c=="__none__" or c in EXCL: continue
    colidx=np.where(cv==c)[0]
    if len(colidx)<MIN_PEERS: continue
    sub=GS_np[:,colidx]
    with np.errstate(all="ignore"):
        med=np.nanmedian(sub,axis=1)
    cnt=np.isfinite(sub).sum(axis=1)
    med=np.where(cnt>=MIN_PEERS,med,np.nan)
    ind_gap_np[:,colidx]=med[:,None]
ind_gap=pd.DataFrame(ind_gap_np,index=cal,columns=stocks)
print("industry-gap coverage: %.1f%% of stock-days have an industry benchmark"%(np.isfinite(ind_gap.values).mean()*100),flush=True)
# relative benchmark = industry gap where available, else 0050
mktgap=np.where(np.isfinite(ind_gap.values), ind_gap.values, mktgap0050[:,None])
mktgap=np.nan_to_num(mktgap,nan=0.0)
print("relative-benchmark gap stats: mean",round(mktgap.mean(),5),"std",round(mktgap.std(),5),"|x|>1%",round((np.abs(mktgap)>0.01).mean()*100,1),"%",flush=True)
OP=op.values; HP=hp.values; LP=lp.values; CP=cp.values; TV=tv.values
pcv=np.roll(CP,1,axis=0); pcv[0]=np.nan; ptvv=np.roll(TV,1,axis=0); ptvv[0]=np.nan
mv=mktgap
gap=OP/pcv-1.0; adj=gap-mv
def tsz(p):
    if p<10: return 0.01
    if p<50: return 0.05
    if p<100: return 0.1
    if p<500: return 0.5
    if p<1000: return 1.0
    return 5.0
RU=pcv*1.10; RD=pcv*0.90
t=np.vectorize(tsz)(RU); td=np.vectorize(tsz)(RD)
LU=np.round(np.floor(np.round(RU/t,9))*t,4); LD=np.round(np.ceil(np.round(RD/td,9))*td,4)
A=np.abs(adj); short=adj>0
TK=np.vectorize(tsz)(np.where(short,LU,LD))
ztd=np.where(short,(LU-OP)/np.where(OP==0,1,OP),(OP-LD)/np.where(OP==0,1,OP))
base=(A>=0.015)&(OP>=30)&(ptvv>=1e7)&np.isfinite(pcv)&np.isfinite(OP)&(ztd>0)
base&= ~((OP>=LU-1e-6)|(OP<=LD+1e-6))
base&= np.where(short, A>=0.015, A>=0.05)
DP=pd.read_pickle("disposal_panel_full.pkl"); DP["stock"]=DP["stock"].astype(str)
smap={s:i for i,s in enumerate(stocks)}; dmap={d:i for i,d in enumerate(cal)}
DP["si"]=DP["stock"].map(smap); DP["di"]=DP["date"].map(dmap)
dd=DP.dropna(subset=["si","di"])
disp=np.zeros(OP.shape,bool); disp[dd["di"].astype(int).values,dd["si"].astype(int).values]=True
base&= ~disp
n0=int(base.sum())
if BORROW_FILTER:
    LQ=pd.DataFrame(data.get("security_lending_sell:借券賣出限額"))
    LQ.index=pd.DatetimeIndex(pd.to_datetime(LQ.index))
    LQ.columns=[str(c) for c in LQ.columns]
    LQ=LQ.reindex(index=cal,columns=stocks).shift(1)
    can=LQ.values>0
    base&= np.where(short,can,True)
    print("lending quota dropped",n0-int(base.sum()),flush=True)
print("universe rows:",int(base.sum()),flush=True)
ri,ci=np.nonzero(base)
out=pd.DataFrame({
 "date":cal[ri],"stock":stocks[ci],
 "direction":np.where(short[ri,ci],"SHORT","LONG"),
 "raw_gap":gap[ri,ci],"adj_gap":adj[ri,ci],"market_ret":mv[ri,ci],
 "entry":OP[ri,ci],"day_high":HP[ri,ci],"day_low":LP[ri,ci],"day_close":CP[ri,ci],
 "prev_close":pcv[ri,ci],"prev_turnover":ptvv[ri,ci],
 "lu":LU[ri,ci],"ld":LD[ri,ci],"tick":TK[ri,ci],"zt_dist":ztd[ri,ci]})
out["abs_gap"]=out["adj_gap"].abs()
out=out.sort_values(["date","stock"]).reset_index(drop=True)
out["year"]=pd.to_datetime(out["date"]).dt.year; out["month"]=pd.to_datetime(out["date"]).dt.month; out["weekday"]=pd.to_datetime(out["date"]).dt.weekday
c30=np.zeros(len(out)); hy=np.zeros(len(out),bool)
dv=out["date"].values; sv=out["stock"].values
calD=np.sort(np.unique(dv)); pos={d:i for i,d in enumerate(calD)}
order=np.argsort(sv,kind="stable")
for st,idx0 in pd.Series(order).groupby(sv[order]):
    idx=idx0.values; ds=np.array([pos[x] for x in dv[idx]],dtype=np.int64)
    for k in range(1,len(idx)):
        i=idx[k]; w=ds[:k]
        c30[i]=int(((ds[k]-w)<=30).sum()); hy[i]=bool((ds[k]-w[-1])==1)
out["stock_signals_30d"]=c30; out["had_signal_yesterday"]=hy.astype(int)
out["signals_today"]=out.groupby("date")["stock"].transform("size")
mcl=pd.Series(mc,cal)
MT=pd.DataFrame(index=cal)
MT["mkt_vol_5d"]=mcl.pct_change().rolling(5).std().shift(1).values
MT["mkt_drawdown"]=(mcl/mcl.cummax()-1).shift(1).values
MT["prev3_market_ret"]=mcl.pct_change().rolling(3).sum().shift(1).values
sgn=np.sign(mcl.pct_change().values)
cd=np.zeros(len(cal)); cur=0
for i in range(len(cal)):
    if sgn[i]<0: cur+=1
    elif sgn[i]>0: cur=0
    cd[i]=cur
MT["consec_down_days"]=pd.Series(cd,cal).shift(1).values
for c in MT.columns: out[c]=MT[c].reindex(out["date"]).values
z=pickle.load(open(r"D:\gapfade_data\zt_factors.pkl","rb"))
ZF=["lock_rate_up_250","touch_rate_up_250","lock_rate_dn_250","touch_rate_dn_250",
    "lock_rate_up_500","touch_rate_up_500","lock_rate_dn_500","touch_rate_dn_500",
    "zt_close_20","zt_close_60","gapup_60","gapdn_60","vol_ratio","ret_20","dist_hi60","price"]
ov=out["stock"].values; odv=out["date"].values
for c in ZF:
    W=pd.DataFrame(z[c]); W.index=pd.to_datetime(W.index)
    wi={d:i for i,d in enumerate(W.index.values)}; wc={s:j for j,s in enumerate(W.columns.astype(str))}
    A2=W.values
    ridx=np.fromiter((wi.get(x,-1) for x in odv),dtype=np.int64,count=len(odv))
    cidx=np.fromiter((wc.get(x,-1) for x in ov),dtype=np.int64,count=len(ov))
    ok=(ridx>=0)&(cidx>=0); vals=np.full(len(out),np.nan)
    vals[ok]=A2[ridx[ok],cidx[ok]]; out[c]=vals
out.to_pickle("universe15_nola_ind.pkl")
print("SAVED universe15_nola_ind.pkl",len(out),round(time.time()-t0,1),"s", out["direction"].value_counts().to_dict())
