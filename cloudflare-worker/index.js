// Phase 5 item 3: every outbound fetch carries a timeout. A hung upstream
// (Telegram, Yahoo, gold-api, GitHub) used to hang the worker with no limit;
// now each call aborts after its budget.
const FETCH_TIMEOUT_MS = { telegram: 10000, market: 10000, github: 15000 };

async function fetchWithTimeout(url, options, ms) {
  return fetch(url, { ...options, signal: AbortSignal.timeout(ms) });
}

async function telegramSend(env, chatId, text) {
  const response = await fetchWithTimeout(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true })
  }, FETCH_TIMEOUT_MS.telegram);
  if (!response.ok) throw new Error("Telegram sendMessage failed");
}

async function telegramSendKeyboard(env, chatId, text, replyMarkup) {
  const response = await fetchWithTimeout(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true, reply_markup: replyMarkup })
  }, FETCH_TIMEOUT_MS.telegram);
  if (!response.ok) throw new Error("Telegram sendMessage failed");
}

// V2.16: answer a callback query (clears the loading spinner). Best effort —
// never throws, so a failed answer cannot break the rest of the handling.
async function telegramAnswerCallback(env, callbackQueryId, text) {
  try {
    await fetchWithTimeout(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/answerCallbackQuery`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ callback_query_id: callbackQueryId, ...(text ? { text } : {}) })
    }, FETCH_TIMEOUT_MS.telegram);
  } catch (e) {
    console.log("answerCallbackQuery failed:", e);
  }
}

async function telegramEdit(env, chatId, messageId, text) {
  const response = await fetchWithTimeout(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/editMessageText`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, message_id: messageId, text, disable_web_page_preview: true })
  }, FETCH_TIMEOUT_MS.telegram);
  if (!response.ok) throw new Error("Telegram editMessageText failed");
}

// Edit the picker message; if the edit fails (message deleted/expired),
// fall back to sending a new message so the user still gets the result.
async function editOrSend(env, chatId, messageId, text) {
  try {
    await telegramEdit(env, chatId, messageId, text);
  } catch (e) {
    console.log("editMessageText failed, sending new message:", e);
    await telegramSend(env, chatId, text);
  }
}

// Pair handling (V2.15): all commands accept an optional pair argument,
// e.g. /price BTCUSD, /forecast EURUSD, /signal XAUUSD. Case-insensitive.
// V2.16: no pair = show the inline-keyboard pair picker instead of gold.
const PAIRS = {
  XAUUSD: { bn: "সোনা", emoji: "🥇", title: "GOLD PRICE", spotLabel: "স্পট (XAU/USD)" },
  XAGUSD: { bn: "সিলভার", emoji: "🥈", title: "SILVER PRICE", spotLabel: "স্পট (XAG/USD)" },
  WTI:    { bn: "তেল", emoji: "🛢️", title: "OIL PRICE", spotLabel: "তেল (WTI/USD)" },
  BTCUSD: { bn: "বিটকয়েন", emoji: "₿", title: "BITCOIN PRICE", spotLabel: "দাম (BTC/USD)" },
  GBPUSD: { bn: "পাউন্ড", emoji: "💷", title: "POUND PRICE", spotLabel: "দাম (GBP/USD)" },
  USDJPY: { bn: "ইয়েন", emoji: "💴", title: "YEN PRICE", spotLabel: "দাম (USD/JPY)" },
  EURUSD: { bn: "ইউরো", emoji: "💶", title: "EURO PRICE", spotLabel: "দাম (EUR/USD)" }
};
const PAIR_ALIASES = { GOLD: "XAUUSD", SILVER: "XAGUSD", USOIL: "WTI", OIL: "WTI" };
// Yahoo Finance chart tickers for the fast /price path (gold/silver use
// gold-api.com spot + Yahoo futures instead; see the price handler).
const YAHOO_TICKER = { WTI: "CL=F", BTCUSD: "BTC-USD", GBPUSD: "GBPUSD=X", USDJPY: "USDJPY=X", EURUSD: "EURUSD=X" };
const PRICE_DECIMALS = { WTI: 2, BTCUSD: 2, GBPUSD: 4, USDJPY: 3, EURUSD: 4 };

// V2.16: picker labels + keyboard. callback_data is `command:PAIR`
// (e.g. price:BTCUSD) or `command:ALL` — always well under Telegram's
// 64-byte callback_data limit.
const COMMAND_LABELS = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "নিউজ", performance: "পারফরম্যান্স", calendar: "ক্যালেন্ডার", forecast: "ফোরকাস্ট", analysis: "অ্যানালাইসিস" };
const PICKER_COMMANDS = ["signal", "price", "news", "performance", "calendar", "forecast", "analysis"];

