"""Tests for V2.18 Phase 2 live-entry validation (DAT).

Covers, per the remediation plan (workstream 2) and the Final Scope:
- stale quote (>900s) blocks; quote unavailable blocks;
- drift > 0.50 ATR blocks; drift == 0.50 ATR passes (boundary);
- quote age == 900s passes, 901s blocks (boundary);
- drift <= 0.50 ATR re-anchors: entry = live quote, SL/TP1/TP2 shift
  by the same distance, risk and RR 3.0 (TP1 1.5R, TP2 3R) unchanged,
  lot recomputed;
- live price at/beyond SL blocks; lot < 0.01 blocks;
- XAU/XAG spot anchor for display (futures levels kept for tracking);
- check_pair() unchanged: same synthetic input -> same output
  (so /forecast and /analysis are unaffected);
- run_dat_check() integration: a blocked setup is NOT marked seen
  (reconsiderable next run) and IS recorded in validation_blocks;
  an accepted setup is recorded with the re-anchored entry;
  DAT_LIVE_VALIDATION=False restores the old behaviour.

Self-contained: stub quotes/ATR/spot only, no network, no fixture
files — same philosophy as tests/test_dat_causal.py.
Run: pytest tests/test_dat_validation.py
"""
import numpy as np
import pandas as pd
import pytest
from unittest.mock import patch

import dat_signals as ds


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_sig(entry, side, risk):
    direction = 1 if side == "BUY" else -1
    return {
        "side": side, "pattern": "Hammer", "entry": entry,
        "sl": entry - direction * risk,
        "tp1": entry + direction * 1.5 * risk,
        "tp2": entry + direction * 3.0 * risk,
        "risk": risk, "entry_bar": "2026-12-02 10:00:00+06:00",
        "bars_ago": 0, "status": "live", "lot": 0.10,
        "risk_0.01lot_usd": 1.0,
    }


def _quote(price, age):
    def fn(pair, ticker):
        return price, pd.Timestamp("2026-12-02 12:00:00", tz="UTC"), age
    return fn


def _atr(value):
    def fn(pair, sig):
        return value
    return fn


def _spot(price):
    def fn(pair):
        return price
    return fn


