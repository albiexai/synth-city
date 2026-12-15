import { apiClient } from '@/lib/api'
import { credentialHeaders, type DirectorCredential } from '@/lib/authHeaders'
import type {
  AgentTeamActivityResponse,
  AgentTeamCreateFromBridgeRequest,
  AgentTeamCreateFromMailRequest,
  AgentTeamLaunchPlan,
  AgentTeamLaunchRequest,
  AgentTeamLaunchResult,
  AgentTeamPreset,
  AgentTeamPresetInput,
  AgentTeamPresetListResponse,
  AgentTeamPresetUpdate,
  AgentTeamSlotInput,
  AgentTeamSlotUpdate,
  DeliveryPolicy,
  DeliveryPolicyHistoryResponse,
  DeliveryPolicyUpdate,
  GithubWorkItem,
  GithubWorkItemListResponse,
  GithubApprovalRequest,
  GithubScopeRevision,
  GithubRecoveryGate,
  GithubWorkspace,
  ScopeSettingsResponse,
  SupervisorBindingUpdate,
  SupervisorObservation,
  TeamGithubContinuationPolicyUpdate,
  TeamGithubScope,
  TeamGithubScopeInput,
  TeamGithubScopeListResponse,
  TeamGithubScopeUpdate,
  TeamWorkSettingsResponse,
} from '@/types/agentTeams'

export function fetchAgentTeamActivity(presetId: number, signal: AbortSignal): Promise<AgentTeamActivityResponse> {
  return apiClient<AgentTeamActivityResponse>(`agent-teams/presets/${presetId}/activity`, {
    signal,
    cache: 'no-store',
  })
}

export function fetchAgentTeamPresets(): Promise<AgentTeamPresetListResponse> {
  return apiClient<AgentTeamPresetListResponse>('agent-teams/presets')
}

