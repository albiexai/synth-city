import { type FormEvent, type Ref, useEffect, useImperativeHandle, useLayoutEffect, useRef, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { ApiHttpError, apiErrorMessage, discardSession } from '@/lib/api'
import { cancelRemember, isStopped } from '@/lib/pageCredential'
import { completeLocalSignin } from './api'
import { KeepSignedIn } from './KeepSignedIn'
import { finishSignin, useAuthState } from './useSession'

// SI-A9 (#2642): sign in with the one-time code that `synth-city sign-in` prints on the factory's own computer.

const codeIn = (hash: string) => new URLSearchParams(hash.replace(/^#/, '')).get('code')

/** Cancels a sign-in that is still running. Without one it does nothing, so a code from the link stays. */
export type LocalSignInHandle = { cancel: () => void }

export function LocalSignIn({ returnTo, signingOut, ref }: { returnTo: string; signingOut: boolean; ref?: Ref<LocalSignInHandle> }) {
  const navigate = useNavigate()
  const { pathname, search, hash } = useLocation()
  const { status } = useAuthState()
  // The code from the link is held here only, in memory.
  const [linkCode, setLinkCode] = useState<string | null>(null)
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Another project can later use the address of a development server, and read what the browser kept for this one.
  const [ticked, setTicked] = useState(!import.meta.env.DEV)
  const offered = status?.remembered_sessions === true

  // The sign-in whose answer may still be used. Whoever leaves the page, or chooses something else on it, wants it no more.
  const running = useRef<symbol | null>(null)
  useEffect(() => () => { running.current = null; cancelRemember() }, [])
  useImperativeHandle(ref, () => ({
    cancel: () => {
      if (running.current === null) return
      running.current = null
      cancelRemember()
      setLinkCode(null)
      setTyped('')
      setBusy(false)
      setError('This sign-in was cancelled. Run synth-city sign-in for a new code.')
    },
  }), [])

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
    const attempt = Symbol('sign-in')
    running.current = attempt
    setBusy(true)
    setError(null)
    try {
      const remember = offered && ticked
      const { session_token, user } = await completeLocalSignin(code, remember)
      if (running.current !== attempt) return discardSession(session_token, remember)
      await finishSignin(session_token, returnTo, navigate, remember, user?.user_id)
      if (running.current === attempt && !isStopped()) setBusy(false)
    } catch (failure) {
      if (running.current !== attempt) return
      running.current = null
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
      {offered && <KeepSignedIn checked={ticked} disabled={busy || signingOut} onChange={setTicked} />}
      <Button type="submit" className="h-12 w-full rounded-lg text-[15px] max-sm:shadow-none sm:h-11 sm:rounded-md sm:text-sm" disabled={!code || busy || signingOut}>
        {signingOut ? 'Signing out…' : busy ? 'Signing in…' : 'Sign in'}
      </Button>
    </form>
  )
}
