"""v21_xgc_watchlist.py — 隔日沖鎖漲停腿的每日「_paper/記錄」名單。
回答三個問題：(2)哪些漲停可能是隔日沖、(1)買不買得到、(3)沒鎖住怎麼辦。

- 預測器(哪些會隔日沖)：只在「鎖漲停(收盤釘死)」族內, in-sample(<=2019) 以「隔天開盤跳空 gap_open」
  擬合因子權重 -> 對近期(>=start) 鎖漲停股打分、排 top-K。所有因子皆 <=T 收盤可知(無前視)。
- 買不買得到：對近期名單用 fugle_1m 查「收盤前釘死價有無賣量打成交 + 近10分容量(元)」。
- 沒鎖住怎麼辦：T+1 實際 gap_open(若資料已到) -> 標「隔日沖成功/開平/開低」; 這正是策略的虧損尾巴,
  已由每筆平均/勝率/MDD 計入; 風控靠 K=5 分散 + 容量上限 + 組合 MDD 上限。
"""
import sys, io, os, argparse
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)
import warnings; warnings.filterwarnings("ignore")
import numpy as np, pandas as pd

PANEL = r"D:\gapfade_data\g2_panel.pkl"
ONE = r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m"
_ONE = {x[:-8]: os.path.join(ONE, x) for x in os.listdir(ONE) if x.endswith(".parquet")}
K = 5; W = 1.0 / K
F = ["upclose_ratio_20","redbody_ratio_20","ret_5","ret_20","dist_ma20","dist_hi60","amp_20",
     "tor_sh_t","vol_ratio","days_since_zt","close_pos","upper_wick","gap_t","冲高_t","mkt_ret_5",
     "net_trust_volshare_t1","net_dealer_volshare_t1","net_foreign_volshare_t1","margin_buy_volshare_t1"]
LAB = {"gap_t":"當天已跳空幅度","冲高_t":"當天沖高","vol_ratio":"爆量(量比)","tor_sh_t":"换手率",
       "upclose_ratio_20":"近期紅K比例","redbody_ratio_20":"近期紅K比例(體)","close_pos":"收盤位置(高=強)",
       "upper_wick":"上影線","dist_ma20":"距月線","dist_hi60":"距60日高","ret_5":"5日漲幅","ret_20":"20日漲幅",
       "ret_60":"60日漲幅","amp_20":"20日振幅","days_since_zt":"距上次漲停天數","mkt_ret_5":"大盤5日",
       "net_trust_volshare_t1":"投信連續淨買占比","net_dealer_volshare_t1":"自營商連續淨買占比",
       "net_foreign_volshare_t1":"外資連續淨買占比","margin_buy_volshare_t1":"融資買超占比"}

def xr(s, by): return s.groupby(by).rank(pct=True)
def fit(dtr):
    dd = dtr.dropna(subset=F + ["gap_open"])
    X = np.c_[np.ones(len(dd)), pd.DataFrame({f: xr(dd[f], dd["date"]) for f in F}).values]
    y = dd.gap_open.clip(dd.gap_open.quantile(.01), dd.gap_open.quantile(.99)).values
    return pd.Series(np.linalg.lstsq(X, y, rcond=None)[0][1:], index=F)
def score(d, b):
    X = pd.DataFrame({f: xr(d[f], d["date"]) for f in F}); return (X * b.values).sum(axis=1)

def tail_fill(stock, dt, lu):
    p = _ONE.get(str(stock))
    if not p: return (None, None)
    try: m = pd.read_parquet(p, columns=["time", "close", "volume"])
    except Exception: return (None, None)
    t = pd.to_datetime(m["time"]); mins = (t.dt.hour*60+t.dt.minute).values
    g = m[(t.dt.normalize() == dt) & (mins >= 795) & (mins <= 805)]
    if len(g) == 0: return (None, None)
    pinned = (g["close"].values >= lu - 1.005)
    sell = float((g["close"].values[pinned]*g["volume"].values[pinned]).sum())*1000  # 元
    last = bool(g["close"].values[-1] >= lu - 0.005)
    return (last and sell > 0, sell)