function pairKeyboard(command) {
  const keys = Object.keys(PAIRS);
  const rows = [];
  for (let i = 0; i < keys.length; i += 2) {
    rows.push(keys.slice(i, i + 2).map(p => ({ text: `${PAIRS[p].emoji} ${PAIRS[p].bn}`, callback_data: `${command}:${p}` })));
  }
  rows.push([{ text: "📋 সবগুলো", callback_data: `${command}:ALL` }]);
  return { inline_keyboard: rows };
}

function normalizePair(raw) {
  if (!raw) return null;
  const up = String(raw).trim().toUpperCase();
  if (PAIRS[up]) return up;
  return PAIR_ALIASES[up] || null;
}

function validPairsText() {
  return "বৈধ পেয়ার: XAUUSD (সোনা), XAGUSD (সিলভার), WTI (তেল), BTCUSD (বিটকয়েন), GBPUSD (পাউন্ড), USDJPY (ইয়েন), EURUSD (ইউরো)";
}

function dhakaStamp() {
  return new Intl.DateTimeFormat("en-GB", {
    timeZone: "Asia/Dhaka", day: "2-digit", month: "short",
    hour: "numeric", minute: "2-digit", hour12: true
  }).format(new Date());
}

async function yahooMeta(ticker) {
  const res = await fetchWithTimeout(`https://query1.finance.yahoo.com/v8/finance/chart/${ticker}?range=5d&interval=1d`, {
    headers: { "user-agent": "Mozilla/5.0" }
  }, FETCH_TIMEOUT_MS.market);
  if (!res.ok) return null;
  const data = await res.json().catch(() => null);
  const meta = data && data.chart && data.chart.result && data.chart.result[0] && data.chart.result[0].meta;
  if (meta && typeof meta.regularMarketPrice === "number") {
    return { price: meta.regularMarketPrice, prevClose: meta.chartPreviousClose || meta.previousClose || null };
  }
  return null;
}

// V2.16: core price data for one pair, shared by the typed /price path,
// the picker callback path and the সবগুলো view. Returns one of:
//   { header, compact, lines, footer } — success (compact = one short line
//     for the সবগুলো view; lines = full detail lines for the single view)
//   { text } — gold fast path failed completely (ready-to-send error text)
//   { dispatch: true } — non-gold fast path failed; use GitHub dispatch
async function priceCore(pair) {
  if (pair === "XAUUSD" || pair === "XAGUSD") {
    const isGold = pair === "XAUUSD";
    const sym = isGold ? "XAU" : "XAG";
    const futTicker = isGold ? "GC=F" : "SI=F";
    const info = PAIRS[pair];
    const [spotRes, futRes] = await Promise.all([
      fetchWithTimeout(`https://api.gold-api.com/price/${sym}`, { headers: { accept: "application/json" } }, FETCH_TIMEOUT_MS.market),
      fetchWithTimeout(`https://query1.finance.yahoo.com/v8/finance/chart/${futTicker}?range=5d&interval=1d`, { headers: { "user-agent": "Mozilla/5.0" } }, FETCH_TIMEOUT_MS.market)
    ]);
    let spot = null;
    if (spotRes.ok) {
      const s = await spotRes.json().catch(() => null);
      if (s && typeof s.price === "number") spot = s.price;
    }
    let fut = null, prevClose = null;
    if (futRes.ok) {
      const f = await futRes.json().catch(() => null);
      const meta = f && f.chart && f.chart.result && f.chart.result[0] && f.chart.result[0].meta;
      if (meta && typeof meta.regularMarketPrice === "number") {
        fut = meta.regularMarketPrice;
        prevClose = meta.chartPreviousClose || meta.previousClose || null;
      }
    }
    if (spot === null && fut === null) {
      if (isGold) return { text: `${info.emoji} ${info.title}\nলাইভ দাম পাওয়া যায়নি — স্পট ও Yahoo ফিড দুটোই চেক করো।` };
      // Silver fast path failed — fall back to the GitHub dispatch path.
      return { dispatch: true };
    }
    const lines = [];
    if (spot !== null) lines.push(`${info.spotLabel}: ${spot.toFixed(2)}`);
    else lines.push("স্পট পাওয়া যায়নি — ফিউচার দেখানো হচ্ছে।");
    if (fut !== null) lines.push(`ফিউচার (${futTicker}): ${fut.toFixed(2)}`);
    if (fut !== null && prevClose) lines.push(`গতকালের ক্লোজ থেকে (ফিউচার): ${((fut / prevClose - 1) * 100).toFixed(2)}%`);
    const compactParts = [];
    if (spot !== null) compactParts.push(`স্পট ${spot.toFixed(2)}`);
    if (fut !== null) compactParts.push(`ফিউচার ${fut.toFixed(2)}`);
    return { header: `${info.emoji} ${info.title}`, compact: compactParts.join(" · "), lines, footer: "স্পট = MT5-এর দাম; ফিউচার সাধারণত স্পটের চেয়ে একটু বেশি থাকে।" };
  }

  // WTI, BTCUSD, GBPUSD, USDJPY, EURUSD: Yahoo Finance chart API.
  const info = PAIRS[pair];
  const quote = await yahooMeta(YAHOO_TICKER[pair]);
  if (!quote) return { dispatch: true };
  const lines = [`${info.spotLabel}: ${quote.price.toFixed(PRICE_DECIMALS[pair])}`];
  let compact = quote.price.toFixed(PRICE_DECIMALS[pair]);
  if (quote.prevClose) {
    const pct = ((quote.price / quote.prevClose - 1) * 100).toFixed(2);
    lines.push(`গতকালের ক্লোজ থেকে: ${pct}%`);
    compact += ` (${pct}%)`;
  }
  return { header: `${info.emoji} ${info.title}`, compact, lines, footer: "দাম Yahoo Finance থেকে; MT5-এর দামের সঙ্গে সামান্য পার্থক্য থাকতে পারে।" };
}

