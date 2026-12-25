import { afterEach, test } from "node:test";
import assert from "node:assert/strict";

const values = new Map<string, string>();
const storage = {
  get length() {
    return values.size;
  },
  key: (index: number) => Array.from(values.keys())[index] ?? null,
  getItem: (key: string) => values.get(key) ?? null,
  setItem: (key: string, value: string) => values.set(key, value),
  removeItem: (key: string) => values.delete(key),
};
Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage });
Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: storage });
const site = {
  protocol: "http:",
  hostname: "localhost",
  host: "localhost",
  port: "",
  search: "?store=alpha",
  hash: "",
  href: "http://localhost/?store=alpha",
  assign: (_url: string) => {},
};
Object.assign(globalThis, { location: site });

const { ApiError, createApiClient, refreshSession } = await import("../src/client.ts");
const { clearSession, getSession, persistSession } = await import("../src/session.ts");

const originalFetch = globalThis.fetch;
const response = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
const login = (token = "old-access", id = "provider-1") =>
  persistSession("provider", {
    token,
    refreshToken: "real-refresh",
    userInfo: { id, role: "provider" },
  });
const deferred = <T>() => {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((yes) => {
    resolve = yes;
  });
  return { promise, resolve };
};

afterEach(() => {
  globalThis.fetch = originalFetch;
  clearSession("boss");
  clearSession("provider");
  clearSession("admin");
  values.clear();
});

test("a refresh token the backend rejects keeps the real 401 instead of a session change", async () => {
  login();
  const refreshes: string[] = [];
  globalThis.fetch = (async (url: string) => {
    if (url === "/api/users/refresh/") {
      refreshes.push(String(url));
      return response({ code: 401, errorCode: "REFRESH_EXPIRED", msg: "登录已过期，请重新登录" }, 401);
    }
    return response({ code: 401, errorCode: "TOKEN_INVALID", msg: "登录状态已失效" }, 401);
  }) as typeof fetch;

  await assert.rejects(createApiClient("provider").get("/orders/"), (error: unknown) => {
    assert.ok(error instanceof ApiError, "the caller must see the transport error, not SESSION_CHANGED");
    assert.equal(error.status, 401);
    assert.equal(error.errorCode, "REFRESH_EXPIRED");
    assert.equal(error.message, "登录已过期，请重新登录");
    assert.notEqual((error as { code?: string }).code, "SESSION_CHANGED");
    return true;
  });
  assert.equal(refreshes.length, 1);
  assert.equal(getSession("provider").token, "", "the expired login is still cleared");
  assert.equal(getSession("provider").user, null);
});

test("a resent request that is still unauthorized keeps its own 401 and clears the session", async () => {
  login();
  let businessReads = 0;
  globalThis.fetch = (async (url: string) => {
    if (url === "/api/users/refresh/") return response({ code: 0, data: { token: "renewed-access" } });
    businessReads++;
    return businessReads === 1
      ? response({ code: 401, errorCode: "TOKEN_INVALID", msg: "登录状态已失效" }, 401)
      : response({ code: 401, errorCode: "TOKEN_REVOKED", msg: "账号已在别处登录" }, 401);
  }) as typeof fetch;

  await assert.rejects(createApiClient("provider").get("/orders/"), (error: unknown) => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.status, 401);
    assert.equal(error.errorCode, "TOKEN_REVOKED");
    assert.equal(error.message, "账号已在别处登录");
    return true;
  });
  assert.equal(businessReads, 2, "the request is retried once with the renewed token");
  assert.equal(getSession("provider").token, "");
});

test("a direct refresh caller still gets a rejection and a cleared session", async () => {
  login();
  globalThis.fetch = (async () =>
    response({ code: 401, errorCode: "REFRESH_EXPIRED", msg: "登录已过期，请重新登录" }, 401)) as typeof fetch;

  await assert.rejects(refreshSession("provider"), (error: unknown) => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.status, 401);
    assert.equal(error.errorCode, "REFRESH_EXPIRED");
    return true;
  });
  assert.equal(getSession("provider").token, "");
});

test("an unauthorized anonymous read stays a plain 401", async () => {
  globalThis.fetch = (async () =>
    response({ code: 401, errorCode: "LOGIN_REQUIRED", msg: "请先登录" }, 401)) as typeof fetch;

  await assert.rejects(
    createApiClient("provider").get("/stores/current/", undefined, { public: true }),
    (error: unknown) => {
      assert.ok(error instanceof ApiError);
      assert.equal(error.status, 401);
      assert.equal(error.message, "请先登录");
      return true;
    },
  );
});

test("a genuine account switch during the request is still rejected as a session change", async () => {
  login();
  const gate = deferred<Response>();
  globalThis.fetch = (() => gate.promise) as typeof fetch;
  const operation = createApiClient("provider").get("/wallet/balance/");
  login("another-access", "provider-2");
  gate.resolve(response({ code: 0, data: { balance: 999999 } }));

  await assert.rejects(operation, (error: { code?: string }) => error.code === "SESSION_CHANGED");
  assert.equal(getSession("provider").user?.id, "provider-2");
});

test("a logout while the refresh is in flight still cannot resurrect the session", async () => {
  login();
  const gate = deferred<Response>();
  globalThis.fetch = (async (url: string) =>
    url === "/api/users/refresh/" ? gate.promise : response({ code: 401 }, 401)) as typeof fetch;
  const operation = createApiClient("provider").get("/users/me/");
  await new Promise((resolve) => setImmediate(resolve));
  clearSession("provider");
  gate.resolve(response({ code: 0, data: { token: "late-access" } }));

  await assert.rejects(operation, (error: { code?: string }) => error.code === "SESSION_CHANGED");
  assert.equal(getSession("provider").token, "");
});
