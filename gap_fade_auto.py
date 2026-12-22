"""
Gap Fade v3 AUTO - Plan B (CAGR~108%, MDD~-1.7%) | Capital Securities / SKCOM
=========================================================================
Broker: Capital Securities (群益金鼎) via SKCOM COM API
Capital: 4.5M TWD
Mode: 9:00 scan -> 9:15 auto-entry -> real-time SL/TP -> 13:25 force close

Prerequisites:
  1. Install SKCOM: run regsvr32 on SKCOM.dll (done)
  2. pip install comtypes
  3. Fill in your credentials below

Version: 2026-10-18
"""

import strategy_core as SC
import time
import json
import logging
import ctypes
import requests
from datetime import datetime
from pathlib import Path
from dataclasses import dataclass
from typing import Optional
from enum import Enum
from concurrent.futures import ThreadPoolExecutor, as_completed

import pandas as pd
import numpy as np
import comtypes.client

# Load SKCOM
SKCOM_PATH = r"D:\CapitalAPI\CapitalAPI_2.13.59_PythonExample\元件\x64\SKCOM.dll"
comtypes.client.GetModule(SKCOM_PATH)
import comtypes.gen.SKCOMLib as sk
# Everything this script reads/writes lives next to the script itself, so moving the
# folder does not silently break live or paper mode.
_HERE = Path(__file__).resolve().parent


# ============================================================
# CONFIG
# ============================================================


DISPOSAL_PANEL = r"D:\gapfade_data\disposal_panel_full.pkl"


# --- Day-trade restriction sources -----------------------------------------
#
# Primary: finlab (VIP). Checked against the exchange announcement pages on
# 2026-10-26:
#   * disposal_information covers BOTH markets - 624 of its 2,255 disposal
#     codes are 上櫃. The dataset this file used before,
#     etl:disposal_stock_filter, is 上市 only, and 上櫃 is where ~43 pct of the
#     model's signals come from.
#   * It is a strict superset of the live exchange pages: 0 codes missing, 5
#     extra (2221/3055/3230/3597/4979 - all 處置 10/19~10/27 that the
#     announcement query window missed).
#   * day_trade_short_suspension likewise covers more than TWSE openapi
#     TWTBAU1.
# Warm fetch measured 0.69s + 0.01s, safe at 08:58. finlab republishes
# disposal_information at 08:10 Mon-Sat, i.e. before the open.
#
# Fallbacks, used only if finlab does not answer: the exchange announcement
# pages directly, then the historical panel. Every degraded path logs loudly -
# the old code dropped silently onto a 上市-only list, which is the worst kind
# of failure because it looks like it worked.
FINLAB_TOKEN = "Vww04G2yj5qcHkqX6yNCKIOw/GE2oJ9dIlFftXoeN3NqjQTv0YAqWujox5k/ilKd#vip_m"
FINLAB_DISPOSAL_KEY = "disposal_information"
FINLAB_NO_DAYTRADE_KEY = "day_trade_short_suspension"
# 處置 is announced the evening before it takes effect, so a healthy feed is at
# most 1 day behind. 5 is a generous tripwire, not a normal condition.
FINLAB_STALE_WARN_DAYS = 5

DISPOSAL_PANEL = r"D:\gapfade_data\disposal_panel_full.pkl"
# 全額交割股: a standing settlement status, not a temporary punishment like 處置, so it
# lives in its own panel. True = the stock IS full-cash-delivery that day.
FCD_PANEL = r"D:\gapfade_data\fcd_panel_full.pkl"
# {date: [codes]} precomputed from the exchange's per-stock day-trade volume: the names
# that recorded zero 當沖 volume in the previous DAYTRADE_DEAD_SESSIONS sessions. Used
# only as a fallback when the broker's nDayTrade read is PARTIAL - measured 2026-10-28
# it is a strict subset of what the broker blocks (128 of 221, zero false positives),
# so applying it can only ever drop names the broker would have refused anyway.
DAYTRADE_DEAD_LIST = r"D:\gapfade_data\daytrade_dead_list.pkl"
DAYTRADE_DEAD_STALE_WARN_DAYS = 5

TWSE_PUNISH_URL = "https://www.twse.com.tw/announcement/punish"
TPEX_DISPOSAL_URL = "https://www.tpex.org.tw/www/zh-tw/bulletin/disposal"
TWSE_NO_DAYTRADE_URL = "https://openapi.twse.com.tw/v1/exchangeReport/TWTBAU1"
RESTRICT_LOOKBACK_DAYS = 45   # disposal windows run 5-7 trading days

_common_stock = lambda c: len(c) == 4 and c[0].isdigit()


def _log():
    import logging
    return logging.getLogger("GapFade")


def _roc_date(text):
    """'115/10/20' -> date(2026, 10, 20). None if unparseable."""
    from datetime import date as _date
    parts = (text or "").strip().split("/")
    if len(parts) != 3:
        return None
    try:
        y, m, d = (int(p.strip()) for p in parts)
    except ValueError:
        return None
    if y < 200:                    # ROC year
        y += 1911
    try:
        return _date(y, m, d)
    except ValueError:
        return None


def _roc_compact(text):
    """'1151103' -> date(2026, 11, 3). None if unparseable."""
    from datetime import date as _date
    s = str(text or "").strip()
    if len(s) != 7 or not s.isdigit():
        return None
    try:
        return _date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7]))
    except ValueError:
        return None


def _session_date(text) -> str:
    """Normalise a feed session date to ISO 'YYYY-MM-DD'; '' when unparseable.

    Fugle writes date='2026-10-28', TWSE MIS writes d='20261028' (both read from the
    live APIs on 2026-10-28). scan mode decides "is the feed on today's session at
    all" by comparing that field against today's ISO string, and it compared the RAW
    strings - so on the TWSE fallback path the two formats can never be equal and a
    genuinely live feed reported "FEED IS NOT ON <today>".
    """
    digits = "".join(ch for ch in str(text or "") if ch.isdigit())
    if len(digits) == 8:
        return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"
    return ""


def _window_covers_today(text, today) -> bool:
    """True if a published disposal window contains today.

    Both exchanges publish the resolved calendar window directly: TWSE writes
    '115/10/20～115/10/27' (full-width tilde), TPEx writes '115/10/23~115/11/03'
    (half-width). The 營業日 arithmetic is already resolved by the exchange, so a
    plain containment test reproduces exactly what was announced.
    """
    s = (text or "").replace("～", "~").replace("至", "~")
    parts = [p for p in s.split("~") if p.strip()]
    if len(parts) < 2:
        return False
    d0, d1 = _roc_date(parts[0]), _roc_date(parts[-1])
    if d0 is None or d1 is None:
        return False
    return d0 <= today <= d1


def _col(fields, *needles):
    for idx, f in enumerate(fields or []):
        s = str(f)
        if all(n in s for n in needles):
            return idx
    return None


_finlab_logged_in = False


def _ensure_finlab_login() -> bool:
    global _finlab_logged_in
    if _finlab_logged_in:
        return True
    log = _log()
    try:
        import warnings
        import finlab
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            finlab.login(FINLAB_TOKEN)
        _finlab_logged_in = True
        return True
    except Exception as exc:
        log.warning(f"  finlab login failed: {type(exc).__name__}: {exc}")
        return False


def _from_finlab(today) -> set:
    """處置 + 暫停先賣後買當沖, both markets. Empty set means no answer."""
    log = _log()
    restricted = set()
    try:
        import time as _t
        import pandas as _pd
        from finlab import data as fdata
        if not _ensure_finlab_login():
            return set()
        t0 = _t.time()
        now = _pd.Timestamp(today)

        di = fdata.get(FINLAB_DISPOSAL_KEY)
        di["symbol"] = di["symbol"].astype(str).str.zfill(4)
        live = di.loc[(
            _pd.to_datetime(di["處置開始時間"]) <= now) & (
            _pd.to_datetime(di["處置結束時間"]) >= now), "symbol"]
        disposal = {c for c in live if _common_stock(c)}
        restricted |= disposal

        # Freshness. 處置 is published the evening before it starts, so anything
        # more than a few days behind means today's announcements are absent.
        pub = _pd.to_datetime(di["date"]).max()
        lag = (now - pub).days
        if lag > FINLAB_STALE_WARN_DAYS:
            log.warning(
                f"  FINLAB DISPOSAL STALE: newest 處置 announcement is "
                f"{pub.date()}, {lag} days behind {today}. Stocks disposed "
                f"after that date will NOT be excluded and the broker will "
                f"reject them at 09:00.")

        dt = fdata.get(FINLAB_NO_DAYTRADE_KEY)
        dt["symbol"] = dt["symbol"].astype(str).str.zfill(4)
        live2 = dt.loc[(
            _pd.to_datetime(dt["停止先賣後買開始日"]) <= now) & (
            _pd.to_datetime(dt["停止先賣後買結束日"]) >= now), "symbol"]
        no_dt = {c for c in live2 if _common_stock(c)}
        restricted |= no_dt

        log.info(f"  Restricted from finlab in {_t.time()-t0:.2f}s: "
                 f"{len(disposal)} 處置 (both markets), "
                 f"{len(no_dt)} 暫停先賣後買當沖")
        return restricted
    except Exception as exc:
        log.warning(f"  finlab restriction source failed: "
                    f"{type(exc).__name__}: {exc}")
        return set()


def _from_exchanges(today) -> set:
    """Live announcement pages. Union of both markets + 暫停先賣後買當沖."""
    log = _log()
    from datetime import timedelta as _td
    import requests
    restricted = set()
    since = today - _td(days=RESTRICT_LOOKBACK_DAYS)

    def fetch(url, params=None):
        try:
            r = requests.get(url, params=params, timeout=15,
                             headers={"User-Agent": "Mozilla/5.0"})
        except Exception as exc:
            log.warning(f"  restriction source unreachable {url}: "
                        f"{type(exc).__name__}: {exc}")
            return None
        if r.status_code != 200:
            log.warning(f"  restriction source HTTP {r.status_code}: {url}")
            return None
        try:
            return r.json()
        except Exception as exc:
            log.warning(f"  restriction source not JSON: {url} ({exc})")
            return None

    js = fetch(TWSE_PUNISH_URL, {"response": "json",
                                 "startDate": since.strftime("%Y%m%d"),
                                 "endDate": today.strftime("%Y%m%d")})
    if isinstance(js, dict) and js.get("data"):
        f = js.get("fields") or []
        ic, isp = _col(f, "證券代號"), _col(f, "處置", "時間")
        if ic is None or isp is None:
            log.warning(f"  TWSE punish: unexpected fields {f[:10]}")
        else:
            restricted |= {str(r[ic]).strip() for r in js["data"]
                           if len(r) > max(ic, isp)
                           and _window_covers_today(r[isp], today)}

    js = fetch(TPEX_DISPOSAL_URL, {
        "type": "all",
        "startDate": f"{since.year - 1911}/{since.month:02d}/{since.day:02d}",
        "endDate": f"{today.year - 1911}/{today.month:02d}/{today.day:02d}"})
    if isinstance(js, dict) and js.get("tables"):
        for tb in js["tables"]:
            f = tb.get("fields") or []
            ic, isp = _col(f, "證券代號"), _col(f, "處置", "時間")
            if ic is None or isp is None:
                continue
            restricted |= {str(r[ic]).strip() for r in tb.get("data") or []
                           if len(r) > max(ic, isp)
                           and _window_covers_today(r[isp], today)}

    js = fetch(TWSE_NO_DAYTRADE_URL)
    if isinstance(js, list):
        for row in js:
            if not isinstance(row, dict):
                continue
            code = str(row.get("Code", "")).strip()
            d0 = _roc_compact(row.get("StartDate"))
            d1 = _roc_compact(row.get("EndDate"))
            if code and d0 and d1 and d0 <= today <= d1:
                restricted.add(code)

    restricted = {c for c in restricted if _common_stock(c)}
    if restricted:
        log.warning("  Restricted list came from the exchange announcement "
                    "pages, NOT finlab. Measured 2026-10-26 this path misses "
                    "5 of the 14 active 處置 stocks.")
    return restricted


def _from_panel(today) -> set:
    """Historical panel. Last resort, and loud about how stale it is."""
    log = _log()
    try:
        import pandas as _pd
        dp = _pd.read_pickle(DISPOSAL_PANEL)
        dp["date"] = _pd.to_datetime(dp["date"])
        dp["stock"] = dp["stock"].astype(str).str.zfill(4)
        last = dp["date"].max()
        lag = (_pd.Timestamp(today) - last).days
        if lag > 0:
            log.warning(
                f"  DISPOSAL PANEL STALE: newest row {last.date()} is {lag} "
                f"days behind {today}. It cannot describe today's 處置 list.")
        hit = dp.loc[dp["date"] == _pd.Timestamp(today), "stock"]
        return {c for c in hit if _common_stock(c)}
    except FileNotFoundError:
        log.warning(f"  DISPOSAL PANEL MISSING: {DISPOSAL_PANEL}")
    except Exception as exc:
        log.warning(f"  DISPOSAL PANEL UNREADABLE: {type(exc).__name__}: {exc}")
    return set()


def _fcd_from_panel(today) -> set:
    """全額交割股 for today from the cached exchange panel.

    Full-cash-delivery names cannot be day traded. Measured 2026-10-28: all 29 of
    today's sit inside the broker's nDayTrade=0 bucket, so the 09:00 gate already
    covers them. This is the second line for the case where that read comes back
    PARTIAL - without it those 29 would reach the exchange and be rejected there.

    The status changes rarely, so falling back to the newest row is a usable answer;
    the as-of date is logged anyway, because a months-old panel stops covering names
    that were added since.
    """
    log = _log()
    try:
        import pandas as _pd
        p = _pd.read_pickle(FCD_PANEL)
        today = _pd.Timestamp(today)
        asof = p.index[p.index <= today].max()
        if asof is None:
            log.warning(f"  FCD PANEL has no row on or before {today.date()}")
            return set()
        lag = (today - asof).days
        row = p.loc[asof]
        hit = {c for c in row.index if bool(row[c]) and _common_stock(c)}
        note = "" if lag == 0 else f" (as-of {asof.date()}, {lag}d behind today)"
        log.info(f"  全額交割股 from panel: {len(hit)} codes{note}")
        return hit
    except FileNotFoundError:
        log.warning(f"  FCD PANEL MISSING: {FCD_PANEL} - the broker's nDayTrade gate "
                    f"is the only thing covering 全額交割股 today.")
    except Exception as exc:
        log.warning(f"  FCD PANEL UNREADABLE: {type(exc).__name__}: {exc}")
    return set()


def _daytrade_dead_recent(today) -> set:
    """Names the exchange recorded zero day-trade volume for, before today.

    This is the fallback for the case where the broker's nDayTrade read comes back
    PARTIAL: without it the session would apply no day-trade filter at all. It is
    deliberately narrower than the broker's answer - it measures activity, not
    permission - so it only ever removes names that were also refused. Measured
    2026-10-28: 128 codes flagged, all 128 inside the broker's 221, zero false
    positives; honouring it costs 14.5 pct of 13-year backtest PnL.

    A stale list is worse than no list in one direction and better in the other, so
    it is logged loudly either way: an old list can miss names that stopped being
    traded last week, and it cannot know about names that started trading again.
    """
    log = _log()
    try:
        import pickle as _pk
        import pandas as _pd
        with open(DAYTRADE_DEAD_LIST, "rb") as fh:
            blob = _pk.load(fh)
        days = blob.get("days") or {}
        asof = blob.get("asof")
        today = _pd.Timestamp(today)
        if not days or not asof:
            log.warning("  DAY-TRADE DEAD LIST is empty - no fallback filter available")
            return set()
        lag = (today - _pd.Timestamp(asof)).days
        if lag > DAYTRADE_DEAD_STALE_WARN_DAYS:
            log.warning(
                f"  DAY-TRADE DEAD LIST STALE: built from exchange data as of {asof}, "
                f"{lag} days behind {today.date()}. Names that stopped being day traded "
                f"after that date will NOT be filtered. Refresh with _dtvol_ship.py.")
        key = max(k for k in days if _pd.Timestamp(k) <= today)
        hit = {str(c) for c in days[key] if _common_stock(str(c))}
        note = "" if key == str(today.date()) else f" (as-of {key})"
        log.info(f"  Zero day-trade volume in the last {blob.get('sessions')} sessions: "
                  f"{len(hit)} codes{note}")
        return hit
    except FileNotFoundError:
        log.warning(f"  DAY-TRADE DEAD LIST MISSING: {DAYTRADE_DEAD_LIST} - a PARTIAL "
                    f"nDayTrade read this session means no day-trade filter at all.")
    except Exception as exc:
        log.warning(f"  DAY-TRADE DEAD LIST UNREADABLE: {type(exc).__name__}: {exc}")
    return set()


def get_restricted_stocks() -> set:
    """Codes that cannot be day-traded today (處置 + 暫停先賣後買當沖 + 全額交割).

    Sources in priority order; the first that answers wins:
      1. finlab disposal_information + day_trade_short_suspension - both
         markets, refreshed 08:10, superset of everything else.
      2. Exchange announcement pages (TWSE + TPEx + TWTBAU1) - reachable
         without a key, but measured to miss ~1/3 of active 處置 stocks.
      3. disposal_panel_full.pkl - historical only, useless for today unless
         refreshed.

    A missed restricted stock is an order the broker rejects at 09:00; an
    over-excluded stock costs one signal. The first is far more expensive, so
    every fallback path logs loudly instead of returning a quietly shorter list.
    """
    from datetime import date as _date
    log = _log()
    today = _date.today()

    restricted = _from_finlab(today)
    if not restricted:
        restricted = _from_exchanges(today)
    if not restricted:
        restricted = _from_panel(today)
    source_ok = bool(restricted)

    # 全額交割 is a different rule from the three sources above (a standing settlement
    # status, not a punishment), so it unions in regardless of which source answered.
    fcd = _fcd_from_panel(today)
    before = len(restricted)
    restricted |= fcd

    # Always exclude known non-day-trade stocks
    restricted.update(["2330", "2317"])

    if source_ok:
        log.info(f"  Restricted (cannot day-trade): {len(restricted)} codes, "
                  f"{len(restricted) - before} of them from the 全額交割 panel")
    else:
        log.warning(
            f"  NO RESTRICTION SOURCE ANSWERED for {today}. Only the "
            f"{len(restricted)} hardcoded codes are excluded - disposal stocks "
            f"will reach the exchange and be rejected there.")
    return restricted


def get_borrowable_stocks() -> tuple:
    """Codes that can actually be shorted today = lending quota > 0 in the most
    recent published session (T-1).

    Source: finlab `security_lending_sell:借券賣出限額` (TWSE 借券賣出限額, published
    21:26-23:26 the night before, so the T-1 row is the newest one at 09:00 and
    using it is not look-ahead).

    Measured 2026-10-27 against the exchange's own announcement
    `sellable_lending_quota:可借券賣出股數` over the 92 days where both exist:
    T-1 quota vs same-day announcement agree 100.00% (2 disagreements / 195,500).
    The previous source `etl:lending_fee_volume` only says a stock has been
    borrowed at some point since 2015 - it cannot answer "is there stock today".

    Returns (codes, as_of_date) or (None, reason).
    """
    if not _ensure_finlab_login():
        return None, "finlab login unavailable"
    try:
        from finlab import data as fdata
        q = pd.DataFrame(fdata.get('security_lending_sell:借券賣出限額'))
        if len(q) == 0:
            return None, "empty lending quota panel"
        row = q.iloc[-1]
        return {str(c) for c in row[row > 0].index}, str(pd.Timestamp(q.index[-1]).date())
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"[:120]



