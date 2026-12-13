import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { surfaceName } from '../src/features/harnesses/surfaceCatalog'

const source = (path: string) => readFileSync(resolve(__dirname, '../src', path), 'utf8')

describe('issue 1165 copy', () => { // invariant
  it('uses the Director wording and the Assigned harness, GitHub Copilot CLI and Codex session history labels in the source', () => {
    {
      for (const path of ['features/cc-bridge/KillSessionDialog.tsx', 'features/cc-bridge/ImageAttachmentDialog.tsx']) {
        expect(source(path), path).not.toMatch(/operator token/i)
        expect(source(path), path).toContain('Director key')
      }
    }

    {
      const page = source('features/agent-teams/AgentTeamsPage.tsx')
      expect(page).not.toContain('Operator selected the Leader')
      expect(page).toContain('Director selected the Leader in the team roster.')
    }

    {
      const filters = source('features/factory/filters.tsx')
      expect(filters).not.toContain('Team roster harness')
      expect(filters).toContain('Assigned harness')
    }

    {
      expect(source('features/cc-bridge/CCBridgePage.tsx')).toContain("{ value: 'copilot-cli', label: 'GitHub Copilot CLI' }")
      expect(source('features/cc-bridge/NewSessionDialog.tsx')).toContain("isCopilot ? 'GitHub Copilot CLI' : 'Codex'} session")
    }

    {
      expect(source('features/native-settings/NativeRoute.tsx')).toContain("Session history isn't available for Codex CLI yet")
    }
  })

  it('drops CLAUDE.md from the Codex memory name and keeps it for Claude', () => {
    expect(surfaceName('codex-cli', 'memory')).toBe('Memory')
    expect(surfaceName('claude-code', 'memory')).toBe('Memory (CLAUDE.md)')
    expect(surfaceName('claude-code', 'config')).toBe('Configuration')
  })

  it('names no surface from a property that an object inherits', () => {
    for (const provider of ['claude-code', 'codex-cli']) {
      for (const surface of ['constructor', 'toString', '__proto__']) expect(surfaceName(provider, surface), `${provider}/${surface}`).toBeUndefined()
    }
    for (const provider of ['constructor', 'toString', '__proto__']) expect(surfaceName(provider, 'name'), provider).toBeUndefined() // an inherited provider key
    expect(surfaceName('constructor', 'config')).toBe('Configuration') // an unknown provider still gets the catalog name
  })
})
