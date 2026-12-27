import { useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { cn } from '@/lib/utils'
import type { InstallationSettings, SettingRow } from '../types'

const SOURCES = { default: 'default', dotenv: 'backend/.env', environment: 'environment', unknown: 'unknown' } as const

function ValueCell({ row }: { row: SettingRow }) {
  if (row.secret) {
    return <span className={cn('inline-flex w-fit rounded border px-2 py-0.5 text-xs font-semibold', row.is_set ? 'border-success text-success' : 'border-border bg-muted text-foreground')}>{row.is_set ? 'Set' : 'Not set'}</span>
  }
  return <span className="break-all font-mono text-xs">{row.value ?? '(none)'}</span>
}

function Note({ row }: { row: SettingRow }) {
  if (row.restart_needed) {
    return (
      <span className="inline-block rounded border border-warning/60 bg-warning/20 px-2 py-0.5 text-xs font-semibold text-foreground">
        {row.secret ? 'Restart needed: backend/.env changed (value not shown)' : `Restart needed: backend/.env now says ${row.pending_value ?? '(none)'}`}
      </span>
    )
  }
  if (row.no_longer_used) return <span className="text-xs text-muted-foreground">No longer used. You can remove it.</span>
  if (row.forced_by) return <span className="text-xs text-muted-foreground">Forced to true by {row.forced_by}</span>
  return row.secret ? <span className="text-xs text-muted-foreground">Secret: only whether it is set</span> : null
}

function CopyEnvLine({ row }: { row: SettingRow }) {
  const [showLine, setShowLine] = useState(false)
  const field = useRef<HTMLTextAreaElement>(null)
  const line = row.secret ? `${row.env_name}=` : row.env_line

  useEffect(() => {
    if (showLine) {
      field.current?.focus()
      field.current?.select()
    }
  }, [showLine])

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(line)
      setShowLine(false)
      toast.success('Copied the .env line.')
    } catch {
      setShowLine(true)
      toast.error('Clipboard unavailable. Select the .env line to copy it.')
    }
  }

  return (
    <div className="space-y-2">
      <Button
        type="button"
        size="sm"
        variant="outline"
        className="max-w-full whitespace-normal text-left"
        aria-label={`Copy .env line for ${row.env_name}${row.secret ? ' (secret value omitted)' : ''}`}
        title={row.secret ? 'The secret value is left out.' : undefined}
        onClick={copy}
      >
        Copy .env line
      </Button>
      {showLine && (
        <Textarea ref={field} readOnly rows={2} value={line} aria-label={`${row.env_name} .env line`}
          className="min-h-0 wrap-anywhere font-mono text-xs" />
      )}
    </div>
  )
}

export function SettingsInForce({ settings }: { settings: InstallationSettings }) {
  const [filter, setFilter] = useState('')
  const needle = filter.trim().toLowerCase()
  const rows = settings.rows.filter(row => row.name.includes(needle))
  return (
    <div className="space-y-4">
      <p className="text-muted-foreground">What the controller is running with right now. Read-only: change values in backend/.env, then restart.</p>
      {settings.dotenv === 'unreadable' && (
        <p role="status" className="rounded-md border border-warning/50 bg-warning/15 p-3 text-sm">backend/.env could not be read, so the source of each value and the changes waiting for a restart are not shown.</p>
      )}
      {settings.dotenv === 'invalid' && (
        <p role="status" className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm">
          backend/.env has values the controller would refuse: <span className="break-all font-mono">{settings.invalid_fields.join(', ')}</span>.
          A restart would fail until they are fixed, so no restart changes are shown. The values are not shown here.
        </p>
      )}
      <div className="flex flex-wrap items-end gap-3">
        <div className="space-y-1">
          <Label htmlFor="settings-filter">Filter</Label>
          <Input id="settings-filter" className="w-full sm:w-64" placeholder="Setting name" value={filter} onChange={event => setFilter(event.target.value)} />
        </div>
        {settings.restart_needed > 0 && (
          <span className="rounded border border-warning/60 bg-warning/20 px-2 py-1 text-xs font-semibold text-foreground">
            {settings.restart_needed} {settings.restart_needed === 1 ? 'change needs' : 'changes need'} a restart
          </span>
        )}
      </div>
      <div role="table" aria-label="Settings in force" className="rounded-lg border bg-card">
        <div role="row" className="hidden grid-cols-[minmax(0,2fr)_minmax(0,1.5fr)_minmax(0,1fr)_minmax(0,2fr)_minmax(0,1.5fr)] gap-3 border-b p-3 text-xs font-semibold md:grid">
          <span role="columnheader">Setting</span><span role="columnheader">Value</span><span role="columnheader">Source</span><span role="columnheader">Note</span><span role="columnheader">Action</span>
        </div>
        {rows.map(row => (
          <div key={row.name} role="row" className="grid gap-1 border-t p-3 first:border-t-0 md:grid-cols-[minmax(0,2fr)_minmax(0,1.5fr)_minmax(0,1fr)_minmax(0,2fr)_minmax(0,1.5fr)] md:items-start md:gap-3 md:[&:nth-child(2)]:border-t-0">
            <span role="cell" className="break-all font-mono text-xs">{row.name}</span>
            <span role="cell"><ValueCell row={row} /></span>
            <span role="cell" className="text-sm text-muted-foreground">{SOURCES[row.source]}</span>
            <span role="cell"><Note row={row} /></span>
            <div role="cell" className="min-w-0">{!row.no_longer_used && <CopyEnvLine row={row} />}</div>
          </div>
        ))}
        {rows.length === 0 && <p className="p-3 text-sm text-muted-foreground">No setting matches that name.</p>}
      </div>
      <p className="text-xs text-muted-foreground">Showing {rows.length} of {settings.rows.length} settings. Secrets are never displayed, only whether they are set.</p>
    </div>
  )
}
