import { useEffect, useId, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { fetchAgentTeamPresets } from '@/features/agent-teams/api'
import { usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
import { ApiHttpError } from '@/lib/api'
import { DOC_PATHS, docsUrl } from '@/lib/constants'
import { AddUserDialog } from './AddUserDialog'
import { BootstrapClaimCard } from './BootstrapClaimCard'
import { UserEditDialog } from './UserEditDialog'
import { UserAvatar } from './AccountPreview'
import { failureMessage, listUserHistory, listUsers, userHistoryDate, type FactoryUser, type UserHistory } from './api'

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

/** Without GitHub sign-in nobody can be added, but whoever is listed with a GitHub login gets in once it is on. */
function NeedsGitHub({ id, users }: { id: string; users: FactoryUser[] }) {
  const admitted = users.filter((user) => user.github_login)
  return (
    <section aria-labelledby={id} className="space-y-2 rounded-lg border bg-card p-4 text-sm">
      <h2 id={id} className="font-semibold">Adding other people needs GitHub sign-in</h2>
      <p className="text-muted-foreground">
        This factory has no working GitHub sign-in yet.{' '}
        <a className="text-primary underline" href={docsUrl(DOC_PATHS.githubSignIn)} target="_blank" rel="noreferrer">Set it up with the guide</a>.
      </p>
      {admitted.length > 0 && <>
        <p>Once it is on, these GitHub accounts can sign in:</p>
        <ul className="list-disc space-y-1 pl-5">
          {admitted.map((user) => <li key={user.id} className="wrap-anywhere">
            {user.github_login}{user.github_user_id === null && <>{' '}<Badge variant="outline" className="border-warning/40 bg-warning/15">not verified</Badge></>}
          </li>)}
        </ul>
        {admitted.some((user) => user.github_user_id === null) && <p className="text-muted-foreground">
          Not verified: the factory knows only the name, not the account. Whoever holds that name on GitHub gets in.
        </p>}
      </>}
    </section>
  )
}

function RemovedUsers({ history, failure, loading, onOlder, onRetry }: {
  history: UserHistory | null
  failure: string | null
  loading: boolean
  onOlder: () => void
  onRetry: () => void
}) {
  return (
    <section aria-labelledby="removed-users-title" className="space-y-2 rounded-lg border bg-card p-4">
      <h2 id="removed-users-title" className="font-semibold">Removed users</h2>
      {history && (history.removed.length ? (
        <ul className="divide-y">
          {history.removed.map((user) => <li key={user.id} className="space-y-1 py-2">
            <div className="flex flex-wrap items-center gap-2">
              <span className="min-w-0 wrap-anywhere text-sm font-semibold">{user.github_login ?? user.display_name}</span>
              <Badge variant="outline">Removed</Badge>
            </div>
            <p className="wrap-anywhere text-sm text-muted-foreground">
              Removed <time dateTime={user.removed_at}>{userHistoryDate(user.removed_at)}</time>
              {user.removed_by ? ` by ${user.removed_by}` : ' · Remover unavailable'}
              {' · Was '}
              {user.role === 'admin' ? 'an admin' : 'a member'}
            </p>
          </li>)}
        </ul>
      ) : <p className="text-sm text-muted-foreground">No removed users.</p>)}
      {failure ? (
        <div className="space-y-2">
          <p role="alert" className="text-sm text-destructive">{failure}</p>
          <Button type="button" size="sm" variant="outline" onClick={onRetry}>Retry history</Button>
        </div>
      ) : !history ? <p role="status" className="text-sm text-muted-foreground">Loading removed users…</p>
        : history.next_page && (
          <Button type="button" size="sm" variant="outline" disabled={loading} onClick={onOlder}>
            {loading ? 'Loading older entries…' : 'Load older entries'}
          </Button>
        )}
    </section>
  )
}

function AdminUsers({ emergency, local, canAdd, canReadHistory }: { emergency: boolean; local: boolean; canAdd: boolean; canReadHistory: boolean }) {
  const needsGitHubId = useId()
  const [users, setUsers] = useState<FactoryUser[] | null>(null)
  const [teamNames, setTeamNames] = useState<ReadonlyMap<number, string>>(() => new Map())
  const [failure, setFailure] = useState<string | null>(null)
  const [revision, setRevision] = useState(0)
  const [dialog, setDialog] = useState<'add' | FactoryUser | null>(null)
  const [history, setHistory] = useState<UserHistory | null>(null)
  const [historyRequest, setHistoryRequest] = useState<{ before: UserHistory['next_page'] }>({ before: null })
  const [historyFailure, setHistoryFailure] = useState<string | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)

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
    if (!canReadHistory) return
    const controller = new AbortController()
    const before = historyRequest.before
    listUserHistory(controller.signal, before).then((page) => {
      if (controller.signal.aborted) return
      setHistory((previous) => {
        if (!before || !previous) return page
        const ids = new Set(previous.removed.map((user) => user.id))
        return { ...page, removed: [...previous.removed, ...page.removed.filter((user) => !ids.has(user.id))] }
      })
      setHistoryFailure(null)
      setHistoryLoading(false)
    }, (cause) => {
      if (controller.signal.aborted) return
      if (cause instanceof ApiHttpError && (cause.status === 401 || cause.status === 403)) setHistory(null)
      setHistoryFailure(failureMessage(cause, 'Removed user history could not be loaded.'))
      setHistoryLoading(false)
    })
    return () => controller.abort()
  }, [canReadHistory, historyRequest])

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
    setHistory(null)
    setHistoryFailure(null)
    setHistoryLoading(false)
    setHistoryRequest({ before: null })
  }

  function saved() {
    setDialog(null)
    reload()
  }

  function fetchHistory(before: UserHistory['next_page']) {
    setHistoryFailure(null)
    setHistoryLoading(true)
    setHistoryRequest({ before })
  }

  const bootstrap = users?.find((user) => user.is_bootstrap)
  const claim = canReadHistory ? history?.bootstrap_claim : null
  const claimedAt = claim && bootstrap && claim.github_login === bootstrap.github_login &&
    claim.github_user_id === bootstrap.github_user_id ? claim.claimed_at : null
  return (
    <section className="mx-auto w-full max-w-6xl min-w-0 space-y-4 p-4 md:p-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1">
          <h1 className="text-2xl font-semibold">Users</h1>
          <p className="mt-1 text-sm text-muted-foreground">
            {canAdd && 'Only the GitHub accounts listed here can sign in. '}Admins manage the factory.
            Anyone can direct the teams they are added to.
          </p>
        </div>
        <Button type="button" disabled={!canAdd} aria-describedby={canAdd ? undefined : needsGitHubId} onClick={() => setDialog('add')}>Add user</Button>
      </div>
      {emergency && <Badge variant="outline" className="border-warning/40 bg-warning/15">
        Emergency key · actions audited as such
      </Badge>}
      {!canAdd && <NeedsGitHub id={needsGitHubId} users={users ?? []} />}
      {bootstrap && (emergency || local || (canReadHistory && bootstrap.github_login)) && (
        <BootstrapClaimCard user={bootstrap} claimedAt={claimedAt} canManage={emergency || local} local={local} onSaved={reload} />
      )}
      {failure ? <div role="alert" className="space-y-2 rounded-lg border bg-card p-4 text-sm">
        <p>{failure}</p>
        <Button type="button" variant="outline" size="sm" onClick={reload}>Try again</Button>
      </div> : users === null ? <p role="status" className="text-sm text-muted-foreground">Loading users…</p>
        : users.length > 0 ? <UserList users={users} teamNames={teamNames} onEdit={setDialog} />
          : <p className="rounded-lg border bg-card p-4 text-sm text-muted-foreground">No users yet.</p>}
      {canReadHistory && <RemovedUsers history={history} loading={historyLoading} failure={historyFailure}
        onOlder={() => fetchHistory(history?.next_page ?? null)}
        onRetry={() => fetchHistory(history ? historyRequest.before : null)} />}
      {dialog === 'add' && <AddUserDialog users={users ?? []} onClose={() => setDialog(null)}
        onSaved={saved} onOpenExisting={setDialog} />}
      {dialog && dialog !== 'add' && <UserEditDialog user={dialog} teamNames={teamNames} onClose={() => setDialog(null)} onSaved={saved} />}
    </section>
  )
}

export function UsersPage() {
  const { mode, role } = usePermissions()
  const { status, statusFailed, me, identityReadFinished } = useAuthState()
  const holdsCredential = mode === 'session' || mode === 'emergency_key'
  // #2284: the denial names a known non-admin. While the status or the identity is still being read the page waits,
  // and when either read failed it fails open, so that the server answers the users read (#2221: unknown is not denied).
  const waiting = status === null ? !statusFailed : holdsCredential && role === null && !identityReadFinished
  const known = role === 'member' || (status !== null && (!status.signin_enabled || mode === 'signed_out'))
  if (role === 'admin' || (!waiting && !known)) {
    return <AdminUsers emergency={mode === 'emergency_key'} local={mode === 'session' && me?.sign_in_method === 'local'}
      canAdd={status?.github_signin_available !== false} canReadHistory={role === 'admin'} />
  }
  return <section className="p-4 md:p-6">
    <h1 className="text-2xl font-semibold">Users</h1>
    {waiting
      ? <p role="status" className="mt-2 text-sm text-muted-foreground">Checking your access…</p>
      : <p className="mt-2 text-sm text-muted-foreground">Only admins can view Users.</p>}
  </section>
}
