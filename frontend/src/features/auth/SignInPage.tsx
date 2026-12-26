import { type ReactNode, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { OperatorTokenDialog } from '@/features/agent-teams/OperatorTokenDialog'
import { clearOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { afterSignins, ApiHttpError, apiErrorMessage, endSession, revokeEverywhere, revokeSession, signOutRunning, SIGNING_OUT_EVENT } from '@/lib/api'
import { askedEverywhere, getUserSession, isBlocked, isStopped, sessionToRevoke, signOutEnded, subscribePage } from '@/lib/pageCredential'
import { loadPage } from '@/lib/pageLoad'
import { fetchMe, sameOriginPath, startWebSignin, takeEnded, type Ended } from './api'
import { ContinueAs } from './ContinueAs'
import { KeepSignedIn } from './KeepSignedIn'
import { LocalSignIn, type LocalSignInHandle } from './LocalSignIn'
import { goAsNewPerson, refreshCredentials, useAuthState, useTabOnlyPath } from './useSession'

// #2088 (S2-d1): the sign-in page (mockups sign-in.html, sign-in-phone.html and sign-in-states.html). It names the
// product only, never the factory (R13).
const PRODUCT = 'Albiex Synth City'
const signInAction = 'h-12 w-full rounded-lg text-[15px] max-sm:shadow-none sm:h-11 sm:rounded-md sm:text-sm'

type Notice = { title: string; text: string; done?: boolean; retry?: 'again' | 'different'; keyFirst?: boolean }

const ENDED: Record<Ended, Notice> = {
  session: { title: 'Signed out', text: 'The factory has ended your session.', done: true },
  everywhere: { title: 'Signed out everywhere', text: 'The factory has ended all your sessions.', done: true },
}
const NEVER_READ = 'If you were signed in, that session may still be valid.'

/** The plain-words state for a refusal code or a reason. A code the page does not know reads as "start again". */
function noticeFor(error: string | null, reason: string | null, required: boolean | undefined): Notice | null {
  if (error === 'not_admitted') {
    // The mockup names the GitHub login here; the backend returns only the code (R2: nothing about an unknown account
    // is kept or returned), so the page says "the GitHub account you used".
    return {
      title: 'This GitHub account is not admitted',
      text: "The GitHub account you signed in with hasn't been added here. Ask an admin to add you on the Users page, then sign in again.",
      retry: 'different',
    }
  }
  if (error === 'github_unavailable') {
    return { title: "GitHub didn't answer", text: 'Try again in a minute. If GitHub is down, use the emergency key.', retry: 'again' }
  }
  if (error === 'signin_misconfigured') {
    return {
      title: "Sign-in isn't set up correctly",
      text: 'An admin needs to check the GitHub OAuth app settings. The Installation page shows what is wrong.',
      keyFirst: true,
    }
  }
  if (error === 'signin_cancelled') {
    return { title: 'Sign-in was cancelled', text: 'GitHub did not complete the sign-in. Start again when you are ready.' }
  }
  if (error) {
    const known = apiErrorMessage({ detail: error }, '')
    return { title: "Sign-in didn't finish", text: known && known !== error ? known : 'This sign-in is no longer valid. Start again.' }
  }
  if (sessionToRevoke() === undefined) return null  // The page could never read its session, so it does not know that.
  if (reason === 'signed_out') {
    return { title: "You've been signed out", text: 'Your session ended. Sign in again to continue where you were.' }
  }
  // Only a factory that requires sign-in answers these (without its status we cannot know), and not about a later session.
  if (required === false || getUserSession() !== null) return null
  if (reason === 'refused') {
    return { title: 'Signed out here', text: 'The factory refused the request, so the session may still be valid there.' }
  }
  if (reason === 'unreachable') {
    return { title: 'Signed out here', text: 'The factory could not be reached or had an error, so the session may still be valid there.' }
  }
  if (reason === 'unconfirmed') {  // There was no session to end, or a page of an earlier version asks.
    return { title: 'Signed out here', text: 'The factory did not confirm it, so the session may still be valid there.' }
  }
  if (reason === 'everywhere_unconfirmed') {
    return {
      title: 'Signed out here',
      text: 'The factory did not confirm it, so all your sessions, also this one, may still be valid. Sign in and choose "Sign out everywhere" again.',
    }
  }
  return null
}

function GitHubMark({ className = '' }: { className?: string }) {
  return (
    <svg aria-hidden="true" viewBox="0 0 16 16" className={`h-4 w-4 fill-current ${className}`}>
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z" />
    </svg>
  )
}

function Or() {
  return (
    <div className="hidden items-center gap-2.5 text-muted-foreground sm:flex" aria-hidden="true">
      <span className="h-px flex-1 bg-border" /><span className="text-xs">or</span><span className="h-px flex-1 bg-border" />
    </div>
  )
}

function subscribeSigningOut(listener: () => void): () => void {
  window.addEventListener(SIGNING_OUT_EVENT, listener)
  return () => window.removeEventListener(SIGNING_OUT_EVENT, listener)
}

/** The pages, or only a message: the browser refused a change of the stored sign-in (#2643), which nothing here ends, or it kept a new one from the other tabs. */
export function UnlessBlocked({ children }: { children: ReactNode }) {
  const blocked = useSyncExternalStore(subscribePage, isBlocked, () => false)
  const tabOnlyPath = useTabOnlyPath()
  return blocked ? <Blocked /> : tabOnlyPath !== null ? <ThisTabOnly path={tabOnlyPath} /> : children
}
function ThisTabOnly({ path }: { path: string }) {
  return (
    <main className="flex min-h-dvh items-center justify-center bg-background px-4 text-foreground">
      <div role="alert" className="w-full space-y-3 sm:max-w-105">
        <h1 className="text-xl font-bold">Signed in for this tab only</h1>
        <p className="text-sm text-muted-foreground">The browser did not let this page keep you signed in on this computer. Other tabs do not use this sign-in, and it ends here when you close the tab.</p>
        <Button className={signInAction} onClick={() => afterSignins(() => loadPage(path))}>Continue</Button>
      </div>
    </main>
  )
}
function Blocked() {
  const session = useSyncExternalStore(subscribePage, sessionToRevoke, () => null)
  const ended = useSyncExternalStore(subscribePage, signOutEnded, () => undefined)
  const everywhere = useSyncExternalStore(subscribePage, askedEverywhere, () => false)
  const signingOut = useSyncExternalStore(subscribeSigningOut, signOutRunning, () => false)
  return (
    <main className="flex min-h-dvh items-center justify-center bg-background px-4 text-foreground">
      <div role="alert" className="w-full space-y-3 sm:max-w-105">
        <h1 className="text-xl font-bold">Close this tab</h1>
        <p className="text-sm text-muted-foreground">The browser did not let this page read or change the stored sign-in, so the page has stopped.</p>
        {!signingOut && ended !== undefined && <p className="text-sm">{ended
          ? everywhere ? 'The factory has ended all your sessions.' : 'The factory has ended your session.'
          : everywhere ? 'You asked to sign out everywhere. The factory did not confirm it, so all your sessions, also this one, may still be valid.'
            : 'You asked to sign out. The factory did not confirm it, so the session may still be valid there.'}</p>}
        {session === undefined && <p className="text-sm">{NEVER_READ}</p>}
        {session && <Button className={signInAction} disabled={signingOut} onClick={() => void endSession(everywhere ? revokeEverywhere : revokeSession, everywhere)}>
          {signingOut ? 'Signing out…' : everywhere ? 'Sign out everywhere' : 'Sign out'}
        </Button>}
      </div>
    </main>
  )
}

export function SignInPage() {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const { status, statusFailed, key } = useAuthState()
  const returnTo = sameOriginPath(params.get('returnTo'))
  // Not from the address: anybody can write that. Not in noticeFor: the note can be taken only once.
  const [ended, setEnded] = useState<Ended | null>(null)
  // The page that signs out shows this page too, but the note is for the one that loads after it.
  useEffect(() => {
    if (isStopped()) return
    const [session, everywhere] = [takeEnded('session'), takeEnded('everywhere')]
    if (session || everywhere) setEnded(everywhere ? 'everywhere' : 'session')
  }, [])
  const notice = noticeFor(params.get('error'), params.get('reason'), status ? status.remembered_sessions === true : undefined)
    ?? (ended && status?.remembered_sessions && getUserSession() === null ? ENDED[ended] : null)
  const [starting, setStarting] = useState(false)
  const [startError, setStartError] = useState<string | null>(null)
  const [keepGitHub, setKeepGitHub] = useState(false)
  const localSignIn = useRef<LocalSignInHandle>(null)
  const [keyOpen, setKeyOpen] = useState(false)
  const [keyValue, setKeyValue] = useState('')
  const [keyError, setKeyError] = useState<string | null>(null)

  useEffect(() => { document.title = `Sign in · ${PRODUCT}` }, [])
  // #2202: while this tab signs out, no request may start, so the page waits with its buttons off.
  const signingOut = useSyncExternalStore(subscribeSigningOut, signOutRunning, () => false)

  // With sign-in off there is nothing to sign in to: every page works as before.
  if (status && !status.signin_enabled) return <Navigate replace to={returnTo} />

  const github = async (selectAccount = false) => {
    localSignIn.current?.cancel()
    setStarting(true)
    setStartError(null)
    try {
      await startWebSignin(returnTo, selectAccount, keepGitHub)
    } catch (error) {
      setStarting(false)
      setStartError(error instanceof Error ? error.message : 'Sign-in could not start. Try again.')
    }
  }

  const submitKey = async () => {
    localSignIn.current?.cancel()
    setKeyError(null)
    setOperatorToken(keyValue)
    try {
      await fetchMe()
      setKeyOpen(false)
      setKeyValue('')
      refreshCredentials()
      goAsNewPerson(returnTo, navigate)
    } catch (error) {
      clearOperatorToken()
      const refusal = error instanceof ApiHttpError ? error : null
      setKeyError(refusal?.status === 401 ? 'That key was rejected. Check it and try again.'
        // #3195: the status call does not say whether there is a key, so the refusal is where the person learns it.
        : refusal?.detailCode === 'operator_token_unconfigured' ? 'This factory has no emergency key.'
          : error instanceof Error ? error.message : 'The key could not be checked. Try again.')
    }
  }

  const ready = status?.signin_enabled === true && !signingOut
  // Without the field, sign-in means GitHub: an older controller, or one that does not require sign-in.
  const withGitHub = status?.github_signin_available ?? status?.signin_enabled
  const local = status?.local_signin_available === true
  const githubBox = withGitHub && status?.remembered_sessions === true && (
    <KeepSignedIn checked={keepGitHub} disabled={!ready || starting} onChange={setKeepGitHub} />
  )
  const githubButton = (
    <Button className={`${signInAction} gap-2`} disabled={!ready || starting} onClick={() => github(notice?.retry === 'different')}>
      <GitHubMark className={notice?.retry === 'different' ? 'max-sm:hidden' : ''} />
      {signingOut ? 'Signing out…' : notice?.retry === 'again' ? 'Try again' : notice?.retry === 'different' ? 'Sign in with a different account' : 'Sign in with GitHub'}
    </Button>
  )
  const keyButton = (
    <Button variant="outline" className={signInAction} disabled={!ready} onClick={() => { setKeyError(null); setKeyOpen(true) }}>
      Use the emergency key
    </Button>
  )

  return (
    <div className="flex min-h-dvh flex-col bg-background text-foreground">
      <header className="flex h-14 items-center border-b px-4 sm:block sm:h-auto sm:px-5 sm:py-4">
        <p className="text-[15px] font-bold sm:text-base sm:font-semibold">{PRODUCT}</p>
      </header>
      <main className="flex flex-1 items-start justify-center px-4 py-7 sm:items-center sm:py-10">
        <section aria-labelledby="sign-in-title" className="flex w-full flex-col gap-4.5 sm:max-w-105 sm:gap-5 sm:rounded-xl sm:border sm:bg-card sm:p-8">
          <div>
            <h1 id="sign-in-title" className="text-[22px] leading-8 font-semibold sm:text-xl sm:leading-7 sm:font-bold">Sign in to {PRODUCT}</h1>
            {notice?.done ? (
              <div role="status" className="mt-4.5 space-y-1 rounded-lg border bg-muted/50 px-3.5 py-3 text-sm sm:mt-3 sm:rounded-md sm:px-3">
                <p className="font-semibold">{notice.title}</p>
                <p className="text-muted-foreground">{notice.text}</p>
              </div>
            ) : notice ? (
              <div role="alert" className="mt-4.5 space-y-1.5 rounded-lg border border-destructive bg-destructive/7 px-3.5 py-3 dark:max-sm:bg-destructive/12 sm:mt-3 sm:space-y-1 sm:rounded-md sm:border-destructive/40 sm:bg-destructive/5 sm:px-3">
                <p className="text-[15px] font-bold text-destructive sm:text-sm sm:font-semibold sm:text-foreground">{notice.title}</p>
                <p className="text-sm sm:text-muted-foreground">{notice.text}</p>
              </div>
            ) : withGitHub && !local && (
              <p className="mt-1.5 text-sm text-muted-foreground">Use the GitHub account an admin added for you.</p>
            )}
          </div>
          {!signingOut && <ContinueAs onContinue={() => { localSignIn.current?.cancel(); goAsNewPerson(returnTo, navigate) }} />}
          <LocalSignIn ref={localSignIn} returnTo={returnTo} signingOut={signingOut} />
          {status && !withGitHub && !local && <p className="text-sm">This address needs GitHub sign-in or an SSH tunnel.</p>}
          {!status && statusFailed && <p role="alert" className="text-sm text-destructive">The factory did not answer. Reload the page to try again.</p>}
          {!status && statusFailed && sessionToRevoke() === undefined && <p className="text-sm">The browser did not let this page read the stored sign-in. {NEVER_READ}</p>}
          {local && <Or />}
          {!notice?.keyFirst && githubBox}
          {notice?.keyFirst ? keyButton : withGitHub && githubButton}
          {startError && <p role="alert" className="text-sm text-destructive">{startError}</p>}
          {withGitHub && <Or />}
          {notice?.keyFirst && githubBox}
          {!notice?.keyFirst ? keyButton : withGitHub && (
            <Button variant="outline" className={signInAction} disabled={!ready || starting} onClick={() => github()}>Sign in with GitHub</Button>
          )}
          {key && !keyOpen && (
            <p className="flex items-center justify-between gap-2 text-sm text-muted-foreground">
              This tab holds an emergency key.
              <Button variant="outline" size="sm" onClick={() => { localSignIn.current?.cancel(); clearOperatorToken(); refreshCredentials() }}>Forget key</Button>
            </p>
          )}
          <p className="text-[13px] text-muted-foreground sm:text-xs">
            {notice?.retry === 'different'
              ? '"Sign in with a different account" asks GitHub to let you pick another account.'
              : 'The emergency key is for setup and for when GitHub is unavailable. Every action taken with it is audited as the emergency key.'}
          </p>
        </section>
      </main>
      <OperatorTokenDialog
        open={keyOpen}
        value={keyValue}
        error={keyError}
        reason="to sign in with the emergency key; every action taken with it is audited as the emergency key"
        onValueChange={setKeyValue}
        onSubmit={submitKey}
        onCancel={() => { setKeyOpen(false); setKeyValue(''); setKeyError(null) }}
      />
    </div>
  )
}
