import { apiClient } from '@/lib/api'

export const numberFields = {
  free_warning_gib: 'Free space warning (GiB)', free_critical_gib: 'Free space critical (GiB)',
  free_warning_percent: 'Free space warning (%)', free_critical_percent: 'Free space critical (%)',
  growth_gib_per_day: 'Growth warning (GiB in 24 h)',
  growth_warning_hours: 'Full at present rate warning (h)', growth_critical_hours: 'Full at present rate critical (h)',
  memory_min_mb: 'Free memory critical (MiB)', swap_warning_percent: 'Swap warning (%)',
} as const
export const holdFields = {
  hold_free_space: 'Free space', hold_free_files: 'Free files', hold_read_only: 'Read-only disk',
  hold_growth: 'Growth', hold_memory: 'Free memory', hold_windows: 'Windows drive',
} as const
export type NumberKey = keyof typeof numberFields
export type HoldKey = keyof typeof holdFields
const numberKeys = Object.keys(numberFields) as NumberKey[]
const holdKeys = Object.keys(holdFields) as HoldKey[]
export type Limits = Record<NumberKey, number> & Record<HoldKey, boolean>
export type HostSettings = Limits & {
  default_limits: Limits; added_folders: string[]; policy_revision: string
  stored_policy_in_use: boolean; repair_guidance: string | null; sign_of_life_configured: boolean
  automatic_folders: { role: string; path: string | null }[] | null
  windows_drive: string | null // empty: the factory asks Windows
}
export type Draft = { numbers: Record<NumberKey, string>; holds: Record<HoldKey, boolean>; folders: string[]; drive: string }
type Patch = Partial<Limits & { added_folders: string[]; sign_of_life_url: string | null; windows_drive: string }>

export function draftFrom(limits: Limits, folders: string[], drive: string | null): Draft {
  return {
    numbers: Object.fromEntries(numberKeys.map(key => [key, String(limits[key])])) as Draft['numbers'],
    holds: Object.fromEntries(holdKeys.map(key => [key, limits[key]])) as Draft['holds'],
    folders: [...folders],
    drive: drive ?? '',
  }
}

export function changedSettings(snapshot: HostSettings, draft: Draft): { patch: Patch } | { error: string; invalid: NumberKey[] } {
  const patch: Patch = {}
  const values = {} as Record<NumberKey, number>
  for (const key of numberKeys) {
    const value = Number(draft.numbers[key])
    if (!Number.isFinite(value) || value <= 0 || (key.endsWith('_percent') && value > 100) || (key === 'memory_min_mb' && !Number.isInteger(value)))
      return { error: `${numberFields[key]} needs a valid positive value${key.endsWith('_percent') ? ' up to 100' : ''}.`, invalid: [key] }
    values[key] = value
    if (value !== snapshot[key]) patch[key] = value
  }
  for (const [warning, critical] of [['free_warning_gib', 'free_critical_gib'], ['free_warning_percent', 'free_critical_percent'], ['growth_warning_hours', 'growth_critical_hours']] as const) {
    if (values[warning] <= values[critical]) return { error: `${numberFields[warning]} must be above the critical limit.`, invalid: [warning, critical] }
  }
  for (const key of holdKeys) if (draft.holds[key] !== snapshot[key]) patch[key] = draft.holds[key]
  if (JSON.stringify(draft.folders) !== JSON.stringify(snapshot.added_folders)) patch.added_folders = draft.folders
  if (draft.drive !== (snapshot.windows_drive ?? '')) patch.windows_drive = draft.drive
  if (!snapshot.stored_policy_in_use && !Object.keys(patch).length) patch.free_warning_gib = values.free_warning_gib
  return { patch }
}

export function readHostSettings(signal: AbortSignal) {
  return apiClient<HostSettings>('health/host/settings', { signal, cache: 'no-store' })
}
export function writeHostSettings(patch: Patch, revision: string) {
  return apiClient<HostSettings>('health/host/settings', { method: 'PATCH', headers: { 'If-Match': revision }, body: JSON.stringify(patch) })
}

export function testSignOfLife() {
  return apiClient<{ ok: boolean }>('health/host/sign-of-life/test', { method: 'POST', cache: 'no-store' })
}
