import { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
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

  function directorName(director: TeamDirector) {
    const user = read.users?.find(({ id }) => id === director.user_id)
    if (mode === 'signin_off' && user?.is_bootstrap) return 'Director'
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
  }

  function confirmRemoval() {
    if (!removing || !canRemove || pending) return
    void mutate((credential) => {
      directorPermission.assertAllowed()
      return removeTeamDirector(presetId, removing.user_id, credential)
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
                    className="aria-disabled:cursor-not-allowed aria-disabled:opacity-60" disabled={pending}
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
                aria-describedby={canAdd ? undefined : noticeId}
                className="aria-disabled:cursor-not-allowed aria-disabled:opacity-60">Add</Button>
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
          {error && <div role="alert" className="space-y-1 rounded-md bg-destructive/10 p-3 text-sm">
            <p className="font-medium text-destructive">{error}</p>
            {lastDirector && <p>Add another Director before continuing. Nothing was changed.</p>}
          </div>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={pending} onClick={closeRemoval}>Cancel</Button>
            <Button type="button" variant="destructive" disabled={pending}
              aria-disabled={!canRemove || undefined} aria-describedby={canRemove ? undefined : noticeId}
              className="aria-disabled:cursor-not-allowed aria-disabled:opacity-60" onClick={confirmRemoval}>
              {pending ? 'Removing…' : selfRemoval ? 'Remove myself' : 'Remove Director'}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>}
    </section>
  )
}