class Config:
    # --- Capital Securities credentials ---
    cust_cert_id = "D121280815"       # 身分證字號
    password = "Zaq582811@"         # 下單密碼

    # --- Capital ---
    capital = 4_500_000

    # ===== v13 SIGNAL (9:00, market-adjusted opening gap) =====
    gap_short_min = 0.015           # SHORT: adj_gap >= +1.5 pct
    gap_long_min = 0.05             # LONG:  adj_gap <= -5.0 pct
    # Upper bound on the signal. Measured 2026-11-01 by re-walking the whole exit
    # path from a 09:01 entry on 1,907 real orders (v13_entry_ab.py): the cost of
    # getting in rises with the gap - a small-gap SHORT actually gets a BETTER price
    # by waiting (-0.094 pct of notional) while a 7-10 pct gap SHORT pays +0.353,
    # and that group is also the one that gets stopped out. So the large-gap tail is
    # where the entry cost and the stop losses both live.
    # One ceiling for both directions was a mistake. The two sides do not have the
    # same minimum gap (SHORT signals start at 1.5 pct, LONG at 5 pct) and do not
    # fail the same way, so a single number silently changes the strategy: a ceiling
    # of 0.04 deletes every LONG. Cap them separately, each where its own risk lives.
    #
    # SHORT 0.04 - the binding constraint is the limit-stop, not the entry cost.
    #   The stop is capped by the price limit, so a large gap means the stop is
    #   closer to the limit than to the entry and gets triggered by the limit
    #   itself. The measured stop-out share rises from 4.4 pct (2014) to 40.5 pct
    #   (2026); keeping |gap| under 4 pct puts the limit far enough away that it
    #   stops being the exit. Position drawdown over the SHORT ceiling:
    #     0.03 -3.71  0.035 -3.75  0.04 -3.87  0.045 -5.24  0.05 -4.60  0.06 -5.31
    #   0.04 is the last value before the risk regime changes (v13_v15.py).
    # LONG 0.08 - the binding constraint is the measured entry cost, which for LONG
    #   is +0.38 pct at 5-7 pct gap, +0.23 at 7-10, +0.72 at >=10 (v13_target.ENTRY_COST).
    #   0.07/0.08/0.10 all give the same drawdown; 0.06 starts cutting working LONGs.
    gap_max_short = SC.GAP_MAX_SHORT  # single source: strategy_core
    gap_max_long = SC.GAP_MAX_LONG   # single source: strategy_core

    def gap_cap(self, direction):
        """The gap ceiling for one direction. None means uncapped."""
        return self.gap_max_long if direction == Direction.LONG else self.gap_max_short
    min_price = 30                  # prev_close >= 30 TWD
    # T-1 turnover floor is a fixed 10M, the same base the backtest applies
    # (v13_build.py ptv >= 1e7). Impact is NOT handled by a floor that grows
    # with equity: it is handled by capping one order at the amount the opening
    # tape can absorb for that name (k_open x max_open_participation x T-1
    # turnover), measured 2026-11-01 from the local 1-minute corpus. A floor
    # written as a multiple of equity shrinks the universe as capital grows and
    # costs 9 pct a year of return; a cap on the order does not.
    benchmark_no = "0050"           # opening-gap benchmark, observable at 09:00

    # ===== v13 MODEL (exported by v13_export_model.py) =====
    model_path = _HERE / "v13_model.pkl"
    pred_q_min = SC.PRED_Q_MIN       # single source: strategy_core
    max_factor_lag_days = 10      # panel older than this -> feed NaN factors, like the backtest

    # ===== v13 EXIT =====
    stop_loss_pct = 0.04            # SL 4 pct, capped by price limit (dynamic)
    # What to do when the price limit, not the 4 pct, is what sets the stop.
    #   "stop" (default, shipped): arm a stop at 漲停/跌停 - 1 tick.
    #   "hold"  : do not arm a stop at all; the 13:25 force close is the exit.
    # The old reason for choosing "hold" ("it only settles them one tick worse") no
    # longer holds: a short still pinned at 13:25 does not get the limit price either,
    # it gets the next day's open, measured -3.149 pct (v19_pincalc.py). BOTH settings
    # pay that, because the pinned count is the same whether the stop is armed or not
    # (STRATEGY_v13.md, "鎖在價限的單回不了補"), so this knob no longer decides how much
    # of that risk is taken. What it still changes is the limit-bound trades that DO
    # unlock. The numbers on this comment (+74.5% -> +83.3%, MDD -4.60% -> -4.39%,
    # v17_nozt_yearly.py) were measured on a pin cost about a third of the real one and
    # have to be re-run before this is chosen. Off until 文義 chooses it.
    limit_lock_rule = "stop"
    # Whether to arm a stop leg at all. False means the only exits are the 12 pct
    # take profit and the 13:20 time clear - the same mechanism "hold" already
    # uses, applied to every position instead of only the limit-bound ones.
    # This is not a cosmetic knob. The strategy's edge is that an over-gapped
    # stock comes back; a stop sells exactly the part of the day that comes back.
    # Re-measured 2026-11-02 with the pin cost charged per side and the order cap at
    # 20, which is the only place either book is inside -5 pct (v19_ordercap.py,
    # v19_ordercap2.py; gap ceiling 0.040, brake 50/25 at -0.008/-0.016 for the
    # no-stop column - the count cap, not the brake, is what holds the drawdown):
    #   with a stop   13yr +46.8%  2022-26 +45.2%  MDD -4.09%
    #   without one   13yr +74.2%  2022-26 +81.8%  MDD -4.80%
    # ~36 pp of recent return for 0.7 pp of drawdown. What you pay is the tail: with
    # no stop the worst single trade goes from about -5 pct to -13 pct, and the
    # overnight pin is what makes that tail real rather than a number on a bar.
    # The earlier pair on this comment (+66.4% / +92.1% 13yr) was measured on a pin
    # cost about a third of the real one. Off until 文義 chooses it.
    use_stop_loss = True
    take_profit_pct = 0.12          # TP low
    take_profit_high_pct = 0.20     # TP high when q1 >= q1_tp_threshold
    q1_tp_threshold = 0.85
    force_exit_time = "13:25"

    # ===== 09:00 ENTRY TIMING =====
    # The scan used to fire as soon as the feed answered, which is ~09:00:06-10.
    # Measured 2026-10-28: at :10 only 57 pct of the day's signals have an opening
    # print at all, 82 pct by :15, 96 pct by :30 (LIVE_READINESS.md 11.15).
    # Waiting pays for the move instead: +0.132 pct/trade at 60s, +0.230 at 180s
    # (wait_cost.py). Which side wins is NOT settled, so the delay is a parameter
    # and every run records the value it used - rather than the entry time being an
    # accident of how fast the feed happened to answer.
    scan_delay_sec = 0.0

    # ===== 進場價格用哪一個（路徑 A/B/C）=====
    # 2026-11-01 實測（v13_entry_ab.py / v13_entry_limit.py）：在 09:00 掃描之後掛
    # 一張「價格 = 開盤價」的限價單是三臂裡最差的 C 臂 —— 成交率 70-79%，而成交的
    # 每筆 -0.43%，因為會回到開盤價的單正是先逆著我們走的那批（逆向選擇）。
    # 路徑 B 改成在開盤一分鐘之後用當時可成交的價格進場、付實測的半價差：
    #   13 年年均 +88.5%，2025 +91.6%，2026 +122.7%，部位 MDD -3.98%。
    # 路徑 A（參與開盤競價，+103.2%）需要盤前指示價，由 preopen_probe.py 在
    # 2026-11-02 08:44 量。在它成立之前，live 用 B。
    entry_at_open = False           # True = 舊的 C 臂，留作對照
    entry_delay_sec = 60.0          # 在 09:00:00 + 這個秒數定價進場
    # 那是一張限價單，所以要掛在真的會成交的價格：買掛最佳賣價、賣掛最佳買價。
    # 五檔讀不到時退回「最新價跨越 N 個 tick」，並在日誌標出是哪一種來源。
    entry_fallback_ticks = 1

    # ===== 0050 late-open DELAYED MODE =====
    # 0050's first trade sometimes prints after 09:01 (TWSE ETF opening imbalance).
    # Its 09:0x open IS the real official open (verified 38/38 vs the daily open), so
    # rather than skipping the day we re-poll until it prints, then decide & enter on
    # that real open. Measured (v21, 2025 late-open days): entering 1 bar later is on
    # average BETTER (+0.64%/trade, 7/7 months positive, t=8.2) -> headline +147.4%
    # -> +150.0%, MDD unchanged. Set enable_benchmark_delay=False for the old
    # "retry 25s then skip the day" behaviour.
    enable_benchmark_delay = True
    benchmark_delay_until = "09:02:30"   # re-poll 0050 until this clock, then give up
    benchmark_poll_interval = 2.0

    # ===== S3 exhaustion gate (09:01 pre-trade price check) =====
    # After Path B reads the book at 09:00+entry_delay_sec, only take a signal if the
    # traded price has already moved past s3_max_vs_open vs the open, i.e.
    # raw = (price-open)/open < s3_max_vs_open. This is the validated pre-trade gate.
    # Backtest (2023-05+, measured-cost engine v13_target): annual +8% -> +170.7%,
    # position MDD -15.68% -> -5.22%. Path B only: Path C prices at the open and
    # cannot observe the 09:01 move, so the gate no-ops there by design.
    # Route C default = -0.8%. Measured-cost engine, 2023-05+, 450M no-financing cap
    # (v20_v13target_capped.py): -0.8% lifts calmar enough that within 1.0x exposure
    # annual reaches +199%/-4.29% at size=1.4 and +208%/-4.73% at size=1.6, versus
    # -0.5% at only +171%/-5.22%.
    enable_s3_exhaustion = True     # True = apply the 09:01 exhaustion gate
    s3_max_vs_open = SC.S3_MAX_VS_OPEN   # single source: strategy_core

    # ===== v13 POSITION SIZING (pred_q ladder x regime multipliers) =====
    position_multiplier = SC.SIZE_SCALE  # single source: strategy_core
    pos_cap_pct = 0.25              # hard cap per name
    # 1.75. This is the only knob between the target and not reaching it, and it is
    # the one knob that does NOT change risk: with the per-direction gap caps in place
    # the position drawdown is -3.87 pct at every ceiling from 1.00 to 2.00
    # (v13_v15.py). The drawdown is set by which signals are taken, not by how big
    # they are, because the equity-drawdown brake fires on 48 pct of days and holds
    # the book near flat whatever the ceiling allows. So the ceiling buys return and
    # costs only a credit line.
    #   1.00 -> +68.2 pct/yr 13yr (+80.4 pct 2022-26), no margin
    #   1.50 -> +89.5 (+112.2), margin 6,750,000
    #   1.75 -> +98.2 (+122.0), margin 7,880,000
    #   1.90 -> +103.2 (+129.0), margin 8,550,000  <- shipped, clears 100 pct
    # It does not make the orders bigger, only more numerous: participation p90 is
    # 6.6 pct at 1.00x and 7.2 pct at 2.00x, because the per-name liquidity cap sizes
    # the order, not the portfolio ceiling (v13_partcheck.py). Average deployment is
    # 23 pct of the book; the ceiling binds only on the busiest days.
    # 1.00 = 無融資. Measured 2026-11-01: the account is granted 450 萬 and the
    # broker extends NO financing, so the notional ceiling is own cash and this
    # multiple is 1.00. The 1.90 the research was tuned at needs a line this
    # account does not have; the ladder and what each step costs is in
    # STRATEGY_v13.md, and the drawdown does not change between them.
    max_total_exposure = 1.00
    zt_bp1 = 0.015; zt_m1 = 10.0   # zt_dist < 1.5 pct  -> x10 (loss capped by limit-up)
    zt_bp2 = 0.045; zt_m2 = 2.5    # zt_dist < 4.5 pct  -> x2.5
    zt_min_dist = SC.ZT_MIN_DIST    # single source: strategy_core
    # The brake THRESHOLDS stay where they are; only how hard it shrinks changed.
    # Measured 2026-11-02 (v16_search.py / v16_g.py, exposure pinned at 1.00 because
    # the account has no financing): shrinking to 50/25 instead of 30/12 is worth
    # +7.1 pct a year over 13 years and +5.0 pct over 2022-2026, and it RAISES the
    # worst year from +19.6 to +25.2. Position MDD goes -3.98 -> -4.60, still inside
    # the -5 line. It improves 2014-2021 (+52.9 -> +61.4), the window never used to
    # pick anything, so this is not a fit to the recent years. Fully off: MDD -14.4,
    # so the brake itself is doing real work - it is the depth of the cut that was
    # wrong, not the rule. The grid between 50/25 and 60/35 is noise (52/26 measures
    # worse than 55/28), so the safer side of it was taken.
    dd_th1 = 0.03; dd_scale1 = 0.30    # single source: strategy_core BRAKE
    dd_th2 = 0.06; dd_scale2 = 0.12    # single source: strategy_core BRAKE
    k_model_scale = 0.02            # k_model = clip(0.5 + pred/0.02, 0, 2)
    # k_model is OFF by default. Measured on the corrected universe (2026-10-27):
    # it adds no return (CAGR 167.8% vs 167.3%) and worsens MDD (-4.34% vs -4.59%),
    # and because it scales with the RAW magnitude of pred it is the single biggest
    # source of run-to-run instability - a 0.28% change in the training pool moved
    # the reported CAGR by ~16pp. k_trail stays ON: removing it costs 73pp of CAGR
    # and takes MDD from -4.3% to -12.8%.
    use_k_model = False
    # Skip designs too small to buy a whole lot. At 4,500,000 TWD a 0.4% design
    # weight is 18,000 TWD, which cannot be bought for any stock above 18 TWD, so
    # those rows only inflate the intended trade count. Dropping them raises the
    # realised share of the design from 60% to 70% and improves Calmar (49.7->50.8).
    min_pos_pct = 0.005
    # --- R6 sizing rules (v13_sizing_lab.py, measured 2026-10-27) ---
    # Design weight -> floor to whole lots, but first (a) skip names whose 1-lot
    # value exceeds 250,000 TWD (share price > 250): at 4.5M the lot granularity on
    # high-priced names is far coarser than the model weight, and (b) cap a single
    # trade at 1,000,000 TWD - uncapped it reaches 2,090,000 (47 pct of equity).
    # Measured: CAGR 155.4 pct / MDD -3.6 pct / Calmar 43.2, vs floor-only
    # 165.7 / -4.2 / 39.8. Lower CAGR, strictly better risk.
    max_per_trade_pct = 0.25  # dynamic: 25% of current equity (scales with compounding)
    max_lot_value_pct = 0.25  # dynamic: skip if 1 lot > 25% of equity (scales with capital)
    # Minimum T-1 turnover: dynamic, maintains 5% participation rate.
    # Absolute T-1 turnover floor, same base as the backtest.
    # At 4.5M: 2250萬 | At 10M: 5000萬 | At 20M: 1億
    # Participation rate always <= 5% one-way, <= 10% round-trip (day trade).
    min_turnover_abs = 10_000_000  # T-1 turnover floor, matches v13_build ptv>=1e7
    # Impact cap per order, as a share of what the name can actually trade at the
    # open. k_open is the measured median of (opening value / T-1 turnover), so
    # k_open x max_open_participation x T-1 turnover = 25 pct of the opening tape.
    k_open = 0.1497
    # 10 pct, not 25. Two independent searches (v13_target.py 2026-11-01, and the
    # earlier dv/dv10 comparison in v13_onebook.py) put liq=0.10 at the same return
    # as 0.25 with a better drawdown, and it is the only setting that stays inside
    # -5 pct once the entry cost is the measured one rather than the old curve.
    # The measured participation p90 falls from 10.2 pct to 6.8 pct.
    max_open_participation = SC.OPEN_PARTICIPATION  # single source: strategy_core
    # A count limit, and it IS a risk rule now (2026-11-02, v19_ordercap.py). It used to
    # be sized as a pure API-load guard: count_cap.py measured 34 candidates/day pass the
    # filters, 9.4 get funded, p99 = 22, max = 26, so 30 "never binds on performance".
    # That was true while the book settled a locked short at the limit price. Once the pin
    # cost is charged honestly (v19_pincalc.py: a short still pinned at 13:25 exits at the
    # next day's open, -3.149 pct on average, 85.8 pct of them gapping up), the count is
    # what decides the worst day. Same book, gap ceiling 0.040, nothing else changed -
    # position MDD / 2022-2026 return:
    #     stop armed (this config):  cap 30  -7.25%  +48.0%  ->  cap 20  -4.09%  +45.2%
    #     stop removed (pending)   :  cap 30  -6.59%  +83.6%  ->  cap 20  -4.80%  +81.8%
    # It is not proportional de-risking. The cap drops the LOWEST ranked signals, and on a
    # one-direction squeeze morning those are the marginal, worst shorts - so it cuts the
    # tail faster than the mean. It binds on roughly one morning in ten and costs about
    # 2 pp of return everywhere else. Lowering it also reduces the 22-orders-per-day send
    # risk in LIVE_READINESS.md rather than adding to it.
    max_orders_per_day = 20

    # ===== 券商額度（absolute, 單位是新臺幣）=====
    # 2026-11-01 文義確認：帳戶被券商開的額度是 450 萬，而且沒有融資，超過就不能
    # 再下單。所以這是名義部位的絕對上限，不是「可以借多少」：
    #     名義上限 = min(淨值 x max_total_exposure, account_limit)
    # 兩個上限各自綁的時機：淨值低於 450 萬時是自己的現金綁（虧損後部位隨之縮），
    # 淨值高於 450 萬時是額度綁（等效倍數降到 450/淨值，會一路往 0 掉）。
    # 之前寫「需融資額度 855 萬」是把名義當成額度：855 萬是 1.90x 的名義，不是額度。
    # 這個帳戶拿不到 1.90x，能跑的曝險就是 1.00x。階梯與每档的報酬見 v15_credit.py。
    account_limit = 4_500_000
    # --- paper mode (see GapFadePaperTrader) ---
    # Route C: run `python gap_fade_auto.py paper`. With paper_send_probe_orders=False
    # (below) it logs every intended 09:01 ticket and sends NOTHING to the broker, then
    # simulates fills from the live quote feed -> measures slippage / fill-rate / brake.
    paper_poll_sec = 10         # simulated-fill resolution; 22 names batch in 0.47s
    paper_probe_zhang = 1       # probe order size in ZHANG (nQty is zhang, not shares)
    # Set False to place NOTHING at the broker. The probe and the canary are real
    # orders: 1 張 each, priced where they should not fill, but a SHORT probe sits
    # at 漲停 on a stock the strategy picked precisely because it gapped up, so it
    # can fill (and on 2026-10-28 six rejected probes were still sitting at the
    # broker at status 32 with a next-day 13:20 clearing time). With this False the
    # simulated book is unchanged - it never depended on the probe being accepted -
    # but the smart-order channel and the accept-rate gate cannot be measured,
    # because there is no accepted order to read.
    paper_send_probe_orders = False
    # If every probe order was rejected, nothing exists on the broker's side and
    # the smart-order status path stays untested. One 現股買 canary (1 張, priced
    # where it cannot fill) is what makes "accepted -> GetTSSmartStrategyReport"
    # observable. It is a plumbing test, not a strategy trade.
    paper_canary = True
    k_trail_scale = 0.02            # k_trail = clip(0.5 + trail30/0.02, 0.3, 2)
    equity_state_path = _HERE / "equity_state.json"
    # Trading-book cap. Above this the profit is treated as withdrawn: the book
    # is clamped back to the cap and the peak with it, so dd_scale only ever
    # sees the book, never the money that has already left.
    #
    # This is not a risk feature, it is what makes the backtest mean anything.
    # dd_scale is a function of the book's equity curve, so the account design
    # (keep profits / take them out) changes the strategy, and any backtest that
    # does not simulate the same design is describing a different account.
    # Measured 2026-11-01 (v13_onebook.py, 2014-2026, measured slippage curve,
    # dv_cap 10 pct). Two risk columns, because they answer different questions:
    #   book MDD  = the drawdown of the trading account, i.e. what the strategy
    #               itself does. Scale-invariant. This is the one to compare
    #               rows with.
    #   wealth MDD = the drawdown of book + money already withdrawn. It shrinks
    #               as the cap falls only because the denominator grows while the
    #               risk unit does not - not because the strategy got safer.
    #   cap 450wan  wealth CAGR 21.6%  book MDD -4.31%  wealth MDD -0.72%
    #   cap 1kw     wealth CAGR 27.8%  book MDD -5.47%  wealth MDD -1.07%
    #   cap 1yi     wealth CAGR 45.3%  book MDD -5.96%  wealth MDD -3.12%
    #   no cap      wealth CAGR 57.7%  book MDD -5.35%  wealth MDD -5.35%
    # Pinned at 450wan is the default because that is the size being traded, and
    # it is the only row where the account simulated is the account live has. The
    # strategy only deploys ~33 pct of it, so pinning costs nothing operationally
    # - the extra CAGR in the higher rows comes from taking more signals and
    # compounding, not from the strategy needing more capital.
    # None = never withdraw, which is what this script did before 2026-11-01.
    capital_cap = 4_500_000

    # --- Cost ---
    cost_per_trade = 0.00111  # 0.4 pct two-sided -> 0.2 pct/side x1.8 zhe + day-trade tax halved, per side

    # --- Fugle (real-time scanning) ---
    fugle_api_key = "MmRkMTA5OWUtNjM3OS00YmQ5LTk4ZWMtNTYzOGQyMjY5MWY2IGIyYTNhYWY5LTcxY2ItNGUyMy04NTVhLTU0ZDhkNzE2ZjM1Mw=="
    # Batch endpoint: intraday/quotes?symbol=a,b,c. Measured 2026-10-26: 1,000
    # symbols/request, 3,307 codes (1,532 TWSE + 1,775 TPEx) in 4 requests /
    # 1.5s, 100 pct coverage of BOTH markets. TWSE MIS only answers for 上市.
    fugle_batch_url = "https://api.fugle.tw/marketdata/v1.0/stock/intraday/quotes"
    fugle_batch_size = 1000

    # --- Yahoo Finance (post-market reporting only) ---
    yahoo_batch_size = 50
    yahoo_max_workers = 15
    stock_list_path = _HERE / "valid_stocks.txt"

    # --- Logging ---
    log_dir = _HERE / "trading_logs"


# ============================================================
# DATA STRUCTURES
# ============================================================

class Direction(Enum):
    SHORT = "SHORT"
    LONG = "LONG"


def get_tick_size(price: float) -> float:
    """TWSE/TPEx price increment (买卖间隔 / 涨跌取整间隔) at `price`.

    Measured 2026-10-27 from 2025+ closes of every 4-digit listed/OTC stock in the
    local price store: <10 -> 0.01, 10-50 -> 0.05, 50-100 -> 0.1, 100-500 -> 0.5,
    500-1000 -> 1.0, >=1000 -> 5.0. The 500-1000 and >=1000 bands came back at
    100.0% and 97.8% of observed gaps, so the table is not a guess. The old table
    returned 0.05 under 10 and 10.0 at or above 5000, both wrong.
    """
    if price < 10:
        return 0.01
    elif price < 50:
        return 0.05
    elif price < 100:
        return 0.1
    elif price < 500:
        return 0.5
    elif price < 1000:
        return 1.0
    else:
        return 5.0


def snap_to_valid_price(price: float) -> float:
    """Round `price` to the nearest price the exchange actually accepts.

    The backtest evaluates stops and targets on continuous prices, but an order
    carrying 41.44 in the 10-50 band (increment 0.05) is not a price the market
    has. Measured 2026-10-27 on the 2026-07-23..10-22 4.5M trade list (751 trades):
    89.9% carried such a price. Snapping alone moves total PnL by -1,148 TWD out of
    1,395,438 (-0.08%), worst single trade 2,000 TWD - economically nothing, but the
    order would otherwise be rejected. (An earlier -50,054 TWD reading was not snapping
    at all: it was the lu-tk float artefact below, now fixed in v13_engine/v13_train.)
    """
    tick = get_tick_size(price)
    return round(round(price / tick) * tick, 2)


def calc_price_limits(prev_close: float) -> tuple:
    """Limit-up / limit-down from previous close.

    Two rules, and the second one used to be wrong here:

    1. limit_up rounds DOWN to the increment, limit_down rounds UP.
    2. The increment comes from the band of the LIMIT price, not of the previous
       close. TPEx publishes 次日漲停價, which settles it: 1294 closed 49.50 and its
       limit is 54.40 = floor(54.45/0.1)*0.1 (the 50-100 band), not
       floor(54.45/0.05)*0.05 = 54.45. Same for 1580 (95.80 -> 105.00) and
       1240 (53.70 -> 59.00 up but 48.35 down, i.e. two different bands).

    Verified against TPEx's own published limits for all 867 OTC stocks on
    2026-10-22: this reproduces 99.88% (the old rule got 87.9%). Over
    2007-04..2026-10, 8.15M stock-days, the old rule placed the computed limit
    BELOW the observed intraday high on 9,475 days, which cannot happen; this one
    leaves 922, which are 除權息 reference adjustments and first-day listings.

    This is the bug that kept re-listing locked limit-ups: an open sitting AT the
    true limit compared as "not locked" against an over-high computed limit.
    """
    import math
    raw_up = prev_close * 1.10
    raw_dn = prev_close * 0.90
    tick_up = get_tick_size(raw_up)
    tick_dn = get_tick_size(raw_dn)
    limit_up = math.floor(round(raw_up / tick_up, 9)) * tick_up
    limit_down = math.ceil(round(raw_dn / tick_dn, 9)) * tick_dn
    return round(limit_up, 2), round(limit_down, 2)


def calc_effective_sl(entry: float, prev_close: float, direction,
                      base_sl_pct: float) -> tuple:
    """Dynamic SL: min(normal SL, price_limit - 1 tick). Always reachable.

    Returns (price, pct, limit_bound). The third value says which of the two stops
    is the tighter one, and it must be compared the same way the backtest does it
    after the 2026-11-02 label fix: the LIMIT price against the SNAPPED normal
    stop. Comparing the chosen price against the un-snapped entry*(1+SL) is what
    made 32x more ordinary stops look like limit touches in v13_engine.
    """
    limit_up, limit_down = calc_price_limits(prev_close)
    # The decrement must come from the band of the LIMIT price, because `lu - tick`
    # has to be a price the exchange accepts. 5215 on 2013-01-03: entry 46.70
    # (10-50 band, 0.05), limit 50.10 (50-100 band, 0.1) -> 50.05 is not a valid
    # price there; 50.00 is. 7.3% of SHORT signals and 4.7% of LONG signals straddle
    # a band edge, so this is not hypothetical.
    tick = get_tick_size(limit_up if direction == Direction.SHORT else limit_down)
    # lu - tk is not exact in binary floating point: 43.85 - 0.05 = 43.800000000000004.
    # Compared against a high of 43.80 that reads as "not stopped", which is why the
    # backtest used to miss 165 SHORT stops. Round before comparing and before ordering.

    if direction == Direction.SHORT:
        normal_sl = snap_to_valid_price(entry * (1 + base_sl_pct))
        limit_sl = round(limit_up - tick, 2)
        sl_price = min(normal_sl, limit_sl)
        sl_pct = (sl_price - entry) / entry
    else:
        normal_sl = snap_to_valid_price(entry * (1 - base_sl_pct))
        limit_sl = round(limit_down + tick, 2)
        sl_price = max(normal_sl, limit_sl)
        sl_pct = (entry - sl_price) / entry

    # Which of the two stops is the tighter one. The comparison flips with the
    # direction because the SHORT stop is a min and the LONG stop is a max.
    limit_bound = (limit_sl < normal_sl) if direction == Direction.SHORT else (limit_sl > normal_sl)
    return round(sl_price, 2), max(0.01, sl_pct), limit_bound


def _to_float(v) -> float:
    """TWSE returns '-' for missing fields."""
    try:
        return float(str(v).replace(",", ""))
    except Exception:
        return 0.0


def _in_trading_session(ts: float) -> bool:
    """True when `ts` falls inside the TWSE continuous session (09:00-13:30).

    Measured 2026-10-28: an order sent at 13:37, after the close, came back with
    ack_code 0 and an empty message. The broker does not validate the day-trade
    qualification outside the session, so an after-hours run "passes" the
    acceptance gate without proving anything. The report has to know that.
    """
    import datetime as _dt
    t = _dt.datetime.fromtimestamp(ts)
    return (_dt.time(9, 0) <= t.time() <= _dt.time(13, 30)) and t.weekday() < 5


def parse_realtime_inventory(text: str) -> list[dict]:
    """Parse the rows of OnRealBalanceReport.

    This is NOT the account cash balance. The manual (4-2-c, in the SDK at
    D:\\CapitalAPI\\...\\策略王COM元件使用說明_V2.13.59.docx) calls it
    證券即時庫存 and lists 19 comma-separated fields:

        0 股票代號          1 庫存種類(T集保/C融資/L融券)  2 資額度(原始)
        3 資額度(可用)      4 券額度(原始)                5 券額度(可用)
        6 昨日庫存          7 今日委買                    8 今日委賣
        9 今日買進成交      10 今日賣出成交               11 可回補/集保可賣出
        12 可資沖股數       13 可券沖股數                 14 即時庫存
        15 (忽略)           16 即時個股維持率             17 LOGIN_ID
        18 ACCOUNT_NO

    Two traps worth writing down:
      * the SDK's own SKDLLPython.py RealBalanceReport struct has 18 fields and
        omits the "此欄請忽略" column, so from index 15 on it is off by one.
        The manual is the one that matches the rows actually received.
      * v2.13.42~v2.13.54 returned 可資沖 / 可券沖 SWAPPED (fixed in v2.13.55).
        The installed SDK is 2.13.59, so the order above is correct - but an
        upgrade/downgrade silently inverts a buy and a sell.

    可資沖股數 / 可券沖股數 are the per-stock day-trade quotas. They are the
    actionable answer to "can this account day-trade at all", which §11.3 of
    LIVE_READINESS.md used to claim no API could give.
    """
    rows = []
    for record in (text or "").split("#"):
        tokens = record.split(",")
        if len(tokens) < 19:
            continue
        code = tokens[0].strip()
        if not code or not code.isdigit():
            continue

        def num(i):
            try:
                return int(float(tokens[i] or 0))
            except ValueError:
                return 0
        rows.append({"symbol": code, "inventory_type": tokens[1].strip(),
                     "yesterday_inventory": num(6), "sellable": num(11),
                     "daytrade_buyable": num(12), "daytrade_sellable": num(13),
                     "inventory": num(14)})
    return rows


def summarize_daytrade_quota(rows: list[dict]) -> dict:
    """What the inventory rows say about day-trading. None means "cannot tell",
    which is different from zero: an account with no holdings returns no rows,
    and that must not be read as 'no quota'."""
    if not rows:
        return {"known": False, "rows": 0, "buyable": 0, "sellable": 0}
    return {"known": True, "rows": len(rows),
            "buyable": sum(1 for r in rows if r["daytrade_buyable"] > 0),
            "sellable": sum(1 for r in rows if r["daytrade_sellable"] > 0)}


# Status codes from the manual, section on OnTSSmartStrategyReport.
SMART_STATUS = {32: "中台收單成功", 33: "中台收單失敗", 34: "洗價中", 36: "洗價失敗",
                37: "洗價觸發", 38: "觸發下單", 39: "下單失敗", 40: "使用者刪單",
                41: "全部成交"}
SMART_ORDER_KIND = {"0": "現股", "1": "代資", "2": "代券", "8": "無券普賣"}
SMART_PRICE_TYPE = {"0": "前日收盤價", "1": "漲停價", "2": "跌停價", "7": "使用者輸入價"}


def spread_sample(seq, n: int) -> list:
    """Take n items evenly spread across the whole sequence.

    The quote-readiness probe used ``stock_list[:100]``. valid_stocks.txt is
    sorted, so that slice is 0050-0061 (ETFs, which print at the instant of the
    open) followed by the oldest-sector names. A readiness gate built on that
    answers "are the ETFs ready", not "are the names this strategy actually
    trades ready" - and the measured opening-print latency differs by several
    seconds between those two groups (2026-10-28: signal set p50 7.9s, full
    market p50 16.3s). Spreading the sample across the list makes the gate
    describe the population the orders will come from.
    """
    items = list(seq)
    if n <= 0 or len(items) <= n:
        return items
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


# The entry-timing decision is asked about 30 seconds, and 1-minute bars resolve to
# 60s - that is why this point has never been measured (LIVE_READINESS.md 11.15).
WAIT_OFFSETS = (2, 5, 10, 15, 20, 30, 45, 60)


def _q(vals, p):
    """Nearest-rank percentile, same convention as the RISK1 summary, so the two
    sets of numbers can be read side by side instead of looking different."""
    v = sorted(vals)
    if not v:
        return None
    return v[min(len(v) - 1, int(p * len(v)))]


def _adverse_pct(direction, open_price, price):
    """Cost of acting at `price` instead of at the exchange opening price, in pct,
    signed so that POSITIVE IS WORSE.

    A SHORT sells into the gap, so a lower price later hurts; a LONG buys the dip, so
    a higher price later hurts. The same price path is a gain for one and a loss for
    the other, which is why the wait cost has to be reported per direction and never
    as one blended number.
    """
    d = getattr(direction, "value", direction)
    d = str(d or "").upper()
    if d not in ("SHORT", "LONG"):
        return None
    try:
        o = float(open_price); p = float(price)
    except (TypeError, ValueError):
        return None
    if o <= 0 or p <= 0:
        return None
    return (o - p) / o * 100.0 if d == "SHORT" else (p - o) / o * 100.0


def _wait_curve_record(curve, rows, watch, open_ts, now_ts) -> int:
    """Append one poll to the entry-timing curve; returns points added.

    `watch` is {code: direction} for the names this strategy actually wants to trade
    today. Sampling the whole market instead answers a question with no decision value:
    its p90 is dominated by names that never print an opening price at all.
    """
    added = 0
    offset = now_ts - open_ts
    for r in rows or []:
        code = str(r.get("c") or "")
        if code not in watch:
            continue
        adv = _adverse_pct(watch[code], r.get("o"), r.get("z"))
        if adv is None:
            continue
        rec = curve.setdefault(code, {"direction": str(watch[code].value
                                                  if hasattr(watch[code], "value")
                                                  else watch[code]).upper(),
                                      "points": []})
        if any(abs(off - offset) < 0.5 for off, _ in rec["points"]):
            continue
        rec["points"].append((round(offset, 2), adv))
        added += 1
    return added


def _wait_curve_at(curve, offset) -> dict:
    """What acting `offset` seconds after the open would have cost.

    The price available for a name is its FIRST readable print at or after that
    offset. A name that only becomes visible at +8s cannot be traded at +2s, and
    counting it as tradeable at +2s is what made earlier visibility readings
    optimistic.
    """
    out = {"short": [], "long": [], "unseen": 0}
    for rec in curve.values():
        after = [p for off, p in rec["points"] if off >= offset]
        if not after:
            out["unseen"] += 1
            continue
        out["short" if rec["direction"] == "SHORT" else "long"].append(after[0])
    return out


def _wait_curve_summary(curve, offsets=WAIT_OFFSETS) -> list:
    """Per offset: how many wanted names were reachable, and the adverse move."""
    rows = []
    for off in offsets:
        at = _wait_curve_at(curve, off)
        s_, l_ = at["short"], at["long"]
        allp = s_ + l_
        med = lambda v: round(float(np.median(v)), 3) if v else None
        rows.append({
            "offset_sec": off, "n": len(allp),
            "n_short": len(s_), "n_long": len(l_),
            "unseen": at["unseen"],
            "adverse_p50": med(allp), "adverse_p90": _q(allp, 0.9),
            "short_p50": med(s_), "long_p50": med(l_),
        })
    return rows


def parse_smart_strategy_report(row: str) -> dict:
    """Decode one OnTSSmartStrategyReport row.

    The manual (4-2-63 / OnTSSmartStrategyReport) documents 24 comma-separated
    fields. The rows actually received have TWO FEWER in the middle: 單次委託量 and
    委託價格下限 are not sent. Everything before and after them matches.
    That was established, not assumed - 24 real rows from 2026-10-28 were read
    back out of the log, and every field returned here was checked against a
    value we know we sent:

        field 9  商品代碼    = the symbol we ordered
        field 10 買賣別     = S for a SHORT probe
        field 11 委託種類別  = 8 無券普賣, exactly the attribute 924 refuses
        field 13 價格類別    = 7 使用者輸入價, and we did send explicit prices
        field 14 價格別     = 2 限價, and these are limit orders
        field 16 下單時間    = the timestamp in our own log
        then    價格上限    = 34.1, the probe price we passed
                委託總數量   = 1, paper_probe_zhang
                狀態        = 32 中台收單成功
                成交數量    = empty, and none of them filled

    So the tail is read at 1-based fields 17-22 (t[16]-t[21]), two positions
    earlier than the manual numbers them. Because that is an inference from one
    order shape,
    every field is validated before it is returned: if the status token is not a
    documented code, or a number does not parse, parsed is False and the reason
    is in problems. A row that does not validate is logged raw, never guessed.

    The fill signal is deliberately doubled - 狀態 41 (全部成交) or 成交數量 > 0 -
    because which one fires first is not known, and missing a fill is the failure
    that costs money.
    """
    out = {"raw": row, "parsed": False, "ignorable": False, "problems": []}
    # The channel ends every report with a bare "##" (optionally padded with the
    # remaining commas). It is a terminator, not a row: observed 6 times on
    # 2026-10-28, once per report, always after the last real order. Counting it
    # as undecodable would raise a false alarm every single session, so it is
    # marked ignorable and skipped. Anything else that fails to parse still
    # surfaces - being loud about unknown rows is the safe direction.
    stripped = (row or "").strip()
    if stripped == "" or stripped.replace(",", "") == "##":
        out["ignorable"] = True
        out["problems"] = ["report terminator, not an order"]
        return out
    t = (row or "").split(",")
    # "M003,無資料" is what the broker answers when the report has no
    # rows at all. Observed once per poll on 2026-11-16, 2026-11-17 and 2026-11-18,
    # on sessions where paper sent nothing. It is a reply about the whole report, not
    # a malformed order row, and counting it made the daily report carry a fake
    # technical blocker ("50 smart-order rows could not be decoded" = 25 polls x the
    # same reply). Any OTHER M0xx answer still surfaces, because that would be a
    # return code we have not seen and should look at.
    head = t[0].strip()
    if (len(t) == 2 and len(head) == 4 and head[0] == "M"
            and head[1:].isdigit() and "無資料" in t[1]):
        out["ignorable"] = True
        out["problems"] = ["broker answered: no rows for this query"]
        return out
    if len(t) < 23:
        out["problems"].append(f"{len(t)} fields, expected >= 23")
        return out
    # header check without pulling in re: id, market, date, exchange
    if not (t[0].isdigit() and t[1] == "TS" and len(t[2]) == 8
            and t[2].isdigit() and t[3] in ("TSE", "OTC")):
        out["problems"].append("header does not look like a smart-order row")
        return out

    out.update({"order_id": t[0], "trading_date": t[2], "exchange": t[3],
                "symbol": t[8], "side": t[9], "order_kind": t[10],
                "price_type": t[12], "price_style": t[13], "order_time": t[15],
                "updated_at": t[20], "message": t[21]})
    out["order_kind_text"] = SMART_ORDER_KIND.get(t[10], t[10])
    out["price_type_text"] = SMART_PRICE_TYPE.get(t[12], t[12])

    try:
        out["limit_price"] = float(t[16])
    except ValueError:
        out["problems"].append(f"limit_price {t[16]!r} is not a number")

    try:
        out["qty_zhang"] = int(float(t[17] or 0))
    except ValueError:
        out["problems"].append(f"qty {t[17]!r} is not a number")

    try:
        code = int(t[18])
    except ValueError:
        out["problems"].append(f"status {t[18]!r} is not a number")
    else:
        if code in SMART_STATUS:
            out["status_code"] = code
            out["status_text"] = SMART_STATUS[code]
        else:
            out["problems"].append(f"status {code} is not a documented code - "
                                   "the row layout may have changed")

    try:
        out["filled_qty"] = int(float(t[19] or 0))
    except ValueError:
        out["problems"].append(f"filled_qty {t[19]!r} is not a number")

    # A fill is a fill from either signal; do not pick one and hope.
    out["filled"] = (out.get("status_code") == 41) or (out.get("filled_qty", 0) > 0)
    out["parsed"] = not out["problems"]
    return out


def pump_messages(seconds: float = 0.0, poll: float = 0.05) -> int:
    """Wait while dispatching whatever COM queued for this thread. Returns the
    number of dispatched messages.

    PROVEN 2026-10-28 14:29 with a control (_probe_pump.py): the SKCOM OrderLib
    report events are delivered ONLY while the thread pumps messages.
      A  request balance, wait 8s without pumping  -> 0 events
      B  request balance, pump for 12s             -> 6 events
      C  request smart report, pump for 10s        -> 7 events
      D  control: request balance, wait 10s again  -> 0 events
    Every "the broker never answered" conclusion drawn from a sleep-loop is
    therefore really "we never dispatched the answer". This API has no fill
    event - GetTSSmartStrategyReport -> OnTSSmartStrategyReport is the only way
    to learn what a smart order did - so without a pump live would place orders
    and stay blind to them for the whole session. That is also why
    GetRealBalanceReport returned SK_SUCCESS six times on 2026-10-28 and
    [BALANCE] never appeared in the log.
    """
    try:
        import pythoncom
    except Exception:
        time.sleep(seconds)
        return 0
    dispatched = 0
    deadline = time.time() + seconds
    while True:
        try:
            while pythoncom.PumpWaitingMessages():
                dispatched += 1
        except Exception:
            break
        if time.time() >= deadline:
            break
        time.sleep(poll)
    return dispatched


