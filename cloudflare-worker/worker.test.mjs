// V2.18 Phase 5 items 3 + 6: worker fetch timeouts and atomic dedup.
//
// Item 3: every outbound fetch in the worker must carry a timeout (via
// fetchWithTimeout). A hung upstream used to hang the worker with no
// limit; now each call aborts after its budget.
//
// Item 6: every Telegram update is claimed exactly once through a
// Durable Object before processing. The claim is atomic because a DO
// runs one request at a time (input-gate serialization) — KV
// get-then-put cannot do this. Storage errors fail closed (HTTP 500,
// nothing processed); a processing failure releases the claim so a
// Telegram retry can run the update.
//
// The worker is plain ESM (export default + the Dedup class) with no
// Workers-only globals at import time, so it can be imported in Node
// after copying it to a .mjs file. globalThis.fetch is stubbed per
// test; env.DEDUP is a fake namespace delegating to the REAL Dedup
// class with an in-memory storage, serialized through a promise queue
// exactly like a DO input gate.
//
// Run: node --test cloudflare-worker/worker.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const WORKER_SRC = new URL("./index.js", import.meta.url);

async function loadWorkerModule() {
  const dir = mkdtempSync(join(tmpdir(), "greatgoldnews-worker-"));
  const mjs = join(dir, "worker.mjs");
  copyFileSync(WORKER_SRC, mjs);
  return import(mjs);
}

function makeFakeCtx() {
  const store = new Map();
  return {
    _store: store,
    storage: {
      get: async (k) => store.get(k),
      put: async (k, v) => { store.set(k, v); },
      delete: async (k) => { store.delete(k); },
      list: async () => new Map(store),
    },
  };
}

// A fake DurableObjectNamespace delegating to the real Dedup class.
// Claims serialize through a promise queue, like a real DO input gate.
function makeFakeDedup(DedupClass) {
  const ctx = makeFakeCtx();
  const instance = new DedupClass(ctx);
  let queue = Promise.resolve();
  return {
    _ctx: ctx,
    get(_id) {
      return {
        fetch: (req) => {
          const p = queue.then(() => instance.fetch(req));
          queue = p.catch(() => {});
          return p;
        },
      };
    },
    idFromName: (name) => name,
  };
}

function makeFailingDedup() {
  return {
    get(_id) {
      return { fetch: async () => { throw new Error("dedup down"); } };
    },
    idFromName: (name) => name,
  };
}

function envWithDedup(dedup) {
  return {
    TELEGRAM_TOKEN: "test-token",
    TELEGRAM_WEBHOOK_SECRET: "secret",
    OWNER_CHAT_ID: "111",
    GITHUB_TOKEN: "gh-test",
    DEDUP: dedup,
  };
}

function updateRequest(text, updateId = 1) {
  const update = {
    update_id: updateId,
    message: {
      message_id: 1,
      chat: { id: 111, type: "private" },
      from: { id: 111 },
      text,
    },
  };
  return new Request("https://worker.example/", {
    method: "POST",
    headers: { "X-Telegram-Bot-Api-Secret-Token": "secret" },
    body: JSON.stringify(update),
  });
}

function callbackRequest(callbackId, data, updateId = 5) {
  const update = {
    update_id: updateId,
    callback_query: {
      id: callbackId,
      data,
      message: { message_id: 7, chat: { id: 111, type: "private" } },
    },
  };
  return new Request("https://worker.example/", {
    method: "POST",
    headers: { "X-Telegram-Bot-Api-Secret-Token": "secret" },
    body: JSON.stringify(update),
  });
}

const json = (obj) => new Response(JSON.stringify(obj), { headers: { "content-type": "application/json" } });

test("no bare fetch() call remains outside the timeout helper", () => {
  const src = readFileSync(WORKER_SRC, "utf-8");
  for (const line of src.split("\n")) {
    if (!line.includes("fetch(")) continue;
    if (line.trim().startsWith("//")) continue;
    if (line.includes("fetchWithTimeout")) continue;
    if (line.includes("async fetch(request, env)")) continue;
    // The Dedup class's own fetch handler (not a call).
    if (line.includes("async fetch(request)")) continue;
    // The DO stub call is not a network fetch; it has its own 5s race.
    if (line.includes("stub.fetch(")) continue;
    // The helper itself is the one place a bare fetch is allowed.
    if (line.trim().startsWith("return fetch(url,")) continue;
    assert.fail(`bare fetch() without timeout: ${line.trim()}`);
  }
  assert.ok(src.includes("AbortSignal.timeout"));
});

