import { apiClient } from '@/lib/api'
import type { FixPreview } from './types'

/** Run every check now. The page then reads the stored results again. */
export function refreshChecks(): Promise<unknown> {
  return apiClient('installation/checks/refresh', { method: 'POST' })
}

const fixPath = (actionId: string) => `installation/fixes/${encodeURIComponent(actionId)}`

/** What a one-click fix will do. Nothing runs. */
export function previewFix(actionId: string): Promise<FixPreview> {
  return apiClient(`${fixPath(actionId)}?preview=1`)
}

/** Run a one-click fix. The server requires the typed confirmation FIX. */
export function applyFix(actionId: string): Promise<unknown> {
  return apiClient(fixPath(actionId), { method: 'POST', body: JSON.stringify({ confirm: 'FIX' }) })
}

/** The command that prints the same checks in a terminal. */
export const DOCTOR_COMMAND = 'bash scripts/synth-city doctor'

export function minutesSince(iso: string | null, now = Date.now()): number | null {
  if (!iso) return null
  const time = Date.parse(iso)
  return Number.isNaN(time) ? null : Math.max(0, Math.round((now - time) / 60_000))
}

export function ageText(minutes: number | null): string {
  if (minutes === null) return 'never'
  if (minutes < 1) return 'just now'
  return `${minutes} min ago`
}
