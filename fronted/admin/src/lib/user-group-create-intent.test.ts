import assert from "node:assert/strict"
import { test } from "node:test"
import {
  blockingUserGroupCreateStorageMessage,
  clearUserGroupCreateIntent,
  normalizeUserGroupName,
  parseUserGroupCreateIntent,
  readUserGroupCreateIntent,
  rememberUserGroupCreateIntent,
  UserGroupCreateStorageError,
  userGroupCreateStorageKey,
  type UserGroupCreateContext,
  type UserGroupCreateIntent,
} from "./user-group-create-intent.ts"

const context: UserGroupCreateContext = { storeSlug: "shenglang", sessionId: "session-1" }
const intent: UserGroupCreateIntent = { name: "周末活动群", client_request_id: "group-create-11111111-1111-4111-8111-111111111111" }

function memoryStorage() {
  const values = new Map<string, string>()
  return {
    values,
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => {
      values.set(key, value)
    },
    removeItem: (key: string) => {
      values.delete(key)
    },
  }
}

await test("建群名称按服务端规则保留规范化文本，存储键绑定门店与后台会话", () => {
  assert.equal(normalizeUserGroupName("  周末活动群  "), "周末活动群")
  assert.equal(userGroupCreateStorageKey("shenglang", "session-1"), "pilot:admin:group-create:shenglang:session-1")
  assert.notEqual(
    userGroupCreateStorageKey("shenglang", "session-1"),
    userGroupCreateStorageKey("shenglang", "session-2"),
  )
})

await test("只接受结构完整且属于当前门店和会话的待核对建群记录", () => {
  assert.equal(parseUserGroupCreateIntent(null, context), null)
  const raw = (value: unknown) => JSON.stringify(value)
  const valid = { version: 1, storeSlug: "shenglang", sessionId: "session-1", ...intent }
  assert.deepEqual(parseUserGroupCreateIntent(raw(valid), context), intent)
  const invalid = [
    "{",
    raw({ ...valid, version: 2 }),
    raw({ ...valid, storeSlug: "xingan" }),
    raw({ ...valid, sessionId: "session-2" }),
    raw({ version: 1, storeSlug: "shenglang", sessionId: "session-1", name: "群", client_request_id: "group-create-1", extra: true }),
    raw({ ...valid, client_request_id: undefined }),
    raw({ ...valid, client_request_id: "bad id" }),
    raw({ ...valid, name: " 带空格 " }),
    raw({ ...valid, name: "" }),
    raw({ ...valid, name: "长".repeat(81) }),
    raw({ ...valid, name: null }),
  ]
  for (const value of invalid) {
    assert.throws(() => parseUserGroupCreateIntent(value, context), /本机待核对建群记录无法读取/)
  }
})

await test("建群前写入原请求号与规范化名称，同内容可核对，异内容被阻止", () => {
  const storage = memoryStorage()
  const key = userGroupCreateStorageKey(context.storeSlug, context.sessionId)
  rememberUserGroupCreateIntent(storage, key, intent, context)
  const stored = JSON.parse(storage.getItem(key) || "null")
  assert.deepEqual(stored, {
    version: 1,
    storeSlug: "shenglang",
    sessionId: "session-1",
    name: "周末活动群",
    client_request_id: intent.client_request_id,
  })
  assert.equal(storage.values.size, 1, "只写入一条会话存储，不记录其他凭据或成员")
  assert.deepEqual(readUserGroupCreateIntent(storage, key, context), intent)

  rememberUserGroupCreateIntent(storage, key, intent, context)
  assert.equal(JSON.parse(storage.getItem(key) || "null").client_request_id, intent.client_request_id)

  const changed: UserGroupCreateIntent = { ...intent, client_request_id: "group-create-22222222-2222-4222-8222-222222222222" }
  assert.throws(() => rememberUserGroupCreateIntent(storage, key, changed, context), /已有另一笔待核对建群记录/)
  assert.deepEqual(readUserGroupCreateIntent(storage, key, context), intent, "不同内容不得覆盖原请求")
})

await test("核对成功仅清除匹配的原记录，不误删其他请求", () => {
  const storage = memoryStorage()
  const key = userGroupCreateStorageKey(context.storeSlug, context.sessionId)
  rememberUserGroupCreateIntent(storage, key, intent, context)
  const other: UserGroupCreateIntent = { ...intent, client_request_id: "group-create-22222222-2222-4222-8222-222222222222" }
  assert.throws(() => clearUserGroupCreateIntent(storage, key, other, context), /未能清除/)
  assert.deepEqual(readUserGroupCreateIntent(storage, key, context), intent)
  clearUserGroupCreateIntent(storage, key, intent, context)
  assert.equal(storage.getItem(key), null)
})

