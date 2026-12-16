import { useCallback, useLayoutEffect, useRef, useState } from 'react'
import { ApiHttpError } from '@/lib/api'
import { type DirectorCredential, storedCredential } from '@/lib/authHeaders'
import { useDirectorCredential } from '@/features/auth/usePermissions'
import { clearOperatorToken, OperatorTokenRequiredError, setOperatorToken } from './operatorAuth'
import { OperatorTokenDialog } from './OperatorTokenDialog'

/**
 * The Director credential and key prompt that the Director actions share. #2089 (step 3 plan R1): an action runs with
 * the signed-in person's session when one is stored, with no prompt; otherwise with the stored Director key, or the
 * key the prompt asks for, exactly as before sign-in existed.
 */
export function useOperatorTokenFlow(reason: string) {
  const directorCredential = useDirectorCredential()
  const [tokenDialogOpen, setTokenDialogOpen] = useState(false)
  const [tokenInput, setTokenInput] = useState('')
  const [tokenError, setTokenError] = useState<string | null>(null)
  const lifetime = useRef<symbol | null>(null)
  const tokenResolverRef = useRef<((credential: DirectorCredential | null) => void) | null>(null)
  const tokenPromiseRef = useRef<Promise<DirectorCredential | null> | null>(null)
  const requestToken = useCallback((message: string | null = null): Promise<DirectorCredential | null> => {
    if (lifetime.current === null) return Promise.resolve(null)
    // The session first, then the stored key, read now; only with neither does the key prompt open.
    const stored = storedCredential()
    if (stored) return Promise.resolve(stored)
    if (tokenPromiseRef.current) return tokenPromiseRef.current
    const pending = new Promise<DirectorCredential | null>((resolve) => {
      tokenResolverRef.current = resolve
    })
    tokenPromiseRef.current = pending
    setTokenError(message)
    setTokenDialogOpen(true)
    return pending
  }, [])

  useLayoutEffect(() => {
    lifetime.current = Symbol()
    return () => {
      lifetime.current = null
      tokenResolverRef.current?.(null)
      tokenResolverRef.current = null
      tokenPromiseRef.current = null
    }
  }, [])

  const settleTokenDialog = (credential: DirectorCredential | null) => {
    tokenResolverRef.current?.(credential)
    tokenResolverRef.current = null
    tokenPromiseRef.current = null
    setTokenDialogOpen(false)
    setTokenInput('')
    setTokenError(null)
  }

  const submitToken = () => {
    const token = tokenInput.trim()
    if (!token) return
    setOperatorToken(token)
    settleTokenDialog({ kind: 'key', token })
  }

  const clearStoredToken = () => {
    clearOperatorToken()
  }

  const withOperatorToken = useCallback(async <Result,>(
    action: (credential: DirectorCredential) => Promise<Result>
  ): Promise<Result> => {
    const owner = lifetime.current
    for (let attempt = 0; attempt < 2; attempt++) {
      if (owner === null || lifetime.current !== owner) throw new OperatorTokenRequiredError()
      const credential = await requestToken(attempt > 0 ? 'The Director key was rejected. Enter a valid key to retry.' : null)
      if (!credential || lifetime.current !== owner) throw new OperatorTokenRequiredError()
      try {
        return await action(credential)
      } catch (error) {
        if (!(error instanceof ApiHttpError) || error.status !== 401) throw error
        // A refused session is not a refused key: the stored key stays, and no key prompt opens (R1).
        if (credential.kind === 'session') throw error
        clearOperatorToken()
        if (attempt === 1) throw error
      }
    }
    throw new Error('The Director key was rejected.')
  }, [requestToken])

  const tokenDialog = (
    <OperatorTokenDialog
      open={tokenDialogOpen}
      value={tokenInput}
      error={tokenError}
      reason={reason}
      onValueChange={setTokenInput}
      onSubmit={submitToken}
      onCancel={() => settleTokenDialog(null)}
    />
  )

  return { directorCredential, requestToken, clearStoredToken, withOperatorToken, tokenDialog }
}
