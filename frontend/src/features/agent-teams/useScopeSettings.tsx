import { toast } from 'sonner'

import type {
  TeamGithubContinuationPolicyUpdate,
  TeamGithubScope,
  TeamGithubScopeUpdate,
} from '@/types/agentTeams'
import {
  deleteTeamGithubScope,
  updateTeamGithubContinuationPolicy,
  updateTeamGithubScope,
} from './api'
import { useTeamAction } from './teamActionPermissions'
import { useOperatorTokenFlow } from './useOperatorTokenFlow'

/**
 * The settings handlers of one watched repository. Every request, Director key
 * prompt and message is the one the Autonomy tab used before they moved here (#536).
 */
export function useScopeSettings({ presetId, refresh }: { presetId: number; refresh: () => Promise<void> }) {
  const director = useTeamAction('team_director', presetId)
  const { withOperatorToken, tokenDialog } = useOperatorTokenFlow('to change autonomy or recovery settings')

  const withScopePermission: typeof withOperatorToken = async (action) => {
    director.assertAllowed()
    return withOperatorToken((credential) => {
      director.assertAllowed()
      return action(credential)
    })
  }

  const saveScope = (scopeId: number, input: TeamGithubScopeUpdate) =>
    withScopePermission(async (operatorToken) => {
      try {
        await updateTeamGithubScope(scopeId, input, operatorToken)
        await refresh()
        toast.success('Watched repo saved')
      } catch (error) {
        toast.error(error instanceof Error ? error.message : 'Failed to save watched repo')
        throw error
      }
    })

  const savePolicy = (scopeId: number, input: TeamGithubContinuationPolicyUpdate) =>
    withScopePermission(async (operatorToken) => {
      try {
        await updateTeamGithubContinuationPolicy(scopeId, input, operatorToken)
        await refresh()
        toast.success('Attempt recovery policy saved')
      } catch (error) {
        toast.error(error instanceof Error ? error.message : 'Failed to save recovery policy')
        throw error
      }
    })

  const removeScope = (scope: TeamGithubScope) =>
    withScopePermission(async (operatorToken) => {
      try {
        await deleteTeamGithubScope(scope.id, operatorToken)
        await refresh()
        toast.success('Watched repo removed')
      } catch (error) {
        toast.error(error instanceof Error ? error.message : 'Failed to remove watched repo')
        throw error
      }
    })

  return { saveScope, savePolicy, removeScope, tokenDialog }
}
