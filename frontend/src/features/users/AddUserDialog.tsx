import { useId, useState } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { ApiHttpError } from '@/lib/api'
import { MODAL_SIZES } from '@/lib/constants'
import { cn } from '@/lib/utils'
import { AccountPreview } from './AccountPreview'
import { addUser, refusalCode, type FactoryUser, type GithubAccount, type UserRole } from './api'
import { useAccountPreview } from './useAccountPreview'

function findEditableUser(users: readonly FactoryUser[], account: GithubAccount) {
  if (!Number.isSafeInteger(account.github_user_id)) return undefined

  const login = account.login.toLowerCase()
  const match = users.find((user) => user.github_user_id === account.github_user_id)
    ?? users.find((user) => user.github_user_id === null && user.github_login?.toLowerCase() === login)
  return match?.is_bootstrap ? undefined : match
}

export function AddUserDialog({ users, onClose, onSaved, onOpenExisting }: {
  users: readonly FactoryUser[]
  onClose: () => void
  onSaved: () => void
  onOpenExisting: (user: FactoryUser) => void
}) {
  const [role, setRole] = useState<UserRole>('member')
  const [duplicate, setDuplicate] = useState(false)
  const { login, account, pending, error, changeLogin, check, save } = useAccountPreview()
  const existingUser = duplicate && account ? findEditableUser(users, account) : undefined
  // #2240: the duplicate refusal describes the login field, as in the users-states mockup.
  const duplicateId = useId()
  const duplicateShown = !!(error && existingUser && account)

  async function addVerifiedUser(verified: GithubAccount) {
    setDuplicate(false)
    try {
      await addUser(verified, role)
    } catch (cause) {
      setDuplicate(cause instanceof ApiHttpError && cause.status === 409 && refusalCode(cause) === 'user_exists')
      throw cause
    }
    onSaved()
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !pending) onClose() }}>
      <DialogContent className={cn(MODAL_SIZES.SM, 'w-[calc(100%_-_2rem)] max-w-[520px] rounded-lg')}>
        <DialogHeader>
          <DialogTitle>Add user</DialogTitle>
          <DialogDescription>Check the GitHub account before granting access.</DialogDescription>
        </DialogHeader>
        <form className="space-y-4" onSubmit={(event) => {
          event.preventDefault()
          if (account) {
            void save(addVerifiedUser)
          } else {
            void check()
          }
        }}>
          <div className="grid gap-3 sm:grid-cols-[2fr_1fr]">
            <label className="space-y-1 text-sm font-medium">
              GitHub login
              <Input value={login} required autoComplete="off" disabled={!!pending}
                aria-describedby={duplicateShown ? duplicateId : undefined} aria-invalid={duplicateShown || undefined}
                className={duplicateShown ? 'border-destructive' : undefined} onChange={(event) => {
                setDuplicate(false)
                changeLogin(event.target.value)
              }} />
            </label>
            <label className="space-y-1 text-sm font-medium">
              Role
              <select className="flex h-9 w-full rounded-md border bg-background px-2 text-sm" value={role} disabled={!!pending}
                onChange={(event) => setRole(event.target.value === 'admin' ? 'admin' : 'member')}>
                <option value="member">member</option>
                <option value="admin">admin</option>
              </select>
            </label>
          </div>
          {account && <AccountPreview account={account} />}
          {error && <p role="alert" id={duplicateShown ? duplicateId : undefined} className="rounded-md bg-destructive/10 p-3 text-sm text-destructive">
            {existingUser && account ? <>
              {account.login} is already a user.{' '}
              <Button type="button" variant="link" className="h-auto whitespace-normal break-words p-0 underline"
                onClick={() => onOpenExisting(existingUser)}>
                Open {existingUser.github_login ?? existingUser.display_name}
              </Button>
            </> : error}
          </p>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={!!pending} onClick={onClose}>Cancel</Button>
            <Button type="submit" disabled={!login.trim() || !!pending}>
              {pending === 'save' ? 'Adding…' : pending === 'preview' ? 'Checking…'
                : account ? `Add ${account.login}` : error ? 'Check again' : 'Check account'}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