def synth_m15(n=1200, seed=7):
    """Seeded random-walk M15 frame (tz-aware Asia/Dhaka) — same helper
    as tests/test_dat_causal.py so the snapshot below is reproducible."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2026-10-01", periods=n, freq="15min", tz="Asia/Dhaka")
    rets = rng.normal(0.0002, 0.0012, size=n)
    close = 100.0 * np.exp(np.cumsum(rets))
    open_ = np.concatenate([[close[0]], close[:-1]])
    high = np.maximum(open_, close) * (1 + rng.uniform(0, 0.0008, size=n))
    low = np.minimum(open_, close) * (1 - rng.uniform(0, 0.0008, size=n))
    return pd.DataFrame({"Open": open_, "High": high, "Low": low,
                         "Close": close, "Volume": 100}, index=idx)


# check_pair() snapshot on synth_m15(1200, seed=7), XAUUSD — recorded
# from the pre-Phase-2 code. If check_pair() changes, this test fails.
_CHECK_PAIR_EXPECTED = {
    "signal": None,
    "n_recent": 1,
    "diag": {"patterns_found": 28, "confirm_fail": 18,
             "trend_block": 3, "zone_block": 6},
    "first_setup": {"side": "BUY", "pattern": "Bullish Engulfing",
                    "entry": 113.24229, "sl": 112.68764,
                    "tp1": 114.07427, "tp2": 114.90624,
                    "risk": 0.554652,
                    "entry_bar": "2026-10-12 21:45:00+06:00",
                    "bars_ago": 56, "status": "SL-after-TP1",
                    "lot": 0.18, "risk_0.01lot_usd": 0.55},
    "h4_trend": 1,
    "last_price": 114.41198949189224,
}


def _assert_setup_equal(actual, expected):
    assert set(actual.keys()) == set(expected.keys())
    for key, want in expected.items():
        got = actual[key]
        if isinstance(want, float):
            assert got == pytest.approx(want, rel=1e-9), key
        else:
            assert got == want, key


# ---------------------------------------------------------------------------
# Blocking: stale / missing quote
# ---------------------------------------------------------------------------

def test_stale_quote_blocks():
    sig = _make_sig(60000.0, "BUY", 100.0)
    with pytest.raises(RuntimeError, match="stale"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=_quote(60000.0, 901.0),
                                   atr_fn=_atr(200.0))
    with pytest.raises(RuntimeError, match="stale"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=_quote(60000.0, 3600.0),
                                   atr_fn=_atr(200.0))


def test_quote_unavailable_blocks():
    sig = _make_sig(60000.0, "BUY", 100.0)
    with pytest.raises(RuntimeError, match="unavailable"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=lambda p, t: None,
                                   atr_fn=_atr(200.0))


def test_quote_age_boundary_900s():
    """Age exactly 900s passes; 901s blocks (same boundary as gold)."""
    sig = _make_sig(60000.0, "BUY", 100.0)
    out = ds.validate_dat_live_entry("BTCUSD", sig,
                                     quote_fn=_quote(60000.0, 900.0),
                                     atr_fn=_atr(200.0))
    assert out["entry"] == 60000.0
    with pytest.raises(RuntimeError, match="stale"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=_quote(60000.0, 901.0),
                                   atr_fn=_atr(200.0))


# ---------------------------------------------------------------------------
# Blocking: drift
# ---------------------------------------------------------------------------

def test_drift_over_limit_blocks():
    sig = _make_sig(60000.0, "BUY", 100.0)
    with pytest.raises(RuntimeError, match="drift"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=_quote(60102.0, 10.0),
                                   atr_fn=_atr(200.0))  # 0.51 ATR


def test_drift_at_limit_passes():
    """Drift exactly 0.50 ATR passes (boundary: only > 0.50 blocks)."""
    sig = _make_sig(60000.0, "BUY", 100.0)
    out = ds.validate_dat_live_entry("BTCUSD", sig,
                                     quote_fn=_quote(60100.0, 10.0),
                                     atr_fn=_atr(200.0))  # 0.50 ATR
    assert out["entry"] == 60100.0
    assert out["drift_atr"] == 0.5


# ---------------------------------------------------------------------------
# Re-anchor: RR 3.0 preserved, risk/lot recomputed
# ---------------------------------------------------------------------------

def test_reanchor_preserves_rr_buy():
    sig = _make_sig(60000.0, "BUY", 100.0)
    out = ds.validate_dat_live_entry("BTCUSD", sig,
                                     quote_fn=_quote(60080.0, 10.0),
                                     atr_fn=_atr(200.0))
    assert out["entry"] == 60080.0
    assert out["sl"] == 59980.0
    assert out["tp1"] == 60230.0
    assert out["tp2"] == 60380.0
    assert out["risk"] == 100.0
    assert out["tp1"] - out["entry"] == pytest.approx(1.5 * out["risk"])
    assert out["tp2"] - out["entry"] == pytest.approx(3.0 * out["risk"])
    assert out["lot"] == 0.10  # recomputed: $10 / (100 * 1 unit)
    assert out["orig_entry"] == 60000.0
    assert out["drift"] == 80.0
    assert out["drift_atr"] == 0.4
    # input untouched — validate returns a copy
    assert sig["entry"] == 60000.0 and sig["sl"] == 59900.0


def test_reanchor_preserves_rr_sell():
    sig = _make_sig(60000.0, "SELL", 100.0)
    out = ds.validate_dat_live_entry("BTCUSD", sig,
                                     quote_fn=_quote(59920.0, 10.0),
                                     atr_fn=_atr(200.0))
    assert out["entry"] == 59920.0
    assert out["sl"] == 60020.0
    assert out["tp1"] == 59770.0
    assert out["tp2"] == 59620.0
    assert out["risk"] == 100.0
    assert out["entry"] - out["tp1"] == pytest.approx(1.5 * out["risk"])
    assert out["entry"] - out["tp2"] == pytest.approx(3.0 * out["risk"])
    assert out["lot"] == 0.10


def test_live_beyond_sl_blocks():
    """Drift is at the 0.50 limit, but the live price is already past
    the SL — the SL guard must still block."""
    sig = _make_sig(60000.0, "BUY", 80.0)  # sl 59920
    with pytest.raises(RuntimeError, match="beyond SL"):
        ds.validate_dat_live_entry("BTCUSD", sig,
                                   quote_fn=_quote(59900.0, 10.0),
                                   atr_fn=_atr(200.0))


def test_lot_too_small_blocks():
    """0.01 lot risks more than $10 -> skip (XAUUSD risk 11 = $1100/lot)."""
    sig = _make_sig(3663.0, "BUY", 11.0)
    with pytest.raises(RuntimeError, match="lot too small"):
        ds.validate_dat_live_entry("XAUUSD", sig,
                                   quote_fn=_quote(3663.4, 10.0),
                                   atr_fn=_atr(25.0))


# ---------------------------------------------------------------------------
# XAU/XAG spot anchor (display only)
# ---------------------------------------------------------------------------

def test_spot_anchor_xau():
    sig = _make_sig(3663.0, "BUY", 10.0)
    out = ds.validate_dat_live_entry("XAUUSD", sig,
                                     quote_fn=_quote(3663.0, 10.0),
                                     spot_fn=_spot(3625.0),
                                     atr_fn=_atr(10.0))
    assert out["entry_spot"] == 3625.0
    assert out["sl_spot"] == 3615.0
    assert out["tp1_spot"] == 3640.0
    assert out["tp2_spot"] == 3655.0
    assert out["price_source"] == "স্পট"
    # futures levels stay in the signal for outcome tracking
    assert out["entry"] == 3663.0 and out["sl"] == 3653.0


def test_spot_missing_falls_back_to_futures():
    sig = _make_sig(3663.0, "BUY", 10.0)
    out = ds.validate_dat_live_entry("XAUUSD", sig,
                                     quote_fn=_quote(3663.0, 10.0),
                                     spot_fn=lambda p: None,
                                     atr_fn=_atr(10.0))
    assert out["price_source"] == "ফিউচার (স্পট পাওয়া যায়নি)"
    assert out["entry_spot"] == 3663.0


# ---------------------------------------------------------------------------
# check_pair() unchanged
# ---------------------------------------------------------------------------

def test_check_pair_unchanged():
    """Same synthetic input -> same output as the pre-Phase-2 code.
    This is what keeps /forecast and /analysis (reports.py) unchanged:
    validation lives outside check_pair()."""
    df = ds.add_atr(synth_m15(1200, seed=7))
    r = ds.check_pair("XAUUSD", df=df)
    assert r["signal"] is None
    assert len(r["recent_setups"]) == _CHECK_PAIR_EXPECTED["n_recent"]
    assert r["diag"] == _CHECK_PAIR_EXPECTED["diag"]
    _assert_setup_equal(r["recent_setups"][0],
                        _CHECK_PAIR_EXPECTED["first_setup"])
    assert r["h4_trend"] == _CHECK_PAIR_EXPECTED["h4_trend"]
    assert r["last_price"] == pytest.approx(
        _CHECK_PAIR_EXPECTED["last_price"], rel=1e-9)


# ---------------------------------------------------------------------------
# run_dat_check() integration
# ---------------------------------------------------------------------------

def _canned_rec(pair="EURUSD", entry=1.08578, side="SELL"):
    sig = _make_sig(entry, side, 0.001)
    sig["pattern"] = "Bearish Engulfing"
    sig["entry_bar"] = "2026-12-02 17:00:00+06:00"
    return {"pair": pair, "signal": sig, "last_price": entry,
            "last_bar": "2026-12-02 17:00:00+06:00", "h4_trend": -1,
            "recent_setups": [sig], "diag": {}}


def _check_pair_stub(canned):
    def fn(pair):
        if pair == canned["pair"]:
            return canned
        return {"pair": pair, "signal": None}
    return fn


def test_run_dat_check_blocked_not_marked_seen():
    """A drift-blocked setup is NOT marked seen and NOT opened — but
    the block IS recorded in dat['validation_blocks'] for later checks."""
    canned = _canned_rec()
    state = {}
    with patch.object(ds, "_fetch_calendar_events", return_value=([], "test")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "validate_dat_live_entry",
                      side_effect=RuntimeError("DAT entry drift 0.80 ATR exceeds 0.50 ATR limit")):
        fresh = ds.run_dat_check(state)
    assert fresh == []
    dat = state["dat"]
    assert dat["seen"] == []
    assert dat["open"] == []
    assert len(dat["validation_blocks"]) == 1
    block = dat["validation_blocks"][0]
    assert block["pair"] == "EURUSD" and "drift" in block["reason"]
    # no new top-level state key was added
    assert set(state.keys()) == {"dat"}


def test_run_dat_check_accepted_records_reanchored():
    """An accepted setup is recorded with the re-anchored entry."""
    canned = _canned_rec()
    sig = dict(canned["signal"])
    reanchored = dict(sig)
    reanchored["entry"] = 1.08590
    reanchored["sl"] = 1.08755
    reanchored["orig_entry"] = sig["entry"]
    reanchored["drift_atr"] = 0.1
    state = {}
    with patch.object(ds, "_fetch_calendar_events", return_value=([], "test")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "validate_dat_live_entry", return_value=reanchored):
        fresh = ds.run_dat_check(state)
    assert len(fresh) == 1
    assert fresh[0]["signal"]["entry"] == 1.08590
    dat = state["dat"]
    assert dat["seen"] == ["EURUSD|2026-12-02 17:00:00+06:00|SELL"]
    assert len(dat["open"]) == 1
    assert dat["open"][0]["entry"] == 1.08590
    assert dat["open"][0]["sl"] == 1.08755


def test_run_dat_check_flag_off_skips_validation():
    """DAT_LIVE_VALIDATION=False restores the pre-Phase-2 behaviour."""
    canned = _canned_rec()
    state = {}
    with patch.object(ds, "_fetch_calendar_events", return_value=([], "test")), \
         patch.object(ds, "check_pair", side_effect=_check_pair_stub(canned)), \
         patch.object(ds, "DAT_LIVE_VALIDATION", False), \
         patch.object(ds, "validate_dat_live_entry",
                      side_effect=AssertionError("must not be called")):
        fresh = ds.run_dat_check(state)
    assert len(fresh) == 1
    assert fresh[0]["signal"]["entry"] == canned["signal"]["entry"]


# ---------------------------------------------------------------------------
# Message shows the re-anchored levels + drift
# ---------------------------------------------------------------------------

def test_format_shows_reanchor():
    sig = _make_sig(60000.0, "BUY", 100.0)
    out = ds.validate_dat_live_entry("BTCUSD", sig,
                                     quote_fn=_quote(60080.0, 10.0),
                                     atr_fn=_atr(200.0))
    msg = ds.format_dat_signal(out, "BTCUSD")
    assert "60,080" in msg  # new entry
    assert "drift 0.40 ATR" in msg
    assert "60,000" in msg  # original entry, for transparency
    plain = ds.format_dat_signal(sig, "BTCUSD")
    assert "drift" not in plain  # unvalidated signal: no drift line
