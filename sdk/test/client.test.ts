import assert from "node:assert/strict";
import test from "node:test";

import { BaseRateApiError, BaseRateClient } from "../src/index.js";
import type { HealthResponse, PoolInfo } from "../src/index.js";

type FetchCall = {
  url: string;
  init?: RequestInit;
};

function mockFetch(payload: unknown, status = 200) {
  const calls: FetchCall[] = [];
  const fetchMock = async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    calls.push({ url: String(input), init });
    return new Response(typeof payload === "string" ? payload : JSON.stringify(payload), {
      status,
      headers: { "content-type": "application/json" },
    });
  };
  return { fetchMock: fetchMock as typeof fetch, calls };
}

test("health calls the public health endpoint without a metered API key", async () => {
  const payload = { ok: true, model: "lookalike-v1", registry_pools: 1, cohort_pools: 2, cohort_unbiased: 2 };
  const { fetchMock, calls } = mockFetch(payload);
  const client = new BaseRateClient({ baseUrl: "https://api.example.test/", apiKey: "br_live_test", fetch: fetchMock });

  const result = await client.health();

  assert.deepEqual(result, payload);
  assert.equal(calls[0]?.url, "https://api.example.test/api/health");
  const headers = calls[0]?.init?.headers as Headers;
  assert.equal(headers.get("x-api-key"), null);
  assert.equal(headers.get("accept"), "application/json");
});

test("baseUrl path prefixes are preserved", async () => {
  const { fetchMock, calls } = mockFetch({ ok: true, model: "m", registry_pools: 1, cohort_pools: 1, cohort_unbiased: 1 });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test/prefix/", fetch: fetchMock });

  await client.health();

  assert.equal(calls[0]?.url, "https://api.example.test/prefix/api/health");
});

test("metered data endpoints forward the API key", async () => {
  const { fetchMock, calls } = mockFetch({ ok: true, generated_at: "now", pool: {}, score: {}, path: null });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", apiKey: "br_live_test", fetch: fetchMock });

  await client.score("pool-address");

  const headers = calls[0]?.init?.headers as Headers;
  assert.equal(headers.get("x-api-key"), "br_live_test");
});

test("api keys require an https baseUrl", () => {
  assert.throws(
    () => new BaseRateClient({ baseUrl: "http://api.example.test", apiKey: "br_live_test" }),
    /apiKey requires an https baseUrl/,
  );
  assert.doesNotThrow(() => new BaseRateClient({ baseUrl: "http://127.0.0.1:3000" }));
});

test("baseUrl rejects query and fragment components", () => {
  assert.throws(
    () => new BaseRateClient({ baseUrl: "https://api.example.test/prefix?tenant=one" }),
    /baseUrl must not include a query or fragment/,
  );
  assert.throws(
    () => new BaseRateClient({ baseUrl: "https://api.example.test/prefix#tenant" }),
    /baseUrl must not include a query or fragment/,
  );
  assert.throws(
    () => new BaseRateClient({ baseUrl: "https://api.example.test/prefix?" }),
    /baseUrl must not include a query or fragment/,
  );
  assert.throws(
    () => new BaseRateClient({ baseUrl: "https://api.example.test/prefix#" }),
    /baseUrl must not include a query or fragment/,
  );
});

test("metered requests reject redirects before forwarding the API key", async () => {
  const { fetchMock, calls } = mockFetch({ ok: true, generated_at: "now", pool: {}, score: {}, path: null });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", apiKey: "br_live_test", fetch: fetchMock });

  await client.score("pool-address");

  assert.equal(calls[0]?.init?.redirect, "error");
});

test("nullable pool and health metric fields match the API payload types", () => {
  const pool: PoolInfo = { address: "pool-address", name: null, symbol: null };
  const health: HealthResponse = {
    ok: true,
    model: "lookalike-v1",
    registry_pools: 1,
    cohort_pools: 1,
    cohort_unbiased: 1,
    heldout_brier: null,
    heldout_baseline_brier: null,
    heldout_skill_pct: null,
    heldout_n: null,
  };

  assert.equal(pool.name, null);
  assert.equal(health.heldout_brier, null);
});

test("Actions and Blink endpoints do not forward the API key", async () => {
  const { fetchMock, calls } = mockFetch({ rules: [] });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", apiKey: "br_live_test", fetch: fetchMock });

  await client.actionsJson();
  await client.blinkMetadata();

  for (const call of calls) {
    assert.equal((call.init?.headers as Headers).get("x-api-key"), null);
    assert.equal(call.init?.redirect, undefined);
  }
});

