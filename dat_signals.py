"""DAT 7-pair signals for the greatgoldnews Telegram bot (Part 1).

Additional signals ALONGSIDE the existing gold strategies — the gold
strategies (Strong EMA Pullback, Medium Stochastic + Fibonacci, Weak VWAP)
are untouched. DAT = "Nafi Signal" unified strategy from
forex-strategy-unified.md: H4 swing trend -> S/R zone (recent swing pivots)
-> one of 7 candlestick patterns + confirmation candle -> entry at the open
of the candle after confirmation, SL beyond prev high/low + 1 ATR buffer,
TP1 1.5R (close 50%), TP2 3R.

Rules copied from ~/workspace/forex-strategy-backtest/backtest_dat.py and
live_check.py (tested live 2026-12-02); this module is self-contained so
GitHub Actions can run it without anything outside the repo. Only
yfinance / pandas / numpy / requests + stdlib are used.

HONESTY (V2.18 Phase 1): the causal backtest (confirmation-based H4
trend + causal zones, frozen Yahoo fixture 2026-12-02) is NEGATIVE —
238 trades, -16.41R, 40.3% win rate (2026-09-10..2026-12-02, M15).
WTI +1.45R, BTC +7.21R, silver +1.57R, gold -10.55R, GBPUSD -1.85R,
USDJPY -14.23R; EURUSD was never backtested. The old +0.06R number
came from a backtest with H4 lookahead bias and is no longer quoted.
DAT signals are NOT proven profitable — every signal message says so,
and demo-first is the rule. No real money until a new out-of-sample
test passes.
"""
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

import state_io  # V2.18 Phase 4 item 1: shared atomic writes

BD = timezone(timedelta(hours=6))
UTC = timezone.utc
ET = ZoneInfo("America/New_York")  # NFP release timezone (EST/EDT via zoneinfo)

ATR_N = 20
PIVOT_N = 5
ZONE_TOL_ATR = 0.6
ZONE_LOOKBACK = 150
TP1_R = 1.5
TP2_R = 3.0
MAX_HOLD_BARS = 96          # 24h of M15 bars, same as the gold bot expiry
MAX_TRADES_PER_DAY = 2
SCAN_BARS = 96              # last 24h of 15m bars scanned for setups
FRESH_BARS = 8              # entry within last 2h counts as a live signal
RISK_USD = 10.0             # demo balance $1000, risk 1% = $10/trade

# V2.18 Phase 2: live-entry validation (Final Scope) — mirrors gold's
# validate_live_entry (bot.py): a DAT signal is only sent after a fresh
# live quote confirms the entry has not drifted too far. Same limits as
# gold (bot.py LIVE_QUOTE_MAX_AGE_SECONDS / LIVE_MAX_DRIFT_ATR).
DAT_LIVE_VALIDATION = True  # feature flag — False restores pre-validation behaviour
DAT_LIVE_QUOTE_MAX_AGE_SECONDS = 900
DAT_LIVE_MAX_DRIFT_ATR = 0.50

# pair -> ticker, spread (price units), units per 1 lot, quote ccy,
# currencies whose high-impact news blocks the pair.
PAIRS = {
    "XAUUSD": {"ticker": "GC=F", "spread": 0.35, "units": 100, "ccy": "USD",
               "currencies": ["USD"]},
    "XAGUSD": {"ticker": "SI=F", "spread": 0.03, "units": 5000, "ccy": "USD",
               "currencies": ["USD"]},
    "WTI": {"ticker": "CL=F", "spread": 0.03, "units": 1000, "ccy": "USD",
            "currencies": ["USD"]},
    "BTCUSD": {"ticker": "BTC-USD", "spread": 20.0, "units": 1, "ccy": "USD",
               "currencies": ["USD"]},
    "GBPUSD": {"ticker": "GBPUSD=X", "spread": 0.0001, "units": 100000,
               "ccy": "USD", "currencies": ["GBP", "USD"]},
    "USDJPY": {"ticker": "USDJPY=X", "spread": 0.01, "units": 100000,
               "ccy": "JPY", "currencies": ["USD", "JPY"]},
    "EURUSD": {"ticker": "EURUSD=X", "spread": 0.0001, "units": 100000,
               "ccy": "USD", "currencies": ["EUR", "USD"]},
}

_DECIMALS = {"XAUUSD": 2, "XAGUSD": 2, "WTI": 2, "BTCUSD": 0,
             "GBPUSD": 5, "USDJPY": 3, "EURUSD": 5}

CAL_URLS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json",
            "https://cdn-nfs.faireconomy.media/ff_calendar_thisweek.json"]
CALENDAR_CACHE = Path("calendar_cache.json")
CALENDAR_MAX_AGE_HOURS = 168  # 7 days (V2.18 Phase 3) — same value in bot.py:86; keep both in sync
# News window: skip a signal if a high-impact event for the pair's
# currencies is 30 min in the past to 60 min in the future.
NEWS_BEFORE_MIN = 30
NEWS_AFTER_MIN = 60
# Cached-event window (V2.18 Phase 3): an event read from the cache
# (live feed down) blocks +/-120 min — a wide margin, because the
# cached times may be stale.
NEWS_CACHE_BEFORE_MIN = 120
NEWS_CACHE_AFTER_MIN = 120


def _fmt(pair, value):
    return f"{float(value):,.{_DECIMALS.get(pair, 2)}f}"


# ---------------------------------------------------------------------------
# Data + indicators (copied from backtest_dat.py)
# ---------------------------------------------------------------------------

def fetch(ticker, period="60d", interval="15m"):
    df = yf.download(ticker, period=period, interval=interval,
                     progress=False, auto_adjust=False, threads=False, timeout=30)
    if df is None or df.empty:
        raise RuntimeError(f"no data {ticker}")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna().copy()
    df.index = df.index.tz_convert(BD)
    return df


def wilder(s, n):
    return s.ewm(alpha=1 / n, adjust=False).mean()


def add_atr(df):
    c, h, l = df["Close"], df["High"], df["Low"]
    pc = c.shift()
    tr = pd.concat([h - l, (h - pc).abs(), (l - pc).abs()], axis=1).max(axis=1)
    df["atr"] = wilder(tr, ATR_N)
    return df


