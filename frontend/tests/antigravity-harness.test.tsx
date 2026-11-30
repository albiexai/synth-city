import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { connectedHarnessNames, mailConfirm, mailSetupState, mailTechnicalLines } from '@/features/agent-mail/mailSetup'
import { ProviderLaunchOptionsFields } from '@/features/providers/ProviderLaunchOptionsFields'
import type { AgentMailInstallStatus } from '@/types/agentMail'
import type { ProviderLaunchOptionsResponse } from '@/types/providers'

const MCP_FILE = '/home/u/.gemini/config/mcp_config.json'
const HOOKS_FILE = '/home/u/.gemini/config/hooks.json'

function status(overrides: Partial<AgentMailInstallStatus>): AgentMailInstallStatus {
  return {
    claude_code_hooks: [], claude_code_hooks_missing: ['SessionStart'], claude_code_mcp_installed: false,
    codex_hooks: [], codex_hooks_missing: ['SessionStart'], codex_mcp_installed: false,
    copilot_hooks: [], copilot_hooks_missing: ['sessionStart'], copilot_mcp_installed: false,
    opencode_plugin_events: [], opencode_plugin_events_missing: ['session.created'], opencode_mcp_installed: false,
    pi_mail_ready: false,
    antigravity_cli_available: true, antigravity_mcp_installed: false, antigravity_hooks: [],
    antigravity_hooks_missing: ['SessionStart', 'PreInvocation', 'PreToolUse'],
    antigravity_mcp_config_path: MCP_FILE, antigravity_hooks_path: HOOKS_FILE,
    ...overrides,
  } as AgentMailInstallStatus
}

const CONNECTED = { antigravity_mcp_installed: true, antigravity_hooks: ['SessionStart', 'PreInvocation', 'PreToolUse'], antigravity_hooks_missing: [] }

describe('Antigravity CLI harness', () => { // invariant
  it('reads its setup state from the Antigravity install fields, and treats a status without them as not set up', () => {
    expect(mailSetupState('antigravity-cli', status({}))).toBe('not_set_up')
    expect(mailSetupState('antigravity-cli', status({ antigravity_mcp_installed: true }))).toBe('partial')
    expect(mailSetupState('antigravity-cli', status({ antigravity_hooks: ['SessionStart'], antigravity_hooks_missing: ['PreInvocation', 'PreToolUse'] }))).toBe('partial')
    expect(mailSetupState('antigravity-cli', status(CONNECTED))).toBe('connected')
    expect(connectedHarnessNames(status(CONNECTED))).toContain('Antigravity CLI')
    const older = status({})
    for (const key of ['antigravity_mcp_installed', 'antigravity_hooks', 'antigravity_hooks_missing'] as const) delete older[key]
    expect(mailSetupState('antigravity-cli', older)).toBe('not_set_up')
  })

  it('names both real files and the agy-safe MCP server key in its confirmations, and falls back to the documented locations', () => {
    const value = status({})
    const setup = mailConfirm('antigravity-cli', 'setup', value)
    expect(setup.title).toBe('Install Agent Mail for Antigravity CLI')
    expect(setup.description).toContain('before Albiex Synth City')
    expect(setup.mutations.join('\n')).toContain(MCP_FILE)
    expect(setup.mutations.join('\n')).toContain(HOOKS_FILE)
    expect(setup.mutations.join('\n')).toContain('MCP server synth-city-mail')
    expect(setup.mutations.join('\n')).not.toContain('MCP server albiex-synth-city-mail')
    const remove = mailConfirm('antigravity-cli', 'remove', value)
    expect(remove.title).toBe('Remove Agent Mail from Antigravity CLI')
    expect(remove.mutations.join('\n')).toContain(MCP_FILE)
    expect(remove.mutations.join('\n')).toContain(HOOKS_FILE)
    expect(remove.mutations.join('\n')).toContain('MCP server synth-city-mail')
    // An earlier Synth City entry under the old key is migrated or removed too.
    expect(remove.mutations.join('\n')).toContain('albiex-synth-city-mail')
    const fallback = mailConfirm('antigravity-cli', 'setup', status({ antigravity_mcp_config_path: null, antigravity_hooks_path: null })).mutations.join('\n')
    expect(fallback).toContain('~/.gemini/config/mcp_config.json')
    expect(fallback).toContain('~/.gemini/config/hooks.json')
  })

  it('shows its technical details, and counts partly installed hooks', () => {
    const connected = mailTechnicalLines('antigravity-cli', status(CONNECTED))
    expect(connected.find((line) => line.label === 'Team launch readiness')?.value).toMatch(/blocked/)
    expect(connected).toContainEqual({ label: 'MCP file', value: MCP_FILE })
    expect(connected).toContainEqual({ label: 'Hooks file', value: HOOKS_FILE })
    expect(connected).toContainEqual({ label: 'Hooks', value: 'installed' })
    const lines = mailTechnicalLines('antigravity-cli', status({ antigravity_hooks: ['SessionStart'], antigravity_hooks_missing: ['PreInvocation', 'PreToolUse'] }))
    expect(lines).toContainEqual({ label: 'Hooks', value: '1/3 installed' })
    expect(lines).toContainEqual({ label: 'MCP', value: 'not installed' })
  })

  it('offers a model field and reasoning effort, but no platform', () => {
    const descriptor = {
      provider: 'antigravity-cli', bedrock_supported: false, reasoning_effort_supported: true,
      reasoning_effort_options: [{ value: 'high', label: 'high' }],
      model_options: [],
    } as unknown as ProviderLaunchOptionsResponse
    render(<ProviderLaunchOptionsFields provider="antigravity-cli" value={{}} onChange={() => {}} descriptor={descriptor} />)
    expect(screen.getByLabelText('Model')).toBeInTheDocument()
    expect(screen.getByText('Reasoning effort')).toBeInTheDocument()
    expect(screen.queryByText('Platform')).toBeNull()
    expect(screen.getByText(/Antigravity CLI/)).toBeInTheDocument()
  })
})
