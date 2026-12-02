"""Gold/USD macro-news alerts and market status for Telegram.

News impact labels describe likely market relevance, NOT a guaranteed price direction
or a trading signal. Existing calendar, report and market-status entry points are kept.
"""
import hashlib
import html
import json
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pandas as pd
import requests
import yfinance as yf

import state_io  # V2.18 Phase 4 item 1: shared atomic writes
from bot import SYMBOL, send, send_journaled, send_restore_alert
from reports import calendar_report, chart_report, weekly_report

# Existing calendar / automation settings
IMPACTS = {"High"}
CURRENCIES = {"USD"}
WARN_MINUTES = 60
STATUS_EVERY_MIN = 30
MAX_HEADLINES = 4
STATE_FILE = Path("news_state.json")
CAL_URLS = [
    "https://nfs.faireconomy.media/ff_calendar_thisweek.json",
    "https://cdn-nfs.faireconomy.media/ff_calendar_thisweek.json",
]
CALENDAR_CACHE = Path("news_calendar_cache.json")
UTC = timezone.utc
BD = timezone(timedelta(hours=6))

# A mix of official US releases and a tightly-scoped gold/USD headline search.
# If one feed is unavailable, the others continue to work.
NEWS_FEEDS = [
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("US Bureau of Labor Statistics", "https://www.bls.gov/feed/bls_latest.rss"),
    ("Gold / USD market news", (
        "https://news.google.com/rss/search?q="
        "(gold+OR+XAUUSD+OR+bullion+OR+%22gold+prices%22)+"
        "(Fed+OR+inflation+OR+CPI+OR+jobs+OR+Treasury+OR+geopolitical+OR+ETF)"
        "+when:2d&hl=en-US&gl=US&ceid=US:en"
    )),
]
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; GoldMarketNewsBot/1.0)"}
MAX_SEEN = 600
FRESH_MINUTES = 120
RELEVANT_TERMS = (
    "gold", "xau", "bullion", "precious metal", "federal reserve", "fed ",
    "interest rate", "rate cut", "rate hike", "inflation", "consumer price",
    "producer price", "cpi", "ppi", "payroll", "employment", "unemployment",
    "treasury yield", "treasury bond", "us dollar", "dollar index", "dxy",
    "central bank", "gold etf", "gold demand", "gold reserve", "geopolitical",
    "sanction", "war ", "conflict", "safe haven",
)
EXCLUDE_TERMS = (
    "golden globes", "golden boot", "golden state", "gold coin collection",
    "coin collecting", "jewelry design", "gold necklace", "wedding ring",
    "gold medal", "gold mining job",
)

# Pair-aware /news (V2.15): keyword filter per pair, matched against
# title/summary case-insensitively. No pair (or XAUUSD) = today's gold/USD
# news behavior, unchanged. The scheduled auto news in main() is untouched.
PAIR_KEYWORDS = {
    "XAUUSD": ("gold", "xau", "bullion", "fed", "dollar", "dxy", "cpi", "fomc", "powell", "interest rate"),
    "XAGUSD": ("silver", "xag", "gold", "dollar"),
    "WTI": ("oil", "crude", "opec", "inventory", "eia", "gasoline", "hormuz"),
    "BTCUSD": ("bitcoin", "btc", "crypto", "etf"),
    "GBPUSD": ("pound", "sterling", "gbp", "bank of england", "boe", "uk"),
    "USDJPY": ("yen", "jpy", "bank of japan", "boj", "japan"),
    "EURUSD": ("euro", "eur", "ecb", "european central bank", "eurozone"),
}
PAIR_ALIASES = {"GOLD": "XAUUSD", "SILVER": "XAGUSD", "USOIL": "WTI", "OIL": "WTI"}
VALID_PAIRS = tuple(PAIR_KEYWORDS)
PAIR_BN = {"XAUUSD": "সোনা", "XAGUSD": "সিলভার", "WTI": "তেল", "BTCUSD": "বিটকয়েন",
           "GBPUSD": "পাউন্ড", "USDJPY": "ইয়েন", "EURUSD": "ইউরো"}
IMPACT_BN = {"High": "উচ্চ", "Medium": "মাঝারি", "Low": "কম"}


