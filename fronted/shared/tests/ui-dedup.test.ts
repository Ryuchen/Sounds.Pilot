import assert from "node:assert/strict"
import { existsSync, readFileSync } from "node:fs"
import { dirname, join, resolve } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { walkSourceFiles } from "./source-files.ts"

const here = dirname(fileURLToPath(import.meta.url))
const frontedDir = resolve(here, "../..")
const sharedUiDir = resolve(frontedDir, "shared/src/ui")
const apps = ["admin", "boss", "provider"] as const

const deduplicatedFiles = [
  "avatar.tsx",
  "card.tsx",
  "dialog-layout.tsx",
  "label.tsx",
  "progress.tsx",
  "scroll-area.tsx",
  "separator.tsx",
  "skeleton.tsx",
] as const

const forbiddenLocalImport = new RegExp(
  `from\\s+["'](?:@/components/ui/|(?:\\.\\./)+components/ui/|\\./)(?:${deduplicatedFiles.map((file) => file.replace(/\.tsx$/, "")).join("|")})["']`,
)

test("8 deduplicated UI primitives live only in shared/src/ui and never reappear in app ui dirs", () => {
  for (const file of deduplicatedFiles) {
    assert.equal(
      existsSync(join(sharedUiDir, file)),
      true,
      `shared/src/ui/${file} must exist`,
    )
    for (const app of apps) {
      const duplicatePath = resolve(frontedDir, app, "src/components/ui", file)
      assert.equal(
        existsSync(duplicatePath),
        false,
        `${app}/src/components/ui/${file} must not reappear; import from @pilot/shared/ui instead`,
      )
    }
  }
})

test("boss and provider resolve their common controls from shared", async () => {
  for (const name of ["badge", "button", "checkbox", "input", "popover", "select", "switch", "textarea", "tooltip"]) {
    const controls = await import(`@pilot/shared/ui/${name}`)
    assert.ok(Object.keys(controls).length, name)
    for (const app of ["boss", "provider"]) {
      assert.equal(existsSync(join(frontedDir, app, "src/components/ui", `${name}.tsx`)), false, `${app}/${name}`)
    }
  }
})

test("app sources import the 8 shared UI primitives from @pilot/shared/ui without local duplicates", () => {
  for (const app of apps) {
    const srcDir = resolve(frontedDir, app, "src")
    for (const filePath of walkSourceFiles(srcDir, { includeTests: true })) {
      const source = readFileSync(filePath, "utf8")
      assert.equal(
        forbiddenLocalImport.test(source),
        false,
        `${filePath} must import deduplicated UI primitives from @pilot/shared/ui`,
      )
    }
  }
})

test("all three apps configure Tailwind @source scanning for shared/src", () => {
  for (const app of apps) {
    const indexCss = readFileSync(resolve(frontedDir, app, "src/index.css"), "utf8")
    assert.match(
      indexCss,
      /@source\s+["']\.\.\/\.\.\/shared\/src["']\s*;/,
      `${app}/src/index.css must include @source "../../shared/src"; for Tailwind scanning`,
    )
  }
})

test("@pilot/shared/ui and @pilot/shared export all 8 deduplicated UI component modules", async () => {
  const ui = await import("@pilot/shared/ui")
  const shared = await import("@pilot/shared")
  const expectedExports = [
    "Avatar",
    "AvatarImage",
    "AvatarFallback",
    "AvatarGroup",
    "AvatarGroupCount",
    "AvatarBadge",
    "Card",
    "CardHeader",
    "CardFooter",
    "CardTitle",
    "CardAction",
    "CardDescription",
    "CardContent",
    "dialogRegions",
    "dialogContentStyle",
    "dialogFooterStyle",
    "Label",
    "Progress",
    "ScrollArea",
    "ScrollBar",
    "Separator",
    "Skeleton",
  ] as const

  for (const symbol of expectedExports) {
    assert.ok(symbol in ui, `@pilot/shared/ui must export ${symbol}`)
    assert.ok(symbol in shared, `@pilot/shared must export ${symbol}`)
  }
})
