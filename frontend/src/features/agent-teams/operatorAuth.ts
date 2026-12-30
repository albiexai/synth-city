import { useSyncExternalStore } from 'react'
import { clearKey, getKey, setKey } from '@/lib/pageCredential'

// Sent on this window whenever the key is stored or cleared, so a control that shows only with a key can follow it.
const OPERATOR_TOKEN_EVENT = 'synth-city:operator-token'

function announce(): void {
  if (typeof window !== 'undefined') window.dispatchEvent(new Event(OPERATOR_TOKEN_EVENT))
}

export function subscribeOperatorToken(listener: () => void): () => void {
  window.addEventListener(OPERATOR_TOKEN_EVENT, listener)
  return () => window.removeEventListener(OPERATOR_TOKEN_EVENT, listener)
}

// #1535: a control that only a Director can use shows while a Director key is stored, and follows the key when the
// person enters or clears it elsewhere on the page.
export function useOperatorKeyStored(): boolean {
  return useSyncExternalStore(subscribeOperatorToken, () => getOperatorToken() !== null, () => false)
}

/** The person closed the Director key prompt without entering a key. */
export class OperatorTokenRequiredError extends Error {
  constructor() {
    super('The Director key is required for this action.')
    this.name = 'OperatorTokenRequiredError'
  }
}

export function isOperatorTokenRequired(error: unknown): error is OperatorTokenRequiredError {
  return error instanceof OperatorTokenRequiredError
}

export const getOperatorToken = getKey

export function setOperatorToken(token: string): void {
  const normalized = token.trim()
  if (!normalized) {
    clearOperatorToken()
    return
  }
  if (setKey(normalized)) announce()
}

export function clearOperatorToken(): void {
  if (clearKey()) announce()
}
