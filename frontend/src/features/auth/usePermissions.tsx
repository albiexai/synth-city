import { createContext, useContext, useEffect, useMemo, type ReactNode } from 'react'
import { onApiWrite, PERMISSIONS_REFRESH_EVENT } from '@/lib/api'
import { type DirectorCredential, storedCredential } from '@/lib/authHeaders'
import type { UserIdentity } from './types'
import { refreshAuth, requestAuthRefresh, useAuthState } from './useSession'

/**
 * Who may act (R5). `settings` is admins. A route's
 * `agent_or_team_director` is asked as `team_director`; with no team given that means admins only, as on the backend.
 */
export type Holder = 'admin' | 'team_director' | 'any_user' | 'settings'
export type PermissionsMode = 'emergency_key' | 'session' | 'signed_out'

export interface Permissions {
  mode: PermissionsMode
  role: 'admin' | 'member' | null
  /** A stored session whose role is still being read for the first time. A read that failed ends it. */
  rolePending?: boolean
  canAct(holder: Holder, presetId?: number): boolean
  /** One plain sentence saying why not, or null when the action is allowed. */
  whyNot(holder: Holder, presetId?: number): string | null
  refresh(): Promise<void>
}

const ADMIN_ONLY = 'Only an admin can do this.'
const DIRECTORS_ONLY = 'You are not a Director of this team.'
const SIGN_IN = 'Sign in to do this.'

/** An identity whose rules can be applied; anything else counts as unknown. */
function usable(me: UserIdentity | null): me is UserIdentity {
  if (!me || (me.role !== 'admin' && me.role !== 'member')) return false
  const directed = me.directed_preset_ids
  return directed === 'all' || (Array.isArray(directed) && directed.every((id) => Number.isInteger(id)))
}

function reason(mode: PermissionsMode, known: boolean, me: UserIdentity | null, holder: Holder, presetId?: number): string | null {
  if (mode === 'emergency_key') return null
  // R3 (V1 review 1038): while a read is pending, or after it failed, nothing is known, so everything is enabled.
  if (!known) return null
  if (mode === 'signed_out') return SIGN_IN
  if (!usable(me)) return null
  if (holder === 'any_user') return null
  if (holder === 'admin' || holder === 'settings') return me.role === 'admin' ? null : ADMIN_ONLY
  // team_director: with no team given, admins only (R5); with a team, its Directors.
  if (presetId === undefined) return me.role === 'admin' ? null : ADMIN_ONLY
  const directed = me.directed_preset_ids
  return directed === 'all' || directed.includes(presetId) ? null : DIRECTORS_ONLY
}

/** What a component gets with no provider above it: everything is refused (#3301). Exported for the test opt-in. */
// eslint-disable-next-line react-refresh/only-export-components
export const OUTSIDE_PROVIDER: Permissions = {
  mode: 'signed_out', role: null, canAct: () => false, whyNot: () => SIGN_IN, refresh: async () => undefined,
}
const PermissionsContext = createContext<Permissions>(OUTSIDE_PROVIDER)

/** Writes after which who may act can have changed: users, and a team's Directors. */
const PERMISSION_WRITES = /^(users(\/|$)|agent-teams\/presets\/\d+\/directors(\/|$))/
const writtenPath = (endpoint: string) => endpoint.replace(/^\/+/, '').replace(/^api\/v1\//, '').split('?')[0]

/** Holds the permissions for the whole app, and reads them again on focus, on a 403, and after a users or Directors write. */
export function PermissionsProvider({ children }: { children: ReactNode }) {
  const { status, statusFailed, me, session, key, known, identityReadFinished } = useAuthState()
  useEffect(() => {
    const refresh = () => { void requestAuthRefresh() }
    // A 403 is told apart from a change, so a refusal of the refresh's own read never starts another round.
    const refused = () => { void requestAuthRefresh('refusal') }
    window.addEventListener('focus', refresh)
    window.addEventListener(PERMISSIONS_REFRESH_EVENT, refused)
    const stopWrites = onApiWrite((endpoint) => { if (endpoint && PERMISSION_WRITES.test(writtenPath(endpoint))) refresh() })
    return () => {
      window.removeEventListener('focus', refresh)
      window.removeEventListener(PERMISSIONS_REFRESH_EVENT, refused)
      stopWrites()
    }
  }, [])
  const value = useMemo<Permissions>(() => {
    const mode: PermissionsMode = session ? 'session' : key ? 'emergency_key' : 'signed_out'
    const rolePending = session && !usable(me) && !identityReadFinished && !(status === null && statusFailed)
    return {
      mode,
      rolePending,
      role: (mode === 'session' || mode === 'emergency_key') && usable(me) ? me.role : null,
      canAct: (holder, presetId) => reason(mode, known, me, holder, presetId) === null,
      whyNot: (holder, presetId) => reason(mode, known, me, holder, presetId),
      refresh: refreshAuth,
    }
  }, [status, statusFailed, session, key, me, known, identityReadFinished])
  return <PermissionsContext.Provider value={value}>{children}</PermissionsContext.Provider>
}

/** What this tab may do. */
// eslint-disable-next-line react-refresh/only-export-components
export function usePermissions(): Permissions {
  return useContext(PermissionsContext)
}

/** Whether the first /auth/status has still to answer. This also starts that read, or joins the one that runs. */
function useFirstStatusPending(): boolean {
  const { status, statusFailed } = useAuthState()
  const pending = status === null && !statusFailed
  useEffect(() => {
    if (pending) void requestAuthRefresh('credential')
  }, [pending])
  return pending
}

/** Whether the role is still being read for the first time. A read that failed ends the wait: the server then decides. */
// eslint-disable-next-line react-refresh/only-export-components
export function useRolePending(): boolean {
  const { status, session, me, identityReadFinished } = useAuthState()
  const statusPending = useFirstStatusPending()
  return statusPending || (status !== null && session && !usable(me) && !identityReadFinished)
}

/** Background admin reads hold during sign-in discovery and for known members. */
// eslint-disable-next-line react-refresh/only-export-components
export function useAdminReadAccess(): boolean {
  const { status, statusFailed, session, key, me, identityReadFinished } = useAuthState()
  useFirstStatusPending()
  if (status === null) return statusFailed // #2221: let the reads answer when the first status is unavailable.
  if (!session) return key
  // Let the server answer after an identity read finishes without a usable role.
  return usable(me) ? me.role === 'admin' : identityReadFinished
}

/** The credential this tab holds now, for UI logic: the session first, else the Director key, else none (R1). */
// eslint-disable-next-line react-refresh/only-export-components
export function useDirectorCredential(): DirectorCredential | null {
  useAuthState()
  return storedCredential()
}
