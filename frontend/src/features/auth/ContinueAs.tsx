import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { ApiHttpError, apiClient } from '@/lib/api'
import { credentialHeaders, forgetRemembered } from '@/lib/authHeaders'
import type { UserIdentity } from './types'

/**
 * SI-A10 (#2643): this tab's own credential has ended, and the browser remembers somebody's session. The tab does not switch
 * to it by itself: the person says who goes on here.
 */
export function ContinueAs({ session, onContinue, onSomeoneElse }: { session: string; onContinue: () => void; onSomeoneElse: () => void }) {
  const [name, setName] = useState<string | null>(null)

  useEffect(() => {
    let current = true
    apiClient<UserIdentity>('auth/me', { headers: credentialHeaders({ kind: 'session', token: session }) }).then((me) => {
      if (current) setName(me.github_login ?? me.display_name)
    }, async (error) => {
      // An ended session is not offered. After any other failure the person can still choose, without the name.
      if (!(error instanceof ApiHttpError && error.status === 401)) return
      await forgetRemembered(session)
      if (current) onSomeoneElse()
    })
    return () => { current = false }
  }, [session, onSomeoneElse])

  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground">Somebody is signed in on this browser. Choose who uses this tab.</p>
      <Button className="h-12 w-full sm:h-11" onClick={onContinue}>
        <span className="truncate">Continue as {name ?? 'the person signed in on this computer'}</span>
      </Button>
      <Button variant="outline" className="h-12 w-full sm:h-11" onClick={onSomeoneElse}>Sign in as someone else</Button>
    </div>
  )
}