test("hanging market feeds abort after the market budget (gold fallback)", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  const hang = (signal) =>
    new Promise((_resolve, reject) => {
      if (signal) {
        signal.addEventListener("abort", () =>
          reject(Object.assign(new Error("aborted"), { name: "TimeoutError" })),
        );
      }
    });
  globalThis.fetch = async (url, options) => {
    if (String(url).includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    return hang(options && options.signal);
  };
  const started = Date.now();
  const res = await worker.fetch(updateRequest("/price XAUUSD"), envWithDedup(makeFakeDedup(Dedup)));
  const elapsed = Date.now() - started;
  assert.equal(res.status, 200);
  // Both feeds hung: the worker must have aborted them (~10s) and
  // answered with the fallback text instead of hanging forever.
  assert.ok(elapsed >= 9000 && elapsed < 20000, `elapsed ${elapsed}ms`);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /লাইভ দাম পাওয়া যায়নি/);
});

test("fast feeds still answer with the live price", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.gold-api.com")) {
      return { ok: true, json: async () => ({ price: 3620.5 }) };
    }
    if (u.includes("query1.finance.yahoo.com")) {
      return {
        ok: true,
        json: async () => ({
          chart: { result: [{ meta: { regularMarketPrice: 3658.0, chartPreviousClose: 3640.0 } }] },
        }),
      };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const res = await worker.fetch(updateRequest("/price XAUUSD"), envWithDedup(makeFakeDedup(Dedup)));
  assert.equal(res.status, 200);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /3620\.50/);
  assert.match(sent[0].text, /3658\.00/);
});

test("same update twice: processed once, second is a duplicate", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.gold-api.com")) {
      return { ok: true, json: async () => ({ price: 3620.5 }) };
    }
    if (u.includes("query1.finance.yahoo.com")) {
      return {
        ok: true,
        json: async () => ({
          chart: { result: [{ meta: { regularMarketPrice: 3658.0, chartPreviousClose: 3640.0 } }] },
        }),
      };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const env = envWithDedup(makeFakeDedup(Dedup));
  const first = await worker.fetch(updateRequest("/price XAUUSD", 11), env);
  const second = await worker.fetch(updateRequest("/price XAUUSD", 11), env);
  assert.equal(first.status, 200);
  assert.equal(second.status, 200);
  assert.equal(sent.length, 1, "the duplicate must not send again");
});

test("two simultaneous identical updates: exactly one is processed", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.gold-api.com")) {
      return { ok: true, json: async () => ({ price: 3620.5 }) };
    }
    if (u.includes("query1.finance.yahoo.com")) {
      return {
        ok: true,
        json: async () => ({
          chart: { result: [{ meta: { regularMarketPrice: 3658.0, chartPreviousClose: 3640.0 } }] },
        }),
      };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const env = envWithDedup(makeFakeDedup(Dedup));
  const [a, b] = await Promise.all([
    worker.fetch(updateRequest("/price XAUUSD", 12), env),
    worker.fetch(updateRequest("/price XAUUSD", 12), env),
  ]);
  assert.equal(a.status, 200);
  assert.equal(b.status, 200);
  assert.equal(sent.length, 1, "only one of the two simultaneous updates may send");
});

