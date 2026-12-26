import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { Settings } from 'lucide-react'
import { QuickSwitcher } from '../src/components/layout/QuickSwitcher'
import { SWITCHER_EXCLUDED_ROUTES, navTable, teamRows } from '../src/components/layout/navTable'
import { campaignEntries, openSwitcher, pageEntries, teamEntries, workEntries } from '../src/components/layout/quickSwitcherSearch'
import { ProviderProvider } from '../src/contexts/ProviderContext'
import { resetFactoryReads } from '../src/features/factory/reads'
import { MODAL_SIZES } from '../src/lib/constants'
import type { AgentTeamPreset } from '../src/types/agentTeams'
import type { CampaignRow, WorkProjection } from '../src/types/factory'
import type { AgentProviderId } from '../src/types/providers'
import { jsonResponse, settle } from './helpers/factory'
import { fixtureFetch, asMember } from './helpers/authStatus'
import featureMap from '../e2e/feature-map.json'
import catalogs from './fixtures/provider-operations/v1/catalog.json'

const auth = vi.hoisted(() => ({ role: null as 'member' | 'admin' | null }))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))

const viewer = { role: null }
const providerIds = Object.keys(catalogs.providers) as AgentProviderId[]
const providers = providerIds.map((id) => ({ id, display_name: id, installed: true, version: 'fixture', config_paths: {}, capabilities: {}, capability_matrix: {} }))
const team = (id: number, name: string, members: string[] = []) => ({ id, name, slots: members.map((display_name) => ({ display_name, enabled: true })) }) as unknown as AgentTeamPreset
const campaign = (id: number, selector: string) => ({ id, selector, team: null, status: 'finished' }) as unknown as CampaignRow
const work = (id: number, issue: number, title: string) => ({ item: { id, issue_number: issue, issue_title: title }, repository: { display_name: 'albiexai/synth-city' } }) as unknown as WorkProjection

const TEAMS = [team(1, 'Release crew', ['B3 builder', 'V1 reviewer']), team(2, 'Docs crew', ['W1 writer'])]
const CAMPAIGNS = [campaign(5, 'label:release:v4.5'), campaign(6, 'label:docs')]
const WORK = [work(41, 2169, 'Sidebar sections'), work(42, 2170, 'Recent pages in the sidebar')]
const ISSUE_2082 = work(77, 2082, 'Audit user and ticket authority')

function serve(handler: (path: string, query: URLSearchParams) => Response | undefined = () => undefined) {
  return fixtureFetch((path, query) => handler(path, query) ?? jsonResponse(
    path === 'providers' ? { providers }
      : path === 'agent-teams/presets' ? { presets: TEAMS }
        : path === 'factory/campaigns' ? { campaigns: CAMPAIGNS }
          : path === 'factory/work-items' ? { items: query.get('issue_number') === '2082' ? [ISSUE_2082] : WORK }
            : {}))
}
function Probe() { const location = useLocation(); return <output aria-label="Current route">{location.pathname}{location.search}</output> }
function show(path = '/work') {
  return render(<MemoryRouter initialEntries={[path]}><ProviderProvider>
    <button type="button" onClick={openSwitcher}>Opener</button><QuickSwitcher /><Probe />
  </ProviderProvider></MemoryRouter>)
}
const press = (target: Element, init: KeyboardEventInit) => fireEvent.keyDown(target, { key: 'k', ...init })
const dialog = () => screen.queryByRole('dialog', { name: 'Go to' })
const field = () => screen.getByRole('combobox', { name: 'Go to' })
const type = async (text: string) => { fireEvent.change(field(), { target: { value: text } }); await settle() }
const groups = () => screen.queryAllByRole('group').map((group) => group.getAttribute('aria-labelledby')!.replace('quick-switcher-group-', ''))
const optionsIn = (name: string) => {
  const group = screen.queryAllByRole('group').find((item) => item.getAttribute('aria-labelledby') === `quick-switcher-group-${name}`)
  return group ? within(group).getAllByRole('option').map((option) => option.textContent) : []
}
const open = async () => { act(() => openSwitcher()); await settle(); await settle() }

