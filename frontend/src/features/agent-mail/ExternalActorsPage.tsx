import { useCallback, useEffect, useState } from 'react'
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
import { storedCredential } from '@/lib/authHeaders'
import { useOperatorTokenFlow } from '@/features/agent-teams/useOperatorTokenFlow'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { useAdminReadAccess } from '@/features/auth/usePermissions'
import { changeExternalActor, fetchExternalActors, type ExternalActor, type ExternalActorAction } from './api'
import { formatDateTime } from './utils'

const actions = {
  revoke: { label: 'Revoke', description: 'This immediately disables the current token.' },
  rotate: { label: 'Rotate', description: 'This immediately replaces the current token.' },
  restore: { label: 'Restore', description: 'This restores the actor with a new token.' },
}

export function ExternalActorsPage() {
  const { allowed, isAllowed, assertAllowed, reason, id, aria } = useTeamAction('admin')
  const canRead = useAdminReadAccess()
  const { withOperatorToken, tokenDialog } = useOperatorTokenFlow('to manage external actors')
  const [actors, setActors] = useState<ExternalActor[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [confirmation, setConfirmation] = useState<{ actor: ExternalActor; action: ExternalActorAction } | null>(null)
  const [newToken, setNewToken] = useState<string | null>(null)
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
        setNewToken(result.token)
      }
    } catch {
      setError('Could not confirm the credential change. Refresh the list before trying again.')
    } finally {
      setBusy(false)
    }
  }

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
        <Button variant="outline" disabled={busy} onClick={() => void loadActors()} {...aria}>
          {allowed && actors ? 'Refresh' : 'Load external actors'}
        </Button>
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

      <Dialog open={allowed && newToken !== null} onOpenChange={(open) => { if (!open) setNewToken(null) }}>
        {newToken && (
          <DialogContent>
            <DialogHeader>
              <DialogTitle>New token</DialogTitle>
              <DialogDescription>Copy this token before closing. This is your only chance to see it.</DialogDescription>
            </DialogHeader>
            <code className="block wrap-anywhere rounded bg-muted p-3 text-sm select-all">{newToken}</code>
            {copyMessage && <p role="status" className="text-sm">{copyMessage}</p>}
            <DialogFooter className="gap-2">
              <Button variant="outline" onClick={() => void copyToken(newToken)}>Copy token</Button>
              <DialogClose asChild><Button>Done</Button></DialogClose>
            </DialogFooter>
          </DialogContent>
        )}
      </Dialog>
    </section>
  )
}