ap = argparse.ArgumentParser()
ap.add_argument("--start", default="2026-10-15"); ap.add_argument("--end", default="2026-11-02")
ap.add_argument("--k", type=int, default=5); ap.add_argument("--outdir", default=None)
ap.add_argument("--show", type=int, default=8, help="終端顯示最近幾天")
ap.add_argument("--fillrate", action="store_true", help="讀取已累计的 xgc_watchlist_*.csv，統計實測成交率")
a = ap.parse_args(); OUT = a.outdir or os.getcwd(); os.makedirs(OUT, exist_ok=True)
if a.fillrate:
    import glob
    fs=glob.glob(rf"{OUT}\xgc_watchlist_*.csv")
    if not fs: print("尚無已累计的 watchlist CSV，請先每日用 --start/--end 記錄"); raise SystemExit
    acc=pd.concat([pd.read_csv(f,encoding="utf-8-sig") for f in fs],ignore_index=True).drop_duplicates(["日期","股票"])
    has=acc.get("實際成交張數")
    if has is not None and (has.astype(str).str.strip()!="").any() and has.notna().any():
        fl=pd.to_numeric(has,errors="coerce"); rate=float((fl>0).mean())*100
        print(f"以你記錄的實際成交張數統計：排進率={rate:.1f}%  (n={len(acc)})")
    else:
        ok=acc["_1m可成交"].astype(str)=="可"; print(f"尚無『實際成交張數』欄，改用 1m 釘死可成交代理：可成交率={ok.mean()*100:.1f}%  (n={len(acc)})")
    print("→ 把此成交率對應 RESEARCH_conservative.md 第5步表格(10/20/30%)即為你帳戶的誠實合併 headline。"); raise SystemExit


df = pd.read_pickle(PANEL)
df["cohort"] = np.where(df.zt_locked > 0.5, "locked", np.where(df.zt_touch > 0.5, "fell_back", "big_up"))
LK = df[(df.year >= 2013) & (df.cohort == "locked")].copy()
b = fit(LK[LK.year <= 2019])

print("=" * 78)
print("【Q2】什麼樣的漲停「可能是隔日沖」— 模型的預測因子（在鎖漲停族內, 對『隔天開盤跳空』的貢獻）")
print("  正=該條件越強, 隔天開高(隔日沖)機率越高; 權重=該因子由最弱到最強對隔夜跳空的貢獻")
o = b.reindex(F).sort_values(key=np.abs, ascending=False).head(10)
for f_, v in o.items():
    print(f"  {LAB.get(f_,f_):<16} {v*100:+.2f}pp")

mon = LK[(pd.to_datetime(LK["date"]) >= pd.Timestamp(a.start)) & (pd.to_datetime(LK["date"]) <= pd.Timestamp(a.end))].copy()
mon["s"] = score(mon, b)
picks = mon.sort_values(["date", "s"]).groupby("date").tail(a.k).copy()
picks["rank"] = picks.groupby("date")["s"].rank(ascending=False, method="first").astype(int)

rows = []
for _, r in picks.iterrows():
    fillable, cap = tail_fill(r["stock"], r["date"], float(r["lu"]))
    gap = float(r["gap_open"])
    res = "隔日沖成功(開高)" if gap > 0.005 else ("開低/沒隔到" if gap < -0.005 else "開平")
    rows.append(dict(日期=pd.Timestamp(r["date"]).strftime("%Y-%m-%d"), 股票=str(r["stock"]),
        排名=int(r["rank"]), 隔日沖分數=round(float(r["s"]), 4), 買入價_漲停=round(float(r["lu"]), 2),
        收盤鎖住確認="Y", 換手爆量分位=round(xr(mon["vol_ratio"], mon["date"]).loc[r.name], 2),
        投信淨買pct=round(float(r.net_trust_volshare_t1)*100, 2) if pd.notna(r.net_trust_volshare_t1) else "",
        外資淨買pct=round(float(r.net_foreign_volshare_t1)*100, 2) if pd.notna(r.net_foreign_volshare_t1) else "",
        自營淨買pct=round(float(r.net_dealer_volshare_t1)*100, 2) if pd.notna(r.net_dealer_volshare_t1) else "",
        _1m可成交=("可" if fillable else ("否" if fillable is False else "無1m")), 近10分釘死容量元=int(cap) if cap else "",
        實際成交張數="",
        T1實際跳空pct=round(gap*100, 2), 結果=res))
w = pd.DataFrame(rows).sort_values(["日期", "排名"])
op = rf"{OUT}\xgc_watchlist_{a.start}_{a.end}.csv"; w.drop(columns=[]).to_csv(op, index=False, encoding="utf-8-sig")
print("\n名單已寫入:", op, f"({len(w)} 筆, {w.日期.nunique()} 日)")
print("\n【Q1/Q3】近期每日隔日沖名單 + 可成交 + 實際結果（買入價=收盤漲停價; 賣出=隔天開盤）")
show = sorted(w.日期.unique())[-a.show:]
cols = ["日期","排名","股票","買入價_漲停","_1m可成交","近10分釘死容量元","投信淨買pct","外資淨買pct","T1實際跳空pct","結果"]
print(w[w.日期.isin(show)][cols].to_string(index=False))
