# -*- coding: utf-8 -*-
"""v21_test_market_filter.py - lock the market-regime filter contract.

The live trader (gap_fade_auto) and the backtest harness both gate through
strategy_core. This test proves:
  1. OFF (MARKET_GAP_MIN=None): passes_gate_with_market == passes_gate (no drift).
  2. ON  (MARKET_GAP_MIN=-0.010): a market-gap-down day is rejected with reason
     "market_gap"; a normal/gap-up day still passes.
  3. The live fallback (0050 unavailable -> market_gap=0.0) does NOT skip (safe).
"""
import importlib
import strategy_core as SC

def run():
    args = ("SHORT", 0.5, -0.02, 0.03, 0.05)  # a normal passing short
    # 1. OFF == passes_gate
    importlib.reload(SC)
    assert SC.MARKET_GAP_MIN is None, "default must be OFF"
    base = SC.passes_gate(*args)
    withm = SC.passes_gate_with_market(*args, 0.0)
    withm_dn = SC.passes_gate_with_market(*args, -0.05)  # gap-down but filter off
    assert base == withm == withm_dn == (True, ""), (base, withm, withm_dn)
    # 2. ON
    SC.MARKET_GAP_MIN = -0.010
    assert SC.market_ok(-0.05) == (False, "market_gap")
    assert SC.market_ok(-0.002) == (True, "")
    assert SC.market_ok(0.03) == (True, "")
    rej = SC.passes_gate_with_market(*args, -0.05)
    ok = SC.passes_gate_with_market(*args, 0.0)
    assert rej == (False, "market_gap"), rej
    assert ok == (True, ""), ok
    # 3. live fallback market_gap=0.0 must NOT skip
    assert SC.passes_gate_with_market(*args, 0.0) == (True, "")
    # other gate reasons still take precedence over market (a bad S3 stays rejected)
    bad_s3 = SC.passes_gate_with_market("SHORT", 0.5, -0.001, 0.03, 0.05, -0.05)
    assert bad_s3 == (False, "s3"), bad_s3
    importlib.reload(SC)  # restore default OFF
    print("PASS: market-filter contract holds (off=no drift, on=skip gap-down, safe fallback)")

if __name__ == "__main__":
    run()
