import assert from "node:assert/strict"
import { test } from "node:test"
import { ApiError, type SessionUser } from "@pilot/shared"
import {
  STORE_CARD_REGISTER_PERMISSION,
  STORE_CARD_REGISTRAR_ROLE,
  STORE_CARD_VERIFIER_ROLE,
  STORE_CARD_VERIFY_PERMISSION,
  canRegisterStoreCardBank,
  canUseStoreCardFunding,
  canVerifyStoreCardBank,
  creditedHundredthsFromFen,
  normalizeOrderNo,
  normalizeRecipientRef,
  normalizeTradeNo,
  parsePositiveIdInput,
  parseRmbFenInput,
  parseStoreCardBankEntry,
  parseStoreCardCreditResult,
  parseStoreCardHistory,
  parseStoreCardPurchaseOrder,
  parseVersionInput,
  settledAtToIso,
  storeCardBankVerifyCheck,
  storeCardCoinText,
  storeCardCreditPostCheck,
  storeCardCreditRequestSignature,
  storeCardFundingScope,
  storeCardReversalVerifyCheck,
  storeCardRmbDetail,
  storeCardWriteBlockedReason,
  storeCardWriteUncertain,
  validateProofImage,
  type StoreCardBankEntry,
  type StoreCardBankVerification,
  type StoreCardPurchaseOrder,
} from "./store-card-funding.ts"

function userWith(
  roles: string[],
  permissions: string[],
  extras: Partial<SessionUser> = {},
): SessionUser {
  return {
    id: 7,
    roles: roles.map((code) => ({ code })),
    permissions,
    ...extras,
  }
}

const registrarUser = userWith(
  [STORE_CARD_REGISTRAR_ROLE],
  [STORE_CARD_REGISTER_PERMISSION],
)
const verifierUser = userWith(
  [STORE_CARD_VERIFIER_ROLE],
  [STORE_CARD_VERIFY_PERMISSION],
)

void test("专属角色与权限必须成对匹配，超级管理员不能绕过", () => {
  assert.equal(canRegisterStoreCardBank(registrarUser), true)
  assert.equal(canVerifyStoreCardBank(registrarUser), false)
  assert.equal(canRegisterStoreCardBank(verifierUser), false)
  assert.equal(canVerifyStoreCardBank(verifierUser), true)
  assert.equal(canUseStoreCardFunding(registrarUser), true)
  assert.equal(canUseStoreCardFunding(verifierUser), true)
  assert.equal(
    canUseStoreCardFunding({
      id: 1,
      is_superuser: true,
      roles: [{ code: "super_admin" }],
      permissions: [
        STORE_CARD_REGISTER_PERMISSION,
        STORE_CARD_VERIFY_PERMISSION,
      ],
    }),
    false,
  )
  assert.equal(
    canRegisterStoreCardBank(
      userWith([STORE_CARD_REGISTRAR_ROLE], [STORE_CARD_VERIFY_PERMISSION]),
    ),
    false,
  )
  assert.equal(
    canVerifyStoreCardBank(
      userWith([STORE_CARD_VERIFIER_ROLE], [STORE_CARD_REGISTER_PERMISSION]),
    ),
    false,
  )
  assert.equal(
    canRegisterStoreCardBank(
      userWith(["store_card_bank_registrar_extra"], [STORE_CARD_REGISTER_PERMISSION]),
    ),
    false,
  )
  assert.equal(canUseStoreCardFunding(null), false)
})

void test("会话作用域绑定门店、会话、账号与角色权限", () => {
  const base = storeCardFundingScope(registrarUser, "session-a", 1, "shenglang")
  assert.notEqual(
    base,
    storeCardFundingScope(registrarUser, "session-b", 1, "shenglang"),
  )
  assert.notEqual(
    base,
    storeCardFundingScope(registrarUser, "session-a", 2, "shenglang"),
  )
  assert.notEqual(
    base,
    storeCardFundingScope(registrarUser, "session-a", 1, "xinan"),
  )
  assert.notEqual(
    base,
    storeCardFundingScope(
      verifierUser,
      "session-a",
      1,
      "shenglang",
    ),
  )
  assert.notEqual(
    base,
    storeCardFundingScope(
      userWith(
        [STORE_CARD_REGISTRAR_ROLE],
        [STORE_CARD_REGISTER_PERMISSION, "wallet:view"],
      ),
      "session-a",
      1,
      "shenglang",
    ),
  )
})

