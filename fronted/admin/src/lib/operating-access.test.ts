/// <reference types="node" />
import assert from "node:assert/strict"
import test from "node:test"
import { ApiError } from "@pilot/shared"
import {
  loadOperatingRead,
  operatingDeniedMessage,
  operatingErrorStatus,
} from "./operating-access.ts"

void test("403 拒绝保留服务端明确原因，不按门店或套餐猜测", () => {
  assert.equal(
    operatingDeniedMessage(
      new ApiError("门店授权暂不支持此经营分析操作，请联系门店管理员", 403, {
        code: 403,
        msg: "门店授权暂不支持此经营分析操作，请联系门店管理员",
      })
    ),
    "门店授权暂不支持此经营分析操作，请联系门店管理员"
  )
  assert.equal(
    operatingDeniedMessage(new ApiError("无操作权限", 403, { code: 403, msg: "无操作权限" })),
    "无操作权限"
  )
  assert.equal(
    operatingDeniedMessage(new ApiError("", 403)),
    "当前账号无权访问此内容。"
  )
})

void test("500、503 与网络失败不当作权限拒绝，保持可重试错误", () => {
  for (const cause of [
    new ApiError("无法核验门店授权，请联系平台后重试", 503, {
      code: 503,
      msg: "无法核验门店授权，请联系平台后重试",
    }),
    new ApiError("服务器错误", 500),
    new ApiError("网络连接失败，请检查网络后重试", 0),
    new Error("断线"),
  ]) {
    assert.equal(operatingDeniedMessage(cause), null)
  }
  assert.equal(operatingErrorStatus(new ApiError("不可用", 503)), 503)
  assert.equal(operatingErrorStatus(new ApiError("断线", 0)), 0)
  assert.equal(operatingErrorStatus(new Error("断线")), 0)
})

void test("读取加载把 403 转为独立受限结果，成功与 503 语义不变", async () => {
  assert.deepEqual(await loadOperatingRead(async () => ({ total: 1 })), {
    kind: "ready",
    data: { total: 1 },
  })
  assert.deepEqual(
    await loadOperatingRead(async () => {
      throw new ApiError("门店授权暂不支持此经营分析操作，请联系门店管理员", 403)
    }),
    { kind: "denied", message: "门店授权暂不支持此经营分析操作，请联系门店管理员" }
  )
  await assert.rejects(
    loadOperatingRead(async () => {
      throw new ApiError("无法核验门店授权，请联系平台后重试", 503)
    }),
    (cause: unknown) =>
      cause instanceof ApiError &&
      cause.status === 503 &&
      cause.message === "无法核验门店授权，请联系平台后重试"
  )
})