await test("受限、无响应或损坏的会话存储不被当作已保存或成功清除", () => {
  const key = userGroupCreateStorageKey(context.storeSlug, context.sessionId)
  assert.throws(() => readUserGroupCreateIntent(null, key, context), /无法读取本机待核对建群记录/)
  assert.throws(() => rememberUserGroupCreateIntent(null, key, intent, context), /本次未提交/)

  const unreadable = { getItem: () => { throw new Error("blocked") }, setItem: () => {}, removeItem: () => {} }
  assert.throws(() => readUserGroupCreateIntent(unreadable, key, context), /无法读取本机待核对建群记录/)
  assert.throws(() => rememberUserGroupCreateIntent(unreadable, key, intent, context), /无法读取本机待核对建群记录/)

  const noWrite = { getItem: () => null, setItem: () => {}, removeItem: () => {} }
  assert.throws(() => rememberUserGroupCreateIntent(noWrite, key, intent, context), /本次未提交/)

  const noRemove = memoryStorage()
  rememberUserGroupCreateIntent(noRemove, key, intent, context)
  const readOnlyStorage = {
    getItem: noRemove.getItem,
    setItem: noRemove.setItem,
    removeItem: () => {},
  }
  assert.throws(() => clearUserGroupCreateIntent(readOnlyStorage, key, intent, context), /未能清除/)
  assert.deepEqual(readUserGroupCreateIntent(noRemove, key, context), intent)

  const corrupt = memoryStorage()
  corrupt.setItem(key, "{")
  assert.throws(() => readUserGroupCreateIntent(corrupt, key, context), /无法读取/)
  assert.throws(() => rememberUserGroupCreateIntent(corrupt, key, intent, context), /无法读取/)
  assert.equal(corrupt.getItem(key), "{", "损坏记录不能被静默覆盖")
  assert.throws(() => clearUserGroupCreateIntent(corrupt, key, intent, context), /未能清除/)
  assert.equal(corrupt.getItem(key), "{")
})

await test("存储错误按类型编码区分阻塞新建与可重试失败", () => {
  const key = userGroupCreateStorageKey(context.storeSlug, context.sessionId)
  const capture = (run: () => void) => {
    try {
      run()
    } catch (cause) {
      if (!(cause instanceof UserGroupCreateStorageError)) throw cause
      return cause
    }
    assert.fail("expected UserGroupCreateStorageError")
  }

  const readUnavailable = capture(() => readUserGroupCreateIntent(null, key, context))
  assert.equal(readUnavailable.code, "read_unavailable")
  assert.equal(blockingUserGroupCreateStorageMessage(readUnavailable), readUnavailable.message)

  const corrupt = memoryStorage()
  corrupt.setItem(key, "{")
  const readCorrupt = capture(() => readUserGroupCreateIntent(corrupt, key, context))
  assert.equal(readCorrupt.code, "read_corrupt")
  assert.equal(blockingUserGroupCreateStorageMessage(readCorrupt), readCorrupt.message)

  const conflictStorage = memoryStorage()
  rememberUserGroupCreateIntent(conflictStorage, key, intent, context)
  const other: UserGroupCreateIntent = { ...intent, client_request_id: "group-create-22222222-2222-4222-8222-222222222222" }
  const conflict = capture(() => rememberUserGroupCreateIntent(conflictStorage, key, other, context))
  assert.equal(conflict.code, "intent_conflict")
  assert.equal(blockingUserGroupCreateStorageMessage(conflict), conflict.message)

  const noWrite = { getItem: () => null, setItem: () => {}, removeItem: () => {} }
  const writeUnavailable = capture(() => rememberUserGroupCreateIntent(noWrite, key, intent, context))
  assert.equal(writeUnavailable.code, "write_unavailable")
  assert.equal(blockingUserGroupCreateStorageMessage(writeUnavailable), null)

  const readOnlyStorage = { getItem: conflictStorage.getItem, setItem: conflictStorage.setItem, removeItem: () => {} }
  const clearUnavailable = capture(() => clearUserGroupCreateIntent(readOnlyStorage, key, intent, context))
  assert.equal(clearUnavailable.code, "clear_unavailable")
  assert.equal(blockingUserGroupCreateStorageMessage(clearUnavailable), null)
})
