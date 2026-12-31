import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CampaignProgress } from '../src/features/factory/components/overview/CampaignProgress'
import { OverviewPage } from '../src/features/factory/pages/OverviewPage'
import { WorkPage } from '../src/features/factory/pages/WorkPage'
import { resetFactoryReads } from '../src/features/factory/reads'
import type { AgentTeamPreset, AgentTeamSummary, TeamCampaignSummary } from '../src/types/agentTeams'
import type { DependencyProblem } from '../src/types/factory'
import overview from './fixtures/factory/v1-p04/overview.json'
import repositories from './fixtures/factory/v1-p04/repositories.json'
import work from './fixtures/factory/v1-p04/work-items.json'
import { fixtureFetch, jsonResponse, renderRoute, settle } from './helpers/factory'

const hostRole = vi.hoisted(() => ({ role: null as 'admin' | 'member' | null, rolePending: false }))
vi.mock('@/features/auth/usePermissions', async (original) => {
  const actual = await original<typeof import('@/features/auth/usePermissions')>()
  return { ...actual, usePermissions: () => ({ ...actual.OUTSIDE_PROVIDER, ...hostRole }) }
})

// #508: the Overview answers "Do I need to act? Is anyone watching? What remains?".
vi.mock('../src/features/agent-teams/WorkPublicationPanel', () => ({ WorkPublicationPanel: () => null }))

beforeEach(() => resetFactoryReads())
afterEach(() => {
  cleanup()
  hostRole.role = null
  hostRole.rolePending = false
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const stamp = '2026-10-12T12:00:00Z'
const preset = (id: number, name: string, on: boolean): AgentTeamPreset => ({
  id, name, created_at: stamp, updated_at: stamp, autonomy_enabled: on, slots: [],
})
const emptyCampaign: TeamCampaignSummary = {
  backlog_state: 'available', done_count: 0, latest_done: [], under_way_count: 0, under_way: [],
  queued_count: 0, queued: [], not_started_count: 0, not_started_groups: [], decisions_ahead: [],
}
function summary(overrides: Partial<AgentTeamSummary> = {}): AgentTeamSummary {
  return {
    preset_id: 1, description: 'Release Deck v3.0.1.', parent_issue_url: 'https://github.com/o/r/issues/490',
    supervisor: 'none', checked_at: stamp, valid_until: '2026-10-12T12:00:15Z', coverage_complete: true,
    hold_code: null, attention: [], human_actions: [],
    remaining_work: { state: 'known', unfinished_items: 0, reported_items: 0, confidence: 'unknown', reason: 'complete' },
    next_actors: [], next_actor_coverage_complete: true, campaign: emptyCampaign, ...overrides,
  }
}

const counts = (over: Record<string, number> = {}) => ({
  active: 0, attention: 0, finished: 0, queued: 0, review: 0, total: 0, unknown: 0, ...over,
})
function overviewWith(automation: Record<string, unknown>, c = counts()) {
  const base = overview.normal.response
  return { ...base, counts: c, automation: { ...base.automation, ...automation } }
}

function serve(options: {
  presets: AgentTeamPreset[]
  summaries: Record<number, AgentTeamSummary>
  overview: unknown
  work?: unknown
}) {
  return fixtureFetch((path) => {
    if (path === 'factory/overview') return jsonResponse(options.overview)
    if (path === 'agent-teams/presets') return jsonResponse({ presets: options.presets })
    const match = /^agent-teams\/presets\/(\d+)\/summary$/.exec(path)
    if (match) return jsonResponse(options.summaries[Number(match[1])])
    if (path === 'factory/work-items') return jsonResponse(options.work ?? { ...work.empty.response })
    return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: stamp })
  })
}

async function open(path = '/') {
  renderRoute(<OverviewPage />, path, '/')
  await settle()
  await settle()
}

