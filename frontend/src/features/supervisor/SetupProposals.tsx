import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { ApiHttpError } from '@/lib/api'
import { MODAL_SIZES } from '@/lib/constants'
import { errorCode } from './errors'
import { SetupPlanView } from './SetupPlanView'
import {
  approveSetupProposal, declineSetupProposal, listSetupProposals, previewSetupProposal,
  readSetupProposal, readSetupState, setupErrorText, UNKNOWN_SETUP_ERROR,
  type SetupPlan, type SetupPreview, type SetupProposal, type SetupState,
} from './setupProposalApi'

const STEPS = ['accepted', 'prepare', 'team', 'leader', 'scope', 'supervisor']
const STEP_LABELS = ['Approval recorded', 'Repository prepared', 'Team created', 'Leader set', 'Repository scope saved', 'Supervisor bound']
const repository = (proposal: SetupProposal) => `${proposal.request.repo_owner}/${proposal.request.repo_name}`
const HARNESS_CHECK_NAMES = new Map([
  ['harness.binary', 'Harness installation'],
  ['harness.login', 'Harness sign-in'],
  ['harness.agent_mail', 'Harness Agent Mail'],
  ['harness.codex_login_expiry', 'Codex access token expiry'],
])
const isId = (id: unknown): id is string => typeof id === 'string' && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(id)
const fullHash = (hash: string | null): hash is string => typeof hash === 'string' && /^[a-f0-9]{64}$/.test(hash)
type ProposalSnapshot = SetupProposal & { expiresAt: number }
const SCOPE_FIELDS = ['merge_policy', 'enabled', 'github_auth_mode', 'max_approval_rounds', 'max_concurrent_dispatched',
  'max_verification_retries', 'max_auto_merges_per_day', 'max_build_parallelism', 'builds_out_of_tree', 'dispatch_label', 'design_label']

function completePlan(plan: SetupPlan | null | undefined, proposal: SetupProposal): plan is SetupPlan {
  return !!plan && plan.format_version === 1 && typeof plan.repo_owner === 'string' && typeof plan.repo_name === 'string'
    && Number.isSafeInteger(plan.owner_user_id) && Number.isSafeInteger(plan.repository_id)
    && typeof plan.base_branch === 'string' && /^[a-f0-9]{40}$/.test(plan.base_commit)
    && typeof plan.team_name === 'string' && typeof plan.checkout?.path === 'string' && typeof plan.checkout.clone === 'boolean'
    && (plan.checkout.clone ? plan.checkout.existing === null : !!plan.checkout.existing?.folder && !!plan.checkout.existing?.git_folder)
    && ['claude-code', 'codex-cli'].includes(plan.harness)
    && [plan.dispatch_label, plan.design_label].every(label => typeof label?.name === 'string' && typeof label.create === 'boolean') && Array.isArray(plan.roster) && plan.roster.length > 0
    && plan.roster.every(slot => typeof slot?.display_name === 'string' && typeof slot.role === 'string')
    && Array.isArray(plan.computer_changes) && Array.isArray(plan.reused_records)
    && !!plan.scope && SCOPE_FIELDS.every(key => Object.hasOwn(plan.scope, key))
    && plan.autonomy_enabled === false && plan.scope.enabled === false && plan.supervisor?.purpose === 'bind_supervisor'
    && plan.supervisor.actor_id === proposal.actor_id && plan.supervisor.session_id === proposal.session_id
    && plan.supervisor.source_team_id === proposal.source_team_id
    && typeof plan.supervisor.expected_team_context_key === 'string' && Number.isSafeInteger(plan.supervisor.expected_binding_version)
}

function Refusal({ text }: { text: string }) {
  return <p role="alert" className="rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm text-destructive">{text}</p>
}

