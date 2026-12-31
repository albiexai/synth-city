import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'

import { Button } from '@/components/ui/button'
import {
  AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent,
  AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle,
} from '@/components/ui/alert-dialog'
import { DEFAULT_REPOSITORY_DESIGN_REVIEW } from '@/types/agentTeams'
import type { TeamGithubScope, TeamGithubScopeUpdate } from '@/types/agentTeams'
import {
  ContinuationPolicyDialog, ScopeDialog,
  type PolicyDialogState, type ScopeDialogState,
} from './ScopeSettingsDialogs'
import { ReadOnlyNotice } from './ReadOnlyNotice'
import { useTeamAction } from './teamActionPermissions'
import { DeliveryPolicyDialog } from './DeliveryPolicyDialog'
import { RequiredChecksDialog } from './RequiredChecksDialog'
import { useDeliveryRevisions } from './useDeliveryPolicy'
import { ScopeLimitsDialog } from './ScopeLimitsDialog'
import { authStatus } from './scopeAuthStatus'
import { useScopeSettings } from './useScopeSettings'
import { charterTemplateValues, resolveCharterTemplate, type CharterRole } from '@/features/factory/charterTemplates'

function Section({ title, editLabel, presetId, onEdit, onViewHistory, children }: {
  title: string
  editLabel: string
  presetId: number
  onViewHistory?: (element: HTMLButtonElement) => void
  onEdit: (element: HTMLButtonElement) => void
  children: React.ReactNode
}) {
  const director = useTeamAction('team_director', presetId)
  return (
    <section aria-label={title} className="space-y-3 rounded-lg border bg-card p-4">
      <div className="flex items-start justify-between gap-3">
        <h3 className="font-semibold">{title}</h3>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" size="sm" aria-label={editLabel} {...director.aria}
            onClick={(event) => { if (director.isAllowed()) onEdit(event.currentTarget) }}>
            Edit
          </Button>
          {!director.allowed && onViewHistory && <Button variant="outline" size="sm"
            onClick={(event) => onViewHistory(event.currentTarget)}>View history</Button>}
        </div>
      </div>
      <ReadOnlyNotice {...director} />
      <dl className="space-y-2 text-sm">{children}</dl>
    </section>
  )
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="grid gap-1 sm:grid-cols-[12rem_1fr]">
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="min-w-0 wrap-break-word">{children}</dd>
    </div>
  )
}

const CHARTER_ROLES: [CharterRole, string][] = [['leader', 'Leader'], ['builder', 'Builder'], ['reviewer', 'Reviewer']]

/**
 * #1420: the charter templates as they apply to this saved repository, read-only. The values come from the same
 * resolver the "Start from a template" inserts use, so the plan limit shown here is the one a template would insert.
 */
function CharterTemplatesView({ scope }: { scope: TeamGithubScope }) {
  const values = charterTemplateValues({
    baseRef: scope.base_ref,
    dispatchLabel: scope.dispatch_label,
    reviewHoldLabel: scope.review_hold_label,
    maxItemEffortMinutes: scope.max_item_effort_minutes,
    maxPlanEstimateMinutes: scope.max_plan_estimate_minutes,
  })
  return (
    <section aria-label="Charter templates" className="space-y-3 rounded-lg border bg-card p-4">
      <h3 className="font-semibold">Charter templates</h3>
      <dl className="space-y-2 text-sm">
        <Row label="Plan limit in the templates">{values.plan_size_limit} minutes</Row>
      </dl>
      <p className="text-sm text-muted-foreground">
        Read-only. Area labels and the team Supervisor are set per slot, so they stay as {'{{name}}'} here.
      </p>
      {CHARTER_ROLES.map(([role, label]) => (
        <details key={role} className="rounded-md border p-3">
          <summary className="cursor-pointer text-sm font-medium">{label} template</summary>
          <pre className="mt-2 whitespace-pre-wrap text-sm" aria-label={`${label} charter template`}>
            {resolveCharterTemplate(role, values)}
          </pre>
        </details>
      ))}
    </section>
  )
}

/**
 * The settings of one watched repository. The edit dialogs and the remove
 * confirmation moved here from the Autonomy tab (#536), with the same
 * requests, Director key prompts and confirmations.
 */
export function RepositorySettings(props: SettingsProps) {
  // Another repository starts with no drafts, no pending save and no revision state of the one before (V1 review 437).
  return <RepositorySettingsBody key={props.scope.id} {...props} />
}

type SettingsProps = {
  scope: TeamGithubScope
  autonomyEnabled: boolean
  refresh: () => Promise<void>
  onRemoved: () => void
}