def _is_qual_rejection(order: dict) -> bool:
    """True when the broker refused because the ACCOUNT lacks a day-trade qualification.

    Captured 2026-10-28: every strategy order came back
    ``[924] 新增智慧條件單失敗,原因:投資人未具有上櫃股票當沖資格(無券當沖)``.
    That is an account-configuration answer, not a technical one - the payload,
    the submit path and the ack path were never exercised. Counting it as a
    failed acceptance test means the report can never say "the integration is
    ready" even after the qualification is granted, and the user cannot tell a
    broken integration from an unprovisioned account. The report separates the
    two axes and this function is what tells them apart.
    """
    text = f"{order.get('broker_msg') or ''}{order.get('msg') or ''}"
    return "當沖資格" in text or order.get("ack_code") == 924


def _parse_smart_key(message: str) -> str:
    """Pull the 條件單號 (smart-order key) out of a SendStockStrategyDayTrade ack.

    The ack looks like: 20261026,預約單已送出, 條件單號：27440222, 交易日:20261027
    The key is what CancelTSStrategyOrderV1 needs, so keep it.
    """
    import re
    m = re.search(r"條件單號[：:]\s*(\d+)", message)
    return m.group(1) if m else ""


def cancel_smart_order(order_lib, user_id: str, account: str, smart_key: str):
    """Cancel one day-trade smart order. nTradeKind 11 = 當沖, nDeleteType 1 = 全部."""
    if not smart_key:
        return -1, "no smart key"
    c = sk.CANCELSTRATEGYORDER()
    c.bstrLogInID = user_id
    c.bstrFullAccount = account
    c.nMarket = 1
    c.bstrParentSmartKey = smart_key
    c.bstrSmartKey = smart_key
    c.nTradeKind = 11
    c.nDeleteType = 1
    c.bstrSeqNo = ""
    c.bstrOrderNo = ""
    c.bstrSmartKeyOut = ""
    c.bstrLongActionKey = ""
    msg, code = order_lib.CancelTSStrategyOrderV1(user_id, c)
    return code, str(msg)



class PositionState(Enum):
    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    ORDERED = "ORDERED"
    FILLED = "FILLED"
    MONITORING = "MONITORING"
    EXITED = "EXITED"
    CANCELLED = "CANCELLED"


@dataclass
class Signal:
    symbol: str
    name: str
    direction: Direction
    open_price: float
    prev_close: float
    raw_gap: float
    adj_gap: float
    state: PositionState = PositionState.PENDING
    tier: str = ""
    tier_multiplier: float = 0.0
    shares: int = 0
    entry_price: float = 0.0
    sl_price: float = 0.0
    tp_price: float = 0.0
    order_seq: str = ""
    fill_price: float = 0.0
    exit_price: float = 0.0
    exit_reason: str = ""
    pnl: float = 0.0
    zhangting: float = 0.0
    dieding: float = 0.0
    is_at_limit: bool = False
    is_low_gap: bool = False
    # --- v13 model / execution telemetry ---
    zt_dist: float = 0.0
    prev_turnover: float = 0.0
    # -1 = unknown. From the broker's own quote struct (nDayTrade), see
    # _read_day_trade_flags / _day_trade_block. It is the PRODUCT's permission,
    # not this account's 924 qualification - both must hold, so this gates the
    # order when the read was complete and is reported when it was not.
    day_trade: int = -1
    pred: float = 0.0
    pred_q: float = 0.0
    q1: float = 0.0
    base_pos: float = 0.0
    submit_ts: float = 0.0
    ack_ts: float = 0.0
    ack_code: int = -999
    ack_msg: str = ""
    smart_key: str = ""




# ============================================================
# YAHOO FINANCE QUOTE CLIENT
# ============================================================

class YahooQuoteClient:
    """Batch real-time quotes from Yahoo Finance (free, no API key needed)"""

    def __init__(self):
        self.session = requests.Session()
        self.session.headers["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36")
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=20, pool_maxsize=30)
        self.session.mount("https://", adapter)
        self.crumb = ""
        self._connected = False

    def connect(self):
        """Get session cookie + crumb for authenticated requests"""
        try:
            self.session.get("https://fc.yahoo.com", timeout=5, allow_redirects=True)
            r = self.session.get(
                "https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=5)
            self.crumb = r.text.strip()
            if self.crumb:
                self._connected = True
                return True
        except Exception:
            pass
        return False

    def _fetch_batch(self, codes: list[str]) -> list[dict]:
        """Fetch one batch of quotes (max ~50 per request)"""
        symbols = ",".join([f"{s}.TW" for s in codes])
        url = (f"https://query1.finance.yahoo.com/v7/finance/quote"
               f"?symbols={symbols}&crumb={self.crumb}")
        try:
            r = self.session.get(url, timeout=10)
            if r.status_code == 200:
                data = r.json()
                return data.get("quoteResponse", {}).get("result", [])
        except Exception:
            pass
        return []

    def scan_all(self, stock_codes: list[str], batch_size=50,
                 max_workers=15) -> list[dict]:
        """Scan all stocks in parallel batches. Returns list of quote dicts."""
        if not self._connected:
            self.connect()

        batches = [stock_codes[i:i+batch_size]
                   for i in range(0, len(stock_codes), batch_size)]
        all_results = []

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(self._fetch_batch, b) for b in batches]
            for future in as_completed(futures):
                all_results.extend(future.result())

        return all_results

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        """Get current quotes for specific stocks. Returns {code: {price, prev_close}}"""
        if not self._connected:
            self.connect()

        results = self._fetch_batch(codes)
        quotes = {}
        for q in results:
            sym = q.get("symbol", "").replace(".TW", "")
            price = q.get("regularMarketPrice", 0) or 0
            prev = q.get("regularMarketPreviousClose", 0) or 0
            if price > 0:
                quotes[sym] = {"price": price, "prev_close": prev}
        return quotes

    def get_price(self, code: str) -> float:
        """Get single stock current price"""
        quotes = self.get_quotes([code])
        if code in quotes:
            return quotes[code]["price"]
        return 0.0

    def get_market_gap(self) -> float:
        """Get TAIEX (^TWII) gap percentage"""
        if not self._connected:
            self.connect()
        try:
            url = (f"https://query1.finance.yahoo.com/v7/finance/quote"
                   f"?symbols=%5ETWII&crumb={self.crumb}")
            r = self.session.get(url, timeout=5)
            if r.status_code == 200:
                data = r.json()
                results = data.get("quoteResponse", {}).get("result", [])
                if results:
                    price = results[0].get("regularMarketPrice", 0) or 0
                    prev = results[0].get("regularMarketPreviousClose", 0) or 0
                    if prev > 0 and price > 0:
                        return (price - prev) / prev
        except Exception:
            pass
        return 0.0

    def load_stock_list(self, path: Path) -> list[str]:
        """Load stock codes from pickle index"""
        import pickle
        if path.exists():
            with open(path, "rb") as f:
                idx = pickle.load(f)
            return list(idx.keys())
        return []


# ============================================================
# TRADING ENGINE (SKCOM)
# ============================================================

