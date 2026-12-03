"""Phase 1 small fixes (Cheji authorization): message/label-only tests.

(a) gold lot-size message shows the ACTUAL dollar risk after rounding/clamp
(b) DXY label shows the symbol actually used (DX-Y.NYB vs UUP fallback)
(c) setup score: only Strong shows a computed score; Medium/Weak say
    "not evaluated" instead of the make_candidate() default 80.
No strategy/signal/risk logic is touched by these tests or the code they cover.
"""
import pandas as pd
import pytest

import bot
import dat_signals as ds


# ---------------------------------------------------------------- (a) lot size
def test_lot_size_bollinger_buy_ex1():
    # Phase 0 worked example 1: Bollinger BUY 2026-11-24T15:45, risk from
    # state.json history (exact value, not the rounded $6.94 in the table)
    text = bot.lot_size_text(6.942450690080932)
    assert "$10 রিস্ক → 0.01 lot (আসল রিস্ক $6.94)" in text
    assert "$20 রিস্ক → 0.03 lot (আসল রিস্ক $20.83)" in text
    assert "$50 রিস্ক → 0.07 lot (আসল রিস্ক $48.60)" in text
    assert "⚠️" not in text  # no clamp-up here: raw lots all >= 0.01


def test_lot_size_engulfing_sell_ex2():
    # Phase 0 worked example 2: Engulfing SELL 2026-11-24T21:30, risk from
    # state.json history (exact value; the $50 row is $42.03, not $42.02)
    text = bot.lot_size_text(21.014096229882853)
    assert "$10 রিস্ক → 0.01 lot (আসল রিস্ক $21.01)" in text
    assert "$20 রিস্ক → 0.01 lot (আসল রিস্ক $21.01)" in text
    assert "$50 রিস্ক → 0.02 lot (আসল রিস্ক $42.03)" in text
    assert "⚠️" in text  # clamp-up warning: actual exceeds shown risk
    assert "$21.01" in text


def test_lot_size_empty_inputs():
    assert bot.lot_size_text(0) == ""
    assert bot.lot_size_text(None) == ""
    assert bot.lot_size_text(-5) == ""


# ------------------------------------------------------------------- (b) DXY
def test_dxy_note_primary_symbol():
    # Phase 0 live check 2026-12-03: DX-Y.NYB 105.02
    dxy = {"symbol": "DX-Y.NYB", "value": 105.02,
           "change_1h_pct": 0.10, "rising_strongly": False}
    note = bot.dxy_note_text(dxy, "BUY")
    assert note.startswith("DXY (DX-Y.NYB): 105.02 (+0.10% 1h)")
    assert "UUP" not in note


def test_dxy_note_uup_fallback_labelled():
    # Phase 0 live check 2026-12-03: UUP 29.96 — must never read as "DXY: 29.96"
    dxy = {"symbol": "UUP", "value": 29.96,
           "change_1h_pct": 0.12, "rising_strongly": True}
    note = bot.dxy_note_text(dxy, "BUY")
    assert note.startswith("ডলার ETF UUP (DXY-র বিকল্প, আসল DXY নয়): 29.96")
    assert "DXY: 29.96" not in note
    assert "UUP (ডলার ETF) শক্তিশালী" in note


def test_dxy_note_no_warning_when_not_rising_or_sell():
    dxy = {"symbol": "DX-Y.NYB", "value": 105.02,
           "change_1h_pct": 0.10, "rising_strongly": True}
    assert "শক্তিশালী" not in bot.dxy_note_text(dxy, "SELL")
    dxy["rising_strongly"] = False
    assert "শক্তিশালী" not in bot.dxy_note_text(dxy, "BUY")


def test_dxy_note_missing_feed():
    assert "তথ্য পাওয়া যায়নি" in bot.dxy_note_text(None, "BUY")


# ------------------------------------------------------------------ (c) score
def test_setup_score_strong_shows_computed():
    cand = {"category": "strong", "score": 95, "rsi": 60.0}
    assert bot.setup_score_text(cand) == "Setup score: 95/100 | RSI: 60.0"


