// Exercise the patched server via its public MCP transport and inspect actual REST requests.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtempSync, readFileSync, statSync } from "node:fs";
import { createServer } from "node:https";
import { text } from "node:stream/consumers";
import { test, type TestContext } from "node:test";

type Request = { path: string; query: Record<string, string>; body: string };
type Reply = { status?: number; data: object };

async function portal(t: TestContext, respond: (request: Request) => Reply) {
  const server = createServer({
    cert: readFileSync("/tmp/fixture.crt"), key: readFileSync("/tmp/fixture.key"),
  }, async (req, res) => {
    assert(req.url);
    const url = new URL(req.url, "https://127.0.0.1");
    const { status, data } = respond({
      path: url.pathname, query: Object.fromEntries(url.searchParams), body: await text(req),
    });
    res.writeHead(status ?? 200, { "content-type": "application/json" });
    res.end(JSON.stringify(data));
  });
  t.after(() => { server.close(); });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  assert(address && typeof address !== "string");
  return `https://127.0.0.1:${address.port}`;
}

async function call(env: NodeJS.ProcessEnv, name: string, args: Record<string, unknown>, denied = false) {
  // Start a fresh process for every call so persistence cannot be satisfied by an in-memory token.
  const child = spawn("mcp-b24", [], { env: { ...process.env, ...env }, timeout: 15_000 });
  const result = Promise.all([once(child, "exit"), text(child.stdout), text(child.stderr)]);
  child.stdin.end(JSON.stringify({
    jsonrpc: "2.0", id: 1, method: "tools/call", params: { name, arguments: args },
  }) + "\n");
  const [[code], stdout, stderr] = await result;
  assert.equal(code, 0, stderr);
  const response: unknown = JSON.parse(stdout);
  assert(response && typeof response === "object" && "result" in response, stdout);
  const answer = response.result;
  assert(answer && typeof answer === "object" && "content" in answer && Array.isArray(answer.content));
  assert.equal("isError" in answer && answer.isError, denied, stdout);
  const first: unknown = answer.content[0];
  assert(first && typeof first === "object" && "text" in first && typeof first.text === "string", stdout);
  return JSON.parse(first.text) as unknown;
}

test("expired OAuth credentials rotate, survive restarts and preserve the last refresh token", async t => {
  const auth: (string | undefined)[] = [];
  const refresh: (string | null)[] = [];
  const url = await portal(t, ({ path, query, body }) => {
    if (path === "/oauth/token/") {
      refresh.push(new URLSearchParams(body).get("refresh_token"));
      return { data: refresh.length === 1
        ? { access_token: "first", refresh_token: "rotated" }
        : { access_token: "second" } };
    }
    assert.equal(path, "/rest/tasks.task.list.json");
    auth.push(query.auth);
    if (auth.length === 1 || auth.length === 3) {
      return { status: 401, data: { error: "expired_token" } };
    }
    return { data: { result: { tasks: [{ id: "42", title: "Integration task" }] }, total: 1 } };
  });
  const file = mkdtempSync("/tmp/oauth-") + "/tokens.json";
  const env = {
    BX24_DOMAIN: url, BX24_MODE: "oauth", BX24_OAUTH_SERVER: url, BX24_TOKEN_FILE: file,
    BX24_CLIENT_ID: "fixture", BX24_CLIENT_SECRET: "dummy",
    BX24_ACCESS_TOKEN: "old", BX24_REFRESH_TOKEN: "original",
  };
  for (let i = 0; i < 3; i++) {
    const result = await call(env, "bx24_tasks", { action: "list" });
    assert.match(JSON.stringify(result), /Integration task/);
  }
  assert.deepEqual(auth, ["old", "first", "first", "second", "second"]);
  assert.deepEqual(refresh, ["original", "rotated"]);
  assert.equal(JSON.parse(readFileSync(file, "utf8")).refresh_token, "rotated");
  assert.equal(statSync(file).mode & 0o777, 0o600);
});

test("Bitrix mappings and destructive confirmation reach the correct REST boundary", async t => {
  const requests: Request[] = [];
  const url = await portal(t, request => {
    requests.push(request);
    return { data: { result: [{ ID: "42" }], total: 1 } };
  });
  const env = {
    BX24_MODE: "webhook", BX24_WEBHOOK_URL: url + "/rest/1/local/",
    BX24_CONFIRM_DESTRUCTIVE: "true", BX24_AUDIT_LOG: "/tmp/bitrix-audit.jsonl",
  };
  const denial = await call(env, "bx24_crm_deals", { action: "delete", id: "42" }, true);
  assert.match(JSON.stringify(denial), /"requiresConfirmation":true/);
  assert.equal(requests.length, 0);
  await call(env, "bx24_calendar", {
    action: "event_add", type: "user", ownerId: "7",
    fields: { NAME: "Review", DT_FROM: "2026-01-03", DT_TO: "2026-01-04" },
  });
  await call(env, "bx24_hr", { action: "employee_get", id: "7" });
  await call(env, "bx24_crm_tracking", { action: "source_list" });
  assert.deepEqual(requests.map(r => r.path), [
    "/rest/1/local/calendar.event.add.json", "/rest/1/local/user.get.json", "/rest/1/local/crm.status.list.json",
  ]);
  const [calendar, employee, tracking] = requests;
  assert(calendar && employee && tracking);
  assert.deepEqual(JSON.parse(calendar.body), {
    type: "user", ownerId: "7", name: "Review", from: "2026-01-03", to: "2026-01-04",
  });
  assert.deepEqual(employee.query, { ID: "7" });
  assert.deepEqual(tracking.query, { "filter[ENTITY_ID]": "SOURCE" });
});