// Full single-pair price message (identical text to the pre-V2.16 /price
// reply). Returns { text } or { dispatch: true } when the GitHub fallback
// must be used. Never throws for fetch failures.
async function buildPriceText(pair) {
  try {
    const res = await priceCore(pair);
    if (res.dispatch) return { dispatch: true };
    if (res.text) return { text: res.text };
    const stamp = dhakaStamp();
    return { text: [`${res.header} — ${stamp} (বাংলাদেশ)`, ...res.lines, res.footer].join("\n") };
  } catch (e) {
    console.log("Direct /price failed:", e);
    if (pair === "XAUUSD") {
      return { text: "🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — একটু পরে আবার চেষ্টা করো।" };
    }
    // Non-gold pair: fall back to the GitHub dispatch path.
    return { dispatch: true };
  }
}

// সবগুলো view: one compact line per pair, best effort (a failed pair just
// shows পাওয়া যায়নি; no GitHub dispatch from here).
async function buildAllPricesText() {
  const stamp = dhakaStamp();
  const pairs = Object.keys(PAIRS);
  const results = await Promise.all(pairs.map(p => priceCore(p).then(
    r => ({ ok: true, ...r }),
    () => ({ ok: false })
  )));
  const lines = [`📊 সব পেয়ারের দাম — ${stamp} (বাংলাদেশ)`];
  pairs.forEach((p, i) => {
    const info = PAIRS[p];
    const r = results[i];
    if (!r.ok || r.dispatch || r.text) lines.push(`${info.emoji} ${info.bn}: পাওয়া যায়নি`);
    else lines.push(`${info.emoji} ${info.bn}: ${r.compact}`);
  });
  lines.push("স্পট = MT5-এর দাম; অন্যান্য দাম Yahoo Finance থেকে।");
  return lines.join("\n");
}

// POST a manual-command dispatch to signal.yml. manual_pair is the
// canonical pair when the user gave one, else "" (gold default).
// Returns true on success. opts.quiet suppresses the worker's own
// confirmation/error messages (the picker flow confirms via the edited
// message instead); the typed-command path keeps the messages.
async function dispatchToGitHub(env, chatId, command, pair, opts = {}) {
  const apiUrl = "https://api.github.com/repos/toukir1253/greatgoldnews/actions/workflows/signal.yml/dispatches";
  const gh = await fetchWithTimeout(apiUrl, {
    method: "POST",
    headers: {
      "accept": "application/vnd.github+json",
      "authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "x-github-api-version": "2022-11-28",
      "content-type": "application/json",
      "user-agent": "greatnews-signal-worker"
    },
    body: JSON.stringify({ ref: "main", inputs: { manual_command: command, manual_signal: command === "signal" ? "true" : "false", manual_chat_id: chatId, manual_pair: pair || "" } })
  }, FETCH_TIMEOUT_MS.github);

  if (!gh.ok) {
    const detail = await gh.text().catch(() => "");
    console.log("GitHub dispatch failed:", gh.status, detail.slice(0, 500));
    if (!opts.quiet) await telegramSend(env, chatId, "⚠️ অনুরোধ চালু করা যায়নি। GitHub token, workflow permission বা Actions সেটিং পরীক্ষা করতে হবে।");
    return false;
  }

  const goldLabels = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "সর্বশেষ নিউজ", performance: "পারফরম্যান্স", calendar: "ইকোনমিক ক্যালেন্ডার", forecast: "গোল্ড ফোরকাস্ট", analysis: "মার্কেট অ্যানালাইসিস" };
  const baseLabels = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "নিউজ", performance: "পারফরম্যান্স", calendar: "ইকোনমিক ক্যালেন্ডার", forecast: "ফোরকাস্ট", analysis: "অ্যানালাইসিস" };
  let label;
  if (!pair || pair === "XAUUSD") label = goldLabels[command];
  else label = `${PAIRS[pair].bn} ${baseLabels[command]}`;
  if (!opts.quiet) await telegramSend(env, chatId, `✅ ${label} অনুরোধ পেয়েছি। তৈরি হচ্ছে...`);
  return true;
}

