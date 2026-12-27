export type CheckState = 'pass' | 'warn' | 'fail' | 'unknown'
export type CacheState = 'fresh' | 'stale' | 'warming_up' | 'never_stored'

export interface CheckFix {
  kind: 'command' | 'action' | 'info'
  text: string
  action_id: string | null
}

export interface CheckResult {
  id: string
  subject: string | null
  area: string
  severity: 'required' | 'recommended'
  state: CheckState
  summary: string
  evidence: Record<string, string>
  fix: CheckFix | null
  checked_at: string
}

export interface InstallationChecks {
  mode: 'quick_start' | 'dedicated' | null
  layout: { source: 'file' | 'derived' | null; path: string | null; errors: string[] }
  cache_state: CacheState
  checked_at: string | null
  interval_seconds: number
  counts: { required_failing: number; unknown: number; warn: number; pass: number }
  results: CheckResult[]
  /** Only on an admin's read: whether an operator key is configured. Never a value. */
  operator_key_configured?: boolean
}

/** What a one-click fix will do, read before it runs. */
export interface FixPreview {
  action_id: string
  description: string
  scope_id: number | null
}

export interface SettingRow {
  name: string
  env_name: string
  env_line: string
  secret: boolean
  value: string | null
  is_set: boolean
  source: 'default' | 'dotenv' | 'environment' | 'unknown'
  restart_needed: boolean
  pending_value: string | null
  pending_change: boolean
  /** What decides this value, whatever .env says. */
  forced_by?: string
  /** A setting of an older version that is still set. Nothing reads it. */
  no_longer_used?: boolean
}

export interface InstallationSettings {
  dotenv: 'ok' | 'missing' | 'unreadable' | 'invalid'
  invalid_fields: string[]
  restart_needed: number
  rows: SettingRow[]
}

/** #2129: the text and the QR code that add this factory to the Android app. The server draws the SVG. */
export type ConnectPhone = { available: false } | { available: true; payload: string; svg: string }
