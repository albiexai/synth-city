import { useEffect, useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
import { listSupervisorSessions, stopSupervisor } from '@/features/supervisor/api'
import type { SupervisorSession } from '@/features/supervisor/types'
import { UserAvatar } from '@/features/users/AccountPreview'
import { failureMessage, refusalCode } from '@/features/users/api'
import type { DirectorCredential } from '@/lib/authHeaders'
import { MODAL_SIZES } from '@/lib/constants'
import { cn } from '@/lib/utils'
import type { TeamDirector } from '@/types/users'
import { ReadOnlyNotice } from './ReadOnlyNotice'
import { useTeamAction } from './teamActionPermissions'
import { addTeamDirector, removeTeamDirector } from './directorsApi'
import { directorActorLabel, directorDate, type DirectorRead } from './useTeamDirectors'

interface TeamDirectorsPanelProps {
  presetId: number
  read: DirectorRead
  withOperatorToken<T>(action: (credential: DirectorCredential) => Promise<T>, reason?: string): Promise<T>
}

const listId = 'team-directors-list'
const SUPERVISOR_READ_MS = 5000

/** Their Supervisor that serves only this team, null when there is none, or what is not known. */
type LastTeam = SupervisorSession | null | 'reading' | 'unknown'

async function supervisorOnlyHere(userId: number, presetId: number): Promise<LastTeam> {
  let timer: number | undefined
  try {
    const rows = await Promise.race([listSupervisorSessions(), new Promise<never>((_, reject) => {
      timer = window.setTimeout(() => reject(new Error('timeout')), SUPERVISOR_READ_MS)
    })])
    const active = rows.filter((row) => row.owner_user_id === userId && ['running', 'starting'].includes(row.state))
    if (active.some((row) => !row.serves)) return 'unknown'
    return active.find((row) => row.serves?.length === 1 && row.serves[0] === presetId) ?? null
  } catch {
    return 'unknown'
  } finally {
    window.clearTimeout(timer)
  }
}

const STOP_RESULTS = {
  stopped: 'The Supervisor is stopped.',
  stopping: 'The Supervisor is still stopping. Its page shows when it has stopped.',
  serves: 'The Supervisor now serves another team, so it was not stopped.',
  unproven: 'The Supervisor still runs, or its state is unknown.',
}

/** After the removal, on fresh facts: its owner can have restarted it, or it can serve another team by now. */
async function stopAfterRemoval(actorId: number): Promise<keyof typeof STOP_RESULTS> {
  try {
    const [latest] = (await listSupervisorSessions()).filter((row) => row.actor_id === actorId).sort((a, b) => b.id - a.id)
    let state = latest.state
    if (state === 'running') {
      // Only an empty list says that no team is left. Without a list nothing is known, so it keeps running.
      if (!latest.serves) return 'unproven'
      if (latest.serves.length) return 'serves'
      state = (await stopSupervisor(latest.id)).state
    }
    return state === 'stopped' || state === 'stopping' ? state : 'unproven'
  } catch {
    return 'unproven'
  }
}

export function TeamDirectorsPanel({ presetId, read, withOperatorToken }: TeamDirectorsPanelProps) {
  const { mode, role } = usePermissions()
  const directorPermission = useTeamAction('team_director', presetId)
  const adminPermission = useTeamAction('admin')
  const { me } = useAuthState()
  const { hash, key } = useLocation()
  const section = useRef<HTMLElement>(null)
  const [expansion, setExpansion] = useState<{ locationKey: string; expanded: boolean } | null>(null)
  const [candidate, setCandidate] = useState<number | null>(null)
  const [removing, setRemoving] = useState<TeamDirector | null>(null)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [lastDirector, setLastDirector] = useState(false)
  const [lastTeam, setLastTeam] = useState<LastTeam>(null)
  const lastTeamRead = useRef(0)
  const [removed, setRemoved] = useState<{ name: string; result: keyof typeof STOP_RESULTS } | null>(null)

  useEffect(() => {
    if (hash === '#directors') section.current?.scrollIntoView?.({ block: 'start' })
  }, [hash, key, presetId])

  const directors = read.listing?.directors ?? []
  const assigned = new Set(directors.map(({ user_id }) => user_id))
  const candidates = read.users?.filter((user) => !user.removed_at && !assigned.has(user.id)) ?? []
  const selectedCandidate = candidates.find(({ id }) => id === candidate)
  const canRemove = directorPermission.allowed
  const noticeId = directorPermission.id
  const canAdd = canRemove || role === 'admin'
  const showSelfAdd = mode === 'session' && role === 'admin' && me != null && !assigned.has(me.user_id)
  const collapsible = read.listing !== null && directors.length <= 1
  const expanded = expansion?.locationKey === key ? expansion.expanded : hash === '#directors'
  const collapsed = collapsible && !expanded
  const signedInUserId = mode === 'session' ? me?.user_id : undefined
  const selfRemoval = removing != null && removing.user_id === signedInUserId
  const lonely = typeof lastTeam === 'object' ? lastTeam : null
  // The factory checks it again: only the owner and an admin with a personal sign-in may stop a Supervisor.
  const canStop = selfRemoval || (mode === 'session' && role === 'admin')

  function directorName(director: TeamDirector) {
    const user = read.users?.find(({ id }) => id === director.user_id)
    return user?.github_login ?? director.display_name
  }

  async function mutate(action: (credential: DirectorCredential) => Promise<void>, reason: string) {
    setPending(true)
    setError(null)
    setLastDirector(false)
    try {
      await withOperatorToken(action, reason)
      setCandidate(null)
      setRemoving(null)
      read.refresh()
    } catch (cause) {
      const last = refusalCode(cause) === 'last_team_director'
      setLastDirector(last)
      setError(last ? 'A team needs at least one Director' : failureMessage(cause, 'The Director assignment could not be changed.'))
    } finally {
      setPending(false)
    }
  }

  function add(userId: number) {
    if (!canAdd || pending) return
    void mutate((credential) => {
      if (!adminPermission.isAllowed()) directorPermission.assertAllowed()
      return addTeamDirector(presetId, userId, credential)
    }, 'Add a team Director')
  }

  function openRemoval(director: TeamDirector) {
    if (!canRemove || pending) return
    setError(null)
    setLastDirector(false)
    setRemoving(director)
    setLastTeam('reading')
    const read = ++lastTeamRead.current
    void supervisorOnlyHere(director.user_id, presetId).then((found) => { if (read === lastTeamRead.current) setLastTeam(found) })
  }

  function confirmRemoval(stopActor?: number) {
    if (!removing || !canRemove || pending || lastTeam === 'reading') return
    void mutate(async (credential) => {
      directorPermission.assertAllowed()
      await removeTeamDirector(presetId, removing.user_id, credential)
      if (stopActor !== undefined) setRemoved({ name: directorName(removing), result: await stopAfterRemoval(stopActor) })
    }, 'Remove a team Director')
  }

  function closeRemoval() {
    if (pending) return
    setRemoving(null)
    setError(null)
    setLastDirector(false)
  }

  return (
    <section ref={section} id="directors" aria-labelledby="team-directors-heading"
      className={`scroll-mt-4 space-y-3 rounded-lg border bg-card ${collapsed ? 'px-3 py-1' : 'p-4'}`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex min-w-0 flex-wrap items-baseline gap-2">
          <h3 id="team-directors-heading" className="font-semibold">Directors</h3>
          {collapsed && <span className="break-words text-sm">{directors[0] ? directorName(directors[0]) : 'None assigned'}</span>}
        </div>
        {collapsible && <Button type="button" size="sm" variant="outline" aria-expanded={!collapsed} aria-controls={listId}
          onClick={() => setExpansion({ locationKey: key, expanded: collapsed })}>{collapsed ? 'Manage Directors' : 'Collapse Directors'}</Button>}
      </div>
      {read.error ? <div role="alert" className="space-y-2 text-sm text-destructive">
        <p>{read.error}</p>
        <Button type="button" size="sm" variant="outline" onClick={read.refresh}>Try again</Button>
      </div> : !read.listing ? <p role="status" className="text-sm text-muted-foreground">Loading Directors…</p>
        : collapsed ? <div id={listId} hidden /> : (
        <div id={listId} className="space-y-3">
          <p className="text-sm text-muted-foreground">Directors can launch, pause and stop this team, run its work and change its settings.</p>
          <ReadOnlyNotice id={noticeId} reason={directorPermission.reason} />
          {directors.length === 0 ? <p className="text-sm text-muted-foreground">No Directors assigned.</p> : (
            <ul className="divide-y rounded-md border">
              {directors.map((director) => {
                const name = directorName(director)
                const isSelf = director.user_id === signedInUserId
                const user = read.users?.find(({ id }) => id === director.user_id)
                const date = directorDate(director.added_at)
                return <li key={director.user_id} className="flex flex-wrap items-center justify-between gap-2 p-3">
                  <div className="flex min-w-0 items-center gap-3">
                    <UserAvatar name={name} src={user?.github_avatar_url ?? null} />
                    <div className="min-w-0">
                      <p className="break-words text-sm font-medium">{name}</p>
                      <p className="break-words text-xs text-muted-foreground">
                        {director.added_by_user_id === null ? 'Added at upgrade to 4.5'
                          : `Added by ${directorActorLabel(read.users, director.added_by_user_id)}${date ? ` · ${date}` : ''}`}
                      </p>
                    </div>
                  </div>
                  <Button type="button" size="sm" variant="outline" aria-label={isSelf ? undefined : `Remove ${name} as a Director`}
                    aria-disabled={!canRemove || undefined} aria-describedby={canRemove ? undefined : noticeId}
                    disabled={pending}
                    onClick={() => openRemoval(director)}>{isSelf ? 'Remove yourself' : 'Remove'}</Button>
                </li>
              })}
            </ul>
          )}
          {showSelfAdd && <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => add(me.user_id)}>
            Add yourself as a Director
          </Button>}
          {read.users === null ? <p className="text-sm text-muted-foreground">The user directory is unavailable.</p> : (
            <form className="flex flex-wrap items-end gap-2" onSubmit={(event) => {
              event.preventDefault()
              if (selectedCandidate) add(selectedCandidate.id)
            }}>
              <label className="min-w-0 flex-[1_1_12rem] space-y-1 text-sm font-medium">
                Add a Director
                <select className="flex min-h-9 w-full rounded-md border bg-background px-2 text-sm"
                  value={selectedCandidate?.id ?? ''} disabled={pending || !candidates.length}
                  aria-disabled={!canAdd || undefined} aria-describedby={canAdd ? undefined : noticeId}
                  onChange={(event) => {
                    if (canAdd) setCandidate(event.target.value ? Number(event.target.value) : null)
                  }}>
                  <option value="">{candidates.length ? 'Choose a user' : 'No one else to add'}</option>
                  {candidates.map((user) => <option key={user.id} value={user.id}>{user.github_login ?? user.display_name}</option>)}
                </select>
              </label>
              <Button type="submit" disabled={pending || !candidates.length}
                aria-disabled={!canAdd || !selectedCandidate || undefined}
                aria-describedby={canAdd ? undefined : noticeId}>Add</Button>
            </form>
          )}
          {error && !removing && <p role="alert" className="text-sm text-destructive">{error}</p>}
        </div>
      )}
      {removing && <Dialog open onOpenChange={(open) => { if (!open) closeRemoval() }}>
        <DialogContent className={cn(MODAL_SIZES.SM, 'w-[calc(100%_-_2rem)] max-w-[520px] rounded-lg')}>
          <DialogHeader>
            <DialogTitle className="break-words">
              {selfRemoval ? 'Remove yourself as a Director?' : `Remove ${directorName(removing)} as a Director?`}
            </DialogTitle>
            <DialogDescription>
              {selfRemoval ? 'You will lose control of this team at once. Only another Director or an admin can add you back.'
                : 'This user will no longer be able to launch, pause or stop this team as a Director.'}
            </DialogDescription>
          </DialogHeader>
          {lastTeam === 'reading' ? <p role="status" className="text-sm text-muted-foreground">Reading their Supervisor…</p>
            : lastTeam === 'unknown' ? <p className="text-sm">Synth City could not check whether a Supervisor keeps running after this removal.</p>
              : lonely && <p className="text-sm">
                {selfRemoval ? 'Your' : 'Their'} Supervisor serves only this team. After the removal it serves no team, but it keeps running and its owner can still type to it.
                {!canStop && ' Its owner or an admin can stop it on the Supervisor page.'}
              </p>}
          {error && <div role="alert" className="space-y-1 rounded-md bg-destructive/10 p-3 text-sm">
            <p className="font-medium text-destructive">{error}</p>
            {lastDirector && <p>Add another Director before continuing. Nothing was changed.</p>}
          </div>}
          <DialogFooter className="gap-2 sm:flex-wrap sm:space-x-0">
            <Button type="button" variant="outline" disabled={pending} onClick={closeRemoval}>Cancel</Button>
            {lonely && canStop && <Button type="button" variant="destructive" disabled={pending}
              aria-disabled={!canRemove || undefined} aria-describedby={canRemove ? undefined : noticeId}
              onClick={() => confirmRemoval(lonely.actor_id)}>Remove and stop the Supervisor</Button>}
            <Button type="button" variant="destructive" disabled={pending || lastTeam === 'reading'}
              aria-disabled={!canRemove || undefined} aria-describedby={canRemove ? undefined : noticeId}
              onClick={() => confirmRemoval()}>
              {pending ? 'Removing…' : selfRemoval ? 'Remove myself' : 'Remove Director'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>}
      {removed && <Dialog open onOpenChange={(open) => { if (!open) setRemoved(null) }}>
        <DialogContent className={cn(MODAL_SIZES.SM, 'w-[calc(100%_-_2rem)] max-w-[520px] rounded-lg')}>
          <DialogHeader>
            <DialogTitle className="break-words">{removed.name} is removed as a Director</DialogTitle>
            <DialogDescription>{STOP_RESULTS[removed.result]}</DialogDescription>
          </DialogHeader>
          <DialogFooter className="items-center gap-2 sm:space-x-0">
            <Link to="/supervisor" className="text-sm underline underline-offset-4">Open the Supervisor page</Link>
            <Button type="button" onClick={() => setRemoved(null)}>Close</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>}
    </section>
  )
}
