import { readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

// #2089 (S3-b1a, step 3 plan R1): every request that acts as a Director builds its credential header in
// src/lib/authHeaders.ts, and every request goes through src/lib (apiClient, apiFetch, apiDownload), which keeps the
// one-credential rule. These checks parse the non-test source (V1 review 1019: a line scan missed a call split over
// lines), so a new header literal or raw fetch fails here whatever its formatting.

const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'src')
const HEADER_MODULE = 'lib/authHeaders.ts'
const CREDENTIAL_HEADER = /x-synth-city-(operator-token|user-session)/i
const GLOBAL_OBJECTS = new Set(['window', 'globalThis', 'self'])

/**
 * The raw fetches outside src/lib, each a credential of its own by design. The key is the file; the value names the
 * function that holds the fetch and why it may.
 */
const RAW_FETCH_ALLOWED: Record<string, { holder: string; reason: string }> = {
  'features/agent-mail/actorAuth.ts': {
    holder: 'actorFetch',
    reason: "the external actor's own Bearer credential, never the person's session or key",
  },
  'features/cc-bridge/api.ts': {
    holder: 'attachmentRequest',
    reason: 'terminal ticket (session sent by the helper)',
  },
}

type Found = { line: number; holder: string | null }

function parse(name: string, text: string): ts.SourceFile {
  return ts.createSourceFile(name, text, ts.ScriptTarget.Latest, true, name.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
}

/** The top-level function or variable declaration that holds a node, by name. */
function holderOf(node: ts.Node): string | null {
  let current: ts.Node = node
  while (current.parent && !ts.isSourceFile(current.parent)) current = current.parent
  if (ts.isFunctionDeclaration(current)) return current.name?.text ?? null
  if (ts.isVariableStatement(current)) {
    const declaration = current.declarationList.declarations[0]
    return declaration && ts.isIdentifier(declaration.name) ? declaration.name.text : null
  }
  return null
}

/** Whether a call's callee is the global fetch: `fetch`, `window.fetch`, `globalThis['fetch']`, and so on. */
function isGlobalFetch(callee: ts.Expression): boolean {
  let expression = callee
  while (ts.isParenthesizedExpression(expression) || ts.isNonNullExpression(expression)) expression = expression.expression
  if (ts.isIdentifier(expression)) return expression.text === 'fetch'
  if (ts.isPropertyAccessExpression(expression)) {
    return expression.name.text === 'fetch' && ts.isIdentifier(expression.expression) && GLOBAL_OBJECTS.has(expression.expression.text)
  }
  if (ts.isElementAccessExpression(expression)) {
    const key = expression.argumentExpression
    return ts.isIdentifier(expression.expression) && GLOBAL_OBJECTS.has(expression.expression.text)
      && (ts.isStringLiteral(key) || ts.isNoSubstitutionTemplateLiteral(key)) && key.text === 'fetch'
  }
  return false
}

/** Every call of the global fetch in a source, with its line and holder. */
function rawFetches(name: string, text: string): Found[] {
  const source = parse(name, text)
  const found: Found[] = []
  const visit = (node: ts.Node) => {
    if (ts.isCallExpression(node) && isGlobalFetch(node.expression)) {
      found.push({ line: source.getLineAndCharacterOfPosition(node.getStart()).line + 1, holder: holderOf(node) })
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  return found
}

/** Every string or template literal in a source that names a credential header. */
function headerLiterals(name: string, text: string): number[] {
  const source = parse(name, text)
  const lines: number[] = []
  const visit = (node: ts.Node) => {
    const literal = ts.isStringLiteral(node) || ts.isNoSubstitutionTemplateLiteral(node) || ts.isTemplateHead(node)
      || ts.isTemplateMiddle(node) || ts.isTemplateTail(node)
    if (literal && CREDENTIAL_HEADER.test((node as ts.LiteralLikeNode).text)) {
      lines.push(source.getLineAndCharacterOfPosition(node.getStart()).line + 1)
    }
    ts.forEachChild(node, visit)
  }
  visit(source)
  return lines
}

function sourceFiles(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const full = path.join(dir, name)
    if (statSync(full).isDirectory()) return sourceFiles(full)
    return /\.(ts|tsx)$/.test(name) && !/\.test\.(ts|tsx)$/.test(name) ? [full] : []
  })
}

const files = sourceFiles(SRC).map((full) => ({
  name: path.relative(SRC, full).split(path.sep).join('/'),
  text: readFileSync(full, 'utf8'),
}))

describe('credential headers and raw fetches (#2089)', () => {
  it('names the credential headers only in lib/authHeaders.ts', () => {
    expect(files.some(({ name }) => name === HEADER_MODULE)).toBe(true)
    const outside = files.filter(({ name }) => name !== HEADER_MODULE)
      .flatMap(({ name, text }) => headerLiterals(name, text).map((line) => `${name}:${line}`))
    expect(outside).toEqual([])
  })

  it('sends a raw fetch only from lib, or from the two allow-listed credentials of their own', () => {
    const unexpected = files.filter(({ name }) => !name.startsWith('lib/')).flatMap(({ name, text }) =>
      rawFetches(name, text)
        .filter(({ holder }) => RAW_FETCH_ALLOWED[name]?.holder !== holder)
        .map(({ line, holder }) => `${name}:${line} (${holder ?? 'top level'})`))
    expect(unexpected).toEqual([])
  })

  it('keeps the allow-list exact: every entry still holds its raw fetch, with its reason', () => {
    expect(Object.keys(RAW_FETCH_ALLOWED).sort()).toEqual(['features/agent-mail/actorAuth.ts', 'features/cc-bridge/api.ts'])
    expect(RAW_FETCH_ALLOWED['features/cc-bridge/api.ts'].reason).toBe('terminal ticket (session sent by the helper)')
    for (const [name, { holder, reason }] of Object.entries(RAW_FETCH_ALLOWED)) {
      expect(reason.length, name).toBeGreaterThan(0)
      const file = files.find((candidate) => candidate.name === name)
      expect(file, name).toBeDefined()
      expect(rawFetches(name, file!.text).map((found) => found.holder), name).toEqual([holder])
    }
  })
})

describe('the scanner sees through source formatting (V1 review 1019)', () => {
  const calls = (text: string) => rawFetches('probe.ts', text).length

  it.each([
    ['a call split over lines', 'export function a() { return fetch\n  ("/api/v1/x") }'],
    ['a comment before the parenthesis', 'export function a() { return fetch /* c */ ("/x") }'],
    ['window on one line, .fetch on the next', 'export function a() { return window\n  .fetch("/x") }'],
    ['globalThis by bracket', "export function a() { return globalThis['fetch']('/x') }"],
    ['self with an optional call', 'export function a() { return self.fetch?.("/x") }'],
    ['an optional call of fetch', 'export function a() { return fetch?.("/x") }'],
  ])('finds %s', (_name, text) => {
    expect(calls(text)).toBe(1)
  })

  it('does not count a method named fetch on another object, nor the word in a comment or string', () => {
    expect(calls('export function a(client: { fetch(u: string): void }) { client.fetch("/x") }')).toBe(0)
    expect(calls('// fetch("/x")\nexport const note = "fetch(\'/x\')"')).toBe(0)
  })

  it('names the holder of a raw fetch, and finds a header name in a template literal', () => {
    expect(rawFetches('probe.ts', 'async function attachmentRequest() {\n  const r = await fetch\n(`x`)\n  return r\n}')
      .map((found) => found.holder)).toEqual(['attachmentRequest'])
    expect(headerLiterals('probe.ts', 'const h = { [`X-Synth-City-${"Operator"}-Token`]: "k" }\nconst s = `x-synth-city-user-session`'))
      .toEqual([2])
  })
})