function SetupProgress({ setupId, hash }: { setupId: string; hash: string | null }) {
  const [state, setState] = useState<SetupState | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [generation, refresh] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function read() {
      try {
        const next = await readSetupState(setupId, controller.signal)
        if (controller.signal.aborted) return
        if (next?.setup_id !== setupId || (hash !== null && next.plan_hash !== hash)
            || !['running', 'completed', 'failed', 'interrupted'].includes(next.status)
            || !Array.isArray(next.completed_steps) || next.completed_steps.length === 0
            || next.completed_steps.some((step, index) => step !== STEPS[index])
            || (next.status === 'completed' && (next.completed_steps.length !== STEPS.length || next.team_id === null || !Number.isSafeInteger(next.team_id) || next.team_id <= 0))) {
          throw new Error('Unclear setup state')
        }
        setState(next)
        setError(null)
        if (next.status === 'running') timer = setTimeout(() => void read(), 3000)
      } catch (problem) {
        if (!controller.signal.aborted) setError(setupErrorText(errorCode(problem)))
      }
    }
    void read()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [setupId, hash, generation])
  return (
    <section aria-label="Setup progress" className="space-y-2 rounded-md border p-3 text-sm">
      {error ? <><Refusal text={error} /><Button variant="outline" onClick={() => refresh(value => value + 1)}>Read progress again</Button></> :
        <p role="status" className={state?.status === 'completed' ? 'font-semibold text-success' : 'font-semibold'}>
          {state ? ({ running: 'Setup running', completed: 'Setup completed', failed: 'Setup failed', interrupted: 'Setup interrupted' }[state.status]) : 'Reading setup progress…'}
        </p>}
      <ol className="space-y-1">
        {STEPS.map((step, index) => <li key={step}>{STEP_LABELS[index]}: {state?.completed_steps.includes(step) ? 'Done' : 'Pending'}</li>)}
      </ol>
      {!error && state?.status === 'completed' && <Link className="font-medium text-primary underline" to={`/teams/${state.team_id}`}>Review agent launch in Teams</Link>}
      {!error && (state?.status === 'failed' || state?.status === 'interrupted') && <Refusal text={
        state.error_code ? setupErrorText(state.error_code) : 'Review the current team and confirm a new preview before setup continues.'
      } />}
    </section>
  )
}

type Decision = { kind: 'review' | 'sending' } | { kind: 'refused' | 'uncertain' | 'declined'; text: string } |
  { kind: 'accepted'; setupId: string }

