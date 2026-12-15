# -*- coding: utf-8 -*-
"""strategy_core.py — single source of truth for the S3 gap-fade strategy.

BOTH the backtest (v13_target via its caller v21_conservative) and the live
trader (gap_fade_auto) MUST import these values / functions so the two engines
cannot drift on WHICH trades are taken, HOW BIG, or WHEN to brake.

Values reproduce the conservative headline: annual +147.4% / position MDD -4.40%
(v21_conservative.py: cap10% real 09:01 fill, size=2.6, 4.5M no-financing).
Change a number HERE and both engines move together.
"""

# --- signal eligibility (all observable at 09:01, no look-ahead) ---
PRED_Q_MIN     = 0.20      # drop bottom 20% of predicted PnL
S3_MAX_VS_OPEN = -0.012    # take only if (price-open)/open < -1.2% at 09:01 (买卖盘竭尽)
GAP_MAX_SHORT  = 0.08      # skip with |adj_gap| > 8 pct
GAP_MAX_LONG   = 0.08      # skip with |adj_gap| > 8 pct
ZT_MIN_DIST    = 0.014     # skip with distance-to-price-limit < 1.4 pct (can't exit)

# --- sizing / risk ---
SIZE_SCALE         = 2.6    # "same signals, bigger"; total still capped by exposure/account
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