test("score encodes address, age, and fresh parameters", async () => {
  const { fetchMock, calls } = mockFetch({ ok: true, generated_at: "now", pool: {}, score: {}, path: null });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  await client.score("pool address", { ageHours: 6.5, fresh: true });

  const url = new URL(calls[0]!.url);
  assert.equal(url.pathname, "/api/score");
  assert.equal(url.searchParams.get("address"), "pool address");
  assert.equal(url.searchParams.get("age"), "6.5");
  assert.equal(url.searchParams.get("fresh"), "1");
});

test("pool uses the documented /api/pool alias", async () => {
  const { fetchMock, calls } = mockFetch({ ok: true, generated_at: "now", pool: {}, score: {}, path: null });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  await client.pool("pool-address");

  assert.equal(new URL(calls[0]!.url).pathname, "/api/pool");
});

test("featured and ask use their documented query endpoints", async () => {
  const featuredMock = mockFetch({ ok: true, items: [], stale: false });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: featuredMock.fetchMock });
  await client.featured();
  assert.equal(new URL(featuredMock.calls[0]!.url).pathname, "/api/featured");

  const askMock = mockFetch({ ok: true, question: "q", answer: "a" });
  const askClient = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: askMock.fetchMock });
  await askClient.ask("compare launchpads by worst dead@7d");
  const askUrl = new URL(askMock.calls[0]!.url);
  assert.equal(askUrl.pathname, "/api/ask");
  assert.equal(askUrl.searchParams.get("q"), "compare launchpads by worst dead@7d");
});

test("actionsJson and blinkMetadata use the Solana Actions endpoints", async () => {
  const actionsMock = mockFetch({ rules: [] });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: actionsMock.fetchMock });
  await client.actionsJson();
  assert.equal(new URL(actionsMock.calls[0]!.url).pathname, "/actions.json");

  const blinkMock = mockFetch({ type: "action" });
  const blinkClient = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: blinkMock.fetchMock });
  await blinkClient.blinkMetadata("mint-address");
  const blinkUrl = new URL(blinkMock.calls[0]!.url);
  assert.equal(blinkUrl.pathname, "/api/blink");
  assert.equal(blinkUrl.searchParams.get("mint"), "mint-address");
});

test("postBlink sends the Actions JSON body", async () => {
  const { fetchMock, calls } = mockFetch({ type: "post", message: "done" });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  await client.postBlink({ account: "wallet-address", mint: "mint-address" });

  const url = new URL(calls[0]!.url);
  assert.equal(url.pathname, "/api/blink");
  assert.equal(url.searchParams.get("mint"), "mint-address");
  assert.equal(calls[0]?.init?.method, "POST");
  const headers = calls[0]?.init?.headers as Headers;
  assert.equal(headers.get("content-type"), "application/json");
  assert.deepEqual(JSON.parse(String(calls[0]?.init?.body)), {
    account: "wallet-address",
    data: { mint: "mint-address" },
  });
});

test("postBlink rejects a missing mint before making a request", async () => {
  const { fetchMock, calls } = mockFetch({ type: "post" });
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  await assert.rejects(
    client.postBlink({ account: "wallet-address" } as unknown as { account: string; mint: string }),
    /requires a token mint/,
  );
  assert.equal(calls.length, 0);
});

test("fetch is invoked without the client as its receiver", async () => {
  let receiver: unknown = "not-called";
  function fetchMock(this: unknown): Promise<Response> {
    receiver = this;
    return Promise.resolve(new Response(JSON.stringify({ ok: true, model: "m", registry_pools: 1, cohort_pools: 1, cohort_unbiased: 1 })));
  }
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock as typeof fetch });

  await client.health();

  assert.equal(receiver, undefined);
});

test("HTTP errors expose status, code, detail, and body", async () => {
  const errorBody = { ok: false, error: "bad_address", detail: "invalid pool address" };
  const { fetchMock } = mockFetch(errorBody, 400);
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  const error = await client.score("bad").catch((caught: unknown) => caught);

  assert.ok(error instanceof BaseRateApiError);
  assert.equal(error.status, 400);
  assert.equal(error.code, "bad_address");
  assert.equal(error.detail, "invalid pool address");
  assert.deepEqual(error.body, errorBody);
});

test("an ok:false body is rejected even when the HTTP status is successful", async () => {
  const { fetchMock } = mockFetch({ ok: false, error: "cohort_unavailable", detail: "cohort unavailable" }, 200);
  const client = new BaseRateClient({ baseUrl: "https://api.example.test", fetch: fetchMock });

  await assert.rejects(client.health(), (error: unknown) => {
    assert.ok(error instanceof BaseRateApiError);
    assert.equal(error.code, "cohort_unavailable");
    return true;
  });
});
