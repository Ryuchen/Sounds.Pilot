/// <reference types="node" />
import assert from "node:assert/strict"
import { test } from "node:test"
import {
  buildPaymentPayload,
  buildQuotePayload,
  clearH5ContractMarker,
  h5ContractMarkerKey,
  parseContractVersionInput,
  parseH5ContractDetail,
  parseH5ContractMarker,
  parseH5ContractOperationResult,
  parseH5ContractPage,
  parseLocalDateTimeToIso,
  parseYuanToFen,
  paymentFormErrors,
  quoteFormErrors,
  readH5ContractMarker,
  writeH5ContractMarker,
  type H5ContractMarker,
  type MarkerStorage,
} from "./h5-contract.ts"

const contractId = "11111111-1111-4111-8111-111111111111"
const receiptId = "22222222-2222-4222-8222-222222222222"
const authorizationId = "33333333-3333-4333-8333-333333333333"
const sha = "a".repeat(64)
const startsAt = "2026-01-01T00:00:00+00:00"
const endsAt = "2027-01-01T00:00:00+00:00"

function contract() {
  return {
    id: contractId,
    contract_number: "QA-H5-001",
    contract_version: 1,
    currency: "CNY",
    amount_due_fen: 100_000,
    amount_received_fen: 30_000,
    amount_remaining_fen: 70_000,
    starts_at: startsAt,
    ends_at: endsAt,
    quoted_by_id: "platform-actor-1",
    created_at: "2025-12-31T00:00:00+00:00",
  }
}

function summary(status = "ACTIVE") {
  return { ...contract(), status }
}

function receipt() {
  return {
    id: receiptId,
    client_request_id: "h5-contract-original-payment",
    amount_fen: 30_000,
    received_at: "2026-01-02T00:00:00+00:00",
    evidence_ref: "clearing:transfer-001",
    evidence_sha256: sha,
    verified_by_id: "platform-actor-1",
    verified_at: "2026-01-02T01:00:00+00:00",
  }
}

function authorization() {
  return {
    id: authorizationId,
    contract_id: contractId,
    final_payment_id: receiptId,
    starts_at: startsAt,
    ends_at: endsAt,
    issued_by_id: "platform-actor-1",
    issued_at: "2026-01-02T01:00:00+00:00",
  }
}