const DISPATCH_FAILED_TEXT = "⚠️ অনুরোধ চালু করা যায়নি। GitHub token, workflow permission বা Actions সেটিং পরীক্ষা করতে হবে।";

// V2.16: handle an inline-keyboard button tap (callback_query). The spinner
// is answered first; then the command runs for the chosen pair and the
// picker message is edited with the result (price) or a checking notice
// (other commands — the result arrives as a separate bot message, as today).
async function handleCallback(env, callback) {
  const cqId = callback.id;
  const msg = callback.message;
  const chatId = msg && msg.chat ? String(msg.chat.id) : null;
  const messageId = msg ? msg.message_id : null;
  const data = String(callback.data || "");
  const m = data.match(/^([a-z]+):([A-Z]+)$/);

  // Same access rule as typed commands: private chat, allowed chat id.
  const allowedIds = String(env.OWNER_CHAT_ID || "").split(",").map(s => s.trim()).filter(Boolean);
  if (!chatId || !messageId || !msg || msg.chat.type !== "private" || !allowedIds.length || !allowedIds.includes(chatId)) {
    await telegramAnswerCallback(env, cqId);
    return true;
  }

  if (!m || !PICKER_COMMANDS.includes(m[1]) || (m[2] !== "ALL" && !PAIRS[m[2]])) {
    await telegramAnswerCallback(env, cqId, "❌ এই বাটনটা আর কাজ করছে না");
    await editOrSend(env, chatId, messageId, "❌ এই বাটনটা আর কাজ করছে না — কমান্ডটা আবার লিখো (যেমন /price)।");
    return true;
  }
  const command = m[1];
  const pairArg = m[2];
  const pair = pairArg === "ALL" ? "ALL" : pairArg;
  await telegramAnswerCallback(env, cqId);

  if (command === "price") {
    if (pair === "ALL") {
      const text = await buildAllPricesText();
      await editOrSend(env, chatId, messageId, text);
      return true;
    }
    const res = await buildPriceText(pair);
    if (res.dispatch) {
      await editOrSend(env, chatId, messageId, `⏳ ${PAIRS[pair].bn} দাম চেক করছি, একটু অপেক্ষা করো…`);
      const ok = await dispatchToGitHub(env, chatId, "price", pair, { quiet: true });
      if (!ok) await editOrSend(env, chatId, messageId, DISPATCH_FAILED_TEXT);
      return ok;
    }
    await editOrSend(env, chatId, messageId, res.text);
    return true;
  }

  // signal / news / performance / calendar / forecast / analysis: dispatch
  // to GitHub; the result arrives as a separate bot message, as today.
  // ALL = "" (the command's default: signal checks all pairs via main(),
  // news/performance/calendar give the general report, forecast/analysis
  // give the gold chart).
  const pairName = pair === "ALL" ? "সবগুলো" : PAIRS[pair].bn;
  await editOrSend(env, chatId, messageId, `⏳ ${pairName} ${COMMAND_LABELS[command]} চেক করছি, একটু অপেক্ষা করো…`);
  const ok = await dispatchToGitHub(env, chatId, command, pair === "ALL" ? "" : pair, { quiet: true });
  if (!ok) await editOrSend(env, chatId, messageId, DISPATCH_FAILED_TEXT);
  return ok;
}

