import { useRef, useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Copy, Edit, Play, Zap } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { anchor } from '@/features/factory/components/styles'
import { useObservation } from '@/features/factory/reads'
import type { WorkListResponse } from '@/types/factory'
import type { AgentTeamPreset, AgentTeamSummary, TeamGithubScopeListResponse } from '@/types/agentTeams'
import { ReadOnlyNotice } from './ReadOnlyNotice'
import { useTeamAction } from './teamActionPermissions'
import { DispatchPauseNotice } from './DispatchPauseNotice'
import { autonomousLeaderSlotId } from './leaderSlot'
import { SupervisorBindingDialog } from './SupervisorBindingDialog'
import { SupervisorStatus } from './SupervisorStatus'
import { directorActorLabel, directorDate, type DirectorRead } from './useTeamDirectors'

/**
 * The first thing on a team page: what the team is, whether it runs, who leads
 * it and where its work and repositories are. It holds no form: the supervisor editor opens in a dialog.
 */
export function TeamHeader({
  preset,
  onEdit,
  onDuplicate,
  onPlan,
  planDisabled,
  onAutonomy,
  directorRead,
}: {
  preset: AgentTeamPreset
  onEdit: () => void
  onDuplicate: () => void
  onPlan: () => void
  planDisabled: boolean
  // Opens the Autonomy tab at the existing switch. The switch itself stays there.
  onAutonomy: () => void
  directorRead?: Pick<DirectorRead, 'listing' | 'users'>
}) {
  const director = useTeamAction('team_director', preset.id)
  const duplicate = useTeamAction('any_user')
  const { search } = useLocation()
  const summaryRead = useObservation<AgentTeamSummary>(`agent-teams/presets/${preset.id}/summary`)
  const summary = summaryRead.data
  const [supervisorOpen, setSupervisorOpen] = useState(false)
  const editSupervisor = useRef<HTMLButtonElement>(null)
  const scopes = useObservation<TeamGithubScopeListResponse>(`agent-teams/presets/${preset.id}/github-scopes`).data
  const work = useObservation<WorkListResponse>(`factory/work-items?team_id=${preset.id}&limit=1`).data
  const leaderId = autonomousLeaderSlotId(preset.leader_slot_id ?? null, preset.slots)
  const leader = preset.slots.find((slot) => slot.id === leaderId)
  const items = work?.counts.total
  const directorListing = directorRead?.listing
  const creatorId = directorListing?.created_by_user_id
  const creator = creatorId === null ? 'before users existed'
    : creatorId === undefined ? null : directorActorLabel(directorRead?.users ?? null, creatorId)
  const created = creatorId == null ? null : directorDate(preset.created_at)
  return (
    <header className="space-y-2" aria-label={`Team: ${preset.name}`}>
      <div className={`flex flex-wrap justify-between gap-3 ${director.reason ? 'items-start' : 'items-center'}`}>
        {/* #2255: the reason and the add-yourself link sit under the title, in the same column. With a reason, the column
            has a 20rem basis, so on a phone it takes the whole row and the actions wrap below it. */}
        <div className={`min-w-0 space-y-2 ${director.reason ? 'flex-1 basis-80' : ''}`}>
          <div className="flex flex-wrap items-center gap-3">
            <h2 className="text-2xl font-semibold">{preset.name}</h2>
            <span
              className={`rounded border px-2 text-xs font-medium ${preset.autonomy_enabled
                ? 'border-success/60 text-success'
                : 'border-border text-muted-foreground'}`}
            >
              {preset.autonomy_enabled ? 'Running' : 'Paused'}
            </span>
          </div>
          <ReadOnlyNotice {...director} />
        </div>
        <div className="flex flex-wrap gap-2">
          <Button variant="outline" {...director.aria} onClick={() => director.run(onAutonomy)}>
            <Zap className="mr-2 h-4 w-4" />
            {preset.autonomy_enabled ? 'Turn off autonomy' : 'Turn on autonomy'}
          </Button>
          <Button {...director.aria} onClick={() => director.run(onPlan)} disabled={planDisabled && director.allowed}>
            <Play className="mr-2 h-4 w-4" />
            Plan launch
          </Button>
          <Button variant="outline" {...director.aria} onClick={() => director.run(onEdit)}>
            <Edit className="mr-2 h-4 w-4" />
            Edit team
          </Button>
          {!director.allowed && duplicate.allowed && (
            <Button variant="outline" onClick={() => duplicate.run(onDuplicate)}>
              <Copy className="mr-2 h-4 w-4" />
              Duplicate team
            </Button>
          )}
        </div>
      </div>
      <DispatchPauseNotice pause={preset} />
      {preset.description && <p className="text-muted-foreground">{preset.description}</p>}
      <dl className="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
        <div className="flex items-center gap-1">
          <dt className="text-muted-foreground">Leader:</dt>
          <dd>{leader ? leader.display_name : 'none set'}</dd>
        </div>
        {summary && (
          <div className="flex items-center gap-1">
            <dt className="text-muted-foreground">{summary.supervisor_source === 'factory' ? 'Factory Supervisor' : 'Supervisor'}:</dt>
            <dd><SupervisorStatus summary={summary} /></dd>
            <Button
              ref={editSupervisor}
              variant="link"
              size="sm"
              className="h-auto p-0"
              aria-label={`Edit supervisor binding for ${preset.name}`}
              {...director.aria}
              onClick={() => director.run(() => setSupervisorOpen(true))}
            >
              Edit
            </Button>
            {!director.allowed && <Button variant="link" size="sm" className="h-auto p-0" onClick={() => setSupervisorOpen(true)}>
              View supervisor history
            </Button>}
            <SupervisorBindingDialog
              presetId={preset.id}
              presetName={preset.name}
              observation={summary.supervisor_observation ?? null}
              open={supervisorOpen}
              onOpenChange={setSupervisorOpen}
              refresh={summaryRead.refresh}
              onReturnFocus={() => editSupervisor.current?.focus()}
            />
          </div>
        )}
        {scopes && (
          <div className="flex items-center gap-1">
            <dt className="text-muted-foreground">Repositories:</dt>
            <dd>
              {scopes.scopes.length}{' '}
              <Link className={anchor} to="/repositories">Manage ›</Link>
            </dd>
          </div>
        )}
        {work && (
          <div className="flex items-center gap-1">
            <dt className="text-muted-foreground">Work:</dt>
            <dd>
              {items} {items === 1 ? 'item' : 'items'}, {work.counts.active} active{' '}
              <Link className={anchor} to={`/work?team_id=${preset.id}`}>View in Work ›</Link>
            </dd>
          </div>
        )}
        {directorListing && (
          <div className="flex items-center gap-1">
            <dt className="text-muted-foreground">Directors:</dt>
            <dd>
              <Link className={`${anchor} inline-flex items-center gap-1`}
                to={{ pathname: `/teams/${preset.id}`, search, hash: '#directors' }} aria-label="View Directors">
                {directorListing.directors.length === 0 ? 'None assigned' : directorListing.directors.slice(0, 3).map((director) => {
                  const user = directorRead?.users?.find(({ id }) => id === director.user_id)
                  const name = user?.github_login ?? director.display_name
                  return <span key={director.user_id} title={name} aria-hidden="true"
                    className="inline-flex size-6 items-center justify-center overflow-hidden rounded-full bg-primary/15 text-[10px] font-semibold text-primary">
                    {user?.github_avatar_url
                      ? <img alt="" src={user.github_avatar_url} referrerPolicy="no-referrer" className="size-full object-cover" />
                      : name.trim().split(/\s+/).slice(0, 2).map((part) => part[0]?.toUpperCase()).join('')}
                  </span>
                })}
                {directorListing.directors.length > 3 && <span>+{directorListing.directors.length - 3}</span>}
              </Link>
            </dd>
          </div>
        )}
        {creator !== null && (
          <div className="flex flex-wrap items-baseline gap-1">
            <dt className="text-muted-foreground">Created by:</dt>
            <dd>{creator}{created && <span className="text-muted-foreground"> · {created}</span>}</dd>
          </div>
        )}
      </dl>
    </header>
  )
}
