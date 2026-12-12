import { Link } from 'react-router-dom'

import { anchor } from '@/features/factory/components/styles'

export function ReadOnlyNotice({ id, reason, addSelfPresetId }: {
  id: string
  reason: string | null
  addSelfPresetId?: number
}) {
  if (!reason) return null
  return (
    <div className="flex flex-wrap items-baseline gap-x-2 gap-y-1 text-sm text-muted-foreground">
      <p id={id}>{reason}</p>
      {addSelfPresetId !== undefined && (
        <Link className={anchor} to={`/teams/${addSelfPresetId}#directors`}>Add yourself as a Director</Link>
      )}
    </div>
  )
}
