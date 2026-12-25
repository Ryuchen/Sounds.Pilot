export const DEFAULT_STORE_SLUG = "shenglang";
export const STORE_HOSTS: Record<string, string> = {
  "sl.esports.club": "shenglang",
  "xa.esports.club": "xinan",
};
const LOCAL_STORE_HOSTS: Record<string, string> = {
  "sl.pilot.localhost": "shenglang",
  "xa.pilot.localhost": "xinan",
};
const ADMIN_HOSTS = new Set(["admin.esports.club", "admin.pilot.localhost"]);
const storeBrandNames: Partial<Record<string, string>> = { shenglang: "声浪电竞", xinan: "兴安电竞" };
const ADMIN_STORE_KEY = "pilot:fronted:admin:active-store:v1";
/** Stores the backend resolved for platform domains that are not in the bundled tables. */
const resolvedHostStoreSlugs = new Map<string, string>();
/** 去掉端口和结尾的点，返回小写主机名；未知门店判断一律基于这个值。 */
function hostNameOnly(host: string): string {
  const value = host.trim().toLowerCase();
  // An IPv6 literal keeps its brackets; splitting on ":" would truncate it to "[".
  const bracketed = /^\[([0-9a-f:.]+)\](?::\d+)?$/.exec(value);
  if (bracketed) return `[${bracketed[1]}]`;
  return (value.split(":")[0] ?? "").replace(/\.$/, "");
}
/** 只取端口；IPv6 字面量的端口在右括号之后。 */
function hostPort(host: string): string {
  const value = host.trim().toLowerCase();
  const bracketed = /^\[[0-9a-f:.]+\](?::(\d+))?$/.exec(value);
  if (bracketed) return bracketed[1] ?? "";
  return value.split(":")[1] ?? "";
}

/** 只在表里确实登记过该主机时才返回门店标识，未登记一律 undefined。 */
function lookupHost(table: Record<string, string>, hostname: string): string | undefined {
  return Object.hasOwn(table, hostname) ? table[hostname] : undefined;
}

/** 平台域名命名空间：其中未登记的域名仍属于本平台，只是门店待解析。 */
function isPlatformStoreHost(hostname: string): boolean {
  return hostname === "esports.club" || hostname.endsWith(".esports.club") ||
    hostname === "pilot.localhost" || hostname.endsWith(".pilot.localhost");
}

/** The platform console chooses its tenant only after account authentication. */
export function isAdminEntry(): boolean {
  if (typeof location === "undefined") return false;
  const hostname = hostNameOnly(location.hostname || location.host || "");
  const port = location.port || hostPort(location.host || "");
  return ADMIN_HOSTS.has(hostname) ||
    (["localhost", "127.0.0.1", "[::1]"].includes(hostname) && port === "14103");
}
export function bindAdminStore(slug: string): void {
  if (!validStoreSlug(slug)) throw new Error("登录未返回有效的所属门店，请重新登录");
  sessionStorage.setItem(ADMIN_STORE_KEY, slug);
}
export function clearAdminStore(): void {
  try { sessionStorage.removeItem(ADMIN_STORE_KEY); } catch { /* Session logout still clears its credentials. */ }
}
function adminStoreSlug(): string {
  try {
    const selected = sessionStorage.getItem(ADMIN_STORE_KEY) || "";
    if (validStoreSlug(selected)) return selected;
  } catch { /* A neutral login does not require any persisted tenant. */ }
  return "";
}
export function hostStoreSlug(host: string): string | undefined {
  const hostname = hostNameOnly(host);
  const bound = lookupHost(STORE_HOSTS, hostname) ?? lookupHost(LOCAL_STORE_HOSTS, hostname);
  if (bound !== undefined) return bound;
  const resolved = resolvedHostStoreSlugs.get(hostname);
  if (resolved !== undefined) return resolved;
  // An unknown tenant domain must never fall back to the default business DB.
  if (isPlatformStoreHost(hostname)) return "";
  return undefined;
}
/**
 * Records the store the backend resolved from the Host header for a platform domain
 * the bundled tables cannot know. Deployed bindings are never overridden.
 */
export function bindResolvedHostStore(host: string, slug: string): boolean {
  const hostname = hostNameOnly(host);
  if (!validStoreSlug(slug)) return false;
  if (lookupHost(STORE_HOSTS, hostname) !== undefined || lookupHost(LOCAL_STORE_HOSTS, hostname) !== undefined) return false;
  if (!isPlatformStoreHost(hostname)) return false;
  resolvedHostStoreSlugs.set(hostname, slug);
  return true;
}
export function hostStoreBrandName(host: string): string | undefined {
  const slug = hostStoreSlug(host);
  return slug ? storeBrandNames[slug] : undefined;
}
export const validStoreSlug = (value: string) => /^[a-z][a-z0-9-]{0,47}$/.test(value);
const currencyNames = new Map<string, string>();

export function registerStoreCurrency(slug: string, name?: string): void {
  if (validStoreSlug(slug)) currencyNames.set(slug, name?.trim() || "店币");
}

export function coinUnit(): string {
  const slug = getStoreSlug();
  return currencyNames.get(slug) || (slug === DEFAULT_STORE_SLUG ? "浪花" : "店币");
}

