import { readdirSync, readFileSync, statSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

// #2089 (S3-b1a, step 3 plan R1): every request that acts as a Director builds its credential header in
// src/lib/authHeaders.ts, and every request goes through src/lib (apiClient, apiFetch, apiDownload), which keeps the
// one-credential rule. These checks read the non-test source, so a new header literal or raw fetch fails here.

const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', 'src')
const HEADER_MODULE = 'lib/authHeaders.ts'
const CREDENTIAL_HEADER = /x-synth-city-(operator-token|user-session)/i
// A bare fetch( and a fetch reached through the global object (window., globalThis., self.) are both raw fetches.
const RAW_FETCH = /(^|[^\w.])fetch\(|\b(window|globalThis|self)\.fetch\(/

/**
 * The raw fetches outside src/lib, each a credential of its own by design, never the person's session or key. The
 * key is the file; the value names the function that holds the fetch and why it may.
 */
const RAW_FETCH_ALLOWED: Record<string, { holder: string; reason: string }> = {
  'features/agent-mail/actorAuth.ts': {
    holder: 'actorFetch',
    reason: "the external actor's own Bearer credential, never the person's session or key",
  },
  'features/cc-bridge/api.ts': {
    holder: 'attachmentRequest',
    reason: 'a terminal attachment ticket, its own credential',
  },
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
  lines: readFileSync(full, 'utf8').split('\n'),
}))

/** Lines matching a pattern, outside comments, as "file:line". */
function matches(pattern: RegExp, keep: (name: string) => boolean): string[] {
  return files.filter(({ name }) => keep(name)).flatMap(({ name, lines }) => lines.flatMap((line, index) => {
    const code = line.trim()
    if (code.startsWith('//') || code.startsWith('*') || code.startsWith('/*')) return []
    return pattern.test(line) ? [`${name}:${index + 1}`] : []
  }))
}

/** The top-level function a line belongs to: the nearest declaration above it that starts its line. */
function holderOf(name: string, line: number): string | null {
  const lines = files.find((file) => file.name === name)!.lines
  for (let index = line - 1; index >= 0; index -= 1) {
    const declared = lines[index].match(/^(?:export\s+)?(?:async\s+)?(?:function\s+(\w+)|(?:const|let)\s+(\w+)\s*=)/)
    if (declared) return declared[1] ?? declared[2]
  }
  return null
}

describe('credential headers and raw fetches (#2089)', () => {
  it('names the credential headers only in lib/authHeaders.ts', () => {
    expect(files.some(({ name }) => name === HEADER_MODULE)).toBe(true)
    expect(matches(CREDENTIAL_HEADER, (name) => name !== HEADER_MODULE)).toEqual([])
  })

  it('sends a raw fetch only from lib, or from the two allow-listed credentials of their own', () => {
    const outside = matches(RAW_FETCH, (name) => !name.startsWith('lib/'))
    const unexpected = outside.filter((place) => {
      const [name, line] = place.split(':')
      const allowed = RAW_FETCH_ALLOWED[name]
      return !allowed || holderOf(name, Number(line)) !== allowed.holder
    })
    expect(unexpected).toEqual([])
  })

  it('keeps the allow-list exact: every entry still holds its raw fetch, with a reason', () => {
    expect(Object.keys(RAW_FETCH_ALLOWED).sort()).toEqual(['features/agent-mail/actorAuth.ts', 'features/cc-bridge/api.ts'])
    for (const [name, { holder, reason }] of Object.entries(RAW_FETCH_ALLOWED)) {
      expect(reason.length, name).toBeGreaterThan(0)
      const places = matches(RAW_FETCH, (file) => file === name)
      expect(places.map((place) => holderOf(name, Number(place.split(':')[1]))), name).toEqual([holder])
    }
  })
})