void test("金额与字段输入严格按原单位校验", () => {
  assert.equal(parseRmbFenInput("3500"), 350000)
  assert.equal(parseRmbFenInput("3500.00"), 350000)
  assert.equal(parseRmbFenInput("0.01"), 1)
  assert.equal(parseRmbFenInput("14.333"), null)
  assert.equal(parseRmbFenInput("0"), null)
  assert.equal(parseRmbFenInput("-1"), null)
  assert.equal(parseRmbFenInput("1e3"), null)
  assert.equal(parseRmbFenInput("21474836.48"), null)
  assert.equal(creditedHundredthsFromFen(350000), 3_500_000)
  assert.equal(creditedHundredthsFromFen(0), null)
  assert.equal(storeCardCoinText(3_500_000, "浪花"), "35,000 浪花")
  assert.equal(storeCardCoinText(null, "浪花"), "—")
  assert.match(storeCardRmbDetail(350000), /^¥/)
  assert.match(storeCardRmbDetail(350000), /350000 分/)
  assert.equal(normalizeTradeNo("  abc-1  "), "abc-1")
  assert.equal(normalizeTradeNo(""), null)
  assert.equal(normalizeTradeNo("x".repeat(65)), null)
  assert.equal(normalizeOrderNo(" ORDER-1 "), "ORDER-1")
  assert.equal(normalizeRecipientRef("store:synthetic-receiver"), "store:synthetic-receiver")
  assert.equal(normalizeRecipientRef("has space"), null)
  assert.equal(parsePositiveIdInput("42"), 42)
  assert.equal(parsePositiveIdInput("042"), null)
  assert.equal(parseVersionInput("2147483648"), null)
  assert.equal(parseVersionInput("1"), 1)
  const local = "2026-12-01T10:30"
  assert.equal(settledAtToIso(local), new Date(local).toISOString())
  assert.equal(settledAtToIso("2026-12-01 10:30"), null)
})

void test("凭证只接受规定图片类型与 5MB 上限", () => {
  assert.equal(
    validateProofImage({ name: "a.png", size: 100, type: "image/png" }),
    "",
  )
  assert.match(
    validateProofImage({ name: "a.gif", size: 100, type: "image/gif" }),
    /仅支持/,
  )
  assert.match(
    validateProofImage({
      name: "a.png",
      size: 5 * 1024 * 1024 + 1,
      type: "image/png",
    }),
    /5MB/,
  )
  assert.match(validateProofImage(null), /请选择/)
})

function makeVerification(
  overrides: Partial<StoreCardBankVerification> = {},
): StoreCardBankVerification {
  return {
    id: 9,
    status: "VERIFIED",
    receipt_version: 2,
    trade_no: "T-1",
    bank_entry_id: 3,
    purchase_order_id: 5,
    verified_by_id: 20,
    verified_cycle: 4,
    verified_at: "2026-12-01T10:00:00Z",
    reversed_at: null,
    policy_version: 1,
    credit_id: null,
    ...overrides,
  }
}

function makeBankEntry(
  overrides: Partial<StoreCardBankEntry> = {},
): StoreCardBankEntry {
  return {
    id: 3,
    trade_no: "T-1",
    recipient_ref: "store:receiver",
    paid_fen: 350000,
    currency: "CNY",
    settled_at: "2026-12-01T10:00:00Z",
    settlement: "RECEIVED",
    version: 1,
    purchase_reference: "ORDER-1",
    reverses_trade_no: null,
    content_sha256: "a".repeat(64),
    proof_image_url: "/api/media/private/ticket-1/",
    recorded_by_id: 10,
    recorded_cycle: 3,
    recorded_at: "2026-12-01T10:05:00Z",
    checked_by_id: null,
    checked_cycle: null,
    checked_at: null,
    recorded_reversal_fen: 0,
    checked_reversal_fen: 0,
    verification: null,
    ...overrides,
  }
}

