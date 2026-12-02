"""Telegram chart reports: economic calendar, gold forecast and M15 analysis."""
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import requests
import yfinance as yf
from bot import SYMBOL, TOKEN, CHAT, CHATS, REPLY_TO, CAL_URLS

logger = logging.getLogger(__name__)

# Pair-aware reports (V2.15): run_report(command, pair=None).
# V2.16.1: pair=None now means ALL 7 pairs for forecast/analysis — the
# সবগুলো button / plain no-pair command gets a combined DAT report.
# (Single-pair calls are unchanged; the gold chart path survives only as
# the dat_signals-missing fallback and for news.py's daily report.)
PAIR_ALIASES = {"GOLD": "XAUUSD", "SILVER": "XAGUSD", "USOIL": "WTI", "OIL": "WTI"}
VALID_PAIRS = ("XAUUSD", "XAGUSD", "WTI", "BTCUSD", "GBPUSD", "USDJPY", "EURUSD")
PAIR_BN = {"XAUUSD": "সোনা", "XAGUSD": "সিলভার", "WTI": "তেল", "BTCUSD": "বিটকয়েন",
           "GBPUSD": "পাউন্ড", "USDJPY": "ইয়েন", "EURUSD": "ইউরো"}
PAIR_EMOJI = {"XAUUSD": "🥇", "XAGUSD": "🥈", "WTI": "🛢️", "BTCUSD": "₿",
              "GBPUSD": "💷", "USDJPY": "💴", "EURUSD": "💶"}
# Currencies whose calendar events matter for each pair.
PAIR_CURRENCIES = {"XAUUSD": {"USD"}, "XAGUSD": {"USD"}, "WTI": {"USD"}, "BTCUSD": {"USD"},
                   "GBPUSD": {"GBP", "USD"}, "USDJPY": {"USD", "JPY"}, "EURUSD": {"EUR", "USD"}}

# DAT signal check for non-gold pairs (created in parallel by another agent).
# Guarded import: if the module is not there yet, fall back to today's
# gold-only behavior and log it.
try:
    from dat_signals import check_pair as _dat_check_pair
except ImportError:
    _dat_check_pair = None
    logger.warning("dat_signals.py not available; pair reports fall back to gold-only behavior")


def normalize_pair(pair):
    """Canonical pair string, or None for no pair / empty. Raises ValueError on unknown pair."""
    if pair is None:
        return None
    text = str(pair).strip().upper()
    if not text:
        return None
    if text in VALID_PAIRS:
        return text
    if text in PAIR_ALIASES:
        return PAIR_ALIASES[text]
    raise ValueError(f"অজানা পেয়ার: {pair}. বৈধ পেয়ার: {', '.join(VALID_PAIRS)}")


def load_dat_backtest():
    """Per-pair DAT backtest totals from dat_backtest.json (repo root), if present."""
    try:
        data = json.loads((Path(__file__).resolve().parent / "dat_backtest.json").read_text(encoding="utf-8"))
        return data
    except Exception as exc:
        logger.warning("dat_backtest.json unavailable: %s", exc)
        return {}

UTC = timezone.utc
BD = timezone(timedelta(hours=6))

