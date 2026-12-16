import { useState } from 'react'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { MODAL_SIZES } from '@/lib/constants'
import type { DeliveryPolicy } from '@/types/agentTeams'
import { DeliveryPolicyEditorDialog, type DeliveryPolicyDialogProps } from './DeliveryPolicyEditorDialog'
import { FIELD_LABELS, missingHostedCheck, STALE_POLICY_MESSAGE, TIMER_FIELDS, type Timer } from './deliveryPolicyFields'
import { useDeliveryPolicy } from './useDeliveryPolicy'
const SWITCHES: { key: 'caller_inventory_required' | 'regression_proof_required'; help: string }[] = [
  { key: 'caller_inventory_required', help: 'Builders record and review the caller inventory before they edit shared consumers.' },
  { key: 'regression_proof_required', help: 'For each regression, a builder shows a failing assertion on the known defective source and a pass on the candidate.' },
]
// Each option has a short label for the box and an explanation that shows under the field, because a box cuts a long text.
type Option<Value extends string> = readonly [value: Value, label: string, help: string]
const BROAD: readonly Option<DeliveryPolicy['broad_checks']>[] = [
  ['local', 'Local', 'Builders run the agreed broad checks once before they publish a batch.'],
  ['hosted', 'Hosted', 'Builders run focused checks. The required hosted jobs give the final evidence.'],
]
const BASE_UPDATE: readonly Option<DeliveryPolicy['accepted_base_update']>[] = [
  ['disabled', 'Disabled', 'The operator integration-update command is refused. Use GitHub Update branch by hand.'],
  ['fast_forward', 'Fast forward', 'The command moves the workspace to the accepted base only when the history stays linear.'],
  ['merge', 'Merge', 'The command merges the accepted base into the workspace.'],
]
const CONTACT: readonly Option<DeliveryPolicy['owner_contact']>[] = [
  ['reports', 'Reports', 'The owner sends progress reports before the idle time ends.'],
  ['native', 'Native', 'Fresh activity in the owner session can renew owner contact.'],
]

type Values = Pick<DeliveryPolicy, 'broad_checks' | 'accepted_base_update' | 'owner_contact' | 'caller_inventory_required' | 'regression_proof_required'> & Record<Timer, string>
const toValues = (policy: DeliveryPolicy): Values => ({
  broad_checks: policy.broad_checks, accepted_base_update: policy.accepted_base_update, owner_contact: policy.owner_contact,
  caller_inventory_required: policy.caller_inventory_required, regression_proof_required: policy.regression_proof_required,
  owner_idle_seconds: String(policy.owner_idle_seconds ?? ''), owner_nudge_grace_seconds: String(policy.owner_nudge_grace_seconds ?? ''),
  owner_observation_wait_seconds: String(policy.owner_observation_wait_seconds ?? ''), owner_observation_resume_seconds: String(policy.owner_observation_resume_seconds),
  checkpoint_delay_report_seconds: String(policy.checkpoint_delay_report_seconds ?? ''),
})

/** Every rule that the server enforces on these fields, so that a refusal is shown before the request is sent. */
function validate(values: Values, checkCount: number) {
  const timers: Partial<Record<Timer, string>> = {}
  const parsed: Partial<Record<Timer, number | null>> = {}
  for (const { key, min, max, nullable } of TIMER_FIELDS) {
    const text = values[key].trim()
    if (text === '') {
      if (nullable) parsed[key] = null
      else timers[key] = `Enter a whole number from ${min} to ${max}.`
    } else if (!/^\d+$/.test(text) || Number(text) < min || Number(text) > max) timers[key] = `Enter a whole number from ${min} to ${max}.`
    else parsed[key] = Number(text)
  }
  const cross: string[] = []
  if (values.owner_observation_wait_seconds.trim() !== '' && values.owner_contact !== 'native') cross.push('An observation wait needs native owner contact. Choose Native, or clear the wait.')
  if (missingHostedCheck(values.broad_checks, checkCount)) cross.push('Hosted broad checks need at least one required check. Add one in Required checks first, or choose Local.')
  return { timers, parsed, cross, valid: Object.keys(timers).length === 0 && cross.length === 0 }
}

function Choice<Value extends string>({ id, name, value, options, disabled, onChange }: {
  id: string; name: string; value: Value; options: readonly Option<Value>[]; disabled: boolean; onChange: (value: Value) => void
}) {
  return (
    <div className="grid gap-1">
      <Label htmlFor={id}>{name}</Label>
      <select id={id} aria-describedby={`${id}-help`} className="h-9 w-full min-w-0 rounded-md border bg-background px-2 text-sm" value={value} disabled={disabled} onChange={(event) => {
        const selected = options.find(([option]) => option === event.target.value)
        if (selected) onChange(selected[0])
      }}>
        {options.map(([option, text]) => <option key={option} value={option}>{text}</option>)}
      </select>
      <p id={`${id}-help`} className="text-xs text-muted-foreground">{options.find(([option]) => option === value)?.[2]}</p>
    </div>
  )
}

