import { useState } from 'react'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Label } from '@/components/ui/label'
import { Input } from '@/components/ui/input'
import { DOC_PATHS, MODAL_SIZES, docsUrl } from '@/lib/constants'
import { ApiHttpError, keyWasRefused } from '@/lib/api'
import { clearOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { SharedOperatorUserWarning } from '@/features/agent-teams/SharedOperatorUserWarning'
import { killSession } from './api'
import type { CCSession } from './types'
import type { InstanceIdentity } from '@/types/status'
import { credentialFor, storedCredential } from '@/lib/authHeaders'
import { useDirectorCredential } from '@/features/auth/usePermissions'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'

interface KillSessionDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  session: CCSession | null
  isWorktreeSession: boolean
  onKilled: () => void
  instance?: InstanceIdentity | null
}

export function KillSessionDialog({
  open,
  onOpenChange,
  session,
  isWorktreeSession,
  onKilled,
  instance,
}: KillSessionDialogProps) {
  const access = useTeamAction('any_user')
  const [cleanupWorktree, setCleanupWorktree] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [operatorTokenInput, setOperatorTokenInput] = useState('')
  const directorCredential = useDirectorCredential()

  async function handleKill() {
    if (!session || !access.isAllowed()) return
    const typedKey = operatorTokenInput.trim()
    const credential = storedCredential() ?? (typedKey ? credentialFor(typedKey) : null)
    if (!credential) {
      setError('Enter the Albiex Synth City Director key to terminate a session.')
      return
    }
    setSubmitting(true)
    setError(null)
    // #2089 (R1): the kill goes with the session while one is stored. Only an outcome of the key itself may store or
    // clear it: a key is stored after a kill that sent it, and cleared when that key was refused.
    try {
      const result = await killSession(session.session_name, credential, cleanupWorktree)
      if (result.error) {
        setError(result.error)
      } else {
        if (credential.kind === 'key') setOperatorToken(credential.token)
        handleOpenChange(false)
        onKilled()
      }
    } catch (err) {
      if (keyWasRefused(err, credential)) {
        clearOperatorToken()
        setOperatorTokenInput('')
        setError('The Albiex Synth City Director key was rejected. Enter a valid key and retry.')
      } else if (credential.kind === 'session' && err instanceof ApiHttpError && err.status === 401) {
        setError('Your sign-in session was refused. Sign in again.')
      } else {
        setError(err instanceof Error ? err.message : 'Failed to kill session')
      }
    } finally {
      setSubmitting(false)
    }
  }

  function handleOpenChange(value: boolean) {
    if (!value) {
      setCleanupWorktree(false)
      setError(null)
      setOperatorTokenInput('')
      setSubmitting(false)
    }
    onOpenChange(value)
  }

  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>
            Kill {session?.session_name ?? 'session'}{instance ? ` on ${instance.name}` : ''}?
          </DialogTitle>
          <DialogDescription>
            This will terminate tmux target <strong>{session?.tmux_target}</strong>
            {instance ? ` on hostname ${instance.hostname}` : ''} and stop the{' '}
            {session?.provider_display_name ?? 'agent'} process.
          </DialogDescription>
        </DialogHeader>

        {isWorktreeSession && (
          <div className="flex items-center space-x-2">
            <Checkbox
              id="cleanup-worktree"
              checked={cleanupWorktree}
              onCheckedChange={(checked) =>
                setCleanupWorktree(checked === true)
              }
            />
            <Label htmlFor="cleanup-worktree" className="cursor-pointer">
              Also remove git worktree
            </Label>
          </div>
        )}

        {!directorCredential && (
          <div className="space-y-2">
            <Label htmlFor="kill-session-operator-token">Director key</Label>
            <Input
              id="kill-session-operator-token"
              type="password"
              autoComplete="off"
              value={operatorTokenInput}
              onChange={(event) => setOperatorTokenInput(event.target.value)}
            />
            <p className="text-xs text-muted-foreground">Use the token configured in the <a className="underline" href={docsUrl(DOC_PATHS.installationConfiguration)} target="_blank" rel="noreferrer">backend environment file</a>; an agent session token cannot terminate another session.</p>
            <SharedOperatorUserWarning />
          </div>
        )}

        {error && (
          <p className="text-sm text-destructive">{error}</p>
        )}

        <ReadOnlyNotice id={access.id} reason={access.reason} />
        <DialogFooter>
          <Button
            variant="outline"
            onClick={() => handleOpenChange(false)}
            disabled={submitting}
          >
            Cancel
          </Button>
          <Button
            variant="destructive"
            onClick={handleKill}
            disabled={submitting}
            {...access.aria}
          >
            {submitting ? 'Killing...' : 'Kill'}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