function memoryStorage(): MarkerStorage & { raw: Map<string, string> } {
  const raw = new Map<string, string>()
  return {
    raw,
    getItem: (key) => raw.get(key) ?? null,
    setItem: (key, value) => {
      raw.set(key, value)
    },
    removeItem: (key) => {
      raw.delete(key)
    },
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
}

void test("人民币元输入按原文校验并精确换算为整数分", () => {
  assert.equal(parseYuanToFen("0.01"), 1)
  assert.equal(parseYuanToFen(" 12.5 "), 1_250)
  assert.equal(parseYuanToFen("100"), 10_000)
  assert.equal(parseYuanToFen("90071992547409.91"), Number.MAX_SAFE_INTEGER)
  for (const value of ["", "0", "0.00", "-1", "1.234", "01.00", ".5", "1.", "1e2", "NaN", "1,000"]) {
    assert.throws(() => parseYuanToFen(value), /人民币金额|须大于|超出/, value)
  }
  assert.throws(() => parseYuanToFen("90071992547409.92"), /超出可录入范围/)
})

void test("合同版本只接受正整数区间", () => {
  assert.equal(parseContractVersionInput(" 12 "), 12)
  for (const value of ["0", "01", "-1", "1.0", "abc", "2147483648"]) {
    assert.throws(() => parseContractVersionInput(value), /合同版本/, value)
  }
})

void test("本机日期时间转换为带时区瞬间并拒绝无效日期", () => {
  const iso = parseLocalDateTimeToIso("2026-03-01T09:30", "授权开始时间")
  assert.match(iso, /Z$/)
  assert.equal(Date.parse(iso), new Date(2026, 2, 1, 9, 30).getTime())
  const withSeconds = parseLocalDateTimeToIso("2026-03-01T09:30:45", "授权开始时间")
  assert.equal(Date.parse(withSeconds), new Date(2026, 2, 1, 9, 30, 45).getTime())
  for (const value of ["", "2026-02-30T10:00", "2026-13-01T10:00", "2026-03-01T24:00", "2026-03-01 10:00", "0999-01-01T00:00"]) {
    assert.throws(() => parseLocalDateTimeToIso(value, "授权开始时间"), /日期时间/, value)
  }
})

void test("报价录入校验金额精度、起止先后并只提交契约字段", () => {
  const payload = buildQuotePayload(
    {
      contractNumber: " QA-H5-001 ",
      contractVersion: "2",
      amountYuan: "100.5",
      startsAt: "2026-01-01T00:00",
      endsAt: "2027-01-01T00:00",
    },
    "h5-contract-quote-1"
  )
  assert.deepEqual(Object.keys(payload).sort(), [
    "amount_due_fen",
    "client_request_id",
    "contract_number",
    "contract_version",
    "ends_at",
    "starts_at",
  ])
  assert.equal(payload.contract_number, "QA-H5-001")
  assert.equal(payload.contract_version, 2)
  assert.equal(payload.amount_due_fen, 10_050)
  assert.ok(Date.parse(payload.ends_at) > Date.parse(payload.starts_at))

  const errors = quoteFormErrors({
    contractNumber: "",
    contractVersion: "0",
    amountYuan: "1.234",
    startsAt: "2027-01-01T00:00",
    endsAt: "2026-01-01T00:00",
  })
  assert.ok(errors.contractNumber)
  assert.ok(errors.contractVersion)
  assert.ok(errors.amountYuan)
  assert.match(errors.endsAt || "", /晚于开始时间/)
  assert.throws(
    () =>
      buildQuotePayload(
        {
          contractNumber: "QA-H5-001",
          contractVersion: "1",
          amountYuan: "100",
          startsAt: "2027-01-01T00:00",
          endsAt: "2026-01-01T00:00",
        },
        "h5-contract-quote-2"
      ),
    /晚于开始时间/
  )
})

void test("收款录入校验剩余应收、凭证引用与摘要并整理为整数分", () => {
  const payload = buildPaymentPayload(
    {
      amountYuan: "50.25",
      receivedAt: "2026-06-01T12:00",
      evidenceRef: " clearing:transfer-001 ",
      evidenceSha256: "A".repeat(64),
    },
    "h5-contract-pay-1",
    10_000
  )
  assert.deepEqual(Object.keys(payload).sort(), [
    "amount_fen",
    "client_request_id",
    "evidence_ref",
    "evidence_sha256",
    "received_at",
  ])
  assert.equal(payload.amount_fen, 5_025)
  assert.equal(payload.evidence_ref, "clearing:transfer-001")
  assert.equal(payload.evidence_sha256, sha)
  assert.match(payload.received_at, /Z$/)

  assert.throws(
    () =>
      buildPaymentPayload(
        {
          amountYuan: "100.01",
          receivedAt: "2026-06-01T12:00",
          evidenceRef: "clearing:transfer-001",
          evidenceSha256: sha,
        },
        "h5-contract-pay-2",
        10_000
      ),
    /剩余应收/
  )
  assert.throws(
    () =>
      buildPaymentPayload(
        {
          amountYuan: "1.00",
          receivedAt: "2026-06-01T12:00",
          evidenceRef: "clearing:6222021234567890123",
          evidenceSha256: sha,
        },
        "h5-contract-pay-3"
      ),
    /银行账号/
  )
  const errors = paymentFormErrors(
    {
      amountYuan: "100.01",
      receivedAt: "",
      evidenceRef: "missing-colon",
      evidenceSha256: "abc",
    },
    10_000
  )
  assert.match(errors.amountYuan || "", /剩余应收/)
  assert.ok(errors.receivedAt)
  assert.ok(errors.evidenceRef)
  assert.ok(errors.evidenceSha256)
})

void test("合同列表与详情严格校验门店、金额守恒和凭证合计", () => {
  const page = parseH5ContractPage({
    list: [summary()],
    total: 1,
    page: 1,
    page_size: 10,
  })
  assert.equal(page.list.length, 1)
  assert.equal(page.list[0]?.status, "ACTIVE")

  assert.throws(
    () =>
      parseH5ContractPage({
        list: [{ ...summary(), amount_remaining_fen: 1 }],
        total: 1,
        page: 1,
        page_size: 10,
      }),
    /列表响应格式异常/
  )
  assert.throws(
    () =>
      parseH5ContractPage({
        list: [{ ...summary(), status: "UNKNOWN" }],
        total: 1,
        page: 1,
        page_size: 10,
      }),
    /列表响应格式异常/
  )

  const detail = parseH5ContractDetail(
    {
      store_slug: "shenglang",
      contract: contract(),
      receipts: [receipt()],
      authorization: null,
    },
    { storeSlug: "shenglang", contractId }
  )
  assert.equal(detail.receipts.length, 1)
  assert.equal(detail.contract.amount_received_fen, 30_000)

  const paidDetail = parseH5ContractDetail(
    {
      store_slug: "shenglang",
      contract: { ...contract(), amount_received_fen: 100_000, amount_remaining_fen: 0 },
      receipts: [{ ...receipt(), amount_fen: 100_000 }],
      authorization: authorization(),
    },
    { storeSlug: "shenglang", contractId }
  )
  assert.equal(paidDetail.authorization?.id, authorizationId)

  assert.throws(
    () =>
      parseH5ContractDetail(
        {
          store_slug: "xinan",
          contract: contract(),
          receipts: [receipt()],
          authorization: null,
        },
        { storeSlug: "shenglang", contractId }
      ),
    /门店不一致/
  )
  assert.throws(
    () =>
      parseH5ContractDetail(
        {
          store_slug: "shenglang",
          contract: { ...contract(), amount_received_fen: 0, amount_remaining_fen: 100_000 },
          receipts: [receipt()],
          authorization: null,
        },
        { storeSlug: "shenglang", contractId }
      ),
    /详情响应格式异常/
  )
  assert.throws(
    () =>
      parseH5ContractDetail(
        {
          store_slug: "shenglang",
          contract: { ...contract(), amount_received_fen: 100_000, amount_remaining_fen: 0 },
          receipts: [{ ...receipt(), amount_fen: 100_000 }],
          authorization: { ...authorization(), final_payment_id: "44444444-4444-4444-8444-444444444444" },
        },
        { storeSlug: "shenglang", contractId }
      ),
    /详情响应格式异常/
  )
})

void test("同号回执只接受当前门店和请求，并区分已登记、明确拒绝与未找到", () => {
  const quote = parseH5ContractOperationResult(
    {
      store_slug: "shenglang",
      client_request_id: "h5-contract-quote-1",
      status: "APPLIED",
      result: { contract: contract(), receipt: null, authorization: null },
    },
    {
      storeSlug: "shenglang",
      clientRequestId: "h5-contract-quote-1",
      operation: "quote",
    }
  )
  assert.equal(quote.kind, "applied")

  const alias = parseH5ContractOperationResult(
    {
      store_slug: "shenglang",
      client_request_id: "h5-contract-pay-alias",
      status: "APPLIED",
      result: {
        contract: { ...contract(), amount_received_fen: 100_000, amount_remaining_fen: 0 },
        receipt: { ...receipt(), amount_fen: 100_000 },
        authorization: authorization(),
      },
    },
    {
      storeSlug: "shenglang",
      clientRequestId: "h5-contract-pay-alias",
      operation: "payment",
      objectId: contractId,
    }
  )
  assert.equal(alias.kind, "applied")
  if (alias.kind === "applied") {
    assert.equal(alias.result.receipt?.client_request_id, "h5-contract-original-payment")
  }

  const rejected = parseH5ContractOperationResult(
    {
      store_slug: "shenglang",
      client_request_id: "h5-contract-rejected",
      status: "REJECTED",
      message: "平台驳回",
    },
    {
      storeSlug: "shenglang",
      clientRequestId: "h5-contract-rejected",
      operation: "quote",
    }
  )
  assert.deepEqual(rejected, { kind: "rejected", message: "平台驳回" })

  const notFound = parseH5ContractOperationResult(
    {
      store_slug: "shenglang",
      client_request_id: "h5-contract-missing",
      status: "NOT_FOUND",
    },
    {
      storeSlug: "shenglang",
      clientRequestId: "h5-contract-missing",
      operation: "quote",
    }
  )
  assert.deepEqual(notFound, { kind: "not_found" })

  assert.throws(
    () =>
      parseH5ContractOperationResult(
        {
          store_slug: "xinan",
          client_request_id: "h5-contract-quote-1",
          status: "NOT_FOUND",
        },
        {
          storeSlug: "shenglang",
          clientRequestId: "h5-contract-quote-1",
          operation: "quote",
        }
      ),
    /门店或请求编号不一致/
  )
  assert.throws(
    () =>
      parseH5ContractOperationResult(
        {
          store_slug: "shenglang",
          client_request_id: "h5-contract-brand",
          status: "APPLIED",
          result: { version: "1", branding: {}, published_at: startsAt },
        },
        {
          storeSlug: "shenglang",
          clientRequestId: "h5-contract-brand",
          operation: "quote",
        }
      ),
    /回执格式异常/
  )
  assert.throws(
    () =>
      parseH5ContractOperationResult(
        {
          store_slug: "shenglang",
          client_request_id: "h5-contract-pay-other",
          status: "APPLIED",
          result: {
            contract: contract(),
            receipt: receipt(),
            authorization: null,
          },
        },
        {
          storeSlug: "shenglang",
          clientRequestId: "h5-contract-pay-other",
          operation: "payment",
          objectId: "55555555-5555-4555-8555-555555555555",
        }
      ),
    /当前合同不一致/
  )
})

void test("请求标记只保存身份、门店、操作、对象和请求号并按会话门店隔离", () => {
  const storage = memoryStorage()
  const scope = { actorId: "platform-actor-1", sessionId: "session-1" }
  const marker: H5ContractMarker = {
    actorId: "platform-actor-1",
    sessionId: "session-1",
    storeSlug: "shenglang",
    operation: "payment",
    objectId: contractId,
    clientRequestId: "h5-contract-pay-1",
  }
  writeH5ContractMarker(storage, marker)
  const raw = storage.getItem(h5ContractMarkerKey(scope, "shenglang"))
  assert.ok(raw)
  const stored: unknown = JSON.parse(raw || "null")
  if (!isRecord(stored)) throw new Error("stored marker must be an object")
  assert.deepEqual(Object.keys(stored).sort(), [
    "actorId",
    "clientRequestId",
    "objectId",
    "operation",
    "sessionId",
    "storeSlug",
  ])
  assert.equal(Object.hasOwn(stored, "amount_fen"), false)
  assert.equal(Object.hasOwn(stored, "evidence_ref"), false)
  assert.equal(Object.hasOwn(stored, "token"), false)

  assert.deepEqual(readH5ContractMarker(storage, scope, "shenglang").marker, marker)
  assert.equal(readH5ContractMarker(storage, { ...scope, sessionId: "session-2" }, "shenglang").marker, null)
  assert.equal(readH5ContractMarker(storage, scope, "xinan").marker, null)

  const key = h5ContractMarkerKey(scope, "shenglang")
  storage.setItem(key, JSON.stringify({ ...marker, amount_fen: 100 }))
  const tampered = readH5ContractMarker(storage, scope, "shenglang")
  assert.equal(tampered.marker, null)
  assert.match(tampered.error, /无法读取/)
  assert.throws(() => parseH5ContractMarker(JSON.stringify(marker), { ...scope, actorId: "other" }, "shenglang"), /标记无效/)

  storage.setItem(key, JSON.stringify(marker))
  assert.throws(
    () => clearH5ContractMarker(storage, { ...marker, clientRequestId: "h5-contract-pay-2" }),
    /不一致/
  )
  clearH5ContractMarker(storage, marker)
  assert.equal(storage.getItem(key), null)
})
