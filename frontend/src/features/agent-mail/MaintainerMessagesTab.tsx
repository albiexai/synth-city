import { useEffect, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { fetchMaintainerMessages, type MaintainerMessagePage } from './api'
import { formatDateTime } from './utils'

export function MaintainerMessagesTab() {
  const [before, setBefore] = useState<number>()
  const [refresh, setRefresh] = useState(0)
  const [page, setPage] = useState<MaintainerMessagePage | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const request = new AbortController()
    setPage(null)
    setError(null)
    void fetchMaintainerMessages(before, request.signal).then(result => {
      if (!request.signal.aborted) setPage(result)
    }).catch(reason => {
      if (!request.signal.aborted) setError(reason instanceof Error ? reason.message : 'Failed to load messages')
    })
    return () => request.abort()
  }, [before, refresh])

  return (
    <section aria-label="Maintainer messages" className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <p className="text-sm text-muted-foreground">Read-only messages between Supervisors and the maintainer.</p>
        <Button variant="outline" size="sm" onClick={() => { setBefore(undefined); setRefresh(value => value + 1) }}>
          Refresh
        </Button>
      </div>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {!page && !error && <p role="status" className="text-sm text-muted-foreground">Loading messages…</p>}
      {page?.messages.length === 0 && <p className="text-sm text-muted-foreground">No maintainer messages.</p>}
      {page?.messages.map(message => (
        <article key={message.id} className="space-y-2 rounded-lg border p-3">
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <span className="min-w-0 wrap-anywhere font-medium">{message.team_name}</span>
            <span className="min-w-0 wrap-anywhere text-muted-foreground">{message.direction === 'to_supervisor'
              ? `${message.maintainer_name} → Supervisor` : `Supervisor → ${message.maintainer_name}`}</span>
            <Badge variant="outline">{message.read_at ? 'Read' : 'Unread'}</Badge>
            {message.urgent && <Badge variant="secondary">Urgent</Badge>}
            <time className="ml-auto text-xs text-muted-foreground" dateTime={message.created_at}>
              {formatDateTime(message.created_at)}
            </time>
          </div>
          <p className="whitespace-pre-wrap wrap-break-word text-sm">{message.text}</p>
        </article>
      ))}
      {page?.next_before != null && (
        <Button variant="outline" size="sm" onClick={() => setBefore(page.next_before ?? undefined)}>Older messages</Button>
      )}
    </section>
  )
}
