"""Regression tests for the V2.18 Phase 1 causal fix (DAT H4 trend + zones).

Three groups, per the remediation plan:

(a) Future-data invariance: truncating the data at T must not change
    the trend (or the entry setups) computed for bars before T.
(b) Pivot visibility: an H4 pivot at p must not affect the trend
    before p+3; an M15 zone pivot at p must not be usable before p+5.
(c) Determinism: the same data gives the same trend and the same
    check_pair() result, run after run.

Self-contained: synthetic data only (seeded RNG + hand-built series),
so the tests run anywhere (locally, GitHub Actions) with no network
and no fixture files. Run: pytest tests/test_dat_causal.py
"""
import numpy as np
import pandas as pd
import pytest

import dat_signals as ds


# ---------------------------------------------------------------------------
# Synthetic data helpers
# ---------------------------------------------------------------------------

def synth_m15(n=1200, seed=7):
    """Seeded random-walk M15 frame (tz-aware Asia/Dhaka)."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-10-01", periods=n, freq="15min", tz="Asia/Dhaka")
    rets = rng.normal(0.0002, 0.0012, size=n)
    close = 100.0 * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.0008, size=n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.0008, size=n))
    return pd.DataFrame({"Open": open_, "High": high, "Low": low,
                         "Close": close, "Volume": 100}, index=idx)


def h4_frame_to_m15(highs, lows):
    """Build an M15 frame whose 4h resample has exactly the given
    High/Low series (16 M15 bars per H4 bar)."""
    rows = []
    idx = []
    start = pd.Timestamp("2026-10-05 00:00", tz="Asia/Dhaka")
    for j, (hi, lo) in enumerate(zip(highs, lows)):
        mid = (hi + lo) / 2
        for k in range(16):
            idx.append(start + pd.Timedelta(hours=4 * j, minutes=15 * k))
            rows.append({"Open": mid, "High": hi, "Low": lo,
                         "Close": mid, "Volume": 10})
    return pd.DataFrame(rows, index=pd.DatetimeIndex(idx))


# Hand-built H4 structure (n=3 pivots):
#   swing highs at 3 (105) and 16 (106) -> HH
#   swing lows  at 5 (90)  and 14 (93)  -> HL
# The swing high at 16 is confirmed only at bar 19, so the trend
# must stay 0 at bars 16, 17, 18 and flip to +1 exactly at bar 19.
H4_HIGHS = [100, 101, 102, 105, 103, 102, 101, 100, 99, 98, 97, 98,
            99, 100, 101, 102, 106, 104, 103, 102, 101, 100]
H4_LOWS = [95, 94, 93, 92, 91, 90, 91, 92, 93, 94, 95, 96,
           95, 94, 93, 94, 95, 96, 97, 98, 99, 100]


# ---------------------------------------------------------------------------
# (a) Future-data invariance
# ---------------------------------------------------------------------------

def test_future_data_invariance_trend():
    """Trend on data truncated at T == first bars of the full trend,
    for many cut points T (every 24h, H4-aligned). Seed 16 is chosen
    because the OLD (non-causal) logic fails one of these cuts."""
    df = ds.add_atr(synth_m15(1600, seed=16))
    full = ds.h4_trend_series(df)
    for cut in range(400, len(df) - 96, 96):  # 96 M15 bars = 24h
        trunc = ds.h4_trend_series(df.iloc[:cut])
        assert len(trunc) < len(full)
        pd.testing.assert_series_equal(full.iloc[:len(trunc)], trunc)


def test_point_in_time_trend():
    """Trend at H4 bar j computed with only data up to bar j equals
    the full-series trend at j (no future data used). Seed 16 is
    chosen because the OLD logic fails one sampled bar."""
    df = ds.add_atr(synth_m15(1200, seed=16))
    full = ds.h4_trend_series(df)
    h4_idx = full.index
    for j in range(24, len(full), 12):
        cut_time = h4_idx[j] + pd.Timedelta(hours=4)  # exclusive end
        sub = df[df.index < cut_time]
        t = ds.h4_trend_series(sub)
        assert len(t) == j + 1
        assert int(t.iloc[j]) == int(full.iloc[j]), f"H4 bar {j}"


def test_future_data_invariance_signals():
    """Entry setups in the overlap window are identical whether the
    data ends 48 bars later or not (entry-defining fields only:
    status/lot depend on bars after the entry and may change)."""
    df = ds.add_atr(synth_m15(1200, seed=7))
    K = len(df) - 48
    r_trunc = ds.check_pair("XAUUSD", df=df.iloc[:K])
    r_full = ds.check_pair("XAUUSD", df=df)
    fields = ["side", "pattern", "entry", "sl", "tp1", "tp2",
              "risk", "entry_bar"]
    t = {s["entry_bar"]: {k: s[k] for k in fields}
         for s in r_trunc["recent_setups"]}
    f = {s["entry_bar"]: {k: s[k] for k in fields}
         for s in r_full["recent_setups"]}
    window_start = str(df.index[len(df) - 96])
    common = [k for k in t if k in f and k >= window_start]
    assert len(common) >= 1, "test needs at least one overlapping setup"
    for k in common:
        assert t[k] == f[k], f"setup {k} changed with future data"


# ---------------------------------------------------------------------------
# (b) Pivot visibility
# ---------------------------------------------------------------------------

def test_pivots_detected():
    """Sanity: the hand-built series has exactly the intended pivots."""
    ph, pl = ds.pivots(pd.Series(H4_HIGHS), pd.Series(H4_LOWS), n=3)
    assert [p[0] for p in ph] == [3, 16]
    assert [p[0] for p in pl] == [5, 14]


def test_pivot_visibility_trend():
    """Swing high at H4 pos 16 must not move the trend at 16/17/18;
    it flips the trend exactly at its confirmation bar, 19."""
    df = h4_frame_to_m15(H4_HIGHS, H4_LOWS)
    trend = ds.h4_trend_series(df)
    assert int(trend.iloc[16]) == 0
    assert int(trend.iloc[17]) == 0
    assert int(trend.iloc[18]) == 0
    assert int(trend.iloc[19]) == 1


def test_zone_pivot_visibility():
    """Zone pivot at p is usable at entry bar entry_i only if
    p + PIVOT_N <= entry_i - 1 (p <= entry_i - 6). Boundary cases."""
    pos = np.array([10, 20, 30])
    assert list(ds.confirmed_zone_mask(pos, 36)) == [True, True, True]
    assert list(ds.confirmed_zone_mask(pos, 35)) == [True, True, False]
    assert list(ds.confirmed_zone_mask(pos, 16)) == [True, False, False]
    assert list(ds.confirmed_zone_mask(pos, 15)) == [False, False, False]
    # empty input stays empty
    assert list(ds.confirmed_zone_mask(np.array([], dtype=int), 36)) == []


# ---------------------------------------------------------------------------
# (c) Determinism
# ---------------------------------------------------------------------------

def test_determinism():
    """Same data -> same trend series and same check_pair() result."""
    df = ds.add_atr(synth_m15(1200, seed=5))
    t1 = ds.h4_trend_series(df)
    t2 = ds.h4_trend_series(df)
    pd.testing.assert_series_equal(t1, t2)
    r1 = ds.check_pair("XAUUSD", df=df)
    r2 = ds.check_pair("XAUUSD", df=df)
    assert r1 == r2


def test_check_pair_does_not_mutate_input():
    """check_pair(df=...) must not modify the caller's frame."""
    df = ds.add_atr(synth_m15(600, seed=9))
    before = df.copy()
    ds.check_pair("XAUUSD", df=df)
    pd.testing.assert_frame_equal(df, before)
