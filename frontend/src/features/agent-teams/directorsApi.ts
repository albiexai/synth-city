import { listUsers as readDirectory } from '@/features/users/api'
import { apiClient } from '@/lib/api'
import { credentialHeaders, type DirectorCredential } from '@/lib/authHeaders'
import type { FactoryUser, TeamDirectors } from '@/types/users'

const endpoint = (presetId: number) => `agent-teams/presets/${presetId}/directors`

export function listTeamDirectors(presetId: number, signal?: AbortSignal): Promise<TeamDirectors> {
  return apiClient(endpoint(presetId), { signal, cache: 'no-store' })
}

export function listUsers(signal?: AbortSignal): Promise<FactoryUser[]> {
  return readDirectory(signal ?? new AbortController().signal)
}

export async function addTeamDirector(presetId: number, userId: number, credential?: DirectorCredential): Promise<void> {
  await apiClient(endpoint(presetId), {
    method: 'POST',
    headers: credential ? credentialHeaders(credential) : undefined,
    body: JSON.stringify({ user_id: userId }),
  })
}

export async function removeTeamDirector(presetId: number, userId: number, credential?: DirectorCredential): Promise<void> {
  await apiClient(`${endpoint(presetId)}/${userId}`, {
    method: 'DELETE',
    headers: credential ? credentialHeaders(credential) : undefined,
  })
}
