# -*- coding: utf-8 -*-
"""Is 0050's real open reproducible from its constituents (mcap-weighted)?"""
import numpy as np, pandas as pd
from finlab import data

o = data.get("price:開盤價"); c = data.get("price:收盤價"); mv = data.get("etl:market_value")
# per-stock open gap vs prev close
og = o / c.shift(1) - 1.0
# 0050 real open gap (ground truth)
etf = (o["0050"] / c["0050"].shift(1) - 1.0)

# constituents = top50 by market value each day (proxy for FTSE TW / 0050)
mv_a = mv.reindex(og.index, axis=0)
dates = [d for d in og.index if not pd.isna(etf.loc[d]) and mv_a.loc[d].notna().sum() > 100]
rows = []
for d in dates:
    g = og.loc[d]; m = mv_a.loc[d]
    ok = g.notna() & m.notna() & (m > 0)
    if ok.sum() < 40: continue
    top = m[ok].nlargest(50)
    w = top / top.sum()
    est = float((g[top.index] * w).sum())          # mcap-weighted constituent gap
    eq = float(g[top.index].mean())                 # equal-weight top50
    rows.append((d, float(etf.loc[d]), est, eq))
df = pd.DataFrame(rows, columns=["date", "real0050", "est_mcap", "est_eqw"]).set_index("date")
df = df.dropna()
print("days:", len(df), df.index.min().date(), "->", df.index.max().date())
for col, name in [("est_mcap", "市值top50加權"), ("est_eqw", "等權top50")]:
    e = df[col] - df["real0050"]
    print("\n=== %s vs 0050實際 ===" % name)
    print("corr %.4f | MAE %.4f%% | std %.4f%% | bias %+.4f%%" % (
        df[col].corr(df["real0050"]), e.abs().mean()*100, e.std()*100, e.mean()*100))
    print("0050實際 gap std %.4f%% | 推算 gap std %.4f%%" % (df["real0050"].std()*100, df[col].std()*100))
    print("|est|>=1%% 的日子中, 0050實際也>=1%% 的比例: %.1f%%" % (
        (df.loc[df[col].abs()>=0.01, "real0050"].abs()>=0.01).mean()*100))
# how often does using est instead of real flip the market-regime sign
flip = np.sign(df["est_mcap"]) != np.sign(df["real0050"])
print("\n市值加權 vs 實際 符號相反的天數: %d/%d (%.1f%%)" % (flip.sum(), len(df), 100*flip.mean()))
df.to_csv(r"D:\Codex\2026-12-19\new-chat\outputs\bench_0050\constituent_vs_real.csv", encoding="utf-8-sig")
print("WROTE constituent_vs_real.csv")

