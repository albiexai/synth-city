import '@testing-library/jest-dom/vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { resetFactoryReads } from '@/features/factory/reads'
import { fixtureFetch, jsonResponse, settle } from '../../../tests/helpers/factory'
import { MemberQueue } from './MemberQueue'

const QUEUED = 'factory/work-items'
const row = (id: number, issue: number, title: string, status = 'pending') => ({
  item: { id, issue_number: issue, issue_title: title, dispatch_status: status },
})
const list = (rows: ReturnType<typeof row>[], total = rows.length) => jsonResponse({ items: rows, total })

type Answers = { active?: () => Response | Promise<Response>; queued?: () => Response | Promise<Response> }
function serve({ active = () => list([]), queued = () => list([]) }: Answers) {
  return fixtureFetch((path, query) => {
    if (path !== QUEUED) throw new Error(`Unexpected request: ${path}`)
    return query.get('category') === 'active' ? active() : queued()
  })
}

async function show(props: Partial<Parameters<typeof MemberQueue>[0]> = {}) {
  render(
    <MemoryRouter>
      <MemberQueue teamId={3} slotId={5} name="B4" enabled {...props} />
    </MemoryRouter>,
  )
  await settle()
  await settle()
  return screen.queryByRole('group', { name: 'Queue of B4' })
}

afterEach(() => {
  cleanup()
  resetFactoryReads()
  vi.unstubAllGlobals()
})

describe('the queue on a member card (#1413)', () => {
  it('reads the member with the same filters as the Work page owner filter', async () => {
    const { requests } = serve({})
    await show()
    expect(requests.map(({ path, query }) => `${path}?${query}`).sort()).toEqual([
      'factory/work-items?team_id=3&owner_slot_id=5&category=active&limit=2',
      'factory/work-items?team_id=3&owner_slot_id=5&category=queued&limit=3',
    ])
  })

  it('shows the current item with its state and the queue in the order the server sent', async () => {
    serve({
      active: () => list([row(11, 1363, 'Show the plan-size limit in Work', 'verifying')]),
      queued: () => list([row(21, 1407, 'B'), row(20, 1403, 'A'), row(22, 1408, 'C')], 10),
    })
    const card = within((await show())!)
    expect(card.getByText('Show the plan-size limit in Work')).toBeVisible()
    expect(card.getByText('(verifying)')).toBeVisible()
    expect(card.getByRole('link', { name: '#1363' })).toHaveAttribute('href', '/work/11')
    // Order is the server's (the owner queue position), not issue number order.
    expect(card.getAllByRole('link').map((link) => link.textContent).slice(1, 4)).toEqual(['#1407', '#1403', '#1408'])
    expect(card.getByRole('link', { name: '#1407' })).toHaveAttribute('href', '/work/21')
    const more = card.getByRole('link', { name: 'and 7 more ›' })
    expect(more).toHaveAttribute('href', '/work?team_id=3&owner_slot_id=5&category=queued')
  })

  it('says nothing is queued only after a read that found nothing', async () => {
    serve({})
    const card = within((await show())!)
    expect(card.getByText('Nothing queued')).toBeVisible()
    expect(card.getByText('Nothing running')).toBeVisible()
    expect(card.queryByText(/more/)).not.toBeInTheDocument()
  })

  it('adds no "more" link when the queue holds exactly three items', async () => {
    serve({ queued: () => list([row(1, 1, 'a'), row(2, 2, 'b'), row(3, 3, 'c')]) })
    const card = within((await show())!)
    expect(card.getAllByRole('link')).toHaveLength(3)
    expect(card.queryByText(/more/)).not.toBeInTheDocument()
  })

  it('shows a failed read as unavailable, never as empty, and keeps the other line', async () => {
    serve({
      active: () => list([row(11, 1363, 'Running thing', 'dispatched')]),
      queued: () => jsonResponse({ detail: 'down' }, 500),
    })
    const card = within((await show())!)
    expect(card.getByText('Queue unavailable')).toBeVisible()
    expect(card.queryByText('Nothing queued')).not.toBeInTheDocument()
    expect(card.getByText('(working)')).toBeVisible()
  })

  it('shows a failed current-item read as unavailable, not as nothing running', async () => {
    serve({ active: () => jsonResponse({ detail: 'down' }, 500), queued: () => list([row(1, 9, 'x')]) })
    const card = within((await show())!)
    expect(card.getByText('Queue unavailable')).toBeVisible()
    expect(card.queryByText('Nothing running')).not.toBeInTheDocument()
    expect(card.getByRole('link', { name: '#9' })).toBeVisible()
  })

  it('shows a read that has not answered as reading, not as empty', async () => {
    serve({ queued: () => new Promise<Response>(() => undefined) })
    const card = within((await show())!)
    expect(card.getByText('Reading the queue…')).toBeVisible()
    expect(card.queryByText('Nothing queued')).not.toBeInTheDocument()
  })

  it('names the running items it does not list, with a link to them', async () => {
    serve({ active: () => list([row(11, 1, 'first', 'verifying'), row(12, 2, 'second', 'dispatched')], 2) })
    const card = within((await show())!)
    expect(card.getByText('first')).toBeVisible()
    expect(card.queryByText('second')).not.toBeInTheDocument()
    expect(card.getByRole('link', { name: 'and 1 more running ›' }))
      .toHaveAttribute('href', '/work?team_id=3&owner_slot_id=5&category=active')
  })

  it('reads nothing and shows nothing for a disabled member', async () => {
    const { requests } = serve({})
    expect(await show({ enabled: false })).toBeNull()
    expect(requests).toHaveLength(0)
  })
})
