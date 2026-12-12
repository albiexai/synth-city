import { useRef, useState, type FormEvent } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { operatorHeaders } from '@/features/agent-teams/api'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import { ApiHttpError, apiClient } from '@/lib/api'
import type { DirectorCredential } from '@/lib/authHeaders'
import { MODAL_SIZES } from '@/lib/constants'
import { supersedeCampaignReads } from '../../reads'
import { formatServerTime } from '@/lib/serverTime'
import { directorFailure, type CampaignAction } from './CampaignFinish'

function localMinute(now = new Date()) {
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

/**
 * #1637 part A: the Director moves the start of the team's active campaign. The request carries the start that this view
 * showed (``startedAt``), so the server refuses it when the start changed meanwhile (campaign_start_changed).
 * ``onChanged`` reads the campaign again, after a change and on Reload.
 */
export function CampaignAdjustStart({ teamId, startedAt, onChanged, action }: {
  teamId: number; startedAt: string; onChanged: () => void; action?: CampaignAction;
}) {
  const localAccess = useTeamAction('team_director', teamId)
  const access = action ?? localAccess
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow('to adjust the start of a campaign')
  const [open, setOpen] = useState(false)
  const [value, setValue] = useState('')
  const [error, setError] = useState<string | null>(null)
  const [stale, setStale] = useState(false)
  const [busy, setBusy] = useState(false)
  const working = useRef(false)

  function show() {
    if (!access.isAllowed()) return
    setValue(localMinute())
    setError(null)
    setStale(false)
    setOpen(true)
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (working.current || !access.isAllowed()) return
    const started = new Date(value)
    if (!Number.isFinite(started.getTime()) || started.getTime() > Date.now()) {
      setError('Enter a start time at or before now.')
      return
    }
    working.current = true
    setError(null)
    setBusy(true)
    let token: DirectorCredential | null = null
    try {
      token = await requestToken()
      if (!token || !access.isAllowed()) return
      await apiClient(`agent-teams/${teamId}/campaign/start`, {
        method: 'PATCH',
        headers: operatorHeaders(token),
        body: JSON.stringify({ started_at: started.toISOString(), expected_started_at: startedAt }),
      })
      setOpen(false)
      onChanged()
    } catch (cause) {
      if (cause instanceof ApiHttpError && cause.status === 409 && cause.message === 'campaign_start_changed') {
        supersedeCampaignReads() // a read that began before this refusal may hold the old start
        setStale(true)
        setError('The start changed since this page loaded. Reload to see the current start.')
      } else {
        setError(directorFailure(cause, { write: true, action: 'Adjust start', retry: 'adjusting', clearStoredToken, onRefresh: onChanged, credential: token }))
      }
    } finally {
      working.current = false
      setBusy(false)
    }
  }

  return (
    <>
      <Button variant="outline" size="sm" className="min-h-11" type="button" onClick={show} {...access.aria}>Adjust start</Button>
      {!action && <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />}
      <Dialog open={open && access.allowed} onOpenChange={(next) => { if (!next && !busy) setOpen(false) }}>
        <DialogContent className={MODAL_SIZES.SM}>
          <DialogHeader>
            <DialogTitle>Adjust the start of this campaign</DialogTitle>
            <DialogDescription>
              Current start: {formatServerTime(startedAt, { dateStyle: 'medium', timeStyle: 'short' })}. Set the new start to when the
              team began work. A start in the past is allowed, and the measures count again from it.
            </DialogDescription>
          </DialogHeader>
          <form noValidate className="space-y-3" onSubmit={(event) => void submit(event)}>
            <label className="grid gap-1 text-sm">
              New start (local)
              <Input required type="datetime-local" max={localMinute()} value={value} onChange={(event) => setValue(event.target.value)} />
            </label>
            {error && <p role="alert" className="text-sm wrap-anywhere">{error}</p>}
            <DialogFooter>
              <Button type="button" variant="outline" disabled={busy} onClick={() => setOpen(false)}>Cancel</Button>
              {stale
                ? <Button type="button" onClick={() => { setOpen(false); supersedeCampaignReads(); onChanged() }}>Reload</Button>
                : <Button type="submit" disabled={busy}>Move the start</Button>}
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
      {access.allowed && tokenDialog}
    </>
  )
}
