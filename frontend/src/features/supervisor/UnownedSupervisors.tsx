import { useRef, useState } from 'react'
import { Button } from '@/components/ui/button'
import { useObservation } from '@/features/factory/reads'
import type { FactoryUser } from '@/features/users/api'
import { formatServerTime } from '@/lib/serverTime'
import { assignSupervisorOwner, UNOWNED_SUPERVISORS } from './api'
import { supervisorErrorText, type ErrorText } from './errors'

interface UnownedSupervisor {
  id: number
  display_name: string
  last_used_at: string | null
}

export function UnownedSupervisors({ users, onAssigned }: { users: FactoryUser[]; onAssigned: () => Promise<void> }) {
  const inventory = useObservation<UnownedSupervisor[]>(UNOWNED_SUPERVISORS, false)
  const [choices, setChoices] = useState<Record<number, string>>({})
  const [assigning, setAssigning] = useState<number | null>(null)
  const [error, setError] = useState<ErrorText | null>(null)
  const inFlight = useRef(false)

  async function assign(id: number, userId: number) {
    if (inFlight.current) return
    inFlight.current = true
    setAssigning(id)
    setError(null)
    try {
      await assignSupervisorOwner(id, userId)
      await Promise.all([inventory.refresh(), onAssigned()])
    } catch (failure) {
      setError(supervisorErrorText(failure))
    } finally {
      inFlight.current = false
      setAssigning(null)
    }
  }

  const notice = error ?? (inventory.error && supervisorErrorText(inventory.error))
  return (
    <section aria-label="Supervisors with no owner" className="space-y-3 rounded-lg border bg-card p-4">
      <header className="space-y-1">
        <h2 className="text-base font-semibold">Supervisors with no owner</h2>
        <p className="text-sm text-muted-foreground">Assign an owner to a Supervisor that works through Mail.</p>
      </header>
      {notice && <div role="alert" className="space-y-1 rounded-md border border-destructive/50 bg-destructive/10 p-3 text-sm">
        <p className="font-semibold text-destructive">{notice.title}</p>
        {notice.detail && <p>{notice.detail}</p>}
      </div>}
      {!notice && inventory.data === null && <p className="text-sm text-muted-foreground">Reading unowned Supervisors…</p>}
      {inventory.data?.length === 0 && <p className="text-sm text-muted-foreground">Every Supervisor has an owner.</p>}
      {inventory.data?.map((row) => (
        <div key={row.id} className="flex flex-wrap items-center gap-2 border-t pt-3">
          <div className="min-w-0 flex-1 basis-44">
            <p className="break-words font-semibold">{row.display_name}</p>
            <p className="text-sm text-muted-foreground">
              {row.last_used_at ? `External · last check-in ${formatServerTime(row.last_used_at)}` : 'External'}
            </p>
          </div>
          <select aria-label={`Owner for ${row.display_name}`} value={choices[row.id] ?? ''} disabled={assigning !== null}
            className="max-w-full rounded-md border bg-background p-2 text-sm"
            onChange={(event) => setChoices((current) => ({ ...current, [row.id]: event.target.value }))}>
            <option value="">Choose an owner</option>
            {users.map((user) => <option value={user.id} key={user.id}>{user.display_name || user.github_login}</option>)}
          </select>
          <Button type="button" size="sm" variant="outline" disabled={!choices[row.id] || assigning !== null}
            onClick={() => void assign(row.id, Number(choices[row.id]))}>{assigning === row.id ? 'Assigning…' : 'Assign'}</Button>
        </div>
      ))}
    </section>
  )
}
