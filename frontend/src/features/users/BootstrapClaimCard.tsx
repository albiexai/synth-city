import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { AccountPreview } from './AccountPreview'
import { claimBootstrap, failureMessage, undoBootstrapClaim, userHistoryDate, type FactoryUser } from './api'
import { useAccountPreview } from './useAccountPreview'

export function BootstrapClaimCard({ user, claimedAt, canManage, local = false, onSaved }: {
  user: FactoryUser
  claimedAt: string | null
  canManage: boolean
  /** Signed in from the factory's own computer, and not with the emergency key. */
  local?: boolean
  onSaved: () => void
}) {
  const { login, account, pending, error, changeLogin, check, save } = useAccountPreview()
  const [undoing, setUndoing] = useState(false)
  const [undoError, setUndoError] = useState<string | null>(null)

  async function undo() {
    if (undoing) return
    setUndoing(true)
    setUndoError(null)
    try {
      await undoBootstrapClaim()
      onSaved()
    } catch (cause) {
      setUndoError(failureMessage(cause, 'The claim could not be undone.'))
    } finally {
      setUndoing(false)
    }
  }

  if (user.github_login) {
    return (
      <section aria-label="Bootstrap claim" className="space-y-2 rounded-lg border bg-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p className="min-w-0 break-words text-sm">
            <strong>Claimed {user.github_login}</strong>
            {user.github_user_id !== null && <span className="text-muted-foreground"> (account {user.github_user_id})</span>}
            <span className="text-muted-foreground">
              {claimedAt ? <> on <time dateTime={claimedAt}>{userHistoryDate(claimedAt)}</time></> : ' · Claim date unavailable'}
            </span>
          </p>
          {canManage && <Button variant="outline" type="button" disabled={undoing} onClick={() => void undo()}>
            {undoing ? 'Undoing…' : 'Undo claim'}
          </Button>}
        </div>
        {canManage && <p className="text-sm text-muted-foreground">
          {local ? 'Undoing the claim unlinks the account and ends its other sessions. You stay signed in here.'
            : 'Undoing the claim unlinks the account and signs it out everywhere.'}
        </p>}
        {undoError && <p role="alert" className="text-sm text-destructive">{undoError}</p>}
      </section>
    )
  }

  if (!canManage) return null
  return (
    <section aria-labelledby="bootstrap-claim-title" className="space-y-4 rounded-lg border bg-card p-4 md:p-5">
      <div>
        <h2 id="bootstrap-claim-title" className="font-semibold">Claim your GitHub login</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          You are the first admin, {local ? "signed in from the factory's own computer" : 'signed in with the emergency key'}. Link your GitHub account so you can sign in normally.
          You keep admin and your current Director roles.
        </p>
      </div>
      <form className="space-y-3" onSubmit={(event) => {
        event.preventDefault()
        if (account) {
          void save(async (verified) => {
            await claimBootstrap(verified)
            changeLogin('')
            onSaved()
          })
        } else {
          void check()
        }
      }}>
        <label className="block max-w-sm space-y-1 text-sm font-medium">
          Your GitHub login
          <Input value={login} required autoComplete="off" disabled={!!pending} onChange={(event) => changeLogin(event.target.value)} />
        </label>
        {account && <AccountPreview account={account} claim />}
        {error && <p role="alert" className="rounded-md bg-destructive/10 p-3 text-sm text-destructive">{error}</p>}
        <div className="flex flex-wrap justify-end gap-2">
          {account && <Button type="button" variant="outline" disabled={!!pending} onClick={() => changeLogin('')}>Cancel</Button>}
          <Button type="submit" disabled={!login.trim() || !!pending}>
            {pending === 'save' ? 'Claiming…' : pending === 'preview' ? 'Checking…'
              : account ? `Yes, claim ${account.login}` : error ? 'Check again' : 'Check account'}
          </Button>
        </div>
      </form>
    </section>
  )
}
