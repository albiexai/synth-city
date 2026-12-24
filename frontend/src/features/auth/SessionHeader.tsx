import { KeyRound, LogOut } from 'lucide-react'
import { flushSync } from 'react-dom'
import { useLocation, useNavigate } from 'react-router-dom'
import { clearNavStorage } from '@/components/layout/navTable'
import { recentsCleared } from '@/components/layout/recentPages'
import { Button } from '@/components/ui/button'
import { clearOperatorToken } from '@/features/agent-teams/operatorAuth'
import { endSession } from '@/lib/api'
import { goAsNewPerson, refreshCredentials, signInPath, useAuthState } from './useSession'

// #2088 (S2-d1): who the header says is using the page (mockup header-states.html). With sign-in off it shows nothing,
// so today's header is unchanged.

const initials = (name: string) =>
  name.split(/[\s_.-]+/).filter(Boolean).slice(0, 2).map((part) => part[0]!.toUpperCase()).join('') || '?'

export function SessionHeader() {
  const navigate = useNavigate()
  const location = useLocation()
  const { status, statusFailed, me, session, key } = useAuthState()
  // #2284, #2642: a stored session or key keeps its way out when /auth/status failed. While the status is still pending nothing shows,
  // so a factory with sign-in off never flashes the header.
  if (!status?.signin_enabled && !(statusFailed && (session || key))) return null

  // #2284: a stored session always has its way out, also when /auth/me failed and the name and role are not known.
  if (session) {
    const login = me ? (me.github_login ?? me.display_name) : null
    const leave = async () => {
      // #2202: leave the page first, so its reads stop (flushSync commits the route change before returning); then end
      // the session, which also refuses any request still trying to start. See endSession for the order it keeps.
      flushSync(() => { void navigate('/sign-in', { replace: true }) })
      // The open sections and the recent pages belong to the person who leaves. They go before the revoke, which can
      // take several seconds, so a tab that closes meanwhile leaves nothing for the next person.
      clearNavStorage()
      recentsCleared()
      const result = await endSession()
      if (status?.remembered_sessions || result === 'kept') goAsNewPerson(result === 'ended' ? '/sign-in' : signInPath('/', `signout_${result}`), navigate)
      refreshCredentials()
    }
    return (
      <div role="group" aria-label={me && login ? `Signed in as ${login}, ${me.role}` : 'Signed in'} className="flex shrink-0 items-center gap-2 sm:min-w-0 sm:shrink">
        {me && login && <>
          <span aria-hidden="true" className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/15 text-xs font-semibold text-primary">
            {initials(login)}
          </span>
          <span className="hidden min-w-0 truncate text-sm sm:inline">
            <span className="font-medium">{login}</span> <span className="text-muted-foreground">· {me.role}</span>
          </span>
        </>}
        {/* Below sm the button shows its icon only, so the header fits a 390 px phone. */}
        <Button variant="outline" size="sm" onClick={leave} aria-label="Sign out" title="Sign out" className="w-8 shrink-0 gap-1.5 px-0 sm:w-auto sm:px-3">
          <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
          <span className="hidden sm:inline">Sign out</span>
        </Button>
      </div>
    )
  }

  if (!session && key) {
    return (
      <div role="group" aria-label="Using the emergency key" className="flex shrink-0 items-center gap-2 sm:min-w-0 sm:shrink">
        <span className="hidden min-w-0 items-center gap-1.5 truncate text-sm text-muted-foreground sm:inline-flex">
          <KeyRound className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          Emergency key · actions audited as such
        </span>
        <Button variant="outline" size="sm" aria-label="Forget key" title="Forget the emergency key" className="w-8 shrink-0 gap-1.5 px-0 sm:w-auto sm:px-3" onClick={() => {
          clearOperatorToken()
          goAsNewPerson(signInPath(`${location.pathname}${location.search}${location.hash}`), navigate)
          refreshCredentials()
        }}>
          <KeyRound className="h-3.5 w-3.5 sm:hidden" aria-hidden="true" />
          <span className="hidden sm:inline">Forget key</span>
        </Button>
      </div>
    )
  }
  return null
}