def short_link(url):
    """Long news URL as one short clickable Bengali word (HTML anchor).

    The message must be sent with parse_mode="HTML" for this to render.
    """
    safe = html.escape((url or "").strip(), quote=True)
    return f'<a href="{safe}">মূল প্রতিবেদন</a>'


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


def matches_pair(title, description="", pair=None):
    """True if a headline matches the pair's keywords (case-insensitive).
    No pair / XAUUSD = today's gold/USD relevance check."""
    canon = normalize_pair(pair)
    if canon is None or canon == "XAUUSD":
        return is_relevant(title, description)
    text = f"{title} {description}".lower()
    if any(term in text for term in EXCLUDE_TERMS):
        return False
    return any(term in text for term in PAIR_KEYWORDS[canon])


def pair_news_feed_url(pair):
    """Google News RSS search for a non-gold pair's main keywords."""
    from urllib.parse import quote
    terms = " OR ".join(PAIR_KEYWORDS[pair][:3])
    query = quote(f"({terms}) when:2d")
    return ("https://news.google.com/rss/search?q=" + query + "&hl=en-US&gl=US&ceid=US:en")


def get_pair_headlines(pair=None, limit=5):
    """On-demand /news text for one pair. Reads feeds directly and does NOT
    mark anything seen, so the 10-min auto news is not disturbed.
    Returns the formatted Bengali message string (bot.py sends it)."""
    canon = normalize_pair(pair)
    feeds = list(NEWS_FEEDS)
    if canon is not None and canon != "XAUUSD":
        feeds.append((f"{canon} market news", pair_news_feed_url(canon)))
    items = []
    for source, url in feeds:
        try:
            items.extend(fetch_feed(source, url))
        except Exception as exc:
            print(f"News feed failed ({source}): {exc}")
    bn = PAIR_BN.get(canon, "সোনা") if canon else "সোনা"
    label = f"{bn} ({canon})" if canon else "সোনা / ডলার"
    if not items:
        return f"📰 {label} নিউজ\nএই মুহূর্তে কোনো নিউজ ফিড থেকে খবর পাওয়া যায়নি।"
    seen_links, picked = set(), []
    ordered = sorted(items, key=lambda x: -x["published"].timestamp())
    for item in ordered:
        if not matches_pair(item["title"], item["description"], canon):
            continue
        link = (item["link"] or "").strip()
        if link in seen_links:
            continue
        seen_links.add(link)
        picked.append(item)
        if len(picked) >= limit:
            break
    if not picked:
        return f"📰 {label} নিউজ\nসাম্প্রতিক প্রাসঙ্গিক কোনো শিরোনাম পাওয়া যায়নি।"
    lines = [f"📰 {label} নিউজ — সর্বশেষ {len(picked)}টি\n"]
    for item in picked:
        impact, marker = classify_impact(item["title"], item["description"])
        bn_title = translate_to_bengali(item["title"])
        lines.append(
            f"{marker} {html.escape(bn_title)}\n"
            f"🕒 {bd_time(item['published'])} | উৎস: {html.escape(item['source'])}\n"
            f"🔗 {short_link(item['link'])}\n"
        )
    lines.append("⚠️ শিরোনাম মানেই দামের দিক নয়; এটি BUY/SELL সিগন্যাল নয়।")
    return "\n".join(lines)