export function createAgentTeamPreset(input: AgentTeamPresetInput, credential: DirectorCredential): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>('agent-teams/presets', {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function createAgentTeamFromMail(input: AgentTeamCreateFromMailRequest, credential: DirectorCredential): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>('agent-teams/presets/from-agent-mail', {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function createAgentTeamFromBridge(input: AgentTeamCreateFromBridgeRequest, credential: DirectorCredential): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>('agent-teams/presets/from-agent-bridge', {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function fetchTeamSupervisor(presetId: number, credential: DirectorCredential, signal: AbortSignal): Promise<SupervisorObservation> {
  return apiClient<SupervisorObservation>(`agent-teams/presets/${presetId}/supervisor`, {
    headers: operatorHeaders(credential),
    signal,
    cache: 'no-store',
  })
}

export function updateTeamSupervisor(
  presetId: number,
  input: SupervisorBindingUpdate,
  credential: DirectorCredential
): Promise<SupervisorObservation> {
  return apiClient<SupervisorObservation>(`agent-teams/presets/${presetId}/supervisor`, {
    method: 'PUT',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function updateAgentTeamLeader(
  presetId: number,
  input: { leader_slot_id: number; expected_leader_slot_id: number | null; expected_updated_at: string; reason: string },
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}/leader`, {
    method: 'PUT',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function updateAgentTeamPreset(
  presetId: number,
  input: AgentTeamPresetUpdate,
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}`, {
    method: 'PATCH',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function setTeamDispatchPause(presetId: number, paused: boolean, reason: string, credential: DirectorCredential) {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}/dispatch-pause`, {
    method: 'PUT',
    headers: operatorHeaders(credential),
    body: JSON.stringify({ paused, reason }),
  })
}

export function fetchTeamWorkSettings(presetId: number, credential: DirectorCredential, beforeId?: number): Promise<TeamWorkSettingsResponse> {
  const query = beforeId == null ? '' : `?before_id=${beforeId}`
  return apiClient<TeamWorkSettingsResponse>(`agent-teams/presets/${presetId}/work-settings${query}`, {
    headers: operatorHeaders(credential),
    cache: 'no-store',
  })
}

export function deleteAgentTeamPreset(presetId: number, credential: DirectorCredential): Promise<Record<string, never>> {
  return apiClient<Record<string, never>>(`agent-teams/presets/${presetId}`, {
    method: 'DELETE',
    headers: operatorHeaders(credential),
  })
}

export function duplicateAgentTeamPreset(
  presetId: number,
  input: AgentTeamPresetUpdate,
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}/duplicate`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function addAgentTeamSlot(
  presetId: number,
  input: AgentTeamSlotInput,
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}/slots`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function updateAgentTeamSlot(
  slotId: number,
  input: AgentTeamSlotUpdate,
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/slots/${slotId}`, {
    method: 'PATCH',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function deleteAgentTeamSlot(slotId: number, credential: DirectorCredential): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/slots/${slotId}`, {
    method: 'DELETE',
    headers: operatorHeaders(credential),
  })
}

export function reorderAgentTeamSlots(
  presetId: number,
  slotIds: number[],
  credential: DirectorCredential
): Promise<AgentTeamPreset> {
  return apiClient<AgentTeamPreset>(`agent-teams/presets/${presetId}/slots/reorder`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify({ slot_ids: slotIds }),
  })
}

export function planAgentTeamLaunch(
  presetId: number,
  input: AgentTeamLaunchRequest = {},
  credential: DirectorCredential
): Promise<AgentTeamLaunchPlan> {
  return apiClient<AgentTeamLaunchPlan>(`agent-teams/presets/${presetId}/plan-launch`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function launchAgentTeam(
  presetId: number,
  input: AgentTeamLaunchRequest,
  credential: DirectorCredential
): Promise<AgentTeamLaunchResult> {
  return apiClient<AgentTeamLaunchResult>(`agent-teams/presets/${presetId}/launch`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function fetchConfigurationObservation(credential: DirectorCredential): Promise<{
  observed_at: string;
  complete: boolean;
  presets: AgentTeamPreset[];
  scopes: TeamGithubScope[];
}> {
  return apiClient('agent-teams/configuration-observation', {
    headers: operatorHeaders(credential),
  })
}

export function fetchTeamGithubScopes(presetId: number, signal?: AbortSignal): Promise<TeamGithubScopeListResponse> {
  return apiClient<TeamGithubScopeListResponse>(`agent-teams/presets/${presetId}/github-scopes`, signal ? { signal, cache: 'no-store' } : undefined)
}

export function createTeamGithubScope(
  presetId: number,
  input: TeamGithubScopeInput,
  credential: DirectorCredential
): Promise<TeamGithubScope> {
  return apiClient<TeamGithubScope>(`agent-teams/presets/${presetId}/github-scopes`, {
    method: 'POST',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function updateTeamGithubScope(
  scopeId: number,
  input: TeamGithubScopeUpdate,
  credential: DirectorCredential
): Promise<TeamGithubScope> {
  return apiClient<TeamGithubScope>(`agent-teams/github-scopes/${scopeId}`, {
    method: 'PATCH',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

/** The setting ranges and the change history of one repository. Operator-protected (#1297). */
export function fetchScopeSettings(scopeId: number, credential: DirectorCredential, beforeId?: number): Promise<ScopeSettingsResponse> {
  return apiClient<ScopeSettingsResponse>(
    `agent-teams/github-scopes/${scopeId}/settings${beforeId === undefined ? '' : `?before_id=${beforeId}`}`,
    { headers: operatorHeaders(credential) },
  )
}

/** Replace the whole delivery policy of one repository. The server refuses a stale `expected_revision` with 409 (#1345). */
export function updateTeamGithubDeliveryPolicy(
  scopeId: number,
  input: DeliveryPolicyUpdate,
  credential: DirectorCredential
): Promise<{ scope_id: number; revision: number; policy: DeliveryPolicy }> {
  return apiClient(`agent-teams/github-scopes/${scopeId}/delivery-policy`, {
    method: 'PATCH',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

/** The latest 100 policy changes of one repository, newest first. Operator-protected. */
export function fetchDeliveryPolicyHistory(scopeId: number, credential: DirectorCredential): Promise<DeliveryPolicyHistoryResponse> {
  return apiClient<DeliveryPolicyHistoryResponse>(`agent-teams/github-scopes/${scopeId}/delivery-policy/history`, {
    headers: operatorHeaders(credential),
  })
}

export function deleteTeamGithubScope(scopeId: number, credential: DirectorCredential): Promise<Record<string, never>> {
  return apiClient<Record<string, never>>(`agent-teams/github-scopes/${scopeId}`, {
    method: 'DELETE',
    headers: operatorHeaders(credential),
  })
}

/** The credential header of a Director action: the session or the key, never both (#2089, R1). */
export function operatorHeaders(credential: DirectorCredential): HeadersInit {
  return credentialHeaders(credential)
}

export function updateTeamGithubContinuationPolicy(
  scopeId: number,
  input: TeamGithubContinuationPolicyUpdate,
  credential: DirectorCredential
): Promise<TeamGithubScope> {
  return apiClient<TeamGithubScope>(`agent-teams/github-scopes/${scopeId}/continuation-policy`, {
    method: 'PATCH',
    headers: operatorHeaders(credential),
    body: JSON.stringify(input),
  })
}

export function fetchGithubScopeRevisions(
  workItemId: number,
  credential: DirectorCredential
): Promise<GithubScopeRevision[]> {
  return apiClient<GithubScopeRevision[]>(
    `agent-teams/github-work-items/${workItemId}/scope-revisions`,
    { headers: operatorHeaders(credential) }
  )
}

export function cancelGithubContinuationRequest(
  workItemId: number,
  requestId: number,
  credential: DirectorCredential
): Promise<GithubApprovalRequest> {
  return apiClient<GithubApprovalRequest>(
    `agent-teams/github-work-items/${workItemId}/continuation-requests/${requestId}/cancel`,
    { method: 'POST', headers: operatorHeaders(credential) }
  )
}

export function fetchGithubWorkItems(presetId: number, limit = 50): Promise<GithubWorkItemListResponse> {
  return apiClient<GithubWorkItemListResponse>(
    `agent-teams/presets/${presetId}/github-work-items?limit=${limit}`
  )
}

export function retryGithubWorkItem(workItemId: number, credential: DirectorCredential): Promise<GithubWorkItem> {
  return apiClient<GithubWorkItem>(`agent-teams/github-work-items/${workItemId}/retry`, {
    method: 'POST',
    headers: operatorHeaders(credential),
  })
}

export function fetchGithubRecoveryGate(credential: DirectorCredential): Promise<GithubRecoveryGate> {
  return apiClient<GithubRecoveryGate>('agent-teams/github-recovery-gate', {
    headers: operatorHeaders(credential),
  })
}

export function fetchGithubRecoveryGateActive(): Promise<{ active: boolean }> {
  return apiClient<{ active: boolean }>('agent-teams/github-recovery-gate/active')
}

export function fetchGithubWorkspaces(scopeId: number, credential: DirectorCredential): Promise<{ workspaces: GithubWorkspace[] }> {
  return apiClient<{ workspaces: GithubWorkspace[] }>(`agent-teams/github-scopes/${scopeId}/workspaces`, {
    headers: operatorHeaders(credential),
  })
}

export function abandonGithubWorkItem(workItemId: number, reason: string, credential: DirectorCredential): Promise<GithubWorkItem> {
  return apiClient<GithubWorkItem>(`agent-teams/github-work-items/${workItemId}/abandon`, {
    method: 'POST', headers: operatorHeaders(credential), body: JSON.stringify({ reason }),
  })
}

export function resumeGithubWorkItem(presetId: number, workItemId: number, credential: DirectorCredential, reassignToSlotId?: number): Promise<GithubWorkItem> {
  return apiClient<GithubWorkItem>(`agent-teams/presets/${presetId}/work-items/${workItemId}/resume-attempt`, {
    method: 'POST', headers: operatorHeaders(credential),
    body: JSON.stringify({ resume: true, reassign_to_slot_id: reassignToSlotId ?? null }),
  })
}

export function releaseGithubRecoveryCheckpoint(
  workItemId: number,
  revision: GithubScopeRevision,
  stage: 'decision' | 'ack',
  credential: DirectorCredential
): Promise<GithubScopeRevision> {
  return apiClient<GithubScopeRevision>(
    `agent-teams/github-work-items/${workItemId}/scope-revisions/${revision.revision}/checkpoint-release`,
    {
      method: 'POST', headers: operatorHeaders(credential),
      body: JSON.stringify({ release: true, dispatch_nonce: revision.dispatch_nonce, approval_request_id: revision.approval_request_id, stage }),
    }
  )
}

export function cancelGithubActiveRevision(
  workItemId: number,
  revision: GithubScopeRevision,
  reason: string,
  credential: DirectorCredential
): Promise<GithubWorkItem> {
  return apiClient<GithubWorkItem>(
    `agent-teams/github-work-items/${workItemId}/scope-revisions/${revision.revision}/cancel`,
    {
      method: 'POST', headers: operatorHeaders(credential),
      body: JSON.stringify({ cancel: true, dispatch_nonce: revision.dispatch_nonce, reason }),
    }
  )
}

export function forceReleaseGithubWorkspace(
  scopeId: number,
  workspace: GithubWorkspace,
  reason: string,
  credential: DirectorCredential
): Promise<{ released_item_id: number; discarded_paths?: string | null; unpushed_commits?: number | null }> {
  return apiClient(`agent-teams/github-scopes/${scopeId}/workspaces/${workspace.id}/force-release`, {
    method: 'POST', headers: operatorHeaders(credential),
    body: JSON.stringify({ force: true, expected_leased_at: workspace.leased_at, reason, requested_by: 'Synth City UI operator' }),
  })
}
