import { readdirSync } from "node:fs"
import { join } from "node:path"

export function* walkSourceFiles(dir: string, { includeTests = false } = {}): Generator<string> {
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const path = join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name !== "node_modules" && entry.name !== "dist") {
        yield* walkSourceFiles(path, { includeTests })
      }
    } else if (/\.tsx?$/.test(entry.name) && (includeTests || !/\.test\.tsx?$/.test(entry.name))) {
      yield path
    }
  }
}