def load_state():
    """Tolerant loader (V2.18 Phase 4 item 3) — same recovery as bot.py:
    file -> .bak -> git HEAD -> raise (never an empty state that a
    later save could persist). Unknown keys preserved verbatim."""
    try:
        raw, source = state_io.load_json_recovered(STATE_FILE)
    except RuntimeError as exc:
        print(f"WARNING: news load_state failed, refusing empty state: {exc}")
        send_restore_alert(file=STATE_FILE.name, source="failed",
                           before={"seen": "অজানা"},
                           after={"seen": "ফেরানো যায়নি"})
        raise
    if source == "bak":
        print("WARNING: news_state.json was unreadable; recovered from news_state.json.bak.")
    elif source == "git":
        print("WARNING: news_state.json and .bak were unreadable; recovered from git HEAD.")
    elif source == "missing":
        print("NOTE: news_state.json not found; starting with an empty state.")
    bad = []
    for key in ("pre", "now", "seen", "seen_titles"):
        if key in raw and not isinstance(raw[key], list):
            bad.append(key)
    for key in ("last_status", "last_calendar_date", "last_forecast_date",
                "last_analysis_date", "last_weekly_forecast"):
        if key in raw and not isinstance(raw[key], str):
            bad.append(key)
    state = {
        "pre": [s for s in state_io.pick_list(raw, "pre") if isinstance(s, str)],
        "now": [s for s in state_io.pick_list(raw, "now") if isinstance(s, str)],
        "seen": [s for s in state_io.pick_list(raw, "seen") if isinstance(s, str)],
        "seen_titles": [s for s in state_io.pick_list(raw, "seen_titles") if isinstance(s, str)],
        "last_status": state_io.pick_str(raw, "last_status"),
        "last_calendar_date": state_io.pick_str(raw, "last_calendar_date"),
        "last_forecast_date": state_io.pick_str(raw, "last_forecast_date"),
        "last_analysis_date": state_io.pick_str(raw, "last_analysis_date"),
        "last_weekly_forecast": state_io.pick_str(raw, "last_weekly_forecast"),
    }
    for key in ("pre", "now", "seen", "seen_titles"):
        if len(state[key]) != len(state_io.pick_list(raw, key)):
            bad.append(f"{key}[]")
    for key, value in raw.items():
        if key not in state:
            state[key] = value
    if bad:
        print(f"WARNING: news load_state reset invalid keys to defaults: {', '.join(sorted(set(bad)))}")
    if source in ("bak", "git"):
        # Recovery happened: alert once per run (item 4).
        def _counts(data):
            return {key: len(data.get(key, []))
                    if isinstance(data.get(key), list) else 0
                    for key in ("seen", "pre", "now")}
        send_restore_alert(file=STATE_FILE.name, source=source,
                           before=_counts(raw), after=_counts(state))
    return state


def bd_time(value):
    return value.astimezone(BD).strftime("%d %b, %I:%M %p")


def parse_datetime(value, fallback=None):
    if not value:
        return fallback or datetime.now(UTC)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(str(value))
            return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
        except (TypeError, ValueError, OverflowError):
            return fallback or datetime.now(UTC)


def _event_time(event):
    """Event time for sorting; dateless events sort last (the loop
    skips them anyway)."""
    try:
        return parse_datetime(event["date"])
    except (KeyError, TypeError):
        return datetime.max.replace(tzinfo=UTC)