/** Use only for literal interface copy; user names and API values stay intact. */
export function coinText(text: string): string {
  return text.replaceAll("浪花", coinUnit());
}

/** The store belongs to the URL, so independent tabs never change each other. */
export function getStoreSlug(): string {
  if (typeof location === "undefined") return DEFAULT_STORE_SLUG;
  if (isAdminEntry()) return adminStoreSlug();
  const bound = hostStoreSlug(location.hostname || location.host || "");
  if (bound !== undefined) return bound;
  const root = new URLSearchParams(location.search || "").get("store");
  const hash = new URLSearchParams((location.hash || "").split("?")[1] || "").get("store");
  return root ?? hash ?? DEFAULT_STORE_SLUG;
}

export function storeStorageKey(key: string, slug = getStoreSlug()): string {
  return `pilot:store:${slug}:${key}`;
}

export function storeUrl(url: string, slug = getStoreSlug()): string {
  const target = new URL(url, typeof location === "undefined" ? "http://localhost" : location.href);
  if (ADMIN_HOSTS.has(target.hostname.toLowerCase()) ||
      (["localhost", "127.0.0.1"].includes(target.hostname) && target.port === "14103")) {
    target.searchParams.delete("store");
    return target.href;
  }
  const bound = hostStoreSlug(target.hostname);
  if (bound !== undefined) {
    if (!bound || bound !== slug) throw new Error("门店网址与当前门店不一致");
    target.searchParams.delete("store");
  } else target.searchParams.set("store", slug);
  return target.href;
}

/** A document navigation disposes every old view, draft, socket and subscription. */
export function switchStore(slug: string): void {
  slug = slug.trim();
  if (!validStoreSlug(slug)) throw new Error("门店标识须以小写字母开头，仅含小写字母、数字和连字符，最多48位");
  const target = new URL(location.href);
  if (isAdminEntry()) throw new Error("请使用目标门店授权的后台账号重新登录");
  const bound = hostStoreSlug(target.hostname);
  if (bound !== undefined) {
    if (/^\/(boss|player)(\/|$)/.test(target.pathname)) throw new Error("请通过所属门店的专属入口登录");
    const hosts = target.hostname.endsWith(".localhost") || target.hostname === "pilot.localhost"
      ? LOCAL_STORE_HOSTS : STORE_HOSTS;
    const hostname = Object.keys(hosts).find(host => hosts[host] === slug);
    if (!hostname) throw new Error("该门店尚未配置专属域名");
    target.hostname = hostname;
    target.searchParams.delete("store");
  } else target.searchParams.set("store", slug);
  // Never carry an old order, recipient, or credential challenge to another store.
  target.hash = "/login";
  location.assign(target.href);
}

export function canonicalizeStoreUrl(): void {
  if (typeof location === "undefined" || typeof history === "undefined") return;
  if (isAdminEntry() || hostStoreSlug(location.hostname || location.host || "") !== undefined) {
    const target = new URL(location.href);
    target.searchParams.delete("store");
    const [route, query = ""] = target.hash.split("?");
    const params = new URLSearchParams(query);
    params.delete("store");
    target.hash = route + (params.size ? `?${params}` : "");
    if (target.href !== location.href) history.replaceState(history.state, "", target.href);
    return;
  }
  if (!new URLSearchParams(location.search || "").has("store")) {
    history.replaceState(history.state, "", storeUrl(location.href));
  }
}

/** Move legacy pending writes only into the original store, preserving retries. */
export function adoptLegacyStoreStorage(): void {
  if (getStoreSlug() !== DEFAULT_STORE_SLUG) return;
  const prefixes = ["pilot:fronted:fund:", "pilot:fronted:admin:review:", "pilot:fronted:admin:message-pending:", "pilot:boss:web:intent:", "pilot:boss:web:checkout:", "pilot:boss:web:chat:", "pilot:boss:web:reservation-pending:", "pilot:provider:chat-pending:", "pilot:provider:chat-draft:", "pilot:provider:points-pending:"];
  for (const storage of [localStorage, sessionStorage]) {
    const pending: string[] = [];
    for (let index = 0; index < storage.length; index++) {
      const key = storage.key(index);
      if (key && prefixes.some((prefix) => key.startsWith(prefix))) pending.push(key);
    }
    for (const key of pending) {
      const value = storage.getItem(key);
      const existing = storage.getItem(storeStorageKey(key));
      if (value !== null && existing !== null && existing !== value)
        throw new Error("存在两份待核对交易，请先核对原门店的请求");
      if (value !== null && existing === null) storage.setItem(storeStorageKey(key), value);
      storage.removeItem(key);
    }
  }
}


/** SVG masters stay in source control; rendered brand slots use transparent PNGs. */
export function storeBrandLogo(store: { slug: string; logo_url?: string }, baseUrl: string): string {
  if (store.logo_url) return store.logo_url;
  // Only the two bundled stores own a brand asset; any other store must not borrow one.
  const filename = store.slug === DEFAULT_STORE_SLUG
    ? "brand.svg"
    : store.slug === "xinan"
      ? "xinan.png"
      : "platform.png";
  return `${baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`}${filename}`;
}