class GapFadeAutoTrader:
    def __init__(self, config: Config):
        self.config = config
        self.m_pSKCenter = None
        self.m_pSKOrder = None
        self.m_pSKQuote = None
        self.m_pSKReply = None
        self.account = ""
        self.user_id = config.cust_cert_id
        self._replies: list[dict] = []
        self._report_rows: list[dict] = []
        # OrderLib-side buffers. Smart-order state and the account equity arrive
        # on OrderLib events, not on the Reply channel.
        self._smart_reports: list[dict] = []
        self._balance_reports: list[dict] = []
        self.yahoo = YahooQuoteClient()
        self.signals: list[Signal] = []
        self._yesterday_signals: set = set()
        self._market_features: dict = {}
        self._market_history: list = []
        self.active_positions: dict[str, Signal] = {}
        self.closed_trades: list[dict] = []
        self.running = False
        self.quote_lib = None
        self.restricted_stocks = set()  # 處置股/全額交割 (no day trading allowed)
        # The gate in scan_signals reads these first; defaults keep every other path
        # (paper, tests, a resumed session) from tripping on attributes that only the
        # scan creates. Unknown means no gate, which is the safe direction.
        self._day_trade_flags = {}
        self._day_trade_complete = False
        self._dt_dead = set()
        self._dt_reject_detail = []
        self.market_gap = 0.0
        self.market_drawdown = 0.0
        self._logged_in = False

        # Setup logging (must happen before anything that logs)
        config.log_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now().strftime("%Y-%m-%d")
        log_file = config.log_dir / f"trading_{today}.log"

        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s [%(levelname)s] %(message)s",
            handlers=[
                logging.FileHandler(log_file, encoding="utf-8"),
                logging.StreamHandler()
            ]
        )
        self.log = logging.getLogger("GapFade")

        # Equity drawdown control state
        self._peak_equity = config.capital
        self._current_equity = config.capital
        self._withdrawn = 0.0
        self._load_equity_state()

    # ----------------------------------------------------------
    # CONNECTION (SKCOM)
    # ----------------------------------------------------------

    def connect(self):
        """Login to Capital Securities via SKCOM"""
        self.log.info("Connecting to Capital Securities (SKCOM)...")
        # Initialize quote library for real-time data
        self.quote_lib = comtypes.client.CreateObject(
            sk.SKQuoteLib, interface=sk.ISKQuoteLib)

        # Create COM objects
        self.m_pSKCenter = comtypes.client.CreateObject(
            sk.SKCenterLib, interface=sk.ISKCenterLib)
        self.m_pSKOrder = comtypes.client.CreateObject(
            sk.SKOrderLib, interface=sk.ISKOrderLib)
        self.m_pSKQuote = comtypes.client.CreateObject(
            sk.SKQuoteLib, interface=sk.ISKQuoteLib)
        self.m_pSKReply = comtypes.client.CreateObject(
            sk.SKReplyLib, interface=sk.ISKReplyLib)

        # Register ReplyLib event FIRST (required before login)
        # Report requests (GetRealBalanceReport and friends) answer ASYNCHRONOUSLY
        # through this callback. Truncating to 100 chars and not keeping the text
        # meant the account equity never made it into any report.
        class SKReplyLibEvent:
            def OnReplyMessage(self, bstrUserID, bstrMessages):
                self_ref = self
                text = str(bstrMessages or "")
                self_ref._replies.append({
                    "ts": datetime.now().isoformat(), "user": str(bstrUserID or ""),
                    "text": text})
                self_ref.log.info(f"  [Reply] {bstrUserID}: {text[:2000]}")
                return -1

            def OnNewData(self, bstrUserID, bstrData):
                # Report requests answer HERE, not in OnReplyMessage: one comma
                # separated row per call, field 1 is the market/report type
                # (TS/TA/TL/R20...). Verified against the official sample
                # PythonExampleV2/Reply/Reply.py:68.
                self_ref = self
                row = str(bstrData or "")
                self_ref._data.append({
                    "ts": datetime.now().isoformat(), "user": str(bstrUserID or ""),
                    "row": row})
                return -1

            def OnData(self, bstrUserID, bstrData):
                # Some report types push here instead of OnNewData. Capture both so
                # the first real session settles which one the host actually uses.
                self_ref = self
                self_ref._data.append({
                    "ts": datetime.now().isoformat(), "user": str(bstrUserID or ""),
                    "row": str(bstrData or "")})
                return -1

            def OnComplete(self, bstrUserID):
                self_ref = self
                self_ref._data.append({"ts": datetime.now().isoformat(),
                                       "user": str(bstrUserID or ""), "row": "<COMPLETE>"})
                return -1

        reply_event = SKReplyLibEvent()
        reply_event.log = self.log
        # The callback object is not the trader, so hand it the same list object
        # (same trick as .log above). Appends then land in self._replies too.
        reply_event._replies = self._replies
        reply_event._data = self._report_rows
        self._reply_handler = comtypes.client.GetEvents(
            self.m_pSKReply, reply_event)

        # Set production environment
        self.m_pSKCenter.SKCenterLib_SetAuthority(0)

        # Login
        nCode = self.m_pSKCenter.SKCenterLib_Login(
            self.config.cust_cert_id, self.config.password)
        msg = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)
        if nCode != 0:
            raise ConnectionError(f"Login failed: {msg}")
        self.log.info(f"Login OK: {msg}")

        # The reply host is a SEPARATE connection that must be opened explicitly
        # (official sample: PythonExampleV2/Reply/Reply.py:496). Without it every
        # report request returns SK_SUCCESS and then delivers nothing at all -
        # which is exactly what GetRealBalanceReport was doing.
        nCode = self.m_pSKReply.SKReplyLib_ConnectByID(self.user_id)
        self.log.info(f"  Reply host: "
                      f"{self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)}")

        # Connect to quote server (real-time stock data for scanning)
        nCode = self.quote_lib.SKQuoteLib_EnterMonitorLONG()
        if nCode == 0:
            self.log.info("Quote server connected. Real-time data ready.")
        else:
            msg2 = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)
            self.log.warning(f"Quote server failed: {msg2}")
        self._logged_in = True

        # Initialize order system
        self.m_pSKOrder.SKOrderLib_Initialize()

        # Read certificate (required for placing orders)
        nCert = self.m_pSKOrder.ReadCertByID(self.config.cust_cert_id)
        if nCert != 0:
            self.log.warning(f"ReadCertByID returned {nCert}, orders may fail")
        else:
            self.log.info("Certificate verified OK")

        # Register OrderLib events. The names below are the REAL ones, taken
        # from the official sample's SKOrderLibEvent
        # (PythonExample/order_service/Order.py:494-560). The previous handlers
        # were called OnOrderResult / OnFill / OnCancel - none of those exist.
        # comtypes binds handlers by name, so a wrong name is never called and
        # never raises: across every log on this machine OnAccount fired 36 times
        # while OnOrderResult / OnFill / OnCancel fired 0 times, including the
        # 2026-10-26 session where six orders were accepted and got smart keys.
        # There is no fill event at all. A smart day-trade order lives on the
        # broker's server; its state is pulled with GetTSSmartStrategyReport and
        # arrives through OnTSSmartStrategyReport.
        def make_order_event(trader_ref):
            class OLE:
                def OnAccount(self_inner, *args):
                    try:
                        data = args[1] if len(args) > 1 else str(args)
                        parts = data.split(",")
                        if len(parts) >= 4 and parts[0] == "TS":
                            branch = parts[1]
                            acct_num = parts[3]
                            full = f"{branch}{acct_num}"
                            trader_ref.log.info(f"  [Account detected] {full}")
                            if not trader_ref.account:
                                trader_ref.account = full
                    except Exception as e:
                        trader_ref.log.warning(f"  [OnAccount] parse error: {e}")
                    return -1

                def OnAsyncOrder(self_inner, nThreadID, nCode, bstrMessage):
                    # The real asynchronous order result. With bAsyncOrder=False
                    # we already get the ack synchronously, so this is a second
                    # witness rather than the primary path.
                    raw = f"thread={nThreadID} code={nCode} msg={bstrMessage}"
                    trader_ref.log.info(f"  [AsyncOrder] {raw}")
                    trader_ref._note_ack(raw)
                    return -1

                def OnTSSmartStrategyReport(self_inner, bstrData):
                    # Where a day-trade smart order reports its state.
                    row = str(bstrData or "")
                    trader_ref._smart_reports.append(
                        {"ts": datetime.now().isoformat(), "row": row})
                    trader_ref.log.info(f"  [SMART REPORT] {row[:500]}")
                    return -1

                def OnRealBalanceReport(self_inner, bstrData):
                    # GetRealBalanceReport answers HERE, on the OrderLib events -
                    # not on the Reply channel. Waiting on OnReplyMessage/OnNewData
                    # is why the balance "never arrived within 6s" and was written
                    # off as a session-hours restriction.
                    text = str(bstrData or "")
                    trader_ref._balance_reports.append(
                        {"ts": datetime.now().isoformat(), "text": text})
                    trader_ref.log.info(f"  [BALANCE] {text[:2000]}")
                    return -1

                def OnStopLossReport(self_inner, bstrData):
                    trader_ref.log.info(f"  [STOPLOSS REPORT] {str(bstrData)[:500]}")
                    return -1
            return OLE()

        order_event = make_order_event(self)
        order_event._smart_reports = self._smart_reports
        order_event._balance_reports = self._balance_reports
        self._order_handler = comtypes.client.GetEvents(self.m_pSKOrder, order_event)

        # Get trading account
        self.m_pSKOrder.GetUserAccount()
        pump_messages(2)  # OnAccount is delivered only while pumping

        if not self.account:
            # Try to get account directly
            self.log.warning("Account not received via callback, trying direct query...")
            # The account should be in format: brokerID + accountNo
            self.account = "913R0438724"  # 北高雄

        self.log.info(f"Account: {self.account}")

        # Connect Yahoo for quotes
        if self.yahoo.connect():
            self.log.info("  Yahoo Finance connected (quotes ready)")
        else:
            self.log.warning("  Yahoo Finance connection failed, will retry on use")

        self.log.info("Connected. Ready to trade.")

    def disconnect(self):
        if self._logged_in:
            self.log.info("Disconnected.")
            self._logged_in = False

    # ----------------------------------------------------------
    # QUOTE: Get current price via SKQuoteLib
    # ----------------------------------------------------------

    def get_price(self, stock_no: str) -> float:
        """Current price. Same batched path the monitor uses."""
        return self._fetch_prices([stock_no]).get(stock_no, 0.0)

    def subscribe_quotes(self, stock_nos: list[str]):
        """No-op: Fugle quote() is on-demand"""
        pass

    # ----------------------------------------------------------
    # ORDER: Place stock order via SKOrderLib
    # ----------------------------------------------------------

    def send_order(self, stock_no: str, buy_sell: int, flag: int,
                   price: float, qty: int, trade_type: int = 0) -> tuple:
        """
        Place a stock order.
        buy_sell: 0=Buy, 1=Sell
        flag: 0=現股, 2=融券(放空)
        price: limit price
        qty: number of shares
        trade_type: 0=ROD, 1=IOC, 2=FOK
        Returns (message, code)
        """
        pOrder = sk.STOCKORDER()
        pOrder.bstrFullAccount = self.account
        pOrder.bstrStockNo = stock_no
        pOrder.sPrime = 0          # 上市上櫃
        pOrder.sPeriod = 0         # 盤中
        pOrder.sFlag = flag        # 0=現股, 2=融券
        pOrder.sBuySell = buy_sell # 0=買進, 1=賣出
        pOrder.bstrPrice = str(price)
        pOrder.nQty = qty
        pOrder.nTradeType = trade_type
        pOrder.nSpecialTradeType = 2  # 限價

        bstrMessage, nCode = self.m_pSKOrder.SendStockOrder(
            self.user_id, False, pOrder)
        return bstrMessage, nCode

    # ----------------------------------------------------------
    # STEP 1: 9:00 SCAN (Fugle API for bulk speed)
    # ----------------------------------------------------------

    def _calc_market_drawdown(self) -> float:
        """Calculate 20-day market drawdown from 0050."""
        try:
            import yfinance as yf
            idx = yf.Ticker("0050.TW")
            hist = idx.history(period="1mo")
            if len(hist) < 10:
                return 0.0
            current = hist['Close'].iloc[-1]
            rolling_max = hist['Close'].max()
            dd = (current - rolling_max) / rolling_max
            self.log.info(f"  Market drawdown: {dd*100:.1f}%")
            return dd
        except Exception as e:
            self.log.warning(f"  Market drawdown calc failed: {e}")
            return 0.0

    def _retry_benchmark_gap(self, deadline_s: float = 25.0, interval_s: float = 2.0,
                             until_clock: str | None = None):
        """Re-poll the benchmark (0050) open until it prints or the deadline.

        Only called when the batch scan did not get 0050's open, which happens when
        0050's first trade lags past the scan. Returns the opening gap, or None.
        With until_clock set (delayed mode) the deadline is that wall-clock time so we
        can wait for a genuinely late 0050 open (09:0x) and trade on its real open;
        otherwise the deadline is now + deadline_s (old, short, skip-the-day mode)."""
        code = str(self.config.benchmark_no)
        if until_clock:
            try:
                hh, mm, ss = (int(x) for x in until_clock.split(":"))
                tgt = datetime.now().replace(hour=hh, minute=mm, second=ss, microsecond=0)
                deadline_s = max(0.0, (tgt - datetime.now()).total_seconds())
            except Exception:
                pass
        end = time.time() + max(0.0, deadline_s)
        while True:
            try:
                rows, _ = self._batch_scan([code])
                for it in rows:
                    if str(it.get("c")) != code:
                        continue
                    o = it.get("o", "-"); y = it.get("y", "-")
                    if o in ("-", "", None) or y in ("-", "", None):
                        continue
                    try:
                        op = float(o); pc = float(y)
                    except (ValueError, TypeError):
                        continue
                    if op > 0 and pc > 0:
                        g = (op - pc) / pc
                        self.benchmark_gap = g
                        self.log.info(f"  Benchmark {code} open recovered on retry: {g*100:+.2f}%")
                        return g
            except Exception as exc:
                self.log.warning(f"  benchmark retry scan error: {exc}")
            if time.time() >= end:
                return None
            time.sleep(interval_s)

    def scan_signals(self) -> list[Signal]:
        """9:00 scan all stocks via TWSE public API (~5 seconds, free, no auth)."""

        self.log.info("=" * 60)
        self.log.info("STEP 1: Scanning signals (TWSE API)...")

        # Load restricted stocks
        self.restricted_stocks = get_restricted_stocks()
        self.borrowable_stocks, self._borrow_asof = get_borrowable_stocks()
        if self.borrowable_stocks is not None:
            self.log.info(f"  Borrowable (T-1 lending quota, as-of {self._borrow_asof}): "
                          f"{len(self.borrowable_stocks)} codes")
        else:
            self.log.warning(f"  LENDING QUOTA UNAVAILABLE ({self._borrow_asof}) "
                             f"- SHORT leg unverified, no filter applied")
        if self.restricted_stocks:
            self.log.info(f"  Loaded {len(self.restricted_stocks)} restricted stocks")

        # Load stock list
        stock_list = self._load_stock_list()
        self.log.info(f"  Stock universe: {len(stock_list)} codes")

        # The turnover floor needs the T-1 panel. It used to be loaded only
        # inside _score_signals, i.e. after the scan - so in live the floor at
        # line ~768 always fell back to the volume x open proxy and never saw
        # the real T-1 turnover the backtest used. Load it here instead.
        self._load_reference_panels()

        # Pre-open trim. Every filter below is decided by T-1 data, so a code
        # that fails one here can never become a signal - fetching its opening
        # price at 09:00 is pure waste. Measured 2026-10-26 against 124,596
        # historical trades: 98.6 pct of them already pass these filters, and
        # the 1.4 pct that do not are all prev_close < 30, which the live
        # config excludes anyway. Cutting first is behaviour-preserving.
        # (Tried and rejected: restricting to names that signalled in the last
        # 30 days - 737 codes, but that only covers 54.9 pct of trades.)
        stock_list = self._preopen_trim(stock_list)
        self.log.info(f"  Query list after pre-open filters: {len(stock_list)} codes")

        # TWSE API batch scan
        t0 = time.time()
        self.exec_stats["t_scan"] = t0
        self.exec_stats.setdefault("t_open", t0)
        raw_data, scan_source = self._batch_scan(stock_list)
        scan_time = time.time() - t0
        self.log.info(f"  Scan via {scan_source}: {len(raw_data)} quotes in {scan_time:.1f}s")

        # Coverage check. The model was trained on both markets, so a feed that
        # silently drops 上櫃 would be a train/serve mismatch worth ~2.6x CAGR
        # (measured: 44.6 pct of signals are 上櫃). Fail loudly instead.
        seen = {str(it.get("c")) for it in raw_data if it.get("n")}
        missing = [c for c in stock_list if c not in seen]
        tpex_seen = sum(1 for it in raw_data if it.get("x") == "TPEx")
        self.exec_stats["universe"] = len(stock_list)
        self.exec_stats["quoted"] = len(seen)
        self.exec_stats["unquoted"] = len(missing)
        self.exec_stats["tpex_quoted"] = tpex_seen
        if missing:
            self.log.warning(
                f"  COVERAGE: {len(missing)}/{len(stock_list)} codes returned no quote "
                f"({len(missing)/len(stock_list)*100:.0f}%). "
                f"Sample: {','.join(missing[:8])}")
        else:
            self.log.info(f"  COVERAGE: full universe answered "
                          f"(TPEx rows in feed: {tpex_seen})")
        self.exec_stats["scan_seconds"] = scan_time

        # Process: filter + gap detection
        total_valid = 0
        candidates = []
        self._nb_reject = 0
        self._gap_reject = 0
        self._dt_reject_detail = []
        self.market_gap = 0.0
        gaps_for_market = []

        for item in raw_data:
            try:
                stock_no = item.get("c", "")
                stock_name = item.get("n", "")
                o_str = item.get("o", "-")
                y_str = item.get("y", "-")
                v_str = item.get("v", "0")

                if o_str == "-" or y_str == "-":
                    continue
                open_price = float(o_str)
                prev_close = float(y_str)
                volume = int(float(v_str)) if v_str and v_str != "-" else 0

                if open_price <= 0 or prev_close <= 0:
                    continue

                total_valid += 1

                # Price filter (v13: prev_close >= 30, no upper cap)
                if prev_close < self.config.min_price:
                    continue

                # T-1 daily turnover filter (v13: prev_turnover >= 10M TWD)
                t1tv = self._t1_turnover.get(stock_no)
                if t1tv is None:
                    t1tv = volume * open_price  # proxy when panel unavailable
                if t1tv < self._min_turnover_floor():
                    continue

                # Skip restricted (處置股)
                if stock_no in self.restricted_stocks:
                    continue

                # Calculate gap
                raw_gap = (open_price - prev_close) / prev_close

                # v13 benchmark: 0050 opening gap (observable at 09:00)
                if stock_no == self.config.benchmark_no:
                    self.benchmark_gap = raw_gap
                # legacy fallback (7 large caps) - NOT the v13 definition
                if stock_no in ("2330", "2317", "2454", "2303", "6505", "3711", "2412"):
                    gaps_for_market.append(raw_gap)

                candidates.append({
                    "symbol": stock_no,
                    "name": stock_name,
                    "openPrice": open_price,
                    "previousClose": prev_close,
                    "raw_gap": raw_gap,
                    "prev_turnover": float(t1tv),
                })
            except (ValueError, TypeError):
                continue

        # Market gap = 0050 opening gap (v13 def). 0050 is a TAIEX-tracking ETF:
        # its opening price is fixed at the 09:00 auction, but the realtime feed
        # only fills the "open" field when 0050's first trade prints, which for an
        # ETF can lag to 09:0x. There is NO faithful substitute for 0050's open:
        # measured on 2023-05..now (879 days) the TAIEX index open (Yahoo ^TWII)
        # systematically UNDER-states the gap vs 0050 (0050 gaps run ~1.5-2x larger;
        # median |diff| 0.27%, p95 1.5%, 56% of near-threshold selection flips), and
        # a cross-sectional basket is biased +0.13..0.37% (50-90% flips). Trading on
        # either would change performance. So:
        #   1) 0050 open (exact v13 def) when available;
        #   2) a bounded re-poll of 0050 (covers the seconds-late case);
        #   3) otherwise SKIP trading today rather than trade on a wrong market gap.
        bg = getattr(self, "benchmark_gap", None)
        if bg is None:
            if getattr(self.config, "enable_benchmark_delay", False):
                self.log.info("  0050 open not visible yet -> DELAYED MODE: re-polling "
                              "until %s for its real open (enter 1 bar later)"
                              % getattr(self.config, "benchmark_delay_until", "09:02:30"))
                self.exec_stats["benchmark_delay_triggered"] = True
                self.exec_stats["benchmark_delay_until"] = str(
                    getattr(self.config, "benchmark_delay_until", "09:02:30"))
                bg = self._retry_benchmark_gap(
                    interval_s=float(getattr(self.config, "benchmark_poll_interval", 2.0)),
                    until_clock=str(getattr(self.config, "benchmark_delay_until", "09:02:30")))
            else:
                bg = self._retry_benchmark_gap()
        if bg is not None:
            self.market_gap = bg
            if self.exec_stats.get("benchmark_delay_triggered"):
                _to = self.exec_stats.get("t_open")
                self.exec_stats["benchmark_delay_recovered_at_s"] = (
                    round(time.time() - _to, 1) if _to else None)
                self.exec_stats["benchmark_delay_gap_pct"] = round(bg * 100, 3)
            self.log.info(f"  Market gap (0050 open, v13 def): {self.market_gap*100:+.2f}%")
        else:
            self.market_gap = None
            if self.exec_stats.get("benchmark_delay_triggered"):
                self.exec_stats["benchmark_delay_failed"] = True
            self.log.error("  Market gap unavailable (0050 open not printed by the "
                           "retry deadline) -> SKIP trading today; no faithful proxy.")
            self.signals = []
            return self.signals

        # The broker's product-level day-trade permission, applied BEFORE any signal is
        # built: position weights are allocated over the signal set, so a name dropped
        # after weighting would silently change every other position. Normally the flags
        # were already read before 09:00 (_read_day_trade_flags_preopen); asking here
        # instead would put a quote-cache walk in front of every entry.
        _want_dt = {str(c["symbol"]) for c in candidates}
        if _want_dt and not self._day_trade_flags:
            # No pre-open read happened - started after the open, or the cache never
            # warmed. Ask once now, bounded, rather than skipping the gate.
            self.log.warning("  day-trade flags were not pre-read; asking now "
                             "(this delays entry by the cache walk)")
            self._day_trade_flags = self._read_day_trade_flags(list(_want_dt))
        # Coverage is counted over the CANDIDATES, not over the whole stock list the
        # pre-open read covered - "resolved 1,900/12" would read as a bug otherwise.
        _resolved_dt = len(_want_dt & {str(k) for k in self._day_trade_flags})
        self._day_trade_complete = bool(_want_dt) and _resolved_dt == len(_want_dt)
        self.exec_stats["day_trade_flags"] = self._day_trade_flags
        self.exec_stats["day_trade_coverage"] = [_resolved_dt, len(_want_dt)]
        self.exec_stats["day_trade_enforced"] = bool(self._day_trade_complete)
        self._dt_dead = set()
        if _want_dt and not self._day_trade_complete:
            self.log.warning(
                f"  DAY-TRADE PERMISSION PARTIAL: resolved {_resolved_dt}"
                f"/{len(_want_dt)} candidate codes. Unknown is NOT 'allowed', so the "
                f"broker gate is not applied and the narrower fallback takes over.")
            self._dt_dead = _daytrade_dead_recent(datetime.now())
        self.exec_stats["day_trade_rule"] = (
            "broker nDayTrade" if self._day_trade_complete else
            (f"zero day-trade volume fallback ({len(self._dt_dead)} codes)" if self._dt_dead
             else "none - no day-trade filter applied"))
        self.log.info(f"  Day-trade rule in force: {self.exec_stats['day_trade_rule']}")

        # Filter by adjusted gap
        signals = []
        for c in candidates:
            adj_gap = c["raw_gap"] - self.market_gap

            direction = None
            if adj_gap >= self.config.gap_short_min:
                direction = Direction.SHORT
            elif adj_gap <= -self.config.gap_long_min:
                direction = Direction.LONG

            if direction is None:
                continue

            # The gap ceiling, per direction. Placed here, before the borrow and
            # day-trade checks, so the rejection is attributed to the gap and not to
            # whichever check happens to run second.
            cap = self.config.gap_cap(direction)
            if cap is not None and abs(adj_gap) > cap:
                self._gap_reject += 1
                continue

            # Only SHORT needs a stock borrow. LONG is 現股買 and must not be
            # filtered here - that was a bug: it dropped valid LONG signals.
            if direction == Direction.SHORT and self.borrowable_stocks is not None \
                    and c["symbol"] not in self.borrowable_stocks:
                self._nb_reject += 1
                continue

            # Which name may not be day traded, and why. The broker's product permission
            # is the authority when it answered; when it did not, the narrower exchange-
            # volume fallback runs instead, because no filter at all is the worse error.
            _why = (self._day_trade_block(direction, c["symbol"])
                    if self._day_trade_complete else
                    ("no day-trade volume in the last 20 sessions"
                     if c["symbol"] in self._dt_dead else None))
            if _why:
                self._dt_reject_detail.append(
                    (c["symbol"], str(getattr(direction, "value", direction)), _why))
                continue

            signals.append(Signal(
                symbol=c["symbol"], name=c["name"],
                direction=direction, open_price=c["openPrice"],
                prev_close=c["previousClose"], raw_gap=c["raw_gap"],
                adj_gap=adj_gap, prev_turnover=c.get("prev_turnover", 0.0),
            ))

        # Price limits + zt_dist + opening-lock flag (v13 excludes opening-locked)
        for sig in signals:
            lu, ld = calc_price_limits(sig.prev_close)
            sig.zhangting = lu
            sig.dieding = ld
            if sig.direction == Direction.SHORT:
                sig.zt_dist = (lu - sig.open_price) / sig.open_price
                sig.is_at_limit = sig.open_price >= lu - 1e-9
            else:
                sig.zt_dist = (sig.open_price - ld) / sig.open_price
                sig.is_at_limit = sig.open_price <= ld + 1e-9
        n_locked = sum(1 for s in signals if s.is_at_limit)
        self.log.info(f"  Opening-locked (excluded by v13): {n_locked}")
        if self.borrowable_stocks is None:
            self.log.warning("  SHORT leg NOT filtered for lending quota (see above)")
        else:
            self.log.info(f"  Rejected SHORT for no lending quota (T-1): {self._nb_reject}")
            self.log.info(
                f"  Rejected for |adj_gap| > SHORT {self.config.gap_max_short*100:.0f} pct / "
                f"LONG {self.config.gap_max_long*100:.0f} pct: {self._gap_reject}")
        self.exec_stats["day_trade_dropped"] = self._dt_reject_detail
        if self._dt_reject_detail:
            _sh = sum(1 for d in self._dt_reject_detail if d[1] == "SHORT")
            self.log.info(f"  Rejected by the broker's day-trade permission: "
                          f"{len(self._dt_reject_detail)} ({_sh} SHORT, "
                          f"{len(self._dt_reject_detail) - _sh} LONG)")


        # v13: model scoring + pred_q filter. NO top-N cap, NO gap-size ranking.
        self.signals = self._score_signals(signals)
        self.signals.sort(key=lambda x: -x.pred_q)

        self.log.info(f"  Scan done in {time.time()-t0:.1f}s ({total_valid} valid quotes)")
        self.log.info(f"  Raw gap signals {len(signals)} -> model-selected {len(self.signals)} "
                      f"(pred_q >= {self.config.pred_q_min}):")
        for sg in self.signals:
            self.log.info(
                f"    {sg.symbol} {sg.name:<8} {sg.direction.value:<5} "
                f"gap={sg.adj_gap*100:+.1f}% zt_dist={sg.zt_dist*100:4.1f}% "
                f"pred={sg.pred*100:+.2f}% q={sg.pred_q:.3f} q1={sg.q1:.3f} base={sg.base_pos*100:.0f}%")

        return self.signals

    # ----------------------------------------------------------
    # v13 MODEL SCORING (replaces Model B/C hand-scored regime)
    # ----------------------------------------------------------
    _v13_model = None
    _factor_row = None
    _t1_turnover: dict = {}

    def _load_v13_model(self):
        if self._v13_model is not None:
            return self._v13_model
        p = Path(self.config.model_path)
        if not p.exists():
            self.log.error(f"  v13 model missing: {p} -> no signals today")
            return None
        import pickle as _pk
        self._v13_model = _pk.load(open(p, "rb"))
        self.log.info(f"  v13 model loaded: trained through {self._v13_model['train_end']}, "
                      f"pool={len(self._v13_model['pool2'])}")
        return self._v13_model

    def _load_reference_panels(self):
        """Factor panel (already shifted to T-1) + T-1 turnover from the local store.

        Idempotent: scan_signals needs it before the pre-open trim, and
        _score_signals calls it again on the same run.
        """
        if getattr(self, "_panels_loaded", False):
            return
        self._panels_loaded = True
        self._factor_row = None
        self._factor_lag = None
        self._t1_turnover = {}
        try:
            import v13_factors as VF
            # tiny latest-row cache (~200KB) instead of the 1.7GB panel -> 9:00 safe
            row, tvrow, d = VF.latest()
            self._factor_row = row
            if tvrow is not None:
                self._t1_turnover = {str(k): float(v) for k, v in tvrow.dropna().items()}
            lag = (pd.Timestamp(datetime.now().date()) - pd.Timestamp(d)).days
            self._factor_lag = lag
            self.log.info(f"  Factor panel as-of {d} (lag {lag}d), turnover keys {len(self._t1_turnover)}")
            if lag > self.config.max_factor_lag_days:
                # The backtest never saw a value for these dates - the panel did
                # not cover them, so those rows were scored with NaN and
                # HistGradientBoosting routed them to its missing-value branch.
                # Substituting a frozen snapshot would make live diverge from the
                # backtest, and the measured sensitivity is asymmetric: dropping
                # all panel factors costs SHORT +2.4 pct RMSE but LONG +26.5 pct.
                # Match the backtest, and say so out loud.
                self.log.warning(
                    f"  FACTOR PANEL STALE by {lag}d (> {self.config.max_factor_lag_days}d). "
                    f"Feeding NaN factors, which is how the backtest scored these dates. "
                    f"Measured cost (same engine, only panel cols removed): 2023-25 segment "
                    f"1692% -> 260%. Run `python v13_factors.py --refresh` - it does work "
                    f"(finlab VIP), and is_vip()=False is a red herring under legacy token "
                    f"login. See LIVE_READINESS.md sec.7.")
                self._factor_row = None

        except Exception as e:
            self.log.warning(f"  Factor panel unavailable ({e}) -> model uses NaN factors")

    def _signal_history(self) -> dict:
        """{symbol: [iso dates]} of raw gap signals, for stock_signals_30d / had_signal_yesterday."""
        p = Path(self.config.log_dir) / "signal_history.json"
        if p.exists():
            try:
                import json as _j
                return _j.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def _record_signal_history(self, signals):
        p = Path(self.config.log_dir) / "signal_history.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        hist = self._signal_history()
        today = datetime.now().strftime("%Y-%m-%d")
        for sig in signals:
            hist.setdefault(sig.symbol, [])
            if today not in hist[sig.symbol]:
                hist[sig.symbol].append(today)
            hist[sig.symbol] = hist[sig.symbol][-120:]
        import json as _j
        p.write_text(_j.dumps(hist), encoding="utf-8")

    def _hist_counts(self) -> dict:
        hist = self._signal_history()
        today = pd.Timestamp(datetime.now().date())
        out = {}
        for sym, ds in hist.items():
            dd = pd.to_datetime(pd.Series(ds))
            gap_days = (today - dd).dt.days
            c30 = int((gap_days <= 30).sum())
            hy = int(gap_days.min() == 1) if len(gap_days) else 0
            out[sym] = (c30, hy)
        return out

    def _trail_state_path(self) -> Path:
        return Path(self.config.log_dir) / "trail30_state.json"

    def _trail30(self, direction: str) -> float:
        """Trailing-30-trade realised PnL by direction (k_trail input).
        Seeded from the model export, updated from live results each day."""
        import json as _j
        p = self._trail_state_path()
        if p.exists():
            try:
                st = _j.loads(p.read_text(encoding="utf-8"))
                vals = st.get(direction, [])
                if len(vals) >= 10:
                    return float(sum(vals[-30:]) / len(vals[-30:]))
            except Exception:
                pass
        m = self._v13_model
        if m:
            return float(m["trailing30"].get(direction, 0.0))
        return 0.0

    def _update_trail30(self, trades: list):
        """Append today's realised per-trade PnL to the rolling state."""
        import json as _j
        if not trades:
            return
        p = self._trail_state_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        st = {}
        if p.exists():
            try:
                st = _j.loads(p.read_text(encoding="utf-8"))
            except Exception:
                st = {}
        for direction, pnl in trades:
            st.setdefault(direction, []).append(float(pnl))
            st[direction] = st[direction][-60:]
        p.write_text(_j.dumps(st), encoding="utf-8")
        self.log.info(f"  trail30 updated: " + " ".join(
            f"{k}={sum(v[-30:])/len(v[-30:])*100:+.2f}%(n={len(v[-30:])})" for k, v in st.items()))

    @staticmethod
    def _quantile(pool: np.ndarray, vals: np.ndarray) -> np.ndarray:
        p = np.sort(np.asarray(pool, dtype=float))
        return np.searchsorted(p, np.asarray(vals, dtype=float), side="left") / len(p)

    def _score_signals(self, signals: list) -> list:
        """Run the two-pass walk-forward model, attach pred/q1/base_pos, drop pred_q < min."""
        import numpy as _np
        m = self._load_v13_model()
        if m is None or not signals:
            return []
        self._load_reference_panels()
        fac = self._factor_row
        mf = getattr(self, "_market_features", {})
        hc = self._hist_counts()
        today = datetime.now()
        rows = []
        for sig in signals:
            c30, hy = hc.get(sig.symbol, (0, 0))
            r = {
                "adj_gap": sig.adj_gap, "abs_gap": abs(sig.adj_gap), "zt_dist": sig.zt_dist,
                "market_ret": self.market_gap,
                "mkt_vol_5d": mf.get("vol_5d", 0.0), "mkt_drawdown": mf.get("drawdown", 0.0),
                "prev3_market_ret": mf.get("ret_3d", 0.0), "consec_down_days": mf.get("consec_down", 0),
                "signals_today": len(signals), "stock_signals_30d": c30, "had_signal_yesterday": hy,
                "month": today.month, "weekday": today.weekday(), "price": sig.prev_close,
            }
            if fac is not None and sig.symbol in fac.index:
                for c in fac.columns:
                    if c == "price":
                        continue
                    v = fac.loc[sig.symbol, c]
                    r[c] = float(v) if pd.notna(v) else _np.nan
            rows.append(r)
        X = pd.DataFrame(rows)
        # A column can be absent when the panel has no row for a candidate. The
        # models take NaN natively, so materialise the column rather than letting
        # X.loc[..., e["cols"]] raise KeyError on the whole batch.
        need = sorted({c for e in list(m["prod_models"].values()) + list(m["prod_models2"].values())
                       for c in e["cols"]})
        X = X.reindex(columns=list(X.columns) + [c for c in need if c not in X.columns])
        pr1 = _np.full(len(X), _np.nan); pr2 = _np.full(len(X), _np.nan)
        dirs = _np.array([s.direction.value for s in signals])
        for direc in ("SHORT", "LONG"):
            mask = dirs == direc
            if not mask.any():
                continue
            for key, target in (("prod_models", 1), ("prod_models2", 2)):
                e = m[key][direc]
                XX = X.loc[mask, e["cols"]].apply(pd.to_numeric, errors="coerce").values
                pv = e["model"].predict(XX)
                if target == 1:
                    pr1[mask] = pv
                else:
                    pr2[mask] = pv
        q1 = self._quantile(m["pool1"], _np.nan_to_num(pr1, nan=0.0))
        q2 = self._quantile(m["pool2"], _np.nan_to_num(pr2, nan=0.0))
        lad = _np.asarray(m["ladder"], dtype=float); cuts = list(m["cuts"])
        keep = []
        for i, sig in enumerate(signals):
            sig.pred = float(pr2[i]) if _np.isfinite(pr2[i]) else 0.0
            sig.q1 = float(q1[i]); sig.pred_q = float(q2[i])
            b = int(_np.searchsorted(_np.asarray(cuts), sig.pred_q, side="right")) - 1
            sig.base_pos = float(lad[max(0, min(b, len(lad) - 1))])
            sig._tp_pct = m["tp_high"] if sig.q1 >= m["q1_tp_threshold"] else m["tp_low"]
            sig._trail30 = m["trailing30"].get(sig.direction.value, 0.0)
            if sig.pred_q < self.config.pred_q_min:
                continue
            keep.append(sig)
        self._record_signal_history(signals)
        self.log.info(f"  Model scored {len(signals)} candidates -> kept {len(keep)}; "
                      f"TP20 share {sum(1 for k in keep if k._tp_pct >= 0.2)/max(1,len(keep))*100:.0f}%")
        return keep

    def _load_stock_list(self) -> list[str]:
        """Load stock codes from valid_stocks.txt."""
        path = self.config.stock_list_path
        if not path.exists():
            self.log.warning(f"  Stock list not found: {path}")
            path = path.parent / "all_stocks.txt"
        with open(path, "r", encoding="utf-8") as f:
            return [line.strip() for line in f if line.strip()]

    def _preopen_trim(self, stock_list: list[str]) -> list[str]:
        """Drop codes that cannot pass the scan filters, before asking for prices.

        Uses only information available before 09:00: T-1 turnover (already in
        self._t1_turnover) and today's disposal list (already in
        self.restricted_stocks). The price filter stays in scan_signals because
        prev_close only arrives with the quote.
        """
        keep = []
        dropped = {"turnover": 0, "disposal": 0, "no_turnover_data": 0}
        for code in stock_list:
            if code in self.restricted_stocks:
                dropped["disposal"] += 1
                continue
            t1tv = self._t1_turnover.get(code)
            if t1tv is None:
                # No panel row: keep it, scan_signals falls back to a
                # volume x price proxy and decides there. Dropping it would be
                # a stricter rule than the backtest applies.
                dropped["no_turnover_data"] += 1
                keep.append(code)
                continue
            if t1tv < self._min_turnover_floor():
                dropped["turnover"] += 1
                continue
            keep.append(code)
        self.log.info(
            f"  Pre-open trim: dropped {dropped['turnover']} below turnover floor, "
            f"{dropped['disposal']} disposal, kept {len(keep)} "
            f"({dropped['no_turnover_data']} without panel data, decided at scan)")
        return keep

    def _fugle_session(self) -> requests.Session:
        """Cached session so repeated quote polls reuse one TLS connection."""
        sess = getattr(self, "_fugle_sess", None)
        if sess is None:
            sess = requests.Session()
            sess.headers.update({"X-API-KEY": self.config.fugle_api_key})
            self._fugle_sess = sess
        return sess

    def _fetch_prices(self, codes: list[str]) -> dict[str, float]:
        """Last price for many symbols in ONE request.

        Measured 2026-10-26: 22 symbols = 0.47s batched vs 11.23s one-by-one.
        The SL/TP monitor used to poll each position separately, so 22 open
        positions left an 11s blind spot between two checks - longer than it
        takes a gap stock to run through its stop.
        """
        out = {}
        uniq = [c for c in dict.fromkeys(codes) if c]
        if not uniq:
            return out
        session = self._fugle_session()
        size = max(1, self.config.fugle_batch_size)
        for i in range(0, len(uniq), size):
            batch = uniq[i:i + size]
            try:
                r = session.get(self.config.fugle_batch_url,
                                params={"symbol": ",".join(batch)}, timeout=10)
                if r.status_code != 200:
                    self.log.warning(f"  Fugle price batch {r.status_code}: "
                                     f"{r.text[:100]}")
                    continue
                rows = r.json()
            except Exception as exc:
                self.log.warning(f"  Fugle price batch error: {exc}")
                continue
            for q in rows:
                try:
                    price = float(q.get("lastPrice") or 0)
                except (TypeError, ValueError):
                    continue
                if price > 0:
                    out[str(q.get("symbol", ""))] = price
        return out

    def _fetch_book(self, codes: list[str]) -> dict[str, dict]:
        """Best bid / best ask / last for the symbols we are about to enter.

        `_fetch_prices` keeps lastPrice and throws the book away. That is right for
        the SL/TP monitor and wrong for pricing an entry: a LIMIT at lastPrice is a
        coin flip, and the C arm is what a coin flip costs. The same endpoint returns
        bids/asks (verified 2026-11-01 after hours, 5 levels each), so the entry can
        be placed at the touch and actually trade. Best is taken by value, not by
        position, so it does not depend on how the feed orders the levels.
        """
        out = {}
        uniq = [c for c in dict.fromkeys(codes) if c]
        if not uniq:
            return out
        session = self._fugle_session()
        size = max(1, self.config.fugle_batch_size)
        for i in range(0, len(uniq), size):
            batch = uniq[i:i + size]
            try:
                r = session.get(self.config.fugle_batch_url,
                                params={"symbol": ",".join(batch)}, timeout=10)
                if r.status_code != 200:
                    self.log.warning(f"  Fugle book batch {r.status_code}: "
                                     f"{r.text[:100]}")
                    continue
                rows = r.json()
            except Exception as exc:
                self.log.warning(f"  Fugle book batch error: {exc}")
                continue
            for q in rows if isinstance(rows, list) else []:
                sym = str(q.get("symbol", ""))
                if not sym:
                    continue

                def lvl(levels, want_max):
                    try:
                        vals = [float(x.get("price") or 0) for x in (levels or [])]
                    except (TypeError, ValueError, AttributeError):
                        return 0.0
                    vals = [v for v in vals if v > 0]
                    if not vals:
                        return 0.0
                    return max(vals) if want_max else min(vals)

                try:
                    last = float(q.get("lastPrice") or 0)
                except (TypeError, ValueError):
                    last = 0.0
                out[sym] = {"last": last, "bid": lvl(q.get("bids"), True),
                            "ask": lvl(q.get("asks"), False), "ts": time.time()}
        return out

    def _effective_budget(self, equity: float) -> float:
        """Today's notional ceiling: own cash, and never more than the broker's line.

        Two ceilings, take the smaller. The first is the multiple the strategy runs
        at (1.00 = no financing, so own cash). The second is account_limit, which is
        an ABSOLUTE amount granted by the broker and does not compound with the
        account. Below the line own cash binds, so a loss shrinks the book with it;
        above the line the broker's line binds and the effective multiple falls
        toward zero as equity grows - which is a property of the account, not of the
        strategy. Measured 2026-11-01: the line is 4.5M with no financing, so at
        4.5M of equity the two are equal and nothing is borrowed.
        """
        line = float(getattr(self.config, "account_limit", 0.0) or 0.0)
        mult = float(self.config.max_total_exposure)
        ceiling = equity * mult
        return min(ceiling, line) if line > 0 else ceiling

    def _entry_from_quote(self, sig, quotes: dict) -> tuple:
        """A price the ticket can actually trade at, or why there is none.

        Buy at the best ask, sell at the best bid - that is the marketable limit,
        and it is what the backtest's half-spread charge stands for. The result is
        snapped to a valid tick and kept inside the day's price limits. The cost
        against the open is recorded per order so the measured ENTRY_COST table can
        be checked against what the book really offered, instead of assumed.
        """
        q = quotes.get(sig.symbol) or {}
        last = float(q.get("last") or 0)
        bid = float(q.get("bid") or 0)
        ask = float(q.get("ask") or 0)
        long_side = sig.direction == Direction.LONG
        touch = ask if long_side else bid
        if touch > 0:
            price, src = touch, "touch"
        elif last > 0:
            tick = get_tick_size(last) * max(1, int(self.config.entry_fallback_ticks))
            price = round(last + tick, 2) if long_side else round(last - tick, 2)
            src = "last_crossed"
        else:
            return 0.0, "no quote", 0.0
        price = snap_to_valid_price(price)
        up, down = calc_price_limits(sig.prev_close)
        if price <= 0 or price > up or price < down:
            return 0.0, f"price {price} outside limits {down}/{up}", 0.0
        raw = ((price - sig.open_price) / sig.open_price) if sig.open_price else 0.0
        adverse = raw if long_side else -raw
        sig._entry_src = src
        sig._entry_vs_open = adverse * 100
        self.exec_stats.setdefault("entry_cost_vs_open", []).append(
            {"symbol": sig.symbol, "direction": sig.direction.value,
             "open": sig.open_price, "last": last, "bid": bid, "ask": ask,
             "entry": price, "source": src, "adverse_pct": adverse * 100})
        return price, "", adverse * 100

    def _hold_until_entry_time(self) -> bool:
        """Wait until 09:00:00 + entry_delay_sec before pricing any entry.

        Records what was asked for and whether it was actually applied, same
        discipline as _hold_until_open_plus_delay: a process started after the open
        cannot price at +60s, and the log has to say so instead of letting the
        entry prices be read as the +60s prices.
        """
        delay = float(getattr(self.config, "entry_delay_sec", 0.0) or 0.0)
        self.exec_stats["entry_delay_sec"] = delay
        t_open = self.exec_stats.get("t_open")
        if not t_open:
            # The delay is defined against 09:00:00. A mode that never recorded one
            # (now/sim) has nothing to be late or early relative to, and sleeping the
            # delay anyway would only make the dev loop slower while implying a timing
            # that was never measured.
            self.exec_stats["entry_delay_applied"] = False
            self.log.info("  entry delay not applicable - this session has no "
                          "09:00:00 anchor; pricing from the live book immediately")
            return False
        target = t_open + delay
        now = time.time()
        if now >= target:
            self.exec_stats["entry_delay_applied"] = False
            self.log.warning(
                f"  entry delay {delay:.0f}s NOT applied - already "
                f"{now - t_open:.1f}s past 09:00:00. The entry prices below belong "
                f"to that late start, not to +{delay:.0f}s.")
            return False
        self.log.info(f"  pricing entries at 09:00:00+{delay:.0f}s "
                      f"({target - now:.1f}s from now) - path B, the arm that was "
                      f"measured to work; LIVE_READINESS.md 11.27")
        time.sleep(target - now)
        self.exec_stats["entry_delay_applied"] = True
        return True

    def _fugle_batch_scan(self, stock_list: list[str]) -> list[dict]:
        """Batch-query Fugle `intraday/quotes?symbol=...` for the WHOLE market.

        Returns rows shaped like TWSE MIS `msgArray` entries (c/n/o/y/v) so the
        rest of scan_signals is source-agnostic. Unlike TWSE MIS this carries
        上櫃 (TPEx) as well as 上市, which is where ~43 pct of the model's
        signals come from.
        """
        session = requests.Session()
        session.headers.update({"X-API-KEY": self.config.fugle_api_key})

        def query_batch(codes):
            try:
                r = session.get(self.config.fugle_batch_url,
                                params={"symbol": ",".join(codes)}, timeout=20)
                if r.status_code != 200:
                    self.log.warning(f"  Fugle batch {r.status_code}: {r.text[:120]}")
                    return []
                return r.json()
            except Exception as exc:
                self.log.warning(f"  Fugle batch error: {exc}")
                return []

        size = self.config.fugle_batch_size
        batches = [stock_list[i:i+size] for i in range(0, len(stock_list), size)]
        rows = []
        for b in batches:                      # 4 requests for 3.3k codes; no
            for q in query_batch(b):          # parallelism -> no 429s
                vol = (q.get("total") or {}).get("tradeVolume") or 0
                rows.append({
                    "c": str(q.get("symbol", "")),
                    "n": q.get("name", "") or "",
                    "o": q.get("openPrice"),
                    "y": q.get("previousClose"),
                    "v": vol,
                    # The entry-timing curve needs the price we can read NOW,
                    # not the opening print. Fugle calls it closePrice; TWSE MIS
                    # already answers a native z, so both sources end up shaped
                    # the same for _wait_curve_record.
                    "z": q.get("closePrice"),
                    "x": q.get("exchange", ""),
                    # RISK1 needs both of these. `date` says which session the
                    # feed is on (it keeps answering with the last trading day
                    # when today is closed), and `openTime` is the exchange
                    # opening print in microseconds epoch - measured 2026-10-22
                    # 2330 openTime = 09:00:08.980736, i.e. the opening price
                    # of the most liquid stock in the market was not printable
                    # at 09:00:00.000. TWSE MIS has neither, so the fallback
                    # path reports 0 and says so.
                    "d": q.get("date", ""),
                    "ot": q.get("openTime") or 0,
                })
        return rows

    def _batch_scan(self, stock_list: list[str]) -> tuple[list[dict], str]:
        """Primary = Fugle (both markets). Fallback = TWSE MIS (上市 only)."""
        try:
            rows = self._fugle_batch_scan(stock_list)
            got = {r["c"] for r in rows if r.get("n")}
            if len(got) >= max(1, int(len(stock_list) * 0.6)):
                return rows, "Fugle (TWSE+TPEx)"
            self.log.warning(f"  Fugle answered only {len(got)}/{len(stock_list)} "
                             f"codes, falling back to TWSE MIS")
        except Exception as exc:
            self.log.warning(f"  Fugle scan failed ({exc}), falling back to TWSE MIS")
        return self._twse_batch_scan(stock_list), "TWSE MIS (上市 only)"

    def _twse_batch_scan(self, stock_list: list[str]) -> list[dict]:
        """Batch-query TWSE API. 100 codes/request, 15 parallel workers."""
        TWSE_API = "http://mis.twse.com.tw/stock/api/getStockInfo.jsp"
        BATCH_SIZE = 100
        MAX_WORKERS = 15

        session = requests.Session()
        session.headers.update({"User-Agent": "Mozilla/5.0"})
        adapter = requests.adapters.HTTPAdapter(pool_connections=25, pool_maxsize=25)
        session.mount("http://", adapter)

        def query_batch(codes, prefix="tse"):
            parts = [f"{prefix}_{c}.tw" for c in codes]
            ex_ch = "|".join(parts)
            url = f"{TWSE_API}?ex_ch={ex_ch}&_={int(time.time()*1000)}"
            try:
                r = session.get(url, timeout=8)
                if r.status_code != 200:
                    return []
                text = r.text.strip()
                idx = text.find("{")
                if idx < 0:
                    return []
                return json.loads(text[idx:]).get("msgArray", [])
            except Exception:
                return []

        batches = [stock_list[i:i+BATCH_SIZE] for i in range(0, len(stock_list), BATCH_SIZE)]
        all_raw = []
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = [executor.submit(query_batch, b) for b in batches]
            for f in as_completed(futures):
                all_raw.extend(f.result())

        # MIS answers 上櫃 only under the otc_ prefix (learned from
        # twjackysu/TWSEMCPServer). Without this the fallback silently returns
        # nothing for every TPEx code. Measured 2026-10-26: otc_ recovers
        # 1,403 of 1,775 TPEx codes; the other 372 are real tradeable stocks
        # MIS does not carry at all (1260 富味鄉, 1269 乾杯, 1293 利統, ...), which
        # is why Fugle stays the primary source.
        found = {str(it.get("c")) for it in all_raw if it.get("c")}
        missing = [c for c in stock_list if c not in found]
        if missing:
            otc_batches = [missing[i:i+BATCH_SIZE]
                           for i in range(0, len(missing), BATCH_SIZE)]
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
                futures = [executor.submit(query_batch, b, "otc") for b in otc_batches]
                for f in as_completed(futures):
                    all_raw.extend(f.result())

        return all_raw


    # ----------------------------------------------------------
    # STEP 2: 9:15 CONFIRM + AUTO ORDER
    # ----------------------------------------------------------

    def confirm_and_enter(self):
        """Enter all signals immediately. Skip stocks at daily price limit."""
        self.log.info("=" * 60)
        self.log.info("STEP 2: Placing orders at open...")

        total_exposure = 0
        orders_placed = 0

        skipped_at_limit = 0
        skipped_impact_capped = 0
        skipped_lot_coarse = 0
        skipped_order_cap = 0
        skipped_no_quote = 0
        skipped_s3 = 0

        ceiling = self._effective_budget(self._current_equity)
        by_equity = self._current_equity * self.config.max_total_exposure
        by_line = float(self.config.account_limit)
        # Which one binds is the answer to "can I still add a ticket today", so it
        # belongs in the log, not only in the close.
        self.log.info(
            f"  notional ceiling: {ceiling:,.0f} = min(淨值 x "
            f"{self.config.max_total_exposure:.2f} = {by_equity:,.0f}, "
            f"券商額度 {by_line:,.0f}) -> "
            f"{'自有資金' if by_equity <= ceiling + 1 else '券商額度'} 綁住；"
            f"需借款 {max(0.0, ceiling - self._current_equity):,.0f}")
        self.exec_stats["budget_ceiling"] = {
            "equity": self._current_equity, "ceiling": ceiling,
            "by_equity_multiple": by_equity, "by_account_limit": by_line,
            "binding": "own_cash" if by_equity <= ceiling + 1 else "account_limit",
            "borrowing": max(0.0, ceiling - self._current_equity)}

        quotes = {}
        if not self.config.entry_at_open:
            # Path B. One batched book read for the whole signal set, at the entry
            # time, before any sizing - sizing depends on the price, so the price has
            # to be settled first. Doing it here rather than per order keeps the wait
            # to one round trip (measured 0.47s for 22 symbols on the same call
            # shape) and makes every order in the book see the same market.
            self._hold_until_entry_time()
            t_read = time.time()
            quotes = self._fetch_book([s.symbol for s in self.signals])
            took = time.time() - t_read
            t_open = self.exec_stats.get("t_open") or time.time()
            after_open = time.time() - t_open
            self.exec_stats["entry_book_read"] = {
                "wanted": len(self.signals), "got": len(quotes),
                "sec": round(took, 3), "after_open_sec": round(after_open, 2)}
            self.log.info(
                f"  entry book: {len(quotes)}/{len(self.signals)} symbols in "
                f"{took:.2f}s, at {after_open:.1f}s after 09:00:00")

        for sig in self.signals:
            # Operational cap: signals are sorted by pred_q desc, so everything after the
            # cap is lower-ranked anyway. Stop instead of continuing to save API calls.
            if orders_placed >= self.config.max_orders_per_day:
                skipped_order_cap = len(self.signals) - orders_placed
                break
            if sig.is_at_limit:
                skipped_at_limit += 1
                continue

            # Which price the ticket is priced at. entry_at_open is the legacy C arm
            # and is kept only so a session can be compared against it.
            if self.config.entry_at_open:
                entry_price = sig.open_price
                sig._entry_src = "open"
                sig._entry_vs_open = 0.0
            else:
                entry_price, why, _vs_open = self._entry_from_quote(sig, quotes)
                if entry_price <= 0:
                    skipped_no_quote += 1
                    self.log.info(f"  {sig.symbol}: no entry price at "
                                  f"+{self.config.entry_delay_sec:.0f}s ({why}), SKIP")
                    continue

            # ===== eligibility gate: single source of truth = strategy_core.passes_gate =====
            # Path B (entry_at_open=False) is the production path and applies the full gate,
            # including the 09:01 S3 exhaustion check. Path C (legacy open-price arm) and
            # enable_s3_exhaustion=False have no 09:01 move to test, so they pass a price_dir
            # that clears the S3 term; the rest of the gate (pred_q/gap/zt) still applies.
            price_dir = ((entry_price - sig.open_price) / sig.open_price
                         if sig.open_price else 0.0)
            if self.config.entry_at_open or not self.config.enable_s3_exhaustion:
                price_dir = self.config.s3_max_vs_open - 1e-9
            _ok, _reason = SC.passes_gate_with_market(
                sig.direction.value, sig.pred_q, price_dir, sig.adj_gap, sig.zt_dist,
                self.market_gap)
            if not _ok:
                if _reason == "s3":
                    skipped_s3 += 1
                    self.log.info(
                        f"  {sig.symbol}: 09:01 {price_dir*100:+.2f}% vs open, "
                        f"not down > {self.config.s3_max_vs_open*100:.1f}% -> S3 SKIP")
                elif _reason == "zt":
                    self.log.info(f"  {sig.symbol}: zt_dist {sig.zt_dist*100:.1f}% < "
                                  f"{self.config.zt_min_dist*100:.1f}% -> ZT SKIP")
                elif _reason == "market_gap":
                    self.log.info(f"  {sig.symbol}: market gap {self.market_gap*100:+.2f}% "
                                  f"< {SC.MARKET_GAP_MIN*100:.1f}% -> MARKET SKIP (whole day)")
                else:
                    self.log.info(f"  {sig.symbol}: gate reject ({_reason}) -> SKIP")
                continue

            # ===== v13 sizing: base_pos x zt_mult x dd_scale x k_model x k_trail =====
            if sig.zt_dist < self.config.zt_bp1:
                zt_mult = self.config.zt_m1
            elif sig.zt_dist < self.config.zt_bp2:
                zt_mult = self.config.zt_m2
            else:
                zt_mult = 1.0

            peak = max(self._peak_equity, self._current_equity)
            dd = (self._current_equity - peak) / peak if peak > 0 else 0.0
            dd_scale = SC.brake_scale(dd)

            k_model = (min(2.0, max(0.0, 0.5 + sig.pred / self.config.k_model_scale))
                       if self.config.use_k_model else 1.0)
            t30 = self._trail30(sig.direction.value)
            k_trail = min(2.0, max(0.3, 0.5 + t30 / self.config.k_trail_scale))

            pos_pct = min(sig.base_pos * self.config.position_multiplier * zt_mult
                          * dd_scale * k_model * k_trail, self.config.pos_cap_pct)
            if pos_pct < self.config.min_pos_pct:
                self.log.info(f"  {sig.symbol}: pos {pos_pct*100:.2f}% < min "
                              f"{self.config.min_pos_pct*100:.1f}%, SKIP (cannot fill 1 zhang)")
                continue
            sig._pos_pct = pos_pct
            sig.tier = f"q{sig.pred_q:.2f}/zt{zt_mult:.1f}/dd{dd_scale:.2f}/km{k_model:.1f}/kt{k_trail:.1f}"

            budget = self._current_equity
            # R6 sizing (v13_sizing_lab.py, measured 2026-10-27): skip names whose
            # 1-lot value exceeds the cap, cap notional per trade, floor to lots.
            lot_value = entry_price * 1000
            dynamic_floor = self.config.max_lot_value_pct * budget
            if lot_value > dynamic_floor:
                self.log.info(f"  {sig.symbol}: 1 zhang = {lot_value:,.0f} > "
                              f"25% equity ({dynamic_floor:,.0f}), SKIP (lot too coarse)")
                skipped_lot_coarse += 1
                continue
            target_value = min(pos_pct * budget, self.config.max_per_trade_pct * budget)
            # Impact cap: one order may take at most 25 pct of the opening tape.
            # Replaces the old 5 x equity universe floor, which cut the trade
            # count instead of the order size.
            t1tv = float(getattr(sig, "prev_turnover", 0.0) or 0.0)
            fill_cap = self._open_fillable_cap(t1tv)
            if lot_value > fill_cap:
                self.log.info(f"  {sig.symbol}: 1 zhang {lot_value:,.0f} > "
                              f"25% of opening tape {fill_cap:,.0f} "
                              f"(T-1 {t1tv/1e6:.0f}M), SKIP")
                skipped_impact_capped += 1
                continue
            if target_value > fill_cap:
                self.log.info(f"  {sig.symbol}: notional {target_value:,.0f} capped to "
                              f"25% of opening tape {fill_cap:,.0f}")
                target_value = fill_cap
            shares = int(target_value / lot_value) * 1000
            if shares < 1000:
                self.log.info(f"  {sig.symbol}: < 1 zhang after sizing, SKIP")
                continue

            # Zero-margin hard cap: total notional <= equity (sequential, shrink to fit)
            room = self._effective_budget(budget) - total_exposure
            if room < shares * entry_price:
                shares = int(max(0.0, room) / (entry_price * 1000)) * 1000
                if shares < 1000:
                    self.log.info(f"  {sig.symbol}: exposure cap reached, SKIP")
                    continue
            actual_value = shares * entry_price
            total_exposure += actual_value

            # Set entry/SL/TP
            sig.entry_price = entry_price
            sig.shares = shares

            # Dynamic SL: min(4 pct, price_limit - 1 tick). Always reachable, never locked.
            sl_price, sl_pct, limit_bound = calc_effective_sl(
                entry_price, sig.prev_close, sig.direction,
                self.config.stop_loss_pct)
            sig._sl_pct = sl_pct  # store for Smart Trade
            # Only the limit-bound stops are affected. An ordinary 4% stop is a
            # price the market trades through, so it stays armed under both rules.
            sig._no_stop_leg = bool(
                not getattr(self.config, "use_stop_loss", True)
                or (limit_bound and getattr(self.config, "limit_lock_rule", "stop") == "hold"))
            sig.sl_price = 0.0 if sig._no_stop_leg else sl_price

            tp_pct = self._get_tp_pct(sig)
            if sig.direction == Direction.SHORT:
                sig.tp_price = snap_to_valid_price(entry_price * (1 - tp_pct))
            else:
                sig.tp_price = snap_to_valid_price(entry_price * (1 + tp_pct))
            sig._tp_pct = tp_pct

            limit_up, limit_down = calc_price_limits(sig.prev_close)
            self.log.info(
                f"  ENTER {sig.symbol} {sig.direction.value} "
                f"price={entry_price} [{getattr(sig, '_entry_src', 'open')}, "
                f"vs open {getattr(sig, '_entry_vs_open', 0.0):+.2f}%] "
                f"shares={shares} tier={sig.tier} "
                f"SL={'none(limit-bound)' if getattr(sig, '_no_stop_leg', False) else str(sig.sl_price) + '(' + format(getattr(sig, '_sl_pct', 0)*100, '.1f') + '%)'} "
                f"TP={sig.tp_price}({getattr(sig, '_tp_pct', 0)*100:.0f}%) | limit={limit_up}/{limit_down}")

            # Place order
            self._place_entry_order(sig)
            orders_placed += 1

        self.exec_stats["t_submit_last"] = time.time()
        if skipped_no_quote:
            self.log.warning(
                f"  Skipped (no entry quote at "
                f"+{self.config.entry_delay_sec:.0f}s): {skipped_no_quote}")
        if skipped_at_limit:
            self.log.info(f"  Skipped (at price limit): {skipped_at_limit}")
        if skipped_s3:
            self.log.info(f"  Skipped (S3 exhaustion: 09:01 not down > "
                          f"{self.config.s3_max_vs_open*100:.1f}% vs open): {skipped_s3}")
        if skipped_impact_capped:
            self.log.info(f"  Skipped (1 zhang > {self.config.max_open_participation:.0%} of "
                          f"opening tape): {skipped_impact_capped}")
        if skipped_lot_coarse:
            self.log.info(f"  Skipped (1 zhang > {self.config.max_lot_value_pct*100:.0f}% of equity, "
                          f"lot too coarse): {skipped_lot_coarse}")
        if skipped_order_cap:
            self.log.warning(f"  ORDER CAP HIT: {skipped_order_cap} lower-ranked signals not sent "
                             f"(cap {self.config.max_orders_per_day}). Check candidate count.")
        self.log.info(f"  Orders placed: {orders_placed}")
        self.log.info(
            f"  Total exposure: {total_exposure:,.0f} "
            f"({total_exposure/self.config.capital*100:.0f}%)")

    def _fetch_market_history(self):
        """Fetch TSEC weighted index history via Yahoo Finance. Call before scan."""
        import requests
        try:
            # Yahoo Finance: ^TWII = TWSE Capitalization Weighted Index
            url = "https://query1.finance.yahoo.com/v8/finance/chart/%5ETWII"
            params = {"range": "2y", "interval": "1d"}
            headers = {"User-Agent": "Mozilla/5.0"}
            resp = requests.get(url, params=params, headers=headers, timeout=10)
            data = resp.json()
            result = data["chart"]["result"][0]
            raw_closes = result["indicators"]["quote"][0]["close"]
            stamps = result.get("timestamp", [])
            # v13 market features are strictly T-1: drop any bar stamped today
            today = pd.Timestamp(datetime.now().date())
            hist = []
            for i, c in enumerate(raw_closes):
                if c is None:
                    continue
                if i < len(stamps) and pd.Timestamp(pd.to_datetime(stamps[i], unit="s")).normalize() >= today:
                    continue
                hist.append(c)
            self._market_history = hist
            if len(self._market_history) < 6:
                self.log.warning("  Market history: insufficient data (%d days)" % len(self._market_history))
                self._market_features = {"drawdown": 0, "vol_5d": 0, "consec_down": 0, "ret_3d": 0, "prev_ret": 0}
                return
            self.log.info(f"  Market history loaded: {len(self._market_history)} days (Yahoo ^TWII)")
            self._calc_market_features()
        except Exception as e:
            self.log.warning(f"  Market history fetch failed: {e}. Using neutral sizing.")
            self._market_history = []
            self._market_features = {"drawdown": 0, "vol_5d": 0, "consec_down": 0, "ret_3d": 0, "prev_ret": 0}

    def _calc_market_features(self):
        """Calculate market regime features from index history."""
        hist = self._market_history
        if len(hist) < 6:
            self._market_features = {"drawdown": 0, "vol_5d": 0, "consec_down": 0, "ret_3d": 0, "prev_ret": 0}
            return

        # Daily returns
        returns = [(hist[i] - hist[i-1]) / hist[i-1] for i in range(1, len(hist))]

        # Previous day return (last element = most recent completed day)
        prev_ret = returns[-1] if returns else 0

        # 3-day cumulative
        ret_3d = sum(returns[-3:]) if len(returns) >= 3 else 0

        # 5-day volatility (std of daily returns)
        vol_5d = float(np.std(returns[-5:])) if len(returns) >= 5 else 0

        # Drawdown from cumulative high (v13 def: close/cummax - 1, as of T-1)
        high_all = max(hist)
        current = hist[-1]
        drawdown = (current - high_all) / high_all

        # Consecutive down days
        consec_down = 0
        for r in reversed(returns):
            if r < 0:
                consec_down += 1
            else:
                break

        self._market_features = {
            "drawdown": drawdown,
            "vol_5d": vol_5d,
            "consec_down": consec_down,
            "ret_3d": ret_3d,
            "prev_ret": prev_ret,
        }
        self.log.info(
            f"  Market regime: DD={drawdown*100:.1f}% Vol={vol_5d*100:.2f}% "
            f"ConsecDown={consec_down} 3dRet={ret_3d*100:.1f}% PrevRet={prev_ret*100:.2f}%")

    def _compute_stock_features(self, signals):
        """Compute per-stock features for Model C scoring."""
        # Load stock history from yesterday_signals tracking
        # For live trading: track recent signals per stock
        if not hasattr(self, "_stock_history"):
            self._stock_history = {}  # {symbol: [(date, prev_close, direction), ...]}

        for sig in signals:
            sym = sig.symbol
            history = self._stock_history.get(sym, [])

            # Stock recent return: compare prev_close to last known close
            if history:
                last_close = history[-1][1]
                sig.stock_recent_ret = (sig.prev_close - last_close) / last_close
            else:
                sig.stock_recent_ret = 0.0

            # Stock drawdown from recent high
            if len(history) >= 2:
                recent_high = max(h[1] for h in history[-5:])
                sig.stock_drawdown = (sig.prev_close - recent_high) / recent_high
            else:
                sig.stock_drawdown = 0.0

            # Signal frequency in last 30 days
            from datetime import timedelta
            cutoff = datetime.now() - timedelta(days=30)
            freq = sum(1 for h in history if h[0] >= cutoff)
            sig.stock_signal_freq = freq

        # Update history with today's signals
        today = datetime.now()
        for sig in signals:
            sym = sig.symbol
            if sym not in self._stock_history:
                self._stock_history[sym] = []
            self._stock_history[sym].append((today, sig.prev_close, sig.direction))
            # Keep only last 60 days
            from datetime import timedelta
            cutoff = today - timedelta(days=60)
            self._stock_history[sym] = [h for h in self._stock_history[sym] if h[0] >= cutoff]

    def _get_tp_pct(self, sig) -> float:
        """v13 TP: 20 pct when q1 >= 0.85 (top decile of pass-1 prediction), else 12 pct."""
        return float(getattr(sig, "_tp_pct", self.config.take_profit_pct))

    # ----------------------------------------------------------
    # EXECUTION TELEMETRY (pre-live risk measurement)
    # ----------------------------------------------------------
    fill_events: dict = {}
    fill_prices: dict = {}
    fill_raw: dict = {}
    exec_stats: dict = {}

    def request_smart_report(self, date_str: str = "", kind: str = "DayTrade"):
        """Ask the broker for the state of day-trade smart orders.

        This is the only documented way to learn what happened to a smart order:
        there is no fill event on this API. The answer arrives on
        OnTSSmartStrategyReport and is collected in self._smart_reports.
        Signature from the official sample StockSmartTrade.py:749 -
        (IID, account, market, reportStatus, kind, date).
        """
        try:
            n = self.m_pSKOrder.GetTSSmartStrategyReport(
                self.user_id, self.account, "TS", 0, kind, date_str)
            msg = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(n)
            self.log.info(f"  GetTSSmartStrategyReport(kind={kind}, "
                          f"date='{date_str}') -> {msg}")
            return n
        except Exception as e:
            self.log.warning(f"  GetTSSmartStrategyReport failed: {e}")
            return None

    def _note_fill(self, raw: str):
        """Record fill time, and try to recover the fill price.

        Time alone is not enough to review a live session: the number that
        decides whether the backtest is real is the fill PRICE versus the price
        we intended to trade at. The SKCOM OnFill argument layout is not
        documented in the wrapper and I have not seen a live fill, so instead of
        hard-coding a positional index I identify the price by plausibility -
        the intended entry is known and a same-day fill cannot be outside the
        price limits. The field index is logged so the first live session
        reveals the real layout and this guess-work can be replaced by a direct
        index. Ambiguous cases are logged, never guessed.
        """
        import re as _re
        code = _re.search(r"\b(\d{4,5})\b", raw)
        if not code:
            return
        sym = code.group(1)
        self.fill_events.setdefault(sym, []).append(time.time())
        self.fill_raw.setdefault(sym, []).append(raw)

        sig = self.active_positions.get(sym)
        intended = float(getattr(sig, "entry_price", 0) or 0) if sig else 0.0
        if intended <= 0:
            return
        # calc_price_limits returns (limit_up, limit_down) - naming them lo/hi
        # in the wrong order silently inverts the window and nothing ever
        # matches, so sort explicitly.
        lim_a, lim_b = calc_price_limits(intended)
        lo, hi = min(lim_a, lim_b), max(lim_a, lim_b)
        # Drop quoted fields first. The stock code is itself a number and for
        # many names it lands inside the price band (2330 at 2435 has a
        # 2195-2675 window), so parsing the raw tuple would call the code a
        # price. Prices and quantities are bare numbers; symbols and broker ids
        # are quoted. Indices below therefore count NUMERIC fields, not tuple
        # positions - enough to identify the layout on the first live run.
        body = _re.sub(r"'[^']*'", " ", raw)
        cand = []
        for i, tok in enumerate(_re.findall(r"-?\d+\.?\d*", body)):
            try:
                v = float(tok)
            except ValueError:
                continue
            if v >= 1 and lo <= v <= hi:
                cand.append((i, v))
        uniq = sorted({v for _, v in cand})
        if len(uniq) == 1:
            self.fill_prices.setdefault(sym, []).append(uniq[0])
            if sig is not None:
                sig.fill_price = uniq[0]
            if not self.exec_stats.get("fill_field_index_logged"):
                self.exec_stats["fill_field_index_logged"] = True
                self.log.info(
                    f"  [FILL] price recovered at numeric field "
                    f"#{cand[0][0]} ({sym} -> {uniq[0]}) - if that is right, "
                    f"hard-code the index in _note_fill")
        else:
            self.log.warning(
                f"  [FILL] {sym}: cannot isolate the fill price "
                f"(intended={intended}, price window {lo}-{hi}, "
                f"candidates={cand[:8]}) - raw args are in the log above")

    def _note_ack(self, raw: str):
        self.exec_stats.setdefault("acks", []).append((time.time(), raw[:200]))

    def _exec_report(self):
        """Summarise submit->ack latency, fill latency and reject counts."""
        st = self.exec_stats
        lat = [r["ack_latency"] for r in st.get("orders", []) if r.get("ack_latency") is not None]
        rej = [r for r in st.get("orders", []) if r.get("ack_code") not in (0, None)]
        retr = [r for r in st.get("orders", []) if r.get("retries", 0) > 0]
        t_open = st.get("t_open")
        fills = []
        for sym, ts in self.fill_events.items():
            if t_open:
                fills.append(min(ts) - t_open)
        self.log.info("=" * 60)
        self.log.info("EXECUTION RISK REPORT")
        if st.get("quote_latency_s") is not None:
            self.log.info(f"  RISK1 opening price visible: {st['quote_latency_s']:.2f}s after 09:00:00")
        if st.get("t_scan_done") and t_open:
            self.log.info(f"  RISK1 scan finished: {st['t_scan_done']-t_open:.2f}s after 09:00:00 "
                          f"(scan itself took {st.get('scan_seconds', 0):.1f}s)")
        if st.get("universe"):
            miss = st.get("unquoted", 0)
            self.log.info(f"  MARKET COVERAGE: {st['quoted']}/{st['universe']} codes answered, "
                          f"{miss} silent (上櫃/ETF, not on the TWSE feed) = "
                          f"{miss/st['universe']*100:.0f}% of the universe not traded")
        if lat:
            lat_s = sorted(lat)
            self.log.info(f"  submit->ack  n={len(lat)} median={lat_s[len(lat_s)//2]*1000:.0f}ms "
                          f"p95={lat_s[int(len(lat_s)*0.95)]*1000:.0f}ms max={max(lat)*1000:.0f}ms")
            # An ack for a rejected order is not the same measurement as an ack
            # for an accepted one: the rejected path never reaches the exchange.
            acc = [r["ack_latency"] for r in st.get("orders", [])
                   if r.get("ack_code") == 0 and r.get("ack_latency")]
            rej = [r["ack_latency"] for r in st.get("orders", [])
                   if r.get("ack_code") not in (0, None) and r.get("ack_latency")]
            self.log.info(f"    split: accepted={len(acc)} rejected={len(rej)} - "
                          f"only the accepted ones say anything about live latency")
        if st.get("t_submit_first") and st.get("t_submit_last"):
            n = len(st.get("orders", []))
            span = st["t_submit_last"] - st["t_submit_first"]
            self.log.info(f"  order submission: {n} orders in {span:.1f}s "
                          f"({n/span if span>0 else 0:.2f} orders/s) -> scan-to-all-submitted "
                          f"{(st['t_submit_last']-st.get('t_scan',st['t_submit_first'])):.1f}s")
        if fills:
            fs = sorted(fills)
            for w in (5, 10, 30, 60):
                self.log.info(f"  filled within {w:>2}s of 09:00: {sum(1 for x in fs if x<=w)}/{len(fs)}")
            self.log.info(f"  first-fill latency median={fs[len(fs)//2]:.1f}s")
        self.log.info(f"  rejected orders: {len(rej)}  retried: {len(retr)}")
        for r in rej[:10]:
            self.log.info(f"    {r['symbol']} code={r['ack_code']} {r.get('msg','')}")

        # 0050 late-open DELAYED MODE: did it trigger today, and did it recover the
        # real open (and when)? This is the daily post-market record that turns the
        # 2025-sample +0.64%/trade into a live-measured fill rate over coming weeks.
        if st.get("benchmark_delay_triggered"):
            if st.get("benchmark_delay_recovered_at_s") is not None:
                self.log.info(
                    f"  BENCHMARK DELAY MODE: TRIGGERED -> traded on 0050 real open "
                    f"{st['benchmark_delay_recovered_at_s']:.1f}s after 09:00:00 "
                    f"(gap {st.get('benchmark_delay_gap_pct', 0):+.2f}%)")
            elif st.get("benchmark_delay_failed"):
                self.log.info(
                    f"  BENCHMARK DELAY MODE: TRIGGERED -> NOT recovered by "
                    f"{st.get('benchmark_delay_until','?')} -> SKIPPED today")
            else:
                self.log.info("  BENCHMARK DELAY MODE: TRIGGERED")
        else:
            self.log.info("  BENCHMARK DELAY MODE: not needed (0050 open on time)")

        # Entry slippage. The backtest fills at the 09:00:00 opening price;
        # reality fills seconds later at a different price. This is the one
        # number that says how much of the modelled edge survives contact with
        # the market, and it is direction-dependent: filling higher than
        # intended helps a SHORT entry (we sell dearer) and hurts a LONG one.
        # edge > 0 always means favourable.
        slips = {"SHORT": [], "LONG": []}
        for sym, prices in self.fill_prices.items():
            sig = self.active_positions.get(sym)
            intended = float(getattr(sig, "entry_price", 0) or 0) if sig else 0.0
            if intended <= 0:
                continue
            d = getattr(sig, "direction", None)
            dname = d.value if d in (Direction.SHORT, Direction.LONG) else None
            if dname not in slips:
                continue
            fill = prices[0]
            slip = (fill - intended) / intended
            slips[dname].append((sym, intended, fill, slip,
                                 slip if dname == "SHORT" else -slip))
        got = [x for v in slips.values() for x in v]
        if got:
            self.log.info(f"  ENTRY SLIPPAGE vs the price the backtest assumed "
                          f"(n={len(got)}, edge>0 = favourable):")
            for dname in ("SHORT", "LONG"):
                rows = slips[dname]
                if not rows:
                    continue
                edges = sorted(r[4] for r in rows)
                med = edges[len(edges) // 2]
                p90 = edges[min(len(edges) - 1, int(0.9 * len(edges)))]
                self.log.info(f"    {dname} n={len(rows)} median_edge={med*100:+.3f}% "
                              f"p90_edge={p90*100:+.3f}% "
                              f"mean={sum(edges)/len(edges)*100:+.3f}%")
                for sym, intended, fill, slip, edge in rows[:10]:
                    self.log.info(f"      {sym} intended={intended} filled={fill} "
                                  f"slip={slip*100:+.3f}% edge={edge*100:+.3f}%")
        else:
            accepted = [o for o in self.exec_stats.get("orders", [])
                        if o.get("ack_code") == 0]
            if not accepted:
                # Nothing was accepted, so there is no fill to compare against.
                # In paper mode that is the designed outcome (probe orders are
                # priced so they cannot fill) - telling the reader to go fix a
                # field index would chase a bug that does not exist.
                self.log.info("  ENTRY SLIPPAGE: not measurable - no order was "
                              "accepted, so there is no fill to compare. In paper "
                              "mode this is expected; the slippage figure comes "
                              "from the paper report's own section instead.")
            else:
                # Orders were accepted but no fill price reached us. There is no
                # OnFill event on this API, so the fill can only come from
                # GetTSSmartStrategyReport -> OnTSSmartStrategyReport. Point at
                # the real gap instead of telling the reader to fix a positional
                # index in a callback that never fires.
                self.log.warning(
                    "  ENTRY SLIPPAGE: not measurable - orders were accepted but "
                    "no fill price arrived. This API has no fill event; the fill "
                    "must come from GetTSSmartStrategyReport -> "
                    "OnTSSmartStrategyReport. Check whether [SMART REPORT] lines "
                    "appear in this log; if they do, parse the row format.")
        try:
            import json as _j
            p = Path(self.config.log_dir) / f"exec_report_{datetime.now().strftime('%Y%m%d')}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(_j.dumps({"stats": {k: v for k, v in st.items() if k != "acks"},
                                   "fills": {k: [x - (t_open or x) for x in v] for k, v in self.fill_events.items()},
                                   "fill_prices": self.fill_prices,
                                   "fill_raw": {k: v[:3] for k, v in self.fill_raw.items()}},
                                  default=str, indent=1), encoding="utf-8")
            self.log.info(f"  saved {p}")
        except Exception as e:
            self.log.warning(f"  exec report save failed: {e}")

    def _place_entry_order(self, sig: Signal):
        """Place one Smart Trade day-trade order: entry + SL + TP + time clear.

        Field semantics come from the Capital manual
        (6.下單-證券智慧單.docx, struct STOCKSTRATEGYORDER / 證券當沖):
          nQty                = 委託張數, NOT share count (1 張 = 1000 股)
          nBuySell            = 0:現股買 / 1:無券賣出
          nRDOSLPercent = 0   -> stop loss fires on an absolute price (bstrSLTrigger)
          nRDOTPPercent = 0   -> take profit fires on an absolute price (bstrTPTrigger)
          bstrClearCancelTime = hhmm, the host accepts at most 13:20
        The absolute-price stop is what makes the live order match the backtest:
        calc_effective_sl() already caps the stop at 漲停 - 1 tick, and a
        percentage stop could never fire once the stock is pinned at 漲停.
        """
        oOrder = sk.STOCKSTRATEGYORDER()
        oOrder.bstrFullAccount = self.account
        oOrder.bstrStockNo = sig.symbol
        oOrder.nQty = max(1, int(sig.shares) // 1000)   # 張數
        oOrder.bstrOrderPrice = str(sig.entry_price)
        oOrder.nOrderPriceType = 2                      # LIMIT
        oOrder.nOrderPriceCond = 0                      # ROD

        # Buy/Sell: 0=現股買, 1=無券賣出 (no lending fee on this account)
        oOrder.nBuySell = 1 if sig.direction == Direction.SHORT else 0

        # Entry is a plain limit, not an MIT trigger
        oOrder.nInnerOrderIsMIT = 0
        oOrder.nMITDir = 0
        oOrder.bstrMITTriggerPrice = "0"
        oOrder.bstrMITDealPrice = "0"

        # Stop loss on an absolute price (already capped by the price limit).
        # A limit-bound position under the "hold" rule carries no stop leg at all;
        # the 13:20 clear / 13:25 force close is its exit.
        if getattr(sig, "_no_stop_leg", False):
            oOrder.nStopLossFlag = 0
            oOrder.nRDOSLPercent = 0
            oOrder.bstrSLTrigger = "0"
            oOrder.bstrSLPercent = "0"
            oOrder.bstrSLOrderPrice = "0"
            oOrder.nRDSLMarketPriceType = 1
            oOrder.nStopLossOrderCond = 0
        else:
            oOrder.nStopLossFlag = 1
            oOrder.nRDOSLPercent = 0
            oOrder.bstrSLTrigger = str(sig.sl_price)
            oOrder.bstrSLPercent = "0"
            oOrder.bstrSLOrderPrice = "0"
            oOrder.nRDSLMarketPriceType = 1                 # market order once triggered
            oOrder.nStopLossOrderCond = 0

        # Take profit on an absolute price
        oOrder.nTakeProfitFlag = 1
        oOrder.nRDOTPPercent = 0
        oOrder.bstrTPTrigger = str(sig.tp_price)
        oOrder.bstrTPPercent = "0"
        oOrder.bstrTPOrderPrice = "0"
        oOrder.nRDTPMarketPriceType = 1                 # market order once triggered
        oOrder.nTakeProfitOrderCond = 0

        # Time clear. The host rejects anything later than 13:20, and only a
        # market order guarantees the position is flat before the close.
        oOrder.nClearAllFlag = 1
        oOrder.bstrClearCancelTime = "1320"
        oOrder.nClearAllPriceType = 1                   # market
        oOrder.bstrClearAllOrderPrice = "0"
        oOrder.nClearOrderCond = 0
        oOrder.nFinalClearFlag = 0

        zhang = oOrder.nQty
        rec = {"symbol": sig.symbol, "direction": sig.direction.value,
               "shares": sig.shares, "zhang": zhang,
               "price": sig.entry_price, "sl": sig.sl_price, "tp": sig.tp_price,
               "pos_pct": round(getattr(sig, "_pos_pct", 0.0), 4),
               "retries": 0, "ack_latency": None, "ack_code": None, "msg": "",
               "submit_ts": None, "canary": bool(getattr(sig, "_canary", False))}
        self.exec_stats.setdefault("orders", []).append(rec)
        self.exec_stats["t_submit_first"] = min(self.exec_stats.get("t_submit_first", time.time()), time.time())
        try:
            t_sent = time.time()
            sig.submit_ts = t_sent
            rec["submit_ts"] = t_sent
            bstrMessage, nCode = self.m_pSKOrder.SendStockStrategyDayTrade(
                self.user_id, False, oOrder)
            sig.ack_ts = time.time(); rec["ack_latency"] = sig.ack_ts - t_sent
        except Exception as e:
            err_str = str(e)
            if '924' in err_str or '不支持' in err_str or 'not support' in err_str.lower():
                self.log.warning(f"  {sig.symbol}: Does not support day trade, SKIP")
            else:
                self.log.error(f"  {sig.symbol}: Smart Trade exception - {e}")
            sig.state = PositionState.CANCELLED
            rec["msg"] = str(e)[:200]
            return

        rec["ack_code"] = nCode
        sig.ack_code = nCode
        sig.ack_msg = str(bstrMessage)
        if nCode == 0:
            sig.order_seq = bstrMessage
            sig.smart_key = _parse_smart_key(str(bstrMessage))
            sig.state = PositionState.FILLED
            self.active_positions[sig.symbol] = sig
            self.log.info(
                f"  SMART ORDER: {sig.symbol} {sig.direction.value} {zhang} 張 "
                f"@ {sig.entry_price} [{sig.tier}] "
                f"SL={sig.sl_price} TP={sig.tp_price} clear=13:20 "
                f"key={sig.smart_key}")
        else:
            msg = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)
            rec["msg"] = str(msg)
            # The SDK's own text for a code is just the code ("924"). The
            # broker's actual reason - "投資人未具有上市股票當沖資格(無券當沖)" -
            # only ever arrived in bstrMessage and was logged then dropped, so
            # the report could not say what to go fix. Keep it on the record.
            rec["broker_msg"] = str(bstrMessage)
            self.log.error(f"  {sig.symbol}: order failed - {msg} ({bstrMessage})")
            sig.state = PositionState.CANCELLED

    # ----------------------------------------------------------
    # STEP 3: REAL-TIME MONITORING
    # ----------------------------------------------------------

    def monitor_positions(self):
        """Monitor: wait for Smart Trade completion."""
        self.log.info("=" * 60)
        self.log.info("STEP 3: Waiting for Smart Trade completion...")
        self.log.info("  SL/TP/ForceClose handled by exchange (Smart Trade)")
        self.log.info(f"  Expected completion by {self.config.force_exit_time}")

        force_exit_dt = self._parse_time(self.config.force_exit_time)
        # Add 5 min buffer after force close time for settlement
        end_dt = force_exit_dt.replace(minute=force_exit_dt.minute + 5)

        while self.running:
            now = self._now()
            if now >= end_dt:
                self.log.info("  All orders should be completed.")
                break

            # Check if all positions are resolved (for reporting)
            active_count = sum(
                1 for sig in self.active_positions.values()
                if sig.state in (PositionState.FILLED, PositionState.MONITORING))

            if active_count == 0:
                self.log.info("  All positions resolved.")
                break

            # Update prices for reporting (every 60s, one batched call)
            if int(now.timestamp()) % 60 < 5:
                symbols = [s for s, sig in self.active_positions.items()
                           if sig.state in (PositionState.FILLED, PositionState.MONITORING)]
                if symbols:
                    for sym, price in self._fetch_prices(symbols).items():
                        sig = self.active_positions.get(sym)
                        if sig is None:
                            continue
                        # Detect likely exit for reporting. sl_price 0 means the
                        # stop leg was never armed (limit-bound under "hold");
                        # comparing against 0 would call every tick a stop.
                        armed = sig.sl_price > 0
                        if sig.direction == Direction.SHORT:
                            if armed and price >= sig.sl_price:
                                self._mark_exit(sig, price, "STOP_LOSS")
                            elif price <= sig.tp_price:
                                self._mark_exit(sig, price, "TAKE_PROFIT")
                        else:
                            if armed and price <= sig.sl_price:
                                self._mark_exit(sig, price, "STOP_LOSS")
                            elif price >= sig.tp_price:
                                self._mark_exit(sig, price, "TAKE_PROFIT")

            time.sleep(5)

        # Final force close check
        self._force_close_all()
        self._cancel_open_smart_orders()

    def _cancel_open_smart_orders(self):
        """Drop any smart order still armed at the end of the session.

        The host keeps a day-trade smart order until its 13:20 clear, so anything
        still armed here is either already filled-and-exited or never filled.
        Leaving it armed is how orphan orders show up in the App the next day.
        """
        if not getattr(self, "m_pSKOrder", None):
            return
        n = 0
        for sig in self.active_positions.values():
            if not getattr(sig, "smart_key", ""):
                continue
            if sig.exit_reason in ("MANUAL", "CANCELLED"):
                continue
            try:
                code, msg = cancel_smart_order(self.m_pSKOrder, self.user_id,
                                               self.account, sig.smart_key)
                self.log.info(f"  cancel smart {sig.symbol} key={sig.smart_key} -> {code} {msg}")
                n += 1 if code == 0 else 0
            except Exception as e:
                self.log.warning(f"  cancel smart {sig.symbol} failed: {str(e)[:150]}")
        if n:
            self.log.info(f"  Cancelled {n} smart order(s)")

    def _mark_exit(self, sig: Signal, price: float, reason: str):
        """Mark a position as exited for reporting (exchange already executed it)"""
        if sig.direction == Direction.SHORT:
            sig.pnl = (sig.entry_price - price) * sig.shares
        else:
            sig.pnl = (price - sig.entry_price) * sig.shares
        sig.pnl -= (sig.entry_price + price) * sig.shares * self.config.cost_per_trade
        sig.exit_price = price
        sig.exit_reason = reason
        sig.state = PositionState.EXITED

        self.log.info(
            f"  EXITED: {sig.symbol} {sig.direction.value} @ {price} "
            f"[{reason}] PnL={sig.pnl:+,.0f}")

        self.closed_trades.append({
            "time": datetime.now().isoformat(),
            "symbol": sig.symbol, "name": sig.name,
            "direction": sig.direction.value, "tier": sig.tier,
            "shares": sig.shares, "entry": sig.entry_price,
            "exit": price, "reason": reason, "pnl": sig.pnl,
        })
        del self.active_positions[sig.symbol]

    def _close_position(self, sig: Signal, price: float, reason: str):
        """Auto-close position"""
        if sig.direction == Direction.SHORT:
            # 買回平空
            buy_sell = 0  # Buy
            flag = 2      # 融券
        else:
            # 賣出平多
            buy_sell = 1  # Sell
            flag = 0      # 現股

        bstrMessage, nCode = self.send_order(
            stock_no=sig.symbol,
            buy_sell=buy_sell,
            flag=flag,
            price=price,
            qty=sig.shares,
            trade_type=0,
        )

        if nCode == 0:
            sig.exit_price = price
            sig.exit_reason = reason
            sig.state = PositionState.EXITED

            # Calculate PnL
            if sig.direction == Direction.SHORT:
                sig.pnl = (sig.entry_price - price) * sig.shares
            else:
                sig.pnl = (price - sig.entry_price) * sig.shares
            sig.pnl -= (sig.entry_price + price) * sig.shares * self.config.cost_per_trade

            self.log.info(
                f"  EXIT: {sig.symbol} {sig.direction.value} @ {price} "
                f"[{reason}] PnL={sig.pnl:+,.0f}")

            self.closed_trades.append({
                "time": datetime.now().isoformat(),
                "symbol": sig.symbol, "name": sig.name,
                "direction": sig.direction.value, "tier": sig.tier,
                "shares": sig.shares, "entry": sig.entry_price,
                "exit": price, "reason": reason, "pnl": sig.pnl,
            })
            del self.active_positions[sig.symbol]
        else:
            msg = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)
            self.log.error(f"  {sig.symbol}: close failed - {msg}")

    def _force_close_all(self):
        """Mark any remaining positions as force-closed (exchange already did it)"""
        symbols = [s for s, sig in self.active_positions.items()
                   if sig.state in (PositionState.FILLED, PositionState.MONITORING)]
        if not symbols:
            return
        prices = self._fetch_prices(symbols)
        for symbol, sig in list(self.active_positions.items()):
            if sig.state not in (PositionState.FILLED, PositionState.MONITORING):
                continue
            price = prices.get(symbol, 0)
            if price <= 0:
                price = sig.entry_price
            self._mark_exit(sig, price, "FORCE_CLOSE")

    # ----------------------------------------------------------
    # STEP 4: REPORT
    # ----------------------------------------------------------

    def daily_report(self):
        try:
            done = []
            for t in self.closed_trades:
                e, x = float(t["entry"]), float(t["exit"])
                if e <= 0 or x <= 0:
                    continue
                r = (e - x) / e if t["direction"] == "SHORT" else (x - e) / e
                done.append((t["direction"], r))
            self._update_trail30(done)
        except Exception as e:
            self.log.warning(f"  trail30 update failed: {e}")
        try:
            self._exec_report()
        except Exception as e:
            self.log.warning(f"  exec report failed: {e}")
        """Daily settlement report"""
        self.log.info("=" * 60)
        self.log.info("DAILY REPORT")

        if not self.closed_trades:
            self.log.info("  No trades today.")
            return

        df = pd.DataFrame(self.closed_trades)
        total_pnl = df["pnl"].sum()
        wins = (df["pnl"] > 0).sum()
        total = len(df)

        self.log.info(f"  Trades: {total}")
        self.log.info(f"  Win rate: {wins}/{total} ({wins/total*100:.1f}%)")
        self.log.info(f"  Total PnL: {total_pnl:+,.0f}")
        self.log.info(f"  Avg PnL: {total_pnl/total:+,.0f}")

        today = datetime.now().strftime("%Y-%m-%d")
        csv_path = self.config.log_dir / f"trades_{today}.csv"
        df.to_csv(csv_path, index=False, encoding="utf-8-sig")
        self.log.info(f"  Saved: {csv_path}")

        # Update equity state
        self._current_equity += total_pnl
        cap = getattr(self.config, "capital_cap", None)
        if cap is not None and self._current_equity > cap:
            # The excess has left the trading book. It is not part of the curve
            # dd_scale reads, and it must not raise the peak the next drawdown
            # is measured against.
            taken = self._current_equity - cap
            self._withdrawn += taken
            self._current_equity = cap
            self.log.info(f"  Withdrawn {taken:,.0f} above the {cap:,.0f} book cap "
                          f"(total withdrawn {self._withdrawn:,.0f})")
        if self._current_equity > self._peak_equity:
            self._peak_equity = self._current_equity
        if cap is not None and self._peak_equity > cap:
            self._peak_equity = cap
        self._save_equity_state()
        wealth = self._current_equity + self._withdrawn
        self.log.info(f"  Equity: {self._current_equity:,.0f} (peak: {self._peak_equity:,.0f}) "
                      f"| book + withdrawn = {wealth:,.0f}")

    def _load_equity_state(self):
        """Load peak/current equity from persistent state file."""
        try:
            path = self.config.equity_state_path
            if path.exists():
                import json
                state = json.loads(path.read_text(encoding='utf-8'))
                self._peak_equity = state.get('peak_equity', self.config.capital)
                self._current_equity = state.get('current_equity', self.config.capital)
                self._withdrawn = state.get('withdrawn', 0.0)
                self.log.info(f"  Loaded equity state: peak={self._peak_equity:,.0f} "
                              f"current={self._current_equity:,.0f} withdrawn={self._withdrawn:,.0f}")
        except Exception as e:
            self.log.warning(f"  Failed to load equity state: {e}")

    def _save_equity_state(self):
        """Persist peak/current equity for drawdown control across sessions."""
        try:
            import json
            path = self.config.equity_state_path
            path.parent.mkdir(parents=True, exist_ok=True)
            state = {
                'peak_equity': self._peak_equity,
                'current_equity': self._current_equity,
                'withdrawn': self._withdrawn,
                'updated': datetime.now().isoformat()
            }
            path.write_text(json.dumps(state, indent=2), encoding='utf-8')
        except Exception as e:
            self.log.warning(f"  Failed to save equity state: {e}")

    def _min_turnover_floor(self) -> float:
        """Absolute T-1 turnover floor. Deliberately NOT a multiple of equity.

        It used to be 5 x equity, which is what made the strategy look like it
        had no capacity problem: as the book grew, the universe shrank with it
        and the trade count fell from 14 to 5 a day. Measured cost of that
        floor: 87.4 pct a year becomes 78.4, and the drawdown gets worse
        (-5.04 -> -5.21 pct). The real constraint is per order, not per name,
        and _open_fillable_cap below is where it is applied.
        """
        return self.config.min_turnover_abs

    def _open_fillable_cap(self, t1tv: float) -> float:
        """Largest notional the opening tape can absorb for one name.

        k_open (0.1497) is the measured median of opening value / T-1 dollar
        turnover, so this is 25 pct of what the name actually traded in the
        opening auction. T-1 is the only legal input at 09:00. The measured
        entry slippage is near zero up to this participation and rises above it,
        which is why the cap sits here and not at a round number.
        """
        if t1tv <= 0:
            return float("inf")
        return self.config.k_open * self.config.max_open_participation * float(t1tv)

    # ----------------------------------------------------------
    # MAIN LOOP
    # ----------------------------------------------------------

    def run(self):
        """Main execution flow"""
        self.running = True
        self.log.info("=" * 60)
        self.log.info("GAP FADE v3 AUTO TRADER (Capital SKCOM)")
        self.log.info(f"Capital: {self.config.capital:,.0f}")
        self.log.info(f"Mode: FULLY AUTOMATIC")
        self.log.info(f"Time: {datetime.now().isoformat()}")

        try:
            self.connect()
            # The day-trade permission is a product attribute and does not change at
            # 09:00, so it is read here, in the minutes we are already sitting idle.
            # Reading it after the price scan would put a quote-cache walk in front of
            # every entry, and on a gap stock that wait is entry slippage.
            self._read_day_trade_flags_preopen()
            self._wait_until("09:00")
            # Anchor every latency measurement to the real 09:00:00, not to the
            # moment the scan happens to start.
            self.exec_stats["t_open"] = self._parse_time("09:00").timestamp()
            self._wait_for_quotes(min_stocks=200, timeout_sec=10)
            self._hold_until_open_plus_delay()
            self.scan_signals()
            self.exec_stats["t_scan_done"] = time.time()

            if not self.signals:
                self.log.info("No signals. Done.")
                return

            # The permission was read inside scan_signals, before any position was
            # weighted, and the gate already ran there. Here it only labels the
            # surviving signals for the report.
            flags = self.exec_stats.get("day_trade_flags") or {}
            for sig in self.signals:
                sig.day_trade = int(flags.get(sig.symbol, -1))

            # Second-resolution record of what was actually tradeable after the
            # open. Threaded, so entry and monitoring keep their timing.
            self._start_entry_curve_recorder(self.signals)

            # Enter immediately at open (no confirmation wait)
            self.confirm_and_enter()

            if not self.active_positions:
                self.log.info("No positions entered. Done.")
                return

            self.monitor_positions()
            self.daily_report()

        except KeyboardInterrupt:
            self.log.info("Interrupted by user.")
            self._force_close_all()
        except Exception as e:
            self.log.error(f"FATAL: {e}", exc_info=True)
            self._force_close_all()
        finally:
            self.running = False
            self.disconnect()

    def _walk_day_trade_flags(self, found: dict, want: set) -> None:
        """One pass of the quote cache, adding any wanted code not yet resolved."""
        for market_no in (0, 1, 2, 3, 4, 5):
            idx = 0
            while idx < 200000:
                p = sk.SKSTOCKLONG()
                try:
                    p, nCode = self.quote_lib.SKQuoteLib_GetStockByIndexLONG(
                        market_no, idx, p)
                except Exception:
                    break
                if nCode != 0:
                    break
                sym = str(p.bstrStockNo or "")
                if sym in want and sym not in found:
                    found[sym] = int(p.nDayTrade)
                idx += 1
            if want <= set(found):
                return

    def _day_trade_block(self, direction, symbol):
        """Why the broker's product permission forbids this order, or None to allow it.

        nDayTrade: 0 = neither direction, 1 = buy-then-sell only, 2 = sell-then-buy too.
        A SHORT opens by selling, so it needs 2; a LONG opens by buying, so 1 is enough.
        Unknown (-1) never blocks - the caller only calls this when the read was complete,
        and unknown is not the same as forbidden.

        The flag is honoured because it was checked against the exchange's own day-trade
        volume (2026-10-28, last 20 sessions): 1,706 of 1,707 nDayTrade=2 codes traded
        當沖 in every session, vs 11 of 123 nDayTrade=0 codes trading it at all. The
        market itself does not day trade those names, so this is not a broker quirk.
        """
        v = int(self._day_trade_flags.get(str(symbol), -1))
        if v == 0:
            return "nDayTrade=0 不可當沖"
        if v == 1 and str(getattr(direction, "value", direction)).upper() == "SHORT":
            return "nDayTrade=1 只能先買後賣"
        return None

    def _read_day_trade_flags_preopen(self) -> None:
        """Read the day-trade permission for the whole stock list before the open.

        nDayTrade is a product attribute - it does not change when the market opens -
        and one pass over the quote cache costs 0.19s (measured 2026-10-28). Doing it
        here spends time we are already sitting idle; doing it after the price scan
        would put that walk in front of every entry, and on a gap stock the wait IS
        the slippage. Covering the whole stock list also lets the scan tell 'the cache
        does not carry this code' from 'we never asked'.
        """
        # Set the empty answer first. Every early return below then leaves an explicit
        # "no answer" rather than whatever happened to be in the attribute, and the scan
        # re-asks exactly when it sees this.
        self._day_trade_flags = {}
        try:
            codes = self._load_stock_list()
        except Exception as exc:
            self.log.warning(f"  day-trade pre-open read skipped: "
                             f"{type(exc).__name__}: {exc}")
            return
        if not codes:
            self.log.warning("  day-trade pre-open read skipped: stock list is empty")
            return
        t0 = time.time()
        self._day_trade_flags = self._read_day_trade_flags(codes)
        self.exec_stats["day_trade_flags"] = self._day_trade_flags
        self.exec_stats["day_trade_wait_s"] = round(time.time() - t0, 2)
        self.exec_stats["day_trade_preopen_codes"] = len(set(map(str, codes)))
        self.log.info(
            f"  Day-trade permission pre-read before the open: "
            f"{len(self._day_trade_flags)}/{len(set(map(str, codes)))} codes resolved "
            f"in {time.time() - t0:.2f}s")

    def _read_day_trade_flags(self, codes, budget_sec: float = 3.0,
                              poll: float = 0.5) -> dict:
        """Read nDayTrade for `codes` out of the broker's own quote cache.

        The manual documents it on the per-stock quote struct:
          nDayTrade  0:不可當沖  1:可先買後賣現股當沖  2:也可先賣後買(無券當沖)
        Measured 2026-10-28 after the close: populated for 1,928/1,928 codes in our
        universe, every row stamped with that day's trading date (not stale), and
        nDayTrade=1 matches the finlab 處置 list on 13 of 13 - the field means what the
        manual says.

        What the 0 bucket means, settled 2026-10-28 against the exchange's own data
        (finlab intraday_trading, last 20 sessions): 218 of the 221 are absent from the
        exchange's 得先賣後買當沖 table entirely, all 29 全額交割股 are inside it, and the
        market really does not day trade them - 11 of 123 non-全額交割 codes had any
        當沖 volume at all, vs 1,706 of 1,707 for the nDayTrade=2 codes. So the flag is
        honoured, not just reported. Honouring it costs 10.6 pct of 13-year backtest PnL
        (upper bound: today's snapshot applied to 13 years; the per-date 全額交割 part
        alone costs 2.0 pct).

        The cache is not ready the instant EnterMonitor returns. Measured 2026-10-28
        16:11 against the real broker: straight after connect a 40-code request resolved
        8 codes, 1s later it resolved 40 of 40, and a full pass costs 0.19s. A PARTIAL
        answer is the dangerous one - it would report real counts for a few signals and
        unknown for the rest - so this retries until everything is resolved or the budget
        expires, and the caller reports how long it waited.
        """
        want = {str(c) for c in codes}
        if not want or not getattr(self, "quote_lib", None):
            return {}
        found = {}
        deadline = time.time() + max(0.0, budget_sec)
        while True:
            self._walk_day_trade_flags(found, want)
            if want <= set(found) or time.time() >= deadline:
                return found
            time.sleep(poll)

    def _start_entry_curve_recorder(self, signals, seconds: float = 60.0,
                                   poll: float = 2.0):
        """Sample today's signal set at second resolution for `seconds` after the open.

        This closes the half of LIVE_READINESS.md 11.15 that is still an inference.
        The live path scans ONCE at 09:00, and measured on 2026-10-28 only 36 pct of
        that day's 138 signals had an opening print by +05s and 57 pct by +10s. The
        cost of waiting to ~+30s for ~1.7x the trades was then estimated from 1-minute
        bars, which cannot resolve anything inside 60s. Sampling the live feed on a
        real open is the only way to get the number.

        Runs in a daemon thread so entry and position monitoring keep their current
        timing. It reads the same feed the scan uses, places no orders, and writes
        into exec_stats["entry_curve"] for the end-of-day report.
        """
        import threading
        watch = {}
        for sig in signals:
            d = getattr(sig.direction, "value", sig.direction)
            watch[str(sig.symbol)] = str(d or "").upper()
        watch = {k: v for k, v in watch.items() if v in ("SHORT", "LONG")}
        if not watch:
            return None
        t_open = self.exec_stats.get("t_open") or time.time()
        curve = self.exec_stats.setdefault("entry_curve", {})
        codes = list(watch)

        def loop():
            end = time.time() + seconds
            polls = 0
            while time.time() < end:
                try:
                    rows, _src = self._batch_scan(codes)
                except Exception as exc:      # a measurement must never break a session
                    self.log.warning(f"  entry-curve recorder stopped: {exc}")
                    return
                _wait_curve_record(curve, rows, watch, t_open, time.time())
                polls += 1
                time.sleep(poll)
            self.log.info(f"  entry-curve recorder: {polls} polls over {seconds:.0f}s, "
                          f"{len(curve)}/{len(watch)} codes reached, "
                          f"{sum(len(v['points']) for v in curve.values())} points")

        th = threading.Thread(target=loop, name="entry-curve", daemon=True)
        th.start()
        return th

    def _hold_until_open_plus_delay(self):
        """Hold the scan until 09:00:00 + Config.scan_delay_sec.

        Always records what was asked for and whether it was actually applied. A
        process that started after the open cannot hold for a delay that has
        already passed, and saying so is better than letting the slippage number
        below be read as if it belonged to +N seconds.
        """
        delay = float(getattr(self.config, "scan_delay_sec", 0.0) or 0.0)
        self.exec_stats["scan_delay_sec"] = delay
        if delay <= 0:
            self.exec_stats["scan_delay_applied"] = False
            return
        t_open = self.exec_stats.get("t_open") or time.time()
        target = t_open + delay
        now = time.time()
        if now >= target:
            self.log.warning(
                f"  scan delay {delay:.0f}s NOT applied - it is already "
                f"{now - t_open:.1f}s past 09:00:00. Any slippage measured this "
                f"session belongs to that late start, not to +{delay:.0f}s.")
            self.exec_stats["scan_delay_applied"] = False
            return
        self.log.info(f"  holding the scan until 09:00:00+{delay:.0f}s "
                      f"({target - now:.1f}s from now). Entry timing is a measured "
                      f"choice, see LIVE_READINESS.md 11.15")
        time.sleep(target - now)
        self.exec_stats["scan_delay_applied"] = True

    def _wait_until(self, time_str: str):
        """Wait until specified time"""
        target = self._parse_time(time_str)
        now = self._now()
        if now >= target:
            return
        wait_sec = (target - now).total_seconds()
        self.log.info(f"  Waiting {wait_sec:.0f}s until {time_str}...")
        while self._now() < target:
            remaining = (target - self._now()).total_seconds()
            time.sleep(min(10, max(1, remaining)))

    def _wait_for_quotes(self, min_stocks: int = 200, timeout_sec: int = 10):
        """Block until the scanner's own feed exposes opening prices.

        This used to poll SKQuoteLib, which fills in at a different speed than
        the TWSE API the scanner actually reads, so it gave a misleading answer.
        Probing the same source is also the only way to measure the one thing the
        backtest cannot know: how many seconds after 09:00:00 the first usable
        opening price is visible (RISK 1).
        """
        probe = spread_sample(self._load_stock_list(), 100)
        t_open = self.exec_stats.get("t_open") or time.time()
        deadline = time.time() + timeout_sec
        need = max(1, int(len(probe) * 0.9))
        got = 0
        while time.time() < deadline:
            rows, _ = self._batch_scan(probe)
            got = sum(1 for r in rows
                      if _to_float(r.get("o")) > 0 and _to_float(r.get("y")) > 0)
            if got >= need:
                lat = time.time() - t_open
                self.exec_stats["t_quotes_ready"] = time.time()
                self.exec_stats["quote_latency_s"] = lat
                self.log.info(f"  Quotes ready: {got}/{len(probe)} opening prices, "
                              f"{lat:.2f}s after market open")
                return
            self.log.info(f"  Waiting for quotes... ({got}/{need})")
            time.sleep(0.5)
        lat = time.time() - t_open
        self.exec_stats["t_quotes_ready"] = time.time()
        self.exec_stats["quote_latency_s"] = lat
        self.log.warning(f"  Timeout: only {got}/{need} opening prices visible "
                         f"{lat:.2f}s after market open")

    def _count_valid_quotes(self) -> int:
        """Quick count of stocks with valid open prices in local memory."""
        count = 0
        for market_no in [0, 1]:
            idx = 0
            while idx < 5000:
                pSKStock = sk.SKSTOCKLONG()
                try:
                    pSKStock, nCode = self.quote_lib.SKQuoteLib_GetStockByIndexLONG(
                        market_no, idx, pSKStock)
                    if nCode != 0:
                        break
                except Exception:
                    break
                if pSKStock.nOpen > 0 and pSKStock.nRef > 0:
                    count += 1
                idx += 1
        return count

    def _now(self) -> datetime:
        """The one clock the session loops read.

        Every deadline in this class is derived from _parse_time, which is built
        on top of this method. Any loop that reads the wall clock directly
        instead compares two different clocks, and whichever one is stubbed in a
        test decides the outcome. _test_pre.py stubs the clock to model a session
        that started late; the monitor loop then compared that stub against a real
        datetime.now(), so the same code passed at 22:3x and settled as
        FORCE_CLOSE at 23:0x (measured 2026-11-01). Stub this one method and both
        sides of every comparison agree.
        """
        return datetime.now()

    def _parse_time(self, time_str: str) -> datetime:
        today = self._now().date()
        h, m = map(int, time_str.split(":"))
        return datetime(today.year, today.month, today.day, h, m)