function makeOrder(
  overrides: Partial<StoreCardPurchaseOrder> = {},
): StoreCardPurchaseOrder {
  return {
    id: 5,
    order_no: "ORDER-1",
    kind: "OPENING",
    boss_id: 8,
    boss_cycle: 2,
    product_id: 6,
    product_version: 1,
    card_id: null,
    expected_fen: 350000,
    created_at: "2026-12-01T09:00:00Z",
    created_by_id: 20,
    created_cycle: 4,
    ...overrides,
  }
}

void test("核证与入卡前置条件按真实对象、金额、版本与经办校验", () => {
  const entry = makeBankEntry()
  const order = makeOrder()
  assert.equal(storeCardBankVerifyCheck(entry, order, 20).ok, true)
  assert.equal(storeCardBankVerifyCheck(entry, order, 10).ok, false)
  assert.equal(
    storeCardBankVerifyCheck(
      makeBankEntry({ recorded_reversal_fen: 100 }),
      order,
      20,
    ).ok,
    false,
  )
  assert.equal(
    storeCardBankVerifyCheck(entry, makeOrder({ expected_fen: 1 }), 20).ok,
    false,
  )
  assert.equal(
    storeCardBankVerifyCheck(
      makeBankEntry({ verification: undefined }),
      order,
      20,
    ).ok,
    false,
  )
  const verified = makeBankEntry({ verification: makeVerification() })
  assert.equal(storeCardCreditPostCheck(verified, order, 20).ok, true)
  assert.equal(storeCardCreditPostCheck(verified, order, 21).ok, false)
  assert.equal(
    storeCardCreditPostCheck(
      makeBankEntry({
        verification: makeVerification({ credit_id: 88 }),
      }),
      order,
      20,
    ).ok,
    false,
  )
  assert.equal(
    storeCardCreditPostCheck(
      makeBankEntry({
        verification: makeVerification({ status: "REVERSED" }),
      }),
      order,
      20,
    ).ok,
    false,
  )
  assert.equal(
    storeCardCreditPostCheck(
      makeBankEntry({
        verification: makeVerification({ policy_version: null }),
      }),
      order,
      20,
    ).ok,
    false,
  )
  assert.equal(
    storeCardCreditPostCheck(verified, makeOrder({ id: 99 }), 20).ok,
    false,
  )
  assert.equal(
    storeCardCreditPostCheck(
      makeBankEntry({
        recorded_reversal_fen: 1,
        verification: makeVerification(),
      }),
      order,
      20,
    ).ok,
    false,
  )
  const reversal = makeBankEntry({
    settlement: "REVERSED",
    purchase_reference: "",
    reverses_trade_no: "T-1",
    recorded_reversal_fen: null,
    checked_reversal_fen: null,
    verification: undefined,
  })
  assert.equal(storeCardReversalVerifyCheck(reversal, 20).ok, true)
  assert.equal(storeCardReversalVerifyCheck(reversal, 10).ok, false)
  assert.equal(
    storeCardReversalVerifyCheck({ ...reversal, version: 2 }, 20).ok,
    false,
  )
  assert.equal(
    storeCardReversalVerifyCheck(entry, 20).ok,
    false,
  )
  assert.equal(
    storeCardCreditRequestSignature(verified)?.includes("T-1"),
    true,
  )
  assert.equal(
    storeCardCreditRequestSignature(makeBankEntry()),
    null,
  )
})

