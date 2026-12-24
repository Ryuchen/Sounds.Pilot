/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { resolveReportQueryAction } from "../src/pages/financials/reports-query.ts"

const current = { status: "PENDING" }
const base = {
  current,
  next: { status: "PENDING" },
  page: 1,
  loading: false,
  reloadPending: false,
}

void test("相同条件在首页只重查一次，读取中或已发起重查时不再请求", () => {
  assert.equal(resolveReportQueryAction(base), "reload")
  assert.equal(resolveReportQueryAction({ ...base, loading: true }), "ignore")
  assert.equal(resolveReportQueryAction({ ...base, reloadPending: true }), "ignore")
})

void test("相同条件不在首页时只回第一页，不额外请求旧页", () => {
  assert.equal(resolveReportQueryAction({ ...base, page: 2 }), "reset-page")
  assert.equal(resolveReportQueryAction({ ...base, page: 3, loading: true }), "reset-page")
})

void test("条件变化只更新一次查询，不触发旧条件重查", () => {
  assert.equal(resolveReportQueryAction({ ...base, next: { status: "APPROVED" } }), "change")
  assert.equal(
    resolveReportQueryAction({
      ...base,
      next: { keyword: "abc" },
      page: 2,
      loading: true,
      reloadPending: true,
    }),
    "change",
  )
})
