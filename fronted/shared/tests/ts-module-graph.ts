/// <reference types="node" />
import { readdirSync, readFileSync } from "node:fs"
import { dirname, extname, join, normalize, relative, resolve } from "node:path"
import { fileURLToPath } from "node:url"
import ts from "typescript"

export type ImportEdgeKind = "runtime" | "type-only"

export interface ParsedModuleEdge {
  specifier: string
  kind: ImportEdgeKind
}

export interface WorkspaceUnit {
  name: string
  rootDir: string
  srcDir: string
  aliasPrefix?: string
}

export interface DependencyGraphResult {
  files: string[]
  runtimeEdges: Map<string, Set<string>>
  typeOnlyEdges: Map<string, Set<string>>
  sccs: string[][]
}

export interface FacadeExportDeclaration {
  specifier: string
  isTypeOnly: boolean
  isWildcard: boolean
  isNamespaceExport: boolean
  valueExports: string[]
  typeExports: string[]
}

export interface ParsedFacadeModule {
  nonExportStatements: string[]
  invalidExportStatements: string[]
  declarations: FacadeExportDeclaration[]
  valueExports: Set<string>
  typeExports: Set<string>
}

const here = dirname(fileURLToPath(import.meta.url))
export const frontedDir = resolve(here, "../..")
export const repoRoot = resolve(frontedDir, "..")

export const WORKSPACE_UNITS: readonly WorkspaceUnit[] = [
  {
    name: "admin",
    rootDir: resolve(frontedDir, "admin"),
    srcDir: resolve(frontedDir, "admin/src"),
    aliasPrefix: "@/",
  },
  {
    name: "boss",
    rootDir: resolve(frontedDir, "boss"),
    srcDir: resolve(frontedDir, "boss/src"),
    aliasPrefix: "@/",
  },
  {
    name: "provider",
    rootDir: resolve(frontedDir, "provider"),
    srcDir: resolve(frontedDir, "provider/src"),
    aliasPrefix: "@/",
  },
  {
    name: "shared",
    rootDir: resolve(frontedDir, "shared"),
    srcDir: resolve(frontedDir, "shared/src"),
  },
  {
    name: "money",
    rootDir: resolve(repoRoot, "packages/money"),
    srcDir: resolve(repoRoot, "packages/money/src"),
  },
]

const SOURCE_EXTENSIONS = new Set([
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
])

const RESOLUTION_SUFFIXES = [
  ".ts",
  ".tsx",
  ".mts",
  ".cts",
  ".js",
  ".jsx",
  ".mjs",
  ".cjs",
  "/index.ts",
  "/index.tsx",
  "/index.mts",
  "/index.js",
  "/index.jsx",
  "/index.mjs",
]

const TS_EQUIVALENT_MAP: Readonly<Record<string, readonly string[]>> = {
  ".js": [".ts", ".tsx", ".js"],
  ".jsx": [".tsx", ".jsx"],
  ".mjs": [".mts", ".mjs"],
  ".cjs": [".cts", ".cjs"],
}

export function isDeclarationOrTestFile(fileName: string): boolean {
  return (
    /\.d\.[cm]?ts$/i.test(fileName) ||
    /\.(?:test|spec)\.[cm]?[jt]sx?$/i.test(fileName)
  )
}

export function scriptKindForPath(filePath: string): ts.ScriptKind {
  switch (extname(filePath).toLowerCase()) {
    case ".tsx":
      return ts.ScriptKind.TSX
    case ".jsx":
      return ts.ScriptKind.JSX
    case ".js":
    case ".mjs":
    case ".cjs":
      return ts.ScriptKind.JS
    default:
      return ts.ScriptKind.TS
  }
}

export function parseSourceFile(filePath: string, sourceText: string): ts.SourceFile {
  return ts.createSourceFile(
    filePath,
    sourceText,
    ts.ScriptTarget.Latest,
    true,
    scriptKindForPath(filePath),
  )
}

export function collectDirectorySourceFiles(dir: string): string[] {
  const files: string[] = []
  function walk(currentDir: string): void {
    for (const entry of readdirSync(currentDir, { withFileTypes: true })) {
      const fullPath = normalize(join(currentDir, entry.name))
      if (entry.isDirectory()) {
        if (entry.name === "node_modules" || entry.name === "dist" || entry.name === ".git") {
          continue
        }
        walk(fullPath)
      } else if (
        SOURCE_EXTENSIONS.has(extname(entry.name).toLowerCase()) &&
        !isDeclarationOrTestFile(entry.name)
      ) {
        files.push(fullPath)
      }
    }
  }
  walk(dir)
  return files.sort()
}

export function collectWorkspaceSourceFiles(
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): string[] {
  const files: string[] = []
  for (const workspace of workspaces) {
    files.push(...collectDirectorySourceFiles(workspace.srcDir))
  }
  return files.sort()
}