test("dedup storage down: fail closed, nothing processed", async () => {
  const { default: worker } = await loadWorkerModule();
  let sends = 0;
  globalThis.fetch = async () => {
    sends += 1;
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const res = await worker.fetch(updateRequest("/price XAUUSD", 13), envWithDedup(makeFailingDedup()));
  assert.equal(res.status, 500);
  assert.equal(sends, 0, "no Telegram send and no dispatch when dedup is down");
});

test("same button tap twice: one dispatch only", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const edits = [];
  let dispatches = 0;
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org/bot") && u.includes("answerCallbackQuery")) {
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.telegram.org/bot") && u.includes("editMessageText")) {
      edits.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.gold-api.com")) {
      return { ok: true, json: async () => ({ price: 3620.5 }) };
    }
    if (u.includes("query1.finance.yahoo.com")) {
      return {
        ok: true,
        json: async () => ({
          chart: { result: [{ meta: { regularMarketPrice: 3658.0, chartPreviousClose: 3640.0 } }] },
        }),
      };
    }
    if (u.includes("api.github.com")) {
      dispatches += 1;
      return { ok: true, status: 202, json: async () => ({}) };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const env = envWithDedup(makeFakeDedup(Dedup));
  const first = await worker.fetch(callbackRequest("cb-1", "price:XAUUSD"), env);
  const second = await worker.fetch(callbackRequest("cb-1", "price:XAUUSD"), env);
  assert.equal(first.status, 200);
  assert.equal(second.status, 200);
  assert.equal(edits.length, 1, "the duplicate tap must not edit/send again");
  assert.equal(dispatches, 0, "a fast-path price tap dispatches nothing");
});

test("dispatch failure releases the claim, so a retry runs it", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  let dispatches = 0;
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.github.com")) {
      dispatches += 1;
      // First dispatch fails (GitHub down), second succeeds.
      if (dispatches === 1) {
        return { ok: false, status: 500, json: async () => ({ message: "boom" }), text: async () => "boom" };
      }
      return { ok: true, status: 202, json: async () => ({}), text: async () => "" };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const env = envWithDedup(makeFakeDedup(Dedup));
  const first = await worker.fetch(updateRequest("/signal XAUUSD", 14), env);
  assert.equal(first.status, 502, "first dispatch fails");
  const second = await worker.fetch(updateRequest("/signal XAUUSD", 14), env);
  assert.equal(second.status, 200, "the retry runs after the release");
  assert.equal(dispatches, 2);
  assert.match(sent[0].text, /চালু করা/);
  assert.match(sent[1].text, /তৈরি হচ্ছে/);
});

test("a key older than 24h is fresh again", async () => {
  const { Dedup } = await loadWorkerModule();
  const dedup = makeFakeDedup(Dedup);
  const stub = dedup.get("x");
  const old = Date.now() - 25 * 60 * 60 * 1000;
  dedup._ctx._store.set("update:21", old);
  const res = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "update:21" }));
  const data = await res.json();
  assert.equal(data.fresh, true, "an expired entry must not block the update");
  const again = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "update:21" }));
  assert.equal((await again.json()).fresh, false, "the re-claimed key blocks a duplicate");
});

test("same /signal twice: one workflow dispatch only", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const sent = [];
  let dispatches = 0;
  globalThis.fetch = async (url, options) => {
    const u = String(url);
    if (u.includes("api.telegram.org")) {
      sent.push(JSON.parse(options.body));
      return { ok: true, json: async () => ({ ok: true }) };
    }
    if (u.includes("api.github.com")) {
      dispatches += 1;
      return { ok: true, status: 202, json: async () => ({}), text: async () => "" };
    }
    throw new Error(`unexpected fetch: ${u}`);
  };
  const env = envWithDedup(makeFakeDedup(Dedup));
  const first = await worker.fetch(updateRequest("/signal XAUUSD", 41), env);
  const second = await worker.fetch(updateRequest("/signal XAUUSD", 41), env);
  assert.equal(first.status, 200);
  assert.equal(second.status, 200);
  assert.equal(dispatches, 1, "the duplicate must not dispatch a second workflow run");
  assert.equal(sent.length, 1, "the duplicate must not send the ack again");
});

