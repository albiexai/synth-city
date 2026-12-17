import { useTeamAction } from './teamActionPermissions'
import { useCallback, useState } from 'react'
import { toast } from 'sonner'
import { ApiHttpError } from '@/lib/api'
import type { DeliveryPolicy, DeliveryPolicyEvent, TeamGithubScope } from '@/types/agentTeams'
import { fetchDeliveryPolicyHistory, updateTeamGithubDeliveryPolicy } from './api'
import { charCount, CONFLICT_POLICY_MESSAGE, MAX_REASON } from './deliveryPolicyFields'
import { useDialogHistoryAndSave } from './useDialogHistoryAndSave'
import { useOperatorTokenFlow } from './useOperatorTokenFlow'

const eventId = (event: DeliveryPolicyEvent) => event.id
type Confirmed = { revision: number; policy: DeliveryPolicy }
/**
 * What the repository is known to hold, kept above both editors (V1 review 436). A save or a rejection in one editor
 * is a fact about the repository, so the other editor must see it before the repository read catches up. The settings
 * of another repository mount again, so this state never crosses repositories.
 */
export function useDeliveryRevisions() {
  const [confirmed, setConfirmed] = useState<Confirmed | null>(null)
  const [obsolete, setObsolete] = useState(0)
  return { confirmed, obsolete, setConfirmed, setObsolete }
}
export type DeliveryRevisions = ReturnType<typeof useDeliveryRevisions>

/**
 * The revision logic that the delivery policy editors share (#1345, #1346). The server replaces the whole policy on
 * a save and refuses a stale `expected_revision`. The repository read can lag behind a save or a rejection, so the
 * hook compares every base revision with what it knows: the read, the last confirmed save and the last rejection.
 */
export function useDeliveryPolicy({ scope, refresh, tokenReason, revisions }: {
  scope: TeamGithubScope
  revisions: DeliveryRevisions
  refresh: () => Promise<void>
  tokenReason: string
}) {
  const director = useTeamAction('team_director', scope.preset_id)
  const admin = useTeamAction('admin')
  const { allowed: canReadHistory, isAllowed: canStillReadHistory, assertAllowed: assertHistoryAccess } = admin
  const { directorCredential, withOperatorToken, tokenDialog } = useOperatorTokenFlow(tokenReason)
  // The policy that the last confirmed save returned, and the highest revision that a 409 proved obsolete. Both editors share them.
  const { confirmed, setConfirmed, obsolete, setObsolete } = revisions
  const confirmedNewer = confirmed !== null && (scope.delivery_policy_revision === undefined || confirmed.revision > scope.delivery_policy_revision)
  const policy = confirmedNewer ? confirmed.policy : scope.delivery_policy
  const revision = confirmedNewer ? confirmed.revision : scope.delivery_policy_revision
  const [reason, setReason] = useState('')

  const locked = revision !== undefined && revision <= obsolete // the current policy has not been read yet
  /** A draft is stale when its base revision is not the current one, or the server already refused it. */
  const isStale = (base: number | undefined) => base !== undefined && (base !== revision || base <= obsolete)
  const reasonTooLong = charCount(reason.trim()) > MAX_REASON

  const readPage = useCallback(async () => {
    const page = await withOperatorToken((token) => {
      assertHistoryAccess()
      return fetchDeliveryPolicyHistory(scope.id, token)
    })
    return { entries: page.events, next: null }
  }, [scope.id, withOperatorToken, assertHistoryAccess])
  const { history, historyState, error, setError, saving, loadHistory, runSave } = useDialogHistoryAndSave({
    readPage, entryId: eventId, canRead: canReadHistory, canStillRead: canStillReadHistory,
  })

  /** Send the whole policy. `onSaved` clears the caller's draft, and only for the dialog opening that started the save. */
  const save = async ({ base, next, onSaved, success }: { base: number; next: DeliveryPolicy; onSaved: () => void; success: string }) => {
    if (!director.isAllowed()) return
    setError(null)
    if (!reason.trim()) { setError('Enter a reason for the change.'); return }
    if (reasonTooLong) { setError(`The reason has at most ${MAX_REASON} characters.`); return }
    await runSave(async (isCurrent) => {
      try {
        const saved = await withOperatorToken((token) => {
          director.assertAllowed()
          return updateTeamGithubDeliveryPolicy(scope.id, { expected_revision: base, policy: next, reason: reason.trim() }, token)
        })
        // The confirmed revision stands in until a repository read shows it, even after the dialog closes.
        setConfirmed((current) => (current && current.revision >= saved.revision ? current : { revision: saved.revision, policy: saved.policy }))
        if (!isCurrent()) {
          void refresh().catch(() => undefined)
          return
        }
        onSaved()
        setReason('')
        await refresh()
        if (!isCurrent()) return
        await loadHistory()
        if (isCurrent()) toast.success(success)
      } catch (failure) {
        const rejected = failure instanceof ApiHttpError && failure.status === 409
        if (rejected) setObsolete((current) => Math.max(current, base))
        if (!isCurrent()) return
        if (rejected) {
          setError(CONFLICT_POLICY_MESSAGE)
          void refresh().catch(() => undefined)
        } else {
          setError(failure instanceof Error ? failure.message : 'Failed to save the delivery policy')
        }
      }
    })
  }

  const readAgain = () => { void refresh().catch(() => undefined) }
  return {
    director, admin, directorCredential, policy, revision, locked, obsolete, isStale, reason, setReason,
    reasonTooLong, events: history?.entries ?? [], historyState, error, setError, saving, save, readAgain, tokenDialog,
  }
}