# ============================================================
# SIMULATION MODE (paper trading, no real orders)
# ============================================================

class GapFadeSimulator(GapFadeAutoTrader):
    """Paper trading: no real orders, uses Yahoo for quotes"""

    def connect(self):
        self.log.info("SIMULATION MODE - No real orders")
        self.yahoo.connect()

    def disconnect(self):
        pass

    def _compute_stock_features(self, signals):
        """Compute per-stock features for Model C scoring."""
        # Load stock history from yesterday_signals tracking
        # For live trading: track recent signals per stock
        if not hasattr(self, "_stock_history"):
            self._stock_history = {}  # {symbol: [(date, prev_close, direction), ...]}

        for sig in signals:
            sym = sig.symbol
            history = self._stock_history.get(sym, [])

            # Stock recent return: compare prev_close to last known close
            if history:
                last_close = history[-1][1]
                sig.stock_recent_ret = (sig.prev_close - last_close) / last_close
            else:
                sig.stock_recent_ret = 0.0

            # Stock drawdown from recent high
            if len(history) >= 2:
                recent_high = max(h[1] for h in history[-5:])
                sig.stock_drawdown = (sig.prev_close - recent_high) / recent_high
            else:
                sig.stock_drawdown = 0.0

            # Signal frequency in last 30 days
            from datetime import timedelta
            cutoff = datetime.now() - timedelta(days=30)
            freq = sum(1 for h in history if h[0] >= cutoff)
            sig.stock_signal_freq = freq

        # Update history with today's signals
        today = datetime.now()
        for sig in signals:
            sym = sig.symbol
            if sym not in self._stock_history:
                self._stock_history[sym] = []
            self._stock_history[sym].append((today, sig.prev_close, sig.direction))
            # Keep only last 60 days
            from datetime import timedelta
            cutoff = today - timedelta(days=60)
            self._stock_history[sym] = [h for h in self._stock_history[sym] if h[0] >= cutoff]

    def _place_entry_order(self, sig: Signal):
        sig.state = PositionState.FILLED
        sig.fill_price = sig.entry_price
        self.active_positions[sig.symbol] = sig
        self.log.info(
            f"  [SIM] ENTER: {sig.symbol} {sig.direction.value} "
            f"{sig.shares} shares @ {sig.entry_price} [{sig.tier}]")

    def send_order(self, *args, **kwargs):
        return ("SIM_OK", 0)

    def _close_sim(self, sig, price, reason):
        if sig.direction == Direction.SHORT:
            sig.pnl = (sig.entry_price - price) * sig.shares
        else:
            sig.pnl = (price - sig.entry_price) * sig.shares
        sig.pnl -= (sig.entry_price + price) * sig.shares * self.config.cost_per_trade
        sig.exit_price = price
        sig.exit_reason = reason
        sig.state = PositionState.EXITED
        self.log.info(
            f"  [SIM] EXIT: {sig.symbol} {sig.direction.value} @ {price} "
            f"[{reason}] PnL={sig.pnl:+,.0f}")
        self.closed_trades.append({
            "time": datetime.now().isoformat(),
            "symbol": sig.symbol, "name": sig.name,
            "direction": sig.direction.value, "tier": sig.tier,
            "shares": sig.shares, "entry": sig.entry_price,
            "exit": price, "reason": reason, "pnl": sig.pnl,
        })
        del self.active_positions[sig.symbol]

    def _force_close_all_sim(self, client):
        symbols = [s for s, sig in self.active_positions.items()
                   if sig.state in (PositionState.FILLED, PositionState.MONITORING)]
        prices = self._fetch_prices(symbols)
        for symbol, sig in list(self.active_positions.items()):
            if sig.state not in (PositionState.FILLED, PositionState.MONITORING):
                continue
            price = prices.get(symbol, 0)
            if price <= 0:
                price = sig.entry_price
            self._close_sim(sig, price, "FORCE_CLOSE")



