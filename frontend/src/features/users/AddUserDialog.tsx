import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { MODAL_SIZES } from '@/lib/constants'
import { cn } from '@/lib/utils'
import { AccountPreview } from './AccountPreview'
import { addUser, type UserRole } from './api'
import { useAccountPreview } from './useAccountPreview'

export function AddUserDialog({ onClose, onSaved }: { onClose: () => void; onSaved: () => void }) {
  const [role, setRole] = useState<UserRole>('member')
  const { login, account, pending, error, changeLogin, check, save } = useAccountPreview()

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
            void save(async (verified) => { await addUser(verified, role); onSaved() })
          } else {
            void check()
          }
        }}>
          <div className="grid gap-3 sm:grid-cols-[2fr_1fr]">
            <label className="space-y-1 text-sm font-medium">
              GitHub login
              <Input value={login} required autoComplete="off" disabled={!!pending} onChange={(event) => changeLogin(event.target.value)} />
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
          {error && <p role="alert" className="rounded-md bg-destructive/10 p-3 text-sm text-destructive">{error}</p>}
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
