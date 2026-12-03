"""Gold signal bot V2.14 — /price /news /performance, DXY filter, S/R + lot size, VWAP.

V2.14: /price is now answered directly by the Cloudflare Worker (spot, in
  seconds); auto outcome reports when a signal closes (WIN/LOSS/TIMEOUT/
  AMBIGUOUS); price alerts near the decision-note levels (support 3567 /
  resistance 3742, 27 Nov 2026 data).

V2.13: Spot prices — signals and /price now use live spot XAU/USD
  (gold-api.com, free, no key) for entry/SL/TP and the /price quote, so they
  match MT5. Strategy candles still come from GC=F (Yahoo); the futures->spot
  shift preserves SL/TP distances. Falls back to GC=F if spot is unavailable.

V2.12: Weak strategies disabled — MACD, Bollinger, Breakout, Engulfing,
  RSI Divergence and Ichimoku no longer send signals (they lost -8 to -22R
  in the 69-day backtest and kept losing live). Only VWAP stays from Weak
  (backtest +14.0R). Active now: Strong EMA Pullback, Medium Stochastic +
  Fibonacci, Weak VWAP only. Disabled functions stay in the file so they
  can be re-enabled later.

V2.10: multi-user support — TELEGRAM_CHAT_ID is a comma-separated list of
  allowed chat IDs (owner + friends); send() delivers to every chat.

V2.11: private manual replies — when MANUAL_CHAT_ID is set (workflow dispatch
  input manual_chat_id, sent by the Cloudflare Worker), a manual/on-demand
  command replies ONLY to that chat; scheduled auto runs (no MANUAL_CHAT_ID)
  still broadcast to all CHATS.

V2.8 changes (on top of V2.7: 24-hour operation, no daily signal limit):
  - New Telegram commands: /price (live GC=F quote), /news (latest 5 gold/USD
    headlines, on demand only — does not touch the 10-min auto news), /performance
    (per-strategy WIN/LOSS from state.json history).
  - DXY filter: DXY (^DX-Y.NYB / DX=F, 1h) rising strongly only WARNS on BUY
    signals ("DXY শক্তিশালী — BUY সাবধানে"); it never blocks a Strong signal.
  - Support/Resistance: H1 last-50-candle high/low shown in every signal.
  - Lot size: SL distance + lot size for $10 / $20 / $50 risk (0.01 lot = $1 per $1 move).
  - New strategies (both WEAK until proven otherwise): Ichimoku TK-cross + VWAP cross.
    Backtest 2026-09-16..2026-11-24, GC=F M15, 2R target, 96-bar expiry:
    Ichimoku 26 signals, 5W/21L, -11.0R; VWAP 85 signals, 33W/52L, +14.0R.
    VWAP's +14R comes from one strong downtrend window with no spread/slippage
    modelled, so it stays Weak — one window is not proof.
  - V2.7 categories from 69-day backtest (2026-09-16 to 2026-11-24, GC=F M15, gold -18.6%):
  STRONG: EMA Pullback baseline +6.0R (27 signals); ADX(14)>25 subset +10.0R (11 signals).
  MEDIUM: Stochastic +1.0R (62), Fibonacci+trend +1.0R (68) — breakeven before spread.
  WEAK (lost money in backtest — trade only as information, with care):
    MACD -8.0R, Breakout -9.7R, Engulfing -11.0R, Bollinger -17.1R, RSI divergence -22.2R.
    V2.12: these five + Ichimoku -11.0R are DISABLED; only VWAP (+14.0R) still sends signals.
  Backtest was one strong downtrend, so mean-reversion (Weak) strategies were punished
  and trend strategies flattered; results are not a promise. Spread/slippage not modelled.
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

import dat_signals  # DAT 7-pair signals (Part 1) — additional, gold logic untouched
import sent_journal  # V2.18 Phase 4 item 2: append-only sent journal
import state_io  # V2.18 Phase 4 item 1: shared atomic writes

SYMBOL = "GC=F"  # Yahoo gold-futures proxy; not broker spot XAU/USD
MAX_SIGNALS = 999  # V2.7: effectively unlimited — no daily signal limit (was 8 in V2.5)
MIN_GAP_MINUTES = 45
MIN_SCORE = 80  # V2.4 loosened from 85: accept slightly weaker qualifying setups
SL_ATR_BUFFER = 0.20
REWARD_RISK = 2.0
LIVE_MAX_DRIFT_ATR = 0.50  # V2.4 loosened from 0.25: live price may drift up to 0.50 ATR from candle close
LIVE_QUOTE_MAX_AGE_SECONDS = 900  # V2.7: was 180 — Yahoo GC=F 1m feed lags ~10 min (quote stale 659s blocked signals), so allow up to 15 min; drift check (0.50 ATR) still protects entry
SPOT_API_URL = "https://api.gold-api.com/price/XAU"  # V2.13: free spot XAU/USD, no key
TRADE_EXPIRY_BARS = 96
LOOKBACK_CANDLES = 4  # V2.18: also check the last 4 closed M15 candles (~60 min)

# V2.7 multi-strategy categories (backtest 2026-09-16..2026-11-24, 69 days, gold -18.6%).
CATEGORY_LABEL = {"strong": "🟢 শক্তিশালী", "medium": "🟡 মাঝারি", "weak": "🔴 দুর্বল"}
# Backtest total R per strategy, shown as a warning for Weak strategies.
# V2.8: Ichimoku / VWAP values are filled in from the V2.8 backtest (same
# 2026-09-16..2026-11-24 GC=F M15 window as V2.5).
STRATEGY_BACKTEST_R = {
    "EMA Pullback": 6.0, "Stochastic": 1.0, "Fibonacci": 1.0, "MACD": -8.0,
    "Bollinger": -17.1, "Breakout": -9.7, "Engulfing": -11.0, "RSI Divergence": -22.2,
    "Ichimoku": -11.0, "VWAP": 14.0,
}
CAL_URLS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json", "https://cdn-nfs.faireconomy.media/ff_calendar_thisweek.json"]
CALENDAR_CACHE = Path("calendar_cache.json")
CALENDAR_MAX_AGE_HOURS = 168  # 7 days (V2.18 Phase 3) — same value in dat_signals.py; keep both in sync
STATE = Path("state.json")
TOKEN = os.getenv("TELEGRAM_TOKEN", "")
CHATS = [c.strip() for c in os.getenv("TELEGRAM_CHAT_ID", "").split(",") if c.strip()]
CHAT = CHATS[0] if CHATS else ""  # backward-compat alias: first (owner) chat
# V2.11: manual/on-demand reply target — set by the workflow from dispatch
# input manual_chat_id. When set, send()/send_chart() reply only to this chat;
# when empty (scheduled auto runs), they broadcast to all CHATS.
REPLY_TO = os.getenv("MANUAL_CHAT_ID", "").strip() or None
UTC = timezone.utc
BD = timezone(timedelta(hours=6))


def _send_to_chats(message, chat_ids, parse_mode=None):
    """Send *message* to exactly these chats.

    Returns ``(results, errors)``: per-chat "sent"/"failed" and the
    first error per failed chat. Never raises — callers decide what a
    failure means (send() raises only when ALL chats failed).
    """
    results = {}
    errors = {}
    for chat_id in chat_ids:
        try:
            payload = {"chat_id": chat_id, "text": message, "disable_web_page_preview": True}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            response = requests.post(
                f"https://api.telegram.org/bot{TOKEN}/sendMessage",
                data=payload,
                timeout=25,
            )
            response.raise_for_status()
            if not response.json().get("ok"):
                raise RuntimeError("Telegram API rejected the message")
            results[chat_id] = "sent"
        except Exception as exc:
            results[chat_id] = "failed"
            errors[chat_id] = str(exc)
    return results, errors


def send(message, parse_mode=None):
    if not TOKEN or not CHATS:
        raise RuntimeError("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID secret")
    # V2.11: manual reply goes only to the requester; auto runs broadcast.
    targets = [REPLY_TO] if REPLY_TO else CHATS
    results, errors = _send_to_chats(message, targets, parse_mode)
    if errors and len(errors) == len(targets):
        raise RuntimeError("Telegram send failed for all chats: " + "; ".join(f"{c}: {e}" for c, e in errors.items()))


def _json_safe(obj):
    """Round-trip through JSON so journal payloads are always serialisable."""
    return json.loads(json.dumps(obj, ensure_ascii=False, default=str))


def send_journaled(record_type, dedup_key, message, *, payload=None, parse_mode=None):
    """Send once per *dedup_key*, journaling per-chat results immediately
    (V2.18 Phase 4 item 2).

    - Already sent to all target chats (per journal) -> returns
      ``(record, False)`` and sends nothing.
    - Otherwise sends only to the chats not yet sent, journals the
      result (fsync) BEFORE the caller saves state, and returns
      ``(record, True)`` when at least one chat received it.
    - Raises RuntimeError when NO chat received it (same contract as
      send()), after journaling the failure — callers that catch
      send() errors behave exactly as before.
    - Never raises for journal problems: a failed append only warns.
    """
    if not TOKEN or not CHATS:
        raise RuntimeError("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID secret")
    targets = [REPLY_TO] if REPLY_TO else CHATS
    pending = sent_journal.pending_chats(dedup_key, record_type, targets)
    if not pending:
        return sent_journal.latest_record(dedup_key), False
    results, errors = _send_to_chats(message, pending, parse_mode)
    record = sent_journal.build_record(record_type, dedup_key, results,
                                        errors, payload)
    sent_journal.append_record(record)
    if not any(v == "sent" for v in results.values()):
        raise RuntimeError("Telegram send failed for all chats: " + "; ".join(f"{c}: {e}" for c, e in errors.items()))
    return record, True


# ---------------------------------------------------------------------------
# Telegram restore alert (V2.18 Phase 4 item 4)
# ---------------------------------------------------------------------------

# In-memory record of restore alerts for this run. The record shape is
# deliberately the same as the future Sent Journal (item 2) record, so
# item 2 can persist these records verbatim when it lands. No file is
# written here — item 2 is NOT started by this code.
RESTORE_ALERT_RECORDS = []
_restore_alerts_sent = set()


def _restore_alert_record(*, file, source, before, after, result, error=None):
    return {
        "type": "restore_alert",
        "dedup_key": f"{file}:{source}",
        "time": datetime.now(UTC).isoformat(),
        "file": file,
        "source": source,  # "bak" | "git" | "failed"
        "open_before": before,
        "open_after": after,
        "result": result,  # "sent" | "failed" | "skipped-dedup"
        "error": error,
    }


def _count_str(value):
    return f"{value}টি" if isinstance(value, int) else str(value)


def _open_trade_lines(state):
    """Short lines for the open trades in a loaded state."""
    lines = []
    for trade in (state.get("dat", {}) or {}).get("open", []) or []:
        if isinstance(trade, dict):
            lines.append(f"{trade.get('pair')} {trade.get('side')} {trade.get('entry')}")
    for trade in state.get("open", []) or []:
        if isinstance(trade, dict):
            lines.append(f"Gold {trade.get('side')} {trade.get('entry')}")
    return lines


def build_restore_alert_message(*, file, source, before, after, state=None):
    """Bengali restore-alert text.

    *before*/*after* are dicts of counts (int, or a string such as
    "অজানা" when the damaged file could not be read at all). *before*
    counts come from the recovered raw data, *after* from the validated
    loaded state — so a trade dropped by validation shows up here.
    """
    when = datetime.now(BD).strftime("%d %b %Y, %I:%M %p")
    if source == "bak":
        how = f"{file}.bak থেকে ফেরানো হয়েছে"
    elif source == "git":
        how = "git HEAD-এর সর্বশেষ ভালো state থেকে ফেরানো হয়েছে"
    else:  # "failed"
        how = "কোনো ব্যাকআপ থেকে ফেরানো যায়নি — run থামছে"
    lines = ["⚠️ স্টেট রিস্টোর অ্যালার্ট",
             f"ফাইল: {file}",
             "সমস্যা: ফাইলটি পড়া যায়নি (ভাঙা / অসম্পূর্ণ JSON)",
             f"Recovery: {how}"]
    for key in before:
        lines.append(f"{key}: আগে {_count_str(before.get(key))} → পরে {_count_str(after.get(key))}")
    dropped = [k for k in before
               if isinstance(before.get(k), int) and isinstance(after.get(k), int)
               and after[k] < before[k]]
    if dropped:
        lines.append("⚠️ সতর্কতা: যাচাইয়ে কিছু আইটেম বাদ পড়েছে — উপরের সংখ্যা যাচাই করো।")
    if state is not None:
        trades = _open_trade_lines(state)
        lines.append("পরে খোলা ট্রেড: " + (", ".join(trades) if trades else "নেই"))
        dat = state.get("dat", {}) or {}
        lines.append(f"DAT history: {len(dat.get('history', []) or [])}টি")
        stat_bits = [f"{p}: {v.get('wins', 0)} জয় / {v.get('losses', 0)} হার / {v.get('net_R', 0)}R"
                     for p, v in (dat.get("stats", {}) or {}).items()
                     if isinstance(v, dict)]
        if stat_bits:
            lines.append("Stats: " + "; ".join(stat_bits))
    if source == "failed":
        lines.append("নিজে যাচাই করো — state ফাইল / .bak / git history দেখো। "
                     "state ঠিক না হওয়া পর্যন্ত বট কোনো সিগন্যাল পাঠাবে না।")
    lines.append(f"সময়: {when} (বাংলাদেশ)")
    return "\n".join(lines)


def send_restore_alert(*, file, source, before, after, state=None):
    """Send one restore alert, deduped per run; never raises.

    Returns the journal-shaped record dict, or None when this exact
    alert was already sent this run. A Telegram failure is recorded
    (result "failed") and swallowed — the bot run must never stop
    because the alert could not be sent.
    """
    key = f"{file}:{source}"
    record = _restore_alert_record(file=file, source=source, before=before,
                                   after=after, result="sent")
    if key in _restore_alerts_sent:
        record["result"] = "skipped-dedup"
        RESTORE_ALERT_RECORDS.append(record)
        print(f"NOTE: restore alert already sent this run, skipping: {key}")
        return None
    _restore_alerts_sent.add(key)
    message = build_restore_alert_message(file=file, source=source,
                                          before=before, after=after,
                                          state=state)
    try:
        send(message)
    except Exception as exc:
        record["result"] = "failed"
        record["error"] = str(exc)
        print(f"WARNING: restore alert could not be sent ({file}, {source}): {exc}")
    RESTORE_ALERT_RECORDS.append(record)
    print("[restore-alert-record] " + json.dumps(record, ensure_ascii=False))
    return record


def _valid_open_trade(trade):
    """An open DAT trade needs these fields with these types to be
    monitored safely; anything else is corrupt data, not a trade."""
    if not isinstance(trade, dict):
        return False
    if not isinstance(trade.get("pair"), str) or not trade.get("pair"):
        return False
    if trade.get("side") not in ("BUY", "SELL"):
        return False
    for key in ("entry", "sl", "tp1", "tp2", "lot"):
        if not state_io.is_number(trade.get(key)):
            return False
    if not isinstance(trade.get("entry_bar"), str) or not trade.get("entry_bar"):
        return False
    return True


def load_state():
    """Tolerant loader (V2.18 Phase 4 item 3).

    Recovery order: file -> .bak -> git HEAD -> raise (never an empty
    state that a later save could persist). Every key is type-checked;
    a wrong-typed key resets to its default and is named in one
    WARNING line. Unknown top-level keys are preserved verbatim
    (forward-compat). DAT subkeys are validated only when present,
    so a good state round-trips byte-identical.
    """
    try:
        raw, source = state_io.load_json_recovered(STATE)
    except RuntimeError as exc:
        # Total recovery failure: warn loudly, try to alert, then STOP.
        # (Phase 4 item 4: the alert is best-effort — its failure must
        # not mask the original error, so send_restore_alert never raises.)
        print(f"WARNING: load_state failed, refusing empty state: {exc}")
        send_restore_alert(file=STATE.name, source="failed",
                           before={"DAT খোলা ট্রেড": "অজানা"},
                           after={"DAT খোলা ট্রেড": "ফেরানো যায়নি"})
        raise
    if source == "bak":
        print("WARNING: state.json was unreadable; recovered from state.json.bak.")
    elif source == "git":
        print("WARNING: state.json and state.json.bak were unreadable; recovered from git HEAD.")
    elif source == "missing":
        print("NOTE: state.json not found; starting with an empty state.")
    bad = []

    def _check(key, typ):
        if key in raw and not isinstance(raw[key], typ):
            bad.append(key)

    _check("date", str)
    _check("last_ts", str)
    _check("last_candle", str)
    _check("seen_candles", list)
    _check("open", list)
    _check("history", list)
    _check("summary", str)
    _check("price_alerts", dict)
    # count: conversion can no longer crash the run (int() used to sit
    # outside any try — count "abc"/None killed the whole run).
    if "count" in raw:
        try:
            int(raw["count"])
        except (TypeError, ValueError):
            bad.append("count")
    # price_alerts (item 7): keep the armed-bool normalisation.
    _alerts = raw.get("price_alerts", {})
    if not isinstance(_alerts, dict):
        _alerts = {}
    else:
        _alerts = {
            label: {"armed": entry.get("armed", True)
                    if isinstance(entry.get("armed", True), bool) else True}
            if isinstance(entry, dict) else {"armed": True}
            for label, entry in _alerts.items()
        }
    # dat: validate in original key order, so a good state is
    # byte-identical after load -> save.
    dat = state_io.pick_dict(raw, "dat")
    if "dat" in raw and not isinstance(raw["dat"], dict):
        bad.append("dat")
    _dat_types = {"seen": list, "open": list, "day_counts": dict,
                  "stats": dict, "history": list,
                  "validation_blocks": list, "last_check": str}
    dat_out = {}
    for key, value in dat.items():
        if key not in _dat_types:
            dat_out[key] = value  # unknown dat keys preserved verbatim
            continue
        if not isinstance(value, _dat_types[key]):
            bad.append(f"dat.{key}")
            dat_out[key] = [] if _dat_types[key] is list else (
                {} if _dat_types[key] is dict else "")
            continue
        if key == "open":
            valid_open = []
            for trade in value:
                if _valid_open_trade(trade):
                    valid_open.append(trade)
                else:
                    bad.append("dat.open[]")
            dat_out[key] = valid_open
        elif key == "history":
            kept = [t for t in value if isinstance(t, dict)]
            if len(kept) != len(value):
                bad.append("dat.history[]")
            dat_out[key] = kept
        elif key == "stats":
            kept = {k: v for k, v in value.items() if isinstance(v, dict)}
            if len(kept) != len(value):
                bad.append("dat.stats[]")
            dat_out[key] = kept
        elif key == "seen":
            kept = [s for s in value if isinstance(s, str)]
            if len(kept) != len(value):
                bad.append("dat.seen[]")
            dat_out[key] = kept
        else:
            dat_out[key] = value
    # Gold lists: dict-only / str-only items.
    open_trades = [t for t in state_io.pick_list(raw, "open") if isinstance(t, dict)]
    if len(open_trades) != len(state_io.pick_list(raw, "open")):
        bad.append("open[]")
    history = [t for t in state_io.pick_list(raw, "history") if isinstance(t, dict)]
    if len(history) != len(state_io.pick_list(raw, "history")):
        bad.append("history[]")
    seen_candles = [s for s in state_io.pick_list(raw, "seen_candles") if isinstance(s, str)]
    if len(seen_candles) != len(state_io.pick_list(raw, "seen_candles")):
        bad.append("seen_candles[]")
    state = {
        "date": state_io.pick_str(raw, "date"),
        "count": state_io.pick_int(raw, "count", 0),
        "last_ts": state_io.pick_str(raw, "last_ts"),
        "last_candle": state_io.pick_str(raw, "last_candle"),
        "seen_candles": seen_candles,
        "open": open_trades,
        "history": history,
        "dat": dat_out,
        "summary": state_io.pick_str(raw, "summary"),
        "pending_report": raw.get("pending_report", None),
        "price_alerts": _alerts,
    }
    # Unknown top-level keys preserved verbatim (item 3).
    for key, value in raw.items():
        if key not in state:
            state[key] = value
    if bad:
        print(f"WARNING: load_state reset invalid keys to defaults: {', '.join(sorted(set(bad)))}")
    if source in ("bak", "git"):
        # Recovery happened: alert once per run (item 4). "Before" counts
        # come from the recovered raw data, "after" from the validated
        # state, so a trade dropped by validation shows up in the alert.
        def _counts(data):
            dat = data.get("dat", {}) if isinstance(data.get("dat"), dict) else {}
            return {
                "DAT খোলা ট্রেড": len(dat.get("open", []))
                if isinstance(dat.get("open"), list) else 0,
                "Gold খোলা ট্রেড": len(data.get("open", []))
                if isinstance(data.get("open"), list) else 0,
            }
        send_restore_alert(file=STATE.name, source=source,
                           before=_counts(raw), after=_counts(state),
                           state=state)
    return state


def save_state(state):
    # V2.18 Phase 4 item 1: atomic write + .bak + post-write validation.
    state_io.atomic_write_json(STATE, state)


def market_data(interval, period):
    frame = yf.download(
        SYMBOL, period=period, interval=interval, progress=False,
        auto_adjust=False, threads=False, timeout=30)
    if frame is None or frame.empty:
        raise RuntimeError(f"No market data returned for {interval}")
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame = frame.dropna().copy()
    close = frame["Close"]
    frame["ema20"] = close.ewm(span=20, adjust=False).mean()
    frame["ema50"] = close.ewm(span=50, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    frame["rsi"] = 100 - 100 / (1 + gain / loss.replace(0, float("nan")))
    previous_close = close.shift()
    true_range = pd.concat(
        [
            frame["High"] - frame["Low"],
            (frame["High"] - previous_close).abs(),
            (frame["Low"] - previous_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    frame["atr"] = true_range.ewm(alpha=1 / 14, adjust=False).mean()
    # V2.7: MACD 12,26,9
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    frame["macd"] = ema12 - ema26
    frame["macd_sig"] = frame["macd"].ewm(span=9, adjust=False).mean()
    # V2.7: Bollinger 20,2
    sma20 = close.rolling(20).mean()
    sd20 = close.rolling(20).std(ddof=0)
    frame["bb_mid"] = sma20
    frame["bb_up"] = sma20 + 2 * sd20
    frame["bb_lo"] = sma20 - 2 * sd20
    # V2.7: Stochastic 14,3,3
    lo14 = frame["Low"].rolling(14).min()
    hi14 = frame["High"].rolling(14).max()
    stoch_k = 100 * (close - lo14) / (hi14 - lo14).replace(0, float("nan"))
    frame["stoch_k"] = stoch_k.rolling(3).mean()
    frame["stoch_d"] = frame["stoch_k"].rolling(3).mean()
    # V2.7: ADX(14) Wilder
    up_move = frame["High"].diff()
    down_move = -frame["Low"].diff()
    plus_dm = up_move.where((up_move > down_move) & (up_move > 0), 0.0)
    minus_dm = down_move.where((down_move > up_move) & (down_move > 0), 0.0)
    atr14 = true_range.ewm(alpha=1 / 14, adjust=False).mean()
    plus_di = 100 * plus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr14
    minus_di = 100 * minus_dm.ewm(alpha=1 / 14, adjust=False).mean() / atr14
    dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, float("nan"))
    frame["adx"] = dx.ewm(alpha=1 / 14, adjust=False).mean()
    frame["plus_di"] = plus_di
    frame["minus_di"] = minus_di
    # V2.8: Ichimoku (9/26/52). Senkou values here are computed from past data
    # at the same bar (not shifted 26 forward) so the signal is lookahead-free.
    high9 = frame["High"].rolling(9).max()
    low9 = frame["Low"].rolling(9).min()
    frame["tenkan"] = (high9 + low9) / 2
    high26 = frame["High"].rolling(26).max()
    low26 = frame["Low"].rolling(26).min()
    frame["kijun"] = (high26 + low26) / 2
    high52 = frame["High"].rolling(52).max()
    low52 = frame["Low"].rolling(52).min()
    frame["senkou_b"] = (high52 + low52) / 2
    frame["senkou_a"] = (frame["tenkan"] + frame["kijun"]) / 2
    # V2.8: intraday VWAP, reset each UTC day. Typical price weighted by volume;
    # if volume is missing/zero, fall back to equal weighting (count).
    typical = (frame["High"] + frame["Low"] + frame["Close"]) / 3
    vol = frame["Volume"].fillna(0) if "Volume" in frame else pd.Series(0.0, index=frame.index)
    vol = vol.where(vol > 0, 1.0)
    day = frame.index.date
    frame["vwap"] = (
        (typical * vol).groupby(day).cumsum() / vol.groupby(day).cumsum()
    )
    return frame


def high_impact_news_blackout(now):
    """Try primary/backup feeds, then recent cached calendar; outage won't block whole day."""
    events, source, errors = None, "live", []
    for url in CAL_URLS:
        try:
            response = requests.get(url, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            events = response.json()
            if not isinstance(events, list):
                raise ValueError("Calendar response is not a list")
            # V2.18 Phase 4 item 1: atomic write (was direct write_text).
            state_io.atomic_write_json(CALENDAR_CACHE, {"fetched_at": now.isoformat(), "fetched_week": dat_signals._iso_week(now), "events": events}, indent=None)
            break
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    if events is None:
        source = "cache"
        try:
            cached = json.loads(CALENDAR_CACHE.read_text(encoding="utf-8"))
            # V2.18 Phase 3: same cache-validity rule as DAT (shared
            # helper) — right ISO week AND at most 7 days old. Gold's
            # window (-15/+30 min) and fail-closed behaviour are unchanged.
            if dat_signals._cache_is_valid(cached, now):
                fetched = datetime.fromisoformat(cached["fetched_at"])
                if fetched.tzinfo is None:
                    fetched = fetched.replace(tzinfo=UTC)
                age = (now - fetched.astimezone(UTC)).total_seconds()
                events = cached["events"]
                print(f"Using cached calendar ({age / 3600:.1f}h old)")
        except Exception as exc:
            errors.append(f"cache: {exc}")
    if events is None:
        print("Calendar unavailable; fail-closed: signal blocked.")
        print("Calendar errors:", " | ".join(errors))
        return True, "unavailable"
    for event in events:
        if event.get("country") != "USD" or event.get("impact") != "High":
            continue
        try:
            event_time = datetime.fromisoformat(event["date"].replace("Z", "+00:00"))
            if event_time.tzinfo is None:
                event_time = event_time.replace(tzinfo=UTC)
            minutes = (event_time - now).total_seconds() / 60
            if -15 <= minutes <= 30:
                print("High-impact news blackout:", event.get("title", "USD event"))
                return True, source
        except (KeyError, TypeError, ValueError):
            continue
    return False, source


def build_signal(m15, h1, offset=0):
    """Check one COMPLETED M15 candle. offset=0 is the newest closed candle,
    offset=1 the one before it, and so on (V2.18 lookback).
    Returns (candidate_or_None, reason_text)."""
    if len(m15) < 60 + offset or len(h1) < 60:
        return None, "not enough data"

    # Yahoo's newest candle can still be forming; use the previous closed candle.
    current = m15.iloc[-2 - offset]
    previous = m15.iloc[-3 - offset]
    if offset == 0:
        higher = h1.iloc[-2]
    else:
        # last H1 candle that was already closed when this M15 candle closed
        cutoff = current.name + pd.Timedelta(minutes=15) - pd.Timedelta(hours=1)
        eligible = h1.loc[h1.index <= cutoff]
        if eligible.empty:
            return None, "no H1 data for that time"
        higher = eligible.iloc[-1]
    price = float(current["Close"])
    atr = float(current["atr"])
    rsi = float(current["rsi"])
    if not pd.notna(atr) or atr <= 0 or not pd.notna(rsi):
        return None, "indicator not ready"

    recent = m15.iloc[-22 - offset:-2 - offset]
    resistance = recent.loc[recent["High"] > price, "High"]
    support = recent.loc[recent["Low"] < price, "Low"]
    buy_room = float(resistance.min() - price) if not resistance.empty else float("inf")
    sell_room = float(price - support.max()) if not support.empty else float("inf")

    buy_trend = (
        higher["ema20"] > higher["ema50"]
        and higher["Close"] > higher["ema20"]
        and current["ema20"] > current["ema50"]
        and price > current["ema20"]
    )
    sell_trend = (
        higher["ema20"] < higher["ema50"]
        and higher["Close"] < higher["ema20"]
        and current["ema20"] < current["ema50"]
        and price < current["ema20"]
    )

    pullback_buy = float(previous["Low"]) <= float(previous["ema20"]) + 0.35 * atr  # V2.4 loosened from 0.25
    pullback_sell = float(previous["High"]) >= float(previous["ema20"]) - 0.35 * atr  # V2.4 loosened from 0.25
    bullish_confirmation = (
        price > float(current["Open"])
        and price > float(previous["High"])
    )
    bearish_confirmation = (
        price < float(current["Open"])
        and price < float(previous["Low"])
    )

    side = None
    if buy_trend and pullback_buy and bullish_confirmation and 48 <= rsi <= 70 and buy_room >= 2 * atr:  # V2.4: was 50-68
        side = "BUY"
    elif sell_trend and pullback_sell and bearish_confirmation and 30 <= rsi <= 52 and sell_room >= 2 * atr:  # V2.4: was 32-50
        side = "SELL"
    if side is None:
        if buy_trend:
            return None, "uptrend but pullback/confirmation/RSI/room not met"
        if sell_trend:
            return None, "downtrend but pullback/confirmation/RSI/room not met"
        return None, "no aligned M15+H1 trend"

    # Setup-quality score (not a probability of winning).
    pullback_distance = abs(float(previous["Low"] if side == "BUY" else previous["High"]) - float(previous["ema20"]))
    pullback_points = 20 if pullback_distance <= 0.10 * atr else 15
    momentum_points = 15 if (52 <= rsi <= 66 if side == "BUY" else 34 <= rsi <= 48) else 10  # V2.4 widened to match new RSI range
    candle_body = abs(float(current["Close"]) - float(current["Open"]))
    candle_points = 20 if candle_body >= 0.50 * atr else 14
    available_room = buy_room if side == "BUY" else sell_room
    room_points = 20 if available_room >= 3.0 * atr else 15
    score = 25 + pullback_points + momentum_points + candle_points + room_points
    if score < MIN_SCORE:
        return None, f"{side} setup score {score} below {MIN_SCORE}"

    if side == "BUY":
        stop = min(float(current["Low"]), float(previous["Low"])) - SL_ATR_BUFFER * atr
        risk = price - stop
        target = price + REWARD_RISK * risk
    else:
        stop = max(float(current["High"]), float(previous["High"])) + SL_ATR_BUFFER * atr
        risk = stop - price
        target = price - REWARD_RISK * risk

    if risk < 0.6 * atr or risk > 2.5 * atr:
        return None, f"{side} stop distance {risk:.2f} outside 0.6-2.5 ATR"

    candle_time = current.name.isoformat() if hasattr(current.name, "isoformat") else str(current.name)
    adx = float(current["adx"]) if "adx" in current and pd.notna(current["adx"]) else float("nan")
    return {
        "side": side,
        "entry": price,
        "sl": stop,
        "tp": target,
        "rsi": rsi,
        "score": score,
        "risk": risk,
        "atr": atr,
        "candle": candle_time,
        "time": datetime.now(UTC).isoformat(),
        "strategy": "EMA Pullback",
        "category": "strong",
        "adx": adx,
        "high_confidence": bool(pd.notna(adx) and adx > 25),  # V2.7: ADX>25 subset made +10.0R in backtest
    }, "ok"



def _rows(m15, h1, offset=0):
    """Return (current, previous, higher, reason) for one closed M15 candle."""
    if len(m15) < 60 + offset or len(h1) < 60:
        return None, None, None, "not enough data"
    current = m15.iloc[-2 - offset]
    previous = m15.iloc[-3 - offset]
    if offset == 0:
        higher = h1.iloc[-2]
    else:
        cutoff = current.name + pd.Timedelta(minutes=15) - pd.Timedelta(hours=1)
        eligible = h1.loc[h1.index <= cutoff]
        if eligible.empty:
            return None, None, None, "no H1 data for that time"
        higher = eligible.iloc[-1]
    return current, previous, higher, ""


def _trend_ok(current, higher, side):
    if side == "BUY":
        return (higher["ema20"] > higher["ema50"] and higher["Close"] > higher["ema20"]
                and current["ema20"] > current["ema50"] and float(current["Close"]) > current["ema20"])
    return (higher["ema20"] < higher["ema50"] and higher["Close"] < higher["ema20"]
            and current["ema20"] < current["ema50"] and float(current["Close"]) < current["ema20"])


def make_candidate(side, price, atr, current, previous, strategy_name, category, score=80):
    """Build SL/TP exactly like build_signal (SL = candle low/high ∓ 0.20 ATR, TP = 2R).
    Returns (candidate_or_None, reason)."""
    rsi = float(current["rsi"]) if pd.notna(current["rsi"]) else float("nan")
    if side == "BUY":
        stop = min(float(current["Low"]), float(previous["Low"])) - SL_ATR_BUFFER * atr
        risk = price - stop
        target = price + REWARD_RISK * risk
    else:
        stop = max(float(current["High"]), float(previous["High"])) + SL_ATR_BUFFER * atr
        risk = stop - price
        target = price - REWARD_RISK * risk
    if risk < 0.6 * atr or risk > 2.5 * atr:
        return None, f"{side} stop distance {risk:.2f} outside 0.6-2.5 ATR"
    candle_time = current.name.isoformat() if hasattr(current.name, "isoformat") else str(current.name)
    return {
        "side": side, "entry": price, "sl": stop, "tp": target, "rsi": rsi,
        "score": score, "risk": risk, "atr": atr, "candle": candle_time,
        "time": datetime.now(UTC).isoformat(),
        "strategy": strategy_name, "category": category,
    }, "ok"


def _window(m15, offset):
    """20 M15 bars before the current candle (same window as the backtest)."""
    return m15.iloc[-22 - offset:-2 - offset]


def macd_signal(m15, h1, offset=0):
    """WEAK (backtest -8.0R): MACD crossover + EMA trend alignment + confirmation candle."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    if pd.isna(current["macd"]) or pd.isna(current["macd_sig"]):
        return None, "MACD not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    side = None
    if (previous["macd"] <= previous["macd_sig"] and current["macd"] > current["macd_sig"]
            and price > float(current["Open"]) and _trend_ok(current, higher, "BUY")):
        side = "BUY"
    elif (previous["macd"] >= previous["macd_sig"] and current["macd"] < current["macd_sig"]
            and price < float(current["Open"]) and _trend_ok(current, higher, "SELL")):
        side = "SELL"
    if side is None:
        return None, "no MACD crossover with trend"
    return make_candidate(side, price, atr, current, previous, "MACD", "weak")


def stochastic_signal(m15, h1, offset=0):
    """MEDIUM (backtest +1.0R): Stochastic crossover in oversold/overbought + EMA trend."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    if pd.isna(current["stoch_k"]) or pd.isna(current["stoch_d"]):
        return None, "Stochastic not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    side = None
    if (previous["stoch_k"] <= previous["stoch_d"] and current["stoch_k"] > current["stoch_d"]
            and current["stoch_k"] < 30 and current["ema20"] > current["ema50"]
            and price > float(current["Open"])):
        side = "BUY"
    elif (previous["stoch_k"] >= previous["stoch_d"] and current["stoch_k"] < current["stoch_d"]
            and current["stoch_k"] > 70 and current["ema20"] < current["ema50"]
            and price < float(current["Open"])):
        side = "SELL"
    if side is None:
        return None, "no Stochastic crossover in zone"
    return make_candidate(side, price, atr, current, previous, "Stochastic", "medium")


def fib_signal(m15, h1, offset=0):
    """MEDIUM (backtest +1.0R): Fibonacci 38.2/50/61.8% retracement bounce + EMA trend."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    win = _window(m15, offset)
    hi, lo = float(win["High"].max()), float(win["Low"].min())
    rng = hi - lo
    if rng <= 0:
        return None, "no Fib swing range"
    hi_t, lo_t = win["High"].idxmax(), win["Low"].idxmin()
    side = None
    if lo_t < hi_t:  # up-swing: buy at retracement from the high
        for f in (0.382, 0.50, 0.618):
            lvl = hi - f * rng
            if (abs(float(previous["Low"]) - lvl) <= 0.25 * atr
                    and price > float(current["Open"]) and price > float(previous["High"])
                    and _trend_ok(current, higher, "BUY")):
                side = "BUY"
                break
    if side is None and hi_t < lo_t:  # down-swing: sell at retracement from the low
        for f in (0.382, 0.50, 0.618):
            lvl = lo + f * rng
            if (abs(float(previous["High"]) - lvl) <= 0.25 * atr
                    and price < float(current["Open"]) and price < float(previous["Low"])
                    and _trend_ok(current, higher, "SELL")):
                side = "SELL"
                break
    if side is None:
        return None, "no Fibonacci bounce with trend"
    return make_candidate(side, price, atr, current, previous, "Fibonacci", "medium")


def bollinger_signal(m15, h1, offset=0):
    """WEAK (backtest -17.1R): Bollinger bounce — close back inside after touching a band."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    if pd.isna(current["bb_lo"]):
        return None, "Bollinger not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    side = None
    if (previous["Close"] < previous["bb_lo"] and price > current["bb_lo"]
            and price > float(current["Open"])):
        side = "BUY"
    elif (previous["Close"] > previous["bb_up"] and price < current["bb_up"]
            and price < float(current["Open"])):
        side = "SELL"
    if side is None:
        return None, "no Bollinger bounce"
    return make_candidate(side, price, atr, current, previous, "Bollinger", "weak")


def breakout_signal(m15, h1, offset=0):
    """WEAK (backtest -9.7R): breakout of previous 20-candle high/low + confirmation."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    prev20 = _window(m15, offset)
    hi20, lo20 = float(prev20["High"].max()), float(prev20["Low"].min())
    side = None
    if price > hi20 + 0.10 * atr and price > float(current["Open"]):
        side = "BUY"
    elif price < lo20 - 0.10 * atr and price < float(current["Open"]):
        side = "SELL"
    if side is None:
        return None, "no 20-candle breakout"
    return make_candidate(side, price, atr, current, previous, "Breakout", "weak")


def engulfing_signal(m15, h1, offset=0):
    """WEAK (backtest -11.0R): engulfing candle at/near EMA20 with EMA trend."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    bull = (current["Open"] < previous["Close"] and price > previous["Open"]
            and price > float(current["Open"]) and previous["Close"] < previous["Open"])
    bear = (current["Open"] > previous["Close"] and price < previous["Open"]
            and price < float(current["Open"]) and previous["Close"] > previous["Open"])
    side = None
    if bull and (abs(float(current["Low"]) - current["ema20"]) <= 0.5 * atr
                 or abs(price - current["ema20"]) <= 0.5 * atr) and current["ema20"] > current["ema50"]:
        side = "BUY"
    elif bear and (abs(float(current["High"]) - current["ema20"]) <= 0.5 * atr
                   or abs(price - current["ema20"]) <= 0.5 * atr) and current["ema20"] < current["ema50"]:
        side = "SELL"
    if side is None:
        return None, "no engulfing at EMA20"
    return make_candidate(side, price, atr, current, previous, "Engulfing", "weak")


def rsi_divergence_signal(m15, h1, offset=0):
    """WEAK (backtest -22.2R, worst): RSI divergence — price new extreme, RSI weaker + reversal."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    if pd.isna(current["rsi"]):
        return None, "RSI not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    win = _window(m15, offset)
    side = None
    hi_idx = win["High"].idxmax()
    hi_pos = win.index.get_loc(hi_idx)
    if (float(current["High"]) > float(win["High"].max()) and float(current["rsi"]) < float(win["rsi"].iloc[hi_pos])
            and price < float(current["Open"]) and price < float(previous["Close"])):
        side = "SELL"
    lo_idx = win["Low"].idxmin()
    lo_pos = win.index.get_loc(lo_idx)
    if side is None and (float(current["Low"]) < float(win["Low"].min()) and float(current["rsi"]) > float(win["rsi"].iloc[lo_pos])
            and price > float(current["Open"]) and price > float(previous["Close"])):
        side = "BUY"
    if side is None:
        return None, "no RSI divergence"
    return make_candidate(side, price, atr, current, previous, "RSI Divergence", "weak")


def ichimoku_signal(m15, h1, offset=0):
    """V2.8 WEAK: Ichimoku Tenkan/Kijun cross — a true event (not a persistent
    state, so it does not re-fire on every candle while price sits above the
    cloud). BUY: Tenkan crosses above Kijun, price above cloud, Chikou
    (today's close vs price 26 bars ago) confirming, H1 trend aligned. SELL
    is the mirror image."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    for col in ("tenkan", "kijun", "senkou_a", "senkou_b"):
        if col not in current or pd.isna(current[col]) or pd.isna(previous[col]):
            return None, "Ichimoku not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    cloud_top = max(float(current["senkou_a"]), float(current["senkou_b"]))
    cloud_bot = min(float(current["senkou_a"]), float(current["senkou_b"]))
    # Chikou span: today's close vs the price 26 bars ago.
    idx = m15.index.get_loc(current.name)
    if idx < 27:
        return None, "Ichimoku not ready"
    price_26_ago = float(m15["Close"].iloc[idx - 26])
    cross_up = (float(previous["tenkan"]) <= float(previous["kijun"])
                and float(current["tenkan"]) > float(current["kijun"]))
    cross_down = (float(previous["tenkan"]) >= float(previous["kijun"])
                  and float(current["tenkan"]) < float(current["kijun"]))
    side = None
    if (cross_up and price > cloud_top and price > price_26_ago
            and price > float(current["Open"])
            and _trend_ok(current, higher, "BUY")):
        side = "BUY"
    elif (cross_down and price < cloud_bot and price < price_26_ago
            and price < float(current["Open"])
            and _trend_ok(current, higher, "SELL")):
        side = "SELL"
    if side is None:
        return None, "no Ichimoku TK cross with cloud"
    return make_candidate(side, price, atr, current, previous, "Ichimoku", "weak")


def vwap_signal(m15, h1, offset=0):
    """V2.8 WEAK: VWAP cross — close crosses the intraday VWAP with EMA trend
    alignment. VWAP is a mean level, so this is a mean-reversion-flavoured
    signal and is kept Weak until its backtest proves otherwise."""
    current, previous, higher, reason = _rows(m15, h1, offset)
    if current is None:
        return None, reason
    if "vwap" not in current or pd.isna(current["vwap"]) or pd.isna(previous["vwap"]):
        return None, "VWAP not ready"
    price = float(current["Close"])
    atr = float(current["atr"])
    if not pd.notna(atr) or atr <= 0:
        return None, "indicator not ready"
    side = None
    if (float(previous["Close"]) <= float(previous["vwap"]) and price > float(current["vwap"])
            and price > float(current["Open"]) and _trend_ok(current, higher, "BUY")):
        side = "BUY"
    elif (float(previous["Close"]) >= float(previous["vwap"]) and price < float(current["vwap"])
            and price < float(current["Open"]) and _trend_ok(current, higher, "SELL")):
        side = "SELL"
    if side is None:
        return None, "no VWAP cross"
    return make_candidate(side, price, atr, current, previous, "VWAP", "weak")


def dxy_status():
    """V2.8: Dollar Index (DXY) 1h trend. Fail-open: returns None when Yahoo
    has no DXY data, so a missing DXY feed never blocks a signal.
    Returns dict(value, change_1h_pct, rising_strongly) or None."""
    # DX-Y.NYB (no caret) works on Yahoo; DX=F / ^DX-Y.NYB returned no data
    # in testing, UUP (dollar ETF) is a last-resort proxy.
    for symbol in ("DX-Y.NYB", "UUP", "DX=F", "^DX-Y.NYB"):
        try:
            frame = yf.download(symbol, period="5d", interval="1h", progress=False,
                                auto_adjust=False, threads=False, timeout=30)
            if frame is None or frame.empty:
                continue
            if isinstance(frame.columns, pd.MultiIndex):
                frame.columns = frame.columns.get_level_values(0)
            close = frame["Close"].dropna()
            if len(close) < 25:
                continue
            ema20 = close.ewm(span=20, adjust=False).mean()
            last = float(close.iloc[-1])
            prev = float(close.iloc[-2])
            change = (last / prev - 1) * 100 if prev else 0.0
            rising = bool(change > 0.05 and last > float(ema20.iloc[-1]))
            return {"symbol": symbol, "value": last, "change_1h_pct": change,
                    "rising_strongly": rising}
        except Exception as exc:
            print(f"DXY fetch failed ({symbol}): {exc}")
            continue
    return None


def support_resistance(h1):
    """V2.8: support = lowest low of last 50 H1 candles, resistance = highest
    high of last 50 H1 candles. Returns (support, resistance) or (None, None)."""
    if h1 is None or len(h1) < 50:
        return None, None
    tail = h1.iloc[-50:]
    return float(tail["Low"].min()), float(tail["High"].max())


def lot_size_text(risk_points):
    """V2.8: lot size for $10 / $20 / $50 risk. Gold 0.01 lot = 1 oz, so $1 move
    = $1 per 0.01 lot, i.e. $100 per 1.00 lot per $1 move. Demo only — broker
    contract sizes differ, so verify on your own broker before trading live.
    Phase 1 (a): each line now also shows the ACTUAL dollar risk after the
    2-decimal rounding and the 0.01 minimum clamp, because the rounded/clamped
    lot no longer risks exactly $10/$20/$50. When the clamp pushes the lot UP
    (raw lot < 0.01), the actual risk exceeds the shown risk, so a warning is
    appended. Calculation and parameters unchanged — display only."""
    if not risk_points or risk_points <= 0:
        return ""
    parts = []
    clamp_warnings = []
    for dollars in (10, 20, 50):
        raw_lots = dollars / (risk_points * 100.0)
        clamped_up = raw_lots < 0.01
        lots = max(0.01, min(2.00, round(raw_lots, 2)))
        actual = lots * risk_points * 100.0
        parts.append(f"${dollars} রিস্ক → {lots:.2f} lot (আসল রিস্ক ${actual:.2f})")
        if clamped_up and actual > dollars:
            clamp_warnings.append(
                f"⚠️ ${dollars} সারিতে আসল রিস্ক ${actual:.2f} — দেখানো ${dollars}-এর "
                "চেয়ে বেশি (সর্বনিম্ন 0.01 lot-এ clamp হয়েছে)।")
    text = " | ".join(parts)
    if clamp_warnings:
        text += "\n" + "\n".join(clamp_warnings)
    return text


def dxy_note_text(dxy, side):
    """Phase 1 (b): message-only label for the DXY filter. dxy_status() tries
    DX-Y.NYB first and falls back to the UUP dollar ETF; the old message
    always printed "DXY:", so a UUP value (~30) looked like a DXY index
    value (~105). Now the symbol actually used is shown. The warn-only
    filter behaviour is unchanged."""
    if dxy is None:
        return "DXY: তথ্য পাওয়া যায়নি (ফিল্টার প্রয়োগ হয়নি)।\n"
    symbol = dxy.get("symbol", "DX-Y.NYB")
    value = dxy["value"]
    change = dxy["change_1h_pct"]
    if symbol == "UUP":
        note = (f"ডলার ETF UUP (DXY-র বিকল্প, আসল DXY নয়): "
                f"{value:.2f} ({change:+.2f}% 1h)\n")
        warn_label = "UUP (ডলার ETF)"
    elif symbol == "DX-Y.NYB":
        note = f"DXY (DX-Y.NYB): {value:.2f} ({change:+.2f}% 1h)\n"
        warn_label = "DXY"
    else:
        note = f"DXY ({symbol}): {value:.2f} ({change:+.2f}% 1h)\n"
        warn_label = "DXY"
    if side == "BUY" and dxy.get("rising_strongly"):
        note += (f"⚠️ {warn_label} শক্তিশালী — BUY সাবধানে "
                 "(ডলার শক্ত হলে সোনায় চাপ পড়ে)।\n")
    return note


def setup_score_text(candidate):
    """Phase 1 (c): message-only. Only Strong (EMA Pullback) candidates carry
    a computed score (build_signal); Medium/Weak candidates were never scored
    — make_candidate() just defaults them to 80. Showing "80/100" for them
    implied an evaluation that never happened, so they now say so."""
    if candidate.get("category") == "strong":
        return f"Setup score: {candidate['score']}/100 | RSI: {candidate['rsi']:.1f}"
    return (f"স্কোর: মূল্যায়ন করা হয়নি (Strong ছাড়া) | "
            f"RSI: {candidate['rsi']:.1f}")


# V2.7 priority order: Strong -> Medium -> Weak. If several match one candle,
# the strongest category wins (checked first). V2.8: Ichimoku + VWAP are Weak,
# so they are checked last and never override a Strong/Medium signal.
# V2.12: Weak strategies disabled except VWAP (they lost -8 to -22R in the
# 69-day backtest and kept losing live). Disabled functions stay defined
# below so they can be re-enabled by adding them back here.
STRATEGY_FUNCTIONS = [
    build_signal,        # STRONG: EMA Pullback (V2.7 baseline)
    stochastic_signal,   # MEDIUM
    fib_signal,          # MEDIUM
    vwap_signal,         # WEAK — kept (backtest +14.0R)
]

def spot_quote(timeout=10):
    """V2.13: live spot XAU/USD from gold-api.com (free, no key).
    Returns (price, updated_at_utc, age_seconds) or None when unavailable
    or too stale. Only the price display/anchoring uses spot; strategy
    candles stay on GC=F."""
    try:
        resp = requests.get(SPOT_API_URL, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        price = float(data["price"])
        stamp = pd.Timestamp(data.get("updatedAt")) if data.get("updatedAt") else pd.Timestamp.now(tz="UTC")
        stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
        age = (pd.Timestamp.now(tz="UTC") - stamp).total_seconds()
        if price <= 0 or age < -60 or age > LIVE_QUOTE_MAX_AGE_SECONDS:
            return None
        return price, stamp, age
    except Exception as exc:
        print("Spot quote unavailable:", exc)
        return None


def validate_live_entry(candidate):
    """Fetch a fresh 1-minute quote and reject entries that have drifted."""
    quote = yf.download(SYMBOL, period="1d", interval="1m", progress=False, auto_adjust=False, threads=False, timeout=30)
    if quote is None or quote.empty:
        raise RuntimeError("No live quote; signal blocked")
    if isinstance(quote.columns, pd.MultiIndex):
        quote.columns = quote.columns.get_level_values(0)
    quote = quote.dropna(subset=["Close"])
    stamp = pd.Timestamp(quote.index[-1])
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    age = (pd.Timestamp.now(tz="UTC") - stamp).total_seconds()
    if age < -60 or age > LIVE_QUOTE_MAX_AGE_SECONDS:
        raise RuntimeError(f"Quote stale: {age:.0f}s")
    live = float(quote["Close"].iloc[-1])
    atr = float(candidate["atr"])
    drift = abs(live - float(candidate["entry"]))
    if drift > LIVE_MAX_DRIFT_ATR * atr:
        raise RuntimeError(f"Entry drift {drift:.2f} exceeds ATR limit")
    stop = float(candidate["sl"])
    risk = live - stop if candidate["side"] == "BUY" else stop - live
    if risk <= 0 or risk < 0.6 * atr or risk > 2.5 * atr:
        raise RuntimeError("Invalid stop distance at live price")
    candidate["entry"] = live
    candidate["risk"] = risk
    candidate["tp"] = live + REWARD_RISK*risk if candidate["side"] == "BUY" else live - REWARD_RISK*risk
    candidate["quote_time"] = stamp.isoformat()
    candidate["drift"] = drift
    # V2.13: anchor DISPLAYED prices to live SPOT (gold-api) so they match
    # MT5 XAU/USD. Futures entry/SL/TP stay on the candidate for outcome
    # evaluation against GC=F candles; the shift preserves risk distances.
    spot = spot_quote()
    candidate["price_source"] = "ফিউচার (স্পট পাওয়া যায়নি)"
    candidate["spot_shift"] = 0.0
    if spot is not None:
        spot_price, spot_stamp, _spot_age = spot
        shift = spot_price - live
        candidate["entry_spot"] = spot_price
        candidate["sl_spot"] = float(candidate["sl"]) + shift
        candidate["tp_spot"] = float(candidate["tp"]) + shift
        candidate["spot_shift"] = shift
        candidate["spot_time"] = spot_stamp.isoformat()
        candidate["price_source"] = "স্পট"
    else:
        candidate["entry_spot"] = float(candidate["entry"])
        candidate["sl_spot"] = float(candidate["sl"])
        candidate["tp_spot"] = float(candidate["tp"])
    return candidate


def update_outcomes(state, m15):
    """Evaluate each completed post-entry candle; same-bar SL/TP is ambiguous.
    Returns the list of trades that closed on this run (for the V2.14 auto
    outcome report)."""
    still_open = []
    closed = []
    for trade in state["open"]:
        try:
            entry_time = pd.Timestamp(trade["candle"])
            if m15.index.tz is not None and entry_time.tzinfo is None:
                entry_time = entry_time.tz_localize(m15.index.tz)
            elif m15.index.tz is None and entry_time.tzinfo is not None:
                entry_time = entry_time.tz_convert(None)
            later = m15.loc[m15.index > entry_time]
        except Exception as exc:
            print("Could not evaluate stored trade:", exc)
            still_open.append(trade)
            continue

        result = None
        close_time = None
        # Exclude the newest possibly-forming M15 candle.
        for candle_time, bar in later.iloc[:-1].iterrows():
            high, low = float(bar["High"]), float(bar["Low"])
            if trade["side"] == "BUY":
                stop_hit = low <= float(trade["sl"])
                target_hit = high >= float(trade["tp"])
            else:
                stop_hit = high >= float(trade["sl"])
                target_hit = low <= float(trade["tp"])

            if stop_hit and target_hit:
                result = "AMBIGUOUS"
            elif stop_hit:
                result = "LOSS"
            elif target_hit:
                result = "WIN"
            if result:
                close_time = candle_time.isoformat() if hasattr(candle_time, "isoformat") else str(candle_time)
                break

        completed_later = later.iloc[:-1]
        if not result and len(completed_later) >= TRADE_EXPIRY_BARS:
            result = "TIMEOUT"
            expiry_index = completed_later.index[TRADE_EXPIRY_BARS - 1]
            expiry_bar = completed_later.iloc[TRADE_EXPIRY_BARS - 1]
            close_time = expiry_index.isoformat() if hasattr(expiry_index, "isoformat") else str(expiry_index)
            trade["expiry_close"] = float(expiry_bar["Close"])
        if result:
            trade["result"] = result
            trade["closed"] = close_time
            state["history"].append(trade)
            closed.append(trade)
        else:
            still_open.append(trade)

    state["open"] = still_open
    state["history"] = state["history"][-300:]
    return closed


ALERT_LEVELS = (("সাপোর্ট", 3567.0), ("রেজিস্ট্যান্স", 3742.0))  # V2.14: decision-note levels (27 Nov 2026 data)
ALERT_NEAR_POINTS = 10.0   # alert when spot comes within $10 of a level
ALERT_REARM_POINTS = 25.0  # re-arm only after price moves $25 away


def outcome_report_text(trade):
    """V2.14: Bengali report for a closed signal trade (sent automatically)."""
    side = trade.get("side", "")
    strat = trade.get("strategy", "")
    result = trade.get("result", "")
    entry = float(trade.get("entry_spot", trade["entry"]))
    risk = abs(float(trade["entry"]) - float(trade["sl"]))
    shift = float(trade.get("spot_shift", 0.0))
    emoji = {"WIN": "✅", "LOSS": "❌", "TIMEOUT": "⏱️", "AMBIGUOUS": "❓"}.get(result, "")
    if result == "WIN":
        close_price = float(trade.get("tp_spot", trade["tp"]))
        r_txt = f"+{REWARD_RISK:.1f}R"
    elif result == "LOSS":
        close_price = float(trade.get("sl_spot", trade["sl"]))
        r_txt = "-1.0R"
    elif result == "TIMEOUT":
        close_price = float(trade.get("expiry_close", trade["entry"])) + shift
        r_val = (close_price - entry) / risk if side == "BUY" else (entry - close_price) / risk
        r_txt = f"{r_val:+.2f}R"
    else:  # AMBIGUOUS
        close_price = entry
        r_txt = "অনিশ্চিত"
    dur_txt = ""
    try:
        start = datetime.fromisoformat(trade["candle"])
        end = datetime.fromisoformat(trade["closed"])
        mins = int((end - start).total_seconds() / 60)
        dur_txt = f" | সময়: {mins // 60} ঘণ্টা {mins % 60} মিনিট" if mins >= 60 else f" | সময়: {mins} মিনিট"
    except Exception:
        pass
    result_bn = {"WIN": "জিতেছে (TP হিট)", "LOSS": "হেরেছে (SL হিট)", "TIMEOUT": "সময় শেষ", "AMBIGUOUS": "SL ও TP একই ক্যান্ডেলে"}.get(result, result)
    return (
        f"📊 সিগন্যাল ফলাফল {emoji}\n"
        f"{strat} {side} — {result_bn}\n"
        f"Entry: {entry:.2f} → Close: {close_price:.2f}\n"
        f"ফল: {r_txt}{dur_txt}"
    )


def check_price_alerts(state):
    """V2.14: alert once when spot gold comes near the decision-note levels
    (support 3567 / resistance 3742); re-arms after price moves away."""
    spot = spot_quote()
    if spot is None:
        return
    price = spot[0]
    alerts = state.setdefault("price_alerts", {})
    for label, level in ALERT_LEVELS:
        entry = alerts.setdefault(label, {"armed": True})
        dist = abs(price - level)
        if entry.get("armed", True) and dist <= ALERT_NEAR_POINTS:
            direction = "উপরে" if price >= level else "নিচে"
            # V2.18 Phase 4 item 2: journaled — a crash after the send
            # no longer re-fires the alert on the next run.
            send_journaled(
                "price_alert", f"price_alert:{label}",
                f"🔔 সোনা {label} {level:.0f}-এর কাছে!\n"
                f"এখন স্পট: {price:.2f} ({label} থেকে {dist:.2f} {direction})\n"
                "সিদ্ধান্তপত্রের স্তরগুলো দেখে নিও — ৪ ডিসেম্বর চাকরির প্রতিবেদন, ৯ ডিসেম্বর ফেডের সিদ্ধান্ত।",
                payload={"label": label, "level": level, "price": price},
            )
            entry["armed"] = False
        elif not entry.get("armed", True) and dist > ALERT_REARM_POINTS:
            entry["armed"] = True
            # V2.18 Phase 4 item 2: reset record — the next firing is a
            # new alert, not a duplicate of the one already journaled.
            sent_journal.append_record(sent_journal.build_record(
                "price_alert_rearm", f"price_alert:{label}", {},
                payload={"label": label, "level": level, "price": price},
                result="reset"))


def is_today_bd(iso_time, today):
    try:
        value = datetime.fromisoformat(iso_time)
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(BD).strftime("%Y-%m-%d") == today
    except (TypeError, ValueError):
        return False


# V2.15: pair-aware commands — MANUAL_PAIR comes from the workflow dispatch
# input manual_pair (set by the Cloudflare Worker). Empty = gold (XAUUSD),
# preserving the pre-V2.15 behavior exactly.
PAIR_ALIASES = {"GOLD": "XAUUSD", "SILVER": "XAGUSD", "USOIL": "WTI", "OIL": "WTI"}
PAIR_BN = {"XAUUSD": "সোনা", "XAGUSD": "সিলভার", "WTI": "তেল", "BTCUSD": "বিটকয়েন",
           "GBPUSD": "পাউন্ড", "USDJPY": "ইয়েন", "EURUSD": "ইউরো"}
DAT_BACKTEST = Path("dat_backtest.json")


def manual_pair():
    """Canonical pair from MANUAL_PAIR env (or None = gold default).
    Raises ValueError on an unknown pair name."""
    raw = os.getenv("MANUAL_PAIR", "").strip().upper()
    if not raw:
        return None
    canon = PAIR_ALIASES.get(raw, raw)
    if canon not in dat_signals.PAIRS:
        raise ValueError(f"অজানা পেয়ার: {raw}। সঠিক পেয়ার: {', '.join(dat_signals.PAIRS)}")
    return canon


def dat_signal_for_pair(pair):
    """Manual /signal with a pair: DAT check for that pair only (never the
    gold strategies, never blocked by the gold 45-min gap). Replies only to
    the requester via send() (REPLY_TO). Marks the setup seen + open so the
    scheduled run does not re-send it."""
    bn = PAIR_BN.get(pair, pair)
    state = load_state()
    try:
        rec = dat_signals.check_pair(pair)
    except Exception as exc:
        print(f"DAT manual check failed for {pair}: {exc}")
        send(f"⚠️ {bn} ({pair}): সিগন্যাল চেক করা যায়নি। কারণ: {str(exc)[:300]}")
        return
    sig = rec.get("signal")
    if not sig:
        send(f"🔎 {bn} ({pair}): এখন ভালো BUY/SELL সেটআপ নেই। নিরাপত্তার কারণে জোর করে কোনো সিগন্যাল দেওয়া হয়নি।")
        return
    if dat_signals.news_blocked(pair):
        send(f"📰 {bn} ({pair}): এই মুহূর্তে উচ্চ-প্রভাবের নিউজের সময়, তাই সিগন্যাল বন্ধ।")
        return
    dat = state.get("dat", {})
    if not isinstance(dat, dict):
        dat = {}
        state["dat"] = dat
    seen_key = f"{pair}|{sig['entry_bar']}|{sig['side']}"
    if seen_key in dat.get("seen", []):
        send(f"🔎 {bn} ({pair}): এই সেটআপের সিগন্যাল আগেই পাঠানো হয়েছে।")
        return
    if any(t.get("pair") == pair for t in dat.get("open", [])):
        send(f"🔎 {bn} ({pair}): এই পেয়ারে ইতিমধ্যে একটি চলমান DAT সিগন্যাল আছে।")
        return
    # V2.18 Phase 2: live-entry validation (same as the scheduled run).
    # A blocked signal is NOT marked seen, so it can be reconsidered.
    if dat_signals.DAT_LIVE_VALIDATION:
        try:
            sig = dat_signals.validate_dat_live_entry(pair, sig)
        except RuntimeError as exc:
            print(f"DAT manual {pair}: live validation blocked signal — {exc}")
            send(f"⚠️ {bn} ({pair}): সিগন্যাল পাওয়া গেছে কিন্তু live দাম যাচাইয়ে বাতিল হয়েছে। কারণ: {exc}")
            return
    # V2.18 Phase 4 item 2: journaled send — the same dedup key as the
    # scheduled run, so a manual send blocks a scheduled re-send (and
    # vice versa) even if this run crashes before save_state.
    trade = {
        "pair": pair, "side": sig["side"], "pattern": sig["pattern"],
        "entry": sig["entry"], "sl": sig["sl"], "tp1": sig["tp1"],
        "tp2": sig["tp2"], "risk": sig["risk"], "lot": sig["lot"],
        "spread": dat_signals.PAIRS[pair]["spread"],
        "dir": 1 if sig["side"] == "BUY" else -1,
        "entry_bar": sig["entry_bar"], "tp1_done": False,
        "r_banked": 0.0,
    }
    _, delivered = send_journaled(
        "dat_signal", f"dat_signal:{seen_key}",
        dat_signals.format_dat_signal(sig, pair),
        payload=_json_safe(trade))
    if not delivered:
        send(f"🔎 {bn} ({pair}): এই সেটআপের সিগন্যাল আগেই পাঠানো হয়েছে।")
    dat.setdefault("seen", []).append(seen_key)
    dat["seen"] = dat["seen"][-100:]
    today = datetime.now(UTC).astimezone(BD).strftime("%Y-%m-%d")
    day_key = f"{pair}|{today}"
    dat.setdefault("day_counts", {})[day_key] = dat.setdefault("day_counts", {}).get(day_key, 0) + 1
    dat.setdefault("open", []).append(trade)
    save_state(state)


def pair_price_command(pair):
    """V2.15 fallback /price for one non-gold pair (the Worker answers fast
    directly; this runs only when the Worker falls back to GitHub dispatch)."""
    info = dat_signals.PAIRS[pair]
    ticker = info["ticker"]
    bn = PAIR_BN.get(pair, pair)
    spot = None
    if pair == "XAGUSD":
        try:
            resp = requests.get("https://api.gold-api.com/price/XAG", timeout=10)
            resp.raise_for_status()
            spot = float(resp.json()["price"])
        except Exception as exc:
            print("XAG spot unavailable:", exc)
    fut_price, fut_age = None, None
    try:
        quote = yf.download(ticker, period="1d", interval="1m", progress=False,
                            auto_adjust=False, threads=False, timeout=30)
        if quote is not None and not quote.empty:
            if isinstance(quote.columns, pd.MultiIndex):
                quote.columns = quote.columns.get_level_values(0)
            quote = quote.dropna(subset=["Close"])
            fut_stamp = pd.Timestamp(quote.index[-1])
            fut_stamp = fut_stamp.tz_localize("UTC") if fut_stamp.tzinfo is None else fut_stamp.tz_convert("UTC")
            fut_price = float(quote["Close"].iloc[-1])
            fut_age = (pd.Timestamp.now(tz="UTC") - fut_stamp).total_seconds()
    except Exception as exc:
        print("Pair quote unavailable:", exc)
    change_txt = ""
    try:
        daily = yf.download(ticker, period="5d", interval="1d", progress=False,
                            auto_adjust=False, threads=False, timeout=30)
        if daily is not None and not daily.empty:
            if isinstance(daily.columns, pd.MultiIndex):
                daily.columns = daily.columns.get_level_values(0)
            prev_close = float(daily["Close"].dropna().iloc[-2])
            ref = spot if spot is not None else fut_price
            if ref is not None:
                change_txt = f"গতকালের ক্লোজ থেকে: {(ref / prev_close - 1) * 100:+.2f}%"
    except Exception as exc:
        print("Pair change unavailable:", exc)
    if spot is None and fut_price is None:
        send(f"📊 {bn} PRICE ({pair})\nলাইভ দাম পাওয়া যায়নি — একটু পরে আবার চেষ্টা করো।")
        return
    decimals = 4 if pair in ("GBPUSD", "EURUSD") else 2
    stamp = pd.Timestamp.now(tz="UTC").astimezone(BD).strftime("%d %b, %I:%M %p")
    lines = [f"📊 {bn} PRICE ({pair}) — {stamp} (বাংলাদেশ)"]
    if spot is not None:
        lines.append(f"স্পট (XAG/USD): {spot:.2f}")
    if fut_price is not None:
        label = "ফিউচার (SI=F)" if pair == "XAGUSD" else f"দাম ({ticker})"
        lines.append(f"{label}: {fut_price:.{decimals}f} ({fut_age:.0f}s আগের)")
    if change_txt:
        lines.append(change_txt)
    if pair == "WTI":
        lines.append("Exness-এ এই তেলের নাম USOIL (Standard: USOILm)।")
    send("\n".join(lines))


def dat_performance_command(pair):
    """V2.15 /performance for one DAT pair: backtest numbers from
    dat_backtest.json + live DAT stats from state.json."""
    bn = PAIR_BN.get(pair, pair)
    try:
        bt = json.loads(DAT_BACKTEST.read_text(encoding="utf-8"))
    except Exception as exc:
        print("dat_backtest.json unreadable:", exc)
        send(f"📊 PERFORMANCE — {bn} ({pair})\nব্যাকটেস্টের তথ্য পাওয়া যায়নি।")
        return
    per = bt.get("per_pair", {}).get(pair)
    state = load_state()
    dat = state.get("dat", {}) if isinstance(state.get("dat"), dict) else {}
    stats = dat.get("stats", {}).get(pair, {})
    lines = [f"📊 PERFORMANCE — {bn} ({pair}) — DAT স্ট্র্যাটেজি\n"]
    if per:
        lines.append(
            f"ব্যাকটেস্ট (~৬০ দিন, 15m): {per['total_trades']} ট্রেড | "
            f"Win rate {per['win_rate_pct']:.1f}% | নেট {per['total_net_R']:+.2f}R | "
            f"PF {per['profit_factor']:.2f}"
        )
    else:
        lines.append("এই পেয়ার কখনো ব্যাকটেস্ট করা হয়নি — নিচের লাইভ ফলই একমাত্র তথ্য।")
    decided = stats.get("wins", 0) + stats.get("losses", 0)
    win_rate = (stats.get("wins", 0) / decided * 100) if decided else 0.0
    lines.append(
        f"লাইভ DAT (বট চালুর পর): WIN {stats.get('wins', 0)} | LOSS {stats.get('losses', 0)} | "
        f"Timeout {stats.get('timeouts', 0)} | নেট {stats.get('net_R', 0.0):+.2f}R | "
        f"Win rate {win_rate:.0f}%"
    )
    # V2.18 Phase 1 close-out: disclaimer uses the CURRENT causal
    # backtest numbers from dat_backtest.json (overall), never a
    # hardcoded figure.
    overall = bt.get("overall", {}) if isinstance(bt, dict) else {}
    net_r = overall.get("total_net_R")
    n_trades = overall.get("total_trades")
    if isinstance(net_r, (int, float)) and isinstance(n_trades, (int, float)):
        verdict = "নেগেটিভ" if net_r < 0 else ("পজিটিভ" if net_r > 0 else "ব্রেক-ইভেন")
        wr = overall.get("win_rate_pct")
        wr_txt = f"{wr:.1f}%" if isinstance(wr, (int, float)) else "?"
        lines.append(
            f"\n⚠️ DAT স্ট্র্যাটেজি ব্যাকটেস্টে {verdict} "
            f"({net_r:+.2f}R, {int(n_trades)} ট্রেড, {wr_txt}) — "
            "লাভের গ্যারান্টি নেই, আগে demo-তে যাচাই করো।"
        )
    else:
        lines.append(
            "\n⚠️ DAT স্ট্র্যাটেজির ব্যাকটেস্টের তথ্য পাওয়া যায়নি — "
            "লাভের গ্যারান্টি নেই, আগে demo-তে যাচাই করো।"
        )
    send("\n".join(lines))


def price_command(pair=None):
    """V2.13 /price: live SPOT XAU/USD (gold-api) + GC=F futures for reference.
    V2.15: pair given (not XAUUSD) → that pair's price (pair_price_command)."""
    if pair is not None and pair != "XAUUSD":
        pair_price_command(pair)
        return
    spot = spot_quote()
    quote = yf.download(SYMBOL, period="1d", interval="1m", progress=False,
                        auto_adjust=False, threads=False, timeout=30)
    fut_price, fut_age, fut_stamp = None, None, None
    if quote is not None and not quote.empty:
        if isinstance(quote.columns, pd.MultiIndex):
            quote.columns = quote.columns.get_level_values(0)
        quote = quote.dropna(subset=["Close"])
        fut_stamp = pd.Timestamp(quote.index[-1])
        fut_stamp = fut_stamp.tz_localize("UTC") if fut_stamp.tzinfo is None else fut_stamp.tz_convert("UTC")
        fut_price = float(quote["Close"].iloc[-1])
        fut_age = (pd.Timestamp.now(tz="UTC") - fut_stamp).total_seconds()
    if spot is None and fut_price is None:
        send("🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — স্পট ও Yahoo ফিড দুটোই চেক করো।")
        return
    change_txt = ""
    try:
        daily = yf.download(SYMBOL, period="5d", interval="1d", progress=False,
                            auto_adjust=False, threads=False, timeout=30)
        if daily is not None and not daily.empty:
            if isinstance(daily.columns, pd.MultiIndex):
                daily.columns = daily.columns.get_level_values(0)
            prev_close = float(daily["Close"].dropna().iloc[-2])
            if fut_price is not None:
                change_txt = f"গতকালের ক্লোজ থেকে (ফিউচার): {(fut_price / prev_close - 1) * 100:+.2f}%"
    except Exception as exc:
        print("Price change unavailable:", exc)
    stamp = spot[1] if spot is not None else fut_stamp
    bd_stamp = stamp.astimezone(BD).strftime("%d %b, %I:%M %p")
    lines = [f"🥇 GOLD PRICE — {bd_stamp} (বাংলাদেশ)"]
    if spot is not None:
        lines.append(f"স্পট (XAU/USD): {spot[0]:.2f} ({spot[2]:.0f}s আগের)")
    else:
        lines.append("স্পট পাওয়া যায়নি — ফিউচার দেখানো হচ্ছে।")
    if fut_price is not None:
        lines.append(f"ফিউচার (GC=F): {fut_price:.2f} ({fut_age:.0f}s আগের)")
    if change_txt:
        lines.append(change_txt)
    lines.append("স্পট = MT5-এর দাম; ফিউচার সাধারণত স্পটের চেয়ে একটু বেশি থাকে।")
    send("\n".join(lines))


def news_command(pair=None):
    """V2.8 /news: latest 5 relevant gold/USD headlines on demand.
    Reads the feeds directly and does NOT mark anything seen, so the 10-min
    auto news (news.py) is not disturbed and headlines are not spammed.
    V2.15: pair given (not XAUUSD) → that pair's headlines.
    V2.17: one shared path — titles translated to Bengali, and the long
    link is one short "মূল প্রতিবেদন" word (HTML)."""
    from news import get_pair_headlines
    send(get_pair_headlines(pair), parse_mode="HTML")


def performance_command(pair=None):
    """V2.8 /performance: per-strategy WIN/LOSS/TIMEOUT + win-rate from
    state.json history (last 300 closed trades) plus open trades.
    V2.15: pair given (not XAUUSD) → that pair's DAT performance."""
    if pair is not None and pair != "XAUUSD":
        dat_performance_command(pair)
        return
    state = load_state()
    trades = state.get("history", []) + state.get("open", [])
    if not trades:
        send("📊 PERFORMANCE\nএখনো কোনো বন্ধ বা চলমান ট্রেডের হিসাব নেই।")
        return
    by_strategy = {}
    for trade in trades:
        name = trade.get("strategy", "Unknown")
        bucket = by_strategy.setdefault(name, {"WIN": 0, "LOSS": 0, "TIMEOUT": 0,
                                               "AMBIGUOUS": 0, "OPEN": 0})
        result = trade.get("result")
        if result in bucket:
            bucket[result] += 1
        else:
            bucket["OPEN"] += 1
    lines = ["📊 PERFORMANCE — স্ট্র্যাটেজি অনুযায়ী (সর্বশেষ ৩০০ ট্রেড)\n"]
    total_wins = total_losses = 0
    for name in sorted(by_strategy, key=lambda n: -by_strategy[n]["WIN"]):
        b = by_strategy[name]
        decided = b["WIN"] + b["LOSS"]
        win_rate = (b["WIN"] / decided * 100) if decided else 0.0
        total_wins += b["WIN"]
        total_losses += b["LOSS"]
        lines.append(
            f"{name}: WIN {b['WIN']} | LOSS {b['LOSS']} | Timeout {b['TIMEOUT']} | "
            f"চলমান {b['OPEN']} | Win rate {win_rate:.0f}%"
        )
    total_decided = total_wins + total_losses
    overall = (total_wins / total_decided * 100) if total_decided else 0.0
    lines.append(
        f"\nমোট: WIN {total_wins} | LOSS {total_losses} | Win rate {overall:.0f}%\n"
        "ফলাফল candle-based আনুমানিক হিসাব; spread/slippage অন্তর্ভুক্ত নয়।"
    )
    send("\n".join(lines))


def send_daily_report(state, today, signal_count=None):
    trades = [t for t in state["history"] if is_today_bd(t.get("closed") or t.get("time", ""), today)]
    wins = sum(t.get("result") == "WIN" for t in trades)
    losses = sum(t.get("result") == "LOSS" for t in trades)
    ambiguous = sum(t.get("result") == "AMBIGUOUS" for t in trades)
    timeouts = sum(t.get("result") == "TIMEOUT" for t in trades)
    message = (
        f"📊 GOLD দৈনিক রিপোর্ট — {today}\n"
        f"সিগন্যাল: {state['count'] if signal_count is None else signal_count}\n"
        f"বন্ধ ট্রেড: {len(trades)} | WIN: {wins} | LOSS: {losses} | Timeout: {timeouts} | Ambiguous: {ambiguous}\n"
        f"চলমান: {len(state['open'])}\n"
        "ফলাফল candle-based আনুমানিক হিসাব; broker execution, spread বা slippage অন্তর্ভুক্ত নয়।"
    )
    # V2.18 Phase 4 item 2: journaled — a crash after the send no longer
    # re-sends the same day's report on the next run.
    send_journaled(
        "daily_report", f"daily_report:{today}", message,
        payload={"date": today,
                 "count": state["count"] if signal_count is None else signal_count})


def reconcile_journal(state):
    """Startup reconciliation (V2.18 Phase 4 item 2).

    Repairs state from the journal when a previous run sent something
    but crashed before the state save. Repairs only, never deletes:
    - DAT signal journaled but trade not open/seen -> restore both
      (skipped when an outcome was already reported for the trade);
    - gold signal journaled but candle not seen / trade not open ->
      restore seen key, open trade, count and last_ts;
    - price alert journaled as sent but still armed -> disarm.
    Outcome and daily-report repairs are NOT needed here in the NORMAL
    case: outcomes are re-derived from candles by update_outcomes (the
    journal blocks the re-send), and the daily report is re-checked by
    send_journaled. Two NARROW cases DO need repair, both when a trade
    opened AND closed inside the failed run (so the old state never saw
    it at all): (a) day_counts — without it the 2/day limit is bypassed
    by one trade; (b) history + stats — without them the closed trade
    vanishes from the record entirely. Both repairs are idempotent
    (they only add what is missing, never more), and the history repair
    never fires while the trade is still open (update_outcomes closes
    it in the normal flow instead).
    Never raises — a bad journal only warns.
    """
    try:
        dat = state.get("dat", {})
        if not isinstance(dat, dict):
            return
        closed_dat = set()
        closed_gold = set()
        for rec in sent_journal.records_by_type("outcome"):
            key = rec.get("dedup_key", "")
            if key.startswith("outcome:gold:"):
                parts = key[len("outcome:gold:"):].split("|")
                if len(parts) >= 2:
                    closed_gold.add((parts[0], parts[1]))
            elif key.startswith("outcome:"):
                parts = key[len("outcome:"):].split("|")
                if len(parts) >= 2:
                    closed_dat.add((parts[0], parts[1]))
        for rec in sent_journal.records_by_type("dat_signal"):
            payload = rec.get("payload") or {}
            pair, entry_bar = payload.get("pair"), payload.get("entry_bar")
            if not pair or not entry_bar:
                continue
            seen_key = f"{pair}|{entry_bar}|{payload.get('side')}"
            seen = dat.setdefault("seen", [])
            if seen_key not in seen:
                seen.append(seen_key)
                dat["seen"] = seen[-100:]
                print(f"WARNING: journal reconcile: restored DAT seen {seen_key}")
            # Never re-open a trade whose outcome was already reported.
            if (pair, entry_bar) in closed_dat:
                continue
            if not any(t.get("pair") == pair and t.get("entry_bar") == entry_bar
                       for t in dat.get("open", [])):
                dat.setdefault("open", []).append(dict(payload))
                print(f"WARNING: journal reconcile: restored DAT open trade {pair} {payload.get('side')} {payload.get('entry')}")
        # (a) Restore day_counts from the seen keys. A journal-only
        # recovery otherwise leaves the count of the restored trade out,
        # so the next run would allow one trade over the 2/day limit.
        # Derived from the seen list and merged with max(): it can never
        # lower an existing count, and re-running it changes nothing.
        day_counts = dat.setdefault("day_counts", {})
        derived = {}
        for key in dat.get("seen", []):
            try:
                pair_k, entry_bar_k, _side = key.split("|", 2)
            except ValueError:
                continue
            dk = f"{pair_k}|{entry_bar_k[:10]}"
            derived[dk] = derived.get(dk, 0) + 1
        for dk, n in derived.items():
            if day_counts.get(dk, 0) < n:
                day_counts[dk] = n
                print(f"WARNING: journal reconcile: restored day_counts {dk}={n}")
        # (b) Restore history + stats from outcome payloads, ONLY for a
        # trade that is neither open nor already in history — i.e. one
        # that opened AND closed inside the failed run. While the trade
        # is still open, update_outcomes closes it in the normal flow.
        for rec in sent_journal.records_by_type("outcome"):
            payload = rec.get("payload") or {}
            if not payload or "result" not in payload:
                continue
            key = rec.get("dedup_key", "")
            if key.startswith("outcome:gold:"):
                candle, strategy = payload.get("candle"), payload.get("strategy", "")
                if not candle:
                    continue
                if any(t.get("candle") == candle and t.get("strategy") == strategy
                       for t in state.get("open", [])):
                    continue
                if any(t.get("candle") == candle and t.get("strategy") == strategy
                       for t in state.get("history", [])):
                    continue
                state.setdefault("history", []).append(dict(payload))
                print(f"WARNING: journal reconcile: restored gold history {candle}|{strategy} {payload.get('result')}")
            elif key.startswith("outcome:"):
                pair, entry_bar = payload.get("pair"), payload.get("entry_bar")
                if not pair or not entry_bar:
                    continue
                if any(t.get("pair") == pair and t.get("entry_bar") == entry_bar
                       for t in dat.get("open", [])):
                    continue
                if any(t.get("pair") == pair and t.get("entry_bar") == entry_bar
                       for t in dat.get("history", [])):
                    continue
                dat.setdefault("history", []).append(dict(payload))
                stats = dat.setdefault("stats", {}).setdefault(
                    pair, {"wins": 0, "losses": 0, "timeouts": 0, "net_R": 0.0})
                result = payload.get("result", "")
                if result == "WIN":
                    stats["wins"] = stats.get("wins", 0) + 1
                elif result == "LOSS":
                    stats["losses"] = stats.get("losses", 0) + 1
                elif result == "TIMEOUT":
                    stats["timeouts"] = stats.get("timeouts", 0) + 1
                r_net = payload.get("r_net", 0.0)
                if isinstance(r_net, (int, float)) and not isinstance(r_net, bool):
                    stats["net_R"] = round(stats.get("net_R", 0.0) + r_net, 4)
                print(f"WARNING: journal reconcile: restored DAT history {pair} {payload.get('side')} {result}")
        for rec in sent_journal.records_by_type("gold_signal"):
            payload = rec.get("payload") or {}
            candle, strategy = payload.get("candle"), payload.get("strategy", "")
            if not candle:
                continue
            seen_key = f"{candle}|{strategy}"
            seen_candles = state.setdefault("seen_candles", [])
            if seen_key not in seen_candles and candle not in seen_candles:
                seen_candles.append(seen_key)
                state["seen_candles"] = seen_candles[-40:]
                print(f"WARNING: journal reconcile: restored gold seen {seen_key}")
            # Never re-open a trade whose outcome was already reported.
            if (candle, strategy) in closed_gold:
                continue
            if not any(t.get("candle") == candle and t.get("strategy") == strategy
                       for t in state.get("open", [])):
                state.setdefault("open", []).append(dict(payload))
                print(f"WARNING: journal reconcile: restored gold open trade {payload.get('side')} {payload.get('entry')}")
            number = payload.get("number")
            if isinstance(number, int) and number > state.get("count", 0):
                state["count"] = number
            try:
                rec_time = datetime.fromisoformat(rec["time"])
                last_ts = state.get("last_ts") or ""
                old = datetime.fromisoformat(last_ts) if last_ts else None
                if old is None or rec_time > old:
                    state["last_ts"] = rec["time"]
            except (ValueError, KeyError):
                pass
        for label, _level in ALERT_LEVELS:
            latest = sent_journal.latest_record(f"price_alert:{label}")
            if latest is not None and latest.get("type") == "price_alert" \
                    and latest.get("result") in ("sent", "partial"):
                alerts = state.setdefault("price_alerts", {})
                entry = alerts.setdefault(label, {"armed": True})
                if entry.get("armed", True):
                    entry["armed"] = False
                    print(f"WARNING: journal reconcile: disarmed price alert {label} (already sent)")
    except Exception as exc:
        print(f"WARNING: journal reconciliation skipped: {exc}")


def main(manual=False):
    now = datetime.now(UTC)
    bd_now = now.astimezone(BD)
    today = bd_now.strftime("%Y-%m-%d")
    state = load_state()

    if state["date"] != today:
        if state["date"] and state["summary"] != state["date"]:
            state["pending_report"] = {"date": state["date"], "count": state["count"]}
        state["date"] = today
        state["count"] = 0

    # V2.18 Phase 4 item 2: repair state from the journal when a previous
    # run sent something but crashed before the state save.
    reconcile_journal(state)

    m15 = market_data("15m", "5d")
    h1 = market_data("1h", "1mo")
    closed_trades = update_outcomes(state, m15)
    # V2.14: report each closed signal automatically (WIN/LOSS/TIMEOUT/AMBIGUOUS).
    # V2.18 Phase 4 item 2: journaled — a crash after the report no
    # longer re-sends it on the next run.
    for trade in closed_trades:
        try:
            send_journaled(
                "outcome",
                f"outcome:gold:{trade.get('candle')}|{trade.get('strategy', '')}|{trade.get('result', '')}|{trade.get('closed', '')}",
                outcome_report_text(trade), payload=_json_safe(trade))
        except Exception as exc:
            print("Outcome report failed:", exc)
    # V2.14: price alerts near the decision-note levels.
    check_price_alerts(state)

    # DAT 7-pair signals (Part 1): additional signals alongside gold.
    # Placed after the gold outcome reports / price alerts and BEFORE the
    # gold 45-min gap check on purpose — DAT has its own 2h dedup, so the
    # gold gap (or a manual run) must not block it, and it still runs when
    # gold finds no setup or hits the news blackout. Gold logic is untouched.
    try:
        for trade in dat_signals.update_dat_outcomes(state):
            try:
                send_journaled(
                    "outcome",
                    f"outcome:{trade.get('pair')}|{trade.get('entry_bar')}|{trade.get('side')}|{trade.get('result', '')}|{trade.get('closed', '')}",
                    dat_signals.dat_outcome_report_text(trade),
                    payload=_json_safe(trade))
            except Exception as exc:
                print("DAT outcome report failed:", exc)
        for rec in dat_signals.run_dat_check(state):
            try:
                sig = rec["signal"]
                pair = rec["pair"]
                key = f"dat_signal:{pair}|{sig['entry_bar']}|{sig['side']}"
                trade = next((t for t in state["dat"]["open"]
                              if t.get("pair") == pair
                              and t.get("entry_bar") == sig["entry_bar"]), None)
                send_journaled("dat_signal", key,
                               dat_signals.format_dat_signal(rec, pair),
                               payload=_json_safe(trade) if trade else None)
            except Exception as exc:
                print("DAT signal send failed:", exc)
    except Exception as exc:
        print("DAT check failed (gold flow unaffected):", exc)

    # Manual /signal requests must not trigger the scheduled daily report.
    if not manual:
        pending = state.get("pending_report")
        if pending:
            send_daily_report(state, pending["date"], pending["count"])
            state["summary"] = pending["date"]
            state["pending_report"] = None
        elif bd_now.hour == 23 and bd_now.minute >= 50 and state["summary"] != today:  # V2.7: daily report every day, not Mon-Fri only
            send_daily_report(state, today, state["count"])
            state["summary"] = today

    # V2.7: no time gate and no daily limit — signals run 24 hours, any day.
    # Gold market itself is closed on weekends, so weekend runs normally find
    # no setup / stale data, but the bot no longer blocks them.
    if state["last_ts"]:
        last_time = datetime.fromisoformat(state["last_ts"])
        waited = (now - last_time).total_seconds()
        if waited < MIN_GAP_MINUTES * 60:
            print(f"Skipped: minimum gap {MIN_GAP_MINUTES} min (only {waited / 60:.0f} min passed).")
            if manual:
                send(f"⏳ শেষ সিগন্যালের পর {MIN_GAP_MINUTES} মিনিট বিরতি রাখতে হবে। আরও {max(1, int((MIN_GAP_MINUTES * 60 - waited) / 60))} মিনিট পরে চেষ্টা করো।")
            save_state(state)
            return

    # V2.7: newest closed candle first, strategies in Strong -> Medium -> Weak order.
    # If several strategies match one candle, the strongest category wins.
    # seen_candles stores "candle|strategy" (V2.7); plain candle strings from V2.4
    # are kept backward compatible and block every strategy for that candle.
    seen = set(state["seen_candles"]) | ({state["last_candle"]} if state["last_candle"] else set())
    candidate, age_candles, reasons = None, 0, []
    for offset in range(LOOKBACK_CANDLES):
        for strategy_fn in STRATEGY_FUNCTIONS:
            found, reason = strategy_fn(m15, h1, offset)
            if not found:
                reasons.append(f"[-{offset}] {strategy_fn.__name__}: {reason}")
                continue
            key = f"{found['candle']}|{found['strategy']}"
            if key in seen or found["candle"] in seen:
                reasons.append(f"[-{offset}] {found['strategy']} already alerted")
                continue
            candidate, age_candles = found, offset
            break
        if candidate:
            break
    if not candidate:
        save_state(state)
        print("No qualifying setup. " + " | ".join(reasons))
        if manual:
            send("🔎 এখন ভালো BUY/SELL সেটআপ নেই। নিরাপত্তার কারণে জোর করে কোনো সিগন্যাল দেওয়া হয়নি।")
        return

    blackout, calendar_source = high_impact_news_blackout(now)
    if blackout:
        print("Skipped: high-impact USD news blackout or calendar unavailable.")
        if manual:
            reason = "USD-র উচ্চ-প্রভাবের নিউজের সময়; তাই সিগন্যাল বন্ধ।" if calendar_source != "unavailable" else "নিউজ ক্যালেন্ডার পাওয়া যাচ্ছে না; যাচাই ছাড়া সিগন্যাল দেওয়া নিরাপদ নয়।"
            send("📰 /signal: " + reason)
        save_state(state)
        return
    try:
        candidate = validate_live_entry(candidate)
    except Exception as exc:
        print(f"Skipped: live-entry validation blocked signal: {exc}")
        if manual:
            send(f"⚠️ লাইভ দাম যাচাই করা যায়নি, তাই সিগন্যাল বন্ধ রাখা হয়েছে। কারণ: {exc}")
        save_state(state)
        return

    number = state["count"] + 1
    sl_points = abs(candidate["entry"] - candidate["sl"])
    tp_points = abs(candidate["tp"] - candidate["entry"])
    old_note = (
        f"⚠️ সিগন্যাল ক্যান্ডেল ~{age_candles * 15} মিনিট আগের; লাইভ দামে যাচাই করা হয়েছে।\n"
        if age_candles else ""
    )
    cat_label = CATEGORY_LABEL.get(candidate.get("category", "medium"), "🟡 মাঝারি")
    strat = candidate.get("strategy", "EMA Pullback")
    star = " ⭐" if candidate.get("high_confidence") else ""
    weak_note = ""
    if candidate.get("category") == "weak":
        br = STRATEGY_BACKTEST_R.get(strat, 0)
        if br < 0:
            weak_note = (f"⚠️ ব্যাকটেস্টে লস করেছে (৬৯ দিনে {br}R), সাবধানে ট্রেড করো।\n")
        else:
            weak_note = (f"⚠️ নতুন স্ট্র্যাটেজি — ব্যাকটেস্টে {br}R হলেও মাত্র একটা "
                         "ডাউনট্রেন্ড উইন্ডোর ফল, সাবধানে ট্রেড করো।\n")
    # V2.13: displayed prices are spot-anchored (see validate_live_entry);
    # fall back to the futures label when spot was unavailable.
    price_tag = "স্পট" if candidate.get("price_source") == "স্পট" else "ফিউচার"
    if price_tag == "স্পট":
        mt5_note = "এন্ট্রি/SL/TP স্পট দামে দেওয়া — MT5-এর XAU/USD-তে সরাসরি মিলবে (ব্রোকারের স্প্রেড আলাদা হতে পারে)।\n"
    else:
        mt5_note = "স্পট পাওয়া যায়নি, তাই ফিউচার দাম দেওয়া হয়েছে — MT5-এর স্পট দামে দূরত্ব বসিয়ে নিও।\n"
    # V2.8: DXY filter (warn only, never blocks a Strong signal) + S/R + lot size.
    # Phase 1 (b): which symbol fed the filter is shown in the message and
    # recorded in state (log via the printed message too).
    dxy = dxy_status()
    state["dxy_symbol"] = dxy["symbol"] if dxy is not None else None
    dxy_note = dxy_note_text(dxy, candidate["side"])
    sup, res = support_resistance(h1)
    sr_note = ""
    if sup is not None and res is not None:
        shift = float(candidate.get("spot_shift", 0.0))
        sr_note = f"সাপোর্ট: {sup + shift:.2f} | রেজিস্ট্যান্স: {res + shift:.2f} ({price_tag}, H1 শেষ ৫০ candle)\n"
    lot_note = lot_size_text(sl_points)
    message = (
        f"🥇 GOLD {candidate['side']} — V2.14\n"
        f"{cat_label} — {strat}{star}\n"
        f"{weak_note}"
        f"Entry: {candidate['entry_spot']:.2f} ({price_tag})\n"
        f"Stop Loss: {candidate['sl_spot']:.2f} ({price_tag})\n"
        f"Take Profit: {candidate['tp_spot']:.2f} ({price_tag})\n"
        f"SL দূরত্ব: {sl_points:.2f} pts | TP দূরত্ব: {tp_points:.2f} pts\n"
        f"{sr_note}"
        f"{dxy_note}"
        f"Lot size (0.01 lot = $1 per $1 move): {lot_note}\n"
        f"{mt5_note}"
        "⚠️ লট সাইজ শুধু উদাহরণ — আগে demo-তে যাচাই করো, ব্রোকারের কন্ট্রাক্ট সাইজ ভিন্ন হতে পারে।\n"
        f"Risk/Reward: 1:{REWARD_RISK:.1f}\n"
        f"{setup_score_text(candidate)}\n"
        f"Live quote: {candidate['quote_time']} | Drift: {candidate['drift']:.2f} | দাম: {price_tag}\n"
        f"টাইমফ্রেম: M15 entry + H1 trend | Drift limit: {LIVE_MAX_DRIFT_ATR:.2f} ATR\n"
        f"{old_note}"
        f"আজকের সিগন্যাল: {number} | বাংলাদেশ সময়\n"
        f"News calendar: {calendar_source}\n\n"
        "ক্যান্ডেল: Yahoo GC=F (ফিউচার); দাম: স্পট XAU/USD (gold-api)। "
        "স্কোর জয়ের সম্ভাবনা নয়; আগে demo-তে যাচাই করো।" + ("\n⚠️ ক্যালেন্ডার অনুপলব্ধ: নিউজ ব্ল্যাকআউট যাচাই করা যায়নি।" if calendar_source == "unavailable" else "")
    )
    # V2.18 Phase 4 item 2: journaled — same raise-on-total-failure
    # contract as send(), so count/open are still only persisted after
    # Telegram confirms delivery; a crash after the send no longer
    # re-sends the signal on the next run.
    send_journaled(
        "gold_signal",
        f"gold_signal:{candidate['candle']}|{candidate.get('strategy', 'EMA Pullback')}",
        message, payload=_json_safe(dict(candidate, number=number)))
    state["count"] = number
    state["last_ts"] = now.isoformat()
    state["last_candle"] = candidate["candle"]
    state["seen_candles"] = (state["seen_candles"] + [f"{candidate['candle']}|{candidate.get('strategy', 'EMA Pullback')}"])[-40:]
    state["open"].append(candidate)
    save_state(state)
    print(message)


if __name__ == "__main__":
    if "--command" in sys.argv:
        try:
            command = sys.argv[sys.argv.index("--command") + 1].lower()
        except (ValueError, IndexError):
            raise SystemExit("Missing command after --command")
        try:
            pair = manual_pair()
        except ValueError as exc:
            send(f"⚠️ /{command}: {exc}")
            raise SystemExit(0)
        if command == "signal":
            if pair is None:
                main(manual=True)
            else:
                dat_signal_for_pair(pair)
        elif command == "price":
            price_command(pair)
        elif command == "news":
            news_command(pair)
        elif command == "performance":
            performance_command(pair)
        elif command in {"calendar", "forecast", "analysis"}:
            from reports import run_report
            run_report(command, pair)
        else:
            raise SystemExit(f"Unknown command: {command}")
    else:
        main(manual="--manual" in sys.argv)
