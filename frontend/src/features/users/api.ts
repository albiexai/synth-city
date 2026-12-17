import { ApiHttpError, apiClient } from '@/lib/api'

export type UserRole = 'admin' | 'member'

export interface FactoryUser {
  id: number
  github_login: string | null
  github_user_id: number | null
  github_avatar_url: string | null
  display_name: string
  role: UserRole
  is_bootstrap: boolean
  directed_preset_ids: number[]
  last_signed_in_at: string | null
}

export interface GithubAccount {
  github_user_id: number
  login: string
  name: string | null
  avatar_url: string | null
  created_at: string | null
}

interface UserHistoryCursor {
  id: number
  removed_at: string
}

export interface RemovedUser extends UserHistoryCursor {
  github_login: string | null
  display_name: string
  role: UserRole
  removed_by: string | null
}

export interface UserHistory {
  removed: RemovedUser[]
  next_page: UserHistoryCursor | null
  bootstrap_claim: {
    github_login: string
    github_user_id: number | null
    claimed_at: string | null
  } | null
}

const historyDateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' })

export function userHistoryDate(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Unavailable' : historyDateFormat.format(date)
}

export function listUserHistory(signal: AbortSignal, before: UserHistoryCursor | null): Promise<UserHistory> {
  const query = before ? new URLSearchParams({
    before_removed_at: before.removed_at, before_id: String(before.id),
  }) : null
  return apiClient(`users/history${query ? `?${query}` : ''}`, { signal, cache: 'no-store' })
}

export function listUsers(signal: AbortSignal): Promise<FactoryUser[]> {
  return apiClient('users', { signal, cache: 'no-store' })
}

export function previewGithubAccount(login: string): Promise<GithubAccount> {
  return apiClient(`users/github/${encodeURIComponent(login)}`, { cache: 'no-store' })
}

export async function addUser(account: GithubAccount, role: UserRole): Promise<void> {
  await apiClient('users', {
    method: 'POST',
    body: JSON.stringify({ github_login: account.login, github_user_id: account.github_user_id, role }),
  })
}

export async function changeUserRole(id: number, role: UserRole): Promise<void> {
  await apiClient(`users/${id}`, { method: 'PATCH', body: JSON.stringify({ role }) })
}

export async function removeUser(id: number): Promise<void> {
  await apiClient(`users/${id}`, { method: 'DELETE' })
}

export async function claimBootstrap(account: GithubAccount): Promise<void> {
  await apiClient('users/bootstrap/claim', {
    method: 'POST',
    body: JSON.stringify({ github_login: account.login, github_user_id: account.github_user_id }),
  })
}

export async function undoBootstrapClaim(): Promise<void> {
  await apiClient('users/bootstrap/claim', { method: 'DELETE' })
}

export function refusalCode(error: unknown): string | undefined {
  return error instanceof ApiHttpError ? error.code ?? error.detailCode : undefined
}

export function failureMessage(error: unknown, fallback: string): string {
  return error instanceof Error ? error.message : fallback
}

export function affectedTeams(error: unknown): number[] {
  if (!(error instanceof ApiHttpError) || refusalCode(error) !== 'last_team_director') return []
  const { detail } = error
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) return []
  return Array.isArray(detail.team_ids)
    ? detail.team_ids.filter((id): id is number => Number.isSafeInteger(id) && id > 0)
    : []
}
