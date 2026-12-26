import '@testing-library/jest-dom/vitest'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { resetFactoryReads } from '@/features/factory/reads'
import { WorkPage } from '@/features/factory/pages/WorkPage'
import repositories from '../../../tests/fixtures/factory/v1-p04/repositories.json'
import work from '../../../tests/fixtures/factory/v1-p04/work-items.json'
import { fixtureFetch, jsonResponse, settle, visibility } from '../../../tests/helpers/factory'
import { MemberQueue, MemberQueues } from './MemberQueue'

const WORK = 'factory/work-items'
type Category = 'active' | 'queued' | 'attention' | 'waiting'
const row = (id: number, issue: number, title: string, category: Category, slot = 5, extra: { scope?: number; position?: number; status?: string } = {}) => ({
  category,
  item: { id, issue_number: issue, issue_title: title, dispatch_status: extra.status ?? (category === 'active' ? 'dispatched' : 'pending') },
  owner: { slot_id: slot },
  repository: { scope_id: extra.scope ?? 1 },
  owner_queue_position: category === 'queued' ? extra.position ?? id : undefined,
})
type Rows = ReturnType<typeof row>[]
const answer = (items: Rows, more = false) => jsonResponse({ items, total: items.length, has_more: more, next_cursor: more ? 'next' : null })
const queued = (...ids: number[]) => ids.map((id, index) => row(id, 1400 + id, `q${id}`, 'queued', 5, { position: index + 1 }))

function serve(respond: () => Response | Promise<Response>) {
  return fixtureFetch((path) => {
    if (path !== WORK) throw new Error(`Unexpected request: ${path}`)
    return respond()
  })
}

function show(slots: number[] = [5], options: { enabled?: boolean } = {}) {
  render(
    <MemoryRouter>
      <MemberQueues teamId={3}>
        {slots.map((slot) => <MemberQueue key={slot} teamId={3} slotId={slot} name={`M${slot}`} enabled={options.enabled ?? true} />)}
      </MemberQueues>
    </MemoryRouter>,
  )
}
const card = (slot = 5) => within(screen.getByRole('group', { name: `Queue of M${slot}` }))
/** A queued item without a position: the server gives none to an item that a dependency holds. */
const held = (id: number, issue: number, slot = 5, scope = 1) =>
  ({ ...row(id, issue, `held ${issue}`, 'queued', slot, { scope }), owner_queue_position: undefined })
const group = (slot: number, label: string) =>
  within(card(slot).getByText(label).parentElement!).queryAllByRole('link').map((link) => link.textContent)