export function collectModuleEdgesFromSource(
  filePath: string,
  sourceText: string,
): ParsedModuleEdge[] {
  const sourceFile = parseSourceFile(filePath, sourceText)
  const edges: ParsedModuleEdge[] = []

  for (const statement of sourceFile.statements) {
    if (ts.isImportDeclaration(statement)) {
      if (!ts.isStringLiteral(statement.moduleSpecifier)) continue
      const specifier = statement.moduleSpecifier.text
      const clause = statement.importClause
      if (!clause) {
        edges.push({ specifier, kind: "runtime" })
        continue
      }
      if (clause.isTypeOnly) {
        edges.push({ specifier, kind: "type-only" })
        continue
      }
      if (clause.name) {
        edges.push({ specifier, kind: "runtime" })
        continue
      }
      if (clause.namedBindings) {
        if (ts.isNamespaceImport(clause.namedBindings)) {
          edges.push({ specifier, kind: "runtime" })
        } else if (ts.isNamedImports(clause.namedBindings)) {
          const { elements } = clause.namedBindings
          const isTypeOnly = elements.length > 0 && elements.every((el) => el.isTypeOnly)
          edges.push({ specifier, kind: isTypeOnly ? "type-only" : "runtime" })
        }
      }
      continue
    }

    if (ts.isExportDeclaration(statement)) {
      if (!statement.moduleSpecifier || !ts.isStringLiteral(statement.moduleSpecifier)) {
        continue
      }
      const specifier = statement.moduleSpecifier.text
      if (statement.isTypeOnly) {
        edges.push({ specifier, kind: "type-only" })
        continue
      }
      if (statement.exportClause && ts.isNamedExports(statement.exportClause)) {
        const { elements } = statement.exportClause
        const isTypeOnly = elements.length > 0 && elements.every((el) => el.isTypeOnly)
        edges.push({ specifier, kind: isTypeOnly ? "type-only" : "runtime" })
      } else {
        edges.push({ specifier, kind: "runtime" })
      }
      continue
    }

    if (
      ts.isImportEqualsDeclaration(statement) &&
      ts.isExternalModuleReference(statement.moduleReference) &&
      ts.isStringLiteral(statement.moduleReference.expression)
    ) {
      edges.push({
        specifier: statement.moduleReference.expression.text,
        kind: statement.isTypeOnly ? "type-only" : "runtime",
      })
    }
  }

  function visitDynamicAndTypeImports(node: ts.Node): void {
    if (
      ts.isCallExpression(node) &&
      node.expression.kind === ts.SyntaxKind.ImportKeyword
    ) {
      const firstArg = node.arguments[0]
      if (firstArg && ts.isStringLiteral(firstArg)) {
        edges.push({ specifier: firstArg.text, kind: "runtime" })
      }
    } else if (
      ts.isImportTypeNode(node) &&
      ts.isLiteralTypeNode(node.argument) &&
      ts.isStringLiteral(node.argument.literal)
    ) {
      edges.push({ specifier: node.argument.literal.text, kind: "type-only" })
    }
    ts.forEachChild(node, visitDynamicAndTypeImports)
  }
  visitDynamicAndTypeImports(sourceFile)

  return edges
}

export function parseFacadeModuleFromSource(
  filePath: string,
  sourceText: string,
): ParsedFacadeModule {
  const sourceFile = parseSourceFile(filePath, sourceText)
  const nonExportStatements: string[] = []
  const invalidExportStatements: string[] = []
  const declarations: FacadeExportDeclaration[] = []
  const valueExports = new Set<string>()
  const typeExports = new Set<string>()

  for (const statement of sourceFile.statements) {
    if (!ts.isExportDeclaration(statement)) {
      nonExportStatements.push(ts.SyntaxKind[statement.kind] ?? String(statement.kind))
      continue
    }
    if (!statement.moduleSpecifier || !ts.isStringLiteral(statement.moduleSpecifier)) {
      invalidExportStatements.push(statement.getText(sourceFile).trim())
      continue
    }

    const specifier = statement.moduleSpecifier.text
    const clause = statement.exportClause
    if (!clause) {
      declarations.push({
        specifier,
        isTypeOnly: statement.isTypeOnly,
        isWildcard: true,
        isNamespaceExport: false,
        valueExports: [],
        typeExports: [],
      })
      continue
    }
    if (ts.isNamespaceExport(clause)) {
      declarations.push({
        specifier,
        isTypeOnly: statement.isTypeOnly,
        isWildcard: false,
        isNamespaceExport: true,
        valueExports: statement.isTypeOnly ? [] : [clause.name.text],
        typeExports: statement.isTypeOnly ? [clause.name.text] : [],
      })
      continue
    }

    const declValueExports: string[] = []
    const declTypeExports: string[] = []
    for (const element of clause.elements) {
      const exportedName = element.name.text
      if (statement.isTypeOnly || element.isTypeOnly) {
        declTypeExports.push(exportedName)
        typeExports.add(exportedName)
      } else {
        declValueExports.push(exportedName)
        valueExports.add(exportedName)
      }
    }

    declarations.push({
      specifier,
      isTypeOnly: statement.isTypeOnly || (declValueExports.length === 0 && declTypeExports.length > 0),
      isWildcard: false,
      isNamespaceExport: false,
      valueExports: declValueExports,
      typeExports: declTypeExports,
    })
  }

  return {
    nonExportStatements,
    invalidExportStatements,
    declarations,
    valueExports,
    typeExports,
  }
}