def send_chart(fig, caption):
    if not TOKEN or not CHATS:
        raise RuntimeError("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=140, bbox_inches="tight")
    plt.close(fig)
    buf.seek(0)
    image = buf.getvalue()
    # V2.11: manual reply goes only to the requester; auto runs broadcast.
    targets = [REPLY_TO] if REPLY_TO else CHATS
    errors = []
    for chat_id in targets:
        try:
            response = requests.post(
                f"https://api.telegram.org/bot{TOKEN}/sendPhoto",
                data={"chat_id": chat_id, "caption": caption[:1000]},
                files={"photo": ("greatnews.png", io.BytesIO(image), "image/png")}, timeout=45
            )
            response.raise_for_status()
            if not response.json().get("ok"):
                raise RuntimeError("Telegram rejected chart image")
        except Exception as exc:
            errors.append(f"{chat_id}: {exc}")
    if errors and len(errors) == len(targets):
        raise RuntimeError("Telegram chart send failed for all chats: " + "; ".join(errors))

def get_calendar():
    errors = []
    for url in CAL_URLS:
        try:
            response = requests.get(url, timeout=15, headers={"User-Agent": "Mozilla/5.0"})
            response.raise_for_status()
            events = response.json()
            if isinstance(events, list): return events
            raise ValueError("Invalid calendar response")
        except Exception as exc:
            errors.append(str(exc))
    raise RuntimeError("Economic calendar unavailable: " + " | ".join(errors[-2:]))

def calendar_report(currencies=None, pair=None):
    """Calendar chart. currencies=None (or pair=None) = today's USD-only calendar.
    With a pair, events are filtered to that pair's currencies."""
    if currencies is None:
        currencies = PAIR_CURRENCIES.get(pair, {"USD"}) if pair else {"USD"}
    label = "+".join(sorted(currencies))
    now = datetime.now(UTC)
    rows = []
    for item in get_calendar():
        if item.get("country") not in currencies: continue
        try:
            stamp = datetime.fromisoformat(item["date"].replace("Z", "+00:00"))
            if stamp.tzinfo is None: stamp = stamp.replace(tzinfo=UTC)
            if now - timedelta(hours=2) <= stamp <= now + timedelta(days=7):
                rows.append((stamp, item))
        except (KeyError, TypeError, ValueError):
            continue
    rows.sort(key=lambda x: x[0])
    if not rows:
        from bot import send
        send(f"📅 {label} Economic Calendar\nআগামী ৭ দিনের জন্য কোনো {label} ইভেন্ট পাওয়া যায়নি।")
        return
    rows = rows[:20]
    colors = {"High": "#e74c3c", "Medium": "#f39c12", "Low": "#f1c40f", "Holiday": "#95a5a6"}
    fig, ax = plt.subplots(figsize=(11, max(4, len(rows) * .4)))
    ax.axis("off")
    cells = [[t.astimezone(BD).strftime("%a %d %b %I:%M %p"), str(e.get("title", f"{label} event"))[:45],
              str(e.get("impact", "Other")), str(e.get("forecast") or "—"), str(e.get("previous") or "—")] for t,e in rows]
    table = ax.table(cellText=cells, colLabels=["Bangladesh time", f"{label} event", "Impact", "Forecast", "Previous"],
                     cellLoc="left", loc="center", colWidths=[.23,.39,.13,.12,.12])
    table.auto_set_font_size(False); table.set_fontsize(8); table.scale(1, 1.5)
    for i, (_, event) in enumerate(rows, start=1):
        table[(i,2)].set_facecolor(colors.get(event.get("impact"), "#ecf0f1"))
    ax.set_title(f"{label} ECONOMIC CALENDAR • NEXT 7 DAYS", fontsize=14, pad=18)
    fig.tight_layout()
    send_chart(fig, f"📅 {label} Economic Calendar — বাংলাদেশ সময়। লাল=High, কমলা=Medium, হলুদ=Low impact।")

def get_market(period, interval):
    data = yf.download(SYMBOL, period=period, interval=interval, progress=False, auto_adjust=False, threads=False, timeout=30)
    if data is None or data.empty: raise RuntimeError("Gold market data unavailable from Yahoo Finance")
    if isinstance(data.columns, pd.MultiIndex): data.columns = data.columns.get_level_values(0)
    data = data.dropna().copy()
    close = data["Close"]
    data["ema20"] = close.ewm(span=20, adjust=False).mean()
    data["ema50"] = close.ewm(span=50, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
    data["rsi"] = 100 - 100/(1 + gain/loss.replace(0, float("nan")))
    tr = pd.concat([data["High"]-data["Low"], (data["High"]-close.shift()).abs(),
                    (data["Low"]-close.shift()).abs()], axis=1).max(axis=1)
    data["atr"] = tr.ewm(alpha=1/14, adjust=False).mean()
    return data

def weekly_report():
    data = get_market("1y", "1d")
    row = data.iloc[-2]
    price, e20, e50, rsi = [float(row[k]) for k in ["Close","ema20","ema50","rsi"]]
    if e20 > e50 and price > e20: bias = "Bullish / ঊর্ধ্বমুখী"
    elif e20 < e50 and price < e20: bias = "Bearish / নিম্নমুখী"
    else: bias = "Neutral / Range"
    caption = ("📆 GOLD WEEKLY FORECAST\n" + f"সাপ্তাহিক bias: {bias}\nদাম: {price:.2f}\nEMA20: {e20:.2f} | EMA50: {e50:.2f}\nRSI: {rsi:.1f}\n" +
               "এটি দৈনিক চার্টভিত্তিক সাপ্তাহিক দিকনির্দেশ; নিশ্চিত পূর্বাভাস বা BUY/SELL signal নয়। Yahoo GC=F futures proxy, spot XAU/USD নয়।")
    tail = data.iloc[-120:]
    fig, ax = plt.subplots(figsize=(10,5))
    ax.plot(tail.index, tail["Close"], label="Gold futures proxy")
    ax.plot(tail.index, tail["ema20"], label="EMA20")
    ax.plot(tail.index, tail["ema50"], label="EMA50")
    ax.set_title("GOLD WEEKLY OUTLOOK"); ax.grid(alpha=.25); ax.legend(); fig.autofmt_xdate(); fig.tight_layout()
    send_chart(fig, caption)

def multi_timeframe_analysis():
    """Build an original H1/H4/D1 gold chart using completed candles only."""
    hourly = get_market("3mo", "1h")
    daily = get_market("1y", "1d")
    # Build 4-hour candles from hourly OHLC; use only completed resampled bars.
    four_hour = hourly[["Open", "High", "Low", "Close"]].resample("4h").agg({
        "Open": "first", "High": "max", "Low": "min", "Close": "last"
    }).dropna()
    def enrich(frame):
        frame = frame.copy()
        close = frame["Close"]
        frame["ema20"] = close.ewm(span=20, adjust=False).mean()
        frame["ema50"] = close.ewm(span=50, adjust=False).mean()
        delta = close.diff()
        gain = delta.clip(lower=0).ewm(alpha=1/14, adjust=False).mean()
        loss = (-delta.clip(upper=0)).ewm(alpha=1/14, adjust=False).mean()
        frame["rsi"] = 100 - 100/(1 + gain/loss.replace(0, float("nan")))
        return frame.dropna()
    frames = [("1H", enrich(hourly).iloc[:-1]), ("4H", enrich(four_hour).iloc[:-1]), ("D1", enrich(daily).iloc[:-1])]
    if any(len(frame) < 25 for _, frame in frames):
        raise RuntimeError("Not enough completed candles for multi-timeframe analysis")
    # V2.9: structured per-timeframe details for the formatted caption.
    details = []
    fig, axes = plt.subplots(3, 1, figsize=(11, 12))
    for ax, (label, frame) in zip(axes, frames):
        row = frame.iloc[-1]
        price, e20, e50, rsi = [float(row[k]) for k in ("Close", "ema20", "ema50", "rsi")]
        if e20 > e50 and price > e20:
            bias = "Bullish"
        elif e20 < e50 and price < e20:
            bias = "Bearish"
        else:
            bias = "Neutral"
        recent = frame.iloc[-20:]
        support, resistance = float(recent["Low"].min()), float(recent["High"].max())
        details.append((label, bias, rsi, support, resistance))
        tail = frame.iloc[-(72 if label == "1H" else 60 if label == "4H" else 90):]
        ax.plot(tail.index, tail["Close"], label="Gold")
        ax.plot(tail.index, tail["ema20"], label="EMA20")
        ax.plot(tail.index, tail["ema50"], label="EMA50")
        ax.axhline(support, linestyle="--", alpha=.45, label="20-bar support")
        ax.axhline(resistance, linestyle="--", alpha=.45, label="20-bar resistance")
        ax.set_title(f"{label} • {bias} • RSI {rsi:.1f}")
        ax.grid(alpha=.25)
        ax.legend(loc="upper left", ncol=3, fontsize=8)
    fig.suptitle("GOLD MULTI-TIMEFRAME TECHNICAL ANALYSIS", fontsize=14)
    fig.tight_layout()
    # V2.9: formatted caption with overall bias + one block per timeframe.
    bias_icon = {"Bullish": "📈", "Bearish": "📉", "Neutral": "➖"}
    tf_icon = {"1H": "🕐", "4H": "🕓", "D1": "📅"}
    counts = {"Bullish": 0, "Bearish": 0, "Neutral": 0}
    for _, bias, _, _, _ in details:
        counts[bias] += 1
    majority = max(counts, key=lambda b: counts[b])
    if counts[majority] >= 2:
        overall = f"{bias_icon[majority]} Overall: {majority} ({counts[majority]}/3)"
    else:
        overall = ("➖ Overall: Mixed "
                   f"({counts['Bullish']} Bullish, {counts['Bearish']} Bearish, {counts['Neutral']} Neutral)")
    cap_lines = [
        "📊 GOLD DAILY ANALYSIS",
        f"🕐 {datetime.now(BD):%d %b %Y, %I:%M %p} বাংলাদেশ",
        "",
        overall,
        "",
    ]
    for label, bias, rsi, support, resistance in details:
        cap_lines += [
            f"{tf_icon.get(label, '🕐')} {label} — {bias_icon[bias]} {bias}",
            f"   RSI: {rsi:.1f}",
            f"   Support: {support:.2f} | Resistance: {resistance:.2f}",
            "",
        ]
    cap_lines.append("⚠️ এটা বিশ্লেষণ, BUY/SELL সিগন্যাল নয়। Support/Resistance সাম্প্রতিক ২০টি candle-এর range। Yahoo GC=F futures proxy; spot XAU/USD নয়।")
    caption = chr(10).join(cap_lines)
    send_chart(fig, caption)


def chart_report(command):
    if command == "analysis":
        multi_timeframe_analysis()
        return
    if command == "forecast": data = get_market("1mo", "1h")
    else: data = get_market("5d", "15m")
    row = data.iloc[-2]
    price, e20, e50, rsi, atr = [float(row[k]) for k in ["Close","ema20","ema50","rsi","atr"]]
    if e20 > e50 and price > e20: bias = "Bullish / ঊর্ধ্বমুখী"
    elif e20 < e50 and price < e20: bias = "Bearish / নিম্নমুখী"
    else: bias = "Neutral / Range"
    if command == "forecast":
        caption = ("🥇 GOLD DAILY FORECAST\n" + f"দিকনির্দেশ: {bias}\nদাম: {price:.2f}\nEMA20: {e20:.2f}\nEMA50: {e50:.2f}\nRSI: {rsi:.1f}\n" +
                   f"সময়: {datetime.now(BD):%d %b %Y, %I:%M %p} বাংলাদেশ\nএটি সূচকভিত্তিক সম্ভাব্য bias, নিশ্চিত ভবিষ্যদ্বাণী বা BUY/SELL signal নয়।\n" +
                   "ডেটা Yahoo GC=F futures proxy; spot XAU/USD নয়।")
        tail = data.iloc[-72:]; title = "GOLD DAILY DIRECTIONAL OUTLOOK"
    else:
        caption = ("📊 GOLD M15 MARKET ANALYSIS\n" + f"Bias: {bias}\nPrice: {price:.2f}\nEMA20: {e20:.2f} | EMA50: {e50:.2f}\n" +
                   f"RSI: {rsi:.1f} | ATR(14): {atr:.2f}\nশেষ সম্পূর্ণ M15 candle: {data.index[-2]}\n" +
                   "এটি বিশ্লেষণ, এন্ট্রি সিগন্যাল নয়। ডেটা Yahoo GC=F futures proxy; spot XAU/USD নয়।")
        tail = data.iloc[-80:]; title = "GOLD M15 TECHNICAL ANALYSIS"
    fig, ax = plt.subplots(figsize=(10,5))
    ax.plot(tail.index, tail["Close"], label="Gold futures proxy")
    ax.plot(tail.index, tail["ema20"], label="EMA20")
    ax.plot(tail.index, tail["ema50"], label="EMA50")
    ax.set_title(title); ax.grid(alpha=.25); ax.legend(); fig.autofmt_xdate(); fig.tight_layout()
    send_chart(fig, caption)

def _dat_backtest_line(pair):
    """Honest one-line DAT backtest record for a pair, from dat_backtest.json."""
    data = load_dat_backtest()
    per_pair = data.get("per_pair") or {}
    rec = per_pair.get(pair)
    if rec:
        return (f"DAT ব্যাকটেস্ট ({pair}): {rec.get('total_trades', '?')} ট্রেড, "
                f"{rec.get('total_net_R', '?')}R, উইন রেট {rec.get('win_rate_pct', '?')}%।")
    if pair == "EURUSD":
        return "DAT ব্যাকটেস্ট: EURUSD কখনো ব্যাকটেস্ট করা হয়নি — এর কোনো পারফরম্যান্স তথ্য নেই।"
    # V2.18 Phase 1 close-out: no hardcoded fallback numbers. If the
    # data is missing, say so — never show a stale old result.
    overall = data.get("overall") or {}
    if (overall.get("total_trades") is not None
            and overall.get("total_net_R") is not None):
        return (f"DAT ব্যাকটেস্ট (সব পেয়ার মিলিয়ে): {overall.get('total_trades')} ট্রেড, "
                f"{overall.get('total_net_R')}R।")
    return "DAT ব্যাকটেস্ট (সব পেয়ার মিলিয়ে): তথ্য উপলব্ধ নয়।"


def _dat_text_fallback(command, rec, pair, compact=False):
    """Build the Bengali DAT forecast/analysis text from a check_pair() result dict.

    check_pair() returns h4_trend as -1/0/1, signal as None or a setup dict
    (side/pattern/entry/sl/tp1/tp2/lot/entry_bar), recent_setups as a list of
    such dicts, and diag as a dict of counters. It exposes no explicit S/R
    keys, so the nearest zone is derived from the latest setup's SL — the SL
    sits just beyond the swing extreme (prev high/low + 1 ATR), i.e. at the
    zone the setup traded off.

    compact=True (V2.16.1, all-pairs report): one header line with the pair
    emoji, no repeated timestamp, and no repeated generic disclaimer — the
    caller adds one combined header/footer. The per-pair backtest line stays.
    compact=False is byte-identical to the pre-V2.16.1 single-pair text."""
    bn = PAIR_BN.get(pair, pair)
    title = "ফোরকাস্ট" if command == "forecast" else "অ্যানালাইসিস"
    if compact:
        lines = [f"{PAIR_EMOJI.get(pair, '📊')} {bn} ({pair}) — {title}", ""]
    else:
        lines = [f"📊 {bn} ({pair}) — {title}",
                 f"🕐 {datetime.now(BD):%d %b %Y, %I:%M %p} বাংলাদেশ", ""]
    price = rec.get("last_price")
    if price is not None:
        try:
            lines.append(f"শেষ দাম: {float(price):.2f}")
        except (TypeError, ValueError):
            lines.append(f"শেষ দাম: {price}")
    trend = rec.get("h4_trend")
    trend_txt = {1: "আপ / ঊর্ধ্বমুখী (HH+HL)", -1: "ডাউন / নিম্নমুখী (LH+LL)",
                 0: "সাইডওয়েজ / রেঞ্জ"}.get(trend, str(trend) if trend is not None else None)
    if trend_txt:
        lines.append(f"H4 ট্রেন্ড: {trend_txt}")
    setups = rec.get("recent_setups") or []
    if isinstance(setups, list) and setups and isinstance(setups[-1], dict):
        latest = setups[-1]
        sl = latest.get("sl")
        if sl is not None:
            if latest.get("side") == "BUY":
                lines.append(f"নিকটতম সাপোর্ট জোন: {sl} (সাম্প্রতিক সুইং লো + 1 ATR বাফার)")
            elif latest.get("side") == "SELL":
                lines.append(f"নিকটতম রেজিস্ট্যান্স জোন: {sl} (সাম্প্রতিক সুইং হাই + 1 ATR বাফার)")
    else:
        lines.append("নিকটতম S/R জোন: এই চেকে কোনো সেটআপ পাওয়া যায়নি।")
    signal = rec.get("signal")
    if isinstance(signal, dict):
        side_bn = "বাই (BUY)" if signal.get("side") == "BUY" else "সেল (SELL)"
        lines.append("")
        lines.append(f"📈 DAT সিগন্যাল: {side_bn} — {signal.get('pattern', '')}")
        lines.append(f"Entry: {signal.get('entry')} | SL: {signal.get('sl')} | TP1: {signal.get('tp1')} | TP2: {signal.get('tp2')}")
        if signal.get("lot") is not None:
            lines.append(f"Lot (ডেমো $1000, রিস্ক ১%): {signal.get('lot')}")
    elif signal:
        lines.append(f"DAT সিগন্যাল: {signal}")
    else:
        lines.append("DAT সিগন্যাল: এখন কোনো ফ্রেশ সেটআপ নেই।")
    if isinstance(setups, list) and setups:
        lines.append("")
        lines.append("সাম্প্রতিক সেটআপ:")
        for setup in setups[-3:]:
            if isinstance(setup, dict):
                lines.append(f"• {setup.get('side', '')} {setup.get('pattern', '')} — এন্ট্রি {setup.get('entry')}, "
                            f"স্ট্যাটাস {setup.get('status', '')} ({setup.get('bars_ago', '?')} বার আগে)")
            else:
                lines.append(f"• {setup}")
    diag = rec.get("diag")
    if isinstance(diag, dict) and diag:
        lines.append("")
        lines.append("ডায়াগনস্টিক: " + ", ".join(f"{k} {v}" for k, v in diag.items()))
    elif diag:
        lines.append("")
        lines.append(f"ডায়াগনস্টিক: {diag}")
    lines.append("")
    lines.append("⚠️ " + _dat_backtest_line(pair))
    if not compact:
        lines.append("এই স্ট্র্যাটেজি এখনো প্রমাণিত নয় — এটা BUY/SELL সিগন্যাল নয়, শুধু বিশ্লেষণ।")
    return "\n".join(lines)


def _split_sections(header, sections, footer, limit=4000):
    """Pack header + sections + footer into ≤limit-char messages (Telegram
    allows 4096; 4000 leaves margin), splitting ONLY between sections —
    never mid-pair. A single over-long section is split by lines as a last
    resort, and over-long lines are hard-cut at the limit."""
    divider = "\n\n" + "─" * 24 + "\n\n"
    chunks = []
    current = header
    for section in sections:
        piece = divider + section
        if len(current) + len(piece) <= limit:
            current += piece
            continue
        chunks.append(current)
        current = section
        while len(current) > limit:
            cut = current.rfind("\n", 0, limit)
            if cut <= 0:
                cut = limit
            chunks.append(current[:cut])
            current = current[cut:].lstrip("\n")
    if current:
        chunks.append(current)
    if chunks and len(chunks[-1]) + len("\n\n" + footer) <= limit:
        chunks[-1] += "\n\n" + footer
    else:
        chunks.append(footer)
    return chunks


def dat_all_pairs_report(command):
    """Combined /forecast or /analysis for ALL 7 pairs (manual_pair="" —
    the সবগুলো button and the plain no-pair command). Each pair runs the
    same DAT check as the single-pair path; one pair failing never blocks
    the others — it gets a short error section instead."""
    from bot import send
    title = "ফোরকাস্ট" if command == "forecast" else "অ্যানালাইসিস"
    header = (f"📊 সব পেয়ারের {title}\n"
              f"🕐 {datetime.now(BD):%d %b %Y, %I:%M %p} বাংলাদেশ")
    if _dat_check_pair is None:
        logger.warning("dat_signals unavailable for all-pairs /%s; falling back", command)
        chart_report(command)
        return
    sections = []
    for pair in VALID_PAIRS:
        try:
            rec = _dat_check_pair(pair)
            if not isinstance(rec, dict):
                raise RuntimeError("DAT চেক থেকে ফলাফল পাওয়া যায়নি।")
            sections.append(_dat_text_fallback(command, rec, pair, compact=True))
        except Exception as exc:
            bn = PAIR_BN.get(pair, pair)
            sections.append(f"{PAIR_EMOJI.get(pair, '📊')} {bn} ({pair}) — {title}\n\n"
                            f"⚠️ এই পেয়ারের রিপোর্ট তৈরি করা যায়নি। কারণ: {str(exc)[:200]}")
    footer = "⚠️ এই স্ট্র্যাটেজি এখনো প্রমাণিত নয় — এটা BUY/SELL সিগন্যাল নয়, শুধু বিশ্লেষণ।"
    for chunk in _split_sections(header, sections, footer):
        send(chunk)


def dat_report(command, pair):
    """Pair-aware /forecast and /analysis via the DAT check (dat_signals.py).

    Gold with no pair given never reaches here — run_report sends the
    combined all-pairs DAT report for that case. If dat_signals is missing, gold falls back
    to today's chart; a non-gold pair reports that the DAT check is not
    available yet instead of sending a misleading gold chart."""
    from bot import send
    if _dat_check_pair is None:
        logger.warning("dat_signals unavailable for %s /%s; falling back", pair, command)
        if pair in (None, "XAUUSD"):
            chart_report(command)
            return
        raise RuntimeError(f"DAT চেক মডিউল (dat_signals.py) এখনো পাওয়া যায়নি — {pair} এর রিপোর্ট তৈরি করা যায়নি। পরে আবার চেষ্টা করো।")
    rec = _dat_check_pair(pair)
    if not isinstance(rec, dict):
        raise RuntimeError(f"DAT চেক থেকে {pair} এর ফলাফল পাওয়া যায়নি।")
    send(_dat_text_fallback(command, rec, pair))


def run_report(command, pair=None):
    try:
        canon = normalize_pair(pair)
    except ValueError as exc:
        from bot import send
        send(f"⚠️ /{command}: {exc}")
        return
    try:
        if command == "calendar": calendar_report(pair=canon)
        elif command in ("forecast", "analysis"):
            if canon is None:
                # V2.16.1: no pair = সবগুলো — combined DAT report for all 7
                # pairs. Gold chart only when dat_signals is unavailable.
                if _dat_check_pair is None:
                    chart_report(command)
                else:
                    dat_all_pairs_report(command)
            else:
                dat_report(command, canon)
        elif command == "weekly": weekly_report()
        else: raise ValueError("Unknown report command")
    except Exception as exc:
        from bot import send
        send(f"⚠️ /{command}: রিপোর্ট তৈরি করা যায়নি। কারণ: {str(exc)[:700]}")
        raise

if __name__ == "__main__":
    import sys
    run_report(sys.argv[1] if len(sys.argv) > 1 else "analysis",
               sys.argv[2] if len(sys.argv) > 2 else None)
