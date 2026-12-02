async function telegramSend(env, chatId, text) {
  const response = await fetch(`https://api.telegram.org/bot${env.TELEGRAM_TOKEN}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text, disable_web_page_preview: true })
  });
  if (!response.ok) throw new Error("Telegram sendMessage failed");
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

    if (command === "price") {
      // V2.14: answer /price directly here — live spot XAU/USD from
      // gold-api.com + GC=F futures from the Yahoo chart API. No GitHub
      // dispatch, so the reply arrives in seconds instead of 1-3 minutes.
      try {
        const stamp = new Intl.DateTimeFormat("en-GB", {
          timeZone: "Asia/Dhaka", day: "2-digit", month: "short",
          hour: "numeric", minute: "2-digit", hour12: true
        }).format(new Date());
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
      } catch (e) {
        console.log("Direct /price failed:", e);
        await telegramSend(env, chatId, "🥇 GOLD PRICE\nলাইভ দাম পাওয়া যায়নি — একটু পরে আবার চেষ্টা করো।");
      }
      return new Response("OK", { status: 200 });
    }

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
      body: JSON.stringify({ ref: "main", inputs: { manual_command: command, manual_signal: command === "signal" ? "true" : "false", manual_chat_id: chatId } })
    });

    if (!gh.ok) {
      const detail = await gh.text().catch(() => "");
      console.log("GitHub dispatch failed:", gh.status, detail.slice(0, 500));
      await telegramSend(env, chatId, "⚠️ অনুরোধ চালু করা যায়নি। GitHub token, workflow permission বা Actions সেটিং পরীক্ষা করতে হবে।");
      return new Response("GitHub dispatch failed", { status: 502 });
    }

    const labels = { signal: "সিগন্যাল", price: "লাইভ দাম", news: "সর্বশেষ নিউজ", performance: "পারফরম্যান্স", calendar: "ইকোনমিক ক্যালেন্ডার", forecast: "গোল্ড ফোরকাস্ট", analysis: "মার্কেট অ্যানালাইসিস" };
    await telegramSend(env, chatId, `✅ ${labels[command]} অনুরোধ পেয়েছি। তৈরি হচ্ছে...`);
    return new Response("OK", { status: 200 });
  }
};
