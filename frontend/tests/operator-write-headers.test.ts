import { afterEach, describe, expect, it } from 'vitest'
import { clearOperatorToken, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { operatorWriteHeaders } from '../src/lib/api'

describe('operatorWriteHeaders', () => { // invariant
  afterEach(() => clearOperatorToken())

  it('sends the stored Director key on writes only', () => {
    setOperatorToken('director-key')
    for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'post']) {
      expect(operatorWriteHeaders(method)).toEqual({ 'X-Synth-City-Operator-Token': 'director-key' })
    }
    for (const method of ['GET', 'HEAD', 'OPTIONS', undefined]) {
      expect(operatorWriteHeaders(method)).toEqual({})
      expect(operatorWriteHeaders(method, 'config/files')).toEqual({})
    }
    // Codebase audit 2026-11-30 (WS-3 CRIT-1): reads that return a named file's content carry the key too.
    for (const endpoint of ['config/raw?path=a', '/codex-config/file?path=a', 'memory/file?file_path=a',
      'memory/imports?file_path=a', 'codex-config/raw?path=a']) {
      expect(operatorWriteHeaders('GET', endpoint)).toEqual({ 'X-Synth-City-Operator-Token': 'director-key' })
    }
  })

  it('sends nothing when no key is stored', () => {
    expect(operatorWriteHeaders('POST')).toEqual({})
  })
})
