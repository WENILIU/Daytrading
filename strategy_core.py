# -*- coding: utf-8 -*-
"""strategy_core.py — single source of truth for the S3 gap-fade strategy.

BOTH the backtest (v13_target via its caller v21_conservative) and the live
trader (gap_fade_auto) MUST import these values / functions so the two engines
cannot drift on WHICH trades are taken, HOW BIG, or WHEN to brake.

Live baseline = the causal / real-fill path: annual ~+141% / position MDD ~-5.0%
(v21_replay_vs_causal.py: decide at 09:01:00, then fill and resolve TP/SL on the
real minute bars, size=2.2). The A-engine backtest proxy (v21_conservative.py:
cap10% real 09:01 fill, size=2.2, 4.5M no-financing) measures slightly higher at
+142.9% / -3.95%; treat it as the optimistic upper bound, not the live number.
Change a number HERE and both engines move together.
"""

# --- signal eligibility (all observable at 09:01, no look-ahead) ---
PRED_Q_MIN     = 0.20      # drop bottom 20% of predicted PnL
S3_MAX_VS_OPEN = -0.012    # take only if (price-open)/open < -1.2% at 09:01 (买卖盘竭尽)
GAP_MAX_SHORT  = 0.08      # skip with |adj_gap| > 8 pct
GAP_MAX_LONG   = 0.08      # skip with |adj_gap| > 8 pct
ZT_MIN_DIST    = 0.014     # skip with distance-to-price-limit < 1.4 pct (can't exit)

# --- market-regime filter (observable at the 09:00 auction; OPT-IN, default OFF) ---
# Skip ALL entries on days the market (0050) gaps down more than this fraction.
# Validated in RESEARCH_conservative.md step 6: +136.5%/-4.19% vs +124.4%/-4.51%
# (strictly better on both CAGR and MDD). Set to None to disable. The live trader
# must pass the 0050 opening gap (open/prev_close-1) into passes_gate to enable it.
MARKET_GAP_MIN = None      # e.g. -0.010 enables the validated regime filter

# --- sizing / risk ---
SIZE_SCALE         = 2.2    # "same signals, bigger"; total still capped by exposure/account
OPEN_PARTICIPATION = 0.10   # per-name cap = 10% of the real 09:01 fill value
# drawdown brake: (equity_dd_threshold, position_scale); dd is negative.
# Identical to v13_target's `rs` ladder and gap_fade_auto's dd_scale ladder.
BRAKE = ((-0.03, 0.30), (-0.06, 0.12))

# --- session ---
DATE_MIN = "2023-05-23"


def brake_scale(drawdown):
    """Position scale from the drawdown brake. `drawdown` is negative (e.g. -0.04).
    Returns 1.0 above the first threshold, 0.30 past -3%, 0.12 past -6%."""
    scale = 1.0
    for th, sc in BRAKE:
        if drawdown < th:
            scale = sc
    return scale


def market_ok(mkt_gap):
    """Market-regime gate. Returns (ok: bool, reason: str).

    Off (always ok) when MARKET_GAP_MIN is None or mkt_gap is None. Otherwise the
    whole day is skipped when the market gaps down more than MARKET_GAP_MIN.
    mkt_gap must be observable at the 09:00 auction (e.g. 0050 open/prev_close-1).
    """
    if MARKET_GAP_MIN is None or mkt_gap is None:
        return True, ""
    if mkt_gap < MARKET_GAP_MIN:
        return False, "market_gap"
    return True, ""


def passes_gate(direction, pred_q, price_dir, adj_gap, zt_dist):
    """The single eligibility decision. Returns (ok: bool, reason: str).

    direction : 'SHORT' or 'LONG'
    pred_q    : model percentile (>= PRED_Q_MIN to trade)
    price_dir : (price-open)/open at 09:01 (the S3 exhaustion gate)
    adj_gap   : market-adjusted opening gap
    zt_dist   : distance from entry to the price limit

    All inputs must be observable at 09:01 (no look-ahead). The S3 check applies
    to every direction, matching both engines' current behaviour."""
    if pred_q is None or pred_q < PRED_Q_MIN:
        return False, "pred_q"
    ag = abs(adj_gap) if adj_gap is not None else 0.0
    cap = GAP_MAX_LONG if direction == "LONG" else GAP_MAX_SHORT
    if ag > cap:
        return False, "gap"
    if price_dir is None or not (price_dir < S3_MAX_VS_OPEN):
        return False, "s3"
    if zt_dist is not None and zt_dist < ZT_MIN_DIST:
        return False, "zt"
    return True, ""



def passes_gate_with_market(direction, pred_q, price_dir, adj_gap, zt_dist, mkt_gap):
    """passes_gate plus the opt-in market-regime filter. Single decision point so
    the backtest and the live trader gate identically. When MARKET_GAP_MIN is None
    this is exactly passes_gate (mkt_gap is ignored)."""
    ok, reason = passes_gate(direction, pred_q, price_dir, adj_gap, zt_dist)
    if not ok:
        return False, reason
    return market_ok(mkt_gap)