test("dedup claim that never answers: 500 after the 5s budget, nothing processed", async () => {
  const { default: worker } = await loadWorkerModule();
  let sends = 0;
  const hangingDedup = {
    get(_id) {
      return { fetch: () => new Promise(() => {}) };
    },
    idFromName: (name) => name,
  };
  globalThis.fetch = async () => {
    sends += 1;
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const started = Date.now();
  const res = await worker.fetch(updateRequest("/price XAUUSD", 42), envWithDedup(hangingDedup));
  const elapsed = Date.now() - started;
  assert.equal(res.status, 500);
  assert.ok(elapsed >= 4500 && elapsed < 10000, `elapsed ${elapsed}ms`);
  assert.equal(sends, 0, "no Telegram send and no dispatch when the claim times out");
});

test("Dedup class: claim, duplicate, release, re-claim", async () => {
  const { Dedup } = await loadWorkerModule();
  const dedup = makeFakeDedup(Dedup);
  const stub = dedup.get("x");
  const claim = async (key) => (await (await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: key }))).json()).fresh;
  const release = async (key) => stub.fetch(new Request("https://dedup/release", { method: "POST", body: key }));
  assert.equal(await claim("update:31"), true);
  assert.equal(await claim("update:31"), false);
  await release("update:31");
  assert.equal(await claim("update:31"), true);
});

// No-runs empty-key regression (Phase 1 R-H1/D-H2): the heartbeat
// no-runs path used to claim the empty key "" (alert.key undefined ->
// empty DO body) and then send text: undefined to Telegram. An empty
// key must fail closed at the DO, never be stored, and never poison
// later claims. A key-less webhook update must be rejected (400)
// before any claim.
test("empty dedup key is never claimed: DO rejects it, nothing is stored", async () => {
  const { Dedup } = await loadWorkerModule();
  const dedup = makeFakeDedup(Dedup);
  const stub = dedup.get("x");
  const emptyClaim = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "" }));
  assert.equal(emptyClaim.status, 500, "an empty claim key must fail closed");
  assert.equal((await emptyClaim.json()).error, "empty dedup key");
  assert.equal(dedup._ctx._store.has(""), false, "the empty key must never be stored");
  const emptyRelease = await stub.fetch(new Request("https://dedup/release", { method: "POST", body: "" }));
  assert.equal(emptyRelease.status, 500, "an empty release key must fail closed too");
  assert.equal(dedup._ctx._store.has(""), false);
  // A real key still claims fine after the rejected empty-key attempts.
  // A+C stores the claim under "claim:<key>" (two-phase claim/done), not the raw key.
  const ok = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "update:99" }));
  assert.equal((await ok.json()).fresh, true);
  assert.equal(dedup._ctx._store.has("claim:update:99"), true, "a valid claim creates claim:<key>");
  assert.equal(dedup._ctx._store.has("update:99"), false, "no raw-key entry under A+C");
  assert.equal(dedup._ctx._store.has(""), false);
  // A duplicate claim is rejected while the claim is fresh.
  const dup = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "update:99" }));
  assert.equal((await dup.json()).fresh, false, "a duplicate claim must be rejected");
  // Release removes exactly the claim, so the key can be claimed again.
  await stub.fetch(new Request("https://dedup/release", { method: "POST", body: "update:99" }));
  assert.equal(dedup._ctx._store.has("claim:update:99"), false, "release must remove the claim");
  const again = await stub.fetch(new Request("https://dedup/claim", { method: "POST", body: "update:99" }));
  assert.equal((await again.json()).fresh, true, "re-claim after release must be fresh");
  assert.equal(dedup._ctx._store.has(""), false);
});

test("webhook update without update_id is rejected (400) and claims nothing", async () => {
  const { default: worker, Dedup } = await loadWorkerModule();
  const dedup = makeFakeDedup(Dedup);
  let sends = 0;
  globalThis.fetch = async () => {
    sends += 1;
    return { ok: true, json: async () => ({ ok: true }) };
  };
  const bad = new Request("https://worker.example/", {
    method: "POST",
    headers: { "X-Telegram-Bot-Api-Secret-Token": "secret" },
    body: JSON.stringify({
      message: { message_id: 1, chat: { id: 111, type: "private" }, from: { id: 111 }, text: "/price" },
    }),
  });
  const res = await worker.fetch(bad, envWithDedup(dedup));
  assert.equal(res.status, 400, "a key-less update must be rejected before any claim");
  assert.equal(sends, 0);
  assert.equal(dedup._ctx._store.size, 0, "no key may be claimed for a key-less update");
});