function ProposalReview({ proposal, unavailable, previousHash, rememberUnclear, refresh, close }: {
  proposal: ProposalSnapshot; unavailable: string | null; previousHash: string | null | undefined
  rememberUnclear: (hash: string | null) => void; refresh: () => void; close: () => void
}) {
  const [preview, setPreview] = useState<SetupPreview | null>(null)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [initialHash] = useState(previousHash)
  const [expired, setExpired] = useState(() => Date.now() >= proposal.expiresAt)
  const [confirming, setConfirming] = useState(false)
  const [decision, setDecision] = useState<Decision>(previousHash === undefined ? { kind: 'review' } :
    { kind: 'uncertain', text: 'The decision is unconfirmed. Read its current result.' })
  const busy = useRef(false)
  const alive = useRef(true)
  useEffect(() => {
    alive.current = true
    const controller = new AbortController()
    if (initialHash === undefined) {
      void previewSetupProposal(proposal.proposal_id, controller.signal).then(result => {
        if (!controller.signal.aborted) setPreview(result)
      }).catch(problem => {
        if (!controller.signal.aborted) setPreviewError(setupErrorText(errorCode(problem)))
      })
    }
    const timer = setTimeout(() => setExpired(true), Math.max(0, proposal.expiresAt - Date.now()))
    return () => { alive.current = false; controller.abort(); clearTimeout(timer) }
    // A selected proposal is a snapshot. Later list refreshes do not change this preview or its expiry.
  }, [proposal, initialHash])

  const reason = expired ? 'This proposal expired. Review the current proposals.' : unavailable
  const hash = initialHash ?? preview?.plan_hash ?? null
  const rawPlan = preview?.plan
  const planText = preview?.resolvedPlanText
  const plan = planText && completePlan(rawPlan, proposal) ? rawPlan : null
  const checksReady = preview && ['ready', 'repairable'].includes(preview.status) && Object.values(preview.checks ?? {}).length > 0
    && Object.values(preview.checks).every(check => ['ready', 'repairable'].includes(check.status))
  const canDecide = decision.kind === 'review' && !reason && (!!preview || !!previewError)
  const canApprove = canDecide && !!plan && fullHash(hash) && !!checksReady

  async function reconcile() {
    try {
      const current = await readSetupProposal(proposal.proposal_id)
      if (!alive.current) return
      if (current?.proposal_id === proposal.proposal_id && current.status === 'accepted' && isId(current.setup_id)) {
        setDecision({ kind: 'accepted', setupId: current.setup_id })
      } else {
        setDecision({ kind: 'uncertain', text: 'The decision is unconfirmed. Check its result again before any further setup.' })
      }
    } catch (problem) {
      if (alive.current) setDecision({ kind: 'uncertain', text: `${setupErrorText(errorCode(problem))} The decision is unconfirmed.` })
    }
  }

  async function checkAgain() {
    if (busy.current) return
    busy.current = true
    try { await reconcile() } finally { busy.current = false }
  }

  async function decide(approve: boolean) {
    if (busy.current || Date.now() >= proposal.expiresAt || !(approve ? canApprove : canDecide)) return
    busy.current = true
    setConfirming(false)
    setDecision({ kind: 'sending' })
    try {
      if (approve && hash) {
        const result = await approveSetupProposal(proposal.proposal_id, hash)
        if (result?.status !== 'running' || !isId(result.setup_id)) throw new Error('Unclear acceptance')
        if (alive.current) setDecision({ kind: 'accepted', setupId: result.setup_id })
      } else {
        const result = await declineSetupProposal(proposal.proposal_id)
        if (result?.proposal_id !== proposal.proposal_id || result.status !== 'declined') throw new Error('Unclear decline')
        if (alive.current) setDecision({ kind: 'declined', text: 'Proposal declined' })
      }
    } catch (problem) {
      if (!alive.current) return
      const code = errorCode(problem)
      const text = setupErrorText(code)
      if (problem instanceof ApiHttpError && problem.status >= 400 && problem.status < 500 && text !== UNKNOWN_SETUP_ERROR
          && code !== 'setup_proposal_decided' && code !== 'setup_accept_failed') {
        setDecision({ kind: 'refused', text })
      } else {
        rememberUnclear(hash)
        await reconcile()
      }
    } finally { busy.current = false; if (alive.current) refresh() }
  }

  return (
    <Dialog open onOpenChange={open => { if (!open && !busy.current) close() }}>
      <DialogContent className={`${MODAL_SIZES.SM} w-[calc(100%-1rem)] gap-3 p-4 sm:p-6`}>
        <DialogHeader className="min-w-0 pr-5">
          <DialogTitle>Review setup proposal</DialogTitle>
          <DialogDescription className="break-all">{repository(proposal)} · Proposal {proposal.proposal_id}</DialogDescription>
        </DialogHeader>
        {decision.kind === 'review' && reason && <Refusal text={reason} />}
        {previewError && <Refusal text={previewError} />}
        {decision.kind === 'review' && !preview && !previewError && <p role="status" className="text-sm text-muted-foreground">Reading the setup plan…</p>}
        {preview && <section aria-label="Preflight checks" className="space-y-1 rounded-md border p-3 text-sm">
          <h3 className="font-semibold">Preflight checks</h3>
          {Object.entries(preview.checks ?? {}).map(([name, check]) => (
            <p key={name}>{HARNESS_CHECK_NAMES.get(name) ?? name.replaceAll('_', ' ')}: <strong>{check.status}</strong>. {check.remedy}</p>
          ))}
          {preview.deferred?.length > 0 && <p>Checks after cloning: {preview.deferred.join(', ')}</p>}
          {!checksReady && <p className="font-medium text-[hsl(36_92%_32%)] dark:text-warning">Setup cannot start until the checks are ready.</p>}
        </section>}
        {plan && planText && fullHash(hash) && <SetupPlanView plan={plan} hash={hash} planText={planText} />}
        {!plan && hash && <p className="break-all text-xs">Plan hash: {hash}</p>}
        {preview && checksReady && (!plan || !fullHash(hash)) && <Refusal text="The complete setup plan could not be read. Review it again." />}
        {decision.kind === 'refused' && <Refusal text={decision.text} />}
        {decision.kind === 'declined' && <p role="status" className="font-semibold">{decision.text}</p>}
        {decision.kind === 'sending' && <p role="status">Reading the decision…</p>}
        {decision.kind === 'uncertain' && <div className="space-y-2"><Refusal text={decision.text} />
          <Button variant="outline" onClick={() => void checkAgain()}>Check result again</Button></div>}
        {decision.kind === 'accepted' && <SetupProgress setupId={decision.setupId} hash={hash} />}
        {decision.kind === 'review' && confirming && <p className="text-sm font-medium">Approve the displayed plan with its exact hash?</p>}
        {decision.kind === 'review' && <DialogFooter className="gap-2">
          {confirming ? <>
            <Button variant="outline" onClick={() => setConfirming(false)}>Cancel confirmation</Button>
            <Button disabled={!canApprove} onClick={() => void decide(true)}>Confirm approval</Button>
          </> : <>
            <Button variant="outline" disabled={!canDecide} onClick={() => void decide(false)}>Decline</Button>
            <Button disabled={!canApprove} onClick={() => setConfirming(true)}>Approve</Button>
          </>}
        </DialogFooter>}
      </DialogContent>
    </Dialog>
  )
}

