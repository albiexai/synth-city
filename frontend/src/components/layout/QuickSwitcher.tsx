import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { apiClient } from '@/lib/api'
import { MODAL_SIZES } from '@/lib/constants'
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { useOptionalProviderContext } from '@/contexts/ProviderContext'
import { fetchAgentTeamPresets } from '@/features/agent-teams/api'
import { usePermissions } from '@/features/auth/usePermissions'
import type { AgentTeamPreset } from '@/types/agentTeams'
import type { CampaignListResponse, CampaignRow, WorkListResponse, WorkProjection } from '@/types/factory'
import type { NavViewer } from './navTable'
import { recentPaths } from './recentPages'
import {
  OPEN_SWITCHER_EVENT, campaignEntries, isMacPlatform, groupResults, issueNumberOf, pageEntries, recentEntries, teamEntries, workEntries,
} from './quickSwitcherSearch'

const REUSE_MS = 60_000
const ISSUE_DEBOUNCE_MS = 200

type Loaded<T> = { state: 'idle' | 'loading' | 'ready' | 'error'; data: T | null; at: number }
const idle = <T,>(): Loaded<T> => ({ state: 'idle', data: null, at: 0 })

/** Reads made on the first open, reused for a minute. A failed read leaves its group out. */
function useSwitcherData(open: boolean) {
  const [teams, setTeams] = useState<Loaded<AgentTeamPreset[]>>(idle)
  const [campaigns, setCampaigns] = useState<Loaded<CampaignRow[]>>(idle)
  const [work, setWork] = useState<Loaded<WorkProjection[]>>(idle)
  useEffect(() => {
    if (!open) return
    const now = Date.now()
    const load = <T,>(current: Loaded<T>, set: (value: Loaded<T>) => void, read: () => Promise<T>) => {
      if (current.state === 'loading' || (current.state !== 'idle' && now - current.at < REUSE_MS)) return
      set({ ...current, state: 'loading' })
      read().then((data) => set({ state: 'ready', data, at: Date.now() }), () => set({ state: 'error', data: null, at: Date.now() }))
    }
    load(teams, setTeams, () => fetchAgentTeamPresets().then((response) => response.presets))
    load(campaigns, setCampaigns, () => apiClient<CampaignListResponse>('factory/campaigns?status=all&limit=50').then((response) => response.campaigns))
    load(work, setWork, () => apiClient<WorkListResponse>('factory/work-items?limit=100').then((response) => response.items))
    // Only an open starts a read; the states it sets must not start another.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open])
  return { teams, campaigns, work }
}

/** Work items by issue number, for a query such as "#2082", after a short pause in typing. Like the other reads, a
 * result (or a failure) is reused for a minute and read again after that. */
function useIssueNumberRead(query: string, open: boolean) {
  const [byNumber, setByNumber] = useState<Record<number, Loaded<WorkProjection[]>>>({})
  const number = open ? issueNumberOf(query) : null
  useEffect(() => {
    if (number === null) return
    const cached = byNumber[number]
    if (cached && (cached.state === 'loading' || Date.now() - cached.at < REUSE_MS)) return
    const timer = setTimeout(() => {
      setByNumber((current) => ({ ...current, [number]: { state: 'loading', data: null, at: Date.now() } }))
      apiClient<WorkListResponse>(`factory/work-items?issue_number=${number}&limit=6`).then(
        (response) => setByNumber((current) => ({ ...current, [number]: { state: 'ready', data: response.items, at: Date.now() } })),
        () => setByNumber((current) => ({ ...current, [number]: { state: 'error', data: null, at: Date.now() } })),
      )
    }, ISSUE_DEBOUNCE_MS)
    return () => clearTimeout(timer)
    // Each query (and each open) checks again whether the number's result is older than a minute.
  }, [number, byNumber, query])
  return number === null ? null : byNumber[number] ?? { state: 'loading' as const, data: null, at: 0 }
}

/** The quick switcher: a dialog to type a few letters of a page, team, member, campaign or work item, and go there. */
export function QuickSwitcher() {
  const navigate = useNavigate()
  const { role } = usePermissions()
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [active, setActive] = useState(0)
  const opener = useRef<HTMLElement | null>(null)
  const field = useRef<HTMLInputElement | null>(null)
  const [mac] = useState(isMacPlatform) // decided once per mount
  const providerList = useOptionalProviderContext()?.providers
  const providerIds = useMemo(() => (providerList ?? []).map((provider) => provider.id), [providerList])

  const show = useCallback((next: boolean) => {
    if (next) {
      opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
      setQuery('')
      setActive(0)
    }
    setOpen(next)
  }, [])

  useEffect(() => {
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key.toLowerCase() !== 'k' || event.altKey || event.shiftKey) return
      if (mac ? !event.metaKey || event.ctrlKey : !event.ctrlKey || event.metaKey) return
      if (event.isComposing) return
      // A terminal keeps Ctrl+K: the shell deletes to the end of the line.
      if (event.target instanceof Element && event.target.closest('.xterm')) return
      if (!open && document.querySelector('[role="dialog"],[role="alertdialog"]')) return
      event.preventDefault()
      show(!open)
    }
    const onOpen = () => show(true)
    document.addEventListener('keydown', onKey)
    window.addEventListener(OPEN_SWITCHER_EVENT, onOpen)
    return () => { document.removeEventListener('keydown', onKey); window.removeEventListener(OPEN_SWITCHER_EVENT, onOpen) }
  }, [mac, open, show])

  const { teams, campaigns, work } = useSwitcherData(open)
  const byIssue = useIssueNumberRead(query, open)
  const sections = useMemo(() => {
    const viewer: NavViewer = { role }
    const issueItems = byIssue?.data ?? []
    const workRows = [...issueItems, ...(work.data ?? []).filter((row) => !issueItems.some((item) => item.item.id === row.item.id))]
    return groupResults(query, [
      ...recentEntries(viewer, open ? recentPaths() : []),
      ...pageEntries(viewer, providerIds),
      ...teamEntries(viewer, teams.data ?? []),
      ...campaignEntries(viewer, campaigns.data ?? []),
      ...workEntries(viewer, workRows),
    ])
  }, [role, query, open, providerIds, teams.data, campaigns.data, work.data, byIssue])
  const options = sections.flatMap((section) => section.entries)
  // The position of each section's first option in the flat list.
  const starts = sections.map((_, at) => sections.slice(0, at).reduce((total, section) => total + section.entries.length, 0))
  const loading = query.trim() !== '' && [teams, campaigns, work, ...(byIssue ? [byIssue] : [])].some((read) => read.state === 'loading')
  const current = Math.min(active, Math.max(options.length - 1, 0))
  const optionId = (index: number) => `quick-switcher-option-${index}`

  useEffect(() => {
    document.getElementById(optionId(current))?.scrollIntoView?.({ block: 'nearest' })
  }, [current])

  const go = (index: number) => {
    const option = options[index]
    if (!option) return
    setOpen(false)
    navigate(option.href)
  }
  const onFieldKey = (event: KeyboardEvent<HTMLInputElement>) => {
    const last = options.length - 1
    const moves: Record<string, number> = { ArrowDown: Math.min(current + 1, last), ArrowUp: Math.max(current - 1, 0), Home: 0, End: last }
    if (event.key in moves && options.length) { event.preventDefault(); setActive(moves[event.key]) }
    else if (event.key === 'Enter') { event.preventDefault(); go(current) }
  }

  return <Dialog open={open} onOpenChange={show}>
    <DialogContent
      // #2286: the width comes from the shared modal sizes. The switcher's own height and overflow classes come after it, so they win.
      className={`${MODAL_SIZES.SM} top-[8vh] flex max-h-[70vh] translate-y-0 flex-col gap-0 overflow-hidden p-0 data-[state=closed]:slide-out-to-top-2 data-[state=open]:slide-in-from-top-2`}
      onOpenAutoFocus={(event) => { event.preventDefault(); field.current?.focus() }}
      onCloseAutoFocus={(event) => { event.preventDefault(); opener.current?.focus() }}
      // Escape closes the switcher only: the Live sessions page exits fullscreen on a document-level Escape.
      onEscapeKeyDown={(event) => event.stopPropagation()}
      aria-describedby={undefined}
    >
      <DialogTitle className="sr-only">Go to</DialogTitle>
      <input
        ref={field}
        role="combobox"
        aria-expanded="true"
        aria-controls="quick-switcher-list"
        aria-activedescendant={options.length ? optionId(current) : undefined}
        aria-autocomplete="list"
        aria-label="Go to"
        placeholder="Go to a page, team, member, campaign or work item…"
        value={query}
        onChange={(event) => { setQuery(event.target.value); setActive(0) }}
        onKeyDown={onFieldKey}
        className="w-full border-b bg-transparent px-4 py-3 pr-10 text-sm outline-hidden placeholder:text-muted-foreground"
      />
      <div id="quick-switcher-list" role="listbox" aria-label="Results" className="min-h-0 flex-1 overflow-y-auto p-2">
        {sections.map((section, sectionAt) => <div key={section.group} role="group" aria-labelledby={`quick-switcher-group-${section.group}`}>
          <div id={`quick-switcher-group-${section.group}`} role="presentation" className="px-2 pb-1 pt-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">{section.group}</div>
          {section.entries.map((entry, entryAt) => {
            const at = starts[sectionAt] + entryAt
            return <div key={entry.id} id={optionId(at)} role="option" aria-selected={at === current}
              onMouseMove={() => setActive(at)} onClick={() => go(at)}
              className={cn('flex cursor-pointer items-center gap-2 rounded px-2 py-1.5 text-sm', at === current ? 'bg-accent text-accent-foreground' : 'text-foreground')}>
              <span className="min-w-0 flex-1 truncate">{entry.label}</span>
              {entry.detail && <span className="shrink-0 truncate text-xs text-muted-foreground">{entry.detail}</span>}
            </div>
          })}
        </div>)}
      </div>
      <p role="status" className="border-t px-4 py-2 text-xs text-muted-foreground">{loading ? 'Loading…' : options.length ? '' : 'No results'}</p>
    </DialogContent>
  </Dialog>
}
