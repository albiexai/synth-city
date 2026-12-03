import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, expect, it, vi } from 'vitest'
import App from '@/App'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { clearOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'

const path = '/api/v1/external/agent-mail/actors'
const actor = {
  id: 12, actor_key: 'local-tool', display_name: 'Local tool', kind: 'external_tool',
  created_at: '2026-11-26T10:00:00', last_used_at: null, revoked_at: null,
}

afterEach(() => {
  clearOperatorToken()
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

it('rotates an actor, copies its token, and clears the reveal before revoke and restore', async () => { // invariant
  window.history.replaceState(null, '', '/agent-mail/external-actors')
  setOperatorToken('test-director-key')
  const revoked = { ...actor, revoked_at: '2026-11-28T10:00:00' }
  const fetchMock = vi.fn(async (url: string) => {
    if (url === path) return Response.json([actor])
    if (url === `${path}/12/rotate`) return Response.json({ actor, token: 'one-time-rotated-token' })
    if (url === `${path}/12/revoke`) return Response.json(revoked)
    if (url === `${path}/12/restore`) return Response.json({ actor, token: 'one-time-restored-token' })
    return Response.json({ projects: [], presets: [], providers: [] })
  })
  vi.stubGlobal('fetch', fetchMock)
  vi.stubGlobal('matchMedia', vi.fn(() => ({ matches: false })))
  vi.stubGlobal('APP_VERSION', 'test')
  const user = userEvent.setup()
  render(<ThemeProvider><App /></ThemeProvider>)
  expect(await screen.findByRole('heading', { name: 'Local tool' })).toBeInTheDocument()
  const headers = { 'X-Synth-City-Operator-Token': 'test-director-key' }
  expect(fetchMock).toHaveBeenCalledWith(path, expect.objectContaining({ headers: expect.objectContaining(headers) }))

  async function confirm(action: string) {
    await user.click(screen.getByRole('button', { name: `${action} Local tool` }))
    const confirmation = screen.getByRole('alertdialog')
    await user.click(within(confirmation).getByRole('button', { name: action }))
    expect(fetchMock).toHaveBeenCalledWith(`${path}/12/${action.toLowerCase()}`, expect.objectContaining({
      method: 'POST', headers: expect.objectContaining(headers),
    }))
  }

  await confirm('Rotate')
  const reveal = await screen.findByRole('dialog', { name: 'New token' })
  expect(within(reveal).getByText('one-time-rotated-token')).toBeInTheDocument()
  expect(JSON.stringify(localStorage)).not.toContain('one-time-rotated-token')
  expect(JSON.stringify(sessionStorage)).not.toContain('one-time-rotated-token')
  await user.click(within(reveal).getByRole('button', { name: 'Copy token' }))
  expect(await navigator.clipboard.readText()).toBe('one-time-rotated-token')
  await user.click(within(reveal).getByRole('button', { name: 'Done' }))
  expect(screen.queryByText('one-time-rotated-token')).not.toBeInTheDocument()

  await confirm('Revoke')
  expect(await screen.findByRole('button', { name: 'Restore Local tool' })).toBeEnabled()
  expect(screen.queryByRole('button', { name: 'Rotate Local tool' })).not.toBeInTheDocument()
  await confirm('Restore')
  expect(await screen.findByText('one-time-restored-token')).toBeInTheDocument()
  await user.keyboard('{Escape}')
  expect(screen.queryByText('one-time-restored-token')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Rotate Local tool' })).toBeEnabled()
})
