import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { Settings } from 'lucide-react'
import App from '../src/App'
import { Sidebar } from '../src/components/layout/Sidebar'
import { navTable } from '../src/components/layout/navTable'
import { markNotFound, recentPaths, recordPath, rememberName } from '../src/components/layout/recentPages'
import { SidebarContext } from '../src/contexts/SidebarContext'
import { ThemeProvider } from '../src/contexts/ThemeContext'
import { resetFactoryReads } from '../src/features/factory/reads'
import { fixtureFetch, jsonResponse, settle } from './helpers/factory'

const KEY = 'albiex-synth-city:nav-recent'
const stored = () => localStorage.getItem(KEY)
const seed = (paths: unknown) => localStorage.setItem(KEY, JSON.stringify(paths))
const record = async (...paths: string[]) => {
  for (const path of paths) {
    const [pathname, search = ''] = path.split('?')
    recordPath(pathname, search ? `?${search}` : '')
    await settle()
  }
}
function showSidebar(path: string, collapsed = false) {
  return render(<MemoryRouter initialEntries={[path]}>
    <SidebarContext.Provider value={{ collapsed, setCollapsed: () => {} }}><Sidebar /></SidebarContext.Provider>
  </MemoryRouter>)
}
const recentLinks = () => {
  const list = screen.queryByRole('navigation', { name: 'Recent' })
  return list ? within(list).getAllByRole('link').map((link) => [link.textContent, link.getAttribute('href')]) : []
}
function openApp(url: string) {
  window.history.replaceState({}, '', url)
  fixtureFetch((path) => jsonResponse(path === 'factory/campaigns'
    ? { schema_version: 1, generated_at: '2026-11-27T00:00:00', campaigns: [], total: 0, counts: { live: 0, finished: 0 },
      hidden_unknown_repositories: 0, finished_before_recording: 0, recording_began_at: null, has_more: false, next_cursor: null, startable_teams: [] }
    : { projects: [], rows: [], items: [], repositories: [], presets: [], providers: [], campaigns: [] }))
  return render(<ThemeProvider><App /></ThemeProvider>)
}

beforeEach(() => {
  localStorage.clear(); resetFactoryReads()
  localStorage.setItem('theme', 'dark') // a stored theme, so the theme provider needs no matchMedia
  vi.stubGlobal('APP_VERSION', '0.0.0-test')
})
afterEach(() => { cleanup(); resetFactoryReads(); vi.restoreAllMocks(); vi.unstubAllGlobals(); window.history.replaceState({}, '', '/') })

