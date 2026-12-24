/// <reference types="node" />
import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { dirname, resolve } from "node:path"
import { test } from "node:test"
import { fileURLToPath } from "node:url"

const adminDir = resolve(dirname(fileURLToPath(import.meta.url)), "..")
const readSource = (path: string) => readFileSync(resolve(adminDir, path), "utf8")

test("平台门店授权只向全局超管展示并按门店与页签按需挂载四组件", () => {
  const source = readSource("src/pages/PlatformConsole.tsx")
  assert.ok(source.includes('path: "platform/licenses"'))
  assert.ok(source.includes('title: "门店授权"'))
  assert.match(source, /keywords: \[[^\]]*"授权记录"[^\]]*"套餐"[^\]]*\]/)
  assert.ok(source.includes('path="/platform/licenses"'))
  assert.match(source, /path="\/platform\/licenses"[\s\S]*?superAdmin \?/)
  assert.ok(
    source.includes(
      'import { PlatformLicenseCodes } from "@/components/PlatformLicenseCodes"'
    )
  )
  assert.ok(
    source.includes(
      'import { PlatformLicenseBilling } from "@/components/PlatformLicenseBilling"'
    )
  )
  assert.ok(
    source.includes(
      'import { PlatformLicenseRules } from "@/components/PlatformLicenseRules"'
    )
  )
  assert.match(source, /const \[storeSlug, setStoreSlug\] = useState\(""\)/)
  assert.match(source, /const \[contractId, setContractId\] = useState<string \| null>\(null\)/)
  assert.match(source, /changeTab[\s\S]*?setContractId\(null\)/)
  assert.match(source, /changeStore[\s\S]*?setStoreSlug\(value\)[\s\S]*?setContractId\(null\)/)
  assert.match(source, /PlatformLicenseBilling[\s\S]*?profile=\{profile\}[\s\S]*?store=\{activeStore\}[\s\S]*?contractId=\{contractId\}[\s\S]*?onBack=\{\(\) => setContractId\(null\)\}/)
  assert.match(source, /PlatformLicenseCodes[\s\S]*?profile=\{profile\}[\s\S]*?store=\{activeStore\}[\s\S]*?onContract=/)
  assert.match(source, /PlatformLicenseRules[\s\S]*?profile=\{profile\}/)
  assert.match(source, /授权记录/)
  assert.match(source, /套餐与通知/)
  assert.match(source, /hasGlobalPlatformLicenseAccess/)
  assert.ok(source.includes("PLATFORM_AUTHORIZATION_DENIED_EVENT"))
  assert.ok(source.includes("platform:session"))
})

test("门店模块中心只在非平台模式提供门店授权页签并保留原 H5 申请与配置", () => {
  const source = readSource("src/pages/ModuleCenter.tsx")
  assert.ok(
    source.includes(
      'import { StoreLicenseActivation } from "@/components/StoreLicenseActivation"'
    )
  )
  assert.match(source, /!platform &&[\s\S]*?门店授权/)
  assert.match(source, /!platform &&[\s\S]*?tab === "license" && <StoreLicenseActivation \/>/)
  assert.match(source, /forceMount/)
  assert.match(source, /老板端 H5/)
  assert.match(source, /购买与私人定制需求/)
})

test("平台请求路径覆盖授权四组件契约并支持 DELETE 写请求", () => {
  const source = readSource("src/lib/platform-session.ts")
  for (const literal of [
    "`licenses/${string}/void`",
    "`licenses/${string}/reissue`",
    "`license-contracts/${string}`",
    "`license-contracts/${string}/receipts`",
    "`license-receipts/${string}`",
    "`license-receipts/${string}/void`",
    '"license-settings"',
    "`license-tiers/${string}/features`",
    "`license-tiers/${string}/features/${string}`",
    '"license-notices"',
    "`license-notices?${string}`",
    "`license-notices/${string}/read`",
  ]) {
    assert.ok(source.includes(literal), literal)
  }
  assert.match(
    source,
    /method\?: "GET" \| "POST" \| "PUT" \| "PATCH" \| "DELETE"/
  )
  assert.match(source, /if \(write\) \{[\s\S]*?未自动重放/)
  assert.ok(
    source.includes(
      "`pilot:fronted:platform:license-billing:${actor}:${sessionId}:`"
    )
  )
})
