import { useEffect } from 'react'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter, useLocation, useNavigate, useNavigationType } from 'react-router-dom'
import { LayoutDashboard, ClipboardList, FolderGit2, Users, UsersRound, MonitorPlay, Bot, Settings, Mail, ScrollText, ShieldCheck, Server } from 'lucide-react'
import { Sidebar } from '../src/components/layout/Sidebar'
import { flattenNav, navTable } from '../src/components/layout/navTable'
import { SidebarContext } from '../src/contexts/SidebarContext'
import { ProviderProvider, useProviderContext } from '../src/contexts/ProviderContext'
import { ThemeProvider } from '../src/contexts/ThemeContext'
import { AgentMailPage } from '../src/features/agent-mail/AgentMailPage'
import { setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { resetFactoryReads } from '../src/features/factory/reads'
import { availablePages } from '../src/features/harnesses/harnessPages'
import { resetProviderOperations, useProviderOperations } from '../src/hooks/useProviders'
import { clearNativeCatalogs, updateNativeMetadata } from '../src/features/native-settings/surfaceRegistry'
import type { AgentProviderStatus } from '../src/types/providers'
import type { MailMemberResponse } from '../src/types/agentMail'
import { jsonResponse, operationsFixtureResponse, settle } from './helpers/factory'
import { fixtureFetch, asMember } from './helpers/authStatus'
import catalogs from './fixtures/provider-operations/v1/catalog.json'

vi.mock('@/features/agent-mail/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/features/agent-mail/api')>(),
  fetchAgentMailAuthenticationStatus: vi.fn(), fetchAgentMailTeam: vi.fn(), fetchAgentMailMessages: vi.fn(), fetchAgentMailInstallStatus: vi.fn(),
}))
import { fetchAgentMailAuthenticationStatus, fetchAgentMailInstallStatus, fetchAgentMailMessages, fetchAgentMailTeam } from '@/features/agent-mail/api'

const providers = Object.entries(catalogs.providers).map(([id, catalog]) => ({
  id, display_name: id, installed: true, version: 'fixture', config_paths: {},
  capabilities: { config: true, plugins: true, usage: true },
  capability_matrix: { ...catalog.native_capabilities, config: { state: 'write_capable' }, plugins: { state: 'write_capable' }, usage: { state: 'supported' } },
}))
const preset = (id: number, name: string, enabled = 2) => ({ id, name, slots: [...Array(enabled).fill({ enabled: true }), { enabled: false }] })
const OPEN_KEY = 'albiex-synth-city:nav-open'

const router = { go: (to: string) => { void to } }
const go = (to: string) => router.go(to)
function Probe() {
  const location = useLocation()
  const type = useNavigationType()
  const navigate = useNavigate()
  useEffect(() => { router.go = navigate }, [navigate])
  return <output aria-label="Current route" data-type={type}>{location.pathname}{location.search}</output>
}

function serve(handler: (path: string, query: URLSearchParams) => Response | undefined = () => undefined) {
  return fixtureFetch((path, query) => handler(path, query) ?? operationsFixtureResponse(path)
    ?? jsonResponse(path === 'providers' ? { providers } : path === 'agent-teams/presets' ? { presets: [preset(12, 'Alpha'), preset(3, 'Beta', 1)] }
      : path === 'factory/campaigns' ? { campaigns: [] } : {}))
}

function RefreshRegistry() {
  const { refreshProviders, setSelectedProviderId } = useProviderContext()
  return <>
    <button type="button" onClick={() => refreshProviders()}>Refresh registry</button>
    <button type="button" onClick={() => setSelectedProviderId('codex-cli')}>Choose Codex CLI</button>
  </>
}