beforeEach(() => { asMember(); resetFactoryReads(); localStorage.clear() })
afterEach(() => { cleanup(); resetFactoryReads(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers() })

describe('quick switcher', () => {
  // #2286: a team name shared by two teams shows its id, and the sidebar and the switcher say the same.
  it('labels teams of one name alike in the sidebar and the switcher', () => {
    const teams = [team(1, 'Alpha', ['A1']), team(2, 'Alpha'), team(3, 'Beta')]
    const rows = teamRows(teams).map((row) => row.label)
    expect(rows).toEqual(['Alpha #1', 'Alpha #2', 'Beta'])
    expect(teamEntries(viewer, teams).filter((entry) => entry.group === 'Teams').map((entry) => entry.label)).toEqual(rows)
  })

  // #2286 (Supervisor clarification): the width comes from the shared modal sizes, not an ad-hoc class.
  it('takes its width from MODAL_SIZES', async () => {
    serve(); show(); await open()
    const classes = dialog()!.className.split(/\s+/)
    expect(classes).toContain(MODAL_SIZES.SM.split(' ')[0])
    expect(classes).not.toContain('sm:max-w-xl')
  })

  it('every route is reachable or excluded with a reason', () => {
    const adminViewer = { role: 'admin' as const }
    const entries = [
      ...pageEntries(adminViewer, providerIds), ...teamEntries(viewer, TEAMS), ...campaignEntries(viewer, CAMPAIGNS), ...workEntries(viewer, WORK),
    ].map((entry) => entry.href.split('?')[0])
    const excluded = new Map(SWITCHER_EXCLUDED_ROUTES.map(({ route, reason }) => [route, reason]))
    const missing = featureMap.routes.map((route) => route.key).filter((route) => {
      if (excluded.has(route)) return false
      const pattern = new RegExp(`^${route.replace(/:[^/]+/g, '[^/]+')}$`)
      return !entries.some((href) => pattern.test(href))
    })
    expect(missing).toEqual([])
    for (const [route, reason] of excluded) expect(reason.length, route).toBeGreaterThan(10)
  })

  it('shortcut is ignored inside a terminal', async () => {
    serve(); show()
    const terminal = document.createElement('div')
    terminal.className = 'xterm'
    terminal.append(document.createElement('textarea'))
    document.body.append(terminal)
    try {
      expect(press(terminal.querySelector('textarea')!, { ctrlKey: true })).toBe(true) // not prevented: the shell gets it
      await settle()
      expect(dialog()).toBeNull()
      expect(press(document.body, { ctrlKey: true, isComposing: true })).toBe(true)
      await settle()
      expect(dialog()).toBeNull()
      // Another dialog is open: the shortcut is left to it.
      const other = document.createElement('div')
      other.setAttribute('role', 'alertdialog')
      document.body.append(other)
      expect(press(document.body, { ctrlKey: true })).toBe(true)
      await settle()
      expect(dialog()).toBeNull()
      other.remove()
    } finally { terminal.remove() }
  })

  it('platform shortcut', async () => {
    serve()
    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('MacIntel')
    const mac = show()
    expect(press(document.body, { ctrlKey: true })).toBe(true) // Ctrl+K is not the macOS shortcut
    await settle(); expect(dialog()).toBeNull()
    expect(press(document.body, { metaKey: true })).toBe(false)
    await settle(); expect(dialog()).not.toBeNull()
    press(field(), { metaKey: true }); await settle()
    expect(dialog()).toBeNull() // a second press closes
    mac.unmount()

    vi.spyOn(navigator, 'platform', 'get').mockReturnValue('Win32')
    show()
    expect(press(document.body, { metaKey: true })).toBe(true)
    await settle(); expect(dialog()).toBeNull()
    expect(press(document.body, { ctrlKey: true })).toBe(false)
    await settle(); expect(dialog()).not.toBeNull()
    press(field(), { ctrlKey: true }); await settle()
    expect(dialog()).toBeNull()
  })

  it('escape closes without reaching the document', async () => {
    serve(); show()
    const listener = vi.fn()
    document.addEventListener('keydown', listener)
    try {
      await open()
      expect(dialog()).not.toBeNull()
      fireEvent.keyDown(field(), { key: 'Escape' })
      await settle()
      expect(dialog()).toBeNull()
      expect(listener.mock.calls.filter(([event]) => (event as KeyboardEvent).key === 'Escape')).toEqual([])
    } finally { document.removeEventListener('keydown', listener) }
  })

  it('groups in order with six per group', async () => {
    const many = Array.from({ length: 8 }, (_, i) => team(10 + i, `Crew ${i}`, [`Crew member ${i}`]))
    serve((path, query) => path === 'agent-teams/presets' ? jsonResponse({ presets: many })
      : path === 'factory/campaigns' ? jsonResponse({ campaigns: [campaign(5, 'label:crew-cleanup')] })
        : path === 'factory/work-items' && !query.get('issue_number') ? jsonResponse({ items: [work(41, 2169, 'Crew page sidebar')] }) : undefined)
    seedRecent(['/teams', '/installation'])
    show()
    await open()
    expect(groups()).toEqual(['Recent', 'Pages']) // an empty query: recent pages, then the top-level pages
    expect(optionsIn('Recent')).toEqual(['Teams', 'Installation'])
    expect(optionsIn('Pages')).toHaveLength(6)
    await type('crew')
    expect(groups()).toEqual(['Teams', 'Members', 'Campaigns', 'Work items'])
    expect(optionsIn('Teams')).toHaveLength(6)
    expect(optionsIn('Members')).toHaveLength(6)
    expect(screen.queryAllByRole('option').map((option) => option.getAttribute('aria-selected'))).toEqual(['true', ...Array(13).fill('false')])
  })

  it('multi-word and issue-number matching', async () => {
    let title = 'Audit user and ticket authority'
    let failing = true
    const { requests } = serve((path, query) => {
      if (path !== 'factory/work-items') return undefined
      const number = query.get('issue_number')
      if (number === '2082') return jsonResponse({ items: [work(77, 2082, title)] })
      if (number === '3000') return failing ? jsonResponse({ detail: 'internal' }, 500) : jsonResponse({ items: [work(78, 3000, 'Recovered item')] })
      return undefined
    })
    const pause = async () => { await act(async () => { await new Promise((resolve) => setTimeout(resolve, 250)) }); await settle() }
    const reads = (number: string) => requests.filter((request) => request.path === 'factory/work-items' && request.query.get('issue_number') === number).length
    show()
    await open()
    // Supervisor decision on #2171: registered surfaces only (Codex CLI has no Skills page).
    await type('claude skills')
    expect(optionsIn('Pages')).toEqual(['Harnesses › Claude Code › Skills'])
    await type('codex plugins')
    expect(optionsIn('Pages')).toEqual(['Harnesses › Codex CLI › Plugins'])
    for (const query of ['#2082', '2082']) {
      await type(query)
      await act(async () => { await new Promise((resolve) => setTimeout(resolve, 250)) })
      await settle()
      expect(optionsIn('Work items')[0]).toContain('#2082 Audit user and ticket authority')
    }
    expect(reads('2082')).toBe(1)
    // Reused for a minute, then read again; a failed lookup is read again too.
    const start = Date.now()
    const clock = vi.spyOn(Date, 'now')
    title = 'Audit user authority, renamed'
    clock.mockReturnValue(start + 30_000)
    await type('#2082'); await pause()
    expect(reads('2082')).toBe(1)
    expect(optionsIn('Work items')[0]).toContain('#2082 Audit user and ticket authority')
    clock.mockReturnValue(start + 61_000)
    await type('2082'); await pause()
    expect(reads('2082')).toBe(2)
    expect(optionsIn('Work items')[0]).toContain('#2082 Audit user authority, renamed')
    await type('3000'); await pause()
    expect(optionsIn('Work items')).toEqual([])
    failing = false
    clock.mockReturnValue(start + 125_000)
    await type('#3000'); await pause()
    expect(optionsIn('Work items')[0]).toContain('#3000 Recovered item')
    clock.mockRestore()
    // Zero is no issue number: it matches digits locally and sends no lookup.
    await type('0'); await pause()
    expect(reads('0')).toBe(0)
    await type('release crew')
    expect(optionsIn('Teams')).toEqual(['Release crew'])
    await type('rew') // a word must start with what is typed: "crew" does not match "rew"
    expect(optionsIn('Teams')).toEqual([])
    await type('b3')
    expect(optionsIn('Members')).toEqual(['B3 builderRelease crew'])
  })

  it.each([
    ['admin', ['Users']],
    ['member', []],
  ] as const)('shows Users in the open switcher only for admins (%s)', async (role, expected) => {
    auth.role = role
    try {
      serve()
      show()
      await open()
      await type('users')
      expect(optionsIn('Pages')).toEqual(expected)
    } finally {
      auth.role = null
    }
  })

  it.each([
    ['admin', ['Installation']],
    [null, ['Installation']],
    ['member', []],
  ] as const)('shows Installation in the open switcher except to a signed-in member (%s, H8)', async (role, expected) => {
    auth.role = role
    try {
      serve()
      show()
      await open()
      await type('installation')
      expect(optionsIn('Pages')).toEqual(expected)
    } finally {
      auth.role = null
    }
  })

  it('hidden entries never shown', async () => {
    const hidden = { label: 'Secret area', href: '/secret', icon: Settings, visible: () => false }
    navTable.push(hidden)
    try {
      serve(); show()
      await open()
      await type('secret')
      expect(screen.queryAllByRole('option')).toEqual([])
      expect(screen.getByRole('status')).toHaveTextContent('No results')
      // An excluded route (the /insights redirect) is never offered; the pages it leads to are.
      await type('insights')
      expect(optionsIn('Pages')).toEqual(['Insights › All retrospectives', 'Insights › Audit log'])
    } finally { navTable.splice(navTable.indexOf(hidden), 1) }
  })

  it('keyboard and focus return', async () => {
    serve(); show('/work')
    const opener = screen.getByRole('button', { name: 'Opener' })
    act(() => opener.focus())
    fireEvent.click(opener); await settle(); await settle()
    expect(field()).toHaveFocus()
    await type('crew')
    const selected = () => screen.getAllByRole('option').findIndex((option) => option.getAttribute('aria-selected') === 'true')
    const count = screen.getAllByRole('option').length
    expect(count).toBeGreaterThan(2)
    fireEvent.keyDown(field(), { key: 'ArrowUp' }); expect(selected()).toBe(0) // no wrap at the top
    fireEvent.keyDown(field(), { key: 'ArrowDown' }); expect(selected()).toBe(1)
    fireEvent.keyDown(field(), { key: 'End' }); expect(selected()).toBe(count - 1)
    fireEvent.keyDown(field(), { key: 'ArrowDown' }); expect(selected()).toBe(count - 1) // nor at the bottom
    fireEvent.keyDown(field(), { key: 'Home' }); expect(selected()).toBe(0)
    expect(field()).toHaveAttribute('aria-activedescendant', screen.getAllByRole('option')[0].id)
    fireEvent.keyDown(field(), { key: 'Enter' }); await settle()
    expect(screen.getByLabelText('Current route')).toHaveTextContent('/teams/1')
    expect(dialog()).toBeNull()
    expect(opener).toHaveFocus()
  })

  it('failed read hides only its group', async () => {
    const { optionRequests } = serve((path) => path === 'factory/campaigns' ? jsonResponse({ detail: 'internal' }, 500) : undefined)
    show()
    await open()
    await type('crew')
    expect(groups()).toEqual(['Teams', 'Members'])
    await type('sidebar')
    expect(groups()).toEqual(['Work items'])
    await type('docs')
    expect(groups()).toEqual(['Teams', 'Members']) // a member matches by its team's name too
    expect(screen.queryByRole('alert')).toBeNull()
    fireEvent.keyDown(field(), { key: 'Escape' }); await settle()
    await open() // reopened within a minute: the loaded data is reused
    expect(optionRequests.filter((request) => request.path === 'agent-teams/presets')).toHaveLength(1)
  })
})

function seedRecent(paths: string[]) {
  localStorage.setItem('albiex-synth-city:nav-recent', JSON.stringify(paths))
}