def pivots(high, low, n=PIVOT_N):
    """Return lists of (index_pos, price) swing highs and lows."""
    ph, pl = [], []
    h = high.values
    l = low.values
    for i in range(n, len(h) - n):
        if h[i] == h[i - n:i + n + 1].max() and h[i] > h[i - 1] and h[i] >= h[i + 1]:
            ph.append((i, float(h[i])))
        if l[i] == l[i - n:i + n + 1].min() and l[i] < l[i - 1] and l[i] <= l[i + 1]:
            pl.append((i, float(l[i])))
    return ph, pl


def confirmed_zone_mask(pos, entry_i):
    """Boolean mask over zone-pivot positions: a swing pivot at M15
    position p is confirmed only when bar p + PIVOT_N closes (PIVOT_N=5,
    i.e. 75 minutes later), so at entry bar entry_i — decision made on
    bar entry_i - 1 — it is usable only if p + PIVOT_N <= entry_i - 1
    (p <= entry_i - 6). Shared by the live check and the backtest:
    one implementation, no copies (V2.18 Phase 1)."""
    return pos + PIVOT_N <= entry_i - 1


def h4_trend_series(df15):
    """Trend state per H4 bar: +1 up, -1 down, 0 sideways/unknown.

    CAUSAL (V2.18 Phase 1): a swing pivot at H4 position p is only
    confirmed when bar p+3 closes (pivots() needs 3 bars each side),
    so it enters the last-two pivot lists at loop bar p+3 — never
    earlier. Trend at bar i therefore uses only pivots confirmed by
    bar i; no future data leaks in. (The old version added the pivot
    at its own bar p — the lookahead bias the audit confirmed.)
    """
    h4 = df15.resample("4h").agg(
        {"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    ph, pl = pivots(h4["High"], h4["Low"], n=3)
    ph_d = dict(ph)
    pl_d = dict(pl)
    trend = np.zeros(len(h4), dtype=int)
    last_ph, last_pl = [], []
    for i in range(len(h4)):
        # pivot at p is confirmed at p+3, so it becomes usable at i=p+3
        if (i - 3) in ph_d:
            last_ph.append(ph_d[i - 3])
        if (i - 3) in pl_d:
            last_pl.append(pl_d[i - 3])
        if len(last_ph) >= 2 and len(last_pl) >= 2:
            if last_ph[-1] > last_ph[-2] and last_pl[-1] > last_pl[-2]:
                trend[i] = 1
            elif last_ph[-1] < last_ph[-2] and last_pl[-1] < last_pl[-2]:
                trend[i] = -1
    return pd.Series(trend, index=h4.index)


def body(o, c):
    return abs(c - o)


def detect_pattern(df, i):
    """Pattern ending at bar i (closed). Returns (direction, name, start_idx);
    direction: +1 bullish, -1 bearish. Strictest first so Pin Bar is not
    swallowed by Hammer."""
    o = df["Open"].values
    h = df["High"].values
    l = df["Low"].values
    c = df["Close"].values

    def candle(j):
        rng = h[j] - l[j]
        if rng <= 0:
            return None
        b = body(o[j], c[j])
        up = h[j] - max(o[j], c[j])
        lo = min(o[j], c[j]) - l[j]
        return dict(rng=rng, b=b, up=up, lo=lo)

    def pin_bar(j):
        k = candle(j)
        if k is None or k["b"] <= 0:
            return 0
        if k["b"] <= 0.25 * k["rng"] and k["lo"] >= 3 * k["b"] and k["up"] <= 0.5 * k["b"]:
            return 1
        if k["b"] <= 0.25 * k["rng"] and k["up"] >= 3 * k["b"] and k["lo"] <= 0.5 * k["b"]:
            return -1
        return 0

    def hammer(j):
        k = candle(j)
        if k is None or k["b"] <= 0:
            return 0
        if k["b"] <= 0.30 * k["rng"] and k["lo"] >= 2 * k["b"] and k["up"] <= k["b"]:
            return 1
        if k["b"] <= 0.30 * k["rng"] and k["up"] >= 2 * k["b"] and k["lo"] <= k["b"]:
            return -1
        return 0

    def engulfing(j):
        if j < 1:
            return 0
        prev_bull = c[j - 1] > o[j - 1]
        prev_bear = c[j - 1] < o[j - 1]
        if c[j] > o[j] and prev_bear and o[j] <= c[j - 1] and c[j] >= o[j - 1]:
            return 1
        if c[j] < o[j] and prev_bull and o[j] >= c[j - 1] and c[j] <= o[j - 1]:
            return -1
        return 0

    def star(j):
        """Morning Star (+1) / Evening Star (-1), 3 candles ending at j."""
        if j < 2:
            return 0
        k1, k2, k3 = candle(j - 2), candle(j - 1), candle(j)
        if None in (k1, k2, k3):
            return 0
        if (c[j - 2] < o[j - 2] and k1["b"] >= 0.5 * k1["rng"]
                and k2["b"] <= 0.3 * k2["rng"]
                and c[j] > o[j] and c[j] > (o[j - 2] + c[j - 2]) / 2):
            return 1
        if (c[j - 2] > o[j - 2] and k1["b"] >= 0.5 * k1["rng"]
                and k2["b"] <= 0.3 * k2["rng"]
                and c[j] < o[j] and c[j] < (o[j - 2] + c[j - 2]) / 2):
            return -1
        return 0

    def soldiers(j):
        if j < 2:
            return 0
        seq = [j - 2, j - 1, j]
        bull = all(c[t] > o[t] and body(o[t], c[t]) >= 0.5 * (h[t] - l[t]) for t in seq) \
            and c[j - 1] > c[j - 2] and c[j] > c[j - 1] \
            and o[j - 1] > o[j - 2] and o[j] > o[j - 1]
        bear = all(c[t] < o[t] and body(o[t], c[t]) >= 0.5 * (h[t] - l[t]) for t in seq) \
            and c[j - 1] < c[j - 2] and c[j] < c[j - 1] \
            and o[j - 1] < o[j - 2] and o[j] < o[j - 1]
        if bull:
            return 1
        if bear:
            return -1
        return 0

    d = pin_bar(i)
    if d:
        return d, ("Pin Bar (bullish)" if d > 0 else "Pin Bar (bearish)"), i
    d = hammer(i)
    if d:
        return d, ("Hammer" if d > 0 else "Shooting Star"), i
    d = engulfing(i)
    if d:
        return d, ("Bullish Engulfing" if d > 0 else "Bearish Engulfing"), i
    d = star(i)
    if d:
        return d, ("Morning Star" if d > 0 else "Evening Star"), i - 2
    d = soldiers(i)
    if d:
        return d, ("Three White Soldiers" if d > 0 else "Three Black Crows"), i - 2
    return 0, None, None


def confirmation_ok(df, j, direction):
    """Strong candle in the pattern direction (body >= 30% of range)."""
    o, c = df["Open"].values[j], df["Close"].values[j]
    h, l = df["High"].values[j], df["Low"].values[j]
    rng = h - l
    if rng <= 0:
        return False
    if direction > 0:
        return c > o and (c - o) >= 0.3 * rng
    return c < o and (o - c) >= 0.3 * rng


def _lot_size(pair, risk, last_price):
    """Lot for $10 risk (1% of $1000 demo). Returns (lot, risk_of_0.01_lot_usd).
    lot < 0.01 means even the minimum lot risks more than $10 -> skip."""
    info = PAIRS[pair]
    loss_1lot = risk * info["units"]
    if info["ccy"] == "JPY":
        loss_1lot = loss_1lot / last_price
    lot = math.floor(RISK_USD / loss_1lot / 0.01) * 0.01
    return round(float(lot), 2), round(float(loss_1lot * 0.01), 2)


# ---------------------------------------------------------------------------
# News filter (V2.18 Phase 3 — FAIL-CLOSED, Final Scope).
#
# The calendar feed (ForexFactory this-week JSON) is fetched live on
# every scheduled run; on success the cache is rewritten with
# fetched_at + fetched_week (ISO week, e.g. "2026-W49"). A cache is
# VALID only if its fetched_week matches the current ISO week AND it
# is at most CALENDAR_MAX_AGE_HOURS (7 days) old — age alone is not
# enough, because last week's cache would block at the wrong times.
# Old caches without fetched_week are stale by definition.
#
# Blocking rules (news_blocked), in order:
# 1. Live calendar: a High-impact event for the pair's currencies
#    blocks within -30/+60 min (NEWS_BEFORE_MIN/AFTER_MIN).
# 2. Valid cache: the same events block within +/-120 min
#    (NEWS_CACHE_BEFORE_MIN/AFTER_MIN) — a wide margin, because
#    cached times may be stale.
# 3. Calendar unavailable (live fetch failed AND no valid cache) —
#    fail-closed. Two conditions must BOTH hold: (a) the calendar
#    status is "unavailable", and (b) now is inside a USD
#    High-impact window. The window's event sources, in priority
#    order: (i) a stale cache's USD High events, checked with the
#    wide +/-120 min window (however old the cache is); (ii) if
#    there is no cache at all, the hardcoded NFP guard — first
#    Friday of the month, 08:30 ET, +/-60 min. All 7 pairs carry
#    USD, so all 7 are blocked in that window.
#
# LIMITATION (documented, Final Scope): NFP is the ONLY hardcoded
# guard. CPI (monthly, on varying weekdays) and FOMC (8x/year, on
# varying dates) have NO hardcoded guard — their dates cannot be
# derived from a fixed rule. When the calendar is unavailable
# outside the NFP window, DAT signals proceed with that residual
# risk. Gold's filter (bot.py high_impact_news_blackout) is
# fail-closed too and shares the same cache-validity rule, but its
# window (-15/+30 min) is unchanged.
#
# /forecast and /analysis call check_pair() directly and never call
# news_blocked(), so they are unaffected by this filter.
# ---------------------------------------------------------------------------

def _iso_week(dt):
    """ISO week label of a datetime, e.g. "2026-W49" (UTC-based)."""
    iso = dt.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _cache_is_valid(cached, now):
    """A cached calendar is usable only if it carries an events list,
    is at most CALENDAR_MAX_AGE_HOURS old, and was fetched in the
    current ISO week (fetched_week). Old caches without fetched_week
    are stale by definition. Shared with bot.py's gold blackout so
    gold and DAT never disagree about the same cache file."""
    try:
        if not isinstance(cached.get("events"), list):
            return False
        fetched = datetime.fromisoformat(cached["fetched_at"])
        if fetched.tzinfo is None:
            fetched = fetched.replace(tzinfo=UTC)
        age = (now - fetched.astimezone(UTC)).total_seconds()
        if not 0 <= age <= CALENDAR_MAX_AGE_HOURS * 3600:
            return False
        return cached.get("fetched_week") == _iso_week(now)
    except Exception:
        return False


def _in_nfp_window(now):
    """True if now is within +/-60 minutes of the US Non-Farm Payrolls
    release: the first Friday of the month, 08:30 ET
    (America/New_York, so EST/EDT is handled by zoneinfo — 08:30 ET
    is 13:30 UTC in winter (EST, UTC-5) and 12:30 UTC in summer
    (EDT, UTC-4)).

    LIMITATION (documented, Final Scope): NFP is the ONLY hardcoded
    guard. CPI and FOMC have NO hardcoded guard — CPI is monthly on
    varying weekdays and FOMC meets 8x/year on varying dates, so
    their times cannot be derived from a fixed rule. When the
    calendar is unavailable outside the NFP window, DAT signals
    proceed with that residual risk."""
    et = now.astimezone(ET)
    first = et.replace(day=1, hour=8, minute=30, second=0, microsecond=0)
    days_to_friday = (4 - first.weekday()) % 7
    nfp = first + timedelta(days=days_to_friday)
    return abs((et - nfp).total_seconds()) <= 60 * 60


def _fetch_calendar_events(now):
    """Return (events, source); source is "live", "cache" or
    "unavailable". Live success rewrites the cache (fetched_at +
    fetched_week). A valid cache is returned as "cache". A stale
    cache is NOT trusted as the calendar, but its events are still
    returned with source "unavailable" so the fail-closed rule can
    check them with the wide +/-120 min window. No cache at all
    returns (None, "unavailable") — the NFP guard decides then."""
    events, errors = None, []
    for url in CAL_URLS:
        try:
            response = requests.get(url, timeout=12,
                                    headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            events = response.json()
            if not isinstance(events, list):
                raise ValueError("Calendar response is not a list")
            # V2.18 Phase 4 item 1: atomic write (was direct write_text).
            state_io.atomic_write_json(CALENDAR_CACHE, {
                "fetched_at": now.isoformat(),
                "fetched_week": _iso_week(now), "events": events},
                indent=None)
            return events, "live"
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    try:
        cached = json.loads(CALENDAR_CACHE.read_text(encoding="utf-8"))
        if _cache_is_valid(cached, now):
            fetched = datetime.fromisoformat(cached["fetched_at"])
            if fetched.tzinfo is None:
                fetched = fetched.replace(tzinfo=UTC)
            age = (now - fetched.astimezone(UTC)).total_seconds()
            print(f"DAT news: using cached calendar ({age / 3600:.1f}h old)")
            return cached["events"], "cache"
        if isinstance(cached.get("events"), list):
            print("DAT news: cached calendar is stale (wrong ISO week or "
                  "older than 7 days) — fail-closed.")
            return cached["events"], "unavailable"
    except Exception as exc:
        errors.append(f"cache: {exc}")
    print("DAT news: calendar unavailable (no usable cache) — fail-closed: "
          "DAT signals blocked only inside the NFP guard window.",
          "Errors:", " | ".join(errors))
    return None, "unavailable"


_FETCH = object()  # sentinel: news_blocked() fetches the calendar itself


def news_blocked(pair, now=None, events=_FETCH, source=None):
    """True if a DAT signal for `pair` must be skipped because of news.

    V2.18 Phase 3 (fail-closed, Final Scope):
    - Calendar live or from a valid cache: a High-impact event for
      the pair's currencies blocks within the window around now —
      live: -30/+60 min; cached: +/-120 min (stale times get a wide
      margin).
    - Calendar unavailable (fetch failed and no valid cache): the
      fail-closed rule applies. Its event sources, in priority
      order: (1) a stale cache's USD High events, checked with the
      wide +/-120 min window; (2) if there is no cache at all, the
      hardcoded NFP guard — first Friday of the month, 08:30 ET,
      +/-60 min. All 7 pairs carry USD, so all 7 are blocked in
      that window; a pair without USD would not be.
    - /forecast and /analysis call check_pair() directly and never
      call this, so they are unaffected.
    LIMITATION: CPI and FOMC have NO hardcoded guard (see
    _in_nfp_window) — outside the NFP window with no calendar, DAT
    signals proceed with that residual risk."""
    now = now or datetime.now(UTC)
    if events is _FETCH:
        events, source = _fetch_calendar_events(now)
    if events is None:
        # No calendar and no cache at all: NFP hardcoded guard only.
        if "USD" not in PAIRS[pair]["currencies"]:
            return False
        blocked = _in_nfp_window(now)
        if blocked:
            print(f"DAT news: blocked {pair} — calendar unavailable, "
                  "inside the NFP guard window (first Friday 08:30 ET).")
        return blocked
    if not events:
        return False
    if source in ("cache", "unavailable"):
        before, after = NEWS_CACHE_BEFORE_MIN, NEWS_CACHE_AFTER_MIN
    else:
        before, after = NEWS_BEFORE_MIN, NEWS_AFTER_MIN
    wanted = set(PAIRS[pair]["currencies"])
    for event in events:
        if event.get("country") not in wanted or event.get("impact") != "High":
            continue
        try:
            event_time = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=UTC)
        except (KeyError, TypeError, ValueError):
            continue
        minutes = (event_time - now).total_seconds() / 60
        if -before <= minutes <= after:
            print(f"DAT news: blocked {pair} — {event.get('title', 'high-impact event')}")
            return True
    return False


# ---------------------------------------------------------------------------
# Live check (same logic as live_check.py check_one)
# ---------------------------------------------------------------------------

def check_pair(pair, df=None):
    """Check one pair for a fresh DAT setup. Returns a dict with keys:
    pair, last_price, last_bar, h4_trend (-1/0/1), signal (None or a dict
    with side, pattern, entry, sl, tp1, tp2, risk, lot, entry_bar),
    recent_setups, diag. If df is given (15m OHLC with a tz-aware
    DatetimeIndex), it is used as-is instead of fetching — for tests
    and frozen-fixture runs. Default (df=None) fetches live data,
    as before."""
    info = PAIRS[pair]
    if df is None:
        df = add_atr(fetch(info["ticker"]))
    else:
        df = df.copy()
        if "atr" not in df.columns:
            df = add_atr(df)
    o = df["Open"].values
    h = df["High"].values
    l = df["Low"].values
    c = df["Close"].values
    atr = df["atr"].values
    idx = df.index
    n = len(df)

    trend_h4 = h4_trend_series(df)
    trend_at = trend_h4.reindex(idx, method="ffill").fillna(0).values.astype(int)
    trend_now = int(trend_at[-1])

    ph, pl = pivots(df["High"], df["Low"])
    ph_pos = np.array([p[0] for p in ph]) if ph else np.array([], dtype=int)
    ph_pr = np.array([p[1] for p in ph]) if ph else np.array([])
    pl_pos = np.array([p[0] for p in pl]) if pl else np.array([], dtype=int)
    pl_pr = np.array([p[1] for p in pl]) if pl else np.array([])

    def near_zone(i, direction, extreme, entry_i):
        tol = ZONE_TOL_ATR * atr[i]
        if direction > 0:
            m = ((pl_pos < i) & (pl_pos >= i - ZONE_LOOKBACK)
                 & confirmed_zone_mask(pl_pos, entry_i))
            return bool(np.any(np.abs(pl_pr[m] - extreme) <= tol))
        m = ((ph_pos < i) & (ph_pos >= i - ZONE_LOOKBACK)
             & confirmed_zone_mask(ph_pos, entry_i))
        return bool(np.any(np.abs(ph_pr[m] - extreme) <= tol))

    last_price = float(c[-1])
    result = {
        "pair": pair,
        "last_price": last_price,
        "last_bar": str(idx[-1]),
        "h4_trend": trend_now,
        "signal": None,
        "recent_setups": [],
        "diag": {"patterns_found": 0, "confirm_fail": 0,
                 "trend_block": 0, "zone_block": 0},
    }

    start = max(250, n - SCAN_BARS)
    for i in range(start, n):
        if i < 2:
            continue
        direction, pname, p_start = detect_pattern(df, i - 2)
        if direction == 0:
            continue
        result["diag"]["patterns_found"] += 1
        if not confirmation_ok(df, i - 1, direction):
            result["diag"]["confirm_fail"] += 1
            continue
        if trend_at[i - 1] != direction:
            result["diag"]["trend_block"] += 1
            continue
        if direction > 0:
            extreme = min(l[p_start:i - 1])
        else:
            extreme = max(h[p_start:i - 1])
        if not near_zone(p_start, direction, extreme, i):
            result["diag"]["zone_block"] += 1
            continue
        a = atr[i - 1]
        entry = float(o[i])
        if direction > 0:
            sl = float(min(l[p_start:i]) - a)
            risk = entry - sl
        else:
            sl = float(max(h[p_start:i]) + a)
            risk = sl - entry
        if risk <= 0:
            continue
        tp1 = entry + direction * TP1_R * risk
        tp2 = entry + direction * TP2_R * risk
        # Evaluate bars after entry (SL first on a same-bar SL+TP hit is
        # handled by the outcome tracker; here we mirror live_check).
        status = "live"
        tp1_done = False
        sl_live = sl
        for j in range(i + 1, n):
            if direction > 0:
                if l[j] <= sl_live:
                    status = "SL" if not tp1_done else "SL-after-TP1"
                    break
                if not tp1_done and h[j] >= tp1:
                    tp1_done = True
                    sl_live = entry
                elif tp1_done and h[j] >= tp2:
                    status = "TP2"
                    break
            else:
                if h[j] >= sl_live:
                    status = "SL" if not tp1_done else "SL-after-TP1"
                    break
                if not tp1_done and l[j] <= tp1:
                    tp1_done = True
                    sl_live = entry
                elif tp1_done and l[j] <= tp2:
                    status = "TP2"
                    break
        bars_ago = n - 1 - i
        lot, risk_001 = _lot_size(pair, risk, last_price)
        rec = {
            "side": "BUY" if direction > 0 else "SELL",
            "pattern": pname,
            "entry": round(entry, 5),
            "sl": round(sl, 5),
            "tp1": round(tp1, 5),
            "tp2": round(tp2, 5),
            "risk": round(float(risk), 6),
            "entry_bar": str(idx[i]),
            "bars_ago": bars_ago,
            "status": status,
            "lot": lot,
            "risk_0.01lot_usd": risk_001,
        }
        result["recent_setups"].append(rec)
        if status == "live" and bars_ago <= FRESH_BARS and lot >= 0.01:
            result["signal"] = rec

    return result


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------

def format_dat_signal(rec, pair):
    """Bengali DAT signal message. rec is a check_pair() result (or a signal
    dict directly). Header 'নাফি সিগন্যাল' distinguishes it from the bot's
    own strategy signals. Always carries the break-even / no-guarantee note."""
    sig = rec.get("signal") if isinstance(rec, dict) and rec.get("signal") else rec
    if not sig:
        return ""
    trend = rec.get("h4_trend", 0) if isinstance(rec, dict) else 0
    trend_txt = {1: "H4 ট্রেন্ড: আপ (HH+HL)", -1: "H4 ট্রেন্ড: ডাউন (LH+LL)",
                 0: "H4 ট্রেন্ড: সাইডওয়েজ"}.get(trend, "")
    side_bn = "বাই (BUY)" if sig["side"] == "BUY" else "সেল (SELL)"
    # V2.18 Phase 2: after live validation, show the re-anchored levels
    # and how far the entry drifted from the original signal (transparency).
    drift_txt = ""
    if sig.get("drift_atr") is not None:
        drift_txt = (
            f"Live যাচাই: মূল entry {_fmt(pair, sig.get('orig_entry', sig['entry']))} "
            f"থেকে drift {sig['drift_atr']:.2f} ATR — entry পুনর্নির্ধারণ করা হয়েছে।\n"
        )
    spot_txt = ""
    if sig.get("price_source") == "স্পট":
        spot_txt = (
            f"স্পট দাম (MT5): Entry {_fmt(pair, sig['entry_spot'])} | "
            f"SL {_fmt(pair, sig['sl_spot'])} | TP1 {_fmt(pair, sig['tp1_spot'])} | "
            f"TP2 {_fmt(pair, sig['tp2_spot'])}\n"
        )
    # Phase 1 (a): show the ACTUAL dollar risk of the chosen lot, not just
    # "$10". _lot_size() floors the lot to 0.01 steps, so the real risk is
    # usually below $10 (e.g. EURUSD lot 0.09 -> $9.09); risk_0.01lot_usd
    # (loss per 0.01 lot) was already computed but never displayed.
    # Calculation unchanged — display only. Falls back to the old line when
    # risk_0.01lot_usd is absent (e.g. hand-built dicts in tests).
    lot_txt = f"Lot size (ডেমো $1000, রিস্ক ১% = $10): {sig['lot']:.2f} লট"
    risk_001 = sig.get("risk_0.01lot_usd")
    if risk_001 is not None and sig.get("lot"):
        actual_risk = sig["lot"] / 0.01 * float(risk_001)
        lot_txt += f" (আসল রিস্ক ${actual_risk:.2f})"
    return (
        f"📈 নাফি সিগন্যাল — {pair} {side_bn}\n"
        f"প্যাটার্ন: {sig['pattern']}\n"
        f"Entry: {_fmt(pair, sig['entry'])}\n"
        f"Stop Loss: {_fmt(pair, sig['sl'])}\n"
        f"Take Profit 1 (৫০% ক্লোজ): {_fmt(pair, sig['tp1'])}\n"
        f"Take Profit 2: {_fmt(pair, sig['tp2'])}\n"
        f"{lot_txt}\n"
        f"টাইমফ্রেম: M15 এন্ট্রি + H4 ট্রেন্ড | {trend_txt}\n"
        f"সেটআপের সময়: {sig.get('entry_bar', '')} (বাংলাদেশ)\n"
        f"{drift_txt}"
        f"{spot_txt}"
        "\n"
        "⚠️ লাভের গ্যারান্টি নেই — এই স্ট্র্যাটেজি ব্যাকটেস্টে লোকসানে "
        "(২৩৮ ট্রেডে −১৬.৪১R, উইন রেট ৪০.৩%)। "
        "আগে ডেমোতে যাচাই করো, রিয়েল টাকায় নয়।"
    )


def dat_outcome_report_text(trade):
    """Bengali outcome report for a closed DAT trade, same style as
    bot.py outcome_report_text, clearly labeled নাফি সিগন্যাল."""
    side = trade.get("side", "")
    result = trade.get("result", "")
    entry = float(trade["entry"])
    r_val = float(trade.get("r_net", 0.0))
    close_price = float(trade.get("exit", entry))
    pair = trade.get("pair", "")
    emoji = {"WIN": "✅", "LOSS": "❌", "TIMEOUT": "⏱️", "AMBIGUOUS": "❓"}.get(result, "")
    if result == "WIN":
        r_txt = f"+{r_val:.2f}R"
    elif result == "LOSS":
        r_txt = f"{r_val:.2f}R"
    elif result == "TIMEOUT":
        r_txt = f"{r_val:+.2f}R"
    else:
        r_txt = "অনিশ্চিত"
    dur_txt = ""
    try:
        start = datetime.fromisoformat(str(trade["entry_bar"]))
        end = datetime.fromisoformat(str(trade["closed"]))
        mins = int((end - start).total_seconds() / 60)
        dur_txt = (f" | সময়: {mins // 60} ঘণ্টা {mins % 60} মিনিট"
                   if mins >= 60 else f" | সময়: {mins} মিনিট")
    except Exception:
        pass
    result_bn = {"WIN": "জিতেছে (TP হিট)", "LOSS": "হেরেছে (SL হিট)",
                 "TIMEOUT": "সময় শেষ",
                 "AMBIGUOUS": "SL ও TP একই ক্যান্ডেলে"}.get(result, result)
    return (
        f"📊 নাফি সিগন্যাল ফলাফল {emoji}\n"
        f"{pair} {side} — {result_bn}\n"
        f"Entry: {_fmt(pair, entry)} → Close: {_fmt(pair, close_price)}\n"
        f"ফল: {r_txt}{dur_txt}"
    )


# ---------------------------------------------------------------------------
# State handling (state["dat"], backward compatible — always .get defaults)
# ---------------------------------------------------------------------------

def _dat_state(state):
    dat = state.get("dat")
    if not isinstance(dat, dict):
        dat = {"seen": [], "open": [], "day_counts": {}, "stats": {},
               "last_check": ""}
        state["dat"] = dat
    dat.setdefault("seen", [])
    dat.setdefault("open", [])
    dat.setdefault("day_counts", {})
    dat.setdefault("stats", {})
    dat.setdefault("last_check", "")
    dat.setdefault("history", [])
    return dat


def _stats_for(dat, pair):
    return dat["stats"].setdefault(
        pair, {"wins": 0, "losses": 0, "timeouts": 0, "net_R": 0.0})


# ---------------------------------------------------------------------------
# Live-entry validation (V2.18 Phase 2) — gold validate_live_entry pattern,
# DAT version. Validation lives ONLY here and at the two call sites
# (run_dat_check, bot.py dat_signal_for_pair); check_pair() is untouched.
# ---------------------------------------------------------------------------

def _dat_live_quote(pair, quote_fn=None):
    """Fresh 1-minute quote for a DAT pair, same Yahoo ticker/basis as the
    15m candles so the drift check is like-for-like. Returns
    (price, stamp_utc, age_seconds) or None when unavailable.
    quote_fn(pair, ticker) injects a stub for tests."""
    ticker = PAIRS[pair]["ticker"]
    if quote_fn is not None:
        try:
            return quote_fn(pair, ticker)
        except Exception as exc:
            print(f"DAT live quote stub failed for {pair}: {exc}")
            return None
    try:
        q = yf.download(ticker, period="1d", interval="1m", progress=False,
                        auto_adjust=False, threads=False, timeout=30)
        if q is None or q.empty:
            return None
        if isinstance(q.columns, pd.MultiIndex):
            q.columns = q.columns.get_level_values(0)
        q = q.dropna(subset=["Close"])
        if q.empty:
            return None
        stamp = pd.Timestamp(q.index[-1])
        stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
        age = (pd.Timestamp.now(tz="UTC") - stamp).total_seconds()
        return float(q["Close"].iloc[-1]), stamp, age
    except Exception as exc:
        print(f"DAT live quote unavailable for {pair}: {exc}")
        return None


def _dat_spot_price(pair, spot_fn=None):
    """gold-api spot price for XAU/XAG — display anchor only (gold's
    entry_spot pattern). Returns None for other pairs or on failure;
    a missing spot never blocks the signal."""
    if pair not in ("XAUUSD", "XAGUSD"):
        return None
    if spot_fn is not None:
        try:
            return spot_fn(pair)
        except Exception as exc:
            print(f"DAT spot stub failed for {pair}: {exc}")
            return None
    symbol = "XAU" if pair == "XAUUSD" else "XAG"
    try:
        resp = requests.get(f"https://api.gold-api.com/price/{symbol}", timeout=10)
        resp.raise_for_status()
        price = float(resp.json()["price"])
        return price if price > 0 else None
    except Exception as exc:
        print(f"DAT spot unavailable for {pair}: {exc}")
        return None


def _atr_at_entry(pair, sig, atr_fn=None):
    """ATR(20) on 15m at the signal's entry bar — the same ATR the signal
    was built with. Returns None if unavailable. check_pair() is NOT
    changed (Phase 2 rule), so the ATR is fetched here instead of being
    carried in the signal dict."""
    if atr_fn is not None:
        try:
            return atr_fn(pair, sig)
        except Exception as exc:
            print(f"DAT ATR stub failed for {pair}: {exc}")
            return None
    try:
        df = add_atr(fetch(PAIRS[pair]["ticker"], period="5d", interval="15m"))
        entry_bar = pd.Timestamp(sig["entry_bar"])
        if entry_bar.tzinfo is None:
            entry_bar = entry_bar.tz_localize(BD)
        if entry_bar in df.index:
            return float(df["atr"].loc[entry_bar])
        past = df.index[df.index <= entry_bar]
        if len(past):
            return float(df["atr"].loc[past[-1]])
        return float(df["atr"].iloc[-1])
    except Exception as exc:
        print(f"DAT ATR fetch failed for {pair}: {exc}")
        return None


def validate_dat_live_entry(pair, sig, quote_fn=None, spot_fn=None, atr_fn=None):
    """V2.18 Phase 2: validate a DAT signal against a fresh live quote
    (gold validate_live_entry pattern, DAT version).

    Flow (remediation plan, workstream 2):
    1. Fresh quote — none, or age > 900s, blocks the signal.
    2. drift = |live - entry| / ATR(at entry bar); > 0.50 ATR blocks.
       The caller does NOT mark a blocked signal seen, so the next run
       can reconsider it once the price settles.
    3. Acceptable quote re-anchors the entry: entry = live; SL, TP1,
       TP2 shift by the same distance, so risk and RR 3.0 (TP1 1.5R,
       TP2 3R) are unchanged.
    4. Re-verify: live price must not be at/beyond SL; lot is
       recomputed ($10 risk); lot < 0.01 blocks.
    5. XAU/XAG get a spot anchor for display (gold's entry_spot
       pattern); the futures levels stay in the signal for outcome
       tracking. The drift check always uses the Yahoo futures quote —
       a spot-vs-futures basis would otherwise block every XAU/XAG
       signal.

    Returns the re-anchored signal dict (a copy; the input is untouched).
    Raises RuntimeError to BLOCK the signal.
    """
    quote = _dat_live_quote(pair, quote_fn)
    if quote is None:
        raise RuntimeError("DAT live quote unavailable; signal blocked")
    live, stamp, age = quote
    if age < -60 or age > DAT_LIVE_QUOTE_MAX_AGE_SECONDS:
        raise RuntimeError(f"DAT quote stale: {age:.0f}s")
    atr = _atr_at_entry(pair, sig, atr_fn)
    if atr is None or atr <= 0:
        raise RuntimeError("DAT ATR unavailable; signal blocked")
    entry = float(sig["entry"])
    direction = 1 if sig["side"] == "BUY" else -1
    drift = abs(live - entry)
    drift_atr = drift / atr
    if drift_atr > DAT_LIVE_MAX_DRIFT_ATR:
        raise RuntimeError(
            f"DAT entry drift {drift_atr:.2f} ATR exceeds "
            f"{DAT_LIVE_MAX_DRIFT_ATR:.2f} ATR limit")
    delta = live - entry
    # Re-verify against the ORIGINAL SL (the pattern-based level): if the
    # live price is already at/beyond it, the setup is dead — the shifted
    # SL below can never catch this (live - shifted SL == entry - SL).
    if ((direction > 0 and live <= float(sig["sl"]))
            or (direction < 0 and live >= float(sig["sl"]))):
        raise RuntimeError("DAT live price at/beyond SL; signal blocked")
    new_sl = float(sig["sl"]) + delta
    risk = abs(live - new_sl)
    if risk <= 0:
        raise RuntimeError("DAT invalid risk after re-anchor; signal blocked")
    new_tp1 = live + direction * TP1_R * risk
    new_tp2 = live + direction * TP2_R * risk
    lot, risk_001 = _lot_size(pair, risk, live)
    if lot < 0.01:
        raise RuntimeError(
            f"DAT lot too small; 0.01 lot risks ${risk_001:.2f} (> $10)")
    out = dict(sig)
    out["orig_entry"] = entry
    out["drift"] = round(drift, 6)
    out["drift_atr"] = round(drift_atr, 3)
    out["quote_time"] = stamp.isoformat()
    out["entry"] = round(live, 5)
    out["sl"] = round(new_sl, 5)
    out["tp1"] = round(new_tp1, 5)
    out["tp2"] = round(new_tp2, 5)
    out["risk"] = round(float(risk), 6)
    out["lot"] = lot
    out["risk_0.01lot_usd"] = risk_001
    if pair in ("XAUUSD", "XAGUSD"):
        spot = _dat_spot_price(pair, spot_fn)
        if spot is not None:
            shift = spot - live
            out["entry_spot"] = round(spot, 5)
            out["sl_spot"] = round(new_sl + shift, 5)
            out["tp1_spot"] = round(new_tp1 + shift, 5)
            out["tp2_spot"] = round(new_tp2 + shift, 5)
            out["spot_shift"] = round(shift, 5)
            out["price_source"] = "স্পট"
        else:
            out["entry_spot"] = round(live, 5)
            out["sl_spot"] = round(new_sl, 5)
            out["tp1_spot"] = round(new_tp1, 5)
            out["tp2_spot"] = round(new_tp2, 5)
            out["spot_shift"] = 0.0
            out["price_source"] = "ফিউচার (স্পট পাওয়া যায়নি)"
    return out


def run_dat_check(state):
    """Check all 7 pairs; apply 2-hour dedup per pair+setup and max 2
    trades/day per pair using state['dat']; record open trades in
    state['dat']['open']. Returns fresh check_pair result dicts (each with
    a 'signal') for bot.py to send. Never raises for one bad pair."""
    dat = _dat_state(state)
    now = datetime.now(UTC)
    today = now.astimezone(BD).strftime("%Y-%m-%d")
    fresh = []
    events = None
    _src = "unavailable"
    try:
        events, _src = _fetch_calendar_events(now)
    except Exception as exc:
        print("DAT news: calendar fetch failed:", exc)
        events, _src = None, "unavailable"
    for pair in PAIRS:
        try:
            rec = check_pair(pair)
        except Exception as exc:
            print(f"DAT check failed for {pair}: {exc}")
            continue
        sig = rec.get("signal")
        if not sig:
            continue
        # News filter (V2.18 Phase 3, fail-closed): news_blocked()
        # decides from (events, source) — live/cache windows, the
        # stale-cache +/-120 min rule, or the NFP guard when there
        # is no cache at all. /forecast and /analysis never reach
        # here (they call check_pair directly).
        if news_blocked(pair, now=now, events=events, source=_src):
            continue
        # One open DAT trade at a time per pair (as in the backtest).
        if any(t.get("pair") == pair for t in dat["open"]):
            print(f"DAT {pair}: already an open trade, skipping")
            continue
        day_key = f"{pair}|{today}"
        if dat["day_counts"].get(day_key, 0) >= MAX_TRADES_PER_DAY:
            print(f"DAT {pair}: daily limit ({MAX_TRADES_PER_DAY}) reached")
            continue
        seen_key = f"{pair}|{sig['entry_bar']}|{sig['side']}"
        if seen_key in dat["seen"]:
            continue
        # V2.18 Phase 2: live-entry validation — AFTER all filters, BEFORE
        # marking seen/open. A blocked signal is NOT marked seen, so the
        # setup can be reconsidered on the next run when the price settles.
        # The block reason is logged and recorded in dat["validation_blocks"]
        # (capped at 20, inside the existing "dat" dict — no new top-level
        # state key) so it can be verified later.
        if DAT_LIVE_VALIDATION:
            try:
                sig = validate_dat_live_entry(pair, sig)
                rec["signal"] = sig
            except RuntimeError as exc:
                print(f"DAT {pair}: live validation blocked signal — {exc}")
                dat.setdefault("validation_blocks", []).append({
                    "pair": pair, "entry_bar": sig["entry_bar"],
                    "side": sig["side"], "reason": str(exc),
                    "at": now.isoformat(),
                })
                dat["validation_blocks"] = dat["validation_blocks"][-20:]
                continue
        dat["seen"].append(seen_key)
        dat["seen"] = dat["seen"][-100:]
        dat["day_counts"][day_key] = dat["day_counts"].get(day_key, 0) + 1
        # Prune day_counts older than 3 days.
        for key in list(dat["day_counts"]):
            try:
                if key.rsplit("|", 1)[1] < (now.astimezone(BD) - timedelta(days=3)).strftime("%Y-%m-%d"):
                    del dat["day_counts"][key]
            except Exception:
                pass
        dat["open"].append({
            "pair": pair, "side": sig["side"], "pattern": sig["pattern"],
            "entry": sig["entry"], "sl": sig["sl"], "tp1": sig["tp1"],
            "tp2": sig["tp2"], "risk": sig["risk"], "lot": sig["lot"],
            "spread": PAIRS[pair]["spread"],
            "dir": 1 if sig["side"] == "BUY" else -1,
            "entry_bar": sig["entry_bar"], "tp1_done": False,
            "r_banked": 0.0,
        })
        fresh.append(rec)
    dat["last_check"] = now.isoformat()
    return fresh


def update_dat_outcomes(state):
    """Evaluate open DAT trades against recent 15m candles; close them
    (WIN/LOSS/TIMEOUT/AMBIGUOUS + R + duration, same conventions as
    bot.py update_outcomes). Only touches state['dat']['open'] — never
    state['open'] (gold trades). Returns closed trades for bot.py to report."""
    dat = _dat_state(state)
    if not dat["open"]:
        return []
    by_pair = {}
    for trade in dat["open"]:
        by_pair.setdefault(trade["pair"], []).append(trade)
    closed = []
    still_open = []
    for pair, trades in by_pair.items():
        try:
            df = fetch(PAIRS[pair]["ticker"], period="5d", interval="15m")
        except Exception as exc:
            print(f"DAT outcomes: fetch failed for {pair}: {exc}")
            still_open.extend(trades)
            continue
        for trade in trades:
            try:
                entry_time = pd.Timestamp(trade["entry_bar"])
                if df.index.tz is not None and entry_time.tzinfo is None:
                    entry_time = entry_time.tz_localize(df.index.tz)
                elif df.index.tz is None and entry_time.tzinfo is not None:
                    entry_time = entry_time.tz_convert(None)
                later = df.loc[df.index > entry_time]
            except Exception as exc:
                print("DAT outcomes: could not evaluate stored trade:", exc)
                still_open.append(trade)
                continue
            result = None
            close_time = None
            close_price = None
            tp1_done = bool(trade.get("tp1_done", False))
            r_banked = float(trade.get("r_banked", 0.0))
            sl_live = float(trade["sl"])
            entry = float(trade["entry"])
            risk = float(trade["risk"])
            direction = int(trade["dir"])
            completed = later.iloc[:-1]  # exclude possibly-forming candle
            for candle_time, bar in completed.iterrows():
                high, low = float(bar["High"]), float(bar["Low"])
                if direction > 0:
                    stop_hit = low <= sl_live
                    tp1_hit = (not tp1_done) and high >= float(trade["tp1"])
                    tp2_hit = tp1_done and high >= float(trade["tp2"])
                else:
                    stop_hit = high >= sl_live
                    tp1_hit = (not tp1_done) and low <= float(trade["tp1"])
                    tp2_hit = tp1_done and low <= float(trade["tp2"])
                if stop_hit and (tp1_hit or tp2_hit):
                    result, close_price = "AMBIGUOUS", entry
                    close_time = candle_time
                    break
                if stop_hit:
                    result = "LOSS" if not tp1_done else "WIN"
                    close_price = sl_live
                    close_time = candle_time
                    break
                if tp1_hit:
                    tp1_done = True
                    r_banked = 0.5 * TP1_R
                    sl_live = entry  # move SL to breakeven
                    continue
                if tp2_hit:
                    result, close_price = "WIN", float(trade["tp2"])
                    close_time = candle_time
                    break
            if not result and len(completed) >= MAX_HOLD_BARS:
                expiry = completed.iloc[MAX_HOLD_BARS - 1]
                result = "TIMEOUT"
                close_price = float(expiry["Close"])
                close_time = completed.index[MAX_HOLD_BARS - 1]
            if result:
                if result == "WIN" and close_price == float(trade["tp2"]):
                    gross = r_banked + 0.5 * TP2_R
                elif result == "WIN":  # SL-after-TP1 at breakeven
                    gross = r_banked
                elif result == "LOSS":
                    gross = -1.0
                elif result == "TIMEOUT":
                    rest_r = (close_price - entry) / risk * direction
                    gross = r_banked + (0.5 if tp1_done else 1.0) * rest_r
                else:  # AMBIGUOUS
                    gross = 0.0
                spread_r = float(trade.get("spread", 0.0)) / risk if risk else 0.0
                r_net = 0.0 if result == "AMBIGUOUS" else round(gross - spread_r, 4)
                trade["result"] = result
                trade["closed"] = (close_time.isoformat()
                                   if hasattr(close_time, "isoformat") else str(close_time))
                trade["exit"] = close_price
                trade["r_net"] = r_net
                trade["tp1_done"] = tp1_done
                stats = _stats_for(dat, pair)
                if result == "WIN":
                    stats["wins"] += 1
                elif result == "LOSS":
                    stats["losses"] += 1
                elif result == "TIMEOUT":
                    stats["timeouts"] += 1
                stats["net_R"] = round(stats["net_R"] + r_net, 4)
                dat["history"].append(dict(trade))
                dat["history"] = dat["history"][-100:]
                closed.append(trade)
            else:
                trade["tp1_done"] = tp1_done
                trade["r_banked"] = r_banked
                still_open.append(trade)
    dat["open"] = still_open
    return closed