function show(path = '/', collapsed = false) {
  return render(<MemoryRouter initialEntries={[path]}>
    <ProviderProvider>
      <SidebarContext.Provider value={{ collapsed, setCollapsed: () => {} }}><Sidebar /><Probe /></SidebarContext.Provider>
    </ProviderProvider>
  </MemoryRouter>)
}
const nav = () => screen.getByRole('navigation', { name: 'Main navigation' })
const chevron = (label: string) => within(nav()).getByRole('button', { name: new RegExp(`^(Expand|Collapse) ${label}$`) })
const childLinks = (label: string) => {
  const list = document.getElementById(chevron(label).getAttribute('aria-controls')!)!
  return Array.from(list.querySelectorAll(':scope > li > a, :scope > li > div > a')).map((link) => link.textContent)
}
const requested = (requests: { path: string }[], path: string | RegExp) =>
  requests.filter((request) => typeof path === 'string' ? request.path === path : path.test(request.path)).length

beforeEach(() => {
  asMember()
  resetFactoryReads(); resetProviderOperations(); updateNativeMetadata([]); localStorage.clear()
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => { cleanup(); resetFactoryReads(); resetProviderOperations(); clearNativeCatalogs(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('the sidebar navigation table', () => {
  it("nav table matches today's top level", () => {
    expect(navTable.filter((entry) => !entry.switcherOnly).map(({ label, href, icon }) => [label, href, icon])).toEqual([
      ['Overview', '/', LayoutDashboard], ['Work', '/work', ClipboardList], ['Repositories', '/repositories', FolderGit2],
      ['Teams', '/teams', UsersRound], ['Live sessions', '/agent-bridge', MonitorPlay], ['Supervisor', '/supervisor', Bot], ['Harnesses', '/harnesses', Settings],
      ['Agent Mail', '/agent-mail', Mail], ['Insights', '/insights', ScrollText], ['Installation', '/installation', ShieldCheck],
      ['Host', '/host', Server], ['Users', '/users', Users],
    ])
  })

  it.each([
    [null, true], ['admin', true], ['member', false],
  ] as const)('the Installation entry shows for role %s: %s (H8, #2229)', (role, shown) => {
    const installation = navTable.find((entry) => entry.href === '/installation')!
    expect(installation.visible?.({ role }) ?? true).toBe(shown)
    expect(flattenNav({ role }).some((item) => item.href === '/installation')).toBe(shown)
  })

  it.each([
    [null, false], ['admin', true], ['member', true],
  ] as const)('the Supervisor entry shows for role %s: %s (S6b, #2380)', (role, shown) => {
    expect(flattenNav({ role }).some((item) => item.href === '/supervisor')).toBe(shown)
  })

  it('flattenNav filters by visible', async () => {
    const hidden = { label: 'Hidden', href: '/hidden', icon: Settings, visible: () => false }
    const shown = { label: 'Shown', href: '/shown', icon: Settings, children: [{ label: 'Secret', href: '/shown/secret', visible: () => false }, { label: 'Open', href: '/shown/open' }] }
    navTable.push(hidden, shown)
    try {
      const flat = flattenNav({ role: null })
      expect(flat.map((item) => item.href)).not.toContain('/hidden')
      expect(flat.map((item) => item.href)).not.toContain('/shown/secret')
      expect(flat).toContainEqual({ label: 'Open', href: '/shown/open', path: ['Shown', 'Open'] })
      expect(flat).toContainEqual({ label: 'All teams', href: '/teams', path: ['Teams', 'All teams'] })
      // The sidebar applies the same predicate, expanded and in the collapsed menu.
      serve()
      show('/shown/open'); await settle()
      expect(within(nav()).queryByRole('link', { name: 'Hidden' })).toBeNull()
      expect(childLinks('Shown')).toEqual(['Open'])
      cleanup()
      show('/shown/open', true); await settle()
      fireEvent.click(within(nav()).getByRole('button', { name: 'Shown menu' })); await settle()
      expect(within(screen.getByRole('dialog', { name: 'Shown menu' })).getAllByRole('link').map((link) => link.textContent)).toEqual(['Shown', 'Open'])
    } finally { navTable.splice(navTable.indexOf(hidden), 2) }
  })
})

describe('sidebar sections', () => {
  it.each([
    ['/teams/12', 'Teams', '/teams/12'], ['/insights/retrospectives/5/ci', 'Insights', '/insights/retrospectives'],
    ['/harnesses/codex-cli/skills', 'Harnesses', '/harnesses/codex-cli'], ['/harnesses/codex-cli/sessions/x/y', 'Harnesses', '/harnesses/codex-cli'],
  ])('section auto-opens for nested routes: %s', async (path, label, activeChild) => {
    serve()
    show(path)
    await settle()
    expect(chevron(label)).toHaveAttribute('aria-expanded', 'true')
    expect(within(nav()).getByRole('link', { name: label })).toHaveAttribute('aria-current', 'page')
    expect(within(nav()).getAllByRole('link').filter((link) => link.getAttribute('aria-current') === 'page' && !link.hasAttribute('aria-label'))
      .map((link) => link.getAttribute('href'))).toContain(activeChild)
    expect(localStorage.getItem(OPEN_KEY)).toBeNull() // auto-open is not stored
    fireEvent.click(chevron(label))
    expect(chevron(label)).toHaveAttribute('aria-expanded', 'false')
    act(() => go(`${path}/deeper`)); await settle()
    expect(chevron(label)).toHaveAttribute('aria-expanded', 'false') // a manual close holds inside the section
    act(() => go('/work')); await settle()
    act(() => go(path)); await settle()
    expect(chevron(label)).toHaveAttribute('aria-expanded', 'true') // and ends when the route leaves it
  })

  it('open state persists and survives storage errors', async () => {
    serve()
    const first = show('/')
    await settle()
    fireEvent.click(chevron('Agent Mail'))
    expect(localStorage.getItem(OPEN_KEY)).toBe('["/agent-mail"]')
    expect(childLinks('Agent Mail')).toEqual(['Team', 'Conversations', 'External actors'])
    first.unmount()
    show('/'); await settle()
    expect(chevron('Agent Mail')).toHaveAttribute('aria-expanded', 'true')
    cleanup()

    for (const malformed of ['{not json', '[1,2]', '"/teams"']) {
      localStorage.setItem(OPEN_KEY, malformed)
      show('/'); await settle()
      expect(chevron('Agent Mail')).toHaveAttribute('aria-expanded', 'false')
      expect(localStorage.getItem(OPEN_KEY)).toBeNull()
      cleanup()
    }

    // The app shell (theme, harness registry and sidebar) with storage refusing reads and writes, then writes only.
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    const write = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new Error('denied') })
    for (const reads of [true, false]) {
      const read = reads ? vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new Error('denied') }) : null
      render(<MemoryRouter><ThemeProvider><ProviderProvider><RefreshRegistry /><SidebarContext.Provider value={{ collapsed: false, setCollapsed: () => {} }}><Sidebar /></SidebarContext.Provider></ProviderProvider></ThemeProvider></MemoryRouter>)
      await settle()
      expect(within(nav()).getAllByRole('link').filter((link) => link.hasAttribute('aria-label'))).toHaveLength(9)
      expect(() => fireEvent.click(screen.getByRole('button', { name: 'Choose Codex CLI' }))).not.toThrow()
      fireEvent.click(chevron('Agent Mail'))
      expect(chevron('Agent Mail')).toHaveAttribute('aria-expanded', 'true')
      fireEvent.click(chevron('Agent Mail'))
      expect(chevron('Agent Mail')).toHaveAttribute('aria-expanded', 'false')
      read?.mockRestore()
      cleanup()
    }
    expect(write).toHaveBeenCalled()
  })

  it('dynamic children fetch once per mount and fall back', async () => {
    const { optionRequests: requests, requests: campaignReads } = serve()
    show('/')
    await settle()
    expect(requested(requests, 'agent-teams/presets')).toBe(0) // nothing before the section opens
    fireEvent.click(chevron('Teams')); await settle()
    expect(childLinks('Teams')).toEqual(['Alpha2', 'Beta1', 'All teams']) // name, then the enabled slots
    fireEvent.click(chevron('Teams')); fireEvent.click(chevron('Teams'))
    act(() => go('/teams/12')); await settle()
    act(() => go('/work')); await settle()
    expect(requested(requests, 'agent-teams/presets')).toBe(1)
    const reads = () => requested(campaignReads, 'factory/campaigns')
    expect(reads()).toBe(0)
    fireEvent.click(chevron('Insights')); await settle()
    fireEvent.click(chevron('Insights')); fireEvent.click(chevron('Insights'))
    act(() => go('/insights/retrospectives/1')); await settle()
    expect(reads()).toBe(2) // one live read and one finished read for this mount
    cleanup(); localStorage.clear()

    // A registry read that succeeds, then fails: the harnesses go, Folders stays.
    let registryDown = false
    serve((path) => path === 'providers' && registryDown ? jsonResponse({ detail: 'operator_token_required' }, 401) : undefined)
    render(<MemoryRouter initialEntries={['/harnesses']}><ProviderProvider><RefreshRegistry />
      <SidebarContext.Provider value={{ collapsed: false, setCollapsed: () => {} }}><Sidebar /></SidebarContext.Provider></ProviderProvider></MemoryRouter>)
    await settle()
    expect(childLinks('Harnesses')).toContain('Codex CLI')
    registryDown = true
    fireEvent.click(screen.getByRole('button', { name: 'Refresh registry' })); await settle()
    expect(childLinks('Harnesses')).toEqual(['Folders'])
    cleanup(); localStorage.clear()

    serve((path, query) => path === 'agent-teams/presets' ? jsonResponse({ detail: 'operator_token_required' }, 401)
      : path === 'factory/campaigns' && query.get('status') === 'finished' ? jsonResponse({ detail: 'internal' }, 500) : undefined)
    show('/teams'); await settle()
    expect(childLinks('Teams')).toEqual(['All teams'])
    fireEvent.click(chevron('Insights')); await settle()
    expect(childLinks('Insights')).toEqual(['All retrospectives', 'Audit log']) // one failed read hides both
    expect(screen.queryByRole('alert')).toBeNull()
    expect(document.querySelector('[data-sonner-toast]')).toBeNull()
  })

  it('insights shows live first then finished', async () => {
    const campaign = (id: number, status: string, team: { id: number; name: string } | null = null) =>
      ({ id, selector: `label:release:v${id}`, status, team, started_at: '2026-12-01T00:00:00' })
    const { requests } = serve((path, query) => path !== 'factory/campaigns' ? undefined : jsonResponse({ campaigns: query.get('status') === 'live'
      ? [campaign(1, 'active', { id: 7, name: 'Core' }), campaign(2, 'finishing')]
      : [10, 11, 12, 13, 14].map((id) => campaign(id, 'finished')) }))
    show('/insights/audit'); await settle()
    expect(requests.filter((request) => request.path === 'factory/campaigns').map((request) => request.query.toString()))
      .toEqual(['status=live&limit=3', 'status=finished&limit=3'])
    expect(childLinks('Insights')).toEqual(['release:v1 · Corelive', 'release:v2live', 'release:v10', 'release:v11', 'release:v12', 'All retrospectives', 'Audit log'])
    expect(within(nav()).getByRole('link', { name: /release:v1 · Core/ })).toHaveAttribute('href', '/insights/retrospectives/1')
    expect(within(nav()).getByRole('link', { name: 'Audit log' })).toHaveAttribute('aria-current', 'page')
  })

  it('teams cap at eight and disambiguate duplicate names', async () => {
    const presets = [preset(1, 'Alpha', 3), preset(2, 'Alpha', 1), ...Array.from({ length: 8 }, (_, i) => preset(10 + i, `Team ${i}`))]
    serve((path) => path === 'agent-teams/presets' ? jsonResponse({ presets }) : undefined)
    show('/teams'); await settle()
    const links = childLinks('Teams')
    expect(links).toHaveLength(9)
    expect(links.slice(0, 3)).toEqual(['Alpha #13', 'Alpha #21', 'Team 02'])
    expect(links.at(-1)).toBe('All teams')
    expect(within(nav()).queryByRole('link', { name: /Team 6/ })).toBeNull()
  })

  it('harness third level only for the expanded harness', async () => {
    const { requests } = serve()
    show('/harnesses')
    await settle()
    expect(childLinks('Harnesses')).toContain('Codex CLI')
    expect(requested(requests, /\/operations$/)).toBe(0)
    fireEvent.click(chevron('Codex CLI')); await settle()
    expect(requested(requests, /\/operations$/)).toBe(requested(requests, 'providers/codex-cli/operations'))
    // The harness page's own list, from the same published catalog.
    const pages = { hrefs: [] as string[] }
    function Pages() {
      const { catalog } = useProviderOperations('codex-cli')
      useEffect(() => {
        const metadata = providers.find((provider) => provider.id === 'codex-cli') as unknown as AgentProviderStatus
        pages.hrefs = catalog ? availablePages('codex-cli', metadata, catalog).map((page) => `/harnesses/codex-cli/${page.surface}`) : []
      })
      return null
    }
    render(<Pages />); await settle()
    const expected = pages.hrefs
    expect(expected.length).toBeGreaterThan(0)
    const third = document.getElementById(chevron('Codex CLI').getAttribute('aria-controls')!)!
    expect(Array.from(third.querySelectorAll('a')).map((link) => link.getAttribute('href'))).toEqual(expected)
    cleanup(); resetProviderOperations()

    const collapsed = serve()
    show('/harnesses/codex-cli/skills', true); await settle()
    fireEvent.click(within(nav()).getByRole('button', { name: 'Harnesses menu' })); await settle()
    const menu = await screen.findByRole('dialog', { name: 'Harnesses menu' })
    expect(within(menu).getByRole('link', { name: 'Codex CLI' })).toBeInTheDocument()
    expect(within(menu).queryByRole('link', { name: /skills/i })).toBeNull()
    expect(requested(collapsed.requests, /\/operations$/)).toBe(0)
  })

  it('auto-opened harness shows only the active leaf until expanded', async () => {
    const { requests } = serve()
    show('/harnesses/codex-cli/skills')
    await settle()
    const leaves = () => Array.from(document.getElementById('nav-harness-codex-cli')!.querySelectorAll('a')).map((link) => link.getAttribute('href'))
    expect(chevron('Codex CLI')).toHaveAttribute('aria-expanded', 'false')
    expect(leaves()).toEqual(['/harnesses/codex-cli/skills']) // the route's page only, from the route
    expect(within(nav()).getByRole('link', { name: 'Skills' })).toHaveAttribute('aria-current', 'page')
    expect(requested(requests, /\/operations$/)).toBe(0) // no catalog read for a harness the route opened
    act(() => go('/harnesses/codex-cli/not-a-surface')); await settle()
    expect(leaves()).toEqual([])
    for (const inherited of ['constructor', 'toString', '__proto__']) { // names an object inherits are no surface
      act(() => go(`/harnesses/codex-cli/${inherited}`)); await settle()
      expect(leaves()).toEqual([])
      expect(within(nav()).queryByRole('link', { name: 'Object' })).toBeNull()
      expect(within(nav()).queryAllByRole('link', { current: 'page' }).map((link) => link.textContent)).not.toContain('Object')
    }
    act(() => go('/harnesses/codex-cli/config')); await settle()
    expect(leaves()).toEqual(['/harnesses/codex-cli/config']) // a known surface still shows
    expect(within(nav()).getByRole('link', { name: 'Configuration' })).toHaveAttribute('aria-current', 'page')
    act(() => go('/harnesses/codex-cli')); await settle()
    expect(leaves()).toEqual([]) // the harness page itself has no active page
    act(() => go('/harnesses/codex-cli/skills')); await settle()

    fireEvent.click(chevron('Codex CLI')); await settle()
    expect(chevron('Codex CLI')).toHaveAttribute('aria-expanded', 'true')
    expect(localStorage.getItem(OPEN_KEY)).toContain('/harnesses/codex-cli') // kept like other manual open state
    expect(requested(requests, 'providers/codex-cli/operations')).toBe(1)
    const pages = { hrefs: [] as string[] }
    function Pages() {
      const { catalog } = useProviderOperations('codex-cli')
      useEffect(() => {
        const metadata = providers.find((provider) => provider.id === 'codex-cli') as unknown as AgentProviderStatus
        pages.hrefs = catalog ? availablePages('codex-cli', metadata, catalog).map((page) => `/harnesses/codex-cli/${page.surface}`) : []
      })
      return null
    }
    render(<Pages />); await settle()
    expect(pages.hrefs.length).toBeGreaterThan(1)
    expect(leaves()).toEqual(pages.hrefs) // expanded: every available page
  })

  it('collapsed menu opens on Enter and closes on Escape', async () => {
    serve()
    show('/', true)
    await settle()
    const user = userEvent.setup()
    const trigger = within(nav()).getByRole('button', { name: 'Teams menu' })
    act(() => trigger.focus())
    expect(screen.queryByRole('dialog')).toBeNull() // focus alone never opens it
    await user.keyboard('{Enter}'); await settle()
    const menu = screen.getByRole('dialog', { name: 'Teams menu' })
    expect(within(menu).getAllByRole('link').map((link) => link.textContent)).toEqual([expect.stringContaining('Teams'), expect.stringContaining('Alpha'), expect.stringContaining('Beta'), 'All teams'])
    expect(nav()).not.toContainElement(menu) // portalled out of the scrolling nav
    await user.keyboard('{Escape}'); await settle()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(trigger).toHaveFocus()

    // Opened by hover: focus stays where it was, and Escape still returns it to the chevron.
    const overview = within(nav()).getByRole('link', { name: 'Overview' })
    act(() => overview.focus())
    await user.hover(trigger); await settle()
    expect(screen.getByRole('dialog', { name: 'Teams menu' })).toBeInTheDocument()
    expect(overview).toHaveFocus()
    await user.keyboard('{Escape}'); await settle()
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(trigger).toHaveFocus()
  })
})

