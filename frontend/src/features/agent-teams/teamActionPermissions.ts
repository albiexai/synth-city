import { useCallback, useId, useLayoutEffect, useRef } from 'react'

import { type Holder, usePermissions } from '@/features/auth/usePermissions'

/** One notice and one guard can cover all controls in a panel with the same authority. */
export function useTeamAction(holder: Holder, presetId?: number) {
  const permissions = usePermissions()
  const id = useId()
  const reason = permissions.whyNot(holder, presetId)
  const latest = useRef(reason)
  useLayoutEffect(() => { latest.current = reason }, [reason])

  const isAllowed = useCallback(() => latest.current === null, [])
  const assertAllowed = useCallback(() => {
    if (latest.current !== null) throw new Error(latest.current)
  }, [])

  return {
    id,
    reason,
    addSelfPresetId: holder === 'team_director' && permissions.role === 'admin' ? presetId : undefined,
    aria: reason ? {
      'aria-disabled': true as const,
      'aria-describedby': id,
      style: { opacity: 0.55, cursor: 'not-allowed' },
    } : undefined,
    allowed: reason === null,
    isAllowed,
    assertAllowed,
    run: (action: () => void) => {
      if (latest.current === null) action()
    },
  }
}
