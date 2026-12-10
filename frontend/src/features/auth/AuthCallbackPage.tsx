import { useEffect, useRef } from 'react'
import { useNavigate } from 'react-router-dom'
import { clearOperatorToken } from '@/features/agent-teams/operatorAuth'
import { ApiHttpError, signedIn } from '@/lib/api'
import { clearPending, completeWebSignin, readPending, stateClaims } from './api'
import { refreshCredentials } from './useSession'

// #2088 (S2-d1): GitHub sends the browser back here with `code` and `state` (step 2 plan Task 4 and R3).
// The code and state leave the address bar before anything else happens, so they never reach history, a bookmark or
// a later page's referrer. A state that does not carry this tab's own nonce is refused without a request: it is a
// login started elsewhere (login CSRF), or one this tab never started.

/** Read the callback query once and strip it from the address bar. */
function takeCallbackQuery(): { code: string | null; state: string | null; error: string | null } {
  const query = new URLSearchParams(window.location.search)
  window.history.replaceState(window.history.state, '', window.location.pathname)
  return { code: query.get('code'), state: query.get('state'), error: query.get('error') }
}

export function AuthCallbackPage() {
  const navigate = useNavigate()
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    const { code, state, error } = takeCallbackQuery()
    const pending = readPending()
    clearPending()
    const refuse = (reason: string) => {
      void navigate(`/sign-in?${new URLSearchParams({ error: reason, returnTo: pending?.returnTo ?? '/' })}`, { replace: true })
    }
    if (error === 'access_denied') { refuse('signin_cancelled'); return }
    const claims = state ? stateClaims(state) : null
    if (!code || !state || !pending || !claims || claims.nonce !== pending.nonce || claims.challenge !== pending.challenge) {
      refuse('github_state_invalid')
      return
    }
    completeWebSignin(code, state, pending.verifier).then(({ session_token }) => {
      // R4: storing the session also allows the next sign-in redirect.
      signedIn(session_token)
      // R9: a signed-in person acts as themself; a Director key stored in this tab earlier is dropped.
      clearOperatorToken()
      refreshCredentials()
      void navigate(pending.returnTo, { replace: true })
    }, (failure) => {
      refuse(failure instanceof ApiHttpError ? failure.detailCode ?? 'github_unavailable' : 'github_unavailable')
    })
  }, [navigate])

  return (
    <div className="flex min-h-dvh items-center justify-center bg-background px-4 text-foreground">
      <div role="status" className="max-w-105 space-y-1 text-center">
        <p className="text-base font-semibold">Finishing sign-in…</p>
        <p className="text-sm text-muted-foreground">The code from GitHub has been removed from the address bar.</p>
      </div>
    </div>
  )
}
