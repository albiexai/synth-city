import '@testing-library/jest-dom/vitest'
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, test, vi } from 'vitest'

import type { AgentTeamSlot } from '@/types/agentTeams'
import { resetFactoryReads } from '@/features/factory/reads'
import { fixtureFetch, jsonResponse } from '../../../tests/helpers/factory'
import { MemberQueues } from './MemberQueue'
import { TeamMemberRow } from './TeamMemberRow'

const slot: AgentTeamSlot = {
  id: 1,
  preset_id: 1,
  position: 0,
  display_name: 'Builder',
  provider: 'claude-code',
  repo_id: 'fixture',
  repo_path: '/work/fixture',
  repo_name: 'fixture',
  launch_mode: 'plain',
  launch_options: {},
  enabled: true,
  created_at: '',
  updated_at: '',
}
const noWork = () => fixtureFetch(() => jsonResponse({ items: [], total: 0, has_more: false, next_cursor: null }))
const inRouter = (node: React.ReactNode) => <MemoryRouter>{node}</MemoryRouter>

afterEach(() => {
  cleanup()
  resetFactoryReads()
  vi.unstubAllGlobals()
})

const noop = () => undefined
const actions = { onLaunch: noop, onEdit: noop, onSetLeader: null, onMove: noop, onDelete: noop }

test('shows folder trust pending or failed until a launch prepares it, and clears it when ready', () => { // invariant
  noWork()
  const props = { teamId: 1, isLeader: true, first: true, last: true, status: null, actions }
  const { rerender } = render(
    inRouter(<TeamMemberRow {...props} slot={{ ...slot, workspace_trust_status: 'pending' }} />),
  )
  expect(screen.getByText('Folder trust pending')).toBeVisible()
  rerender(inRouter(<TeamMemberRow {...props} slot={{ ...slot, workspace_trust_status: 'failed' }} />))
  expect(screen.getByText('Folder trust failed')).toBeVisible()
  expect(screen.queryByText('Folder trust pending')).not.toBeInTheDocument()
  rerender(inRouter(<TeamMemberRow {...props} slot={{ ...slot, workspace_trust_status: 'ready' }} />))
  expect(screen.queryByText('Folder trust pending')).not.toBeInTheDocument()
  expect(screen.queryByText('Folder trust failed')).not.toBeInTheDocument()
})

test('shows the member queue inside the card of an enabled member only', async () => {
  noWork()
  const props = { teamId: 1, isLeader: false, first: true, last: true, status: null, actions }
  const queues = (member: AgentTeamSlot) => inRouter(
    <MemberQueues teamId={1}>
      <TeamMemberRow {...props} slot={member} />
    </MemberQueues>,
  )
  const { rerender } = render(queues(slot))
  await waitFor(() => expect(screen.getByText('Idle · Nothing queued')).toBeVisible())
  expect(screen.getByRole('group', { name: 'Queue of Builder' })).toBeVisible()
  rerender(queues({ ...slot, enabled: false }))
  expect(screen.queryByRole('group', { name: 'Queue of Builder' })).not.toBeInTheDocument()
})
