import { harnesses } from '@/features/factory/filterHelpers'
import { nameOf } from '@/features/factory/RetrospectivesList'
import { surfaceInfo, surfaceName } from '@/features/harnesses/surfaceCatalog'
import { surfaceRegistry, type NativeSurface } from '@/features/native-settings/surfaceRegistry'
import type { AgentTeamPreset } from '@/types/agentTeams'
import type { CampaignRow, WorkProjection } from '@/types/factory'
import type { AgentProviderId } from '@/types/providers'
import { SWITCHER_EXCLUDED_ROUTES, flattenNav, type NavViewer } from './navTable'
import { recentLabel } from './recentPages'

export type SwitcherGroup = 'Recent' | 'Pages' | 'Teams' | 'Members' | 'Campaigns' | 'Work items'
export const GROUP_ORDER: SwitcherGroup[] = ['Recent', 'Pages', 'Teams', 'Members', 'Campaigns', 'Work items']
export const GROUP_LIMIT = 6
/** The sidebar's "Go to…" button opens the switcher with this window event. */
export const OPEN_SWITCHER_EVENT = 'albiex-synth-city:open-switcher'

/** ⌘K on macOS, Ctrl+K elsewhere. */
export function isMacPlatform(): boolean {
  const nav = navigator as Navigator & { userAgentData?: { platform?: string } }
  return /mac/i.test(nav.userAgentData?.platform ?? nav.platform ?? '')
}

export const openSwitcher = () => window.dispatchEvent(new Event(OPEN_SWITCHER_EVENT))

export type SwitcherEntry = { id: string; group: SwitcherGroup; label: string; detail?: string; href: string; top?: boolean }

const visibleHrefs = (viewer: NavViewer) => new Set(flattenNav(viewer).map((item) => item.href))

/** The pages: the nav's fixed pages and children (with switcher-only ones), and each harness's pages, from the surface
 * registry alone (no catalog read). A harness page that turns out unavailable shows its own message. */
export function pageEntries(viewer: NavViewer, providers: AgentProviderId[]): SwitcherEntry[] {
  // A route the switcher leaves out (a redirect alias such as /insights) is never offered; its targets are.
  const excluded = new Set(SWITCHER_EXCLUDED_ROUTES.map(({ route }) => route))
  const pages: SwitcherEntry[] = flattenNav(viewer).filter((item) => !excluded.has(item.href.split('?')[0])).map((item) => ({
    id: `page:${item.href}`, group: 'Pages', label: item.path.join(' › '), href: item.href, top: item.path.length === 1,
  }))
  if (!visibleHrefs(viewer).has('/harnesses')) return pages
  for (const id of providers) {
    if (!Object.hasOwn(harnesses, id)) continue
    const harness = harnesses[id as keyof typeof harnesses]
    pages.push({ id: `page:/harnesses/${id}`, group: 'Pages', label: `Harnesses › ${harness}`, href: `/harnesses/${id}` })
    for (const surface of Object.keys(surfaceInfo) as NativeSurface[]) {
      if (!surfaceRegistry[id]?.[surface]) continue
      const name = surfaceName(id, surface)
      if (name) pages.push({ id: `page:/harnesses/${id}/${surface}`, group: 'Pages', label: `Harnesses › ${harness} › ${name}`, href: `/harnesses/${id}/${surface}` })
    }
  }
  return pages
}

/** Teams (two with one name show their ids) and their members, each member under its team's page. */
export function teamEntries(viewer: NavViewer, presets: AgentTeamPreset[]): SwitcherEntry[] {
  if (!visibleHrefs(viewer).has('/teams')) return []
  const count = new Map<string, number>()
  for (const preset of presets) count.set(preset.name, (count.get(preset.name) ?? 0) + 1)
  return presets.flatMap((preset) => {
    const team = count.get(preset.name)! > 1 ? `${preset.name} #${preset.id}` : preset.name
    return [
      { id: `team:${preset.id}`, group: 'Teams' as const, label: team, href: `/teams/${preset.id}` },
      ...preset.slots.map((slot, index) => ({
        id: `member:${preset.id}:${index}`, group: 'Members' as const, label: slot.display_name, detail: team, href: `/teams/${preset.id}`,
      })),
    ]
  })
}

export function campaignEntries(viewer: NavViewer, rows: CampaignRow[]): SwitcherEntry[] {
  if (!visibleHrefs(viewer).has('/insights/retrospectives')) return []
  return rows.map((row) => ({
    id: `campaign:${row.id}`, group: 'Campaigns', label: `#${row.id} ${nameOf(row.selector).name}`, detail: row.team?.name,
    href: `/insights/retrospectives/${row.id}`,
  }))
}

export function workEntries(viewer: NavViewer, rows: WorkProjection[]): SwitcherEntry[] {
  if (!visibleHrefs(viewer).has('/work')) return []
  return rows.map((row) => ({
    id: `work:${row.item.id}`, group: 'Work items', label: `#${row.item.issue_number} ${row.item.issue_title}`,
    detail: row.repository.display_name, href: `/work/${row.item.id}`,
  }))
}

export function recentEntries(viewer: NavViewer, paths: string[]): SwitcherEntry[] {
  return paths.flatMap((path) => {
    const label = recentLabel(path, viewer)
    return label ? [{ id: `recent:${path}`, group: 'Recent' as const, label, href: path }] : []
  })
}

const wordsOf = (text: string) => text.toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean)

/** Every typed word prefix-matches a word of the label path or name; a number matches by substring. */
export function matches(entry: SwitcherEntry, query: string): boolean {
  const typed = wordsOf(query)
  if (!typed.length) return false
  const text = `${entry.label} ${entry.detail ?? ''}`
  const words = wordsOf(text)
  const flat = text.toLowerCase()
  return typed.every((word) => /^\d+$/.test(word) ? flat.includes(word) : words.some((candidate) => candidate.startsWith(word)))
}

/** The issue number a query names, such as "#2082" or "2082": a positive number only (issue numbers start at 1). */
export function issueNumberOf(query: string): number | null {
  const match = /^#?(\d{1,9})$/.exec(query.trim())
  return match && Number(match[1]) > 0 ? Number(match[1]) : null
}

/** The groups in order, at most six entries each, empty groups left out. With no query: Recent, then top-level pages. */
export function groupResults(query: string, entries: SwitcherEntry[]): { group: SwitcherGroup; entries: SwitcherEntry[] }[] {
  const empty = !query.trim()
  const chosen = empty ? entries.filter((entry) => entry.group === 'Recent' || (entry.group === 'Pages' && entry.top)) : entries.filter((entry) => entry.group !== 'Recent' && matches(entry, query))
  const seen = new Set<string>()
  return GROUP_ORDER.map((group) => ({
    group,
    entries: chosen.filter((entry) => entry.group === group && !seen.has(entry.id) && (seen.add(entry.id), true)).slice(0, GROUP_LIMIT),
  })).filter((section) => section.entries.length > 0)
}
