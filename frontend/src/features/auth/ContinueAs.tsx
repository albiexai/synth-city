import { useEffect, useState, useSyncExternalStore } from 'react'
import { Button } from '@/components/ui/button'
import { ApiHttpError } from '@/lib/api'
import { continueWith, dropOffer, sessionToOffer, subscribePage } from '@/lib/pageCredential'
import { fetchMeAs } from './api'

/** The browser's own storage has no event for this tab, and a sleeping tab can miss the one of another. */
function subscribeOffer(listener: () => void): () => void {
  const mounted = new AbortController()
  window.addEventListener('storage', listener, mounted)
  window.addEventListener('pageshow', listener, mounted)
  document.addEventListener('visibilitychange', listener, mounted)
  const unsubscribe = subscribePage(listener)
  return () => { mounted.abort(); unsubscribe() }
}

/**
 * SI-A10 (#2958): this tab's own credential has ended, and the browser remembers somebody's session. The tab does not switch
 * to it by itself: the person says who goes on here.
 */
export function ContinueAs({ onContinue }: { onContinue: () => void }) {
  const session = useSyncExternalStore(subscribeOffer, sessionToOffer, () => null)
  return session === null ? null : <Question key={session} session={session} onContinue={onContinue} />
}

function Question({ session, onContinue }: { session: string; onContinue: () => void }) {
  const [name, setName] = useState<string | null>(null)
  const [refusal, setRefusal] = useState<'ended' | 'unknown' | null>(null)

  useEffect(() => {
    // A late answer counts only while the page still asks about this session. It sets the name here and nothing else.
    const shown = () => sessionToOffer() === session
    fetchMeAs(session).then((me) => {
      if (shown()) setName(me.github_login ?? me.display_name)
    }, (error) => {
      if (!shown()) return
      const ended = error instanceof ApiHttpError && error.status === 401
      setRefusal(ended ? 'ended' : 'unknown')
      if (ended) void dropOffer(session)
    })
  }, [session])

  if (refusal === 'ended') return null
  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">Somebody is signed in on this browser. Continue as that person, or sign in as someone else below.</p>
      <Button className="h-12 w-full sm:h-11" disabled={!name} onClick={() => { if (continueWith(session)) onContinue() }}>
        <span className="truncate">Continue as {name || '…'}</span>
      </Button>
      {refusal && <p role="alert" className="text-sm text-destructive">The factory did not say who it is. Reload the page to try again.</p>}
    </div>
  )
}
