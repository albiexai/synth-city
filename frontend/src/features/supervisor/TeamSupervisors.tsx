import { Link } from 'react-router-dom'
import { SupervisorStatus } from '@/features/agent-teams/SupervisorStatus'
import type { AgentTeamSummary } from '@/types/agentTeams'
import type { TeamSupervisors as Read } from './types'

/** The Supervisors that this page does not run or own: external ones, and the default one of a team (#3675). */
export function TeamSupervisors({ read }: { read: Read }) {
  const rows = read.teams.filter((row) => row.external || row.is_default)
  if (rows.length === 0) return null
  return (
    <section aria-label="External and default Supervisors" className="rounded-lg border bg-card">
      <div className="space-y-1 px-4 pb-2 pt-3.5">
        <h2 className="text-base font-semibold">External and default Supervisors</h2>
        {rows.some((row) => row.external) && (
          <p className="max-w-prose text-sm text-muted-foreground">
            An external Supervisor runs outside the factory, so there is no terminal, no chat, and no start or stop here.
          </p>
        )}
        <p className="max-w-prose text-sm text-muted-foreground">A Director changes the assignment on the team page.</p>
      </div>
      <ul>
        {rows.map((row) => (
          <li key={row.preset_id} className="space-y-1 break-words border-t px-4 py-3 text-sm">
            <p className="text-base font-semibold">{row.supervisor_name}</p>
            <p className="text-muted-foreground">
              {row.is_default ? `Default Supervisor${row.external ? ', external' : ''}` : 'External Supervisor'}
              {' · '}
              <Link className="underline underline-offset-4" to={`/teams/${row.preset_id}`}>{row.team_name}</Link>
            </p>
            {/* The words and colours of the team page's header. The status reads only these two fields of a summary. */}
            <SupervisorStatus summary={{ checked_at: read.checked_at, supervisor_observation: row } as unknown as AgentTeamSummary} />
            <p className="text-muted-foreground">
              Last check-in: {row.checked_at ? new Date(row.checked_at).toLocaleString() : 'none yet'}
            </p>
          </li>
        ))}
      </ul>
    </section>
  )
}