function findOwningWorkspace(
  filePath: string,
  workspaces: readonly WorkspaceUnit[],
): WorkspaceUnit | undefined {
  const normalized = normalize(filePath)
  return workspaces.find(
    (ws) => normalized === ws.srcDir || normalized.startsWith(`${ws.srcDir}/`),
  )
}

function matchCandidateFile(candidateBase: string, knownFiles: ReadonlySet<string>): string | null {
  const normalizedBase = normalize(candidateBase)
  if (knownFiles.has(normalizedBase)) return normalizedBase

  const ext = extname(normalizedBase).toLowerCase()
  const mappedExtensions = TS_EQUIVALENT_MAP[ext]
  if (mappedExtensions) {
    const stem = normalizedBase.slice(0, -ext.length)
    for (const mapped of mappedExtensions) {
      const candidate = `${stem}${mapped}`
      if (knownFiles.has(candidate)) return candidate
    }
  }

  for (const suffix of RESOLUTION_SUFFIXES) {
    const candidate = normalize(`${normalizedBase}${suffix}`)
    if (knownFiles.has(candidate)) return candidate
  }
  return null
}

export function resolveModuleSpecifier(
  fromFile: string,
  specifier: string,
  knownFiles: ReadonlySet<string>,
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): string | null {
  if (specifier === "@pilot/shared") {
    return matchCandidateFile(resolve(frontedDir, "shared/src/index.ts"), knownFiles)
  }
  if (specifier === "@pilot/shared/ui") {
    return matchCandidateFile(resolve(frontedDir, "shared/src/ui/index.ts"), knownFiles)
  }
  if (specifier.startsWith("@pilot/shared/")) {
    const subpath = specifier.slice("@pilot/shared/".length)
    return matchCandidateFile(resolve(frontedDir, "shared/src", subpath), knownFiles)
  }
  if (specifier === "@pilot/money") {
    return matchCandidateFile(resolve(repoRoot, "packages/money/src/index.js"), knownFiles)
  }

  const owner = findOwningWorkspace(fromFile, workspaces)
  if (owner?.aliasPrefix && specifier.startsWith(owner.aliasPrefix)) {
    const subpath = specifier.slice(owner.aliasPrefix.length)
    return matchCandidateFile(resolve(owner.srcDir, subpath), knownFiles)
  }

  if (specifier.startsWith("./") || specifier.startsWith("../")) {
    return matchCandidateFile(resolve(dirname(fromFile), specifier), knownFiles)
  }

  return null
}

/**
 * Tarjan's strongly connected components algorithm.
 * Returns every SCC that forms a dependency cycle (size > 1 or self-loop).
 */
export function findStronglyConnectedComponents(
  nodes: readonly string[],
  edges: ReadonlyMap<string, ReadonlySet<string>>,
): string[][] {
  let nextIndex = 0
  const indexMap = new Map<string, number>()
  const lowLinkMap = new Map<string, number>()
  const onStack = new Set<string>()
  const stack: string[] = []
  const cyclicSccs: string[][] = []

  function strongConnect(node: string): void {
    const nodeIndex = nextIndex++
    indexMap.set(node, nodeIndex)
    lowLinkMap.set(node, nodeIndex)
    stack.push(node)
    onStack.add(node)

    const neighbors = Array.from(edges.get(node) ?? []).sort()
    for (const neighbor of neighbors) {
      if (!indexMap.has(neighbor)) {
        strongConnect(neighbor)
        const currentLow = lowLinkMap.get(node)!
        const neighborLow = lowLinkMap.get(neighbor)!
        if (neighborLow < currentLow) lowLinkMap.set(node, neighborLow)
      } else if (onStack.has(neighbor)) {
        const currentLow = lowLinkMap.get(node)!
        const neighborIndex = indexMap.get(neighbor)!
        if (neighborIndex < currentLow) lowLinkMap.set(node, neighborIndex)
      }
    }

    if (lowLinkMap.get(node) === indexMap.get(node)) {
      const component: string[] = []
      while (stack.length > 0) {
        const popped = stack.pop()!
        onStack.delete(popped)
        component.push(popped)
        if (popped === node) break
      }
      if (
        component.length > 1 ||
        (component.length === 1 && edges.get(node)?.has(node) === true)
      ) {
        cyclicSccs.push(component.sort())
      }
    }
  }

  for (const node of [...nodes].sort()) {
    if (!indexMap.has(node)) {
      strongConnect(node)
    }
  }

  return cyclicSccs.sort((a, b) => (a[0] ?? "").localeCompare(b[0] ?? ""))
}