def get_calendar_alerts(state, now):
    """Keep the original Forex Factory high-impact USD warning behavior.

    Returns ``(alerts, to_mark)`` — alerts are sorted by event time
    (V2.18 Phase 4 item 5), and nothing is marked in *state* here:
    the caller marks + saves only after a successful send
    (send-then-save), via mark_calendar_seen().
    """
    alerts = []
    to_mark = {"pre": [], "now": []}
    events = None
    for url in CAL_URLS:
        try:
            response = requests.get(url, timeout=12, headers=REQUEST_HEADERS)
            response.raise_for_status()
            events = response.json()
            if not isinstance(events, list):
                raise ValueError("Calendar response is not a list")
            # V2.18 Phase 4 item 1: atomic write (was direct write_text).
            state_io.atomic_write_json(
                CALENDAR_CACHE,
                {"fetched_at": now.isoformat(), "events": events},
                indent=None,
            )
            break
        except Exception as exc:
            print(f"Calendar feed failed ({url}): {exc}")

    if events is None:
        try:
            cached = json.loads(CALENDAR_CACHE.read_text(encoding="utf-8"))
            fetched = parse_datetime(cached.get("fetched_at"))
            age = (now - fetched).total_seconds()
            if 0 <= age <= 36 * 3600 and isinstance(cached.get("events"), list):
                events = cached["events"]
                print(f"Using cached calendar ({age / 3600:.1f}h old)")
        except Exception as exc:
            print("Calendar cache unavailable:", exc)

    if events is None:
        print("Calendar unavailable; no calendar alerts this run.")
        return alerts, to_mark

    # V2.18 Phase 4 item 5: sort by event time — the feed order is not
    # guaranteed chronological, so alerts follow the event clock.
    events = sorted(events, key=_event_time)
    for event in events:
        if event.get("country") not in CURRENCIES or event.get("impact") not in IMPACTS:
            continue
        try:
            event_time = parse_datetime(event["date"])
            event_id = hashlib.sha256(
                (event.get("title", "") + event["date"]).encode("utf-8")
            ).hexdigest()[:16]
            minutes = (event_time - now).total_seconds() / 60
            details = (
                f"খবর: {translate_to_bengali(event.get('title', 'গুরুত্বপূর্ণ মার্কিন অর্থনৈতিক তথ্য'))}\n"
                f"সময়: {bd_time(event_time)} (বাংলাদেশ)\n"
                f"সম্ভাব্য ফল: {event.get('forecast') or 'তথ্য নেই'} | "
                f"আগের ফল: {event.get('previous') or 'তথ্য নেই'}"
            )
            if 0 < minutes <= WARN_MINUTES and event_id not in state["pre"]:
                to_mark["pre"].append(event_id)
                alerts.append(
                    f"⏰ গুরুত্বপূর্ণ USD নিউজ আসছে (~{int(minutes)} মিনিট পর)\n"
                    f"{details}\nনিউজের সময় volatility বাড়তে পারে।"
                )
            elif -15 <= minutes <= 0 and event_id not in state["now"]:
                to_mark["now"].append(event_id)
                if event_id not in state["pre"]:
                    to_mark["pre"].append(event_id)
                alerts.append(f"🔔 USD নিউজ প্রকাশিত\n{details}\nস্প্রেড ও volatility লক্ষ্য করো।")
        except (KeyError, TypeError, ValueError):
            continue

    return alerts, to_mark


def mark_calendar_seen(state, to_mark):
    """Record calendar pre/now ids AFTER a successful send (item 5)."""
    for event_id in to_mark.get("pre", []):
        if event_id not in state["pre"]:
            state["pre"].append(event_id)
    for event_id in to_mark.get("now", []):
        if event_id not in state["now"]:
            state["now"].append(event_id)
        if event_id not in state["pre"]:
            state["pre"].append(event_id)
    state["pre"] = state["pre"][-300:]
    state["now"] = state["now"][-300:]


def translate_to_bengali(text):
    """Translate a short source title/snippet; fall back safely to original text.

    The free Google endpoint sometimes refuses a request from a cloud IP,
    so retry once before falling back to the English original.
    """
    text = re.sub(r"\s+", " ", (text or "").strip())
    if not text:
        return ""
    for attempt in range(2):
        try:
            response = requests.get(
                "https://translate.googleapis.com/translate_a/single",
                params={"client": "gtx", "sl": "auto", "tl": "bn", "dt": "t", "q": text[:1100]},
                timeout=12,
                headers=REQUEST_HEADERS,
            )
            response.raise_for_status()
            parts = response.json()[0]
            translated = "".join(part[0] for part in parts if part and part[0])
            return translated.strip() or text
        except Exception as exc:
            print(f"Bengali translation unavailable (attempt {attempt + 1}/2):", exc)
    return text


def clean_html(value):
    value = html.unescape(value or "")
    value = re.sub(r"<script\b[^>]*>.*?</script>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<style\b[^>]*>.*?</style>", " ", value, flags=re.I | re.S)
    value = re.sub(r"<[^>]+>", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def child_text(element, names):
    # Match RSS and Atom tags by local name, including namespaced dc:date/content:encoded.
    wanted = {name.split(":")[-1].lower() for name in names}
    for child in list(element):
        local_name = child.tag.rsplit("}", 1)[-1].split(":")[-1].lower()
        if local_name in wanted:
            value = "".join(child.itertext()).strip()
            if value:
                return value
    return ""


def canonical_url(url):
    try:
        parts = urlsplit(url.strip())
        if not parts.scheme or not parts.netloc:
            return url.strip()
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), "", ""))
    except Exception:
        return (url or "").strip()