describe('Host problem on Overview', () => {
  const now = new Date().toISOString()
  const gib = 1024 ** 3
  const problem = { level: 'critical', holding: true }
  const space = { free_bytes: gib, total_bytes: 10 * gib, free_files: null, total_files: null, read_only: false }
  const report = {
    observed_at: now,
    readings: [{ source_key: '8:1', kind: 'disk', observed_at: now, values: space }],
    current_readings: [{ source_key: '8:1', main: false, folders: [['system', '/private/tmp']], values: space }],
    current_levels: [{ source_key: '8:1', reason: 'free_space', level: 'critical', started_at: now }],
    current_holds: { restoring: false, held: [['8:1', 'free_space']] },
    left_out: {},
  }
  const finding = { id: 1, kind: 'host_critical', subject: 'host:1', detail: 'Existing generic host finding', status: 'open', occurrences: 1, first_seen_at: now, last_seen_at: now }
  function serveHost(health: unknown, detail: unknown = report, status = 200) {
    return fixtureFetch((path) => {
      if (path === 'factory/overview') return jsonResponse(overviewWith({}))
      if (path === 'agent-teams/presets') return jsonResponse({ presets: [] })
      if (path === 'health/host') {
        if (detail instanceof Promise) return detail
        const response = jsonResponse(detail, status)
        response.headers.set('Date', new Date(now).toUTCString())
        return response
      }
      if (path === 'health/findings') return jsonResponse({ ...(health as Record<string, unknown>), findings: [finding, { ...finding, id: 2, kind: 'poll_rolled_back', detail: 'Existing nonhost finding' }] })
      return jsonResponse({ repositories: [], items: [], has_more: false })
    })
  }
  const card = () => screen.getByRole('region', { name: 'Host problem' })

  it('shows no host card or admin request without a confirmed problem', async () => {
    hostRole.role = 'admin'
    const { requests } = serveHost({ health: 'ok', reasons: [] })
    await open()
    expect(screen.queryByRole('region', { name: 'Host problem' })).not.toBeInTheDocument()
    expect(screen.queryByText('Existing generic host finding')).not.toBeInTheDocument()
    expect(requests.some(({ path }) => path === 'health/host')).toBe(false)
    expect(requests.some(({ path }) => path === 'health')).toBe(false)
  })

  it('shows the admin current numbers and Host link using only the compact report, preserving nonhost findings', async () => {
    hostRole.role = 'admin'
    const { requests } = serveHost({ health: 'degraded', host_problem: problem })
    await open()
    expect(within(card()).getByText(/1 GiB free/)).toHaveTextContent('/private/tmp')
    expect(within(card()).getByRole('link', { name: 'Open Host' })).toHaveAttribute('href', '/host')
    expect(screen.getByText('Existing nonhost finding')).toBeInTheDocument()
    expect(screen.queryByText('Existing generic host finding')).not.toBeInTheDocument()
    const adminReads = requests.filter(({ path }) => path === 'health/host')
    expect(adminReads.length).toBeGreaterThan(0)
    expect(adminReads.every(({ query }) => query.get('summary') === 'true')).toBe(true)
    expect(requests.some(({ path }) => path === 'health')).toBe(false)
  })

  it.each(['warning', 'critical'] as const)('shows admin %s without a hold when only raw memory is held', async (level) => {
    hostRole.role = 'admin'
    serveHost({ health: 'degraded', host_problem: { level, holding: false } }, {
      ...report, current_levels: [{ ...report.current_levels[0], level }],
      current_holds: { restoring: false, held: [['memory', 'memory']] },
    })
    await open()
    expect(card()).not.toHaveTextContent(/new work is on hold/i)
    expect(card()).toHaveTextContent(/1 GiB free/)
    expect(card()).toHaveTextContent(/new work continues|does not hold new work/i)
  })

  const memoryException = { id: 'memory-exception', source_key: 'memory', reason: 'memory', expires_at: '2099-01-01T00:00:00' }

  it.each(['warning', 'critical'] as const)('shows admin %s disk problem despite an unconfirmed memory exception', async (level) => {
    hostRole.role = 'admin'
    serveHost({ health: 'degraded', host_problem: { level, holding: false } }, {
      ...report, current_levels: [{ ...report.current_levels[0], level }],
      current_holds: { restoring: false, held: [], excepted: [memoryException] },
    })
    await open()
    expect(card()).not.toHaveTextContent(/new work is on hold|memory is low|an admin lets new work start anyway/i)
    expect(card()).toHaveTextContent(/1 GiB free/)
    expect(card()).toHaveTextContent(/new work continues|does not hold new work/i)
  })

  it('shows a memory exception when its critical level is confirmed', async () => {
    hostRole.role = 'admin'
    serveHost({ health: 'degraded', host_problem: { level: 'critical', holding: false } }, {
      ...report, current_levels: [{ source_key: 'memory', reason: 'memory', level: 'critical', started_at: now }],
      current_holds: { restoring: false, held: [], excepted: [memoryException] },
    })
    await open()
    expect(card()).toHaveTextContent(/memory is low/i)
    expect(card()).toHaveTextContent(/an admin lets new work start anyway/i)
    expect(card()).not.toHaveTextContent(/new work is on hold/i)
  })

  it('uses the server clock even when the browser clock is far ahead', async () => {
    hostRole.role = 'admin'
    vi.setSystemTime(new Date(Date.parse(now) + 10 * 3600_000))
    serveHost({ health: 'degraded', host_problem: problem })
    await open()
    expect(card()).toHaveTextContent(/1 GiB free/)
    expect(card()).not.toHaveTextContent(/out of date|details are unavailable/i)
  })

  it.each([{ reason: 'memory', free: 2 * gib, total: 16 * gib, text: /2048 MiB available|2,048 MiB available/ },
    { reason: 'swap', free: gib, total: 10 * gib, text: /90% used/ }])('shows known admin $reason numbers', async ({ reason, free, total, text }) => {
    hostRole.role = 'admin'
    const level = reason === 'memory' ? 'critical' : 'warning'
    const held = reason === 'memory' ? [[reason, reason]] : []
    serveHost({ health: 'degraded', host_problem: { level, holding: held.length > 0 } }, {
      ...report, readings: [...report.readings, { source_key: reason, kind: reason, observed_at: now,
        values: { free_bytes: free, total_bytes: total } }],
      current_levels: [{ source_key: reason, reason, level, started_at: now }], current_holds: { restoring: false, held },
    })
    await open()
    expect(card()).toHaveTextContent(text)
  })

  it.each(['member', null] as const)('shows a neutral hold for %s without fetching admin detail', async (role) => {
    hostRole.role = role
    hostRole.rolePending = role === null
    const { requests } = serveHost({ health: 'degraded', host_problem: problem })
    await open()
    expect(card()).toHaveTextContent(/new work is on hold/i)
    expect(card()).not.toHaveTextContent(/GiB|private|8:1/i)
    expect(within(card()).queryByRole('link')).not.toBeInTheDocument()
    expect(requests.some(({ path }) => path === 'health/host')).toBe(false)
  })

  it.each(['warning', 'critical'] as const)('does not claim work waits for a member %s without an effective hold', async (level) => {
    hostRole.role = 'member'
    const { requests } = serveHost({ health: 'degraded', host_problem: { level, holding: false } })
    await open()
    expect(card()).toHaveTextContent(/computer.*problem/i)
    expect(card()).not.toHaveTextContent(/new work is on hold|work waits/i)
    expect(requests.some(({ path }) => path === 'health/host')).toBe(false)
  })

  it('counts time waiting for a compact response before presenting its numbers', async () => {
    hostRole.role = 'admin'
    vi.setSystemTime(new Date(now))
    let answer!: (response: Response) => void
    const pending = new Promise<Response>(resolve => { answer = resolve })
    serveHost({ health: 'degraded', host_problem: problem }, pending)
    await open()
    expect(card()).toHaveTextContent(/reading current host details/i)
    vi.setSystemTime(new Date(Date.parse(now) + 180_000))
    const response = jsonResponse(report)
    response.headers.set('Date', new Date(now).toUTCString())
    await act(async () => { answer(response); await Promise.resolve() })
    await settle()
    expect(card()).toHaveTextContent(/details are unavailable/i)
    expect(card()).not.toHaveTextContent(/GiB|private/i)
  })

  it('labels an old compact report without treating its numbers as current', async () => {
    hostRole.role = 'admin'
    serveHost({ health: 'degraded', host_problem: problem }, { ...report,
      observed_at: new Date(Date.now() - 300_000).toISOString() })
    await open()
    expect(card()).toHaveTextContent(/out of date|details.*unavailable|cannot be read/i)
    expect(card()).not.toHaveTextContent(/healthy|GiB|private/i)
  })

  it('keeps the problem neutral and labels unavailable admin details without inventing numbers', async () => {
    hostRole.role = 'admin'
    serveHost({ health: 'degraded', host_problem: problem }, { detail: 'unavailable' }, 503)
    await open()
    expect(card()).toHaveTextContent(/details.*unavailable|cannot be read/i)
    expect(card()).not.toHaveTextContent(/healthy|GiB|private/i)
    expect(within(card()).getByRole('link', { name: 'Open Host' })).toHaveAttribute('href', '/host')
  })
})

