import { useCallback, useId, useLayoutEffect, useRef } from 'react'

import type { DirectorCredential } from '@/lib/authHeaders'
import { ApiHttpError } from '@/lib/api'
import { clearOperatorToken } from './operatorAuth'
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

/** Check the team and its current permission on both sides of each credential prompt. */
export async function runTeamActionWithCredential<Result>(
  request: (retry: boolean) => Promise<DirectorCredential | null>,
  action: (credential: DirectorCredential) => Promise<Result>,
  assertCurrentTeam: () => void,
  permission?: { assertAllowed: () => void },
): Promise<Result> {
  for (let attempt = 0; attempt < 2; attempt++) {
    assertCurrentTeam()
    permission?.assertAllowed()
    const credential = await request(attempt > 0)
    assertCurrentTeam()
    if (!credential) throw new Error('The Director key is required for this action.')
    permission?.assertAllowed()
    try {
      const result = await action(credential)
      assertCurrentTeam()
      return result
    } catch (error) {
      assertCurrentTeam()
      if (!(error instanceof ApiHttpError) || error.status !== 401) throw error
      // Only a rejected key can open the key prompt again (R1).
      if (credential.kind === 'session') throw error
      clearOperatorToken()
      if (attempt === 1) throw error
    }
  }
  throw new Error('The Director key was rejected.')
}