# ============================================================
# ENTRY POINT
# ============================================================

class GapFadeNowTrader(GapFadeSimulator):
    """Immediate execution: skip time waits, run logic right now"""

    def run(self):
        self.running = True
        self.log.info("=" * 60)
        self.log.info("GAP FADE v3 NOW MODE (immediate, no time wait)")
        self.log.info(f"Capital: {self.config.capital:,.0f}")
        self.log.info(f"Time: {datetime.now().isoformat()}")

        try:
            self.connect()

            # Fetch market history for position scoring
            self._fetch_market_history()
            # Scan immediately
            self.scan_signals()

            if not self.signals:
                self.log.info("No signals right now. Done.")
                return

            # Enter immediately
            self.log.info("  [NOW] Entering at open price...")
            self.confirm_and_enter()

            if not self.active_positions:
                self.log.info("No positions entered. Done.")
                return

            # Monitor with 30-min timeout (for testing)
            self.log.info("  [NOW] Monitoring for 30 min max...")
            self._monitor_now()

            self.daily_report()

        except KeyboardInterrupt:
            self.log.info("Interrupted.")
            self._force_close_all_sim(None)
        except Exception as e:
            self.log.error(f"FATAL: {e}", exc_info=True)
        finally:
            self.running = False
            self.disconnect()

    def _monitor_now(self):
        """Monitor for max 30 minutes, one batched price call per loop"""
        end_time = datetime.now().timestamp() + 1800  # 30 min

        while self.running and datetime.now().timestamp() < end_time:
            symbols = [s for s, sig in self.active_positions.items()
                       if sig.state in (PositionState.FILLED, PositionState.MONITORING)]
            if not symbols:
                break

            prices = self._fetch_prices(symbols)
            for symbol, sig in list(self.active_positions.items()):
                if sig.state not in (PositionState.FILLED, PositionState.MONITORING):
                    continue
                sig.state = PositionState.MONITORING

                price = prices.get(symbol, 0)
                if price <= 0:
                    continue

                should_exit = False
                reason = ""
                armed = sig.sl_price > 0

                if sig.direction == Direction.SHORT:
                    if armed and price >= sig.sl_price:
                        should_exit, reason = True, "STOP_LOSS"
                    elif price <= sig.tp_price:
                        should_exit, reason = True, "TAKE_PROFIT"
                else:
                    if armed and price <= sig.sl_price:
                        should_exit, reason = True, "STOP_LOSS"
                    elif price >= sig.tp_price:
                        should_exit, reason = True, "TAKE_PROFIT"

                if should_exit:
                    self._close_sim(sig, price, reason)

            time.sleep(5)

        # Force close remaining
        self._force_close_all_sim(None)



