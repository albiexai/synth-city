import { useId, useLayoutEffect, useRef, useState, type FormEvent } from 'react'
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
import { directorFailure } from './CampaignFinish'

type Team = { id: number; name: string }
type Draft = {
  team: Team
  selectors: string[]
  selector: string
  startedAt: string
  firstDispatchAt?: string
  selectedDispatchAt?: string
  confirmation: string
}

function localMinute(now = new Date()) {
  return new Date(now.getTime() - now.getTimezoneOffset() * 60_000).toISOString().slice(0, 16)
}

export function CampaignStart({ teams, onStarted, onRefresh }: {
  teams: Team[]
  onStarted: (teamId: number) => void
  onRefresh: () => void
}) {
  const { requestToken, clearStoredToken, tokenDialog } = useOperatorTokenFlow('to start a campaign')
  const [selectedId, setSelectedId] = useState<number>()
  const [draft, setDraft] = useState<Draft | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const working = useRef(false)
  const optionsId = useId()
  const selectorHintId = useId()
  const timeHintId = useId()
  const team = teams.find(({ id }) => id === selectedId) ?? teams[0]
  const teamId = team?.id
  const access = useTeamAction('team_director', teamId)
  const latestTeam = useRef(teamId)
  useLayoutEffect(() => { latestTeam.current = teamId }, [teamId])
  const offeredStart = draft?.selector.trim() === draft?.selectors[0] ? draft?.firstDispatchAt : undefined

  async function run(targetId: number, action: (token: DirectorCredential) => Promise<void>, write: boolean) {
    if (working.current || !access.isAllowed() || latestTeam.current !== targetId) return
    working.current = true
    setError(null)
    setBusy(true)
    let token: DirectorCredential | null = null
    try {
      token = await requestToken()
      if (token && access.isAllowed() && latestTeam.current === targetId) await action(token)
    } catch (cause) {
      if (cause instanceof ApiHttpError && cause.status === 409 && cause.message === 'campaign_already_active') {
        setDraft(null)
        setError('This team already has a live or finishing campaign.')
        onRefresh()
      } else {
        setError(directorFailure(cause, { write, action: 'Start', retry: 'starting', clearStoredToken, onRefresh, credential: token }))
      }
    } finally {
      working.current = false
      setBusy(false)
    }
  }

  function open(target: Team) {
    void run(target.id, async (token) => {
      const { selectors, first_dispatch } = await apiClient<{
        selectors: string[]
        first_dispatch?: { started_at: string; source: 'dispatch_audit' | 'work_item' }
      }>(`agent-teams/${target.id}/campaign/start`, {
        headers: operatorHeaders(token),
      })
      if (access.isAllowed() && latestTeam.current === target.id) {
        setDraft({ team: target, selectors, selector: selectors.length === 1 ? selectors[0] : '',
          startedAt: localMinute(), firstDispatchAt: first_dispatch?.started_at, confirmation: '' })
      }
    }, false)
  }

  function submit(event: FormEvent, request: Draft) {
    event.preventDefault()
    if (request.confirmation !== 'START') return
    const started = new Date(request.selectedDispatchAt ?? request.startedAt)
    if (!Number.isFinite(started.getTime()) || started.getTime() > Date.now()) {
      setError('Enter a start time at or before now.')
      return
    }
    void run(request.team.id, async (token) => {
      await apiClient(`agent-teams/${request.team.id}/campaign`, {
        method: 'POST',
        headers: operatorHeaders(token),
        body: JSON.stringify({ selector: request.selector.trim(), started_at: request.selectedDispatchAt ?? started.toISOString(),
          confirm: request.confirmation }),
      })
      setDraft(null)
      onStarted(request.team.id)
    }, true)
  }

  return (
    <>
      {team && (
        <div className="flex flex-wrap items-end gap-3">
          {teams.length > 1 && (
            <label className="grid gap-1 text-sm">
              Team to start
              <select className="h-9 max-w-64 rounded-md border bg-background px-2" value={team.id} disabled={busy}
                onChange={(event) => setSelectedId(Number(event.target.value))}>
                {teams.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
              </select>
            </label>
          )}
          <Button variant="outline" type="button" onClick={() => open(team)} disabled={busy} {...access.aria}>Start a campaign</Button>
        </div>
      )}
      {team && <ReadOnlyNotice id={access.id} reason={access.reason} addSelfPresetId={access.addSelfPresetId} />}
      {error && !draft && <p role="alert" className="text-sm wrap-anywhere">{error}</p>}
      <Dialog open={draft !== null && access.allowed && draft.team.id === teamId} onOpenChange={(open) => { if (!open && !busy) setDraft(null) }}>
        {draft && (
          <DialogContent className={MODAL_SIZES.SM}>
            <DialogHeader>
              <DialogTitle>Start a campaign</DialogTitle>
              <DialogDescription>Start recording for {draft.team.name} from the time you choose.</DialogDescription>
            </DialogHeader>
            <form className="space-y-3" onSubmit={(event) => submit(event, draft)}>
              <div className="grid gap-1 text-sm">
                <label className="grid gap-1">
                  GitHub selector
                  <Input required value={draft.selector} list={optionsId} placeholder="milestone:title or label:name"
                    aria-describedby={selectorHintId}
                    onChange={(event) => setDraft({ ...draft, selector: event.target.value })} />
                </label>
                <datalist id={optionsId}>{draft.selectors.map((selector) => <option key={selector} value={selector} />)}</datalist>
                <p id={selectorHintId} className="text-muted-foreground">Add <code>-label:name</code> after the selector to exclude a label.</p>
              </div>
              <div className="grid gap-1 text-sm">
                <label className="grid gap-1">
                  Start time (local)
                  <Input required type="datetime-local" max={localMinute()} value={draft.startedAt}
                    aria-describedby={timeHintId}
                    onChange={(event) => setDraft({ ...draft, startedAt: event.target.value, selectedDispatchAt: undefined })} />
                </label>
                <p id={timeHintId} className="text-muted-foreground">
                  Set this to when the team started work; you can choose a time in the past.
                </p>
                {offeredStart && (
                  <div>
                    <Button type="button" variant="outline" size="sm" disabled={busy}
                      onClick={() => setDraft({
                        ...draft, startedAt: localMinute(new Date(offeredStart)), selectedDispatchAt: offeredStart,
                      })}>Use the team's first dispatch</Button>
                  </div>
                )}
              </div>
              <label className="grid gap-1 text-sm">
                Type START to confirm
                <Input autoComplete="off" value={draft.confirmation}
                  onChange={(event) => setDraft({ ...draft, confirmation: event.target.value })} />
              </label>
              {error && <p role="alert" className="text-sm wrap-anywhere">{error}</p>}
              <DialogFooter>
                <Button type="button" variant="outline" disabled={busy} onClick={() => setDraft(null)}>Cancel</Button>
                <Button type="submit" disabled={busy || draft.confirmation !== 'START'}>Start campaign</Button>
              </DialogFooter>
            </form>
          </DialogContent>
        )}
      </Dialog>
      {access.allowed && tokenDialog}
    </>
  )
}
