import { apiClient } from '@/lib/api'

/** Run every check now. The page then reads the stored results again. */
export function refreshChecks(): Promise<unknown> {
  return apiClient('installation/checks/refresh', { method: 'POST' })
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
