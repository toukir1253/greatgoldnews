async function telegramSend(env, chatId, text) {
  const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true })
  });
  if (!response.ok) throw new Error("Telegram sendMessage failed");
}

// Pair handling (V2.15): all commands accept an optional pair argument,
// e.g. /price BTCUSD, /forecast EURUSD, /signal XAUUSD. Case-insensitive.
// No pair = gold (XAUUSD), exactly as before.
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
  const res = await fetch(`https://query1.finance.yahoo.com/v8/finance/chart/${ticker}?range=5d&interval=1d`, {
    headers: { "user-agent": "Mozilla/5.0" }
  });
  if (!res.ok) return null;
  const data = await res.json().catch(() => null);
  const meta = data && data.chart && data.chart.result && data.chart.result[0] && data.chart.result[0].meta;
  if (meta && typeof meta.regularMarketPrice === "number") {
    return { price: meta.regularMarketPrice, prevClose: meta.chartPreviousClose || meta.previousClose || null };
  }
  return null;
}

// POST a manual-command dispatch to signal.yml. manual_pair is the
// canonical pair when the user gave one, else "" (gold default).
// Returns true on success; on failure it notifies the user and returns false.
async function dispatchToGitHub(env, chatId, command, pair) {
  const apiUrl = "https://api.github.com/repos/toukir1253/greatgoldnews/actions/workflows/signal.yml/dispatches";
  const gh = await fetch(apiUrl, {
    method: "POST",
    headers: {
      "accept": "application/vnd.github+json",
      "authorization": `Bearer ${env.GITHUB_TOKEN}`,
      "x-github-api-version": "2022-11-28",
      "content-type": "application/json",
      "user-agent": "greatnews-signal-worker"
    },
    body: JSON.stringify({ ref: "main", inputs: { manual_command: command, manual_signal: command === "signal" ? "true" : "false", manual_chat_id: chatId, manual_pair: pair || "" } })
  });

  if (!gh.ok) {
    const detail = await gh.text().catch(() => "");
    console.log("GitHub dispatch failed:", gh.status, detail.slice(0, 500));
    await telegramSend(env, chatId, "⚠️ অনুরোধ চালু করা যায়নি। GitHub token, workflow permission বা Actions সেটিং পরীক্ষা করতে হবে।");
    return false;
  }

  const goldLabels = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "সর্বশেষ নিউজ", performance: "পারফরম্যান্স", calendar: "ইকোনমিক ক্যালেন্ডার", forecast: "গোল্ড ফোরকাস্ট", analysis: "মার্কেট অ্যানালাইসিস" };
  const baseLabels = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "নিউজ", performance: "পারফরম্যান্স", calendar: "ইকোনমিক ক্যালেন্ডার", forecast: "ফোরকাস্ট", analysis: "অ্যানালাইসিস" };
  let label;
  if (!pair || pair === "XAUUSD") label = goldLabels[command];
  else label = `${PAIRS[pair].bn} ${baseLabels[command]}`;
  await telegramSend(env, chatId, `✅ ${label} অনুরোধ পেয়েছি। তৈরি হচ্ছে...`);
  return true;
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

    const message = update.message;
    if (!message || !message.chat || !message.from) {
      return new Response("OK", { status: 200 });
    }

    const chatId = String(message.chat.id);
    // V2.10: multi-user — OWNER_CHAT_ID is a comma-separated list of allowed chat IDs.
    const allowedIds = String(env.OWNER_CHAT_ID || "").split(",").map(s => s.trim()).filter(Boolean);
    if (message.chat.type !== "private" || !allowedIds.length || !allowedIds.includes(chatId)) {
      return new Response("OK", { status: 200 });
    }

    const text = String(message.text || "").trim();
    if (/^\/start(?:@\w+)?(?:\s|$)/i.test(text)) {
      await telegramSend(env, chatId, "GreatNews Bot চালু আছে। কমান্ড: /signal, /price, /news, /performance, /calendar, /forecast, /analysis");
      return new Response("OK", { status: 200 });
    }

    // V2.12: accept the old misspelled menu entries as aliases — /fourcust
    // means forecast and /analyses means analysis (the BotFather menu had
    // these spellings). They are normalized to the correct command below.
    const commandMatch = text.match(/^\/(signal|price|news|performance|calendar|forecast|fourcust|analysis|analyses)(?:@\w+)?(?:\s|$)/i);
    if (!commandMatch) {
      if (text.startsWith("/")) await telegramSend(env, chatId, "কমান্ড: /signal, /price, /news, /performance, /calendar, /forecast, /analysis");
      return new Response("OK", { status: 200 });
    }
    let command = commandMatch[1].toLowerCase();
    if (command === "fourcust") command = "forecast";
    if (command === "analyses") command = "analysis";

    // Optional pair argument: the first word after the command, e.g. BTCUSD
    // in "/price BTCUSD". No pair = gold (XAUUSD). Unknown pair = Bengali
    // reply listing the valid pairs; nothing is dispatched.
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

    if (command === "price") {
      // V2.14: answer /price directly here — live spot XAU/USD from
      // gold-api.com + GC=F futures from the Yahoo chart API. No GitHub
      // dispatch, so the reply arrives in seconds instead of 1-3 minutes.
      // V2.15: same fast pattern for silver (XAG + SI=F) and Yahoo chart
      // data for the other 5 pairs. If the fast fetch fails for a non-gold
      // pair, fall back to the GitHub dispatch path instead of failing.
      const stamp = dhakaStamp();
      const info = PAIRS[pair];
      try {
        if (pair === "XAUUSD") {
          const [spotRes, futRes] = await Promise.all([
            fetch("https://api.gold-api.com/price/XAU", { headers: { accept: "application/json" } }),
            fetch("https://query1.finance.yahoo.com/v8/finance/chart/GC=F?range=5d&interval=1d", { headers: { "user-agent": "Mozilla/5.0" } })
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
            await telegramSend(env, chatId, "🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — স্পট ও Yahoo ফিড দুটোই চেক করো।");
            return new Response("OK", { status: 200 });
          }
          const lines = [`🥇 GOLD PRICE — ${stamp} (বাংলাদেশ)`];
          if (spot !== null) lines.push(`স্পট (XAU/USD): ${spot.toFixed(2)}`);
          else lines.push("স্পট পাওয়া যায়নি — ফিউচার দেখানো হচ্ছে।");
          if (fut !== null) lines.push(`ফিউচার (GC=F): ${fut.toFixed(2)}`);
          if (fut !== null && prevClose) lines.push(`গতকালের ক্লোজ থেকে (ফিউচার): ${((fut / prevClose - 1) * 100).toFixed(2)}%`);
          lines.push("স্পট = MT5-এর দাম; ফিউচার সাধারণত স্পটের চেয়ে একটু বেশি থাকে।");
          await telegramSend(env, chatId, lines.join("\n"));
          return new Response("OK", { status: 200 });
        }

        if (pair === "XAGUSD") {
          const [spotRes, futRes] = await Promise.all([
            fetch("https://api.gold-api.com/price/XAG", { headers: { accept: "application/json" } }),
            fetch("https://query1.finance.yahoo.com/v8/finance/chart/SI=F?range=5d&interval=1d", { headers: { "user-agent": "Mozilla/5.0" } })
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
            // Fast path failed — fall back to the GitHub dispatch path.
            const ok = await dispatchToGitHub(env, chatId, "price", pair);
            return new Response(ok ? "OK" : "GitHub dispatch failed", { status: ok ? 200 : 502 });
          }
          const lines = [`🥈 SILVER PRICE — ${stamp} (বাংলাদেশ)`];
          if (spot !== null) lines.push(`স্পট (XAG/USD): ${spot.toFixed(2)}`);
          else lines.push("স্পট পাওয়া যায়নি — ফিউচার দেখানো হচ্ছে।");
          if (fut !== null) lines.push(`ফিউচার (SI=F): ${fut.toFixed(2)}`);
          if (fut !== null && prevClose) lines.push(`গতকালের ক্লোজ থেকে (ফিউচার): ${((fut / prevClose - 1) * 100).toFixed(2)}%`);
          lines.push("স্পট = MT5-এর দাম; ফিউচার সাধারণত স্পটের চেয়ে একটু বেশি থাকে।");
          await telegramSend(env, chatId, lines.join("\n"));
          return new Response("OK", { status: 200 });
        }

        // WTI, BTCUSD, GBPUSD, USDJPY, EURUSD: Yahoo Finance chart API.
        const quote = await yahooMeta(YAHOO_TICKER[pair]);
        if (!quote) {
          // Fast path failed — fall back to the GitHub dispatch path.
          const ok = await dispatchToGitHub(env, chatId, "price", pair);
          return new Response(ok ? "OK" : "GitHub dispatch failed", { status: ok ? 200 : 502 });
        }
        const lines = [`${info.emoji} ${info.title} — ${stamp} (বাংলাদেশ)`];
        lines.push(`${info.spotLabel}: ${quote.price.toFixed(PRICE_DECIMALS[pair])}`);
        if (quote.prevClose) lines.push(`গতকালের ক্লোজ থেকে: ${((quote.price / quote.prevClose - 1) * 100).toFixed(2)}%`);
        lines.push("দাম Yahoo Finance থেকে; MT5-এর দামের সঙ্গে সামান্য পার্থক্য থাকতে পারে।");
        await telegramSend(env, chatId, lines.join("\n"));
      } catch (e) {
        console.log("Direct /price failed:", e);
        if (pair === "XAUUSD") {
          await telegramSend(env, chatId, "🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — একটু পরে আবার চেষ্টা করো।");
        } else {
          // Non-gold pair: fall back to the GitHub dispatch path.
          const ok = await dispatchToGitHub(env, chatId, "price", pair);
          return new Response(ok ? "OK" : "GitHub dispatch failed", { status: ok ? 200 : 502 });
        }
      }
      return new Response("OK", { status: 200 });
    }

    const ok = await dispatchToGitHub(env, chatId, command, pairGiven ? pair : "");
    if (!ok) return new Response("GitHub dispatch failed", { status: 502 });
    return new Response("OK", { status: 200 });
  }
};