describe('the Agent Mail tab in the URL', () => {
  it('agent mail tab follows the URL', async () => {
    const members = [{ id: 4, display_name: 'C1 Web', participant_kind: 'team_slot', team_preset_name: 'beta', status: 'connected', unread_count: 0, pending_count: 1, unseen_pending_count: 0, stale_pending_count: 0, can_nudge: false, sessions: [] }] as unknown as MailMemberResponse[]
    setOperatorToken('test-director-key')
    vi.mocked(fetchAgentMailAuthenticationStatus).mockResolvedValue({ director_key_configured: true })
    vi.mocked(fetchAgentMailTeam).mockResolvedValue({ members })
    vi.mocked(fetchAgentMailMessages).mockResolvedValue([])
    vi.mocked(fetchAgentMailInstallStatus).mockResolvedValue({
      claude_code_hooks: [], claude_code_hooks_missing: [], claude_code_mcp_installed: true, codex_hooks: [], codex_hooks_missing: [],
      copilot_hooks: [], copilot_hooks_missing: [], opencode_plugin_events: [], opencode_plugin_events_missing: [],
    } as never)
    const page = (url: string) => render(<MemoryRouter initialEntries={[url]}><AgentMailPage /><Probe /></MemoryRouter>)
    const route = () => screen.getByLabelText('Current route')

    page('/agent-mail?tab=conversations&member_id=4')
    expect(await screen.findByRole('tab', { name: 'Conversations', selected: true })).toBeInTheDocument()
    fireEvent.mouseDown(screen.getByRole('tab', { name: /^Team/ }))
    expect(route()).toHaveTextContent('/agent-mail?tab=team&member_id=4')
    expect(route()).toHaveAttribute('data-type', 'REPLACE')
    fireEvent.click(await screen.findByRole('button', { name: 'Show conversations for C1 Web' }))
    expect(route()).toHaveTextContent('/agent-mail?tab=conversations&member_id=4')
    expect(screen.getByRole('tab', { name: 'Conversations', selected: true })).toBeInTheDocument()
    cleanup()

    page('/agent-mail?tab=nonsense')
    expect(await screen.findByRole('tab', { name: /^Team/, selected: true })).toBeInTheDocument()
  })
})