/**
 * Edit the other delivery policy fields of one repository (#1346, part B2 of #1297). The server replaces the whole
 * policy on a save, so the save sends the current policy with only these fields changed. The required checks keep
 * their own editor. A stale revision is refused.
 */
export function DeliveryPolicyDialog(props: DeliveryPolicyDialogProps) {
  return props.open ? <DeliveryPolicyBody key={props.scope.id} {...props} /> : null
}

function DeliveryPolicyBody(props: DeliveryPolicyDialogProps) {
  const { scope, revisions, refresh } = props
  const editor = useDeliveryPolicy({ scope, refresh, tokenReason: 'to read or change the delivery policy', revisions })
  const { director, policy, revision, locked, isStale, setError, saving, save } = editor
  // Fields that the user has not touched follow the server, so a background refresh never erases a draft.
  const [draft, setDraft] = useState<{ base: number; values: Values } | null>(null)
  const values = draft?.values ?? (policy ? toValues(policy) : null)
  const stale = isStale(draft?.base)
  const disabled = saving || locked || !policy
  const check = values ? validate(values, policy?.required_checks.length ?? 0) : null
  const set = <K extends keyof Values>(key: K, value: Values[K]) => {
    if (!values) return
    setDraft({ base: draft?.base ?? revision ?? 0, values: { ...values, [key]: value } })
  }

  const submit = async () => {
    if (!director.isAllowed()) return
    if (!policy || revision === undefined || !draft || !check) return
    setError(null)
    if (stale) { setError(STALE_POLICY_MESSAGE); return }
    if (!check.valid) { setError('Fix the problems in the form first.'); return }
    const { owner_observation_resume_seconds: resumeSeconds, ...optionalTimers } = check.parsed
    const next: DeliveryPolicy = {
      ...policy, ...optionalTimers,
      owner_observation_resume_seconds: resumeSeconds ?? policy.owner_observation_resume_seconds,
      broad_checks: draft.values.broad_checks, accepted_base_update: draft.values.accepted_base_update, owner_contact: draft.values.owner_contact,
      caller_inventory_required: draft.values.caller_inventory_required, regression_proof_required: draft.values.regression_proof_required,
    }
    if ((Object.keys(FIELD_LABELS) as (keyof typeof FIELD_LABELS)[]).every((field) => next[field] === policy[field])) { setError('No change to save.'); return }
    await save({ base: draft.base, next, onSaved: () => setDraft(null), success: 'Delivery policy saved' })
  }

  return (
    <DeliveryPolicyEditorDialog
      dialog={props}
      editor={editor}
      title="Delivery policy"
      description="These choices apply to the next attempt. They grant no authority. The required checks have their own editor."
      className={`${MODAL_SIZES.MD} overflow-y-auto grid-cols-[minmax(0,1fr)]`}
      subject="form"
      draftBase={draft?.base}
      onDiscard={() => setDraft(null)}
      onSave={() => void submit()}
    >
      {values && check && (
        <>
          <Choice id="policy-broad" name={FIELD_LABELS.broad_checks} value={values.broad_checks} options={BROAD} disabled={disabled} onChange={(value) => set('broad_checks', value)} />
          <Choice id="policy-base" name={FIELD_LABELS.accepted_base_update} value={values.accepted_base_update} options={BASE_UPDATE} disabled={disabled} onChange={(value) => set('accepted_base_update', value)} />
          <Choice id="policy-contact" name={FIELD_LABELS.owner_contact} value={values.owner_contact} options={CONTACT} disabled={disabled} onChange={(value) => set('owner_contact', value)} />
          {check.cross.map((message) => <p key={message} role="alert" className="text-xs text-destructive">{message}</p>)}
          {TIMER_FIELDS.map(({ key, min, max, help }) => (
            <div key={key} className="grid gap-1">
              <Label htmlFor={`policy-${key}`}>{FIELD_LABELS[key]} (seconds, {min} to {max})</Label>
              <Input id={`policy-${key}`} inputMode="numeric" aria-invalid={Boolean(check.timers[key])} aria-describedby={`policy-${key}-help`} value={values[key]} disabled={disabled}
                onChange={(event) => set(key, event.target.value)} />
              <p id={`policy-${key}-help`} className={check.timers[key] ? 'text-xs text-destructive' : 'text-xs text-muted-foreground'}>{check.timers[key] ?? help}</p>
            </div>
          ))}
          {SWITCHES.map(({ key, help }) => (
            <div key={key} className="flex items-start gap-2 text-sm">
              <input id={`policy-${key}`} type="checkbox" className="mt-1" aria-describedby={`policy-${key}-help`} checked={values[key]} disabled={disabled} onChange={(event) => set(key, event.target.checked)} />
              <div>
                <Label htmlFor={`policy-${key}`}>{FIELD_LABELS[key]}</Label>
                <p id={`policy-${key}-help`} className="text-xs text-muted-foreground">{help}</p>
              </div>
            </div>
          ))}
        </>
      )}
    </DeliveryPolicyEditorDialog>
  )
}
