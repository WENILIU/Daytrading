# -*- coding: utf-8 -*-
"""Step 19: does using the official daily open on days without 0050 1m distort the headline?

The 0050 open used by the backtest IS the real exchange open (verified in step 17:
0050 1m first-bar open == official daily open, 38/38). The only optimistic assumption
is *availability at 09:01*. This script measures the cost of skipping the days where
0050 really opened late (first candle >= 09:02), using the per-day net from the
headline daily CSV (the book is per-day independent, so days can be added/removed).

Usage: python v21_blk_impact.py [daily_csv]
"""
import sys

import numpy as np
import pandas as pd

CAP = 4_500_000.0
P1M = r"D:\Codex\2026-11-14\new-chat-2\outputs\capital_stock_data\data\fugle_1m\0050.parquet"
CSV = (sys.argv[1] if len(sys.argv) > 1 else
       r"D:\Codex\2026-12-19\new-chat\outputs\bench_0050"
       r"\v21_daily_2023-05-23_2026-12-31_size2.6_cons.csv")


def blocked_days(path=P1M):
    m = pd.read_parquet(path)
    m["t"] = pd.to_datetime(m["time"])
    first = m.assign(d=m["t"].dt.strftime("%Y-%m-%d")).groupby("d")["t"].min()
    meas = sorted(first.index)
    blk = sorted(d for d, t in first.items() if t.strftime("%H:%M") >= "09:02")
    return meas, blk


def stats(sub, label):
    yr = {y: g["net"].sum() / CAP * 100 for y, g in sub.groupby("y")}
    s = sub.sort_values("date")
    book = CAP + s["net"].cumsum()
    peak = np.maximum.accumulate(book.values)
    mdd = ((book.values - peak) / peak).min() * 100 if len(book) else 0.0
    print("%-26s days=%4d trades=%5d | yearly %s | mean %+.1f%% | MDD %+.2f%%" % (
        label, len(s), int(s["n"].sum()),
        " ".join("%d:%+.1f" % (k, yr[k]) for k in sorted(yr)),
        np.mean([yr[k] for k in sorted(yr)]), mdd))
    return yr


def main():
    meas, blk = blocked_days()
    print("measurable days with 0050 1m: %d (%s -> %s)" % (len(meas), meas[0], meas[-1]))
    print("blocked (first candle >= 09:02): %d (%.1f%%)" % (len(blk), 100 * len(blk) / len(meas)))

    d = pd.read_csv(CSV, dtype={"日期": str}).rename(columns={"日期": "date", "淨額元": "net", "成交筆": "n"})
    d["net"] = d["net"].astype(float)
    d["n"] = d["n"].astype(int)
    d["y"] = pd.to_datetime(d["date"]).dt.year
    t = d[d["n"] > 0].copy()
    print("traded days: %d trades: %d\n" % (len(t), int(t["n"].sum())))

    bset = set(blk)
    stats(t, "FULL (as backtest)")
    stats(t[~t["date"].isin(bset)], "SKIP blocked days")
    stats(t[t["date"].isin(bset)], "blocked days only")

    w = t[t["date"].isin(set(meas))]
    wb, wa = w[w["date"].isin(bset)], w[~w["date"].isin(bset)]
    print("\nmeasurable window: blocked %d days avg %+.3f%%/day | available %d days avg %+.3f%%/day | ratio %.2f" % (
        len(wb), wb["net"].mean() / CAP * 100, len(wa), wa["net"].mean() / CAP * 100,
        (wb["net"].mean() / CAP * 100) / (wa["net"].mean() / CAP * 100)))


if __name__ == "__main__":
    main()
