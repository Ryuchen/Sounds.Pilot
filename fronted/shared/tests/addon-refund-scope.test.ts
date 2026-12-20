/// <reference types="node" />
import assert from "node:assert/strict"
import { existsSync } from "node:fs"
import { dirname, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import * as scope from "../src/addon-refund-scope.ts"

type Proposal = scope.AddonRefundProposal
type Role = scope.AddonRefundRole

const here = dirname(fileURLToPath(import.meta.url))
const frontedDir = resolve(here, "../..")

function memoryStorage(initial: Record<string, string> = {}) {
  const values = new Map(Object.entries(initial))
  return {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => { values.set(key, value) },
    removeItem: (key: string) => { values.delete(key) },
  }
}

function pendingDecision(storage: ReturnType<typeof memoryStorage>, key: string) {
  const value = scope.readPendingAddonRefundDecision(storage, key)
  assert.ok(value && value !== "invalid")
  return value
}

function proposal(overrides: Partial<Proposal> = {}): Proposal {
  return {
    id: 21,
    payment_id: 11,
    case_id: 31,
    addon_name: "测试加购",
    amount_raw: 50,
    provider_burden_raw: 50,
    provider_income_retained_raw: 50,
    explanation: "测试方案",
    status: "PENDING",
    refund_executed: false,
    decisions: [
      { account_id: 7, role: "PROVIDER", accepted: null, decided_at: null },
      { account_id: 1, role: "BOSS", accepted: null, decided_at: null },
    ],
    participants: [
      { account_id: 7, share_plan: [{ segment_id: 101, basis: 100, refund_basis: 50, burden: 50 }] },
      { account_id: 8, share_plan: [{ segment_id: 102, basis: 80, refund_basis: 0, burden: 0 }] },
    ],
    ...overrides,
  }
}

function clientWith(getProposal: () => Proposal | Promise<Proposal>, postProposal?: (path: string, payload: unknown) => Proposal | Promise<Proposal>) {
  const gets: string[] = []
  const posts: { path: string; payload: unknown }[] = []
  return {
    gets,
    posts,
    client: {
      async get<T>(path: string): Promise<T> {
        gets.push(path)
        return await getProposal() as T
      },
      async post<T>(path: string, payload: unknown): Promise<T> {
        posts.push({ path, payload })
        if (!postProposal) throw new Error("unexpected post")
        return await postProposal(path, payload) as T
      },
    },
  }
}

function decide(row: Proposal, accountId: number, accepted: boolean | null): Proposal {
  return {
    ...row,
    decisions: row.decisions.map(item =>
      item.account_id === accountId ? { ...item, accepted, decided_at: accepted === null ? null : "2026-11-24T10:00:00Z" } : item,
    ),
  }
}

test("陪玩确认绑定已核对的百分位钱包扣款金额", async () => {
  const withWalletDebit = (wallet_deduction_raw: number) => proposal({
    coin_units_per_coin: 100,
    participants: [{ account_id: 7, wallet_deduction_raw,
      share_plan: [{ segment_id: 101, basis: 100, refund_basis: 50, burden: 50 }] }],
  })
  const reviewed = withWalletDebit(1)
  const rows = scope.proposalScope(reviewed, "provider", 7)
  const scopeKey = scope.proposalScopeKey(rows, scope.ownAddonRefundDeductions(reviewed, "provider", 7))
  const changed = clientWith(() => withWalletDebit(2))
  const same = clientWith(() => reviewed, () => decide(reviewed, 7, true))
  const args = { storage: memoryStorage(), key: "decision", orderId: 5, accountId: 7, role: "provider" as const,
    decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }
  assert.throws(() => scope.proposalScope(withWalletDebit(-1), "provider", 7), /钱包扣款/)
  await assert.rejects(scope.recordAddonRefundDecision({ ...args, client: changed.client }), /钱包扣款已变化/)
  assert.equal(changed.posts.length, 0)
  await scope.recordAddonRefundDecision({ ...args, client: same.client })
  assert.equal(same.posts.length, 1)
})

test("陪玩确认分辨只扣钱包和由押金补足的方案", async () => {
  const share = { account_id: 7, share_plan: [{ segment_id: 101, basis: 500, refund_basis: 300, burden: 300 }] }
  const token = "a".repeat(64)
  const reviewed = proposal({ coin_units_per_coin: 100, cash_deposit_consent_token: token,
    participants: [{ ...share, wallet_or_deposit_deduction_raw: 196 }] })
  const rows = scope.proposalScope(reviewed, "provider", 7)
  const scopeKey = scope.proposalScopeKey(rows, scope.ownAddonRefundDeductions(reviewed, "provider", 7))
  const changed = clientWith(() => ({ ...reviewed, participants: [{ ...share, wallet_deduction_raw: 196 }] }))
  await assert.rejects(scope.recordAddonRefundDecision({ client: changed.client, storage: memoryStorage(),
    key: "decision", orderId: 5, accountId: 7, role: "provider", scopeKey,
    decision: { paymentId: 11, proposalId: 21, accepted: true } }), /押金补足已变化/)
  assert.equal(changed.posts.length, 0)
  const same = clientWith(() => reviewed, () => decide(reviewed, 7, true))
  await scope.recordAddonRefundDecision({ client: same.client, storage: memoryStorage(), key: "decision",
    orderId: 5, accountId: 7, role: "provider", scopeKey, decision: { paymentId: 11, proposalId: 21, accepted: true } })
  assert.deepEqual(same.posts.map(row => row.payload), [{ accepted: true, cash_deposit_consent_token: token }])
  const executed = { ...reviewed, refund_executed: true,
    participants: [{ ...share, wallet_or_deposit_deduction_raw: 196, wallet_deduction_raw: 71, deposit_deduction_raw: 125 }] }
  assert.deepEqual(scope.proposalScope(executed, "provider", 7), rows)
  const executedShare = executed.participants[0]
  assert.ok(executedShare)
  executedShare.deposit_deduction_raw = 124
  assert.throws(() => scope.proposalScope(executed, "provider", 7), /押金补足暂无法核对/)
})

test("跨付款待结按精确金额核对，改绑付款后保留原决定待核", async () => {
  const share = { account_id: 7, burden_raw: 1500, addon_pending_deduction_raw: 1407, main_pending_deduction_raw: 93,
    share_plan: [{ segment_id: 101, basis: 1500, refund_basis: 1500, burden: 1500 }],
    addon_deductions: [{ payment_id: 11, addon_name: "本笔", segment_id: 101, amount_raw: 1395 },
      { payment_id: 12, addon_name: "同段加购", segment_id: 101, amount_raw: 12 }] }
  const reviewed = proposal({ coin_units_per_coin: 100, amount_raw: 1500, provider_burden_raw: 1500, participants: [share] })
  const rows = scope.proposalScope(reviewed, "provider", 7)
  const scopeKey = scope.proposalScopeKey(rows, scope.ownAddonRefundDeductions(reviewed, "provider", 7))
  // 这条用例只改第二笔加购的付款单号，原名目必然存在。
  const [firstDeduction, secondDeduction] = share.addon_deductions
  assert.ok(firstDeduction && secondDeduction)
  const changed = clientWith(() => ({ ...reviewed, participants: [{ ...share,
    addon_deductions: [firstDeduction, { ...secondDeduction, payment_id: 13 }] }] }))
  await assert.rejects(scope.recordAddonRefundDecision({ client: changed.client, storage: memoryStorage(),
    key: "decision", orderId: 5, accountId: 7, role: "provider", scopeKey,
    decision: { paymentId: 11, proposalId: 21, accepted: true } }), /待结承担已变化/)
  assert.equal(changed.posts.length, 0)
  assert.throws(() => scope.proposalScope({ ...reviewed, participants: [{ ...share, main_pending_deduction_raw: 92 }] },
    "provider", 7), /跨付款待结承担暂无法核对/)
})

test("角色边界：老板不计算陪玩扣款且不发送押金补足确认令牌", async () => {
  const token = "b".repeat(64)
  const row = proposal({
    coin_units_per_coin: 100,
    cash_deposit_consent_token: token,
    participants: [
      {
        account_id: 7,
        wallet_or_deposit_deduction_raw: 196,
        share_plan: [{ segment_id: 101, basis: 500, refund_basis: 300, burden: 300 }],
      },
      {
        account_id: 8,
        wallet_deduction_raw: -1, // 陪玩侧非法扣款不应阻断老板对共享履约段的核对
        share_plan: [{ segment_id: 102, basis: 200, refund_basis: 0, burden: 0 }],
      },
    ],
  })
  assert.deepEqual(scope.ownAddonRefundDeductions(row, "boss", 1), {
    walletDebit: 0,
    depositDebit: 0,
    combined: 0,
    cashConsent: undefined,
    pending: [],
    mainPending: 0,
  })
  const bossRows = scope.proposalScope(row, "boss", 1)
  assert.deepEqual(bossRows.map(item => [item.accountId, item.segmentId]), [[7, 101], [8, 102]])
  const bossScopeKey = scope.proposalScopeKey(bossRows)
  assert.doesNotMatch(bossScopeKey, /wallet|pending/)

  const fake = clientWith(() => row, () => decide(row, 1, true))
  await scope.recordAddonRefundDecision({
    client: fake.client,
    storage: memoryStorage(),
    key: "decision",
    orderId: 5,
    accountId: 1,
    role: "boss",
    decision: { paymentId: 11, proposalId: 21, accepted: true },
    scopeKey: bossScopeKey,
  })
  assert.deepEqual(fake.posts.map(item => item.payload), [{ accepted: true }])
})

test("角色边界：老板只校验退款总额，陪玩额外校验本人承担与拟保留收益", async () => {
  const withoutProviderAmounts = {
    ...proposal(),
    provider_burden_raw: null as unknown as number,
    provider_income_retained_raw: null as unknown as number,
  }
  assert.equal(scope.addonRefundAmountsKnown(withoutProviderAmounts, "boss"), true)
  assert.equal(scope.addonRefundAmountsKnown(withoutProviderAmounts, "provider"), false)

  const bossScopeKey = scope.proposalScopeKey(scope.proposalScope(withoutProviderAmounts, "boss", 1))
  const bossClient = clientWith(() => withoutProviderAmounts, () => decide(withoutProviderAmounts, 1, true))
  await scope.recordAddonRefundDecision({
    client: bossClient.client,
    storage: memoryStorage(),
    key: "decision",
    orderId: 5,
    accountId: 1,
    role: "boss",
    decision: { paymentId: 11, proposalId: 21, accepted: true },
    scopeKey: bossScopeKey,
  })
  assert.equal(bossClient.posts.length, 1)

  const providerScopeKey = scope.proposalScopeKey(scope.proposalScope(withoutProviderAmounts, "provider", 7))
  const providerClient = clientWith(() => withoutProviderAmounts)
  await assert.rejects(scope.recordAddonRefundDecision({
    client: providerClient.client,
    storage: memoryStorage(),
    key: "decision",
    orderId: 5,
    accountId: 7,
    role: "provider",
    decision: { paymentId: 11, proposalId: 21, accepted: true },
    scopeKey: providerScopeKey,
  }), /方案金额暂无法核对/)
  assert.equal(providerClient.posts.length, 0)
})

test("收敛守卫：boss 与 provider 不再保留重复副本且 @pilot/shared 统一导出", async () => {
  const removedDuplicates = [
    "boss/src/business/addon-refund-scope.ts",
    "boss/src/business/addon-refund-proposals.tsx",
    "provider/src/lib/addon-refund-scope.ts",
    "provider/src/components/AddonRefundProposals.tsx",
    "shared/src/addon-refund-decision.ts",
  ]
  for (const rel of removedDuplicates) {
    assert.equal(existsSync(resolve(frontedDir, rel)), false, `${rel} must be removed after convergence`)
  }
  const shared = await import("@pilot/shared")
  for (const symbol of [
    "AddonRefundProposals",
    "proposalScope",
    "ownAddonRefundDeductions",
    "proposalScopeKey",
    "recordAddonRefundDecision",
  ] as const) {
    assert.ok(symbol in shared, `@pilot/shared must export ${symbol}`)
  }
})

for (const role of ["boss", "provider"] as const satisfies readonly Role[]) {
  const accountId = role === "boss" ? 1 : 7

  test(`${role}: 老板看到全部责任段，陪玩只看到本人责任段`, () => {
    const row = proposal()
    assert.deepEqual(scope.proposalScope(row, "boss", 1).map(item => [item.accountId, item.segmentId]), [[7, 101], [8, 102]])
    assert.deepEqual(scope.proposalScope(row, "provider", 7).map(item => [item.accountId, item.segmentId]), [[7, 101]])
    assert.notEqual(
      scope.proposalScopeKey(scope.proposalScope(row, role, accountId)),
      scope.proposalScopeKey(scope.proposalScope(proposal({ payment_id: 12, participants: [
        { account_id: 7, share_plan: [{ segment_id: 202, basis: 100, refund_basis: 50, burden: 50 }] },
      ] }), role, accountId)),
    )
  })

  test(`${role}: 方案列表保留多笔付款目标，详情不能串到另一笔付款`, async () => {
    const targets = [
      { payment_id: 11, proposal_id: 21, status: "PENDING", my_accepted: null },
      { payment_id: 12, proposal_id: 22, status: "PENDING", my_accepted: null },
    ]
    const listClient = { async get<T>(): Promise<T> { return targets as T } }
    const fake = clientWith(() => proposal({ id: 22, payment_id: 12 }))
    assert.deepEqual(await scope.loadAddonRefundProposalTargets(listClient, 5), targets)
    await assert.rejects(scope.loadAddonRefundProposal(fake.client, 5, 11, 22, accountId, role), /无法核对/)
  })

  test(`${role}: 缺失、重复或未知金额的履约段不能用于确认`, () => {
    assert.throws(() => scope.proposalScope(proposal({ participants: undefined }), role, accountId), /履约段/)
    assert.throws(() => scope.proposalScope(proposal({ participants: [
      { account_id: 7, share_plan: [{ segment_id: 101, basis: 100, refund_basis: 50 }] },
    ] }), role, accountId), /金额/)
    assert.throws(() => scope.proposalScope(proposal({ participants: [
      { account_id: 7, share_plan: [
        { segment_id: 101, basis: 100, refund_basis: 50, burden: 50 },
        { segment_id: 101, basis: 100, refund_basis: 50, burden: 50 },
      ] },
    ] }), role, accountId), /重复/)
  })

  test(`${role}: 必须逐项勾选且不能勾选方案外履约段`, () => {
    const rows = scope.proposalScope(proposal(), role, accountId)
    if (role === "boss") {
      assert.equal(scope.scopeSelectionComplete(rows, new Set(["7:101"])), false)
      assert.equal(scope.scopeSelectionComplete(rows, new Set(["7:101", "8:102"])), true)
      assert.equal(scope.scopeSelectionComplete(rows, new Set(["7:101", "8:102", "9:999"])), false)
    } else {
      assert.equal(scope.scopeSelectionComplete(rows, new Set()), false)
      assert.equal(scope.scopeSelectionComplete(rows, new Set(["7:101"])), true)
      assert.equal(scope.scopeSelectionComplete(rows, new Set(["7:101", "9:999"])), false)
    }
  })

  test(`${role}: 结果未知后保留原目标、原决定和原履约段并按原路径重试`, async () => {
    const storage = memoryStorage()
    const pending = proposal()
    const accepted = decide(pending, accountId, true)
    let attempts = 0
    const fake = clientWith(
      () => pending,
      () => {
        attempts += 1
        if (attempts === 1) throw new Error("network unknown")
        return accepted
      },
    )
    const args = {
      client: fake.client,
      storage,
      key: "decision",
      orderId: 5,
      accountId,
      role,
      decision: { paymentId: 11, proposalId: 21, accepted: true },
      scopeKey: scope.proposalScopeKey(scope.proposalScope(pending, role, accountId)),
    }
    await assert.rejects(scope.recordAddonRefundDecision(args), /network unknown/)
    const saved = pendingDecision(storage, "decision")
    assert.equal(saved.paymentId, 11)
    assert.equal(saved.proposalId, 21)
    assert.equal(saved.accepted, true)
    assert.ok(saved.scopeKey)

    await scope.recordAddonRefundDecision(args)
    assert.equal(fake.posts.length, 2)
    assert.deepEqual(fake.posts.map(item => item.path), [
      "/orders/orders/5/addons/payments/11/refund-proposals/21/",
      "/orders/orders/5/addons/payments/11/refund-proposals/21/",
    ])
    assert.deepEqual(fake.posts.map(item => item.payload), [{ accepted: true }, { accepted: true }])
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 刷新后先 GET 核对已记录决定，履约段失效也不重复 POST`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, scopeKey }) })
    const accepted = { ...decide(pending, accountId, true), participants: undefined }
    const fake = clientWith(() => accepted)
    await scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true } })
    assert.equal(fake.gets.length, 1)
    assert.equal(fake.posts.length, 0)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 核对第二笔付款的原决定只读，明确重试才提交原内容`, async () => {
    const pending = proposal({ id: 22, payment_id: 12, case_id: 32 })
    const recorded = decide(pending, accountId, true)
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const decision = { paymentId: 12, proposalId: 22, caseId: 32, accepted: true, scopeKey }
    const original = JSON.stringify(decision)
    const path = "/orders/orders/5/addons/payments/12/refund-proposals/22/"
    const storage = memoryStorage({ decision: original })
    const fake = clientWith(() => pending, () => recorded)
    const args = { client: fake.client, storage, key: "decision", orderId: 5, accountId, role, decision, scopeKey }

    const unchecked = await scope.recordAddonRefundDecision({ ...args, mode: "check" })
    assert.equal(scope.ownAddonRefundDecision(unchecked, accountId, role), null)
    assert.deepEqual(fake.gets, [path])
    assert.equal(fake.posts.length, 0)
    assert.equal(storage.getItem("decision"), original)

    await scope.recordAddonRefundDecision({ ...args, mode: "retry" })
    assert.deepEqual(fake.gets, [path, path])
    assert.deepEqual(fake.posts, [{ path, payload: { accepted: true } }])
    assert.equal(storage.getItem("decision"), null)

    const committed = clientWith(() => recorded)
    const refreshedStorage = memoryStorage({ decision: original })
    const restored = await scope.recordAddonRefundDecision({ ...args, client: committed.client,
      storage: refreshedStorage, scopeKey: undefined, mode: "check" })
    assert.equal(scope.ownAddonRefundDecision(restored, accountId, role), true)
    assert.deepEqual(committed.gets, [path])
    assert.equal(committed.posts.length, 0)
    assert.equal(refreshedStorage.getItem("decision"), null)
  })

  test(`${role}: 核对拒绝错付款、错工单、异店和无权并保留原凭证`, async () => {
    const original = { paymentId: 12, proposalId: 22, caseId: 32, accepted: true }
    const pending = proposal({ id: 22, payment_id: 12, case_id: 32 })
    const rejected: [() => Proposal, RegExp][] = [
      [() => ({ ...pending, payment_id: 11 }), /无法核对/],
      [() => ({ ...pending, case_id: 31 }), /工单轮次/],
      [() => ({ ...pending, decisions: [] }), /本人确认记录/],
      [() => { throw Object.assign(new Error("门店不一致"), { status: 401 }) }, /门店不一致/],
      [() => { throw Object.assign(new Error("无权查看"), { status: 403 }) }, /无权查看/],
      [() => { throw Object.assign(new Error("方案不存在"), { status: 404 }) }, /方案不存在/],
    ]
    for (const [get, message] of rejected) {
      const fake = clientWith(get)
      const storage = memoryStorage({ decision: JSON.stringify(original) })
      await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
        accountId, role, decision: original, mode: "check" }), message)
      assert.equal(fake.posts.length, 0)
      assert.deepEqual(pendingDecision(storage, "decision"), original)
    }
  })

  test(`${role}: 原付款、方案或决定不同不能覆盖待核对凭证`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, scopeKey }) })
    const fake = clientWith(() => pending)
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 12, proposalId: 21, accepted: true }, scopeKey }), /原付款/)
    assert.equal(fake.gets.length, 0)
    assert.equal(fake.posts.length, 0)
    assert.equal(pendingDecision(storage, "decision").paymentId, 11)
  })

  test(`${role}: 刷新后履约段变化会阻止提交并保留原凭证`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, scopeKey }) })
    const changed = proposal({ participants: [
      { account_id: 7, share_plan: [{ segment_id: 999, basis: 100, refund_basis: 50, burden: 50 }] },
      { account_id: 8, share_plan: [{ segment_id: 102, basis: 80, refund_basis: 0, burden: 0 }] },
    ] })
    const fake = clientWith(() => changed)
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /履约段已变化/)
    assert.equal(fake.posts.length, 0)
    assert.equal(pendingDecision(storage, "decision").scopeKey, scopeKey)
  })

  test(`${role}: 历史已执行状态只用于核对，不产生执行请求`, async () => {
    const executed = proposal({ refund_executed: true })
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(executed, role, accountId))
    const storage = memoryStorage()
    const fake = clientWith(() => executed)
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /已结束/)
    assert.equal(fake.posts.length, 0)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 旧版无履约段凭证只在 GET 确认原决定后清除`, async () => {
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true }) })
    const accepted = { ...decide(proposal(), accountId, true), participants: undefined }
    const fake = clientWith(() => accepted)
    await scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true } })
    assert.equal(fake.posts.length, 0)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: POST 回执不匹配时保留凭证，供下次先 GET 恢复`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage()
    const fake = clientWith(() => pending, () => proposal({ payment_id: 12 }))
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /尚待核对/)
    assert.equal(pendingDecision(storage, "decision").paymentId, 11)
  })

  test(`${role}: 金额未知或损坏凭证都不会发起 POST`, async () => {
    const unknown = proposal({ amount_raw: Number.NaN })
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(unknown, role, accountId))
    const storage = memoryStorage()
    const fake = clientWith(() => unknown)
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /金额/)
    assert.equal(fake.posts.length, 0)
    assert.notEqual(scope.readPendingAddonRefundDecision(storage, "decision"), null)

    const broken = memoryStorage({ decision: "{broken" })
    const blocked = clientWith(() => unknown)
    await assert.rejects(scope.recordAddonRefundDecision({ client: blocked.client, storage: broken, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /凭证无法读取/)
    assert.equal(blocked.gets.length, 0)
    assert.equal(blocked.posts.length, 0)
  })

  test(`${role}: 决定绑定对应角色的全部可见履约段`, async () => {
    const pending = proposal()
    const accepted = { ...decide(pending, accountId, true), status: role === "boss" ? "PENDING" as const : "PENDING" as const }
    const storage = memoryStorage()
    const rows = scope.proposalScope(pending, role, accountId)
    const fake = clientWith(() => pending, () => accepted)
    await scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true },
      scopeKey: scope.proposalScopeKey(rows) })
    assert.equal(fake.posts.length, 1)
    assert.equal(rows.length, role === "boss" ? 2 : 1)
    assert.deepEqual(fake.posts[0]?.payload, { accepted: true })
  })

  test(`${role}: 损坏或重复的方案列表不能进入选择`, async () => {
    const duplicate = [
      { payment_id: 11, proposal_id: 21, status: "PENDING", my_accepted: null },
      { payment_id: 11, proposal_id: 21, status: "PENDING", my_accepted: null },
    ]
    await assert.rejects(scope.loadAddonRefundProposalTargets(
      { async get<T>(): Promise<T> { return duplicate as T } }, 5), /无法读取/)
    await assert.rejects(scope.loadAddonRefundProposalTargets(
      { async get<T>(): Promise<T> { return [{ payment_id: 11, proposal_id: 21, status: "PENDING" }] as T } }, 5), /无法读取/)
  })

  test(`${role}: 详情缺少工单或声明了错单时拒绝读取`, async () => {
    const missingCase = proposal({ case_id: undefined })
    await assert.rejects(scope.loadAddonRefundProposal(clientWith(() => missingCase).client, 5, 11, 21, accountId, role), /无法核对/)
    const wrongOrder = proposal({ order_id: 6 })
    await assert.rejects(scope.loadAddonRefundProposal(clientWith(() => wrongOrder).client, 5, 11, 21, accountId, role), /无法核对/)
  })

  test(`${role}: GET 认证或跨店拒绝不会留下新的写锁`, async () => {
    for (const status of [401, 403]) {
      const storage = memoryStorage()
      const pending = proposal()
      const fake = clientWith(() => { throw Object.assign(new Error("denied"), { status }) })
      await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
        accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true },
        scopeKey: scope.proposalScopeKey(scope.proposalScope(pending, role, accountId)) }), /denied/)
      assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
      assert.equal(fake.posts.length, 0)
    }
  })

  test(`${role}: 已有未知凭证遇到认证拒绝时保留原锁`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, caseId: 31, scopeKey }) })
    const fake = clientWith(() => { throw Object.assign(new Error("expired"), { status: 401 }) })
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /expired/)
    assert.equal(pendingDecision(storage, "decision").caseId, 31)
  })

  test(`${role}: POST 认证拒绝不会留下尚未提交的写锁`, async () => {
    const storage = memoryStorage()
    const pending = proposal()
    const fake = clientWith(() => pending, () => { throw Object.assign(new Error("forbidden"), { status: 403 }) })
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true },
      scopeKey: scope.proposalScopeKey(scope.proposalScope(pending, role, accountId)) }), /forbidden/)
    assert.equal(fake.posts.length, 1)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 已有未知凭证在 POST 认证拒绝后仍保留原锁`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, caseId: 31, scopeKey }) })
    const fake = clientWith(() => pending, () => { throw Object.assign(new Error("expired"), { status: 401 }) })
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /expired/)
    assert.equal(fake.posts.length, 1)
    assert.equal(pendingDecision(storage, "decision").caseId, 31)
  })

  test(`${role}: 原工单轮次变化会阻止重试并保留原凭证`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true, caseId: 31, scopeKey }) })
    const fake = clientWith(() => proposal({ case_id: 32 }))
    await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /工单轮次/)
    assert.equal(fake.posts.length, 0)
    assert.equal(pendingDecision(storage, "decision").caseId, 31)
  })

  test(`${role}: POST 回执的工单、状态或执行标志损坏时继续保留写锁`, async () => {
    const pending = proposal()
    const accepted = decide(pending, accountId, true)
    for (const receipt of [
      { ...accepted, case_id: 32 },
      { ...accepted, status: "DONE" },
      { ...accepted, refund_executed: "true" },
    ]) {
      const storage = memoryStorage()
      const fake = clientWith(() => pending, () => receipt as Proposal)
      await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
        accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true },
        scopeKey: scope.proposalScopeKey(scope.proposalScope(pending, role, accountId)) }), /尚待核对|无法核对/)
      assert.equal(pendingDecision(storage, "decision").caseId, 31)
    }
  })

  test(`${role}: POST 回执金额变化、未知或不可能的成功状态不清凭证`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const accepted = decide(pending, accountId, true)
    const receipts = [
      { ...accepted, amount_raw: null },
      { ...accepted, amount_raw: 999 },
      ...(role === "provider" ? [
        { ...accepted, provider_burden_raw: null },
        { ...accepted, provider_burden_raw: 999 },
        { ...accepted, provider_income_retained_raw: null },
        { ...accepted, provider_income_retained_raw: 999 },
      ] : []),
      { ...accepted, status: "SUPERSEDED" },
      { ...accepted, status: "REJECTED" },
      { ...accepted, status: "ACCEPTED" },
      { ...accepted, status: "PENDING", decisions: accepted.decisions.map(row => ({ ...row, accepted: true })) },
      { ...accepted, refund_executed: true },
    ]
    for (const receipt of receipts) {
      const storage = memoryStorage()
      const fake = clientWith(() => pending, () => receipt as Proposal)
      await assert.rejects(scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
        accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey }), /尚待核对/)
      assert.equal(fake.posts.length, 1)
      const saved = pendingDecision(storage, "decision")
      assert.equal(saved.caseId, 31)
      assert.equal(saved.paymentId, 11)
      assert.equal(saved.proposalId, 21)
      assert.equal(saved.accepted, true)
      assert.equal(saved.scopeKey, scopeKey)
    }
  })

  test(`${role}: 异议 POST 只接受对应的已记录拒绝回执`, async () => {
    const pending = proposal()
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const rejected = { ...decide(pending, accountId, false), status: "REJECTED" as const }
    const storage = memoryStorage()
    const fake = clientWith(() => pending, () => rejected)
    await scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: false }, scopeKey })
    assert.equal(fake.posts.length, 1)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 重复核对同一已确认决定只读取不再次 POST`, async () => {
    const pending = proposal()
    const accepted = decide(pending, accountId, true)
    const storage = memoryStorage()
    let reads = 0
    const fake = clientWith(() => ++reads === 1 ? pending : accepted, () => accepted)
    const args = { client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true },
      scopeKey: scope.proposalScopeKey(scope.proposalScope(pending, role, accountId)) }
    await scope.recordAddonRefundDecision(args)
    await scope.recordAddonRefundDecision(args)
    assert.equal(fake.posts.length, 1)
    assert.equal(reads, 2)
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })

  test(`${role}: 旧版待核对凭证在重新勾选履约段后补存范围，不更换原决定`, async () => {
    const pending = proposal()
    const accepted = decide(pending, accountId, true)
    const storage = memoryStorage({ decision: JSON.stringify({ paymentId: 11, proposalId: 21, accepted: true }) })
    const scopeKey = scope.proposalScopeKey(scope.proposalScope(pending, role, accountId))
    const fake = clientWith(() => pending, () => accepted)
    await scope.recordAddonRefundDecision({ client: fake.client, storage, key: "decision", orderId: 5,
      accountId, role, decision: { paymentId: 11, proposalId: 21, accepted: true }, scopeKey })
    assert.equal(fake.posts.length, 1)
    assert.deepEqual(fake.posts[0]?.payload, { accepted: true })
    assert.equal(scope.readPendingAddonRefundDecision(storage, "decision"), null)
  })
}