export function analyzeDependencyGraph(
  sources: ReadonlyMap<string, string>,
  options: {
    workspaces?: readonly WorkspaceUnit[]
    includeTypeOnly?: boolean
    resolver?: (fromFile: string, specifier: string, knownFiles: ReadonlySet<string>) => string | null
  } = {},
): DependencyGraphResult {
  const files = Array.from(sources.keys()).map(normalize).sort()
  const knownFiles = new Set(files)
  const runtimeEdges = new Map<string, Set<string>>()
  const typeOnlyEdges = new Map<string, Set<string>>()
  const activeEdges = new Map<string, Set<string>>()
  const resolveTarget =
    options.resolver ??
    ((fromFile, specifier, known) =>
      resolveModuleSpecifier(fromFile, specifier, known, options.workspaces ?? WORKSPACE_UNITS))

  for (const file of files) {
    runtimeEdges.set(file, new Set())
    typeOnlyEdges.set(file, new Set())
    activeEdges.set(file, new Set())
  }

  for (const file of files) {
    const sourceText = sources.get(file) ?? ""
    for (const edge of collectModuleEdgesFromSource(file, sourceText)) {
      const target = resolveTarget(file, edge.specifier, knownFiles)
      if (!target) continue
      if (edge.kind === "runtime") {
        runtimeEdges.get(file)!.add(target)
        activeEdges.get(file)!.add(target)
      } else {
        typeOnlyEdges.get(file)!.add(target)
        if (options.includeTypeOnly) {
          activeEdges.get(file)!.add(target)
        }
      }
    }
  }

  return {
    files,
    runtimeEdges,
    typeOnlyEdges,
    sccs: findStronglyConnectedComponents(files, activeEdges),
  }
}

export function loadWorkspaceSources(
  workspaces: readonly WorkspaceUnit[] = WORKSPACE_UNITS,
): Map<string, string> {
  const map = new Map<string, string>()
  for (const file of collectWorkspaceSourceFiles(workspaces)) {
    map.set(file, readFileSync(file, "utf8"))
  }
  return map
}

export function formatSccs(sccs: readonly string[][]): string {
  return sccs
    .map((group, idx) => `SCC #${idx + 1}: ${group.map((file) => relative(repoRoot, file)).join(" <-> ")}`)
    .join("\n")
}

export function importsNamedSymbolFrom(
  filePath: string,
  sourceText: string,
  targetSpecifier: string,
  symbolName: string,
): boolean {
  const sourceFile = parseSourceFile(filePath, sourceText)
  for (const statement of sourceFile.statements) {
    if (!ts.isImportDeclaration(statement)) continue
    if (!ts.isStringLiteral(statement.moduleSpecifier)) continue
    if (statement.moduleSpecifier.text !== targetSpecifier) continue
    const clause = statement.importClause
    if (!clause || clause.isTypeOnly || !clause.namedBindings) continue
    if (!ts.isNamedImports(clause.namedBindings)) continue
    for (const element of clause.namedBindings.elements) {
      if (element.isTypeOnly) continue
      const importedName = element.propertyName?.text ?? element.name.text
      if (importedName === symbolName) return true
    }
  }
  return false
}

export function exportsRuntimeSymbol(
  filePath: string,
  sourceText: string,
  symbolName: string,
): boolean {
  const sourceFile = parseSourceFile(filePath, sourceText)
  for (const statement of sourceFile.statements) {
    if (ts.isExportDeclaration(statement) && !statement.isTypeOnly) {
      if (statement.exportClause && ts.isNamedExports(statement.exportClause)) {
        for (const element of statement.exportClause.elements) {
          if (!element.isTypeOnly && element.name.text === symbolName) return true
        }
      }
    }
    if (
      (ts.isFunctionDeclaration(statement) || ts.isClassDeclaration(statement)) &&
      statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword) &&
      statement.name?.text === symbolName
    ) {
      return true
    }
    if (
      ts.isVariableStatement(statement) &&
      statement.modifiers?.some((m) => m.kind === ts.SyntaxKind.ExportKeyword)
    ) {
      for (const decl of statement.declarationList.declarations) {
        if (ts.isIdentifier(decl.name) && decl.name.text === symbolName) return true
      }
    }
  }
  return false
}
