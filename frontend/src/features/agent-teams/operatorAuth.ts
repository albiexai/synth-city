import { useSyncExternalStore } from 'react'
import { clearSessionStorageValue, migrateBrowserStorage, PRODUCT_STORAGE_KEYS } from '@/lib/browserStorageMigration'

const OPERATOR_TOKEN_KEY = PRODUCT_STORAGE_KEYS.operator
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

function storage(): Storage | null {
  migrateBrowserStorage()
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage
  } catch {
    return null
  }
}

// #2643: a tab whose own key or session has ended asks before it uses the session that the browser shares. The mark is
// written when the credential has gone, because that frees the space for it. If it is refused even then, only this page knows.
const ASK_FIRST_KEY = PRODUCT_STORAGE_KEYS.askFirst
let askingHere = false
/** Null when the mark, or a session or key of this tab, cannot be read: then its own credential cannot be ruled out, so it asks. */
const OWN_ENTRIES = [ASK_FIRST_KEY, PRODUCT_STORAGE_KEYS.userSession, OPERATOR_TOKEN_KEY]
const marked = () => { try { return OWN_ENTRIES.map((key) => window.sessionStorage.getItem(key))[0] !== null } catch { return null } }

/** From now on this tab asks first, or no longer does. */
export function setAskFirst(ask: boolean): void {
  askingHere = ask
  try {
    if (ask) storage()?.setItem(ASK_FIRST_KEY, '1')
    else storage()?.removeItem(ASK_FIRST_KEY)
  } catch { /* Storage can be full or unavailable for this tab. */ }
}
/** Only for tests: what loading the page forgets. */
export const resetAsking = () => { askingHere = false }
export const asksFirst = () => askingHere || marked() !== false
/** Whether this tab still asks after its page is loaded again, if it asks now. */
export const askingIsSaved = () => !askingHere || marked() === true

export function getOperatorToken(): string | null {
  try {
    return storage()?.getItem(OPERATOR_TOKEN_KEY)?.trim() || null
  } catch {
    return null
  }
}

export function setOperatorToken(token: string): void {
  const normalized = token.trim()
  if (!normalized) {
    clearOperatorToken()
    return
  }
  try {
    storage()?.setItem(OPERATOR_TOKEN_KEY, normalized)
  } catch {
    setAskFirst(true)
    return
  }
  announce()
}

export function clearOperatorToken(): void {
  const held = getOperatorToken() !== null || marked() === null
  try {
    clearSessionStorageValue('operator')
  } catch {
    return
  }
  if (held) setAskFirst(true)
  announce()
}
