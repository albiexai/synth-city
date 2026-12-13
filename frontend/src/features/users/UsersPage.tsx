import { useEffect, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { fetchAgentTeamPresets } from '@/features/agent-teams/api'
import { usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
import { AddUserDialog } from './AddUserDialog'
import { BootstrapClaimCard } from './BootstrapClaimCard'
import { UserEditDialog } from './UserEditDialog'
import { UserAvatar } from './AccountPreview'
import { failureMessage, listUsers, type FactoryUser } from './api'

function lastSignIn(value: string | null): string {
  if (!value) return 'Not signed in yet'
  const date = new Date(/(?:Z|[+-]\d\d:\d\d)$/i.test(value) ? value : `${value}Z`)
  if (Number.isNaN(date.getTime())) return 'Unavailable'
  const now = new Date()
  if (date.toDateString() === now.toDateString()) {
    return `Today ${date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}`
  }
  now.setDate(now.getDate() - 1)
  return date.toDateString() === now.toDateString()
    ? 'Yesterday'
    : date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: 'numeric' })
}

function directs(user: FactoryUser, teamNames: ReadonlyMap<number, string>): string {
  const ids = user.directed_preset_ids
  if (!ids.length) return 'No teams'
  if (ids.length > 1) return `${ids.length} teams`
  return teamNames.get(ids[0]) ?? `Team #${ids[0]}`
}

function UserIdentity({ user, mobileDetail }: { user: FactoryUser; mobileDetail?: string }) {
  const login = user.github_login ?? user.display_name
  return <>
    <UserAvatar name={user.display_name} src={user.github_avatar_url} />
    <div className="min-w-0">
      <div className="flex flex-wrap items-center gap-1">
        <span className="min-w-0 break-words text-sm font-semibold">{login}</span>
        {mobileDetail && <Badge variant="outline">{user.role}</Badge>}
      </div>
      {mobileDetail
        ? <p className="break-words text-xs text-muted-foreground">{user.is_bootstrap && 'First admin · '}{mobileDetail}</p>
        : user.is_bootstrap
        ? <p className="text-xs text-muted-foreground">First admin</p>
        : user.display_name !== login && <p className="break-words text-xs text-muted-foreground">{user.display_name}</p>}
    </div>
  </>
}

function UserEditButton({ user, onEdit }: { user: FactoryUser; onEdit: () => void }) {
  return user.is_bootstrap ? <span className="text-xs text-muted-foreground">Fixed</span>
    : <Button type="button" size="sm" variant="outline" aria-label={`Edit ${user.github_login ?? user.display_name}`} onClick={onEdit}>Edit</Button>
}

function UserList({ users, teamNames, onEdit }: {
  users: FactoryUser[]
  teamNames: ReadonlyMap<number, string>
  onEdit: (user: FactoryUser) => void
}) {
  return (
    <div className="overflow-hidden rounded-lg border bg-card">
      <table className="hidden w-full table-fixed text-left text-sm lg:table">
        <thead className="border-b bg-muted/50 text-xs font-medium text-muted-foreground">
          <tr>
            <th scope="col" className="w-[30%] px-4 py-3">User</th>
            <th scope="col" className="w-[13%] px-4 py-3">Role</th>
            <th scope="col" className="w-[22%] px-4 py-3">Directs</th>
            <th scope="col" className="px-4 py-3">Last sign-in <span className="font-normal">(admins only)</span></th>
            <th scope="col" className="w-24 px-4 py-3"><span className="sr-only">Actions</span></th>
          </tr>
        </thead>
        <tbody className="divide-y">
          {users.map((user) => <tr key={user.id}>
            <td className="px-4 py-3"><div className="flex items-center gap-3"><UserIdentity user={user} /></div></td>
            <td className="px-4 py-3"><Badge variant="outline">{user.role}</Badge></td>
            <td className="break-words px-4 py-3">{directs(user, teamNames)}</td>
            <td className="px-4 py-3 text-muted-foreground">{lastSignIn(user.last_signed_in_at)}</td>
            <td className="px-4 py-3 text-right"><UserEditButton user={user} onEdit={() => onEdit(user)} /></td>
          </tr>)}
        </tbody>
      </table>
      <ul aria-label="Users" className="divide-y lg:hidden">
        {users.map((user) => <li key={user.id} className="flex min-w-0 items-center gap-2 p-3">
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <UserIdentity user={user} mobileDetail={`${directs(user, teamNames)} · ${lastSignIn(user.last_signed_in_at)}`} />
          </div>
          <div className="shrink-0"><UserEditButton user={user} onEdit={() => onEdit(user)} /></div>
        </li>)}
      </ul>
    </div>
  )
}

