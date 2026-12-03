import { MemoryRouter } from 'react-router-dom'
import { act, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AutonomyPanel } from '../src/features/agent-teams/AutonomyPanel'
import { hasLiveQueuedHandoff, queuedHandoffAge } from '../src/features/agent-teams/queuedHandoff'
import type { AgentTeamPreset, GithubWorkItem } from '../src/types/agentTeams'

vi.mock('../src/features/agent-teams/BacklogCoordination', () => ({ BacklogCoordination: () => null }))
vi.mock('../src/features/agent-teams/api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/features/agent-teams/api')>()
  return { ...actual, fetchGithubRecoveryGateActive: vi.fn().mockResolvedValue({ active: false }) }
})

const QUEUED_AT = '2026-09-29T12:00:00Z'
const EXPIRES_AT = '2026-09-29T12:30:00Z'
const at = (iso: string, plusMinutes = 0) => Date.parse(iso) + plusMinutes * 60_000

const item = {
  id: 23,
  scope_id: 2,
  issue_number: 821,
  issue_title: 'Fix playback',
  dispatch_status: 'dispatched',
  handoff_state: 'queued',
  handoff_target_slot_id: 7,
  handoff_queued_at: QUEUED_AT,
  handoff_expires_at: EXPIRES_AT,
} as GithubWorkItem

const preset: AgentTeamPreset = {
  id: 1,
  name: 'Test team',
  created_at: QUEUED_AT,
  updated_at: QUEUED_AT,
  autonomy_enabled: false,
  slots: [],
}

afterEach(() => vi.useRealTimers())

describe('queued handoff', () => {
  it('shows the age in whole minutes and Unavailable without a queue time', () => {
    expect(queuedHandoffAge(item, at(QUEUED_AT, 10.9))).toBe('10 min ago')
    expect(queuedHandoffAge(item, at(QUEUED_AT, -3))).toBe('0 min ago')
    expect(queuedHandoffAge({ ...item, handoff_queued_at: undefined }, at(QUEUED_AT, 10))).toBe('Unavailable')
  })

  it('is live only while queued, targeted and before the expiry', () => {
    expect(hasLiveQueuedHandoff(item, at(EXPIRES_AT, -1))).toBe(true)
    expect(hasLiveQueuedHandoff(item, at(EXPIRES_AT))).toBe(false)
    expect(hasLiveQueuedHandoff({ ...item, handoff_state: 'accepted' }, at(QUEUED_AT, 1))).toBe(false)
    expect(hasLiveQueuedHandoff({ ...item, handoff_target_slot_id: undefined }, at(QUEUED_AT, 1))).toBe(false)
  })

  it('moves the displayed age on with the clock and drops the handoff at its expiry', () => {
    vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'], now: at(QUEUED_AT, 10) })
    render(
      <MemoryRouter>
        <AutonomyPanel
          preset={preset} scopes={[]} workItems={[item]} loading={false} refreshing={false} lastRefreshedAt={null}
          loadError={null} onRefresh={vi.fn()} onToggleAutonomy={vi.fn()} onSetDispatchPause={vi.fn()}
        />
      </MemoryRouter>,
    )
    expect(screen.getByText('10 min ago')).toBeInTheDocument()
    act(() => { vi.advanceTimersByTime(5 * 60_000) })
    expect(screen.getByText('15 min ago')).toBeInTheDocument()
    act(() => { vi.advanceTimersByTime(20 * 60_000) })
    expect(screen.queryByText(/min ago/)).not.toBeInTheDocument()
  })
})