class GapFadePaperTrader(GapFadeAutoTrader):
    """Paper trading on the REAL Capital account - answers "can this run live?".

    Capital's SKCOM has no simulated-order facility. Verified against the
    installed type library (D:\\CapitalAPI\\CapitalAPI_2.13.59_PythonExample\\元件\\x64\\SKCOM.dll):
    ISKOrderLib exposes 155 members and none of them is a paper / try order.
    The second argument of SendStockStrategyDayTrade is bAsyncOrder, not a
    simulation flag - see the official sample
    PythonExampleV2/Order/TS/TSStrategyOrder/TSStrategyOrder.py:792. The only
    sandbox is SKCenterLib_SetAuthority(2) = 測試環境, which is a different server
    with a different account, so it cannot prove THIS account can trade.

    Paper mode therefore keeps every real dependency and removes only the risk:

      1. Real login, real quote feed, real scan / model / sizing - identical to live.
      2. A real 智慧單 per signal, visible in the Capital App, but sized
         paper_probe_zhang 張 at a price that cannot trade: LONG buys at 跌停,
         SHORT sells at 漲停. If it somehow does fill, the 13:20 time-clear
         flattens it, so the worst case is one 張 of one stock for a few hours.
      3. The real ticket (full 張數, real SL/TP) is simulated internally against
         the live quote feed at paper_poll_sec resolution, which yields the P&L,
         win rate and entry-slippability numbers that decide live feasibility.
    """

    def run(self):
        """Refuse to run outside the session: a night run would scan today's stale
        opening prices, get every order rejected, and report a misleading verdict."""
        now = datetime.now()
        # The start has to match morning_chain.PAPER_FIRST. It is 08:45 now on both
        # sides: on 2026-11-12, 11-16 and 11-17 the 08:55 chain drifted past 09:00
        # and the opening-slippage gate could never be measured, so the launch moved
        # earlier - and the trader refused it (measured 2026-11-19 08:51:19,
        # "outside 08:55-13:25"). The end stays 13:25: after the force-clear there is
        # nothing left to observe.
        start = now.replace(hour=8, minute=45, second=0, microsecond=0)
        # 13:25, not 13:40. A process started after the force-clear has nothing
        # left to observe, and the broker still answers its orders with code 0
        # after the close without checking the day-trade qualification - so an
        # after-hours run used to print "order acceptance 100% PASS" out of
        # nothing (measured 2026-10-28 13:37). Refuse at the door instead.
        stop = now.replace(hour=13, minute=25, second=0, microsecond=0)
        if not (start <= now <= stop):
            print("PAPER MODE needs the live session. Current time "
                  f"{now:%H:%M:%S} is outside 08:45-13:25.")
            print("Run it on a trading day before 09:00 (it waits for the open),")
            print("or use `python gap_fade_auto.py scan` to test the feed only.")
            return 0
        return super().run()

    def connect(self):
        super().connect()
        self.log.info("PAPER MODE - real orders at prices that cannot fill")
        try:
            nCode = self.m_pSKOrder.GetRealBalanceReport(self.user_id, self.account)
            center_code = self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)
            self.log.info(f"  GetRealBalanceReport -> "
                          f"{self.m_pSKCenter.SKCenterLib_GetReturnCodeMessage(nCode)}")
            reply = self._wait_for_timeout_free_balance()
            if reply:
                # It used to be stored as "account_balance" and logged as
                # "account equity". It is neither: this report is per-stock
                # 即時庫存 (manual 4-2-c). The first row is a stock code, not a
                # number of dollars.
                self.exec_stats["realtime_inventory_report"] = reply["text"]
                rows = parse_realtime_inventory(reply["text"])
                q = summarize_daytrade_quota(rows)
                self.exec_stats["daytrade_quota"] = q
                self.log.info(f"  realtime inventory: {len(rows)} stock row(s) "
                              f"received (this report is per-stock inventory, "
                              f"not account equity)")
                if not q["known"]:
                    self.log.info("    no day-trade quota signal: the account "
                                  "returned no inventory rows, which says nothing "
                                  "about the qualification")
                elif q["buyable"] == 0 and q["sellable"] == 0:
                    self.log.warning(
                        f"    ACCOUNT: 可資沖 and 可券沖 are 0 on all {q['rows']} "
                        f"stock(s) the account reports. The broker is telling us, "
                        f"before any order is sent, that this account cannot "
                        f"day-trade. Apply for the qualification (上市 / 上櫃 "
                        f"separately) - every signal will be rejected until then.")
                else:
                    self.log.info(f"    day-trade quota present on "
                                  f"{q['buyable']} stock(s) buyable / "
                                  f"{q['sellable']} sellable")
            else:
                self.log.warning("  no balance data within 6s even though the "
                                 f"request returned {center_code}. This API answers "
                                 "asynchronously and the answer is dispatched only "
                                 "while this thread pumps messages, so this means "
                                 "pump_messages() is not working (pythoncom missing, "
                                 "or the COM apartment changed) - not a session-hours "
                                 "restriction, which is what this used to blame. "
                                 "preflight.py check 'broker report events' tests the "
                                 "same channel. Non-blocking for the three feasibility "
                                 "gates, but without it live cannot see its own orders.")
        except Exception as e:
            self.log.warning(f"  GetRealBalanceReport failed: {e}")

    def _wait_for_timeout_free_balance(self):
        """GetRealBalanceReport answers on the OrderLib OnRealBalanceReport
        event. The old code polled the Reply channel, which is a different
        callback and never carried it - that is why this looked like a
        session-hours restriction. Read the real channel first; keep the Reply
        channel as a fallback in case some host version routes it differently.
        """
        deadline = time.time() + 6.0
        while time.time() < deadline:
            if self._balance_reports:
                b = self._balance_reports[0]
                return {"ts": b["ts"], "text": b["text"]}
            # The balance arrives on OnRealBalanceReport, and that event is only
            # dispatched while this thread pumps (see pump_messages).
            pump_messages(0.5)
            if self._balance_reports:
                b = self._balance_reports[0]
                return {"ts": b["ts"], "text": b["text"]}
            r = self._wait_for_reply(("現金", "cash", "餘額", "balance"),
                                     timeout_sec=1.0)
            if r:
                return r
        if self._balance_reports:
            b = self._balance_reports[0]
            return {"ts": b["ts"], "text": b["text"]}
        return None


    def _wait_for_reply(self, keywords: tuple[str, ...] = (), timeout_sec: float = 6.0):
        """Block until the Reply channel delivers something (optionally matching a
        keyword). Report requests are asynchronous, so without this the balance
        simply never arrives before we disconnect."""
        deadline = time.time() + timeout_sec
        start_r, start_d = len(self._replies), len(self._report_rows)
        while time.time() < deadline:
            for r in self._replies[start_r:]:
                if not keywords or any(k.lower() in r["text"].lower() for k in keywords):
                    return {"ts": r["ts"], "text": r["text"]}
            for d in self._report_rows[start_d:]:
                if d["row"] == "<COMPLETE>":
                    rows = [x["row"] for x in self._report_rows[start_d:] if x["row"] != "<COMPLETE>"]
                    if rows and (not keywords or any(k.lower() in "\n".join(rows).lower() for k in keywords)):
                        return {"ts": d["ts"], "text": "\n".join(rows)}
                if not keywords and d["row"]:
                    return {"ts": d["ts"], "text": d["row"]}
            pump_messages(0.25)
        return None

    def _send_canary(self):
        """Exercise the accepted-order path when nothing was accepted.

        Without it a day like 2026-10-28 (every short rejected with 924) leaves
        zero orders on the broker's side, so GetTSSmartStrategyReport has nothing
        to answer and the whole status/fill channel stays unverified going into
        live. The canary is 1 張 現股買 at 跌停: it is accepted, it is visible in
        the Capital App, it cannot fill, and the 13:20 time-clear removes it.

        Skipped entirely when paper_send_probe_orders is False - the canary is a
        real 現股買, and a buy at 跌停 does fill if the stock goes limit-down.
        """
        if not getattr(self.config, "paper_send_probe_orders", True):
            self.log.info("  [CANARY] probe orders are OFF; nothing sent, so the "
                          "accept-rate and smart-order gates stay NOT TESTED")
            return
        cands = [s for s in self.signals if s.direction == Direction.LONG]
        if not cands:
            cands = list(self.signals)
        if not cands:
            self.log.warning("  [CANARY] no candidates left, cannot test the "
                             "accepted-order path")
            return
        # Cheapest 1 張 first: the point is a cheap, guaranteed-safe acceptance.
        cands.sort(key=lambda s: (s.open_price or 0) * 1000)
        sig = cands[0]
        if sig.direction != Direction.LONG:
            # The fallback exists only to get an order ACCEPTED, and only a
            # 現股買 can clear the 無券當沖 wall. Work on a copy so the real
            # signal keeps its direction for the simulated book.
            import copy as _copy
            sig = _copy.copy(sig)
            sig.direction = Direction.LONG
            sig.state = PositionState.PENDING
        probe = self._probe_price(sig)
        real_entry, real_shares = sig.entry_price, sig.shares
        sig.entry_price = probe
        sig.shares = self.config.paper_probe_zhang * 1000
        self.log.info(f"  [CANARY] nothing was accepted today; sending 1 張 "
                      f"{sig.symbol} 現股買 @ {probe} (cannot fill) purely to "
                      f"prove the accepted-order + smart-report path")
        sig._canary = True
        try:
            self._place_entry_order(sig)
        finally:
            sig.entry_price, sig.shares = real_entry, real_shares
        accepted = [o for o in self.exec_stats.get("orders", [])
                    if o.get("ack_code") == 0]
        if accepted:
            self.log.info(f"  [CANARY] accepted - smart order exists. Querying "
                          f"its state; the answer arrives on "
                          f"OnTSSmartStrategyReport.")
            self.request_smart_report()
            for _ in range(10):
                if self._smart_reports:
                    # Decode rather than paste the raw row: the point of the
                    # canary is to prove live can read its own order state, and a
                    # row nobody can parse proves nothing.
                    self._log_smart_status()
                    break
                pump_messages(1)
            else:
                self.log.warning("  [CANARY] order accepted but no smart report "
                                 "row within 10s - the status channel is still "
                                 "unproven. Re-check during the session.")

    def _paper_state_path(self) -> Path:
        p = self.config.equity_state_path
        return p.with_name(p.stem + "_paper.json")

    def _load_equity_state(self):
        """Paper reads only its own state file.

        The drawdown brake is driven by peak/current equity. If a simulated day
        leaked into the file `live` reads, the next live session would start
        already braked. That is the same trap as the sim residue fixed in
        LIVE_READINESS 8.2; paper is just a newer source of it.
        """
        path = self._paper_state_path()
        if not path.exists():
            self.log.info("  no paper equity state - starting from config.capital "
                          f"({self.config.capital:,.0f}); live's "
                          f"{self.config.equity_state_path.name} is not read here")
            return
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            self._peak_equity = state.get("peak_equity", self.config.capital)
            self._current_equity = state.get("current_equity", self.config.capital)
            self._withdrawn = state.get("withdrawn", 0.0)
            self.log.info(f"  Loaded PAPER equity state: peak={self._peak_equity:,.0f} "
                          f"current={self._current_equity:,.0f}")
        except Exception as e:
            self.log.warning(f"  paper equity state unreadable: {e}")

    def _save_equity_state(self):
        """Persist to the paper file only - never to the one `live` reads."""
        path = self._paper_state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                "peak_equity": self._peak_equity,
                "current_equity": self._current_equity,
                "withdrawn": self._withdrawn,
                "updated": datetime.now().isoformat(),
                "note": "paper mode - simulated PnL, deliberately NOT used by live",
            }, indent=2), encoding="utf-8")
            self.log.info(f"  equity state -> {path.name} "
                          f"(live's {self.config.equity_state_path.name} untouched)")
        except Exception as e:
            self.log.warning(f"  paper equity state not saved: {e}")

    def _probe_price(self, sig: Signal) -> float:
        """A limit price that cannot trade: 跌停 for a buy, 漲停 for a sell."""
        limit_up, limit_down = calc_price_limits(sig.prev_close)
        return limit_down if sig.direction == Direction.LONG else limit_up

    def _place_entry_order(self, sig: Signal):
        """Send the risk-free probe order, keep the real ticket for simulation."""
        real_entry, real_shares = sig.entry_price, sig.shares
        sig._real_entry = real_entry
        sig._real_shares = real_shares
        sig._slip_measured = False

        probe = self._probe_price(sig)
        if not getattr(self.config, "paper_send_probe_orders", True):
            self.log.info(
                f"  [PAPER] {sig.symbol} intended ticket: {real_shares:,} shares "
                f"@ {real_entry} SL={sig.sl_price} TP={sig.tp_price} "
                f"-> probe orders are OFF, nothing sent to the broker")
            # Nothing exists at the broker, so the simulated ticket IS the
            # position. The parent sets FILLED on an accepted ack; skipping the
            # send leaves the signal PENDING, and monitor_positions() filters on
            # FILLED/MONITORING - measured 2026-11-02 09:10, where 7 booked
            # tickets produced "All paper positions resolved." at the open and a
            # zero-trade report in 27 seconds.
            sig.state = PositionState.FILLED
        else:
            self.log.info(
                f"  [PAPER] {sig.symbol} intended ticket: {real_shares:,} shares "
                f"@ {real_entry} SL={sig.sl_price} TP={sig.tp_price} "
                f"-> sending {self.config.paper_probe_zhang} 張 @ {probe} (cannot fill)")
            sig.entry_price = probe
            sig.shares = self.config.paper_probe_zhang * 1000
            super()._place_entry_order(sig)
            # Restore the real ticket so _mark_exit prices the trade we WOULD have done.
            sig.entry_price = real_entry
            sig.shares = real_shares

        # Register the SIMULATED ticket no matter what the probe order did.
        # The probe is priced so it can never fill, and the broker can also
        # reject it outright - on 2026-10-28 every SHORT came back as
        # error 924 "投資人未具有上市/上櫃股票當沖資格(無券當沖)". If registering
        # depended on the probe being accepted, run() would log "No positions
        # entered. Done." and skip the whole simulated session, so paper would
        # produce zero feasibility data on exactly the days that most need
        # explaining. The rejection is still counted honestly: the
        # submit-acceptance gate reads exec_stats["orders"], which the parent
        # already filled with ack_code / msg.
        if sig.state == PositionState.CANCELLED:
            rec = next((r for r in reversed(self.exec_stats.get("orders", []))
                        if r["symbol"] == sig.symbol), None) or {}
            why = str(rec.get("broker_msg") or rec.get("msg", ""))
            self.log.info(f"  [PAPER] {sig.symbol} probe rejected "
                          f"code={rec.get('ack_code')} {why[:150]}")
            self.log.info(f"  [PAPER] {sig.symbol} simulating the intended ticket "
                          f"anyway; the rejection is counted as a submit failure")
            sig.state = PositionState.FILLED
        self.active_positions[sig.symbol] = sig

    def _measure_entry_slippage(self, prices: dict):
        """First observable price vs the intended entry - the number the backtest
        cannot know. Positive = worse than the backtest entry."""
        # The timestamp is part of the measurement: a value taken minutes after
        # the open describes a late start, not the live path.
        t_obs = time.time()
        for sym, price in prices.items():
            sig = self.active_positions.get(sym)
            if sig is None or getattr(sig, "_slip_measured", True):
                continue
            if not price or not getattr(sig, "_real_entry", 0):
                continue
            sig._slip_measured = True
            raw = (price - sig._real_entry) / sig._real_entry
            adverse = raw if sig.direction == Direction.LONG else -raw
            self.exec_stats.setdefault("entry_slippage", []).append(
                {"symbol": sym, "intended": sig._real_entry, "observed": price,
                 "adverse_pct": adverse * 100,
                 "after_open_sec": t_obs - self.exec_stats.get("t_open", t_obs)})
            self.log.info(f"  [PAPER] {sym} entry check: intended {sig._real_entry} "
                          f"vs first price {price} -> adverse {adverse*100:+.2f}%")

    def monitor_positions(self):
        """Simulated fills driven by the real quote feed."""
        from datetime import timedelta
        self.log.info("=" * 60)
        self.log.info("STEP 3: PAPER monitoring - real quotes, simulated fills")
        poll = self.config.paper_poll_sec
        force_dt = self._parse_time(self.config.force_exit_time)
        end_dt = force_dt + timedelta(minutes=5)
        first_poll = True
        # Between exits this session is silent, and these logs are what gets
        # reviewed afterwards to decide whether live behaved as modelled. A
        # heartbeat makes "is it still polling, and how fast did a round take"
        # answerable from the log alone instead of inferred from the process
        # still existing.
        heartbeat_sec = 300.0
        next_beat = time.time() + heartbeat_sec
        self._canary_done = False

        while self.running:
            now = self._now()
            if now >= end_dt:
                self.log.info("  Session window over.")
                break
            open_sigs = [sig for sig in self.active_positions.values()
                         if sig.state in (PositionState.FILLED, PositionState.MONITORING)]
            if not open_sigs:
                self.log.info("  All paper positions resolved.")
                break

            t_fetch = time.time()
            prices = self._fetch_prices([sig.symbol for sig in open_sigs])
            fetch_sec = time.time() - t_fetch
            # A session that began after 09:00 cannot know WHEN a level was
            # crossed. Settling such a position at the observed price invents a
            # fill that never happened, so it is settled at the level instead and
            # tagged PRESTART to keep it out of any comparison with the backtest.
            #
            # This is deliberately NOT tied to first_poll. On 2026-10-28 the
            # first poll returned no prices for two names, so their first real
            # observation happened on a later iteration, late_start was already
            # False, and two invented stop-losses (-50,533) went into the book
            # untagged while the report's own _PRESTART warning stayed silent.
            # The honest unit is "the first price ever seen for THIS position".
            late_session = (time.time() - self.exec_stats.get("t_open", time.time())) > 60
            # Measure on EVERY poll, not only the first. _measure_entry_slippage
            # marks each signal once (_slip_measured), so this still records
            # exactly one reading per position - but now it records it at that
            # position's first observable price even when that price arrives a
            # poll late. Tied to first_poll, a name whose quote arrives late
            # silently drops out of the slippage sample, and that is the one
            # gate paper can measure without the day-trade qualification.
            self._measure_entry_slippage(prices)
            first_poll = False

            if time.time() >= next_beat:
                next_beat = time.time() + heartbeat_sec
                self.log.info(f"  [PAPER HEARTBEAT] {now:%H:%M:%S} "
                              f"open={len(open_sigs)} round_trip={fetch_sec*1000:.0f}ms")
                # Second witness: ask the broker what it thinks our smart orders
                # did. In paper mode the probe orders are rejected, so an empty
                # report is the correct answer - what matters is that the channel
                # is proven to deliver before anything is traded for real.
                self.request_smart_report()
                # Requesting is not enough - the rows are only worth anything if
                # they are decoded and written down before the session ends.
                pump_messages(3.0)
                self._log_smart_status()
                if (self.config.paper_canary and not self._canary_done
                        and not any(o.get("ack_code") == 0
                                    for o in self.exec_stats.get("orders", []))):
                    self._canary_done = True
                    self._send_canary()
                for sig in open_sigs:
                    px = prices.get(sig.symbol)
                    if not px:
                        self.log.info(f"      {sig.symbol}: no quote this round")
                        continue
                    if sig.direction == Direction.SHORT:
                        to_sl = (sig.sl_price - px) / px * 100
                        to_tp = (sig.tp_price - px) / px * 100
                    else:
                        to_sl = (px - sig.sl_price) / px * 100
                        to_tp = (px - sig.tp_price) / px * 100
                    self.log.info(
                        f"      {sig.symbol} {sig.direction.value} px={px} "
                        f"entry={sig.entry_price} SL={sig.sl_price}({to_sl:+.2f}%) "
                        f"TP={sig.tp_price}({to_tp:+.2f}%)")

            force = now >= force_dt
            for sig in open_sigs:
                price = prices.get(sig.symbol)
                if not price:
                    continue
                if force:
                    self._mark_exit(sig, price, "FORCE_CLOSE")
                    continue
                # First price ever observed for this position: if a level is
                # already through at that instant, we never saw it get crossed.
                first_px = not getattr(sig, "_px_observed", False)
                sig._px_observed = True
                invented = first_px and late_session
                # sl_price 0 means no stop leg was ever armed (a limit-bound
                # position under limit_lock_rule="hold"). Comparing against 0
                # would call every tick above zero a stop, which is how an
                # unarmed stop would silently become an instant exit.
                armed = sig.sl_price > 0
                if sig.direction == Direction.SHORT:
                    hit_sl, hit_tp = armed and price >= sig.sl_price, price <= sig.tp_price
                else:
                    hit_sl, hit_tp = armed and price <= sig.sl_price, price >= sig.tp_price
                # A poll that crosses both levels takes the stop: the intra-poll
                # order is unknown, so assume the worse outcome.
                if hit_sl:
                    if invented:
                        self._mark_exit(sig, sig.sl_price, "STOP_LOSS_PRESTART")
                    else:
                        self._mark_exit(sig, price, "STOP_LOSS")
                elif hit_tp:
                    if invented:
                        self._mark_exit(sig, sig.tp_price, "TAKE_PROFIT_PRESTART")
                    else:
                        self._mark_exit(sig, price, "TAKE_PROFIT")
            # The monitoring loop is where a live session would learn its own
            # order state. Sleeping here instead of pumping is what kept the
            # status channel dark for every session so far.
            pump_messages(poll)

    def daily_report(self):
        super().daily_report()
        self._paper_report()

    def _smart_status_summary(self) -> dict:
        """Decode every smart-order report received so far, newest state per order.

        This has to happen DURING the session: bstrDate is ignored, so the broker
        only answers for today (measured 2026-10-28 14:45 with the documented
        YYYYMMDD format - all three variants returned today's rows). Anything not
        captured by the close cannot be reconstructed afterwards.

        Returns orders / unparsed plus the buckets the feasibility report needs:
        by_status, filled (41 or 成交數量>0), triggered (37/38 - the smart order
        fired our SL/TP and sent a real order), rejected (33/39/40).

        filled and triggered are the two things live actually has to prove: that a
        stop-loss condition we set really fires, and that we can see the fill. A
        session where every row is 32 proves the channel works but proves nothing
        about execution, so the report must say which of the two it saw.
        """
        latest, unparsed = {}, []
        for r in getattr(self, "_smart_reports", []) or []:
            d = parse_smart_strategy_report(r.get("row", ""))
            if not d["parsed"]:
                if d.get("raw") and not d.get("ignorable"):
                    unparsed.append(d["raw"])
                continue
            latest[d["order_id"]] = d
        by_status, filled, triggered, rejected = {}, [], [], []
        for oid, d in latest.items():
            code = d.get("status_code")
            by_status[code] = by_status.get(code, 0) + 1
            if d.get("filled"):
                filled.append(oid)
            if code in (37, 38):
                triggered.append(oid)
            if code in (33, 39, 40):
                rejected.append(oid)
        return {"orders": latest, "unparsed": unparsed, "by_status": by_status,
                "filled": filled, "triggered": triggered, "rejected": rejected}

    def _log_smart_status(self):
        s = self._smart_status_summary()
        orders = s["orders"]
        if not orders and not s["unparsed"]:
            self.log.info("  [SMART STATUS] no smart-order report received")
            return s
        by_status = s["by_status"]
        self.log.info(f"  [SMART STATUS] {len(orders)} order(s) reported | "
                      f"by status: " + ", ".join(
                          f"{k} {SMART_STATUS.get(k, '?')} x{v}" for k, v in sorted(
                              (x for x in by_status.items() if x[0] is not None),
                              key=lambda kv: str(kv[0])))
                      + (f" | {len(s['unparsed'])} row(s) could not be decoded"
                         if s["unparsed"] else ""))
        for d in orders.values():
            self.log.info(
                f"    {d['symbol']} {d['side']} {d['order_kind_text']} "
                f"price={d.get('limit_price')} qty={d.get('qty_zhang')}張 "
                f"→ {d.get('status_code')} {d.get('status_text')} "
                f"filled={d.get('filled_qty')} (order {d['order_id']}, "
                f"{d.get('exchange')})")
        filled = [d for d in orders.values() if d.get("filled")]
        if filled:
            self.log.warning(
                f"    the broker reports {len(filled)} order(s) FILLED. In paper "
                f"mode the probes are priced not to fill - if this is a probe, "
                f"the zero-risk assumption is wrong and the position is real.")
        return s

    def _paper_report(self):
        import statistics as st
        # pct() below falls back to max() under 20 samples, so a p90 gate cannot
        # be called before that many orders exist.
        MIN_ACK_SAMPLES = 20
        self.log.info("=" * 60)
        self.log.info("LIVE FEASIBILITY REPORT (paper)")

        # The canary is 1 張 現股買 sent only to exercise the accepted-order and
        # smart-report path. It is not a strategy order, and a 現股買 clears the
        # 無券當沖 wall that the strategy's SHORT orders hit, so letting it into
        # the acceptance gate can turn "nothing tradeable" into "100% accepted".
        all_orders = self.exec_stats.get("orders", [])
        canaries = [o for o in all_orders if o.get("canary")]
        orders = [o for o in all_orders if not o.get("canary")]
        # A 924 is the account saying "you do not hold the day-trade
        # qualification". It says nothing about the order path, so it leaves the
        # acceptance denominator and is reported on its own axis below.
        qual_blocked = [o for o in orders if _is_qual_rejection(o)]
        eligible = [o for o in orders if not _is_qual_rejection(o)]
        # Accepted and rejected acks are different measurements. The
        # "ack p90 < 2000ms PASS" on 2026-10-28 was computed from six acks that
        # were ALL 924 rejections - it said nothing about the accepted path, and
        # that is the one live depends on.
        acc_acks = [o["ack_latency"] for o in orders
                    if o.get("ack_code") == 0 and o.get("ack_latency")]
        rej_acks = [o["ack_latency"] for o in orders
                    if o.get("ack_code") not in (0, None) and o.get("ack_latency")]
        codes = [o.get("ack_code") for o in orders]
        accepted = [o for o in orders if o.get("ack_code") == 0]
        # The acceptance gate measures only orders the account was allowed to
        # try in the first place.
        rejected = [o for o in eligible if o.get("ack_code") != 0]
        slips = [x["adverse_pct"] for x in self.exec_stats.get("entry_slippage", [])]
        trades = self.closed_trades

        def pct(v, q):
            return st.quantiles(v, n=100)[min(99, int(q * 100) - 1)] if len(v) >= 20 else (max(v) if v else 0.0)

        checks = []
        self.log.info(f"  Strategy orders: {len(codes)} | accepted: "
                      f"{len(codes)-len(rejected)} | rejected: {len(rejected)}"
                      + (f"  (plus {len(canaries)} canary, reported separately)"
                         if canaries else ""))
        for o in [x for x in orders if x.get("ack_code") not in (0, None)]:
            why = str(o.get("broker_msg") or o.get("msg", ""))
            axis = "ACCOUNT" if _is_qual_rejection(o) else "REJECT"
            self.log.info(f"    {axis} {o['symbol']}: code={o['ack_code']} {why[:120]}")
        # Two different questions get two different answers here.
        #   ACCOUNT   - does this account hold the broker's day-trade
        #               qualification? Granted by application; 上市 and 上櫃 are
        #               approved separately. Nothing about the strategy is judged.
        #   TECHNICAL - does the submit/ack/status path actually work?
        # Folding the first into the second made the 2026-10-28 run report
        # "not-live-ready" for a reason no code change can fix, and hid the fact
        # that the accept path was never measured at all.
        blockers = []
        account_blockers = []
        # Technical gates that cannot be measured *because* the account refused
        # every order. They keep their checks at NOT TESTED (so the verdict stays
        # conservative) but they are not findings about the integration.
        unmeasurable = []

        def group(items):
            out = {}
            for o in items:
                key = str(o.get("broker_msg") or o.get("msg", ""))[:90].strip()
                out[key] = out.get(key, 0) + 1
            return sorted(out.items(), key=lambda kv: -kv[1])

        for key, n in group(qual_blocked):
            self.log.warning(f"  ACCOUNT: {n}/{len(codes)} orders refused by the "
                             f"broker's day-trade qualification: {key}")
            need = " / ".join(x for x in ("上市", "上櫃") if x in key) or "上市 / 上櫃"
            self.log.warning(
                f"    -> the account does not hold the {need} 無券當沖 qualification. "
                "Apply for it; the two markets are approved separately, so one can "
                "work while the other does not. This is an ACCOUNT blocker: the "
                "strategy and the integration are not being judged, and until it "
                "is on the accept path cannot even be measured.")
            account_blockers.append(f"broker qualification missing: {key}")

        for key, n in group(rejected):
            if n < 2:
                continue
            self.log.warning(f"  SYSTEMIC: {n}/{len(eligible)} orders rejected for the "
                             f"same reason: {key}")
            blockers.append(f"systemic order rejection x{n}: {key}")
        # An order sent outside the session comes back ack_code 0 with an empty
        # message (measured 2026-10-28 13:37, after the close). The broker does
        # not check the day-trade qualification then, so treating that as a pass
        # would turn "we never asked the market" into "the account works".
        subs = [o.get("submit_ts") for o in orders if o.get("submit_ts")]
        off_hours = [t for t in subs if not _in_trading_session(t)]

        if not codes:
            extra = (f" (only the {len(canaries)} canary probe)" if canaries else "")
            self.log.warning(
                f"  order acceptance: NOT TESTED. No strategy order was sent"
                f"{extra}. A canary is a 現股買: it clears the 無券當沖 wall the "
                f"strategy's SHORT entries hit, so it cannot say the strategy is "
                f"acceptable.")
            checks.append(("order acceptance [NOT TESTED - no strategy order sent]", False))
            blockers.append("no strategy order sent - acceptance unmeasured")
        elif off_hours:
            when = datetime.fromtimestamp(min(off_hours)).strftime("%H:%M:%S")
            self.log.warning(
                f"  order acceptance: NOT TESTED. {len(off_hours)}/{len(codes)} "
                f"orders were sent outside the trading session (earliest {when}). "
                f"The broker answers code 0 after the close without checking the "
                f"day-trade qualification, so the {len(accepted)} "
                f"'accepted' orders above prove nothing about live behaviour.")
            checks.append(("order acceptance [NOT TESTED - sent outside market hours]", False))
            blockers.append(
                f"acceptance unmeasurable: {len(off_hours)}/{len(codes)} orders "
                f"sent outside 09:00-13:30 (earliest {when})")
        elif not eligible:
            self.log.warning(
                f"  order acceptance: NOT TESTED. All {len(qual_blocked)} strategy "
                f"orders were refused by the account's day-trade qualification "
                f"(924), so the accept path was never exercised. This is not a "
                f"technical failure and it disappears the day the qualification "
                f"is granted.")
            checks.append(("order acceptance [NOT TESTED - account qualification "
                           "blocked every order]", False))
        else:
            checks.append(("order acceptance 100%", not rejected and bool(eligible)))

        # The account axis gets its own line so "not live-ready" can be read
        # without guessing which half is broken.
        if not codes:
            checks.append(("account: day-trade qualification [NOT TESTED - no order sent]", False))
        elif qual_blocked:
            self.log.warning(f"  account readiness: MISSING. {len(qual_blocked)}/"
                             f"{len(codes)} orders refused for lacking the day-trade "
                             f"qualification. Action: apply with the broker (上市 and "
                             f"上櫃 separately).")
            checks.append(("account: day-trade qualification held", False))
        else:
            self.log.info(f"  account readiness: OK, {len(accepted)} order(s) the "
                          f"qualification would have refused were accepted.")
            checks.append(("account: day-trade qualification held", True))

        def show_ack(tag, v):
            self.log.info(f"    {tag}: n={len(v)} p50 {st.median(v)*1000:.0f}ms "
                          f"max {max(v)*1000:.0f}ms")
            if len(v) >= 2:
                # The first order after connect is the one sent at 09:00. On
                # 2026-10-28 it took 1865ms while the five after it took
                # 92-128ms. One observation is not proof, but it is the order
                # that matters most, so it gets its own line every time.
                self.log.info(f"      first after connect {v[0]*1000:.0f}ms vs the "
                              f"rest p50 {st.median(v[1:])*1000:.0f}ms")

        if not (acc_acks or rej_acks):
            checks.append(("ack measured", False))
        elif off_hours:
            self.log.warning(
                "  submit->ack: NOT TESTED. Same reason - an after-hours ack is "
                "not the latency the exchange will give. The readings below are "
                "printed for reference only.")
            if rej_acks:
                show_ack("(after-hours) submit->ack REJECTED", rej_acks)
            if acc_acks:
                show_ack("(after-hours) submit->ack ACCEPTED", acc_acks)
            checks.append(("ack latency [NOT TESTED - sent outside market hours]", False))
        elif not acc_acks:
            self.log.warning(
                f"  submit->ack: NOT TESTED for the accepted path. All "
                f"{len(rej_acks)} acks were rejections. A rejected order answers "
                f"fast - that is not the path live uses, so this cannot be a pass.")
            show_ack("submit->ack REJECTED", rej_acks)
            checks.append(("ack p90 < 2000ms [NOT TESTED - no accepted order to time]", False))
            if qual_blocked and len(qual_blocked) == len(orders):
                unmeasurable.append(
                    "accept-path latency - every order was refused by the account "
                    "qualification (924), so nothing was ever accepted to time")
            else:
                blockers.append("no accepted order to time - accept-path latency unmeasured")
        elif len(acc_acks) < MIN_ACK_SAMPLES:
            # pct() falls back to max() below 20 samples, so with n=6 the "p90"
            # printed here IS the maximum. On 2026-10-28 that made a PASS out of
            # six orders. Report the numbers, but do not call it a pass.
            self.log.warning(
                f"  submit->ack: NOT TESTED. n={len(acc_acks)} accepted orders is "
                f"below the {MIN_ACK_SAMPLES} this gate is sized for; with "
                f"n={len(acc_acks)} the p90 estimate IS the maximum, so passing "
                f"would be luck.")
            show_ack("(reference) submit->ack ACCEPTED", acc_acks)
            checks.append((f"ack p90 < 2000ms [NOT TESTED - n={len(acc_acks)} < "
                           f"{MIN_ACK_SAMPLES}]", False))
        else:
            show_ack("submit->ack ACCEPTED", acc_acks)
            self.log.info(f"  submit->ack p90 {pct(acc_acks,0.9)*1000:.0f}ms")
            checks.append(("ack p90 < 2000ms", pct(acc_acks, 0.9) < 2.0))

        if canaries:
            acc = [o for o in canaries if o.get("ack_code") == 0]
            rows = len(getattr(self, "_smart_reports", []) or [])
            self.log.info(f"  canary: {len(canaries)} sent | {len(acc)} accepted | "
                          f"{rows} smart-report row(s) received")
            if acc and not rows:
                self.log.warning(
                    "    the order was accepted but the broker sent no status. "
                    "This is the channel live needs to see its own smart orders "
                    "(fill price, whether SL/TP fired). Still unproven.")
            checks.append(("canary: an accepted order produced a smart-report row",
                           bool(acc) and rows > 0))

        # The status channel is the thing live needs most and has never shown:
        # what an order actually did. Receiving a row is not enough - it has to
        # decode, because the row layout differs from the manual by two fields.
        smart = self._log_smart_status()
        if smart["orders"] or smart["unparsed"]:
            bad = len(smart["unparsed"])
            self.log.info(f"  smart-order status: {len(smart['orders'])} decoded, "
                          f"{bad} not decoded")
            checks.append(("smart-order rows decode", bad == 0 and bool(smart["orders"])))
            if bad:
                blockers.append(f"{bad} smart-order row(s) could not be decoded - "
                                "the row layout may have changed since 2026-10-28")

        # Decoding the channel is not the end of it. The two things live has to
        # show are that a stop-loss/take-profit condition we set actually FIRES
        # (status 37/38) and that a fill becomes visible (41 or 成交數量>0). A
        # session where every row is 32 shows the channel works and shows nothing
        # about execution - and every session so far has been exactly that,
        # because the probe prices are deliberately unreachable. Say which one
        # happened instead of letting a decoded channel read as a pass.
        if smart["orders"]:
            seen = sorted((k, v) for k, v in smart["by_status"].items() if k is not None)
            self.log.info(f"  smart-order states seen: "
                          + ", ".join(f"{k} {SMART_STATUS.get(k, '?')} x{v}"
                                      for k, v in seen)
                          + f" | triggered (SL/TP fired): {len(smart['triggered'])} "
                          f"| broker-confirmed fills: {len(smart['filled'])}")
            if not smart["triggered"] and not smart["filled"]:
                self.log.warning(
                    "    every row is a pre-trigger state. The channel is readable "
                    "but no stop-loss/take-profit condition has been observed firing "
                    "and no fill has been observed. Probe orders sit at unreachable "
                    "prices by design, so this is NOT a pass - it is the next thing "
                    "to measure, and it needs real tickets (and the day-trade "
                    "qualification) to become measurable.")
                checks.append(("smart-order trigger or fill observed [NOT TESTED - "
                               "only pre-trigger states were seen]", False))
                # Deliberately NOT added to `blockers`: probe orders sit at
                # unreachable prices by design, so paper mode will essentially never
                # see a trigger. Putting a permanent structural fact in the blockers
                # list would read like something broke today. The NOT TESTED check
                # above is what keeps the verdict honest, and the counts below are
                # what the 13:32 report reads.

        # The gate used to be "adverse p90 < 0.5 pct", which is WRONG and would
        # have failed every normal day: measured on 2026 1-minute data the
        # opening price is readable at p50 +10s and acting then costs +0.098 pct
        # adverse on average with p90 +1.408 pct (11,157 shorts). That is the
        # normal case, not a failure. What matters is the cost RELATIVE to the
        # edge. Measured relationship: the raw adverse overstates the damage to
        # the whole trade by ~2.5x (raw +0.098 pct becomes a net -0.039 pp on
        # the trade, because the exit shifts with the entry), and the edge on
        # the trades the strategy actually takes is 0.382 pct/trade. So the
        # honest gate is: net cost < 25 pct of the edge.
        EDGE_PER_TRADE = 0.382      # pct, measured 2026, top-10 signals per day
        NET_FROM_RAW = 0.40         # net trade cost / raw adverse entry slippage
        delays = [x.get("after_open_sec") for x in self.exec_stats.get("entry_slippage", [])
                  if x.get("after_open_sec") is not None]
        late_start = bool(delays) and st.median(delays) > 60
        if slips and late_start:
            self.log.warning(
                f"  entry slippability: NOT TESTED under live conditions. This "
                f"process first read prices {st.median(delays):.0f}s after "
                f"09:00:00, so the {len(slips)} readings below (mean adverse "
                f"{st.mean(slips):+.2f}%) measure a late start, not the live path. "
                f"Start before 09:00 to measure the real thing.")
            checks.append(("entry slippable [NOT TESTED - started after the open]", False))
            blockers.append(
                f"slippage unmeasurable: first price read {st.median(delays):.0f}s "
                f"after 09:00")
        elif slips:
            adverse = [x for x in slips if x > 0]
            mean_adv = st.mean(slips)
            net = mean_adv * NET_FROM_RAW
            share = net / EDGE_PER_TRADE * 100
            if not self.config.entry_at_open:
                self.log.info("  anchor note: the number below is our intended price "
                              "vs the next market price.")
                self.log.info("    Under path B the intended price IS a market price, "
                              "so near zero here is expected")
                self.log.info("    and is not evidence about the entry. The entry cost "
                              "against the open is the")
                self.log.info("    entry price vs the open line below.")
            self.log.info(f"  entry slippability: n={len(slips)} | adverse p50 "
                          f"{st.median(slips):+.2f}% p90 {pct(slips,0.9):+.2f}% | "
                          f"filled worse than intended: {len(adverse)}/{len(slips)}")
            self.log.info(f"  implied net cost on the trade ~{net:.3f}% "
                          f"({NET_FROM_RAW:.2f} x raw adverse, measured relationship) "
                          f"= {share:.0f}% of the {EDGE_PER_TRADE:.3f}% per-trade edge")
            self.log.info("    baseline from 2026 1-minute data: mean +0.098%, "
                          "p90 +1.408% -> a day near that is NORMAL, not a failure")
            ent = [float(x.get("adverse_pct", 0)) for x in
                   self.exec_stats.get("entry_cost_vs_open", [])]
            if ent:
                self.log.info(f"  entry price vs the open (path B, n={len(ent)}): "
                              f"p50 {st.median(ent):+.3f}% p90 {pct(ent,0.9):+.3f}% "
                              f"mean {st.mean(ent):+.3f}%")
                self.log.info("    this is the number the backtest charges as a "
                              "measured ENTRY_COST table;")
                self.log.info("    compare it against that table instead of "
                              "assuming either one.")
            dly = self.exec_stats.get("scan_delay_sec") or 0.0
            if dly:
                self.log.info(f"    measured with scan_delay_sec={dly:.0f}s "
                              f"(applied={self.exec_stats.get('scan_delay_applied')}) "
                              "- this number belongs to that entry time, not to the "
                              "strategy in general")
            self.log.info(f"    entry mode: "
                          f"{'open price (C arm)' if self.config.entry_at_open else 'quote at +' + format(float(self.config.entry_delay_sec), '.0f') + 's (path B)'} "
                          f"(applied={self.exec_stats.get('entry_delay_applied')})")
            checks.append((f"delay cost < 25% of the per-trade edge "
                           f"(raw adverse mean < {0.25*EDGE_PER_TRADE/NET_FROM_RAW:.3f}%)",
                           mean_adv < 0.25 * EDGE_PER_TRADE / NET_FROM_RAW))
        else:
            self.log.info("  entry slippability: not measured (no positions)")
            checks.append(("entry slippable", False))

        curve = self.exec_stats.get("entry_curve") or {}
        if curve:
            self.log.info("  entry timing curve - what acting at +Ns after 09:00:00 "
                          "would have cost, on today's signal set. Adverse is signed "
                          "POSITIVE = WORSE than the exchange opening price.")
            self.log.info("    +sec  reach  adverse_p50  adverse_p90   SHORT_p50    LONG_p50")
            for r in _wait_curve_summary(curve):
                if not r["n"]:
                    cells = f"{'-':>12} {'-':>12} {'-':>10} {'-':>10}"
                else:
                    sp = f"{r['short_p50']:>10.3f}" if r["short_p50"] is not None else f"{'-':>10}"
                    lp = f"{r['long_p50']:>10.3f}" if r["long_p50"] is not None else f"{'-':>10}"
                    ap9 = r["adverse_p90"] if r["adverse_p90"] is not None else r["adverse_p50"]
                    cells = f"{r['adverse_p50']:>12.3f} {ap9:>12.3f} {sp} {lp}"
                self.log.info(f"    +{r['offset_sec']:<4} {r['n']:>5} {cells}")
            self.log.info("      'reach' counts wanted names with a readable print AT OR AFTER "
                          "that offset - a name that first prints at +8s is not tradeable at "
                          "+2s. Read the SHORT/LONG columns against the per-trade edge "
                          f"({EDGE_PER_TRADE:.3f}%) before changing scan timing (11.15).")
        else:
            self.log.info("  entry timing curve: NOT RECORDED (the recorder did not run "
                          "this session, so the wait-vs-go question stays unmeasured)")

        sigs = getattr(self, "signals", None) or []
        flags = self.exec_stats.get("day_trade_flags") or {}
        if flags and sigs:
            counts = {0: 0, 1: 0, 2: 0, -1: 0}
            short_blocked = 0
            for sig in sigs:
                v = int(getattr(sig, "day_trade", -1))
                counts[v] = counts.get(v, 0) + 1
                d = str(getattr(sig.direction, "value", sig.direction)).upper()
                if d == "SHORT" and v != 2:
                    short_blocked += 1
            self.log.info("  day-trade permission, read from the broker's own quote feed "
                          "(nDayTrade). This is the PRODUCT's permission; the account's "
                          "924 qualification is a separate thing and is still missing.")
            cov = self.exec_stats.get("day_trade_coverage") or [0, 0]
            self.log.info(f"    signals {len(sigs)} | 2=both directions {counts.get(2,0)} | "
                          f"1=LONG only {counts.get(1,0)} | 0=neither {counts.get(0,0)} | "
                          f"unknown {counts.get(-1,0)}")
            self.log.info(f"    resolved {cov[0]}/{cov[1]} signal codes from the quote "
                          f"cache after {self.exec_stats.get('day_trade_wait_s', 0)}s")
            if cov[1] and cov[0] < cov[1]:
                self.log.warning("    the cache was PARTIAL - the unknown bucket above is "
                                 "unresolved, not 'allowed'. Do not read the counts as a "
                                 "complete answer.")
            self.log.info(f"    SHORT signals the broker would not allow: {short_blocked} "
                          f"({short_blocked/len(sigs)*100:.1f}%)")
            _drop = self.exec_stats.get("day_trade_dropped") or []
            _enf = bool(self.exec_stats.get("day_trade_enforced"))
            self.log.info(f"    rule in force: {self.exec_stats.get('day_trade_rule', 'unknown')} "
                          f"| gate {'ENFORCED before weighting' if _enf or _drop else 'NOT applied'}: "
                          f"{len(_drop)} candidate signals dropped "
                          f"({sum(1 for d in _drop if d[1] == 'SHORT')} SHORT, "
                          f"{sum(1 for d in _drop if d[1] != 'SHORT')} LONG)")
            self.log.info("    the flag is honoured because the exchange's own day-trade volume "
                          "agrees with it (1,706/1,707 of nDayTrade=2 traded 當沖 every session "
                          "in the last 20, vs 11/123 of nDayTrade=0). Measured cost of honouring "
                          "it: -10.6 pct of 13-year backtest PnL.")
        else:
            self.log.info("  day-trade permission: NOT READ (the quote cache had not "
                          "warmed when the scan ran, or there were no signals). Unknown "
                          "is not the same as 'all allowed'.")

        if trades:
            pnls = [t.get("pnl", 0.0) for t in trades]
            wins = sum(1 for x in pnls if x > 0)
            self.log.info(f"  simulated book: {len(trades)} trades | win rate "
                          f"{wins/len(trades)*100:.1f}% | total PnL {sum(pnls):+,.0f} "
                          f"(cost included) | avg {st.mean(pnls):+,.0f}")
            by_reason = {}
            for t in trades:
                by_reason[t.get("reason", "?")] = by_reason.get(t.get("reason", "?"), 0) + 1
            self.log.info(f"  exit reasons: {by_reason}")
            prestart = [t for t in trades if t.get("reason", "").endswith("_PRESTART")]
            if prestart:
                self.log.warning(
                    f"  {len(prestart)} of these were already through a level before "
                    f"this process started observing. They are settled at the level "
                    f"price and tagged _PRESTART - exclude them when comparing with "
                    f"the backtest; a run started before 09:00 has none.")
        else:
            self.log.info("  simulated book: no trades today")

        ok = all(v for _, v in checks)
        for name, passed in checks:
            self.log.info(f"  [{'PASS' if passed else 'FAIL'}] {name}")

        # Which half is holding the strategy back? "not-live-ready" on its own
        # sent 2026-10-28's report to read like a code failure when it was an
        # account setting, and hid that the technical side had zero evidence.
        if ok:
            axis = "none"
        elif blockers and account_blockers:
            axis = "account + technical"
        elif blockers:
            axis = "technical"
        elif account_blockers or unmeasurable:
            axis = "account"
        else:
            axis = "technical"
        self.log.info(f"  VERDICT: {'live-ready' if ok else 'NOT live-ready'}")
        self.log.info(f"    blocking axis     : {axis}")
        self.log.info(f"    account readiness : "
                      + ("OK" if not account_blockers and codes else
                         "MISSING QUALIFICATION - apply with the broker"
                         if account_blockers else
                         "not assessed (no strategy order was sent)"))
        if blockers:
            tech = "NOT PROVEN -> " + " | ".join(blockers)
        elif unmeasurable:
            tech = ("NOT MEASURABLE until the qualification is granted -> "
                    + " | ".join(unmeasurable)
                    + "  (nothing about the strategy or the code has been judged)")
        else:
            tech = "OK"
        self.log.info(f"    technical readiness: {tech}")

        out = Path(self.config.log_dir) / f"paper_report_{datetime.now():%Y%m%d}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({
            "date": datetime.now().isoformat(),
            "scan_delay_sec": self.exec_stats.get("scan_delay_sec", 0.0),
            "scan_delay_applied": self.exec_stats.get("scan_delay_applied", False),
            "entry_mode": "open" if self.config.entry_at_open else "quote_at_delay",
            # The two entry numbers have different anchors, and reading them as one
            # number is the mistake this note exists to prevent. Put it in the file
            # rather than only in the prose, so whoever reads the report tomorrow -
            # including the 13:32 summary - cannot take the flattering one alone.
            "entry_mode_note": (
                "entry_slippage below is intended price vs the next market price. "
                "Under quote_at_delay the intended price IS a market price, so near "
                "zero there is expected and says nothing about the entry. The entry "
                "cost against the open - the anchor the backtest uses - is "
                "entry_cost_vs_open."),
            "entry_delay_sec": self.exec_stats.get("entry_delay_sec", 0.0),
            "entry_delay_applied": self.exec_stats.get("entry_delay_applied", False),
            "entry_book_read": self.exec_stats.get("entry_book_read", {}),
            "budget_ceiling": self.exec_stats.get("budget_ceiling", {}),
            "entry_cost_vs_open": self.exec_stats.get("entry_cost_vs_open", []),
            "orders": self.exec_stats.get("orders", []),
            "entry_slippage": self.exec_stats.get("entry_slippage", []),
            "entry_curve": self.exec_stats.get("entry_curve", {}),
            "entry_curve_summary": _wait_curve_summary(
                self.exec_stats.get("entry_curve") or {}),
            "day_trade_flags": self.exec_stats.get("day_trade_flags", {}),
            "day_trade_rule": self.exec_stats.get("day_trade_rule", "not determined"),
            "day_trade_preopen_codes": self.exec_stats.get("day_trade_preopen_codes", 0),
            "day_trade_coverage": self.exec_stats.get("day_trade_coverage", [0, 0]),
            "day_trade_wait_sec": self.exec_stats.get("day_trade_wait_s", 0),
            "day_trade_summary": {
                "signals": len(getattr(self, "signals", None) or []),
                "counts": {str(v): sum(1 for sg in (getattr(self, "signals", None) or [])
                                       if int(getattr(sg, "day_trade", -1)) == v)
                           for v in (2, 1, 0, -1)},
                "enforced": bool(self.exec_stats.get("day_trade_enforced", False)),
                "dropped": [list(d) for d in
                              (self.exec_stats.get("day_trade_dropped") or [])],
                "meaning": "0=不可當沖 1=只能先買後賣 2=也可先賣後買; product permission, "
                           "not this account's 924 qualification",
            },
            "trades": trades,
            "checks": {k: bool(v) for k, v in checks},
            "smart_order_status": [
                {"order_id": d["order_id"], "symbol": d["symbol"],
                 "side": d["side"], "order_kind": d.get("order_kind_text"),
                 "limit_price": d.get("limit_price"), "qty_zhang": d.get("qty_zhang"),
                 "status_code": d.get("status_code"),
                 "status_text": d.get("status_text"),
                 "filled_qty": d.get("filled_qty"), "filled": d.get("filled")}
                for d in sorted(smart["orders"].values(),
                                key=lambda x: x["order_id"])],
            "smart_order_rows_undecoded": len(smart["unparsed"]),
            "smart_order_summary": {
                "by_status": {str(k): v for k, v in smart["by_status"].items()},
                "triggered": len(smart["triggered"]),
                "broker_confirmed_fills": len(smart["filled"]),
                "rejected": len(smart["rejected"])},
            "blockers": blockers + account_blockers,
            "blockers_technical": blockers,
            "unmeasurable_via_account": unmeasurable,
            "blockers_account": account_blockers,
            "blocking_axis": axis,
            "verdict": "live-ready" if ok else "not-live-ready",
        }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        self.log.info(f"  wrote {out}")