void test("响应解析拒绝非私有凭证地址、损坏摘要与不一致金额", () => {
  const rawEntry = {
    id: 3,
    trade_no: "T-1",
    recipient_ref: "store:receiver",
    paid_fen: 350000,
    currency: "CNY",
    settled_at: "2026-12-01T10:00:00Z",
    settlement: "RECEIVED",
    version: 1,
    purchase_reference: "ORDER-1",
    reverses_trade_no: null,
    content_sha256: "a".repeat(64),
    proof_image_url: "/api/media/private/ticket-1/",
    recorded_by_id: 10,
    recorded_cycle: 3,
    recorded_at: "2026-12-01T10:05:00Z",
    checked_by_id: null,
    checked_cycle: null,
    checked_at: null,
    recorded_reversal_fen: 0,
    checked_reversal_fen: 0,
    verification: null,
  }
  const parsed = parseStoreCardBankEntry(rawEntry)
  assert.equal(parsed.trade_no, "T-1")
  assert.equal(parsed.verification, null)
  for (const invalid of [
    { ...rawEntry, proof_image_url: "https://example.com/a.png" },
    { ...rawEntry, content_sha256: "bad" },
    { ...rawEntry, paid_fen: 0 },
    { ...rawEntry, settlement: "REVERSED" },
    { ...rawEntry, verification: { id: "bad" } },
  ]) {
    assert.throws(() => parseStoreCardBankEntry(invalid), /响应格式异常/)
  }
  const rawOrder = {
    id: 5,
    order_no: "ORDER-1",
    kind: "OPENING",
    boss_id: 8,
    boss_cycle: 2,
    product_id: 6,
    product_version: 1,
    card_id: null,
    expected_fen: 350000,
    created_at: "2026-12-01T09:00:00Z",
    created_by_id: 20,
    created_cycle: 4,
  }
  assert.equal(parseStoreCardPurchaseOrder(rawOrder).kind, "OPENING")
  assert.throws(
    () => parseStoreCardPurchaseOrder({ ...rawOrder, card_id: 5 }),
    /响应格式异常/,
  )
  const rawCredit = {
    id: 1,
    receipt_id: 2,
    card_id: 3,
    trade_no: "T-1",
    kind: "OPENING",
    paid_fen: 350000,
    purchase_order_id: 5,
    cash_proof_id: 9,
    receipt_version: 2,
    operator_id: 20,
    operator_cycle: 4,
    client_request_id: "store-card-credit_1",
    coin_units_per_coin: 100,
    principal_before: 0,
    credited: 3_500_000,
    principal_after: 3_500_000,
  }
  assert.equal(parseStoreCardCreditResult(rawCredit).credited, 3_500_000)
  for (const invalid of [
    { ...rawCredit, credited: 3_499_999 },
    { ...rawCredit, coin_units_per_coin: 10 },
    { ...rawCredit, principal_after: 3_500_001 },
  ]) {
    assert.throws(() => parseStoreCardCreditResult(invalid), /响应格式异常/)
  }
  assert.deepEqual(
    parseStoreCardHistory([
      {
        credit_id: 1,
        kind: "OPENING",
        recorded_at: "2026-12-01T10:00:00Z",
        status: "VERIFIED",
        credited_hundredths: 3_500_000,
      },
    ]).map((item) => item.credit_id),
    [1],
  )
  assert.throws(
    () =>
      parseStoreCardHistory([
        {
          credit_id: 1,
          kind: "OPENING",
          recorded_at: "2026-12-01T10:00:00Z",
          status: "REVIEW_REQUIRED",
          credited_hundredths: 3_500_000,
        },
      ]),
    /响应格式异常/,
  )
})

void test("开关或授权停用时识别停写原因与未知结果", () => {
  assert.match(
    storeCardWriteBlockedReason(
      new ApiError("需要本店店存卡银行登记或核证授权", 403),
    ) ?? "",
    /已停止写入/,
  )
  assert.match(
    storeCardWriteBlockedReason(new ApiError("店存卡发卡尚未开放", 409)) ?? "",
    /已停止写入/,
  )
  assert.equal(
    storeCardWriteBlockedReason(
      new ApiError("银行登记和核证须由两名不同经办办理", 403),
    ),
    null,
  )
  assert.equal(storeCardWriteUncertain(new ApiError("网络中断", 0), true), true)
  assert.equal(storeCardWriteUncertain(new ApiError("冲突", 409), true), false)
  assert.equal(storeCardWriteUncertain(new ApiError("服务异常", 503), true), true)
  assert.equal(storeCardWriteUncertain(new ApiError("参数无效", 400), true), false)
  assert.equal(storeCardWriteUncertain(new Error("请求未发出"), false), false)
})