function AdminUsers({ emergency }: { emergency: boolean }) {
  const [users, setUsers] = useState<FactoryUser[] | null>(null)
  const [teamNames, setTeamNames] = useState<ReadonlyMap<number, string>>(() => new Map())
  const [failure, setFailure] = useState<string | null>(null)
  const [revision, setRevision] = useState(0)
  const [dialog, setDialog] = useState<'add' | FactoryUser | null>(null)

  useEffect(() => {
    const controller = new AbortController()
    listUsers(controller.signal).then((rows) => {
      if (controller.signal.aborted) return
      setUsers(rows)
      setFailure(null)
    }, (cause) => {
      if (!controller.signal.aborted) setFailure(failureMessage(cause, 'Users could not be loaded.'))
    })
    return () => controller.abort()
  }, [revision])

  useEffect(() => {
    let active = true
    void fetchAgentTeamPresets().then(({ presets }) => {
      if (active) setTeamNames(new Map(presets.map(({ id, name }) => [id, name])))
    }, () => { /* Keep the IDs available if a team name cannot be loaded. */ })
    return () => { active = false }
  }, [])

  function reload() {
    setFailure(null)
    setRevision((value) => value + 1)
  }

  function saved() {
    setDialog(null)
    reload()
  }

  const bootstrap = emergency ? users?.find((user) => user.is_bootstrap) : undefined
  return (
    <section className="mx-auto w-full max-w-6xl min-w-0 space-y-4 p-4 md:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="text-2xl font-semibold">Users</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            Only the GitHub accounts listed here can sign in. Admins manage the factory.
            Anyone can direct the teams they are added to.
          </p>
        </div>
        <Button type="button" onClick={() => setDialog('add')}>Add user</Button>
      </div>
      {emergency && <Badge variant="outline" className="border-warning/40 bg-warning/15">
        Emergency key · actions audited as such
      </Badge>}
      {bootstrap && <BootstrapClaimCard user={bootstrap} onSaved={reload} />}
      {failure ? <div role="alert" className="space-y-2 rounded-lg border bg-card p-4 text-sm">
        <p>{failure}</p>
        <Button type="button" variant="outline" size="sm" onClick={reload}>Try again</Button>
      </div> : users === null ? <p role="status" className="text-sm text-muted-foreground">Loading users…</p>
        : users.length > 0 ? <UserList users={users} teamNames={teamNames} onEdit={setDialog} />
          : <p className="rounded-lg border bg-card p-4 text-sm text-muted-foreground">No users yet.</p>}
      {dialog === 'add' && <AddUserDialog users={users ?? []} onClose={() => setDialog(null)}
        onSaved={saved} onOpenExisting={setDialog} />}
      {dialog && dialog !== 'add' && <UserEditDialog user={dialog} teamNames={teamNames} onClose={() => setDialog(null)} onSaved={saved} />}
    </section>
  )
}

export function UsersPage() {
  const { mode, role } = usePermissions()
  const { status, statusFailed, identityReadFinished } = useAuthState()
  const holdsCredential = mode === 'session' || mode === 'emergency_key'
  // #2284: the denial names a known non-admin. While the status or the identity is still being read the page waits,
  // and when either read failed it fails open, so that the server answers the users read (#2221: unknown is not denied).
  const waiting = status === null ? !statusFailed : holdsCredential && role === null && !identityReadFinished
  const known = role === 'member' || (status !== null && (!status.signin_enabled || mode === 'signed_out'))
  if (role === 'admin' || (!waiting && !known)) return <AdminUsers emergency={mode === 'emergency_key'} />
  return <section className="p-4 md:p-6">
    <h1 className="text-2xl font-semibold">Users</h1>
    {waiting
      ? <p role="status" className="mt-2 text-sm text-muted-foreground">Checking your access…</p>
      : <p className="mt-2 text-sm text-muted-foreground">Only admins can view Users.</p>}
  </section>
}