def test_setup_score_medium_weak_not_evaluated():
    for cat in ("medium", "weak"):
        cand = {"category": cat, "score": 80, "rsi": 55.0}
        text = bot.setup_score_text(cand)
        assert "80/100" not in text
        assert "মূল্যায়ন করা হয়নি (Strong ছাড়া)" in text
        assert "RSI: 55.0" in text


def _synthetic_frames():
    """Frames that make build_signal() return a Strong BUY with a computed
    score (not the make_candidate default 80)."""
    idx = pd.date_range("2026-12-01 00:00", periods=70, freq="15min", tz="UTC")
    base = {"Open": 99.0, "High": 99.5, "Low": 99.0, "Close": 100.0,
            "ema20": 99.5, "ema50": 99.0, "atr": 1.0, "rsi": 60.0, "adx": 30.0}
    m15 = pd.DataFrame({k: [v] * 70 for k, v in base.items()}, index=idx)
    # previous candle (iloc[-3]): pullback to EMA, High below the close
    m15.iloc[-3, m15.columns.get_loc("Low")] = 99.0
    m15.iloc[-3, m15.columns.get_loc("High")] = 99.5
    m15.iloc[-3, m15.columns.get_loc("ema20")] = 100.0
    # current candle (iloc[-2]): bullish close above previous High
    m15.iloc[-2, m15.columns.get_loc("Open")] = 99.0
    m15.iloc[-2, m15.columns.get_loc("Close")] = 100.0
    m15.iloc[-2, m15.columns.get_loc("Low")] = 99.5
    h1 = pd.DataFrame(
        {"Open": 99.0, "High": 99.5, "Low": 99.0, "Close": 100.0,
         "ema20": 99.5, "ema50": 99.0, "atr": 1.0, "rsi": 60.0, "adx": 30.0},
        index=pd.date_range("2026-11-28 00:00", periods=70, freq="h", tz="UTC"))
    return m15, h1


def test_strong_path_still_shows_computed_score():
    m15, h1 = _synthetic_frames()
    cand, reason = bot.build_signal(m15, h1)
    assert cand is not None, reason
    assert cand["category"] == "strong"
    # 25 + pullback 15 + momentum 15 + candle 20 + room 20 = 95 (computed,
    # not the 80 default other strategies get from make_candidate)
    assert cand["score"] == 95
    assert bot.setup_score_text(cand) == "Setup score: 95/100 | RSI: 60.0"


# ------------------------------------------------------- (a) DAT lot message
def test_dat_message_shows_actual_risk_eurusd():
    # Phase 0 DAT example: state.json dat.history EURUSD, lot 0.09, actual $9.09
    # _lot_size() itself gives (0.09, 1.01) for that risk — the message now
    # shows the product of the two instead of only "$10".
    assert ds._lot_size("EURUSD", 0.00101, 1.10) == (0.09, 1.01)
    sig = {"side": "BUY", "pattern": "Hammer", "entry": 1.10000,
           "sl": 1.09899, "tp1": 1.10152, "tp2": 1.10302,
           "risk": 0.00101, "entry_bar": "2026-11-24 10:00:00+06:00",
           "bars_ago": 0, "status": "live", "lot": 0.09,
           "risk_0.01lot_usd": 1.01}
    msg = ds.format_dat_signal(sig, "EURUSD")
    assert "0.09 লট (আসল রিস্ক $9.09)" in msg


def test_dat_message_falls_back_without_risk_field():
    sig = {"side": "SELL", "pattern": "Hammer", "entry": 1.10000,
           "sl": 1.10101, "tp1": 1.09848, "tp2": 1.09698,
           "risk": 0.00101, "entry_bar": "2026-11-24 10:00:00+06:00",
           "bars_ago": 0, "status": "live", "lot": 0.09}
    msg = ds.format_dat_signal(sig, "EURUSD")
    assert "0.09 লট" in msg
    assert "আসল রিস্ক" not in msg
