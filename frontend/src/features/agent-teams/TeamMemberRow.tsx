import { useState } from 'react'
import { ChevronDown, ChevronRight, MoreHorizontal } from 'lucide-react'

import { AgentStatusBadges } from '@/components/shared/AgentStatusBadges'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { harnesses } from '@/features/factory/filterHelpers'
import { getTeamSlotColorClasses } from '@/lib/agentTeamColors'
import { cn } from '@/lib/utils'
import type { AgentStatus } from '@/types/agentStatus'
import type { AgentTeamSlot } from '@/types/agentTeams'
import { MemberQueue } from './MemberQueue'
import type { useTeamAction } from './teamActionPermissions'

export interface MemberActions {
  onLaunch: () => void
  onEdit: () => void
  onSetLeader: (() => void) | null
  onMove: (direction: -1 | 1) => void
  onDelete: () => void
}

/** Wake reasons with a Mail remedy. A touch screen cannot read it from the badge tooltip. */
const MAIL_WAKE_REASONS = ['mail_token_missing', 'mail_retry_unverified']

/** One compact row. The charter and the technical fields show only when the row is expanded. */
export function TeamMemberRow({
  teamId,
  slot,
  isLeader,
  first,
  last,
  status,
  actions,
  permission,
}: {
  teamId: number
  slot: AgentTeamSlot
  isLeader: boolean
  first: boolean
  last: boolean
  status: AgentStatus | null | undefined
  actions: MemberActions
  permission?: Pick<ReturnType<typeof useTeamAction>, 'aria' | 'isAllowed'>
}) {
  const [expanded, setExpanded] = useState(false)
  const [menuOpen, setMenuOpen] = useState(false)
  const colors = getTeamSlotColorClasses(slot.ui_color)
  const harness = (harnesses as Record<string, string>)[slot.provider] ?? slot.provider
  const options = slot.launch_options
  const model = (options?.platform === 'bedrock' && options.bedrock_model) || options?.model
  const effort = options?.reasoning_effort
  const detailsId = `member-details-${slot.id}`
  const trustPending = slot.workspace_trust_status === 'pending'
  const trustFailed = slot.workspace_trust_status === 'failed'
  const mailGuidance = expanded && MAIL_WAKE_REASONS.includes(status?.wake_reason ?? '')
  const choose = (action: () => void) => () => {
    if (permission && !permission.isAllowed()) return
    setMenuOpen(false)
    action()
  }
  return (
    <li className={cn('rounded-lg border', colors.card)}>
      <div className="flex flex-wrap items-center gap-3 px-3 py-1">
        <div className="flex min-w-40 max-w-full flex-1 flex-wrap items-center gap-x-3">
        <button
          type="button"
          className="flex min-w-0 max-w-full items-center gap-2 text-left"
          aria-expanded={expanded}
          aria-controls={detailsId}
          aria-label={`Details for ${slot.display_name}`}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? <ChevronDown className="h-4 w-4 shrink-0" aria-hidden="true" /> : <ChevronRight className="h-4 w-4 shrink-0" aria-hidden="true" />}
          <span className="truncate font-semibold">{slot.display_name}</span>
          {isLeader && <Badge variant="outline" title="This slot has the explicit Leader assignment.">Leader</Badge>}
          {!slot.enabled && <Badge variant="secondary">Disabled</Badge>}
        </button>
        <MemberQueue teamId={teamId} slotId={slot.id} name={slot.display_name} enabled={slot.enabled} />
        </div>
        <span className="text-sm text-muted-foreground [overflow-wrap:anywhere]">{harness}{model ? ` · ${model}` : ''}{effort ? ` · ${effort} effort` : ''}</span>
        <span className="min-w-24 text-sm">{slot.role || 'Unassigned'}</span>
        {/* The reason makes the badge group wide. On its own last line it does not move the actions button, or its menu. */}
        <AgentStatusBadges status={status} compact={!mailGuidance} showToolCatalog className={cn(mailGuidance && 'order-last basis-full')} />
        {/* ml-auto keeps the button at the right end of its line. The menu opens to the left of it, so it stays in the card. */}
        <div className="relative ml-auto">
          <Button
            variant="outline"
            size="sm"
            aria-label={`Actions for ${slot.display_name}`}
            aria-haspopup="menu"
            aria-expanded={menuOpen}
            onClick={() => setMenuOpen((value) => !value)}
          >
            <MoreHorizontal className="h-4 w-4" />
          </Button>
          {menuOpen && (
            <div
              role="menu"
              aria-label={`Actions for ${slot.display_name}`}
              className="absolute right-0 top-full z-20 mt-1 grid w-40 gap-1 rounded-md border bg-popover p-1 text-popover-foreground shadow-md"
              onKeyDown={(event) => { if (event.key === 'Escape') setMenuOpen(false) }}
            >
              <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start" disabled={!slot.enabled && !permission?.aria} onClick={choose(() => { if (slot.enabled) actions.onLaunch() })}>Launch</Button>
              <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start" onClick={choose(actions.onEdit)}>Edit</Button>
              {actions.onSetLeader && (
                <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start" onClick={choose(actions.onSetLeader)}>Set Leader</Button>
              )}
              <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start" disabled={first && !permission?.aria} onClick={choose(() => { if (!first) actions.onMove(-1) })}>Move up</Button>
              <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start" disabled={last && !permission?.aria} onClick={choose(() => { if (!last) actions.onMove(1) })}>Move down</Button>
              <Button {...permission?.aria} role="menuitem" variant="ghost" size="sm" className="justify-start text-destructive" onClick={choose(actions.onDelete)}>Delete</Button>
            </div>
          )}
        </div>
      </div>
      {(trustPending || trustFailed) && (
        <div className="border-t px-3 py-1.5" role="status">
          <Badge
            variant="outline"
            title={trustPending
              ? "The agent's configuration is busy. Launch again to retry."
              : 'Check the agent configuration helper before launching.'}
          >
            {trustPending ? 'Folder trust pending' : 'Folder trust failed'}
          </Badge>
        </div>
      )}
      {slot.last_start_notice && (
        <p className="border-t px-3 py-1.5 text-sm [overflow-wrap:anywhere]" role="status">{slot.last_start_notice}</p>
      )}
      {(slot.area_labels?.length || slot.expertise) && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 border-t px-3 py-1.5 text-xs">
          <span className="uppercase text-muted-foreground">GitHub dispatch routing</span>
          {slot.area_labels && slot.area_labels.length > 0 ? (
            slot.area_labels.map((label) => <Badge key={label} variant="secondary">{label}</Badge>)
          ) : (
            <span>{isLeader ? 'None (the Leader routes this slot)' : 'None'}</span>
          )}
          {slot.expertise && (
            <>
              <span className="uppercase text-muted-foreground">Expertise</span>
              <span className="text-muted-foreground">{slot.expertise}</span>
            </>
          )}
        </div>
      )}
      {expanded && (
        <div id={detailsId} className="grid gap-3 border-t px-3 py-3 text-sm md:grid-cols-2">
          {slot.charter && (
            <div className="md:col-span-2">
              <p className="text-xs uppercase text-muted-foreground">Charter</p>
              <p className="mt-1 whitespace-pre-wrap">{slot.charter}</p>
            </div>
          )}
          <div>
            <p className="text-xs uppercase text-muted-foreground">Folder</p>
            <p className="mt-1 break-all">{slot.repo_path}</p>
          </div>
          <div>
            <p className="text-xs uppercase text-muted-foreground">Repo</p>
            <p className="mt-1">{slot.repo_name}</p>
          </div>
          <div>
            <p className="text-xs uppercase text-muted-foreground">Session</p>
            <p className="mt-1">{slot.launch_mode}</p>
          </div>
          <div>
            <p className="text-xs uppercase text-muted-foreground">Writing style</p>
            <p className="mt-1">{slot.controlled_language_enabled === false ? 'Own writing style' : 'ASD-STE100'}</p>
          </div>
          {slot.ui_color && (
            <div>
              <p className="text-xs uppercase text-muted-foreground">Colour</p>
              <Badge variant="outline" className={cn('mt-1', colors.badge)}>{slot.ui_color}</Badge>
            </div>
          )}
          {slot.warnings && slot.warnings.length > 0 && (
            <div className="md:col-span-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-amber-800 dark:text-amber-300">
              {slot.warnings.join('; ')}
            </div>
          )}
        </div>
      )}
    </li>
  )
}