// Phase 5 item 6: atomic deduplication via a Durable Object.
//
// Why a Durable Object and NOT Cloudflare KV get-then-put: KV is
// distributed and eventually consistent, so two concurrent get-then-put
// sequences can both read "absent" and both process the same update.
// A Durable Object runs one request at a time (input-gate serialization)
// with strongly consistent storage, so the check-then-put in fetch()
// below cannot interleave: the first claim wins, the second sees the
// key. That is the atomicity the dedup needs. One object
// (idFromName("dedup")) holds every key. Free tier: SQLite-backed DOs
// are included in Workers Free (100k requests/day); this bot sees a
// few dozen updates a day. D1 was considered as the alternative (a
// single INSERT is atomic there too) but the DO's single-writer
// serialization is the more direct guarantee and it lives in this
// same script, so it deploys in one step.
//
// Dedup keys: "update:<update_id>" for messages, "callback:<id>" for
// button taps. Entries older than 24h are dropped on each claim, so a
// (very late) retry after a day is processed again — Telegram retries
// happen within minutes, never after a day.
//
// Fail-closed: any storage error (or a claim timeout) means the update
// is NOT processed at all (HTTP 500, so Telegram retries later).
// A claim is released again only when processing definitively failed
// (GitHub dispatch failed / exception), so a Telegram retry can run it;
// a claim that succeeded and was processed is never released.
// Phase 1 A+C: two-phase claim (claim: with TTL + done: 24h) + orphan-recovered
// alert log + bounded duplicate-drop log. Boundary rules live in
// ttl-boundary-semantics.md (claim stale iff age >= TTL; done/legacy
// duplicate iff age < 24h — exactly 24h is still a duplicate, as before).
const CLAIM_TTL_MS_DEFAULT = 600000; // Cheji decision: 10 minutes.
const DONE_WINDOW_MS = 24 * 60 * 60 * 1000;
const DROP_LOG_KEY = "drop_log_v1";
const ALERT_LOG_KEY = "alert_log_v1";
const DROP_LOG_MAX = 100;
const ALERT_LOG_MAX = 100;

export class Dedup {
  constructor(ctx) {
    this.ctx = ctx;
  }

  async _readLog(key) {
    try {
      const raw = await this.ctx.storage.get(key);
      if (typeof raw !== "string") return [];
      const arr = JSON.parse(raw);
      return Array.isArray(arr) ? arr : [];
    } catch {
      return [];
    }
  }

  async _writeLog(key, entries) {
    await this.ctx.storage.put(key, JSON.stringify(entries));
  }

  // Best-effort observability: a log-write failure must never change the
  // dedup decision (200 vs 500). Only the sweep stays fail-closed, as before.
  async _recordDrop(key, firstTs) {
    try {
      const log = await this._readLog(DROP_LOG_KEY);
      const existing = log.find((e) => e && e.key === key);
      if (existing) existing.drops = (existing.drops || 0) + 1;
      else log.push({ key, first: firstTs, drops: 1 });
      while (log.length > DROP_LOG_MAX) log.shift();
      await this._writeLog(DROP_LOG_KEY, log);
    } catch (e) {
      console.log("dedup drop-log write failed:", e);
    }
  }

  // Orphan-recovered alert attempt, recorded at re-claim time, at most once
  // per key. See ttl-boundary-semantics.md section 4 for why the record is
  // written here rather than only after a successful processing.
  async _recordAlert(key, now) {
    try {
      const log = await this._readLog(ALERT_LOG_KEY);
      if (log.some((e) => e && e.key === key)) return false;
      log.push({ key, at: now });
      while (log.length > ALERT_LOG_MAX) log.shift();
      await this._writeLog(ALERT_LOG_KEY, log);
      return true;
    } catch (e) {
      console.log("dedup alert-log write failed:", e);
      return false;
    }
  }