/** This card is mounted only for the current signed-in admin. Its reads have no shared account cache. */
export function SetupProposals() {
  const [list, setList] = useState<ProposalSnapshot[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [generation, setGeneration] = useState(0)
  const [selected, setSelected] = useState<ProposalSnapshot | null>(null)
  const [unclear, setUnclear] = useState<Record<string, { proposal: ProposalSnapshot; hash: string | null }>>({})
  const refresh = () => setGeneration(value => value + 1)
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function read() {
      try {
        const readAt = Date.now()
        const rows = await listSetupProposals(controller.signal)
        if (controller.signal.aborted) return
        if (!Array.isArray(rows)) throw new Error('Unclear proposal list')
        setList(rows.map(row => ({ ...row, expiresAt: readAt + row.expires_in_seconds * 1000 })))
        setError(null)
      } catch (problem) {
        if (!controller.signal.aborted) setError(setupErrorText(errorCode(problem)))
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(() => void read(), 15000)
      }
    }
    void read()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [generation])

  const unavailable = selected && error ? error : selected && list && !list.some(row => row.proposal_id === selected.proposal_id)
    ? list.some(row => row.actor_id === selected.actor_id) ? 'This proposal was replaced. Review the newer proposal.'
      : 'This proposal expired or is no longer available. Review the current proposals.'
    : null
  const rows = [...(list ?? []), ...Object.values(unclear).map(entry => entry.proposal)
    .filter(proposal => !list?.some(row => row.proposal_id === proposal.proposal_id))]
  return (
    <section aria-label="Setup proposals" className="min-w-0 space-y-3 rounded-lg border bg-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="text-base font-semibold">Setup proposals</h2>
        <Button size="sm" variant="outline" onClick={refresh}>Refresh proposals</Button>
      </div>
      {error && <Refusal text={error} />}
      {!error && list === null && <p role="status" className="text-sm text-muted-foreground">Reading proposals…</p>}
      {!error && list !== null && rows.length === 0 && <p className="text-sm text-muted-foreground">No open setup proposals.</p>}
      {rows.length > 0 && <ul className="divide-y">
        {rows.map(proposal => <li key={proposal.proposal_id} className="flex flex-wrap items-center justify-between gap-2 py-2">
          <p className="min-w-0 flex-1 break-all font-medium">{repository(proposal)}</p>
          <Button size="sm" variant="outline" aria-label={`${Object.hasOwn(unclear, proposal.proposal_id) ? 'Check decision for' : 'Review'} ${repository(proposal)}`}
            onClick={() => setSelected(proposal)}>{Object.hasOwn(unclear, proposal.proposal_id) ? 'Check decision' : 'Review'}</Button>
        </li>)}
      </ul>}
      {selected && <ProposalReview key={selected.proposal_id} proposal={selected} unavailable={unavailable}
        previousHash={unclear[selected.proposal_id]?.hash}
        rememberUnclear={hash => setUnclear(previous => ({ ...previous, [selected.proposal_id]: { proposal: selected, hash } }))}
        refresh={refresh} close={() => setSelected(null)} />}
    </section>
  )
}