def normalize_title(title):
    value = html.unescape(title or "").lower()
    value = re.sub(r"\s+-\s+[^-]{2,45}$", "", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def is_relevant(title, description=""):
    text = f"{title} {description}".lower()
    if any(term in text for term in EXCLUDE_TERMS):
        return False
    return any(term in text for term in RELEVANT_TERMS)


def classify_impact(title, description=""):
    """Classify likely relevance to USD/gold, not the direction of price movement."""
    text = f"{title} {description}".lower()
    high = (
        "federal reserve", "fed rate", "interest rate decision", "rate decision",
        "fomc", "cpi", "consumer price index", "ppi", "nonfarm payroll",
        "payrolls", "unemployment rate", "powell", "rate cut", "rate hike",
        "emergency rate", "us inflation",
    )
    medium = (
        "treasury yield", "10-year yield", "dollar index", "dxy", "gold etf",
        "central bank", "gold reserve", "gold demand", "gold price", "bullion",
        "geopolitical", "sanction", "military conflict", "safe haven",
        "retail sales", "gdp", "jobless claims", "pce",
    )
    if any(term in text for term in high):
        return "High", "🔴"
    if any(term in text for term in medium):
        return "Medium", "🟠"
    return "Low", "🟡"


def market_context(title, description=""):
    """Give conditional context only; never turn a headline into a BUY/SELL call."""
    text = f"{title} {description}".lower()
    if any(k in text for k in ("inflation", "cpi", "ppi", "payroll", "employment", "unemployment", "fed", "fomc", "interest rate", "powell", "pce")):
        return (
            "USD ও মার্কিন বন্ডের ইয়েল্ডের প্রতিক্রিয়া গুরুত্বপূর্ণ। "
            "ইয়েল্ড/ডলার বাড়লে সাধারণত সোনায় চাপ পড়ে; কমলে সোনা সহায়তা পেতে পারে। "
            "প্রকৃত প্রতিক্রিয়া তথ্যের প্রত্যাশার তুলনায় ফলাফলের ওপর নির্ভর করবে।"
        )
    if any(k in text for k in ("treasury", "yield", "dollar index", "dxy", "us dollar")):
        return (
            "ডলার ও Treasury yield-এর দিক দেখো। সাধারণত ডলার বা ইয়েল্ড শক্তিশালী হলে "
            "সোনায় চাপ এবং দুর্বল হলে সোনায় সহায়তা দেখা যেতে পারে।"
        )
    if any(k in text for k in ("war", "conflict", "attack", "geopolitical", "sanction", "safe haven")):
        return (
            "ভূরাজনৈতিক ঝুঁকি বাড়লে নিরাপদ সম্পদ হিসেবে সোনার চাহিদা বাড়তে পারে; "
            "তবে ডলার ও ইয়েল্ডের বিপরীত প্রতিক্রিয়ায় দাম কমতেও পারে।"
        )
    if any(k in text for k in ("central bank", "gold reserve", "gold demand", "gold etf", "bullion")):
        return (
            "কেন্দ্রীয় ব্যাংক/ETF-এর কেনাবেচা ও বিনিয়োগ চাহিদা সোনার বাজারে প্রভাব ফেলতে পারে। "
            "খবরটির পরিমাণ ও বাজারের প্রত্যাশা যাচাই করা জরুরি।"
        )
    return "খবরটি সোনার বাজারের সঙ্গে সম্পর্কিত, তবে শুধু এই শিরোনাম থেকে দামের দিক নিশ্চিত করা যায় না।"


def fetch_feed(source, url):
    response = requests.get(url, timeout=18, headers=REQUEST_HEADERS)
    response.raise_for_status()
    root = ET.fromstring(response.content)
    entries = root.findall(".//item")
    if not entries:
        entries = [node for node in root.iter() if node.tag.rsplit("}", 1)[-1].lower() == "entry"]
    results = []
    for entry in entries:
        title = clean_html(child_text(entry, ["title"]))
        link = child_text(entry, ["link"])
        if not link:
            for node in list(entry):
                if node.tag.rsplit("}", 1)[-1].lower() == "link":
                    link = node.attrib.get("href", "")
                    if link:
                        break
        description = clean_html(child_text(entry, ["description", "summary", "content:encoded", "content"]))
        published = child_text(entry, ["pubDate", "published", "updated", "dc:date"])
        if title and link:
            results.append({
                "title": title,
                "link": link.strip(),
                "description": description,
                "published": parse_datetime(published),
                "source": source,
            })
    return results


FUZZY_TITLE_THRESHOLD = 0.95  # V2.18 Phase 4 item 5 (was 0.88): 0.88
# wrongly dropped distinct stories — e.g. "CPI cooling in November" vs
# "CPI cooling in October" (0.925), "one cut" vs "two cuts" (0.948).

_NUMBER_WORDS = {"one": "1", "two": "2", "three": "3", "four": "4",
                 "five": "5", "six": "6", "seven": "7", "eight": "8",
                 "nine": "9", "ten": "10", "first": "1", "second": "2",
                 "third": "3"}


def _title_numbers(norm_title):
    """Numbers in a normalized title — the payload of economic news.

    Adjacent digit tokens are joined ("3 700" -> "3700", so "$3,700"
    matches "$3700"), and number words are mapped ("one" -> "1").
    Two titles with different numbers are different stories, however
    similar the words are.
    """
    nums = []
    run = []
    for tok in (norm_title or "").split():
        if tok.isdigit():
            run.append(tok)
        else:
            if run:
                nums.append("".join(run))
                run = []
            if tok in _NUMBER_WORDS:
                nums.append(_NUMBER_WORDS[tok])
    if run:
        nums.append("".join(run))
    return tuple(sorted(nums))


def already_seen(item, state):
    link = canonical_url(item["link"])
    title = normalize_title(item["title"])
    identity = hashlib.sha256((link or title).encode("utf-8")).hexdigest()[:20]
    if identity in state["seen"]:
        return True
    # Catch syndicated copies with slightly different punctuation/source suffixes.
    # But only when the numbers agree: CPI 3.1% vs 3.2%, "one cut" vs
    # "two cuts" and 0.5% vs 0.6% are distinct stories, not duplicates.
    item_numbers = _title_numbers(title)
    for old in state["seen_titles"][-160:]:
        if title and SequenceMatcher(None, title, old).ratio() >= FUZZY_TITLE_THRESHOLD \
                and _title_numbers(old) == item_numbers:
            return True
    return False


def get_headline_alerts(state, now, pair=None):
    """Auto headline alerts. pair=None = today's gold/USD behavior (the
    scheduled runs call it with no pair, unchanged). A pair filters alerts
    to that pair's keywords instead.

    Returns ``(alerts, to_mark)``. Alerts are newest first (V2.18 Phase
    4 item 5: items are sorted by published time, newest at the top, and
    the first MAX_HEADLINES of the fresh candidates are alerted).
    Nothing is marked in *state* here: the caller marks + saves only
    after a successful send (send-then-save), via mark_headlines_seen().
    *to_mark* holds exactly the alerted items plus old / first-run
    items that must never be replayed — fresh candidates beyond
    MAX_HEADLINES are NOT in it, so the next run can still alert them.
    """
    alerts = []
    items = []
    for source, url in NEWS_FEEDS:
        try:
            batch = fetch_feed(source, url)
            items.extend(batch)
            print(f"News feed OK: {source} ({len(batch)} items)")
        except Exception as exc:
            print(f"News feed failed ({source}): {exc}")

    if not items:
        print("No news feeds returned items.")
        return alerts, []

    # New installations should not flood Telegram with old headlines on first run.
    first_run = not state["seen"] and not state["seen_titles"]
    candidates = []
    to_mark = []
    unique_links = set()
    for item in sorted(items, key=lambda x: x["published"], reverse=True):
        title = item["title"]
        desc = item["description"]
        if not matches_pair(title, desc, pair):
            continue
        link_key = canonical_url(item["link"])
        if link_key in unique_links:
            continue
        unique_links.add(link_key)
        if already_seen(item, state):
            continue
        age = now - item["published"]
        if not first_run and timedelta(0) <= age <= timedelta(minutes=FRESH_MINUTES):
            candidates.append(item)
        else:
            # Old items (or first-run flood guard): never alerted, but
            # remember them so they are not replayed next run.
            to_mark.append(item)

    sent_items = candidates[:MAX_HEADLINES]
    to_mark = sent_items + to_mark
    for item in sent_items:
        title = item["title"]
        description = item["description"]
        impact, marker = classify_impact(title, description)
        bn_title = translate_to_bengali(title)
        # RSS summary is translated as a short factual excerpt, not invented article content.
        excerpt = description[:700].strip()
        bn_summary = translate_to_bengali(excerpt) if excerpt else (
            "প্রকাশিত শিরোনাম অনুযায়ী: " + bn_title
        )
        message = (
            f"{marker} {IMPACT_BN.get(impact, impact)} প্রভাব — সোনা / ডলার নিউজ\n"
            f"📰 {html.escape(bn_title)}\n\n"
            f"📝 বাংলা সারাংশ:\n{html.escape(bn_summary)}\n\n"
            f"📊 USD / XAUUSD প্রভাব:\n{market_context(title, description)}\n\n"
            f"🕒 {bd_time(item['published'])} (বাংলাদেশ)\n"
            f"উৎস: {html.escape(item['source'])}\n"
            f"🔗 {short_link(item['link'])}\n\n"
            "⚠️ প্রভাব মানে সম্ভাব্য বাজার-গুরুত্ব; এটি BUY/SELL সিগন্যাল নয়।"
        )
        alerts.append(message)
    return alerts, to_mark


def _headline_identity(item):
    link_key = canonical_url(item["link"])
    return hashlib.sha256(
        (link_key or normalize_title(item["title"])).encode("utf-8")
    ).hexdigest()[:20]


def mark_headlines_seen(state, items):
    """Record headline items as seen AFTER a successful send (item 5).
    Idempotent: an identity already in seen is not added twice."""
    for item in items:
        identity = _headline_identity(item)
        if identity not in state["seen"]:
            state["seen"].append(identity)
            state["seen_titles"].append(normalize_title(item["title"]))
    state["seen"] = state["seen"][-MAX_SEEN:]
    state["seen_titles"] = state["seen_titles"][-160:]


def market_status():
    frame = yf.download(
        SYMBOL, period="5d", interval="15m", progress=False,
        auto_adjust=False, threads=False, timeout=30)
    if frame is None or frame.empty:
        raise RuntimeError("No gold price data available")
    if isinstance(frame.columns, pd.MultiIndex):
        frame.columns = frame.columns.get_level_values(0)
    frame = frame.dropna().copy()
    if len(frame) < 55:
        raise RuntimeError("Not enough candles for gold status")

    close = frame["Close"]
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean()
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi_series = 100 - 100 / (1 + gain / loss.replace(0, float("nan")))

    daily = yf.download(
        SYMBOL, period="10d", interval="1d", progress=False,
        auto_adjust=False, threads=False, timeout=30)
    if daily is None or daily.empty:
        raise RuntimeError("No daily gold data available")
    if isinstance(daily.columns, pd.MultiIndex):
        daily.columns = daily.columns.get_level_values(0)
    daily_close = daily["Close"].dropna()
    completed = -2
    candle_time = pd.Timestamp(frame.index[completed])
    candle_time = candle_time.tz_localize("UTC") if candle_time.tzinfo is None else candle_time.tz_convert("UTC")
    candle_age = (pd.Timestamp.now(tz="UTC") - candle_time).total_seconds()
    if candle_age > 1800 or candle_age < -60:
        raise RuntimeError(f"Completed M15 candle stale: {candle_age:.0f}s")
    price = float(close.iloc[completed])
    previous_close = float(daily_close.iloc[-2]) if len(daily_close) >= 2 else float("nan")
    change = (price / previous_close - 1) * 100 if pd.notna(previous_close) else 0.0
    rsi = float(rsi_series.iloc[completed])
    trend = "ঊর্ধ্বমুখী 📈" if ema20.iloc[completed] > ema50.iloc[completed] else "নিম্নমুখী 📉"
    condition = "দাম অতিরিক্ত বেড়েছে" if rsi >= 70 else "দাম অতিরিক্ত নেমেছে" if rsi <= 30 else "স্বাভাবিক অবস্থায়"
    return (
        f"🥇 GOLD MARKET STATUS\nদাম: {price:.2f} ({change:+.2f}% daily)\n"
        f"M15 trend: {trend}\nRSI: {rsi:.1f} ({condition})\n"
        f"শেষ সম্পূর্ণ M15 candle: {candle_time.isoformat()}\n"
        "দাম Yahoo GC=F futures proxy; spot XAU/USD নয়; delayed হতে পারে।"
    )


def news_batch_key(headline_alerts):
    """Stable dedup key for one headline-alert batch (Phase 4 item 2)."""
    return "news:" + hashlib.sha256(
        "\n".join(headline_alerts).encode("utf-8")).hexdigest()[:16]


def main():
    now = datetime.now(UTC)
    state = load_state()
    # V2.18 Phase 4 item 5: compute first, mark + save only after delivery.
    cal_alerts, cal_to_mark = get_calendar_alerts(state, now)
    headline_alerts, hl_to_mark = get_headline_alerts(state, now)
    messages = list(cal_alerts)
    bd_now = now.astimezone(BD)
    today = bd_now.strftime("%Y-%m-%d")
    week_key = bd_now.strftime("%G-W%V")

    if state["last_calendar_date"] != today:
        try:
            calendar_report()
            state["last_calendar_date"] = today
        except Exception as exc:
            print("Daily calendar image failed:", exc)

    # Keep the existing 06:00 Bangladesh-time report schedule unchanged.
    if bd_now.hour == 6 and bd_now.minute < 10:
        if state["last_forecast_date"] != today:
            try:
                chart_report("forecast")
                state["last_forecast_date"] = today
            except Exception as exc:
                print("Daily forecast image failed:", exc)
        if state["last_analysis_date"] != today:
            try:
                chart_report("analysis")
                state["last_analysis_date"] = today
            except Exception as exc:
                print("Daily analysis image failed:", exc)

    if bd_now.weekday() == 6 and bd_now.hour == 6 and bd_now.minute < 10 and state["last_weekly_forecast"] != week_key:
        try:
            weekly_report()
            state["last_weekly_forecast"] = week_key
        except Exception as exc:
            print("Weekly forecast image failed:", exc)

    status_due = True
    if state["last_status"]:
        try:
            last = datetime.fromisoformat(state["last_status"])
            status_due = (now - last).total_seconds() >= STATUS_EVERY_MIN * 60
        except ValueError:
            status_due = True

    if messages or headline_alerts or status_due:
        try:
            messages.append(market_status())
            state["last_status"] = now.isoformat()
        except Exception as exc:
            print("Market status unavailable:", exc)

    # V2.18 Phase 4 item 5: send-then-save. A failed send (or a crash
    # before the save) leaves the state unmarked, so the next run
    # retries instead of losing the news. The messages save also
    # persists the daily-report dates set above.
    if messages:
        try:
            send("\n\n".join(messages))
        except Exception:
            print("News messages send failed; will retry next run.")
            raise
        mark_calendar_seen(state, cal_to_mark)
        state_io.atomic_write_json(STATE_FILE, state)
    if headline_alerts:
        # Headline alerts carry an HTML link (one short "মূল প্রতিবেদন" word).
        # V2.18 Phase 4 item 2: journaled — same batch is never sent twice.
        # Marking after the call (even when the journal suppresses a
        # re-send) lets the state catch up after a crash.
        try:
            send_journaled("news", news_batch_key(headline_alerts),
                           "\n\n".join(headline_alerts), parse_mode="HTML")
        except Exception:
            print("Headline alerts send failed; will retry next run.")
            raise
        mark_headlines_seen(state, hl_to_mark)
        state_io.atomic_write_json(STATE_FILE, state)
    elif not messages:
        # Nothing to send this run: still persist flood-guard marks and
        # any date updates, so they are not replayed.
        state_io.atomic_write_json(STATE_FILE, state)
    all_messages = messages + headline_alerts
    print("\n\n".join(all_messages) if all_messages else "Nothing new to send.")


if __name__ == "__main__":
    main()
