import { KeyRound, LogOut } from 'lucide-react'
import { useLocation, useNavigate } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { clearOperatorToken } from '@/features/agent-teams/operatorAuth'
import { clearUserSession } from '@/lib/api'
import { signOut } from './api'
import { refreshCredentials, signInPath, useAuthState } from './useSession'

// #2088 (S2-d1): who the header says is using the page (mockup header-states.html). With sign-in off it shows nothing,
// so today's header is unchanged.

const initials = (name: string) =>
  name.split(/[\s_.-]+/).filter(Boolean).slice(0, 2).map((part) => part[0]!.toUpperCase()).join('') || '?'

export function SessionHeader() {
  const navigate = useNavigate()
  const location = useLocation()
  const { status, me, session, key } = useAuthState()
  if (!status?.signin_enabled) return null

  if (session && me) {
    const login = me.github_login ?? me.display_name
    const leave = async () => {
      // The local session ends whatever the server answers; a failed call leaves only an expiring server-side row.
      await signOut().catch(() => undefined)
      clearUserSession()
      void navigate('/sign-in', { replace: true })
      refreshCredentials()
    }
    return (
      <div role="group" aria-label={`Signed in as ${login}, ${me.role}`} className="flex min-w-0 items-center gap-2">
        <span aria-hidden="true" className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-primary/15 text-xs font-semibold text-primary">
          {initials(login)}
        </span>
        <span className="hidden min-w-0 truncate text-sm sm:inline">
          <span className="font-medium">{login}</span> <span className="text-muted-foreground">· {me.role}</span>
        </span>
        <Button variant="outline" size="sm" onClick={leave} className="shrink-0 gap-1.5">
          <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
          Sign out
        </Button>
      </div>
    )
  }

  if (!session && key) {
    return (
      <div role="group" aria-label="Using the emergency key" className="flex min-w-0 items-center gap-2">
        <span className="hidden min-w-0 items-center gap-1.5 truncate text-sm text-muted-foreground sm:inline-flex">
          <KeyRound className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
          Emergency key · actions audited as such
        </span>
        <KeyRound className="h-3.5 w-3.5 shrink-0 text-muted-foreground sm:hidden" aria-label="Emergency key" />
        <Button variant="outline" size="sm" className="shrink-0" onClick={() => {
          clearOperatorToken()
          void navigate(signInPath(`${location.pathname}${location.search}${location.hash}`), { replace: true })
          refreshCredentials()
        }}>
          Forget key
        </Button>
      </div>
    )
  }
  return null
}
