import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { AgentMailPage } from '@/features/agent-mail/AgentMailPage'
import { fetchMaintainerMessages, type MaintainerMessagePage } from '@/features/agent-mail/api'
import { PermissionsProvider } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'

vi.mock('@/features/agent-mail/api', async original => ({
  ...await original<typeof import('@/features/agent-mail/api')>(),
  fetchMaintainerMessages: vi.fn(), fetchAgentMailTeam: vi.fn().mockResolvedValue({ members: [] }),
  fetchAgentMailMessages: vi.fn().mockResolvedValue([]),
  fetchAgentMailAuthenticationStatus: vi.fn().mockResolvedValue({ director_key_configured: false }),
}))
vi.mock('@/features/auth/useSession', async original => ({
  ...await original<typeof import('@/features/auth/useSession')>(), useAuthState: vi.fn(),
}))
afterEach(() => { cleanup(); vi.clearAllMocks() })

it('renders plain text for a Director and removes history when the directorship ends', async () => {
  const literal = '<img src=x onerror=alert(1)>'
  const first: MaintainerMessagePage = { messages: [{
      id: 8, team_id: 1, team_name: 'Alpha', maintainer_name: 'Maintenance',
      direction: 'to_maintainer', text: literal, created_at: '2026-12-31T02:00:00Z',
      read_at: null, urgent: true,
    }], next_before: 8 }
  vi.mocked(fetchMaintainerMessages).mockResolvedValueOnce(first).mockResolvedValueOnce({ messages: [], next_before: null })
    .mockRejectedValueOnce(new Error('Read refused')).mockResolvedValueOnce(first)
  const me = { user_id: 1, github_login: null, display_name: 'Director', role: 'member' as const,
    credential: 'session' as const, directed_preset_ids: [1], github_avatar_url: null }
  const state = { status: { signin_enabled: true, device_flow_enabled: false }, me,
    session: true, key: false, credential: 'session:fixture', known: true, statusFailed: false,
    identityReadFinished: true, tabOnlyPath: null, leaving: false }
  vi.mocked(useAuthState).mockReturnValue(state)
  const page = () => <MemoryRouter initialEntries={['/agent-mail?tab=maintainer']}>
    <PermissionsProvider><AgentMailPage /></PermissionsProvider></MemoryRouter>
  const view = render(page())
  expect(await screen.findByText(literal)).toBeInTheDocument()
  const history = within(screen.getByRole('region', { name: 'Maintainer messages' }))
  expect(history.getByText(literal).querySelector('img')).toBeNull()
  expect(screen.getByText('Supervisor → Maintenance')).toBeInTheDocument()
  expect(screen.getByText('Unread')).toBeInTheDocument()
  expect(screen.getByText('Urgent')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Older messages' }))
  expect(await screen.findByText('No maintainer messages.')).toBeInTheDocument()
  expect(fetchMaintainerMessages).toHaveBeenLastCalledWith(8, expect.any(AbortSignal))
  expect(history.queryByRole('button', { name: /send|mark as read/i })).not.toBeInTheDocument()
  fireEvent.click(history.getByRole('button', { name: 'Refresh' }))
  expect(await history.findByRole('alert')).toHaveTextContent('Read refused')
  fireEvent.click(history.getByRole('button', { name: 'Refresh' }))
  expect(await screen.findByText(literal)).toBeInTheDocument()
  vi.mocked(useAuthState).mockReturnValue({ ...state, me: { ...me, directed_preset_ids: [] } })
  view.rerender(page())
  expect(screen.queryByText(literal)).not.toBeInTheDocument()
  cleanup()
  render(page())
  expect(screen.queryByRole('tab', { name: 'Maintainer messages' })).not.toBeInTheDocument()
  expect(fetchMaintainerMessages).toHaveBeenCalledTimes(4)
})
