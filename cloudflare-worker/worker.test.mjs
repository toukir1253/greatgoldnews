// V2.18 Phase 5 item 3: every outbound fetch in the worker must carry a
// timeout (via fetchWithTimeout). A hung upstream used to hang the worker
// with no limit; now each call aborts after its budget.
//
// The worker is plain ESM (export default) with no Workers-only globals
// at import time, so it can be imported in Node after copying it to a
// .mjs file. globalThis.fetch is stubbed per test.
//
// Run: node --test cloudflare-worker/worker.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import { copyFileSync, mkdtempSync, readFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const WORKER_SRC = new URL("./index.js", import.meta.url);

async function loadWorker() {
  const dir = mkdtempSync(join(tmpdir(), "greatgoldnews-worker-"));
  const mjs = join(dir, "worker.mjs");
  copyFileSync(WORKER_SRC, mjs);
  const mod = await import(mjs);
  return mod.default;
}

const ENV = {
  TELEGRAM_TOKEN: "test-token",
  TELEGRAM_WEBHOOK_SECRET: "secret",
  OWNER_CHAT_ID: "111",
  GITHUB_TOKEN: "gh-test",
};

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

test("no bare fetch() call remains outside the timeout helper", () => {
  const src = readFileSync(WORKER_SRC, "utf-8");
  for (const line of src.split("\n")) {
    if (!line.includes("fetch(")) continue;
    if (line.includes("fetchWithTimeout")) continue;
    if (line.includes("async fetch(request, env)")) continue;
    // The helper itself is the one place a bare fetch is allowed.
    if (line.trim().startsWith("return fetch(url,")) continue;
    assert.fail(`bare fetch() without timeout: ${line.trim()}`);
  }
  assert.ok(src.includes("AbortSignal.timeout"));
});

test("hanging market feeds abort after the market budget (gold fallback)", async () => {
  const worker = await loadWorker();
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
  const res = await worker.fetch(updateRequest("/price XAUUSD"), ENV);
  const elapsed = Date.now() - started;
  assert.equal(res.status, 200);
  // Both feeds hung: the worker must have aborted them (~10s) and
  // answered with the fallback text instead of hanging forever.
  assert.ok(elapsed >= 9000 && elapsed < 20000, `elapsed ${elapsed}ms`);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /লাইভ দাম পাওয়া যায়নি/);
});

test("fast feeds still answer with the live price", async () => {
  const worker = await loadWorker();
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
  const res = await worker.fetch(updateRequest("/price XAUUSD"), ENV);
  assert.equal(res.status, 200);
  assert.equal(sent.length, 1);
  assert.match(sent[0].text, /3620\.50/);
  assert.match(sent[0].text, /3658\.00/);
});