describe('Needs you', () => { // invariant
  it('shows one Director row for each maintainer message alert', async () => {
    serve({
      presets: [preset(1, 'Team A', true)],
      summaries: { 1: summary({ maintainer_attention: [
        { kind: 'urgent', key: '17' }, { kind: 'rate_limit', key: 'to_maintainer' },
      ] }) },
      overview: overviewWith({}),
    })
    await open()
    expect(screen.getAllByText('Urgent maintainer message unread')).toHaveLength(1)
    expect(screen.getAllByText('Maintainer message rate limit reached')).toHaveLength(1)
  })

  it('lets Directors reach the next overdue page and return to the first', async () => {
    const first = summary({
      maintainer_attention: [{ kind: 'urgent', key: '50' }], maintainer_attention_next: '50',
    })
    const next = summary({ maintainer_attention: [{ kind: 'urgent', key: '51' }] })
    const { requests } = fixtureFetch((path, query) => {
      if (path === 'agent-teams/presets') return jsonResponse({ presets: [preset(1, 'Team A', true)] })
      if (path === 'agent-teams/presets/1/summary') return jsonResponse(query.has('maintainer_after') ? next : first)
      return jsonResponse({ ...overviewWith({}), campaigns: [], repositories: [], has_more: false })
    })
    await open()
    fireEvent.click(await screen.findByRole('link', { name: /Next urgent page/ }))
    await waitFor(() => {
      expect(requests.some(({ path, query }) =>
        path === 'agent-teams/presets/1/summary' && query.get('maintainer_after') === '50')).toBe(true)
      expect(screen.queryByRole('link', { name: /Next urgent page/ })).not.toBeInTheDocument()
    })
    fireEvent.click(await screen.findByRole('link', { name: /First urgent page/ }))
    expect(await screen.findByRole('link', { name: /Next urgent page/ })).toBeInTheDocument()
  })

  it('lists each Director action that a summary reports, with a link to its item', async () => {
    serve({
      presets: [preset(1, 'Release crew', true)],
      summaries: {
        1: summary({
          human_actions: [
            { scope_id: 1, issue_number: 47, work_item_id: 9, kind: 'review_pr', state: 'requested', source: 'leader', assessment_current: true, pull_request_number: 50 },
            { scope_id: 1, issue_number: 48, work_item_id: 10, kind: 'merge_pr', state: 'resolved', source: 'leader', assessment_current: true },
          ],
        }),
      },
      overview: overviewWith({}, counts({ review: 1 })),
    })
    await open()
    const heading = screen.getByRole('heading', { name: /Needs you/ })
    const list = heading.closest('section')!
    expect(within(list).getAllByRole('listitem')).toHaveLength(1)
    expect(within(list).getByText('Review the PR #50')).toBeInTheDocument()
    expect(within(list).getByRole('link', { name: /Open #47/ })).toHaveAttribute('href', '/work/9')
    // The first heading after the title is the action list.
    const headings = screen.getAllByRole('heading').map((item) => item.textContent)
    expect(headings[0]).toBe('Overview')
    expect(headings[1]).toMatch(/^Needs you/)
  })

  it('shows one row for one issue even when the summary reports an action and an attention code', async () => {
    serve({
      presets: [preset(1, 'Release crew', true)],
      summaries: {
        1: summary({
          attention: [{ code: 'human_review', work_item_id: 9, issue_number: 47 }],
          human_actions: [
            { scope_id: 1, issue_number: 47, work_item_id: 9, kind: 'review_pr', state: 'requested', source: 'leader', assessment_current: true },
          ],
        }),
      },
      overview: overviewWith({}, counts({ review: 1 })),
    })
    await open()
    expect(within(screen.getByRole('heading', { name: /Needs you/ }).closest('section')!).getAllByRole('listitem')).toHaveLength(1)
  })

  it('shows the attempt escalation reason even when action details are pending', async () => {
    const inspection = {
      scope_id: 1, issue_number: 47, work_item_id: 9, kind: 'inspect_attempt',
      state: 'context_pending', source: 'dispatch', assessment_current: true,
    } as const
    const withReason = { ...inspection, escalation_reason: 'leader_ack_timeout' }
    serve({
      presets: [preset(1, 'Release crew', true)],
      summaries: {
        1: summary({
          human_actions: [withReason, { ...inspection, issue_number: 48, work_item_id: 10 }],
          attention: [{ code: 'attempt_stopped', issue_number: 47, work_item_id: 9 }],
        }),
      },
      overview: overviewWith({}),
    })
    await open()
    const list = screen.getByRole('heading', { name: /Needs you/ }).closest('section')!
    const affectedLink = within(list).getByRole('link', { name: /Open #47/ })
    expect(affectedLink).toHaveAttribute('href', '/work/9')
    const affected = within(affectedLink.closest('li')!)
    expect(affected.getByText(/^on #47 · Leader acknowledgement timed out/)).toBeInTheDocument()
    expect(affected.queryByText(/details pending/)).not.toBeInTheDocument()
    expect(within(list).getByText(/^on #48 · details pending/)).toBeInTheDocument()
    expect(within(list).getAllByRole('listitem')).toHaveLength(2)
  })

  it('never shows an action that no summary reports', async () => {
    serve({
      presets: [preset(1, 'Release crew', true)],
      summaries: { 1: summary({ attention: [{ code: 'owner_stalled', work_item_id: 9, issue_number: 47 }] }) },
      // The work counts say 5 items need attention; the Needs you list still follows the summaries.
      overview: overviewWith({}, counts({ attention: 5 })),
    })
    await open()
    expect(screen.queryByRole('heading', { name: /Needs you/ })).not.toBeInTheDocument()
    expect(screen.getByText('Nothing needs you right now.')).toBeInTheDocument()
  })

  it('shows required CI that cannot be read as a row', async () => {
    serve({
      presets: [preset(1, 'Release crew', true)],
      summaries: {
        1: summary({
          required_ci_unreadable: [{
            code: 'required_ci_unreadable', label: 'Required CI cannot be read', since: stamp, reason: 'api_error',
            next_steps: ['Check GitHub access.'], work_item_id: 9, scope_id: 1, issue_number: 52,
          }],
        }),
      },
      overview: overviewWith({}),
    })
    await open()
    const list = screen.getByRole('heading', { name: /Needs you/ }).closest('section')!
    expect(within(list).getByText('Required CI cannot be read')).toBeInTheDocument()
    expect(within(list).getByRole('link', { name: /Open #52/ })).toHaveAttribute('href', '/work/9')
  })
})

// #2710: what someone must do about a dependency.
describe('dependency problems in Needs you', () => { // invariant
  const problem = (over: Partial<DependencyProblem> = {}): DependencyProblem => ({
    scope_id: 2, repository: 'o/r', reason: 'dependency_done', issue_numbers: [5], work_item_id: 9,
    text: '#4 is done. This item can be retried', ...over,
  })
  const rows = () => within(screen.getByRole('heading', { name: /Needs you/ }).closest('section')!).getAllByRole('listitem')
  const link = (row: HTMLElement) => within(row).getByRole('link')

  it('shows a cycle as one row, and leads to the item or to the issue on GitHub', async () => {
    serve({
      presets: [preset(1, 'Release crew', true)], overview: overviewWith({}),
      summaries: { 1: summary({ dependency_problem_count: 3, dependency_problems: [
        problem(),
        problem({ reason: 'cycle', issue_numbers: [5, 6], work_item_id: undefined, text: '#5 and #6 wait for each other' }),
        problem({ reason: 'label_missing', issue_numbers: [7], work_item_id: undefined, text: '#7 has no ready label and #5 waits for it' }),
      ] }) },
    })
    await open()
    expect(rows().map((row) => row.querySelector('p')!.textContent)).toEqual([
      '#4 is done. This item can be retried', '#5 and #6 wait for each other', '#7 has no ready label and #5 waits for it',
    ])
    expect(rows().map((row) => link(row).getAttribute('href'))).toEqual([
      '/work/9', 'https://github.com/o/r/issues/5', 'https://github.com/o/r/issues/7',
    ])
    expect(rows()[1]).toHaveTextContent('on #5, #6')
  })

  it('keeps apart two teams with the same issue, and two hidden blockers of one issue', async () => {
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    const hidden = problem({ reason: 'blocker_cancelled', text: 'Waiting for an issue in another repository',
      blocker: { reason: 'blocker_cancelled', text: 'Waiting for an issue in another repository', hidden: true } })
    const both = summary({ dependency_problem_count: 2, dependency_problems: [hidden, hidden] })
    serve({ presets: [preset(1, 'Release crew', true), preset(2, 'Docs crew', true)], overview: overviewWith({}),
      summaries: { 1: both, 2: both } })
    await open()
    expect(rows()).toHaveLength(4)
    expect(error.mock.calls.flat().join(' ')).not.toMatch(/same key/)
    error.mockRestore()
  })

  // The API has no issues without a work item for a harness, so its count has none either.
  it.each([
    ['without a harness', {}, 3],
    ['with a harness', { provider: 'codex-cli' }, 0],
  ])('leads from "And N more" to every counted entry %s', async (_case, harness, issues) => {
    const listed = Array.from({ length: 2 }, (_, index) => problem({ issue_numbers: [index + 1] }))
    const team = repositories.normal.response.repositories.find((row) => row.scope_id === 2)!.team
    const { requests } = fixtureFetch((path, query) => {
      if (path === 'factory/overview') return jsonResponse(overviewWith({}))
      if (path === 'agent-teams/presets') return jsonResponse({ presets: [{ ...preset(team.id, team.name, true),
        slots: [{ id: 3, display_name: 'B1', provider: 'codex-cli' }] }] })
      if (path === `agent-teams/presets/${team.id}/summary`)
        return jsonResponse(summary({ preset_id: team.id, dependency_problems: listed, dependency_problem_count: 11 + issues }))
      if (path === 'factory/repositories') return jsonResponse(repositories.normal.response)
      if (path === 'factory/campaigns') return jsonResponse({ campaigns: [{ id: 51, team, selector: 'milestone:v4.7' }], has_more: false })
      if (path === 'factory/work-items' && query.get('dependency') === 'true') return jsonResponse(query.has('campaign_id')
        ? { ...work.empty.response, campaign: { id: 51, selector: 'milestone:v4.7', in_scope: 40, done: 0,
          not_started: Array.from({ length: issues }, (_, index) => ({ issue_number: 70 + index, title: 'No item yet', labels: [],
            lanes: [], reason: 'dispatch_label_missing', repository: { owner: 'o', name: 'r' } })) } }
        : { ...work.first_page.response, total: 11 })
      return jsonResponse({ ...work.empty.response, rows: [], repositories: [] })
    })
    await open(`/?${new URLSearchParams({ team_id: String(team.id), scope_id: '2', ...harness })}`)
    expect(screen.getByRole('heading', { name: new RegExp(`^Needs you ?${11 + issues}$`) })).toBeInTheDocument()
    expect(rows().at(-1)).toHaveTextContent(`And ${9 + issues} more`)
    const target = link(rows().at(-1)!).getAttribute('href')!
    cleanup()
    resetFactoryReads()
    requests.length = 0

    renderRoute(<WorkPage />, target)
    await settle()
    await settle()
    const filters = { team_id: String(team.id), scope_id: '2', ...harness, category: 'all', dependency: 'true' }
    const reads = requests.filter((read) => read.path === 'factory/work-items').map((read) => Object.fromEntries(read.query))
    expect(reads).toEqual([filters, ...(issues ? [{ ...filters, campaign_id: '51', limit: '1' }] : [])])
    expect(screen.getByText(issues ? /^11 items, all time · 3 not started/ : /^11 items, all time(?! · not)/)).toBeInTheDocument()
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(within(document.querySelector('main') ?? document.body).queryAllByText('No item yet', { exact: false })).toHaveLength(issues)
    fireEvent.click(screen.getByRole('button', { name: 'Remove filter Dependency problems' }))
    await settle()
    expect(requests.at(-1)!.query.has('dependency')).toBe(false)
  })
})

describe('status sentence', () => { // invariant
  it('says idle and paused once when every repository is off and nothing is open', async () => {
    serve({
      presets: [preset(2, 'Quiet team', false)],
      summaries: { 2: summary({ preset_id: 2, description: null, parent_issue_url: null }) },
      overview: overviewWith({ configured_scopes: 3, enabled_scopes: 0, paused_scopes: 3 }),
    })
    await open('/?team_id=2')
    expect(screen.getAllByText(/idle and paused/i)).toHaveLength(1)
    expect(screen.getByText(/All 3 repositories are off\. Nothing is queued\./)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open Teams' })).toHaveAttribute('href', '/teams')
    expect(screen.getByText('Nothing needs you right now.')).toBeInTheDocument()
  })

  it('says paused, not idle, while items are still open', async () => {
    serve({
      presets: [preset(1, 'Release crew', false)],
      summaries: { 1: summary() },
      overview: overviewWith({ configured_scopes: 2, enabled_scopes: 0 }, counts({ review: 2 })),
    })
    await open()
    expect(screen.queryByText(/idle and paused/i)).not.toBeInTheDocument()
    expect(screen.getByText(/Factory paused\./)).toBeInTheDocument()
    expect(screen.getByText(/2 items are still open/)).toBeInTheDocument()
  })

  it('says running with the team and repository counts, and keeps the automation detail behind a closed disclosure', async () => {
    serve({
      presets: [preset(1, 'A', true), preset(2, 'B', true)],
      summaries: { 1: summary(), 2: summary({ preset_id: 2 }) },
      overview: overviewWith({ configured_scopes: 3, enabled_scopes: 2 }, counts({ active: 1 })),
    })
    await open()
    expect(screen.getByText('Factory running.').closest('p')).toHaveTextContent('Factory running. 2 teams · 2 of 3 repositories on.')
    cleanup()
    resetFactoryReads()

    // The automation detail stays behind a closed disclosure.
    serve({
      presets: [preset(1, 'A', true)],
      summaries: { 1: summary() },
      overview: overviewWith({}),
    })
    await open()
    const details = screen.getByText('Automation details').closest('details')!
    expect(details).not.toHaveAttribute('open')
    expect(within(details).getByText(/Intake: /)).toBeInTheDocument()
  })
})

describe('the status line warnings (#1795)', () => { // invariant
  const runtime = overview.normal.response.automation.runtime
  const one = { presets: [preset(1, 'A', true)], summaries: { 1: summary() } }

  it('counts only the blocked repositories that are on, so the count is never above those that are on', async () => {
    const cases: [Record<string, unknown>, RegExp | null, RegExp][] = [
      [{ configured_scopes: 4, enabled_scopes: 2, paused_scopes: 2, intake_blocked_scopes: 3 }, /Intake is blocked for 1 of 2 enabled repository scopes\./, /Factory running/],
      [{ configured_scopes: 1, enabled_scopes: 1, paused_scopes: 0, intake_blocked_scopes: 1 }, /Intake is blocked for 1 of 1 enabled repository scope\./, /Factory running/],
      [{ configured_scopes: 3, enabled_scopes: 0, paused_scopes: 3, intake_blocked_scopes: 3 }, null, /Factory (idle and )?paused/],
      [{ configured_scopes: 3, enabled_scopes: 2, paused_scopes: 1, intake_blocked_scopes: 1 }, null, /Factory running/],
    ]
    for (const [automation, warning, other] of cases) {
      cleanup()
      resetFactoryReads()
      serve({ ...one, overview: overviewWith(automation) })
      await open()
      if (warning) {
        const line = screen.getByText(warning).closest('div')!
        expect(line).toHaveClass('border-amber-500/60')
        expect(screen.queryByText(other)).not.toBeInTheDocument()
      } else {
        expect(screen.queryByText(/Intake is blocked for/)).not.toBeInTheDocument()
        expect(screen.getByText(other)).toBeInTheDocument()
      }
    }
  })

  it('opens the Automation details from the amber line and moves focus to their summary', async () => {
    serve({ ...one, overview: overviewWith({ configured_scopes: 2, enabled_scopes: 2, runtime: { ...runtime, scheduler_state: 'stopped' } }) })
    await open()
    const line = screen.getByText('The scheduler is stopped.').closest('div')!
    expect(line).toHaveClass('border-amber-500/60')
    const button = within(line).getByRole('button', { name: 'Automation details' })
    const details = screen.getByText('Automation details', { selector: 'summary' }).closest('details')!
    expect(button).toHaveAttribute('aria-controls', 'automation-details')
    expect(button).toHaveAttribute('aria-expanded', 'false')
    expect(details).not.toHaveAttribute('open')
    // The content above the summary changes size after the press (the team sections load): the summary is kept in view,
    // until the person scrolls.
    const resized: (() => void)[] = []
    class Observer {
      constructor(private callback: () => void) { resized.push(this.callback) }
      observe() {}
      disconnect() { resized.splice(resized.indexOf(this.callback), 1) }
    }
    const scrolled = vi.fn()
    vi.stubGlobal('ResizeObserver', Observer)
    Element.prototype.scrollIntoView = scrolled
    try {
      fireEvent.click(button)
      await waitFor(() => expect(details).toHaveAttribute('open'))
      expect(button).toHaveAttribute('aria-expanded', 'true')
      expect(screen.getByText('Automation details', { selector: 'summary' })).toHaveFocus()
      const first = scrolled.mock.calls.length
      resized.forEach((callback) => callback())
      expect(scrolled.mock.calls.length).toBeGreaterThan(first)
      fireEvent.wheel(window)
      const kept = scrolled.mock.calls.length
      resized.forEach((callback) => callback())
      expect(scrolled.mock.calls.length).toBe(kept)
    } finally {
      vi.unstubAllGlobals()
      delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView
    }
  })

  // A ResizeObserver stand-in: `resized` holds the callbacks of the observers that are still connected.
  const keepInViewHarness = () => {
    const resized: (() => void)[] = []
    class Observer {
      constructor(private callback: () => void) { resized.push(this.callback) }
      observe() {}
      disconnect() { const at = resized.indexOf(this.callback); if (at >= 0) resized.splice(at, 1) }
    }
    const scrolled = vi.fn()
    vi.stubGlobal('ResizeObserver', Observer)
    Element.prototype.scrollIntoView = scrolled
    return {
      resized, scrolled,
      resize: () => [...resized].forEach((callback) => callback()),
      restore: () => { vi.unstubAllGlobals(); vi.useRealTimers(); delete (Element.prototype as { scrollIntoView?: unknown }).scrollIntoView },
    }
  }
  const stoppedOverview = () => overviewWith({ configured_scopes: 2, enabled_scopes: 2, runtime: { ...runtime, scheduler_state: 'stopped' } })

  it('keeps the summary in view for a team response that arrives after five seconds, and stops a moment after the last read', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    let release!: () => void
    const held = new Promise<Response>((resolve) => { release = () => resolve(jsonResponse(summary())) })
    fixtureFetch((path) => {
      if (path === 'factory/overview') return jsonResponse(stoppedOverview())
      if (path === 'agent-teams/presets') return jsonResponse({ presets: one.presets })
      if (/^agent-teams\/presets\/\d+\/summary$/.test(path)) return held
      return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: stamp })
    })
    await open()
    const harness = keepInViewHarness()
    try {
      fireEvent.click(screen.getByRole('button', { name: 'Automation details' }))
      expect(screen.getByText('Automation details', { selector: 'summary' })).toHaveFocus()
      await vi.advanceTimersByTimeAsync(6000) // longer than the old five second window, and the team summary is still pending
      const before = harness.scrolled.mock.calls.length
      harness.resize()
      expect(harness.scrolled.mock.calls.length, 'a size change after six seconds still keeps the summary in view').toBeGreaterThan(before)
      release()
      await act(async () => { await vi.advanceTimersByTimeAsync(100) })
      harness.resize() // the reads have answered, the settle moment has not passed yet
      await vi.advanceTimersByTimeAsync(2000)
      expect(harness.resized, 'the observer stops a moment after the last read').toHaveLength(0)
    } finally {
      harness.restore()
    }
  })

  it('stops keeping the summary in view when the person scrolls, moves focus away, or closes the details', async () => {
    for (const action of ['wheel', 'focus', 'close'] as const) {
      cleanup()
      resetFactoryReads()
      serve({ ...one, overview: stoppedOverview() })
      await open()
      const harness = keepInViewHarness()
      try {
        const button = screen.getByRole('button', { name: 'Automation details' })
        const details = screen.getByText('Automation details', { selector: 'summary' }).closest('details')!
        fireEvent.click(button)
        expect(harness.resized, `${action}: it keeps the summary in view after the press`).toHaveLength(1)
        if (action === 'wheel') fireEvent.wheel(window)
        if (action === 'focus') act(() => button.focus())
        if (action === 'close') { details.removeAttribute('open'); fireEvent(details, new Event('toggle')) }
        const kept = harness.scrolled.mock.calls.length
        harness.resize()
        expect(harness.resized, `${action}: the observer is disconnected`).toHaveLength(0)
        expect(harness.scrolled.mock.calls.length, `${action}: a later size change does not scroll`).toBe(kept)
      } finally {
        harness.restore()
      }
    }
  })

  it('keeps recovery-only and stopped before blocked intake, and offers no button when nothing is wrong', async () => {
    serve({ ...one, overview: overviewWith({ configured_scopes: 3, enabled_scopes: 2, paused_scopes: 0, intake_blocked_scopes: 2,
      runtime: { ...runtime, mode: 'recovery_only' } }) })
    await open()
    expect(screen.getByText('Recovery-only mode.').closest('p')).toHaveTextContent('Recovery-only mode. Synth City blocks normal intake.')
    expect(screen.queryByText(/Intake is blocked for/)).not.toBeInTheDocument()
    cleanup()
    resetFactoryReads()
    serve({ ...one, overview: overviewWith({}) })
    await open()
    expect(screen.queryByRole('button', { name: 'Automation details' })).not.toBeInTheDocument()
    expect(screen.getByText('Automation details').closest('details')).not.toHaveAttribute('open')
  })
})

describe('status tiles', () => { // invariant
  it('mutes zero values and hides Unknown at zero', async () => {
    serve({
      presets: [], summaries: {},
      overview: overviewWith({}, counts({ finished: 13 })),
    })
    await open()
    expect(screen.queryByRole('link', { name: /^Unknown/ })).not.toBeInTheDocument()
    const attention = screen.getByRole('link', { name: /^Needs attention/ })
    expect(within(attention).getByText('0')).toHaveClass('text-muted-foreground')
    const finished = screen.getByRole('link', { name: /^Finished/ })
    expect(within(finished).getByText('13')).not.toHaveClass('text-muted-foreground')
  })

  // #1799: the grid follows the tile count, so no tile is alone in a row. Below md an odd last tile spans both columns.
  it.each([
    ['five tiles', 0, 'xl:grid-cols-5', true],
    ['six tiles, with Unknown', 2, 'xl:grid-cols-6', false],
  ])('leaves no single tile in a row with %s', async (_name, unknown, xl, spans) => {
    serve({ presets: [], summaries: {}, overview: overviewWith({}, counts({ unknown })) })
    await open()
    const tiles = screen.getAllByRole('link', { name: /^(Needs attention|In progress|Needs review|Queued|Finished|Unknown)/ })
    expect(tiles).toHaveLength(unknown ? 6 : 5)
    expect(tiles[0].parentElement).toHaveClass('grid-cols-2', 'md:grid-cols-3', xl)
    const last = tiles[tiles.length - 1]
    if (spans) expect(last).toHaveClass('col-span-2', 'md:col-span-1')
    else expect(last).not.toHaveClass('col-span-2')
    for (const tile of tiles.slice(0, -1)) expect(tile).not.toHaveClass('col-span-2')
  })

  it('shows Unknown when it is above zero', async () => {
    serve({ presets: [], summaries: {}, overview: overviewWith({}, counts({ unknown: 2 })) })
    await open()
    expect(screen.getByRole('link', { name: /^Unknown/ })).toHaveAttribute('href', '/work?category=unknown')
  })
})

describe('empty sections', () => { // invariant
  it('shows no filter message and no pagination text when no filter is set, and states the last update time once', async () => {
    serve({ presets: [preset(1, 'A', true)], summaries: { 1: summary() }, overview: overviewWith({}) })
    await open()
    expect(screen.queryByText(/No work matches these filters/)).not.toBeInTheDocument()
    expect(screen.queryByText(/Clear filters to inspect/)).not.toBeInTheDocument()
    expect(screen.queryByText(/0 loaded \/ 0 matching/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Refresh from start' })).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: /Active work/ })).not.toBeInTheDocument()
    // The last update time is stated once.
    expect(screen.getAllByText(/^Updated/)).toHaveLength(1)
    expect(screen.queryByText(/^Observed:/)).not.toBeInTheDocument()
  })
})

// #1141, #1142: the Repository (scope_id) and Assigned-harness (provider) filters narrow Needs you and the
// Teams cards. With a filter they all read the same separately keyed summary of each MATCHING team (one request for
// each team); without one the page makes the unfiltered reads it always made.
describe('Overview filters', () => { // invariant
  const action = (scope: number, issue: number, work: number) => ({
    scope_id: scope, issue_number: issue, work_item_id: work, kind: 'review_pr' as const, state: 'requested' as const,
    source: 'leader' as const, assessment_current: true,
  })
  const repository = (scope: number, team: number, name: string) => ({
    scope_id: scope, team: { id: team, name: `Team ${team}` }, github: { owner: 'o', name },
  })
  const crew = (id: number, name: string, providers: string[]): AgentTeamPreset => ({
    ...preset(id, name, true),
    slots: providers.map((provider, index) => ({ id: id * 10 + index, display_name: `${name} ${index}`, provider }) as unknown as AgentTeamPreset['slots'][number]),
  })
  // An active campaign, so a team shows by its recorded status, not by done work alone (#1415).
  const campaign = (done: number): TeamCampaignSummary => ({ ...emptyCampaign, done_count: done, campaign_status: 'active' })
  const everything = summary({ human_actions: [action(8, 47, 9), action(9, 937, 11)], campaign: campaign(3) })

  function serveFilters(
    filtered: (preset: number, query: URLSearchParams) => Response | Promise<Response>,
    options: { hasMore?: boolean } = {},
  ) {
    return fixtureFetch((path, query) => {
      if (path === 'factory/overview') return jsonResponse(overviewWith({}, counts({ review: 2 })))
      if (path === 'factory/repositories') {
        return jsonResponse({
          repositories: [repository(8, 1, 'one'), repository(9, 1, 'two'), repository(10, 2, 'three')],
          has_more: options.hasMore ?? false, total: 3, generated_at: stamp,
        })
      }
      if (path === 'agent-teams/presets') {
        return jsonResponse({ presets: [crew(1, 'Release crew', ['codex-cli', 'claude-code']), crew(2, 'Second crew', ['codex-cli'])] })
      }
      const match = /^agent-teams\/presets\/(\d+)\/summary$/.exec(path)
      if (match) {
        const id = Number(match[1])
        if (query.has('scope_id') || query.has('provider')) return filtered(id, query)
        return jsonResponse(id === 1 ? everything : summary({ preset_id: 2, campaign: campaign(5) }))
      }
      return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: stamp })
    })
  }
  const summaryReads = (requests: { path: string; query: URLSearchParams }[]) =>
    requests.filter((request) => /^agent-teams\/presets\/\d+\/summary$/.test(request.path))
  const needsYouList = () => screen.getByRole('heading', { name: /Needs you/ }).closest('section')!
  // The team rows (#1647 part 2) are the Overview's teams: one list item for each team that the filters keep.
  const teamCards = () => {
    const heading = screen.queryByRole('heading', { name: 'Teams at a glance' })
    return heading ? within(heading.closest('section')!).queryAllByRole('listitem') : []
  }
  const mine = (id: number, rows = [action(8, 47, 9)], done = 1) =>
    summary({ preset_id: id, human_actions: rows, campaign: campaign(done) })

  it('makes the same reads as before when no repository or harness filter is set', async () => {
    const { requests } = serveFilters(() => jsonResponse(summary()))
    await open()
    const reads = summaryReads(requests)
    expect(reads.every((request) => request.query.toString() === '')).toBe(true)
    expect([...new Set(reads.map((request) => request.path))].sort()).toEqual([
      'agent-teams/presets/1/summary', 'agent-teams/presets/2/summary'])
    expect(within(needsYouList()).getAllByRole('listitem')).toHaveLength(2)
    expect(teamCards()).toHaveLength(2)
  })

  it('a Repository filter reads only the owning team, with one filtered request, and narrows Needs you and the team rows', async () => {
    const { requests } = serveFilters((id, query) => {
      expect(query.toString()).toBe('scope_id=8')
      return jsonResponse(mine(id))
    })
    await open('/?scope_id=8')
    const reads = summaryReads(requests)
    // Only the team that owns the repository, once, and no unfiltered summary at all.
    expect(reads.map((request) => `${request.path}?${request.query}`)).toEqual([
      'agent-teams/presets/1/summary?scope_id=8'])
    const list = within(needsYouList())
    expect(list.getAllByRole('listitem')).toHaveLength(1)
    expect(list.getByRole('link', { name: /Open #47/ })).toHaveAttribute('href', '/work/9')
    expect(list.queryByRole('link', { name: /Open #937/ })).not.toBeInTheDocument()
    expect(teamCards()).toHaveLength(1)
    expect(within(teamCards()[0]).getByRole('link', { name: 'Release crew' })).toHaveAttribute('href', '/teams/1')
    expect(screen.queryByRole('link', { name: 'Second crew' })).not.toBeInTheDocument()
  })

  it('an Assigned-harness filter keeps the teams with a slot of that harness and sends the provider', async () => {
    const { requests } = serveFilters((id, query) => {
      expect(query.toString()).toBe('provider=claude-code')
      return jsonResponse(mine(id, [action(9, 937, 11)], 2))
    })
    await open('/?provider=claude-code')
    expect(summaryReads(requests).map((request) => request.path)).toEqual(['agent-teams/presets/1/summary'])
    expect(within(needsYouList()).getByRole('link', { name: /Open #937/ })).toBeInTheDocument()
    expect(teamCards()).toHaveLength(1)
    expect(screen.queryByRole('link', { name: 'Second crew' })).not.toBeInTheDocument()
  })

  it('a harness that no team has shows no team and no request, not a stale unfiltered row', async () => {
    const { requests } = serveFilters(() => jsonResponse(summary()))
    await open('/?provider=antigravity-cli')
    expect(summaryReads(requests)).toEqual([])
    expect(teamCards()).toHaveLength(0)
    expect(screen.getByText('No teams to show.')).toBeInTheDocument()
    expect(screen.getByText('Nothing needs you right now.')).toBeInTheDocument()
  })

  it('both filters together send both, and a team must match both', async () => {
    const { requests } = serveFilters((id, query) => {
      expect(query.toString()).toBe('scope_id=10&provider=codex-cli')
      return jsonResponse(mine(id, [action(10, 12, 20)], 4))
    })
    await open('/?scope_id=10&provider=codex-cli')
    expect(summaryReads(requests).map((request) => request.path)).toEqual(['agent-teams/presets/2/summary'])
    expect(teamCards()).toHaveLength(1)
    expect(within(teamCards()[0]).getByRole('link', { name: 'Second crew' })).toBeInTheDocument()
  })

  it('keeps every team when the repository list cannot prove which team owns the repository', async () => {
    const { requests } = serveFilters((id) => jsonResponse(mine(id)), { hasMore: true })
    await open('/?scope_id=8')
    expect([...new Set(summaryReads(requests).map((request) => request.path))].sort()).toEqual([
      'agent-teams/presets/1/summary', 'agent-teams/presets/2/summary'])
    expect(teamCards()).toHaveLength(2)
  })

  it('does not call a failed filtered read an empty list', async () => {
    serveFilters(() => jsonResponse({ detail: 'broken' }, 500))
    await open('/?scope_id=8')
    await expectNeedsYouAlert()
    expect(screen.queryByText('Nothing needs you right now.')).not.toBeInTheDocument()
  })

  it('says it is checking, not that nothing needs you, while the filtered read is pending', async () => {
    serveFilters(() => new Promise<Response>(() => undefined))
    await open('/?scope_id=8')
    expect(screen.getByText('Checking what needs you…')).toBeInTheDocument()
    expect(screen.queryByText('Nothing needs you right now.')).not.toBeInTheDocument()
  })

  // A failed refresh keeps the earlier data and sets the error (reads.ts), so these start from a loaded read.
  async function refresh() {
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Refresh' })) })
    await settle()
    await settle()
  }
  const empty = () => screen.queryByText('Nothing needs you right now.')
  // The team cards report their own failed reads as alerts too; this is the Needs-you one.
  const needsYouAlerts = () => screen.queryAllByRole('alert').filter((item) => /Could not read what needs you/.test(item.textContent ?? ''))
  async function expectNeedsYouAlert() {
    await screen.findAllByRole('alert')
    expect(needsYouAlerts()).toHaveLength(1)
  }

  it('shows the alert, not the empty state, when a refresh fails after an empty filtered read', async () => {
    let broken = false
    serveFilters((id) => (broken ? jsonResponse({ detail: 'broken' }, 500) : jsonResponse(summary({ preset_id: id }))))
    await open('/?scope_id=8')
    expect(empty()).toBeInTheDocument()
    expect(needsYouAlerts()).toHaveLength(0)
    broken = true
    await refresh()
    await expectNeedsYouAlert()
    expect(empty()).not.toBeInTheDocument()
  })

  it('keeps the loaded rows and shows the alert when a refresh fails after a non-empty read', async () => {
    let broken = false
    serveFilters((id) => (broken ? jsonResponse({ detail: 'broken' }, 500) : jsonResponse(mine(id))))
    await open('/?scope_id=8')
    expect(within(needsYouList()).getByRole('link', { name: /Open #47/ })).toBeInTheDocument()
    broken = true
    await refresh()
    await expectNeedsYouAlert()
    expect(within(needsYouList()).getByRole('link', { name: /Open #47/ })).toBeInTheDocument()
  })

  it('removes the alert and restores the plain state when a later refresh succeeds', async () => {
    let broken = false
    serveFilters((id) => (broken ? jsonResponse({ detail: 'broken' }, 500) : jsonResponse(summary({ preset_id: id }))))
    await open('/?scope_id=8')
    broken = true
    await refresh()
    await expectNeedsYouAlert()
    broken = false
    await refresh()
    await settle()
    expect(needsYouAlerts()).toHaveLength(0)
    expect(empty()).toBeInTheDocument()
  })

  it('removes the alert after recovery and still shows the rows of a non-empty read', async () => {
    let broken = false
    serveFilters((id) => (broken ? jsonResponse({ detail: 'broken' }, 500) : jsonResponse(mine(id))))
    await open('/?scope_id=8')
    broken = true
    await refresh()
    await expectNeedsYouAlert()
    broken = false
    await refresh()
    await settle()
    expect(needsYouAlerts()).toHaveLength(0)
    expect(within(needsYouList()).getByRole('link', { name: /Open #47/ })).toBeInTheDocument()
  })
})



// #1647 part 2: one compact row for each team. The rows say what the reads establish and never show unknown as zero.
describe('team rows', () => { // invariant
  it('words each team by what is known: a readable backlog, an unreadable one, no campaign, a failed read, a stale read, and attention only above 0', async () => {
    const known = { ...emptyCampaign, selector: 'milestone:v4.6 -label:clients',
      done_count: 6, under_way_count: 2, queued_count: 1, not_started_count: 3 }
    const unreadable: TeamCampaignSummary = { ...known, selector: 'label:clients',
      backlog_state: 'backlog unavailable', not_started_count: null }
    const attention = [{ code: 'human_review' as const }, { code: 'team_idle' as const }]
    const summaries: Record<number, AgentTeamSummary | null> = {
      1: summary({ campaign: known, attention }),
      2: summary({ campaign: unreadable, coverage_complete: false }),
      3: summary({ campaign: undefined }),
      4: null,
    }
    let refreshFails = false
    fixtureFetch((path) => {
      if (path === 'factory/overview') return jsonResponse(overviewWith({}))
      if (path === 'agent-teams/presets') {
        return jsonResponse({ presets: [1, 2, 3, 4].map((id) => preset(id, `team-${id}`, id !== 3)) })
      }
      const match = /^agent-teams\/presets\/(\d+)\/summary$/.exec(path)
      if (match) {
        if (refreshFails && match[1] === '1') return jsonResponse({ detail: 'down' }, 503)
        const found = summaries[Number(match[1])]
        return found ? jsonResponse(found) : jsonResponse({ detail: 'gone' }, 500)
      }
      return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: stamp })
    })
    await open()
    const rows = within(screen.getByRole('heading', { name: 'Teams at a glance' }).closest('section')!).getAllByRole('listitem')
    expect(rows).toHaveLength(4)
    expect(rows[0]).toHaveTextContent('6 of 12 done · 2 under way')
    expect(rows[0]).toHaveTextContent('milestone:v4.6 -label:clients')
    expect(rows[0]).toHaveTextContent('2 need attention')
    expect(rows[1]).toHaveTextContent('6 of 9 known items done · 2 under way')
    expect(rows[1]).toHaveTextContent('label:clients')
    expect(rows[1]).toHaveTextContent('backlog unknown')
    expect(rows[1]).not.toHaveTextContent('need attention')
    // A summary that did not read every item says so, as the team card did.
    expect(rows[1]).toHaveTextContent('This summary may be incomplete: Synth City did not read every item.')
    expect(rows[0]).not.toHaveTextContent('may be incomplete')
    expect(rows[2]).toHaveTextContent('No active campaign')
    expect(rows[2]).not.toHaveTextContent('need attention')
    expect(rows[3]).toHaveTextContent('Could not be read')
    expect(rows[3]).not.toHaveTextContent(/\d+ of \d+|need attention/)
    expect(rows[0]).not.toHaveTextContent('out of date')
    // A refresh that fails keeps the last good figures, and only that team's row says they may be old.
    refreshFails = true
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await settle()
    await settle()
    expect(rows[0]).toHaveTextContent('6 of 12 done · 2 under way')
    expect(rows[0]).toHaveTextContent('May be out of date')
    expect(rows[1]).not.toHaveTextContent('out of date')
  })
})

// #2683: the exact count and its notes. The card and the row word them as one.
type Exact = Partial<TeamCampaignSummary>
const at = (day: number) => new Date(2026, 9, day, 10, 42).toISOString()
const clock = (day: number, date: boolean) => new Date(at(day)).toLocaleString(undefined,
  { ...(date ? { month: 'short', day: 'numeric' } as const : {}), hour: '2-digit', minute: '2-digit' })
const read = (repository: string, over: object = {}) =>
  ({ scope_id: 1, repository, state: 'read' as const, observed_at: at(12), ...over })
const five = { done: 12, under_way: 2, attention: 0, held_or_queued: 3, not_started: 23, total: 40 }
const exact = (over: Exact = {}): TeamCampaignSummary => ({
  ...emptyCampaign, campaign_status: 'active', done_count: 12, in_scope_count: 40, under_way_count: 2,
  queued_count: 3, not_started_count: 23, counts: five, backlog_note: null, backlog_repositories: [read('o/web')],
  backlog_observed_at: at(12), backlog_stale: false, ...over,
})
const unread: Exact = { backlog_state: 'backlog unavailable', in_scope_count: null, not_started_count: null }
const noCount: Exact = { ...unread, counts: null, backlog_observed_at: null, backlog_repositories: [] }
const gone = (observed_at: string | null) =>
  read('o/web', { state: 'not_found', missing: "milestone 'v4.7'", observed_at })

// The row is on the Overview and the card is on the team page: both are drawn here from one summary.
async function openTeam(campaign: TeamCampaignSummary) {
  const team = preset(1, 'crew', true)
  serve({ presets: [team], summaries: { 1: summary({ campaign }) }, overview: overviewWith({}) })
  await open()
  render(<MemoryRouter><CampaignProgress presets={[team]} summaries={[summary({ campaign })]} /></MemoryRouter>)
  const section = screen.getByRole('heading', { name: 'Teams at a glance' }).closest('section')!
  return { row: within(section).getByRole('listitem'), card: screen.queryByRole('article', { name: /^Progress:/ }) }
}

describe('the campaign count', () => { // invariant
  it.each<[string, Exact, () => string]>([
    ['all read', {}, () => '12 of 40 done'],
    ['another factory on the milestone', { counts: { ...five, with_another_factory: 24 } },
      () => '12 of 40 done · 24 with another factory, not counted'],
    ['old, read today', { backlog_stale: true }, () => `12 of 40 done, as of ${clock(12, false)}`],
    ['old, read on another day', { backlog_stale: true, backlog_observed_at: at(10) },
      () => `12 of 40 done, as of ${clock(10, true)}`],
    ['one repository unread', { ...unread, backlog_note: 'partial',
      backlog_repositories: [read('o/web'), read('owner/name', { state: 'unread', observed_at: null })] },
      () => '12 of 40 done, without owner/name'],
    ['unmatched deliveries', { uncertain_closed_count: 3 }, () => '12 of 40 done · 3 closed issues could not be matched'],
    ['one unmatched delivery', { uncertain_closed_count: 1 }, () => '12 of 40 done · 1 closed issue could not be matched'],
    ['never read', { ...noCount, backlog_note: 'reading' }, () => 'Reading the backlog'],
    ['nothing to select', { ...noCount, backlog_note: 'no_scope' }, () => 'No campaign scope set'],
    ['not found', { backlog_note: 'not_found', backlog_repositories: [gone(at(12))] },
      () => `12 of 40 done, as of ${clock(12, false)} · milestone 'v4.7' no longer exists`],
    ['not found and never read', { ...noCount, backlog_note: 'not_found', backlog_repositories: [gone(null)] },
      () => "Milestone 'v4.7' no longer exists"],
    ['too large', { backlog_note: 'too_large' },
      () => 'This campaign has more than 1,000 issues. The count is not complete'],
    ['failed and never read', { ...noCount, backlog_note: 'failed' }, () => 'The backlog could not be read'],
  ])('words %s the same on the card and the row', async (_facts, over, words) => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(2026, 9, 12, 12, 0))
    const { row, card } = await openTeam(exact(over))
    expect(within(card!).getByText(words())).toBeInTheDocument()
    expect(within(row).getByText(`${words()} · 2 under way`)).toBeInTheDocument()
    expect(document.body.innerHTML).not.toMatch(/backlog unknown|The backlog cannot be read|Backlog as of/)
  })

  it('says on the row of an idle team that no scope is set, and shows no card', async () => {
    const { row, card } = await openTeam({ ...emptyCampaign, ...noCount, backlog_note: 'no_scope' })
    expect(row).toHaveTextContent('No campaign scope set')
    expect(row).not.toHaveTextContent('No active campaign')
    expect(card).toBeNull()
  })

  it('keeps the texts of a controller that sends no new field', async () => {
    const old: TeamCampaignSummary = { ...emptyCampaign, done_count: 6, under_way_count: 2, queued_count: 1,
      not_started_count: 3, backlog_stale: true, backlog_observed_at: at(12) }
    const known = await openTeam(old)
    expect(known.row).toHaveTextContent('6 of 12 done · 2 under way')
    expect(known.card).toHaveTextContent('6 of 12 done')
    expect(known.card).toHaveTextContent('Backlog as of')
    cleanup()
    resetFactoryReads()
    const unknown = await openTeam({ ...old, ...unread })
    expect(unknown.row).toHaveTextContent('6 of 9 known items done · 2 under way')
    expect(unknown.row).toHaveTextContent('backlog unknown')
    expect(unknown.card).toHaveTextContent('6 of 9 known items done')
    expect(unknown.card).toHaveTextContent('The backlog cannot be read')
  })

  it('draws the bar from the counts, so that its parts add up to the total', async () => {
    const counts = { done: 12, under_way: 2, attention: 1, held_or_queued: 3, not_started: 22, total: 40 }
    // The older fields also count work of a repository that was not read. The bar does not.
    const widths = (bar: HTMLElement) => [...bar.children].map((part) => (part as HTMLElement).style.width)
    const all = await openTeam(exact({ counts, done_count: 15 }))
    for (const bar of [within(all.row).getByRole('img'), within(all.card!).getByRole('img')]) {
      expect(widths(bar)).toEqual(['30%', '5%', '2.5%', '62.5%'])
      expect(bar).toHaveAccessibleName('12 done, 2 under way, 1 need attention, 25 still to do, backlog known')
      expect(within(bar).queryByTestId('unknown-remainder')).toBeNull()
    }
    cleanup()
    resetFactoryReads()
    const part = await openTeam(exact({ counts, done_count: 15, ...unread, backlog_note: 'partial' }))
    const bar = within(part.row).getByRole('img')
    expect(widths(bar).slice(0, 4)).toEqual(['24%', '4%', '2%', '50%'])
    expect(within(bar).getByTestId('unknown-remainder')).toBeInTheDocument()
    expect(bar).toHaveAccessibleName('12 done, 2 under way, 1 need attention, 25 still to do, count not complete')
  })

  it('gives the card, the row and the Work page one text from one set of facts', async () => {
    const facts = { backlog_note: 'partial' as const, uncertain_closed_count: 2,
      backlog_repositories: [read('o/web'), read('o/app', { state: 'unread', observed_at: null })] }
    const words = '12 of 40 done, without o/app · 2 closed issues could not be matched'
    const { row, card } = await openTeam(exact({ ...unread, ...facts }))
    expect(within(card!).getByText(words)).toBeInTheDocument()
    expect(within(row).getByText(`${words} · 2 under way`)).toBeInTheDocument()
    cleanup()
    resetFactoryReads()
    const campaign = { id: 1, selector: 'milestone:v4.7', in_scope: null, done: 12, counts: five,
      note: facts.backlog_note, repositories: facts.backlog_repositories, uncertain_closed_count: 2,
      observed_at: at(12) }
    fixtureFetch(() => jsonResponse({ ...work.empty.response, campaign }))
    renderRoute(<WorkPage />, '/work?category=all')
    await settle()
    expect(screen.getByText(words)).toBeInTheDocument()
    expect(screen.queryByText('Campaign total unavailable.')).not.toBeInTheDocument()
  })
})

// #1647 part 3b: the link to the finished campaigns stays on the Overview when the Progress section and the team cards go. Work
// filters one team at a time, so each team with finished campaigns has its own link, and the page filters stay on it.
describe('finished campaigns', () => {
  const crew = (id: number, name: string, provider?: string): AgentTeamPreset => ({
    ...preset(id, name, true),
    slots: provider ? [{ id: id * 10, display_name: `${name} slot`, provider } as unknown as AgentTeamPreset['slots'][number]] : [],
  })
  const finished = (count: number) => summary({ campaign: { ...emptyCampaign, campaign_status: 'finished', finished_campaign_count: count } })
  const paragraph = () => screen.getByTestId('finished-campaigns')

  it("links one finished campaign to its own team's finished work", async () => {
    serve({ presets: [crew(1, 'Release crew')], summaries: { 1: finished(1) }, overview: overviewWith({}) })
    await open()
    expect(within(paragraph()).getByRole('link', { name: '1 finished campaign ›' })).toHaveAttribute('href', '/work?team_id=1&category=finished&campaign_id=all')
  })

  it('keeps the page filters on the link', async () => {
    serve({ presets: [crew(1, 'Release crew', 'codex-cli')], summaries: { 1: finished(2) }, overview: overviewWith({}) })
    await open('/?provider=codex-cli')
    expect(within(paragraph()).getByRole('link', { name: '2 finished campaigns ›' }))
      .toHaveAttribute('href', '/work?team_id=1&provider=codex-cli&category=finished&campaign_id=all')
  })

  it('gives each team with finished campaigns its own link, and none to a team without one', async () => {
    serve({
      presets: [crew(1, 'team-1'), crew(2, 'team-2'), crew(3, 'team-3')],
      summaries: { 1: finished(2), 2: finished(0), 3: finished(1) }, overview: overviewWith({}),
    })
    await open()
    const links = within(paragraph())
    expect(paragraph()).toHaveTextContent('3 finished campaigns:')
    expect(links.getByRole('link', { name: 'team-1 ›' })).toHaveAttribute('href', '/work?team_id=1&category=finished&campaign_id=all')
    expect(links.getByRole('link', { name: 'team-3 ›' })).toHaveAttribute('href', '/work?team_id=3&category=finished&campaign_id=all')
    expect(links.queryByRole('link', { name: 'team-2 ›' })).not.toBeInTheDocument()
  })
})

// #1647 part 3b: the team cards used to show a failed or stale roster read. The Overview still does: it does not stay on
// "Checking", and it does not call a roster that could not be read an empty list.
describe('the team roster read', () => {
  it.each([
    ['fails at the first read', false],
    ['fails on a refresh of a roster that was empty', true],
  ])('says so when it %s, and never says No teams to show', async (_name, loadedFirst) => {
    let failing = !loadedFirst
    fixtureFetch((path) => {
      if (path === 'factory/overview') return jsonResponse(overviewWith({}))
      if (path === 'agent-teams/presets') return failing ? jsonResponse({ detail: 'roster down' }, 503) : jsonResponse({ presets: [] })
      return jsonResponse({ rows: [], items: [], repositories: [], total: 0, has_more: false, generated_at: stamp })
    })
    await open()
    if (loadedFirst) {
      expect(screen.getByText('No teams to show.')).toBeInTheDocument()
      failing = true
      fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
      await settle()
      await settle()
    }
    expect(screen.getByText(/roster down/)).toBeInTheDocument()
    if (loadedFirst) expect(screen.getByText(/Data may be out of date/)).toBeInTheDocument()
    expect(screen.queryByText('No teams to show.')).not.toBeInTheDocument()
  })
})

