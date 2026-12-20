import assert from "node:assert/strict"
import { readFileSync } from "node:fs"
import { relative, resolve, dirname } from "node:path"
import test from "node:test"
import { fileURLToPath } from "node:url"
import { walkSourceFiles } from "./source-files.ts"

const here = dirname(fileURLToPath(import.meta.url))
const frontedDir = resolve(here, "../..")

const targets = [
  { app: "boss", expectedFile: "src/business/api.ts" },
  { app: "provider", expectedFile: "src/lib/api.ts" },
] as const

for (const { app, expectedFile } of targets) {
  test(`${app} calls createApiClient( in only one source file (${expectedFile})`, () => {
    const appDir = resolve(frontedDir, app)
    const srcDir = resolve(appDir, "src")
    const matches: Array<{ file: string; count: number }> = []
    for (const filePath of walkSourceFiles(srcDir)) {
      const source = readFileSync(filePath, "utf8")
      const hits = source.match(/\bcreateApiClient\s*\(/g)
      if (hits && hits.length > 0) {
        matches.push({
          file: relative(appDir, filePath).replaceAll("\\", "/"),
          count: hits.length,
        })
      }
    }
    assert.deepEqual(matches, [{ file: expectedFile, count: 1 }])
  })
}
