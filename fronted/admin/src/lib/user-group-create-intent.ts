export type UserGroupCreateIntent = {
  name: string
  client_request_id: string
}

export type UserGroupCreateContext = {
  storeSlug: string
  sessionId: string
}

export type UserGroupCreateStorage = Pick<Storage, "getItem" | "setItem" | "removeItem">

const INTENT_KEYS = ["client_request_id", "name", "sessionId", "storeSlug", "version"] as const
const REQUEST_ID = /^[A-Za-z0-9-]{1,64}$/
const READ_UNAVAILABLE = "无法读取本机待核对建群记录，请检查会话存储后重试。"
const READ_CORRUPT = "本机待核对建群记录无法读取，已阻止新建；请先核对用户群列表。"
const WRITE_UNAVAILABLE = "浏览器无法保存建群请求，本次未提交；请检查会话存储后重试。"
const CLEAR_UNAVAILABLE = "本机待核对建群记录未能清除，请检查会话存储后刷新核对。"

export type UserGroupCreateStorageErrorCode =
  | "read_unavailable"
  | "read_corrupt"
  | "write_unavailable"
  | "clear_unavailable"
  | "intent_conflict"

export class UserGroupCreateStorageError extends Error {
  readonly code: UserGroupCreateStorageErrorCode
  constructor(code: UserGroupCreateStorageErrorCode, message: string) {
    super(message)
    this.name = "UserGroupCreateStorageError"
    this.code = code
  }
}

export function blockingUserGroupCreateStorageMessage(cause: unknown) {
  if (!(cause instanceof UserGroupCreateStorageError)) return null
  return cause.code === "read_unavailable" || cause.code === "read_corrupt" || cause.code === "intent_conflict"
    ? cause.message
    : null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

function exactKeys(value: Record<string, unknown>, expected: readonly string[]) {
  const actual = Object.keys(value).sort()
  const keys = [...expected].sort()
  return actual.length === keys.length && actual.every((key, index) => key === keys[index])
}

export function normalizeUserGroupName(value: string) {
  return value.trim()
}

export function userGroupCreateStorageKey(storeSlug: string, sessionId: string) {
  return `pilot:admin:group-create:${storeSlug}:${sessionId}`
}

export function sameUserGroupCreateIntent(left: UserGroupCreateIntent, right: UserGroupCreateIntent) {
  return left.name === right.name && left.client_request_id === right.client_request_id
}

export function parseUserGroupCreateIntent(
  raw: string | null,
  context: UserGroupCreateContext,
): UserGroupCreateIntent | null {
  if (raw === null) return null
  let value: unknown
  try {
    value = JSON.parse(raw)
  } catch {
    throw new UserGroupCreateStorageError("read_corrupt", READ_CORRUPT)
  }
  if (!isRecord(value) || !exactKeys(value, INTENT_KEYS) || value.version !== 1 ||
      typeof value.storeSlug !== "string" || value.storeSlug !== context.storeSlug ||
      typeof value.sessionId !== "string" || value.sessionId !== context.sessionId ||
      typeof value.client_request_id !== "string" || !REQUEST_ID.test(value.client_request_id) ||
      typeof value.name !== "string") {
    throw new UserGroupCreateStorageError("read_corrupt", READ_CORRUPT)
  }
  const name = normalizeUserGroupName(value.name)
  if (!name || name.length > 80 || name !== value.name) {
    throw new UserGroupCreateStorageError("read_corrupt", READ_CORRUPT)
  }
  return { name, client_request_id: value.client_request_id }
}

export function readUserGroupCreateIntent(
  storage: UserGroupCreateStorage | null,
  key: string,
  context: UserGroupCreateContext,
): UserGroupCreateIntent | null {
  if (!storage) throw new UserGroupCreateStorageError("read_unavailable", READ_UNAVAILABLE)
  let raw: string | null
  try {
    raw = storage.getItem(key)
  } catch {
    throw new UserGroupCreateStorageError("read_unavailable", READ_UNAVAILABLE)
  }
  return parseUserGroupCreateIntent(raw, context)
}

export function rememberUserGroupCreateIntent(
  storage: UserGroupCreateStorage | null,
  key: string,
  intent: UserGroupCreateIntent,
  context: UserGroupCreateContext,
) {
  if (!storage) throw new UserGroupCreateStorageError("write_unavailable", WRITE_UNAVAILABLE)
  let raw: string | null
  try {
    raw = storage.getItem(key)
  } catch {
    throw new UserGroupCreateStorageError("read_unavailable", READ_UNAVAILABLE)
  }
  if (raw !== null) {
    const existing = parseUserGroupCreateIntent(raw, context)
    if (existing && !sameUserGroupCreateIntent(existing, intent)) {
      throw new UserGroupCreateStorageError("intent_conflict", "本机已有另一笔待核对建群记录，已阻止提交；请先核对原建群。")
    }
    if (existing) return
  }
  const serialized = JSON.stringify({
    version: 1,
    storeSlug: context.storeSlug,
    sessionId: context.sessionId,
    name: intent.name,
    client_request_id: intent.client_request_id,
  })
  try {
    storage.setItem(key, serialized)
    if (storage.getItem(key) !== serialized) throw new Error("readback")
  } catch {
    throw new UserGroupCreateStorageError("write_unavailable", WRITE_UNAVAILABLE)
  }
}

export function clearUserGroupCreateIntent(
  storage: UserGroupCreateStorage | null,
  key: string,
  expected: UserGroupCreateIntent,
  context: UserGroupCreateContext,
) {
  if (!storage) throw new UserGroupCreateStorageError("clear_unavailable", CLEAR_UNAVAILABLE)
  try {
    const raw = storage.getItem(key)
    if (raw !== null) {
      const current = parseUserGroupCreateIntent(raw, context)
      if (current && !sameUserGroupCreateIntent(current, expected)) throw new Error("mismatch")
    }
    storage.removeItem(key)
    if (storage.getItem(key) !== null) throw new Error("readback")
  } catch {
    throw new UserGroupCreateStorageError("clear_unavailable", CLEAR_UNAVAILABLE)
  }
}
