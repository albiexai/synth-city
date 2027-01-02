import { providerLabel } from './types'
import type { SetupPlan } from './setupProposalApi'

const field = (name: string) => name.replaceAll('_', ' ')
const setting = (value: string | number | boolean) => typeof value === 'boolean' ? value ? 'On' : 'Off' : String(value)

export function SetupPlanView({ plan, hash, planText }: { plan: SetupPlan; hash: string; planText: string }) {
  return (
    <div className="min-w-0 space-y-3 break-words text-sm">
      <section aria-label="Repository and checkout" className="space-y-1 rounded-md border p-3">
        <h3 className="font-semibold">Repository and checkout</h3>
        <p className="font-medium break-all">{plan.repo_owner}/{plan.repo_name}</p>
        <p>Repository ID: {plan.repository_id}</p>
        <p>Base branch: {plan.base_branch}</p>
        <p className="break-all">Base commit: {plan.base_commit}</p>
        <p className="break-all">Folder: {plan.checkout.path}</p>
        <p>{plan.checkout.clone ? 'Clone required' : 'Use the existing checkout'}</p>
        {plan.checkout.existing && <>
          <p className="break-all">Fetch origin: {plan.checkout.existing.fetch_origin}</p>
          <p className="break-all">Push origin: {plan.checkout.existing.push_origin}</p>
        </>}
        <ul className="space-y-1">
          {[plan.dispatch_label, plan.design_label].map(label => (
            <li key={label.name} className="flex flex-wrap gap-x-2">
              <span className="break-all">{label.name}</span>
              <span className="text-muted-foreground">{label.create ? 'Create label' : 'Keep label'}</span>
            </li>
          ))}
        </ul>
      </section>
      <section aria-label="Team and Supervisor" className="space-y-1 rounded-md border p-3">
        <h3 className="font-semibold">Team and Supervisor</h3>
        <p>Team: {plan.team_name}</p>
        <p>Harness: {providerLabel(plan.harness)}</p>
        <ul className="space-y-1">{plan.roster.map(slot => (
          <li key={slot.display_name} className="flex flex-wrap gap-x-2">
            <span>{slot.display_name}</span><span className="text-muted-foreground">{slot.role}</span>
          </li>
        ))}</ul>
        <p>Bind Supervisor {plan.supervisor.actor_id} from team {plan.supervisor.source_team_id}.</p>
        <p>Team autonomy: <strong>{setting(plan.autonomy_enabled)}</strong></p>
      </section>
      <section aria-label="Repository scope settings" className="space-y-1 rounded-md border p-3">
        <h3 className="font-semibold">Repository scope settings</h3>
        <dl className="grid gap-x-3 gap-y-1 sm:grid-cols-2">
          {Object.entries(plan.scope).map(([key, value]) => (
            <div key={key} className="min-w-0">
              <dt className="text-muted-foreground">{key === 'enabled' ? 'Repository scope' : field(key)}</dt>
              <dd className="break-all font-medium">{setting(value)}</dd>
            </div>
          ))}
        </dl>
      </section>
      <section aria-label="Changes on this computer" className="space-y-1 rounded-md border p-3">
        <h3 className="font-semibold">Changes on this computer</h3>
        {plan.computer_changes.length === 0 ? <p>No additional changes.</p> : plan.computer_changes.map(change => (
          <p key={change.kind + change.path} className="break-all">{field(change.kind)}: {change.path}</p>
        ))}
        <p>Recorded setup steps to use again: {plan.reused_records.length}</p>
        <p>Member launch requires separate review.</p>
      </section>
      <details open className="min-w-0 rounded-md border bg-accent p-3">
        <summary className="cursor-pointer font-medium">Complete resolved plan</summary>
        <pre className="mt-2 whitespace-pre-wrap break-all text-xs">{planText}</pre>
      </details>
      <p className="break-all text-xs"><span className="font-medium">Plan hash: </span><span>{hash}</span></p>
    </div>
  )
}
