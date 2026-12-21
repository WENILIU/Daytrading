# -*- coding: utf-8 -*-
"""Overall headline with delayed-mode applied to 0050-late-open days (same book as headline)."""
import pandas as pd, numpy as np
CAP = 4_500_000.0
DAILY = r"D:\Codex\2026-12-19\new-chat\outputs\bench_0050\v21_daily_2023-05-23_2026-12-31_size2.6_cons.csv"
TR = r"D:\Codex\2026-12-19\new-chat\outputs\bench_0050\v21_trades_2023-05-23_2026-12-31_size2.6_cons.csv"
DRIFT = r"D:\Codex\2026-12-19\new-chat\outputs\bench_0050\blocked_delay_cost.csv"

m = pd.read_parquet(r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m\0050.parquet")
m["t"] = pd.to_datetime(m["time"]); m["d"] = m["t"].dt.strftime("%Y-%m-%d")
f = m.groupby("d")["t"].min()
blk = set(d for d, t in f.items() if t.strftime("%H:%M") >= "09:02")

d = pd.read_csv(DAILY, dtype={"日期": str}); d["net"] = d["淨額元"].astype(float); d["n"] = d["成交筆"].astype(int)
d["y"] = pd.to_datetime(d["日期"]).dt.year
t = pd.read_csv(TR, dtype={"日期": str}); t["notional"] = t["名義額"].astype(float)
dr = pd.read_csv(DRIFT, dtype={"date": str})


def yearly_book(sub):
    yr = {y: g["net"].sum() / CAP * 100 for y, g in sub.groupby("y")}
    s = sub.sort_values("日期"); book = CAP + s["net"].cumsum(); peak = np.maximum.accumulate(book.values)
    mdd = ((book.values - peak) / peak).min() * 100
    return yr, np.mean([yr[k] for k in sorted(yr)]), mdd


traded = d[d["n"] > 0].copy()
yr0, mean0, mdd0 = yearly_book(traded)
print("BASELINE (headline, 0050 always at 09:01): mean %+.1f%% MDD %+.2f%% | yearly %s" % (
    mean0, mdd0, " ".join("%d:%+.1f" % (k, yr0[k]) for k in sorted(yr0))))

avg_by_day = dr.groupby("date")["delay_drift_pct"].mean()
notional_by_day = t[t["日期"].isin(blk)].groupby("日期")["notional"].sum()
add = {day: avg_by_day[day] / 100.0 * notional_by_day.get(day, 0.0) for day in avg_by_day.index}

tr2 = traded.copy()
tr2["net"] = tr2["net"] + tr2["日期"].map(add).fillna(0.0)
yr1, mean1, mdd1 = yearly_book(tr2)
print("DELAYED-MODE (trade late days @09:02 real): mean %+.1f%% MDD %+.2f%% | yearly %s" % (
    mean1, mdd1, " ".join("%d:%+.1f" % (k, yr1[k]) for k in sorted(yr1))))
print("\nIMPROVEMENT: %+.1f%% -> %+.1f%% = %+.1fpp | MDD %+.2f%% -> %+.2f%%" % (mean0, mean1, mean1 - mean0, mdd0, mdd1))
added = tr2["net"].sum() - traded["net"].sum()
print("added yuan: %.0f (= %.1f%% of CAP over 4 yrs)" % (added, added / CAP * 100))

skip = traded[~traded["日期"].isin(blk)]
yrs, means, mdds = yearly_book(skip)
print("(reference) SKIP late days: mean %+.1f%% MDD %+.2f%%" % (means, mdds))