afterEach(() => {
  cleanup()
  resetFactoryReads()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('the queue on a member card (#1413)', () => {
  it('reads the team once for eight members, and once more on the next poll, never once per member', async () => {
    vi.useFakeTimers({ now: new Date('2026-12-16T12:00:00Z') })
    await visibility('visible')
    const { requests } = serve(() => answer([]))
    show([1, 2, 3, 4, 5, 6, 7, 8])
    await settle()
    await settle()
    expect(screen.getAllByText('Idle · Nothing queued')).toHaveLength(8)
    expect(requests).toHaveLength(1)
    expect(`${requests[0].path}?${requests[0].query}`).toBe('factory/work-items?team_id=3&category=open&sort=status&limit=100')
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    await settle()
    expect(requests).toHaveLength(2)
    expect(requests.every(({ path, query }) => path === WORK && !query.has('owner_slot_id') && !query.has('cursor'))).toBe(true)
  })

  it('shows each member its own running item with its state, and the queue in the order of Work', async () => {
    serve(() => answer([
      row(11, 1363, 'Show the plan-size limit in Work', 'active', 5, { status: 'verifying' }),
      row(12, 1500, 'Someone else', 'active', 6),
      // Repository 1 comes before repository 2, then queue position: the key of Work's owner filter.
      row(21, 1407, 'B', 'queued', 5, { scope: 2, position: 1 }),
      row(22, 1403, 'A', 'queued', 5, { scope: 1, position: 2 }),
      row(23, 1408, 'C', 'queued', 5, { scope: 1, position: 1 }),
      row(24, 1409, 'D', 'queued', 5, { scope: 2, position: 2 }),
      held(26, 1410), // after the items with a position, although the server lists it first here
      row(25, 1999, 'Not mine', 'queued', 6, { position: 1 }),
      held(27, 1411, 6),
      // Only held items, in two repositories: they keep the order in which they arrive.
      held(28, 1412, 7, 2),
      held(29, 1413, 7, 1),
      held(30, 1414, 7), held(31, 1415, 7),
    ]))
    show([5, 6, 7])
    await waitFor(() => expect(card().getByText('and 2 more ›')).toBeVisible())
    expect(card().getByText('Show the plan-size limit in Work')).toBeVisible()
    expect(card().getByText('(verifying)')).toBeVisible()
    expect(card().queryByText('Someone else')).not.toBeInTheDocument()
    expect(card().getAllByRole('link').map((link) => link.textContent).slice(1, 4)).toEqual(['#1408', '#1403', '#1407'])
    expect(card().getByRole('link', { name: 'and 2 more ›' }))
      .toHaveAttribute('href', '/work?team_id=3&owner_slot_id=5&category=queued&campaign_id=all')
    expect(card().queryByText('Held:')).not.toBeInTheDocument()
    expect(card(6).getByText('Someone else')).toBeVisible()
    // A held item is never "Next": it stands in its own group.
    expect(group(6, 'Next:')).toEqual(['#1999'])
    expect(group(6, 'Held:')).toEqual(['#1411'])
    expect(group(7, 'Next:')).toEqual([])
    expect(card(7).getByText('Nothing ready')).toBeVisible()
    expect(group(7, 'Held:')).toEqual(['#1412', '#1413', '#1414', 'and 1 more ›'])
  })

  it('says a member is idle, or says nothing running or nothing queued, only for an answer that holds the whole list', async () => {
    serve(() => answer([
      row(11, 1, 'busy', 'active', 6),
      row(12, 2, 'queued only', 'queued', 7, { position: 1 }),
      row(30, 3, 'other team member', 'queued', 9),
    ]))
    show([5, 6, 7])
    await waitFor(() => expect(card(5).getByText('Idle · Nothing queued')).toBeVisible())
    expect(card(5).queryByText(/more/)).not.toBeInTheDocument()
    // A member that runs something and has no queue still says so; a member with a queue and nothing running too.
    expect(card(6).getByText('busy')).toBeVisible()
    expect(card(6).getByText('Nothing queued')).toBeVisible()
    expect(card(6).queryByText(/Idle/)).not.toBeInTheDocument()
    expect(card(7).getByText('Nothing running')).toBeVisible()
    expect(card(7).getByRole('link', { name: '#2' })).toBeVisible()
    expect(card(7).queryByText(/Idle/)).not.toBeInTheDocument()
  })

  it('adds no "more" link for exactly three queued items and counts the rest for more', async () => {
    serve(() => answer(queued(1, 2, 3)))
    show()
    await waitFor(() => expect(card().getByRole('link', { name: '#1403' })).toBeVisible())
    expect(card().queryByText(/more/)).not.toBeInTheDocument()
    cleanup()
    resetFactoryReads()
    serve(() => answer(queued(1, 2, 3, 4, 5, 6, 7, 8, 9, 10)))
    show()
    await waitFor(() => expect(card().getByText('and 7 more ›')).toBeVisible())
  })

  it('names the running items it does not list, with a link to them', async () => {
    serve(() => answer([row(11, 1, 'first', 'active'), row(12, 2, 'second', 'active')]))
    show()
    await waitFor(() => expect(card().getByText('first')).toBeVisible())
    expect(card().queryByText('second')).not.toBeInTheDocument()
    expect(card().getByRole('link', { name: 'and 1 more running ›' }))
      .toHaveAttribute('href', '/work?team_id=3&owner_slot_id=5&category=active&campaign_id=all')
  })

  it('does not call a queue empty when the page ended inside the running items', async () => {
    // has_more with the last row still active: later running items and every queue row may be on the next page.
    serve(() => answer([row(11, 1, 'running', 'active', 6)], true))
    show()
    await waitFor(() => expect(card().getAllByRole('link', { name: 'Queue incomplete: open in Work ›' })).toHaveLength(2))
    expect(card().queryByText('Nothing running')).not.toBeInTheDocument()
    expect(card().queryByText('Nothing queued')).not.toBeInTheDocument()
    expect(card().getAllByRole('link').map((link) => link.getAttribute('href'))).toEqual([
      '/work?team_id=3&owner_slot_id=5&category=active&campaign_id=all',
      '/work?team_id=3&owner_slot_id=5&category=queued&campaign_id=all',
    ])
  })

  it('trusts the running list but not the queue when the page ended inside the queued items', async () => {
    serve(() => answer([row(11, 1363, 'mine', 'active'), ...queued(1, 2)], true))
    show()
    await waitFor(() => expect(card().getByText('mine')).toBeVisible())
    expect(card().getAllByText(/Queue incomplete/)).toHaveLength(1)
    expect(card().queryByText('Nothing queued')).not.toBeInTheDocument()
    expect(card().queryByRole('link', { name: '#1401' })).not.toBeInTheDocument()
  })

  it('shows a failed read as unavailable, never as empty', async () => {
    serve(() => jsonResponse({ detail: 'down' }, 500))
    show()
    await waitFor(() => expect(card().getAllByText('Queue unavailable')).toHaveLength(2))
    expect(card().queryByText('Nothing queued')).not.toBeInTheDocument()
    expect(card().queryByText('Nothing running')).not.toBeInTheDocument()
  })

  it('shows a read that has not answered as reading, not as empty', async () => {
    serve(() => new Promise<Response>(() => undefined))
    show()
    await waitFor(() => expect(card().getAllByText('Reading the queue…')).toHaveLength(2))
    expect(card().queryByText('Nothing queued')).not.toBeInTheDocument()
  })

  it('shows nothing for a disabled member', async () => {
    serve(() => answer([]))
    show([5], { enabled: false })
    await settle()
    expect(screen.queryByRole('group', { name: 'Queue of M5' })).toBeNull()
  })

  it.each([
    ['queued', 'and 7 more ›'],
    ['active', 'and 1 more running ›'],
  ])('opens Work with the card\'s own scope when a live campaign exists (%s)', async (category, name) => {
    // Review 1265: Work adds the team's live campaign unless the link says otherwise, which hid counted items.
    await visibility('visible')
    const rows = repositories.normal.response.repositories.map((entry) => ({ ...entry, team: { id: 3, name: 'Team' } }))
    const { requests } = fixtureFetch((path, query) => {
      if (path === 'factory/repositories') return jsonResponse({ ...repositories.normal.response, repositories: rows, has_more: false })
      if (path === 'agent-teams/presets') {
        return jsonResponse({ presets: [{ id: 3, name: 'Team', autonomy_enabled: false, slots: [{ id: 5, display_name: 'B4', role: 'UI builder' }] }] })
      }
      if (path === 'factory/campaigns') return jsonResponse({ campaigns: [{ id: 51, team: { id: 3 } }], has_more: false })
      if (path !== WORK) throw new Error(`Unexpected request: ${path}`)
      if (query.get('limit') !== '100') return jsonResponse(work.first_page.response)
      return answer([row(11, 1, 'first', 'active'), row(12, 2, 'second', 'active'), ...queued(1, 2, 3, 4, 5, 6, 7, 8, 9, 10)])
    })
    render(
      <MemoryRouter initialEntries={['/teams']}>
        <Routes>
          <Route path="/teams" element={<MemberQueues teamId={3}><MemberQueue teamId={3} slotId={5} name="M5" enabled /></MemberQueues>} />
          <Route path="/work" element={<WorkPage />} />
        </Routes>
      </MemoryRouter>,
    )
    await waitFor(() => expect(card().getByRole('link', { name })).toBeVisible())
    const before = requests.length
    fireEvent.click(card().getByRole('link', { name }))
    const workReads = () => requests.slice(before).filter(({ path, query }) => path === WORK && query.get('limit') !== '100')
    await waitFor(() => expect(workReads().length).toBeGreaterThan(0))
    await new Promise((resolve) => setTimeout(resolve, 30))
    // Work did read the team's live campaign (51), so a link without campaign_id=all would have been scoped to it.
    expect(requests.slice(before).some(({ path, query }) => path === 'factory/campaigns' && query.get('team_id') === '3')).toBe(true)
    for (const { query } of workReads()) {
      expect(query.get('team_id')).toBe('3')
      expect(query.get('owner_slot_id')).toBe('5')
      expect(query.get('category')).toBe(category)
      expect(query.has('campaign_id')).toBe(false)
    }
  })
})
