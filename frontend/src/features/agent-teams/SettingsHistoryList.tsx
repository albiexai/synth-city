import type { ReactNode } from 'react'
import { formatServerTime } from '@/lib/serverTime'
import type { ScopeSettingsHistoryEntry } from '@/types/agentTeams'
import type { HistoryState } from './useDialogHistoryAndSave'

type HistoryListProps<Entry> = {
  entries: Entry[]
  entryId: (entry: Entry) => number
  renderEntry: (entry: Entry, index: number) => ReactNode
  heading?: string | null
  state?: HistoryState
  emptyMessage?: string
  children?: ReactNode
}

export function SettingsHistoryList<Entry>({
  entries,
  entryId,
  renderEntry,
  heading = 'History',
  state = 'ready',
  emptyMessage = 'No changes recorded yet.',
  children,
}: HistoryListProps<Entry>) {
  return (
    <section aria-label={heading ?? undefined} className="space-y-2">
      {heading && <h4 className="text-sm font-semibold">{heading}</h4>}
      {state === 'ready' && entries.length === 0 && <p className="text-sm text-muted-foreground">{emptyMessage}</p>}
      {state === 'failed' && <p className="text-sm text-muted-foreground">The history is not available.</p>}
      <ul className="space-y-2 text-sm">
        {entries.map((entry, index) => (
          <li key={entryId(entry)} className="rounded-md border p-2">
            {renderEntry(entry, index)}
          </li>
        ))}
      </ul>
      {children}
    </section>
  )
}

export function SettingsChangeHistoryList({
  labels,
  formatValue,
  ...list
}: Omit<HistoryListProps<ScopeSettingsHistoryEntry>, 'entryId' | 'renderEntry'> & {
  labels: Record<string, string>
  formatValue: (field: string, value: unknown) => string
}) {
  const label = (field: string) => Object.hasOwn(labels, field) ? labels[field] : field
  return (
    <SettingsHistoryList
      {...list}
      entryId={(entry) => entry.event_id}
      renderEntry={(entry) => {
        const redacted = new Set(entry.redacted_fields)
        return (
          <>
            <p className="text-xs text-muted-foreground">{formatServerTime(entry.occurred_at)} · {entry.actor_reference ?? entry.actor_kind}</p>
            {Object.entries(entry.changes).filter(([field]) => !redacted.has(field)).map(([field, change]) => (
              <p key={field}>{label(field)}: {formatValue(field, change.before)} → {formatValue(field, change.after)}</p>
            ))}
            {[...redacted].map((field) => <p key={field}>{label(field)}: changed, value hidden</p>)}
            {entry.reason && <p className="break-words text-muted-foreground">{entry.reason}</p>}
          </>
        )
      }}
    />
  )
}
