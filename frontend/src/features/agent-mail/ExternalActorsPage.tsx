import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Dialog, DialogClose, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ApiHttpError } from '@/lib/api'
import { storedCredential } from '@/lib/authHeaders'
import { MODAL_SIZES } from '@/lib/constants'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { useAdminReadAccess, usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
import { changeExternalActor, fetchExternalActors, registerExternalActor, type ExternalActor, type ExternalActorAction } from './api'
import { formatDateTime } from './utils'

const actions = {
  revoke: { label: 'Revoke', description: 'This immediately disables the current token.' },
  rotate: { label: 'Rotate', description: 'This immediately replaces the current token.' },
  restore: { label: 'Restore', description: 'This restores the actor with a new token.' },
}

const unconfirmed = 'Could not confirm the registration. Refresh the list before trying again.'
const refusals: Record<string, string> = {
  local_request_required: 'Open this page on the factory’s own computer, at localhost, and register the tool there.',
  admin_required: 'Only an admin can register an outside tool.',
  external_actor_key_exists: 'Another actor already uses this key. Choose a different key, or give that actor a new token in the list.',
  'actor_key must be 2-80 chars using letters, numbers, _, ., :, or -':
    'The key needs 2 to 80 characters: letters, numbers, and _ . : - only.',
  'display_name is required': 'Enter a name for the tool.',
  'kind must be 80 chars or less': 'The kind can have at most 80 characters.',
  external_actor_busy: 'The factory is busy. Nothing was registered. Try again in a moment.',
  external_actor_audit_unavailable: 'The factory could not write its audit record. Nothing was registered. Try again later.',
}

function refusalSentence(error: unknown): string {
  if (!(error instanceof ApiHttpError)) return unconfirmed
  if (error.status === 401) return 'Your session has ended. Sign in again.'
  return error.detailCode && Object.hasOwn(refusals, error.detailCode) ? refusals[error.detailCode] : unconfirmed
}

const fields = [
  { name: 'actor_key', label: 'Key', value: '', hint: 'Identifies the tool, for example release-bot. It cannot be changed later.' },
  { name: 'display_name', label: 'Name', value: '', hint: 'Shown in Agent Mail.' },
  { name: 'kind', label: 'Kind', value: 'external_tool', hint: 'What the tool is, for example supervisor.' },
] as const

type Profile = Parameters<typeof registerExternalActor>[0]

function RegisterDialog({ busy, error, onRegister, onClose }: {
  busy: boolean; error: string | null; onRegister: (profile: Profile) => void; onClose: () => void
}) {
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    const values = new FormData(event.currentTarget)
    const value = (name: keyof Profile) => String(values.get(name) ?? '')
    onRegister({ actor_key: value('actor_key'), display_name: value('display_name'), kind: value('kind') })
  }
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose() }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Register an outside tool</DialogTitle>
          <DialogDescription>The tool gets its own token for Agent Mail, and you become its owner.</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={submit}>
          {fields.map(({ name, label, value, hint }) => (
            <div key={name} className="space-y-1">
              <label htmlFor={`register-${name}`} className="text-sm font-medium">{label}</label>
              <Input id={`register-${name}`} name={name} defaultValue={value} required={name !== 'kind'} readOnly={busy}
                autoComplete="off" aria-describedby={`register-${name}-hint`} />
              <p id={`register-${name}-hint`} className="text-xs text-muted-foreground">{hint}</p>
            </div>
          ))}
          {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
          <DialogFooter className="gap-2">
            <Button type="button" variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
            <Button type="submit" disabled={busy}>{busy ? 'Registering…' : 'Register'}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

export function ExternalActorsPage() {
  const { allowed, isAllowed, assertAllowed, reason, id, aria } = useTeamAction('admin')
  const canRead = useAdminReadAccess()
  const { withOperatorToken, tokenDialog, directorCredential } = useOperatorTokenFlow('to manage external actors')
  const { status } = useAuthState()
  const { mode, role } = usePermissions()
  // The factory sends this field only when sign-in is required. Without that, the route ignores `register_external`.
  const canRegister = status?.remembered_sessions === true && mode === 'session' && role === 'admin'
  const [actors, setActors] = useState<ExternalActor[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [confirmation, setConfirmation] = useState<{ actor: ExternalActor; action: ExternalActorAction } | null>(null)
  const [registering, setRegistering] = useState(false)
  const [registerError, setRegisterError] = useState<string | null>(null)
  // `session` is set for a new registration: only the session that asked for the token may see it.
  const [newToken, setNewToken] = useState<{ token: string; session?: string } | null>(null)
  const [copyMessage, setCopyMessage] = useState('')

  const loadActors = useCallback(async () => {
    if (!isAllowed()) return
    setBusy(true)
    setError(null)
    try {
      const current = await withOperatorToken((credential) => {
        assertAllowed()
        return fetchExternalActors(credential)
      })
      if (isAllowed()) setActors(current)
    } catch {
      setError('Could not load external actors. Check your Director access and try again.')
    } finally {
      setBusy(false)
    }
  }, [assertAllowed, isAllowed, withOperatorToken])

  useEffect(() => {
    if (!canRead || !storedCredential()) return
    let cancelled = false
    queueMicrotask(() => { if (!cancelled) void loadActors() })
    return () => { cancelled = true }
  }, [canRead, loadActors])

  async function applyAction(actor: ExternalActor, action: ExternalActorAction) {
    if (!isAllowed()) return
    setBusy(true)
    setError(null)
    try {
      const result = await withOperatorToken((token) => {
        assertAllowed()
        return changeExternalActor(actor.id, action, token)
      })
      if (!isAllowed()) return
      const updatedActor = 'actor' in result ? result.actor : result
      setActors((rows) => rows?.map((row) => row.id === actor.id ? updatedActor : row) ?? null)
      if ('token' in result) {
        setCopyMessage('')
        setNewToken({ token: result.token })
      }
    } catch {
      setError('Could not confirm the credential change. Refresh the list before trying again.')
    } finally {
      setBusy(false)
    }
  }

  async function register(profile: Profile) {
    const sent = storedCredential()
    if (!canRegister || !sent) return
    setBusy(true)
    setRegisterError(null)
    try {
      const result = await registerExternalActor(profile, sent)
      setActors((rows) => rows && [...rows, result.actor])
      setRegistering(false)
      setCopyMessage('')
      setNewToken({ token: result.token, session: sent.token })
    } catch (failure) {
      setRegisterError(refusalSentence(failure))
    } finally {
      setBusy(false)
    }
  }

  const revealed = newToken && (newToken.session === undefined
    || (canRegister && directorCredential?.token === newToken.session)) ? newToken.token : null

  async function copyToken(token: string) {
    if (!isAllowed()) return
    try {
      await navigator.clipboard.writeText(token)
      setCopyMessage('Copied')
    } catch {
      setCopyMessage('Copy failed. Select and copy the token.')
    }
  }

  return (
    <section className="mx-auto max-w-5xl space-y-4">
      {allowed && tokenDialog}
      <Link className="text-sm text-primary underline" to="/agent-mail">Back to Agent Mail</Link>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-3xl font-bold">External actors</h1>
        <div className="flex flex-wrap gap-2">
          {canRegister && (
            <Button disabled={busy} onClick={() => { setRegisterError(null); setRegistering(true) }}>Register an outside tool</Button>
          )}
          <Button variant="outline" disabled={busy} onClick={() => void loadActors()} {...aria}>
            {allowed && actors ? 'Refresh' : 'Load external actors'}
          </Button>
        </div>
      </div>
      <ReadOnlyNotice id={id} reason={reason} />
      {allowed && error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {busy && <p role="status" className="text-sm text-muted-foreground">Working…</p>}
      {allowed && actors?.length === 0 && <p className="text-muted-foreground">No external actors.</p>}
      <ul className="space-y-3">
        {allowed && actors?.map((actor) => {
          const actorActions: ExternalActorAction[] = actor.revoked_at ? ['restore'] : ['rotate', 'revoke']
          return (
            <li key={actor.id} className="space-y-3 rounded-lg border bg-card p-4 text-card-foreground">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0">
                  <h2 className="wrap-anywhere text-lg font-semibold">{actor.display_name}</h2>
                  <p className="wrap-anywhere font-mono text-sm text-muted-foreground">{actor.actor_key}</p>
                </div>
                <Badge variant={actor.revoked_at ? 'destructive' : 'secondary'}>
                  {actor.revoked_at ? 'Revoked' : 'Active'}
                </Badge>
              </div>
              <dl className="grid gap-2 text-sm sm:grid-cols-2 lg:grid-cols-4">
                <div><dt className="text-muted-foreground">Kind</dt><dd className="wrap-anywhere">{actor.kind}</dd></div>
                <div><dt className="text-muted-foreground">Created</dt><dd>{formatDateTime(actor.created_at)}</dd></div>
                <div><dt className="text-muted-foreground">Last used</dt><dd>{formatDateTime(actor.last_used_at)}</dd></div>
                <div><dt className="text-muted-foreground">Revoked at</dt><dd>{formatDateTime(actor.revoked_at)}</dd></div>
              </dl>
              <div className="flex flex-wrap gap-2">
                {actorActions.map((action) => (
                  <Button key={action} size="sm" variant={action === 'revoke' ? 'destructive' : 'outline'}
                    aria-label={`${actions[action].label} ${actor.display_name}`} disabled={busy}
                    onClick={() => setConfirmation({ actor, action })}>
                    {actions[action].label}
                  </Button>
                ))}
              </div>
            </li>
          )
        })}
      </ul>

      <AlertDialog open={allowed && confirmation !== null} onOpenChange={(open) => { if (!open) setConfirmation(null) }}>
        {confirmation && (
          <AlertDialogContent>
            <AlertDialogHeader>
              <AlertDialogTitle className="wrap-anywhere">
                {actions[confirmation.action].label} {confirmation.actor.display_name}?
              </AlertDialogTitle>
              <AlertDialogDescription>{actions[confirmation.action].description}</AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction onClick={() => void applyAction(confirmation.actor, confirmation.action)}>
                {actions[confirmation.action].label}
              </AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        )}
      </AlertDialog>

      {canRegister && registering && (
        <RegisterDialog busy={busy} error={registerError} onRegister={(profile) => void register(profile)}
          onClose={() => setRegistering(false)} />
      )}

      <Dialog open={allowed && revealed !== null} onOpenChange={(open) => { if (!open) setNewToken(null) }}>
        {revealed && (
          <DialogContent>
            <DialogHeader>
              <DialogTitle>New token</DialogTitle>
              <DialogDescription>Copy this token before closing. This is your only chance to see it.</DialogDescription>
            </DialogHeader>
            <code className="block wrap-anywhere rounded bg-muted p-3 text-sm select-all">{revealed}</code>
            {copyMessage && <p role="status" className="text-sm">{copyMessage}</p>}
            <DialogFooter className="gap-2">
              <Button variant="outline" onClick={() => void copyToken(revealed)}>Copy token</Button>
              <DialogClose asChild><Button>Done</Button></DialogClose>
            </DialogFooter>
          </DialogContent>
        )}
      </Dialog>
    </section>
  )
}