if __name__ == "__main__":
    import sys

    mode = sys.argv[1] if len(sys.argv) > 1 else "sim"
    config = Config()

    if mode == "live":
        print("LIVE MODE - Real orders via Capital SKCOM")
        print(f"  Account: {config.cust_cert_id}")
        print(f"  Capital: {config.capital:,.0f}")
        trader = GapFadeAutoTrader(config)
    elif mode == "sim":
        print("SIMULATION MODE - Paper trading via Fugle (waits for 9:00/9:15)")
        print(f"  Capital: {config.capital:,.0f}")
        trader = GapFadeSimulator(config)
    elif mode == "paper":
        print("PAPER MODE - real Capital account, live 09:01 quotes, simulated fills")
        print(f"  Account: {config.cust_cert_id} | Capital: {config.capital:,.0f}")
        if getattr(config, "paper_send_probe_orders", False):
            print("  Probe orders ON: sends 1 張 at a price that cannot fill (visible in")
            print("  the App) to test the accepted-order channel. No position is filled.")
        else:
            print("  Record-only (paper_send_probe_orders=False): NO orders are sent.")
            print("  Logs each intended 09:01 ticket (S3 gate + sizing applied), then")
            print("  simulates fills from the live quote feed -> slippage / fill-rate /")
            print("  brake calibration. This is route C. Set paper_send_probe_orders=True")
            print("  later to also exercise the accepted-order / accept-rate gate.")
        trader = GapFadePaperTrader(config)
    elif mode == "scan":
        print("SCAN / RISK1 - full-market quote scan only, NO orders")
        print("  Polls until 09:01:00 and reports when opening prices actually")
        print("  become visible, and what the exchange says the opening print time was.")
        trader = GapFadeSimulator(config)
        trader.connect()
        codes = trader._load_stock_list()
        print(f"  Universe: {len(codes)} codes")

        import datetime as _dt
        today_s = _dt.date.today().isoformat()
        open_dt = _dt.datetime.now().replace(hour=9, minute=0, second=0, microsecond=0)
        stop_at = open_dt + _dt.timedelta(seconds=60)
        if _dt.datetime.now() >= stop_at:
            stop_at = _dt.datetime.now() + _dt.timedelta(seconds=6)

        first_visible = None
        earliest_open = {}
        dated = 0
        trial = 0
        while True:
            trial += 1
            t0 = time.time()
            rows, source = trader._batch_scan(codes)
            took = time.time() - t0
            named = [r for r in rows if r.get("n")]
            by_ex = {}
            for r in named:
                by_ex[r.get("x") or "?"] = by_ex.get(r.get("x") or "?", 0) + 1
            dated = sum(1 for r in named if _session_date(r.get("d")) == today_s)
            with_open = sum(1 for r in named if _to_float(r.get("o")) > 0)
            with_ot = 0
            for r in named:
                ot = _to_float(r.get("ot"))
                if ot > 0:
                    with_ot += 1
                    earliest_open.setdefault(r["c"], ot)
            if with_ot and first_visible is None:
                first_visible = t0
            print("  poll#%d %s via %s: rows=%d feed_today=%d has_open=%d "
                  "has_openTime=%d by_exchange=%s %.2fs"
                  % (trial, _dt.datetime.now().strftime("%H:%M:%S"), source,
                     len(named), dated, with_open, with_ot, by_ex, took))
            if _dt.datetime.now() >= stop_at:
                break
            time.sleep(2)

        # The summary goes through the logger, not print(), so it lands in
        # trading_logs/ and becomes a durable "RISK1 measured" marker - the
        # 08:55 reminder checks for this line before nagging again.
        log = trader.log
        log.info("=" * 60)
        if dated:
            log.info(f"  FEED IS LIVE for {today_s} ({dated} codes on this session)")
        else:
            log.info(f"  FEED IS NOT ON {today_s} - the exchange has no session "
                     f"for today. RISK1 cannot be measured; run this again on a "
                     f"trading day.")
        if not dated:
            # The feed answers with the LAST trading session when today is
            # closed, so openTime would be days old and the percentiles below
            # would be large negatives. Refuse to report a made-up number.
            log.info("  RISK1: not measured (no live session today).")
        elif earliest_open:
            lats = sorted(v / 1_000_000.0 - open_dt.timestamp()
                          for v in earliest_open.values())
            n = len(lats)
            q = lambda p: lats[min(n - 1, int(p * n))]
            log.info(f"  RISK1 exchange opening-print time, seconds after "
                     f"09:00:00 (n={n}):")
            log.info(f"    p50={q(0.5):.2f}s  p90={q(0.9):.2f}s  "
                     f"p99={q(0.99):.2f}s  max={lats[-1]:.2f}s")
            if first_visible and first_visible - open_dt.timestamp() <= 120:
                log.info(f"  RISK1 first openPrice we could read: "
                         f"{first_visible - open_dt.timestamp():.2f}s after "
                         f"09:00:00")
            else:
                # Running after the close, first_visible is "hours ago" and the
                # number means nothing. The exchange-side percentiles above DO
                # still apply - they come from the feed's own open timestamp for
                # today's session, not from when this process happened to poll.
                log.info("  RISK1 our-own first readable price: not measured "
                         "(this run did not straddle 09:00). The percentiles "
                         "above are the feed's open timestamps for today's "
                         "session and remain valid.")
        else:
            log.info("  RISK1: feed is live but carries no openTime field "
                     "(TWSE MIS fallback). Re-run when Fugle answers.")
        sys.exit(0)
    elif mode == "now":
        print("NOW MODE - Immediate execution (no time wait, 30min monitor)")
        print(f"  Capital: {config.capital:,.0f}")
        trader = GapFadeNowTrader(config)
    else:
        print(f"Unknown mode: {mode}")
        print("Usage: python gap_fade_auto.py [live|paper|sim|scan|now]")
        print("  paper = real Capital account, risk-free probe orders + simulated")
        print("          fills; the mode that answers 'can this run live?'")
        print("  scan  = full-market quote scan + RISK1 opening-print timing only")
        sys.exit(1)

    trader.run()