  async fetch(request) {
    const url = new URL(request.url);
    const path = url.pathname;
    if (path === "/inspect") {
      const key = await request.text();
      const dropLog = await this._readLog(DROP_LOG_KEY);
      const alertLog = await this._readLog(ALERT_LOG_KEY);
      return new Response(JSON.stringify({
        key,
        claim: (await this.ctx.storage.get(`claim:${key}`)) ?? null,
        done: (await this.ctx.storage.get(`done:${key}`)) ?? null,
        legacy: (await this.ctx.storage.get(key)) ?? null,
        dropLog, alertLog,
        dropLogLength: dropLog.length, alertCount: alertLog.length,
      }), { headers: { "content-type": "application/json" } });
    }
    if (path === "/seed-legacy") {
      const body = JSON.parse(await request.text());
      // Empty-key guard (no-runs bug fix): never store a claim under "".
      if (typeof body.key !== "string" || body.key.length === 0) {
        return new Response(JSON.stringify({ error: "empty dedup key" }), { status: 500, headers: { "content-type": "application/json" } });
      }
      const ts = typeof body.ts === "number" ? body.ts : Date.now() - (body.ageMs || 0);
      await this.ctx.storage.put(body.key, ts);
      return new Response(JSON.stringify({ ok: true, key: body.key, ts }), { headers: { "content-type": "application/json" } });
    }
    if (path === "/release") {
      const key = await request.text();
      // Empty-key guard (no-runs bug fix): never operate on "".
      if (key.length === 0) {
        return new Response(JSON.stringify({ error: "empty dedup key" }), { status: 500, headers: { "content-type": "application/json" } });
      }
      await this.ctx.storage.delete(`claim:${key}`);
      await this.ctx.storage.delete(`done:${key}`);
      await this.ctx.storage.delete(key);
      return new Response(JSON.stringify({ ok: true }), { headers: { "content-type": "application/json" } });
    }
    if (path === "/done") {
      const key = await request.text();
      // Empty-key guard (no-runs bug fix): never operate on "".
      if (key.length === 0) {
        return new Response(JSON.stringify({ error: "empty dedup key" }), { status: 500, headers: { "content-type": "application/json" } });
      }
      await this.ctx.storage.put(`done:${key}`, Date.now());
      await this.ctx.storage.delete(`claim:${key}`);
      return new Response(JSON.stringify({ ok: true }), { headers: { "content-type": "application/json" } });
    }
    // /claim (default path, as before).
    const key = await request.text();
    // Empty-key guard (no-runs bug fix): never claim "" — it would be
    // stored once and then block every later empty-key caller for 24h.
    // Fail closed (500) so the caller treats dedup as unavailable.
    if (key.length === 0) {
      return new Response(JSON.stringify({ error: "empty dedup key" }), { status: 500, headers: { "content-type": "application/json" } });
    }
    const ttl = Number(url.searchParams.get("ttl")) || CLAIM_TTL_MS_DEFAULT;
    const now = Date.now();
    const cutoff = now - DONE_WINDOW_MS;
    const doneTs = await this.ctx.storage.get(`done:${key}`);
    if (typeof doneTs === "number" && doneTs >= cutoff) {
      await this._recordDrop(key, doneTs);
      return new Response(JSON.stringify({ fresh: false, reason: "done" }), { headers: { "content-type": "application/json" } });
    }
    const legacyTs = await this.ctx.storage.get(key);
    if (typeof legacyTs === "number" && legacyTs >= cutoff) {
      await this._recordDrop(key, legacyTs);
      return new Response(JSON.stringify({ fresh: false, reason: "legacy" }), { headers: { "content-type": "application/json" } });
    }
    const claimTs = await this.ctx.storage.get(`claim:${key}`);
    if (typeof claimTs === "number") {
      const age = now - claimTs;
      if (age < ttl) {
        await this._recordDrop(key, claimTs);
        return new Response(JSON.stringify({ fresh: false, reason: "claim", claimAgeMs: age }), { headers: { "content-type": "application/json" } });
      }
      // Stale claim: recover.
      await this._recordAlert(key, now);
      await this.ctx.storage.put(`claim:${key}`, now);
      for (const [k, v] of await this.ctx.storage.list()) {
        if (typeof v === "number" && v < cutoff) await this.ctx.storage.delete(k);
      }
      return new Response(JSON.stringify({ fresh: true, recovered: true, claimAgeMs: age }), { headers: { "content-type": "application/json" } });
    }
    await this.ctx.storage.put(`claim:${key}`, now);
    for (const [k, v] of await this.ctx.storage.list()) {
      if (typeof v === "number" && v < cutoff) await this.ctx.storage.delete(k);
    }
    return new Response(JSON.stringify({ fresh: true, recovered: false }), { headers: { "content-type": "application/json" } });
  }
}

const DEDUP_TIMEOUT_MS = 5000;

// Claim TTL (ms) from env, default 600000 (10 min, Cheji decision).
function claimTtlMs(env) {
  const v = Number(env && env.CLAIM_TTL_MS);
  return Number.isFinite(v) && v > 0 ? v : CLAIM_TTL_MS_DEFAULT;
}

async function dedupCall(env, path, key) {
  // Empty-key guard (no-runs bug fix): never send an empty key to the
  // Dedup object — with no body the DO reads "" and would claim the
  // empty key. Throw so the caller fails closed (webhook: HTTP 500
  // "Dedup unavailable"; heartbeat: the alert is skipped, never sent).
  if (typeof key !== "string" || key.length === 0) {
    throw new Error("dedup key must be a non-empty string");
  }
  const stub = env.DEDUP.get(env.DEDUP.idFromName("dedup"));
  const url = path === "/claim" ? `https://dedup${path}?ttl=${claimTtlMs(env)}` : `https://dedup${path}`;
  const call = stub.fetch(new Request(url, { method: "POST", body: key }));
  const res = await Promise.race([
    call,
    new Promise((_, reject) => setTimeout(() => reject(new Error("dedup timeout")), DEDUP_TIMEOUT_MS)),
  ]);
  if (!res.ok) throw new Error(`dedup ${path} failed: ${res.status}`);
  return res.json();
}