describe('recent pages', () => {
  it('keeps the last three distinct paths', async () => {
    await record('/work', '/teams/3', '/repositories', '/work', '/installation')
    expect(recentPaths()).toEqual(['/installation', '/work', '/repositories'])
    await record('/agent-mail?tab=conversations&member_id=4', '/work/7?x=1')
    expect(recentPaths()).toEqual(['/work/7', '/agent-mail?tab=conversations', '/installation'])
    await record('/installation/', '/work/7/') // one page, with or without a trailing slash
    expect(recentPaths()).toEqual(['/work/7', '/installation', '/agent-mail?tab=conversations'])
  })

  it('never lists the current page', async () => {
    seed(['/work', '/teams', '/repositories'])
    showSidebar('/work')
    expect(recentLinks()).toEqual([['Teams', '/teams'], ['Repositories', '/repositories']])
    cleanup(); showSidebar('/work/')
    expect(recentLinks()).toEqual([['Teams', '/teams'], ['Repositories', '/repositories']])
    cleanup()
    seed(['/agent-mail?tab=conversations', '/work'])
    showSidebar('/agent-mail?tab=conversations')
    expect(recentLinks()).toEqual([['Work', '/work']])
    cleanup(); showSidebar('/repositories', true)
    expect(screen.queryByRole('navigation', { name: 'Recent' })).toBeNull() // hidden in the collapsed sidebar
  })

  it('does not record home or not-found', async () => {
    const three = ['/installation', '/work', '/repositories']
    // The not-found page marks its path in the same render as the recording; either order keeps the three pages.
    seed(three)
    recordPath('/teams/12/not-a-page', ''); markNotFound('/teams/12/not-a-page')
    await settle()
    expect(recentPaths()).toEqual(three)
    markNotFound('/work/9/nope'); recordPath('/work/9/nope', '')
    await settle()
    expect(recentPaths()).toEqual(three)

    recordPath('/', ''); recordPath('/nonsense', ''); await settle() // home, and a path outside every section
    expect(recentPaths()).toEqual(three)

    // Through the application's own routes: a top-level and a nested unknown path.
    for (const url of ['/nonsense', '/teams/77/not-a-page', '/teams/88/not-a-page/']) { // also with a trailing slash
      openApp(url); await settle(); await settle()
      expect(screen.getByRole('heading', { name: 'Page not found' })).toBeInTheDocument()
      expect(recentPaths()).toEqual(three)
      cleanup()
    }
    openApp('/repositories/new'); await settle(); await settle()
    expect(recentPaths()).toEqual(['/repositories/new', ...three.slice(0, 2)]) // a real page is recorded
    cleanup()

    // A route that redirects at once (/insights opens /insights/retrospectives) takes one slot, not two.
    seed(three)
    openApp('/insights'); await settle(); await settle()
    expect(window.location.pathname).toBe('/insights/retrospectives')
    expect(recentPaths()).toEqual(['/insights/retrospectives', ...three.slice(0, 2)])
  })

  it('stores paths only', async () => {
    rememberName('/teams/12', 'Secret crew')
    rememberName('/insights/retrospectives/5', 'release:v9 · Secret crew')
    await record('/teams/12', '/insights/retrospectives/5/ci')
    expect(stored()).toBe('["/insights/retrospectives/5/ci","/teams/12"]')
    expect(stored()).not.toContain('Secret')
    showSidebar('/work')
    expect(recentLinks()).toEqual([['release:v9 · Secret crew', '/insights/retrospectives/5/ci'], ['Secret crew', '/teams/12']])
    cleanup()
    seed(['/teams/99', '/insights/retrospectives/8', '/work/41', '/harnesses/codex-cli/skills'].slice(0, 3))
    showSidebar('/repositories')
    expect(recentLinks().map(([label]) => label)).toEqual(['Team #99', 'Campaign #8', 'Work item #41'])
    cleanup(); seed(['/harnesses/codex-cli/skills', '/harnesses/codex-cli/constructor'])
    showSidebar('/repositories')
    expect(recentLinks().map(([label]) => label)).toEqual(['Harnesses › Codex CLI › Skills', 'Harnesses › Codex CLI'])
  })

  it('discards malformed or foreign storage', () => {
    for (const raw of ['not json', '"/work"', '{"0":"/work"}', '[1]', '["/work",null]', '["https://evil.example/work"]', '["//evil.example/work"]',
      '["/\\\\evil.example/work"]', '["\\\\\\\\evil.example"]', '["javascript:alert(1)"]', '["work"]', '["/work\\u0000"]']) {
      localStorage.setItem(KEY, raw)
      expect(recentPaths(), raw).toEqual([])
      expect(stored(), raw).toBeNull()
    }
    seed(['/work', '/agent-mail?tab=team'])
    expect(recentPaths()).toEqual(['/work', '/agent-mail?tab=team'])
  })

  it('survives storage errors', async () => {
    for (const method of ['getItem', 'setItem', 'removeItem'] as const) {
      vi.spyOn(Storage.prototype, method).mockImplementation(() => { throw new Error('denied') })
    }
    expect(() => recordPath('/work', '')).not.toThrow()
    await settle()
    expect(recentPaths()).toEqual([])
    expect(() => markNotFound('/work/1/x')).not.toThrow()
    showSidebar('/work')
    expect(screen.getByRole('navigation', { name: 'Main navigation' })).toBeInTheDocument()
    expect(screen.queryByRole('navigation', { name: 'Recent' })).toBeNull()
  })

  it('hides entries the viewer cannot see', () => {
    const hidden = { label: 'Hidden', href: '/hidden', icon: Settings, visible: () => false }
    navTable.push(hidden)
    try {
      seed(['/hidden/page', '/work', '/hidden'])
      showSidebar('/')
      expect(recentLinks()).toEqual([['Work', '/work']])
    } finally { navTable.splice(navTable.indexOf(hidden), 1) }
    cleanup()
    // A hidden child of a visible section is hidden too, not shown under the section's name.
    const mail = navTable.find((entry) => entry.label === 'Agent Mail')!
    const actors = (mail.children as { label: string; visible?: () => boolean }[]).find((child) => child.label === 'External actors')!
    actors.visible = () => false
    try {
      seed(['/agent-mail/external-actors', '/work', '/agent-mail?tab=team'])
      showSidebar('/')
      expect(recentLinks()).toEqual([['Work', '/work'], ['Agent Mail › Team', '/agent-mail?tab=team']])
    } finally { delete actors.visible }
  })
})

