import type { DeliveryPolicy, DeliveryRequiredCheck } from '@/types/agentTeams'

export const MAX_REASON = 1000
// The server counts Unicode code points.
export const charCount = (value: string) => Array.from(value).length

// These ranges are enforced by FactoryDeliveryPolicy on the server.
export const TIMER_FIELDS = [
  { key: 'owner_idle_seconds', min: 60, max: 86400, nullable: true, help: 'How long an owner can show no activity before the factory nudges it. Empty: the team or server default.' },
  { key: 'owner_nudge_grace_seconds', min: 30, max: 3600, nullable: true, help: 'The grace period after a nudge. Empty: the team or server default.' },
  { key: 'owner_observation_wait_seconds', min: 30, max: 1800, nullable: true, help: 'After a nudge, how long to wait when native evidence is unknown, before the item pauses for the operator. Needs native owner contact. Empty: no wait.' },
  { key: 'owner_observation_resume_seconds', min: 60, max: 3600, nullable: false, help: 'How long a paused item waits for the operator. An unchanged pause can be resumed before this deadline. At or after it, the resume is refused.' },
  { key: 'checkpoint_delay_report_seconds', min: 60, max: 86400, nullable: true, help: 'Builders are told to report a checkpoint publication delay after this time. Empty: builders get no such instruction.' },
] as const
export type Timer = typeof TIMER_FIELDS[number]['key']
export type PolicyField = Exclude<keyof DeliveryPolicy, 'required_checks'>

export const FIELD_LABELS: Record<PolicyField, string> = {
  broad_checks: 'Broad checks',
  accepted_base_update: 'Accepted base update',
  owner_contact: 'Owner contact',
  owner_idle_seconds: 'Owner idle time',
  owner_nudge_grace_seconds: 'Owner nudge grace',
  owner_observation_wait_seconds: 'Owner observation wait',
  owner_observation_resume_seconds: 'Owner observation resume',
  checkpoint_delay_report_seconds: 'Checkpoint delay report',
  caller_inventory_required: 'Caller inventory required',
  regression_proof_required: 'Regression proof required',
}

export const sameRequiredCheck = (a: DeliveryRequiredCheck, b: DeliveryRequiredCheck) =>
  a.name === b.name && a.app_slug === b.app_slug

export const missingHostedCheck = (broadChecks: DeliveryPolicy['broad_checks'] | undefined, count: number) =>
  broadChecks === 'hosted' && count === 0

export const STALE_POLICY_MESSAGE = 'The policy changed on the server after you started. Discard your changes to use the current policy.'
export const CONFLICT_POLICY_MESSAGE = 'The policy changed on the server, so nothing was saved. Discard your changes to use the current policy.'
