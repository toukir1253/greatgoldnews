"""V2.18 Phase 5 item 2: every yf.download call must carry a timeout.

A hung Yahoo fetch used to block the run until the 15-minute job
timeout. requests.get calls already had timeouts; yfinance did not.
"""
import re
from pathlib import Path

import pandas as pd
import pytest

import bot
import dat_signals as ds

REPO = Path(__file__).resolve().parent.parent
CALL_RE = re.compile(r"yf\.download\(([^()]*)\)")
FILES = ("bot.py", "news.py", "dat_signals.py", "reports.py")


def test_every_yf_download_has_timeout():
    total = 0
    for name in FILES:
        text = (REPO / name).read_text(encoding="utf-8")
        for args in CALL_RE.findall(text):
            total += 1
            assert "timeout=30" in args, f"{name}: yf.download without timeout=30"
    assert total == 12, f"expected 12 yf.download sites, found {total}"


def _fake_frame():
    idx = pd.date_range("2026-12-02", periods=5, freq="15min", tz="UTC")
    return pd.DataFrame({"Open": [1.0] * 5, "High": [1.0] * 5,
                         "Low": [1.0] * 5, "Close": [1.0] * 5,
                         "Volume": [1] * 5}, index=idx)


def test_dat_signals_fetch_passes_timeout(monkeypatch):
    seen = {}

    def fake_download(*args, **kwargs):
        seen.update(kwargs)
        return _fake_frame()

    monkeypatch.setattr(ds.yf, "download", fake_download)
    ds.fetch("GC=F", period="5d", interval="15m")
    assert seen.get("timeout") == 30


def test_bot_market_data_passes_timeout(monkeypatch):
    seen = {}

    def fake_download(*args, **kwargs):
        seen.update(kwargs)
        return _fake_frame()

    monkeypatch.setattr(bot.yf, "download", fake_download)
    bot.market_data("15m", "5d")
    assert seen.get("timeout") == 30
