import { describe, expect, it } from 'vitest'
import { harnessSummary } from '../src/components/layout/harnessSummary'

const harness = (display_name: string, installed: boolean, version: string | null = null, unavailable_reason: string | null = null) =>
  ({ display_name, installed, version, unavailable_reason })

describe('header harness summary', () => { // invariant
  it('shows one count for any number of installed harnesses, with each version in its title', () => {
    const summary = harnessSummary([harness('Claude Code', true, '2.1.0'), harness('Codex CLI', true, '0.50.0'), harness('Pi', true, '1.0.0'),
      harness('OpenCode CLI', true, '2.0.0'), harness('GitHub Copilot CLI', true, '1.0.0'), harness('Muse Code', true, '1.4.8')])
    expect(summary.label).toBe('6 installed')
    expect(summary.problem).toBe(false)
    expect(summary.title).toContain('6 of 6 supported harnesses installed for this factory')
    expect(summary.title.split('\n').slice(1)).toEqual(['Claude Code v2.1.0', 'Codex CLI v0.50.0', 'Pi v1.0.0', 'OpenCode CLI v2.0.0', 'GitHub Copilot CLI v1.0.0', 'Muse Code v1.4.8'])
    // The API names Codex "Codex"; the header uses the provider list's "Codex CLI".
    expect(harnessSummary([{ id: 'codex-cli', ...harness('Codex', true, '0.50.0') }]).title.split('\n').at(1)).toBe('Codex CLI v0.50.0')
  })

  it('names a missing harness as a problem', () => {
    const missing = harness('Pi', false, null, 'pi not found on PATH')
    const summary = harnessSummary([harness('Claude Code', true, '2.1.0'), missing], missing)
    expect(summary.label).toBe('1 installed')
    expect(summary.problem).toBe(true)
    expect(summary.title).toContain('1 of 2 supported harnesses installed for this factory')
    expect(summary.title).toContain('Pi missing: pi not found on PATH')
  })

  it('uses the singular for one harness and says installed when there is no version', () => {
    const summary = harnessSummary([harness('Claude Code', true)])
    expect(summary.label).toBe('1 installed')
    expect(summary.title.split('\n').at(1)).toBe('Claude Code installed')
  })
})

// #1069: the chosen user's Claude Code version, or the exact unknown message, whether or not the controller has a claude.
const UNKNOWN = "version unknown (cannot read the agent user's install)"
const scoped = (installed: boolean, extra: Record<string, unknown>) =>
  ({ display_name: 'Claude Code', installed, version: null, unavailable_reason: null, ...extra })

describe('header harness summary with a chosen user\'s Claude Code version', () => { // invariant
  it('names the version and its user when the controller has a claude', () => {
    const summary = harnessSummary([scoped(true, { version: '2.1.326', version_user: 'agentuser' })])
    expect(summary.title.split('\n').at(1)).toBe('Claude Code v2.1.326 (agentuser)')
  })

  it('names the version and its user when the controller has NO claude, and still counts the controller binary as missing', () => {
    const missing = scoped(false, { version: '2.1.326', version_user: 'agentuser' })
    const summary = harnessSummary([missing], missing)
    expect(summary.title.split('\n').at(1)).toBe('Claude Code v2.1.326 (agentuser); controller binary missing')
    expect(summary.label).toBe('0 installed')
    expect(summary.problem).toBe(true)
  })

  it('shows the exact unknown message, installed or not, and the controller\'s missing reason when there is one', () => {
    expect(harnessSummary([scoped(true, { version_user: 'agentuser', version_unknown_reason: UNKNOWN })]).title.split('\n').at(1)).toBe(`Claude Code ${UNKNOWN}`)
    expect(harnessSummary([scoped(false, { version_user: 'agentuser', version_unknown_reason: UNKNOWN, unavailable_reason: 'claude not found on PATH' })]).title.split('\n').at(1))
      .toBe(`Claude Code ${UNKNOWN}; controller binary missing: claude not found on PATH`)
  })

  it('leaves every other harness and the controller\'s own scope exactly as before', () => {
    const summary = harnessSummary([scoped(true, { version: '2.1.326', version_user: 'agentuser' }), harness('Codex CLI', true, '0.50.0'), harness('Pi', false, null, 'pi not found on PATH')])
    expect(summary.title.split('\n').slice(1)).toEqual(['Claude Code v2.1.326 (agentuser)', 'Codex CLI v0.50.0', 'Pi missing: pi not found on PATH'])
    expect(harnessSummary([harness('Claude Code', true, '2.1.0')]).title.split('\n').at(1)).toBe('Claude Code v2.1.0')
    expect(harnessSummary([harness('Claude Code', false)]).title.split('\n').at(1)).toBe('Claude Code missing')
  })
})