function RepositorySettingsBody({ scope, autonomyEnabled, refresh, onRemoved }: SettingsProps) {
  const director = useTeamAction('team_director', scope.preset_id)
  const { saveScope, savePolicy, removeScope, tokenDialog } = useScopeSettings({ presetId: scope.preset_id, refresh })
  const [scopeDialog, setScopeDialog] = useState<ScopeDialogState>(null)
  const [policyDialog, setPolicyDialog] = useState<PolicyDialogState>(null)
  const [activeDialog, setActiveDialog] = useState<'limits' | 'checks' | 'delivery' | null>(null)
  const revisions = useDeliveryRevisions() // one view of the policy revision for both delivery policy dialogs
  const [scopeToRemove, setScopeToRemove] = useState<TeamGithubScope | null>(null)
  const [removalPending, setRemovalPending] = useState(false)
  const trigger = useRef<HTMLButtonElement | null>(null)
  const onSettingsOpenChange = (open: boolean) => { if (!open) setActiveDialog(null) }
  const returnFocus = () => trigger.current?.focus()
  const auth = authStatus(scope)
  const design = scope.design_review ?? DEFAULT_REPOSITORY_DESIGN_REVIEW

  const remove = async (target: TeamGithubScope) => {
    if (!director.isAllowed()) return
    setRemovalPending(true)
    try {
      await removeScope(target)
      setScopeToRemove(null)
      onRemoved()
    } catch {
      // The handler shows the error message.
    } finally {
      setRemovalPending(false)
    }
  }

  return (
    <div className="space-y-4">
      <Section
        presetId={scope.preset_id}
        title="Labels and routing"
        editLabel={`Edit labels and routing for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setScopeDialog({ mode: 'edit', scope }) }}
      >
        <Row label="Ready for the team"><code>{scope.dispatch_label}</code></Row>
        <Row label="Needs design review"><code>{scope.design_label}</code></Row>
        <Row label="Ready labels of other factories">
          {scope.other_ready_labels?.length ? <code>{scope.other_ready_labels.join(', ')}</code> : 'None'}
          <p className="text-xs text-muted-foreground">An issue that also has one of these is not started. Two factories with the same label still both start.</p>
        </Row>
        <Row label="Branch"><code>{scope.base_ref === 'origin/HEAD' ? 'origin/HEAD (default branch)' : scope.base_ref}</code></Row>
        <Row label="Design reference heading"><code>{design.reference_heading}</code></Row>
        {design.reference_label && <Row label="Design reference label"><code>{design.reference_label}</code></Row>}
        {design.preview_command && <Row label="Preview command"><code className="whitespace-pre-wrap">{design.preview_command}</code></Row>}
        {design.seed_command && <Row label="Seed-data command"><code className="whitespace-pre-wrap">{design.seed_command}</code></Row>}
        <Row label="Design review viewports">
          {design.viewports.length ? design.viewports.map((width) => `${width} px`).join(', ') : 'None'}
        </Row>
      </Section>
      <Section
        presetId={scope.preset_id}
        title="Merging and limits"
        editLabel={`Edit merging and limits for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setScopeDialog({ mode: 'edit', scope }) }}
      >
        <Row label="Who merges">{scope.merge_policy === 'auto' ? 'Synth City merges after checks pass' : 'You (human merge)'}</Row>
        <Row label="Work at the same time">{scope.max_concurrent_dispatched} {scope.max_concurrent_dispatched === 1 ? 'issue' : 'issues'}</Row>
        <Row label="Approval rounds">up to {scope.max_approval_rounds}</Row>
        <Row label="Verification retries">up to {scope.max_verification_retries}</Row>
        <Row label="Review rounds">{scope.max_review_rounds ?? 'No limit'}</Row>
        {scope.merge_policy === 'auto' && (
          <Row label="Automatic merges a day">
            {typeof scope.auto_merges_last_24h === 'number'
              ? `${scope.auto_merges_last_24h} of ${scope.max_auto_merges_per_day} in the last 24 hours`
              : `up to ${scope.max_auto_merges_per_day}`}
          </Row>
        )}
      </Section>
      <Section
        presetId={scope.preset_id}
        title="Review hold and effort limit"
        editLabel={`Edit review hold and effort limit for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setActiveDialog('limits') }}
        onViewHistory={(element) => { trigger.current = element; setActiveDialog('limits') }}
      >
        <Row label="Review hold label">{scope.review_hold_label ? <code>{scope.review_hold_label}</code> : 'No hold label'}</Row>
        <Row label="Effort ceiling per item">{scope.max_item_effort_minutes ?? 120} minutes</Row>
      </Section>
      <CharterTemplatesView scope={scope} />
      <Section
        presetId={scope.preset_id}
        title="Required checks"
        editLabel={`Edit required checks for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setActiveDialog('checks') }}
      >
        <Row label="Must succeed to merge">
          {!scope.delivery_policy
            ? 'Not available from this server'
            : scope.delivery_policy.required_checks.length === 0
              ? 'None named. A head with no check runs is not green.'
              : (
                <ul className="space-y-1">
                  {scope.delivery_policy.required_checks.map((check) => (
                    <li key={`${check.name}\u0000${check.app_slug}`}><code>{check.name}</code> · {check.app_slug}</li>
                  ))}
                </ul>
              )}
        </Row>
        {scope.delivery_policy_revision !== undefined && <Row label="Policy revision">{scope.delivery_policy_revision}</Row>}
      </Section>
      <Section
        presetId={scope.preset_id}
        title="Delivery policy"
        editLabel={`Edit delivery policy for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setActiveDialog('delivery') }}
      >
        {!scope.delivery_policy ? <Row label="Choices">Not available from this server</Row> : (
          <>
            <Row label="Broad checks">{scope.delivery_policy.broad_checks}</Row>
            <Row label="Accepted base update">{scope.delivery_policy.accepted_base_update.replace('_', ' ')}</Row>
            <Row label="Owner contact">{scope.delivery_policy.owner_contact}</Row>
            <Row label="Caller inventory">{scope.delivery_policy.caller_inventory_required ? 'required' : 'not required'}</Row>
            <Row label="Regression proof">{scope.delivery_policy.regression_proof_required ? 'required' : 'not required'}</Row>
          </>
        )}
      </Section>
      <Section
        presetId={scope.preset_id}
        title="Recovery"
        editLabel={`Edit recovery policy for ${scope.repo_owner}/${scope.repo_name}`}
        onEdit={(element) => { trigger.current = element; setPolicyDialog({ scope }) }}
      >
        <Row label="Continue after a stop">
          {scope.continuation_enabled ? 'On' : 'Off'} · up to {scope.max_continuation_revisions} revisions, {scope.max_continuation_failed_heads} failed attempts
        </Row>
      </Section>
      <details className="rounded-lg border bg-card p-4">
        <summary className="cursor-pointer font-semibold">Technical details</summary>
        <dl className="mt-3 space-y-2 text-sm">
          <Row label="Primary checkout"><code className="break-all">{scope.repo_path}</code></Row>
          <Row label="Authentication">
            <span title={auth.help}>{auth.label}</span>
          </Row>
          <Row label="Team autonomy">{autonomyEnabled ? 'On' : 'Off'}</Row>
          <Row label="Builds out of tree">{scope.builds_out_of_tree ? `Yes · ${scope.build_dir_template ?? 'build'}` : 'No'}</Row>
          <Row label="Max build parallelism">{scope.max_build_parallelism}</Row>
          {scope.build_command_hint && <Row label="Build command hint"><code className="break-all">{scope.build_command_hint}</code></Row>}
          <Row label="Team page"><Link className="underline underline-offset-4" to={`/teams/${scope.preset_id}?tab=autonomy`}>Open the team</Link></Row>
        </dl>
        <Button
          variant="destructive"
          size="sm"
          className="mt-4"
          aria-label={`Remove ${scope.repo_owner}/${scope.repo_name}`}
          {...director.aria}
          onClick={(event) => { if (director.isAllowed()) { trigger.current = event.currentTarget; setScopeToRemove(scope) } }}
        >
          Remove repository
        </Button>
        <ReadOnlyNotice {...director} />
      </details>

      <ScopeDialog
        state={scopeDialog}
        onOpenChange={setScopeDialog}
        onSave={(input) => saveScope(scope.id, input as TeamGithubScopeUpdate)}
        onReturnFocus={returnFocus}
      />
      {activeDialog === 'limits' && <ScopeLimitsDialog
        scope={scope}
        open
        onOpenChange={onSettingsOpenChange}
        refresh={refresh}
        onReturnFocus={returnFocus}
      />}
      {activeDialog === 'checks' && <RequiredChecksDialog
        scope={scope}
        revisions={revisions}
        open
        onOpenChange={onSettingsOpenChange}
        refresh={refresh}
        onReturnFocus={returnFocus}
      />}
      {activeDialog === 'delivery' && <DeliveryPolicyDialog
        scope={scope}
        revisions={revisions}
        open
        onOpenChange={onSettingsOpenChange}
        refresh={refresh}
        onReturnFocus={returnFocus}
      />}
      <ContinuationPolicyDialog
        state={policyDialog}
        autonomyEnabled={autonomyEnabled}
        onOpenChange={setPolicyDialog}
        onSave={(scopeId, input) => savePolicy(scopeId, input)}
      />
      <AlertDialog open={scopeToRemove !== null && director.allowed} onOpenChange={(open) => { if (!open && !removalPending) setScopeToRemove(null) }}>
        <AlertDialogContent onCloseAutoFocus={(event) => { event.preventDefault(); trigger.current?.focus() }}>
          <AlertDialogHeader>
            <AlertDialogTitle>Remove watched repo?</AlertDialogTitle>
            <AlertDialogDescription>
              Remove {scopeToRemove?.repo_owner}/{scopeToRemove?.repo_name} from this team. This stops polling and permanently deletes its saved work-item history. Active work cannot be removed.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={removalPending}>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={removalPending} onClick={(event) => { event.preventDefault(); if (scopeToRemove) void remove(scopeToRemove) }}>
              {removalPending ? 'Removing…' : 'Remove repo'}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
      {tokenDialog}
    </div>
  )
}