// Claim result object: { fresh, recovered, reason?, claimAgeMs? }.
// Throws on any storage error — the caller must fail closed (HTTP 500,
// no processing).
async function claimUpdate(env, key) {
  return dedupCall(env, "/claim", key);
}

// Best-effort: frees a claim after processing definitively failed, so
// a Telegram retry can run the update. Never throws.
async function releaseUpdate(env, key) {
  // Nothing was ever claimed under an empty key (dedupCall rejects it),
  // so there is nothing to release. Skip silently.
  if (typeof key !== "string" || key.length === 0) return;
  try {
    await dedupCall(env, "/release", key);
  } catch (e) {
    console.log("dedup release failed:", e);
  }
}

// Best-effort: record a successful processing as done: (24h window) and
// free the claim:. Never throws — a done-write failure must not turn a
// delivered success into a 500 (that would cause a Telegram retry and,
// after the TTL, a duplicate message).
async function markDone(env, key) {
  try {
    await dedupCall(env, "/done", key);
  } catch (e) {
    console.log("dedup mark done failed:", e);
  }
}

// Success-path finishing: mark done, and for a recovered orphan key try
// once to tell the owner on Telegram (best-effort; a failed send never
// changes the 200). The DO alert-log record itself is written at
// re-claim time (see Dedup._recordAlert) so the recovery stays observable
// with fake tokens, where no Telegram send can succeed.
async function finishSuccess(env, key, recovered) {
  await markDone(env, key);
  if (!recovered) return;
  try {
    const owner = String(env.OWNER_CHAT_ID || "").split(",").map((s) => s.trim()).filter(Boolean)[0];
    if (owner) await telegramSend(env, owner, `♻️ হারানো আপডেট ফিরে এসেছে (${key}) — TTL পার হওয়ার পর আবার প্রসেস হয়েছে।`);
  } catch (e) {
    console.log("orphan-recovered alert send failed:", e);
  }
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") {
      return new Response("GreatNews signal webhook is running.", { status: 200 });
    }

    const suppliedSecret = request.headers.get("X-Telegram-Bot-Api-Secret-Token") || "";
    if (!env.TELEGRAM_WEBHOOK_SECRET || suppliedSecret !== env.TELEGRAM_WEBHOOK_SECRET) {
      return new Response("Unauthorized", { status: 401 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("Bad Request", { status: 400 });
    }

    // Phase 5 item 6: atomic dedup. The dedup key and the chat allowlist
    // are worked out BEFORE any processing, so a duplicate or a
    // disallowed update never reaches the command code. Malformed or
    // disallowed updates are dropped exactly as before (200, nothing
    // processed, nothing claimed).
    const isCallback = !!update.callback_query;
    const dedupKey = isCallback
      ? (update.callback_query.id ? `callback:${update.callback_query.id}` : null)
      : (update.update_id !== undefined && update.update_id !== null ? `update:${update.update_id}` : null);
    if (!dedupKey) return new Response("Bad Request", { status: 400 });
    const updChat = isCallback
      ? (update.callback_query.message ? update.callback_query.message.chat : null)
      : (update.message ? update.message.chat : null);
    const updFrom = isCallback ? true : !!(update.message && update.message.from);
    const allowedIds = String(env.OWNER_CHAT_ID || "").split(",").map(s => s.trim()).filter(Boolean);
    if (!updChat || !updFrom || updChat.type !== "private" || !allowedIds.length || !allowedIds.includes(String(updChat.id))) {
      return new Response("OK", { status: 200 });
    }

    let claim;
    try {
      claim = await claimUpdate(env, dedupKey);
    } catch (e) {
      console.log("Dedup unavailable, failing closed:", e);
      return new Response("Dedup unavailable", { status: 500 });
    }
    if (!claim.fresh) return new Response("OK", { status: 200 });
    const recovered = claim.recovered === true;

    // From here the update is claimed. A processing failure releases the
    // claim so a Telegram retry can run it; a success keeps it.
    try {
      // V2.16: inline-keyboard button taps arrive as callback_query.
      if (update.callback_query) {
        const ok = await handleCallback(env, update.callback_query);
        if (!ok) {
          await releaseUpdate(env, dedupKey);
          return new Response("GitHub dispatch failed", { status: 502 });
        }
        await finishSuccess(env, dedupKey, recovered);
        return new Response("OK", { status: 200 });
      }

      const message = update.message;
      if (!message || !message.chat || !message.from) {
        await finishSuccess(env, dedupKey, recovered);
        return new Response("OK", { status: 200 });
      }

      const chatId = String(message.chat.id);
      // V2.10: multi-user — OWNER_CHAT_ID is a comma-separated list of allowed chat IDs.
      if (message.chat.type !== "private" || !allowedIds.length || !allowedIds.includes(chatId)) {
        return new Response("OK", { status: 200 });
      }

      const text = String(message.text || "").trim();
      if (/^\/start(?:@\w+)?(?:\s|$)/i.test(text)) {
        await telegramSend(env, chatId, "GreatNews Bot চালু আছে। কমান্ড: /signal, /price, /news, /performance, /calendar, /forecast, /analysis");
        await finishSuccess(env, dedupKey, recovered);
        return new Response("OK", { status: 200 });
      }

      // V2.12: accept the old misspelled menu entries as aliases — /fourcust
      // means forecast and /analyses means analysis (the BotFather menu had
      // these spellings). They are normalized to the correct command below.
      const commandMatch = text.match(/^\/(signal|price|news|performance|calendar|forecast|fourcust|analysis|analyses)(?:@\w+)?(?:\s|$)/i);
      if (!commandMatch) {
        if (text.startsWith("/")) await telegramSend(env, chatId, "কমান্ড: /signal, /price, /news, /performance, /calendar, /forecast, /analysis");
        await finishSuccess(env, dedupKey, recovered);
        return new Response("OK", { status: 200 });
      }
      let command = commandMatch[1].toLowerCase();
      if (command === "fourcust") command = "forecast";
      if (command === "analyses") command = "analysis";

      // Optional pair argument: the first word after the command, e.g. BTCUSD
      // in "/price BTCUSD". Unknown pair = Bengali reply listing the valid
      // pairs; nothing is dispatched.
      // V2.16: no pair = show the inline-keyboard pair picker (7 pairs +
      // সবগুলো) instead of defaulting to gold.
      const parts = text.split(/\s+/);
      const pairArg = parts.length > 1 ? parts[1] : null;
      let pair = "XAUUSD";
      let pairGiven = false;
      if (pairArg) {
        const normalized = normalizePair(pairArg);
        if (!normalized) {
          await telegramSend(env, chatId, `❌ অজানা পেয়ার: ${pairArg}\n${validPairsText()}\nউদাহরণ: /price BTCUSD`);
          return new Response("OK", { status: 200 });
        }
        pair = normalized;
        pairGiven = true;
      }
      if (!pairGiven) {
        await telegramSendKeyboard(env, chatId, `📋 ${COMMAND_LABELS[command]} — কোন পেয়ার দেখতে চাও?`, pairKeyboard(command));
        await finishSuccess(env, dedupKey, recovered);
        return new Response("OK", { status: 200 });
      }

      if (command === "price") {
        // V2.14: answer /price directly here — live spot XAU/USD from
        // gold-api.com + GC=F futures from the Yahoo chart API. No GitHub
        // dispatch, so the reply arrives in seconds instead of 1-3 minutes.
        // V2.15: same fast pattern for silver (XAG + SI=F) and Yahoo chart
        // data for the other 5 pairs. If the fast fetch fails for a non-gold
        // pair, fall back to the GitHub dispatch path instead of failing.
        // V2.16: same text as before, built by buildPriceText.
        try {
          const res = await buildPriceText(pair);
          if (res.dispatch) {
            const ok = await dispatchToGitHub(env, chatId, "price", pair);
            if (!ok) await releaseUpdate(env, dedupKey);
            else await finishSuccess(env, dedupKey, recovered);
            return new Response(ok ? "OK" : "GitHub dispatch failed", { status: ok ? 200 : 502 });
          }
          await telegramSend(env, chatId, res.text);
      } catch (e) {
        console.log("Direct /price failed:", e);
        if (pair === "XAUUSD") {
          await telegramSend(env, chatId, "🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — একটু পরে আবার চেষ্টা করো।");
        } else {
          // Non-gold pair: fall back to the GitHub dispatch path.
          const ok = await dispatchToGitHub(env, chatId, "price", pair);
          if (!ok) await releaseUpdate(env, dedupKey);
          else await finishSuccess(env, dedupKey, recovered);
          return new Response(ok ? "OK" : "GitHub dispatch failed", { status: ok ? 200 : 502 });
        }
      }
      await finishSuccess(env, dedupKey, recovered);
      return new Response("OK", { status: 200 });
    }

    const ok = await dispatchToGitHub(env, chatId, command, pairGiven ? pair : "");
    if (!ok) {
      await releaseUpdate(env, dedupKey);
      return new Response("GitHub dispatch failed", { status: 502 });
    }
    await finishSuccess(env, dedupKey, recovered);
    return new Response("OK", { status: 200 });
    } catch (e) {
      await releaseUpdate(env, dedupKey);
      throw e;
    }
  }
};
