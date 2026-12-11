import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { MODAL_SIZES } from '@/lib/constants'
import { cn } from '@/lib/utils'
import { affectedTeams, changeUserRole, failureMessage, refusalCode, removeUser, type FactoryUser, type UserRole } from './api'

export function UserEditDialog({
  user, teamNames, onClose, onSaved,
}: {
  user: FactoryUser
  teamNames: ReadonlyMap<number, string>
  onClose: () => void
  onSaved: () => void
}) {
  const [role, setRole] = useState(user.role)
  const [removing, setRemoving] = useState(false)
  const [pending, setPending] = useState(false)
  const [error, setError] = useState<{ message: string; lastDirector: boolean; teams: number[] } | null>(null)
  const name = user.github_login ?? user.display_name

  async function mutate(action: () => Promise<void>) {
    if (pending) return
    setPending(true)
    setError(null)
    try {
      await action()
      onSaved()
    } catch (cause) {
      setError({
        message: failureMessage(cause, 'The user could not be updated.'),
        lastDirector: refusalCode(cause) === 'last_team_director',
        teams: affectedTeams(cause),
      })
    } finally {
      setPending(false)
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !pending) onClose() }}>
      <DialogContent className={cn(MODAL_SIZES.SM, 'w-[calc(100%_-_2rem)] max-w-[520px] rounded-lg')}>
        <DialogHeader>
          <DialogTitle className="break-words">{removing ? `Remove ${name}?` : `Edit ${name}`}</DialogTitle>
          <DialogDescription>
            {removing ? 'Removing this user ends their sessions and prevents new sign-ins.' : 'Change this user’s factory role.'}
          </DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => {
          event.preventDefault()
          if (removing) {
            if (!error?.lastDirector) void mutate(() => removeUser(user.id))
          } else if (role !== user.role) {
            void mutate(() => changeUserRole(user.id, role))
          }
        }}>
          {!removing && <label className="block max-w-xs space-y-1 text-sm font-medium">
            Role
            <select className="flex h-9 w-full rounded-md border bg-background px-2 text-sm" value={role} disabled={pending}
              onChange={(event) => setRole(event.target.value as UserRole)}>
              <option value="member">member</option>
              <option value="admin">admin</option>
            </select>
          </label>}
          {error && <div role="alert" className="space-y-2 rounded-md bg-destructive/10 p-3 text-sm">
            <p className="font-medium text-destructive">
              {error.lastDirector ? 'This user is the last Director of one or more teams.' : error.message}
            </p>
            {error.teams.length > 0 && <>
              <p>Add another Director to each team before removing this user.</p>
              <ul className="list-disc space-y-1 pl-5">
                {error.teams.map((id) => <li key={id}>
                  <Link className="text-primary underline-offset-2 hover:underline" to={`/teams/${id}#directors`}>
                    {teamNames.get(id) ?? `Team #${id}`}
                  </Link>
                </li>)}
              </ul>
            </>}
          </div>}
          <div className="flex flex-wrap items-center justify-end gap-2">
            {!removing && <Button type="button" variant="outline" className="mr-auto text-destructive" disabled={pending}
              onClick={() => { setError(null); setRemoving(true) }}>Remove user</Button>}
            <Button type="button" variant="outline" disabled={pending} onClick={onClose}>
              {error?.lastDirector ? 'Close' : 'Cancel'}
            </Button>
            {!error?.lastDirector && <Button type="submit" variant={removing ? 'destructive' : 'default'}
              disabled={pending || (!removing && role === user.role)}>
              {removing ? (pending ? 'Removing…' : 'Remove user') : (pending ? 'Saving…' : 'Save')}
            </Button>}
          </div>
        </form>
      </DialogContent>
    </Dialog>
  )
}
