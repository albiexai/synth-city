import { type FormEvent, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ApiHttpError, apiErrorMessage, discardSession } from '@/lib/api'
import { completeLocalSignin } from './api'
import { finishSignin, useAuthState } from './useSession'

// SI-A9 (#2642): sign in with the one-time code that `synth-city sign-in` prints on the factory's own computer.

const codeIn = (hash: string) => new URLSearchParams(hash.replace(/^#/, '')).get('code')

export function LocalSignIn({ returnTo, signingOut }: { returnTo: string; signingOut: boolean }) {
  const navigate = useNavigate()
  const { pathname, search, hash } = useLocation()
  const { status } = useAuthState()
  // The code from the link is held here only, in memory.
  const [linkCode, setLinkCode] = useState<string | null>(null)
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  // Whoever leaves the page, by Back, "Sign out" or "Forget key", no longer wants the answer of a sign-in still running.
  const left = useRef(false)
  useEffect(() => {
    left.current = false
    return () => { left.current = true }
  }, [])

  // The code leaves the address before the page sends a request: a layout effect runs before every effect, and those send
  // them. It follows the hash, because a link opened in a tab that already shows this page does not load it again.
  useLayoutEffect(() => {
    const found = codeIn(window.location.hash)
    if (found === null) return
    window.history.replaceState(window.history.state, '', `${window.location.pathname}${window.location.search}`)
    setLinkCode(found || null)
    setError(null)
  }, [hash])
  // The router keeps its own copy of the address, and returnTo is made from that copy.
  useEffect(() => {
    if (codeIn(hash) !== null) void navigate({ pathname, search }, { replace: true })
  }, [navigate, pathname, search, hash])

  if (status?.local_signin_available !== true) {
    // Until the status is known, a code can still be tried: the controller decides.
    if (linkCode === null) return null
    if (status) return <p role="alert" className="text-sm text-destructive">{apiErrorMessage({ detail: 'local_signin_requires_local_request' })}</p>
  }

  const code = linkCode ?? (typed.includes('#') ? codeIn(typed.slice(typed.indexOf('#'))) ?? '' : typed).trim()
  const submit = async (event: FormEvent) => {
    event.preventDefault()
    setBusy(true)
    setError(null)
    try {
      const { session_token } = await completeLocalSignin(code)
      if (left.current) return discardSession(session_token)
      finishSignin(session_token)
      void navigate(returnTo, { replace: true })
    } catch (failure) {
      const refused = failure instanceof ApiHttpError && failure.status < 500
      // A refused code is of no more use. Without an answer the same code may still work.
      if (refused) {
        setLinkCode((current) => current === code ? null : current)
        setTyped('')
      }
      setError(refused ? failure.message : 'The factory did not answer. Try again.')
      setBusy(false)
    }
  }

  return (
    <form className="space-y-3" onSubmit={submit}>
      <h2 className="text-sm font-semibold">Sign in as the first admin on this computer</h2>
      {linkCode === null && <>
        <p className="text-sm text-muted-foreground">
          Run <code className="rounded bg-muted px-1 py-0.5 text-foreground">synth-city sign-in</code> on the factory's computer. Then open its link, or paste the code here.
        </p>
        <Input aria-label="Code or link" placeholder="Code or link" autoComplete="off" autoCapitalize="none" spellCheck={false}
          className="h-12 sm:h-11" value={typed} onChange={(event) => setTyped(event.target.value)} />
      </>}
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      <Button type="submit" className="h-12 w-full rounded-lg text-[15px] max-sm:shadow-none sm:h-11 sm:rounded-md sm:text-sm" disabled={!code || busy || signingOut}>
        {signingOut ? 'Signing out…' : busy ? 'Signing in…' : 'Sign in'}
      </Button>
    </form>
  )
}
