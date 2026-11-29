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

function storage(): Storage | null {
  migrateBrowserStorage()
  try {
    return typeof window === 'undefined' ? null : window.sessionStorage
  } catch {
    return null
  }
}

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
    return
  }
  announce()
}

export function clearOperatorToken(): void {
  try {
    clearSessionStorageValue('operator')
  } catch {
    return
  }
  announce()
}
