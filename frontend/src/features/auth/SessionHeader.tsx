import { useRef, useState } from 'react'
import { ChevronDown, KeyRound, LogOut } from 'lucide-react'
import { flushSync } from 'react-dom'
import { useLocation, useNavigate } from 'react-router-dom'
import { clearNavStorage } from '@/components/layout/navTable'
import { recentsCleared } from '@/components/layout/recentPages'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription,
  AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { RowMenu } from '@/features/agent-mail/RowMenu'
import { clearOperatorToken } from '@/features/agent-teams/operatorAuth'
import { endSession, revokeEverywhere, revokeSession } from '@/lib/api'
import { isBlocked } from '@/lib/pageCredential'
import { noteEnded } from './api'
import { goAsNewPerson, refreshCredentials, signInPath, useAuthState } from './useSession'

// #2088 (S2-d1): who the header says is using the page (mockup header-states.html). With nothing held it shows nothing.

const initials = (name: string) =>
  name.split(/[\s_.-]+/).filter(Boolean).slice(0, 2).map((part) => part[0]!.toUpperCase()).join('') || '?'

export function SessionHeader() {
  const navigate = useNavigate()
  const location = useLocation()
  const { status, statusFailed, me, session, key } = useAuthState()
  const [asking, setAsking] = useState(false)
  const group = useRef<HTMLDivElement>(null)
  // #2284, #2642: a stored session or key keeps its way out when /auth/status failed. While the status is still pending nothing shows.
  if (!status && !(statusFailed && (session || key))) return null

  // #2284: a stored session always has its way out, also when /auth/me failed and the name and role are not known.
  if (session) {
    const login = me ? (me.github_login ?? me.display_name) : null
    const leave = async (everywhere = false) => {
      // #2202: leave the page first, so its reads stop (flushSync commits the route change before returning); then end
      // the session, which also refuses any request still trying to start. See endSession for the order it keeps.
      flushSync(() => { void navigate('/sign-in', { replace: true }) })
      // The open sections and the recent pages belong to the person who leaves. They go before the revoke, which can
      // take several seconds, so a tab that closes meanwhile leaves nothing for the next person.
      clearNavStorage()
      recentsCleared()
      // Only a 2xx says that the factory did it. The next page tells the person.
      const outcome = await endSession(everywhere ? revokeEverywhere : revokeSession, everywhere)
      const ended = outcome === 'ended'
      if (ended && everywhere) noteEnded('everywhere')
      // Without the offer nothing changes, and a blocked page says it itself.
      else if (ended && status?.remembered_sessions && !isBlocked()) noteEnded('session')
      const reason = ended ? null : everywhere ? 'everywhere_unconfirmed' : outcome ?? 'unconfirmed'
      if (status?.remembered_sessions) goAsNewPerson(reason ? `/sign-in?reason=${reason}` : '/sign-in', navigate)
      refreshCredentials()
    }
    return (
      <div ref={group} role="group" data-session-controls aria-label={me && login ? `Signed in as ${login}, ${me.role}` : 'Signed in'} className="flex shrink-0 items-center gap-2 sm:min-w-0 sm:shrink">
        {me && login && <>
          <span aria-hidden="true" className="hidden h-7 w-7 shrink-0 sm:flex items-center justify-center rounded-full bg-primary/15 text-xs font-semibold text-primary">
            {initials(login)}
          </span>
          <span className="hidden min-w-0 truncate text-sm sm:inline">
            <span className="font-medium">{login}</span> <span className="text-muted-foreground">· {me.role}</span>
          </span>
        </>}
        {/* Below sm the initials are hidden and the button shows its icon only, so the header fits a 320 px phone. */}
        {status?.remembered_sessions ? (
          <RowMenu
            label="Sign out options"
            items={[{ label: 'Sign out', onSelect: () => void leave() }, { label: 'Sign out everywhere', onSelect: () => setAsking(true) }]}
            className="flex h-8 w-8 shrink-0 items-center justify-center gap-1.5 text-xs font-medium sm:w-auto sm:px-3"
          >
            <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Sign out</span>
            <ChevronDown className="hidden h-3.5 w-3.5 sm:block" aria-hidden="true" />
          </RowMenu>
        ) : (
          <Button variant="outline" size="sm" onClick={() => void leave()} aria-label="Sign out" title="Sign out" className="w-8 shrink-0 gap-1.5 px-0 sm:w-auto sm:px-3">
            <LogOut className="h-3.5 w-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">Sign out</span>
          </Button>
        )}
        <AlertDialog open={asking} onOpenChange={setAsking}>
          <AlertDialogContent onCloseAutoFocus={(event) => { event.preventDefault(); group.current?.querySelector('button')?.focus() }}>
            <AlertDialogHeader>
              <AlertDialogTitle>Sign out everywhere?</AlertDialogTitle>
              <AlertDialogDescription>
                This ends all your sessions: in all browsers, on phones and in terminal clients. Your browser Mail and your
                open terminals end too. Supervisors and teams keep working.
                <span className="mt-2 block">Linked chats stay linked. Remove them on the Supervisor page.</span>
              </AlertDialogDescription>
            </AlertDialogHeader>
            <AlertDialogFooter>
              <AlertDialogCancel>Cancel</AlertDialogCancel>
              <AlertDialogAction onClick={() => void leave(true)}>Sign out everywhere</AlertDialogAction>
            </AlertDialogFooter>
          </AlertDialogContent>
        </AlertDialog>
      </div>
    )
  }

  if (!session && key) {
    return (
      <div role="group" data-session-controls aria-label="Using the emergency key" className="flex shrink-0 items-center gap-2 sm:min-w-0 sm:shrink">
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
