import { useMemo, useRef, useState, type ReactNode } from 'react'
import { Eye, Play, Square } from 'lucide-react'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { usePermissions } from '@/features/auth/usePermissions'
import { useAuthState } from '@/features/auth/useSession'
import { useObservation } from '@/features/factory/reads'
import { UserAvatar } from '@/features/users/AccountPreview'
import type { FactoryUser } from '@/features/users/api'
import type { AgentTeamPresetListResponse } from '@/types/agentTeams'
import { launchSupervisor, restartSupervisor, stopSupervisor } from './api'
import { CHAT_LINKS } from './chatApi'
import { ChatLinks } from './ChatLinks'
import { errorCode, SUPERVISOR_ERRORS, supervisorErrorText, type ErrorText } from './errors'
import { LaunchDialog } from './LaunchDialog'
import { FreshStart } from './LinkChatDialog'
import { StateBadge, SupervisorStatusCard } from './SupervisorStatusCard'
import { SetupProposals } from './SetupProposals'
import { SupervisorTerminal } from './SupervisorTerminal'
import { TeamSupervisors } from './TeamSupervisors'
import { UnownedSupervisors } from './UnownedSupervisors'
import { hasEnded, modeOf, providerLabel, servingFact, type ChatLink, type RestartMode, type SupervisorLaunchRequest, type SupervisorSession, type SupervisorSessionDetail, type TeamSupervisors as TeamSupervisorRead } from './types'
import { useSupervisorSessions } from './useSupervisorSessions'

const LEDE = 'Your Supervisor works on the teams you direct. Watch it, type to it when it needs you, and stop or restart it here.'

function Refusal({ text, action }: { text: ErrorText; action?: ReactNode }) {
  return (
    <div role="alert" className="space-y-2 rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm">
      <p className="font-semibold text-destructive">{text.title}</p>
      {text.detail && <p>{text.detail}</p>}
      {action}
    </div>
  )
}

const launchRequestOf = (session: SupervisorSession): SupervisorLaunchRequest => ({
  preset_id: session.preset_id, scope_id: session.scope_id, provider: session.provider as SupervisorLaunchRequest['provider'],
  model: session.model, effort: session.effort, permission_mode: modeOf(session),
})

export function SupervisorPage() {
  const permissions = usePermissions()
  const session = permissions.mode === 'session'
  const isAdmin = session && permissions.role === 'admin'
  // Read once the role is known, or an admin would get a member's typing terminal for a moment (#3301).
  const { own, watchable, rows, waiting, loaded, error, refresh } = useSupervisorSessions(session && !permissions.rolePending)
  const [watchId, setWatchId] = useState<number | null>(null)
  const [personalTerminal, setPersonalTerminal] = useState(false)
  const visible = isAdmin ? rows.filter((row) => row.state === 'running' || row.state === 'stopping') : watchable
  const watched = visible.find((row) => row.id === watchId && row.state === 'running')
  const watchedDetail = useObservation<SupervisorSessionDetail>(session && watched ? `supervisor-sessions/${watched.id}` : null)
  const presets = useObservation<AgentTeamPresetListResponse>(session ? 'agent-teams/presets' : null)
  const bound = useObservation<TeamSupervisorRead>(session ? 'supervisor-sessions/teams' : null)
  // An owner reads the names only to see which admin stopped their Supervisor.
  const users = useObservation<FactoryUser[]>(isAdmin || own?.stopped_by_admin_id != null ? 'users' : null, false)
  // The chats need the person's own id: an admin's list also has the chats of others.
  const { me } = useAuthState()
  const chats = useObservation<ChatLink[]>(session && me ? CHAT_LINKS : null)
  const [dialog, setDialog] = useState<{ initial?: SupervisorLaunchRequest } | null>(null)
  const [external, setExternal] = useState<SupervisorLaunchRequest | null>(null)
  const [stopping, setStopping] = useState<SupervisorSession | null>(null)
  const [notice, setNotice] = useState<ErrorText | null>(null)
  // A refused resume offers a fresh conversation or a launch with other settings.
  const [resumeRefused, setResumeRefused] = useState(false)
  const [busy, setBusy] = useState(false)
  // A ref, not state: a second click lands before the next render, and it must send nothing.
  const inFlight = useRef(false)

  const teamNames = useMemo(() => new Map((presets.data?.presets ?? []).map((team) => [team.id, team.name])), [presets.data])
  const ownerNames = useMemo(() => new Map((users.data ?? []).map((user) => [user.id, user.display_name || user.github_login])), [users.data])
  // Undefined while unknown: not yet read, or not an answer of this read.
  const boundRows = bound.data?.teams
  // A failed read proves nothing, also when an older answer is still here.
  const unread = bound.error ? 'The factory could not read which teams have a Supervisor, so you cannot launch now.'
    : boundRows ? null : 'Reading which teams have a Supervisor…'
  const takenBy = new Map((boundRows ?? []).filter((row) => row.taken).map((row) => [row.preset_id, row.supervisor_name]))
  const directed = (presets.data?.presets ?? []).filter((team) => permissions.canAct('team_director', team.id))
    .map(({ id, name }) => ({ id, name, takenBy: takenBy.get(id) }))

  async function guarded<T>(work: () => Promise<T>): Promise<T | undefined> {
    if (inFlight.current) return undefined
    inFlight.current = true
    setBusy(true)
    try { return await work() } finally { inFlight.current = false; setBusy(false) }
  }

  /** Launch. Answers null when it is settled, or the fixed text to show in the form that asked. */
  async function launch(request: SupervisorLaunchRequest): Promise<ErrorText | null> {
    const failure = await guarded(async () => {
      setNotice(null)
      setResumeRefused(false)
      try {
        await launchSupervisor(request)
        setExternal(null)
        return null
      } catch (problem) {
        const code = errorCode(problem)
        if (code === 'external_supervisor_recent' && !request.confirm_external_stopped) { setExternal(request); return null }
        setExternal(null)
        // The own Supervisor already runs: say so, and the refreshed page shows it.
        if (code === 'supervisor_session_active') { setNotice(SUPERVISOR_ERRORS.supervisor_session_active); return null }
        return supervisorErrorText(problem)
      } finally { await refresh() }
    })
    // undefined: another request was still running, so this one sent nothing and the form stays as it is.
    if (failure === undefined) return null
    if (failure === null) setDialog(null)
    return failure
  }

  /** Answers the refusal too, for a dialog that covers the notice. */
  async function act(work: () => Promise<unknown>): Promise<ErrorText | null> {
    return await guarded(async () => {
      setNotice(null)
      setResumeRefused(false)
      try { await work(); return null } catch (problem) {
        const text = supervisorErrorText(problem)
        setNotice(text)
        setResumeRefused(errorCode(problem) === 'supervisor_resume_unverified')
        return text
      } finally { await refresh() }
    }) ?? null
  }

  const openOtherSettings = () => { if (own !== null) setDialog({ initial: launchRequestOf(own) }) }
  const lifecycle = own === null ? undefined : {
    stop: () => void act(() => stopSupervisor(own.id)),
    restart: (mode: RestartMode) => void act(() => restartSupervisor(own.id, mode)),
    launchOther: openOtherSettings,
  }

  const freshStartActor = own?.state === 'running' && own.chat_ready === false ? own.actor_id : null
  const askingActors = rows.filter((row) => row.owner_user_id === me?.user_id && row.state === 'running' && modeOf(row) === 'ask').map((row) => row.actor_id)
  const startFresh = async () => own === null ? null : act(() => restartSupervisor(own.id, 'plain'))
  const needsFreshStart = chats.data?.some((link) => link.owner_user_id === me?.user_id && link.actor_id === freshStartActor)

  if (!session) {
    return (
      <section className="space-y-4">
        <h1 className="text-2xl font-semibold">Supervisor</h1>
        <div className="space-y-2 rounded-lg border bg-card p-6">
          <h2 className="text-lg font-semibold">{SUPERVISOR_ERRORS.supervisor_sessions_require_signin.title}</h2>
          <p className="max-w-prose text-muted-foreground">
            {SUPERVISOR_ERRORS.supervisor_sessions_require_signin.detail}
          </p>
        </div>
      </section>
    )
  }

  const servingText = (row: SupervisorSession) => {
    const fact = servingFact(row, teamNames)
    return `${fact.label.toLowerCase()} ${fact.value}`
  }
  const ownerOf = (row: SupervisorSession) => ownerNames.get(row.owner_user_id) ?? 'its owner'
  const nameOf = (row: SupervisorSession) => `${teamNames.get(row.preset_id) ?? 'Team'} Supervisor`
  // "Yet" only when the read says that no team has a Supervisor.
  const none = !unread && boundRows?.length === 0 ? 'You have no Supervisor yet' : 'You have no managed Supervisor'
  return (
    <section className="space-y-4">
      <header className="space-y-1">
        <h1 className="text-2xl font-semibold">Supervisor</h1>
        <p className="max-w-prose text-muted-foreground">{isAdmin
          ? 'As an admin you can watch and stop every Supervisor on this factory. Only each owner can start it and type.'
          : LEDE}</p>
      </header>
      {notice && <Refusal text={notice} action={resumeRefused && own?.my_role === 'type' && (
        <div className="flex flex-wrap gap-2">
          <Button type="button" variant="outline" size="sm" disabled={busy} onClick={() => lifecycle?.restart('plain')}>Start fresh</Button>
          <Button type="button" variant="outline" size="sm" disabled={busy} onClick={openOtherSettings}>Launch with other settings</Button>
        </div>
      )} />}
      {error !== null && <Refusal text={supervisorErrorText(error)} />}
      {isAdmin && users.error && <Refusal text={supervisorErrorText(users.error)} />}
      {isAdmin && me?.credential === 'session' && <SetupProposals key={me.user_id} />}
      {bound.error && <Refusal text={supervisorErrorText(bound.error)} />}
      {!loaded || (own === null && bound.data === null && bound.error === null) ? <p className="text-muted-foreground">Reading your Supervisor…</p> : own === null ? (
        <section aria-label={none} className="flex flex-col items-start gap-3 rounded-lg border bg-card p-6">
          <h2 className="text-lg font-semibold">{none}</h2>
          <p className="max-w-prose text-muted-foreground">
            A Supervisor checks your teams, answers their Mail and asks you when a decision is yours. It runs on this factory with the harness and model you choose, and it stays yours until you stop it.
          </p>
          <Button type="button" disabled={busy} onClick={() => setDialog({})}><Play className="mr-2 size-4" />Launch</Button>
        </section>
      ) : (
        <SupervisorStatusCard session={own} teamNames={teamNames} waiting={waiting} name="Your Supervisor" mine busy={busy} actions={lifecycle}
          stoppedBy={ownerNames.get(own.stopped_by_admin_id ?? 0) ?? undefined}
          notice={needsFreshStart && <FreshStart busy={busy} onStart={() => void startFresh()} />} />
      )}
      {isAdmin && !personalTerminal && own?.state === 'running' && (
        <Button type="button" size="sm" variant="outline" onClick={() => {
          setWatchId(null)
          setPersonalTerminal(true)
        }}>Open your terminal</Button>
      )}
      {!watched && own?.state === 'running' && (!isAdmin || personalTerminal) &&
        <SupervisorTerminal key={own.id} session={own} waiting={waiting} />}
      {own?.can_restart && !resumeRefused && hasEnded(own) && (
        <Button type="button" variant="outline" disabled={busy} onClick={openOtherSettings}>Launch with other settings</Button>
      )}
      {bound.data && boundRows && <TeamSupervisors read={bound.data} />}
      {loaded && me && <ChatLinks userId={me.user_id} isAdmin={isAdmin} ownerNames={ownerNames} freshStartActor={freshStartActor} askingActors={askingActors} busy={busy} onStartFresh={startFresh} />}
      {(isAdmin || visible.length > 0) && (
        <section aria-label={isAdmin ? 'Every Supervisor' : 'Supervisors you can watch'} className="rounded-lg border bg-card">
          <div className="flex flex-wrap items-baseline justify-between gap-2 px-4 pb-2 pt-3.5">
            <h2 className="text-base font-semibold">{isAdmin ? 'Every Supervisor' : 'Supervisors you can watch'}</h2>
            <span className="text-sm text-muted-foreground">{isAdmin ? 'Watch or stop' : 'You direct every team they serve.'}</span>
          </div>
          {isAdmin && loaded && visible.length === 0 && <p className="px-4 pb-3 text-sm text-muted-foreground">No Supervisors are running.</p>}
          <ul>
            {visible.map((row) => (
              <li key={row.id} className="flex flex-wrap items-center gap-x-3.5 gap-y-2 border-t px-4 py-3">
                {isAdmin && ownerNames.has(row.owner_user_id) &&
                  <UserAvatar name={ownerNames.get(row.owner_user_id) ?? ''} src={null} />}
                <div className="min-w-0 flex-1 basis-56">
                  <p className="font-semibold">{nameOf(row)}</p>
                  <p className="break-words text-sm text-muted-foreground">
                    {isAdmin && `${ownerNames.get(row.owner_user_id) ?? (users.data ? 'Owner unavailable' : 'Reading owner…')} · `}
                    {providerLabel(row.provider)} · {servingText(row)}
                  </p>
                </div>
                <StateBadge session={row} waiting={false} />
                {row.state === 'running' && (
                  <Button type="button" variant="outline" size="sm" aria-pressed={watched?.id === row.id}
                    aria-label={isAdmin ? `Watch ${nameOf(row)}` : undefined}
                    onClick={() => {
                      setPersonalTerminal(false)
                      setWatchId(watched?.id === row.id ? null : row.id)
                    }}><Eye />Watch</Button>
                )}
                {isAdmin && row.state === 'running' && row.my_role !== 'type' && (
                  <Button type="button" variant="outline" size="sm" disabled={busy}
                    aria-label={`Stop ${nameOf(row)} of ${ownerOf(row)}`} onClick={() => setStopping(row)}><Square />Stop</Button>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {watched && <>
        <p className="text-sm font-medium text-muted-foreground">
          Watching {nameOf(watched)}
          {isAdmin && ownerNames.has(watched.owner_user_id) && ` (${ownerNames.get(watched.owner_user_id)})`}
        </p>
        <SupervisorTerminal key={watched.id} session={{ ...watched, my_role: 'watch' }}
          waiting={watchedDetail.data?.id === watched.id && watchedDetail.data.waiting_input != null} />
      </>}
      {isAdmin && <UnownedSupervisors users={users.data ?? []} onAssigned={refresh} />}
      {dialog && <LaunchDialog initial={dialog.initial} teams={directed} unread={unread} loading={presets.data === null && !presets.stopped} busy={busy} onSubmit={launch} onClose={() => setDialog(null)} />}
      {stopping && <AlertDialog open>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle className="break-words">Stop the Supervisor of {ownerOf(stopping)}?</AlertDialogTitle>
            <AlertDialogDescription>
              It ends now, also in the middle of its work. Only {ownerOf(stopping)} can start it again. They see that you stopped it.
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy} onClick={() => setStopping(null)}>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={busy} onClick={(event) => {
              event.preventDefault()
              void act(() => stopSupervisor(stopping.id)).then(() => setStopping(null))
            }}>Stop Supervisor</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>}
      <AlertDialog open={external !== null}>
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{SUPERVISOR_ERRORS.external_supervisor_recent.title}</AlertDialogTitle>
            <AlertDialogDescription>Two Supervisors acting for the same teams would conflict. {SUPERVISOR_ERRORS.external_supervisor_recent.detail}</AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={busy} onClick={() => setExternal(null)}>Cancel</AlertDialogCancel>
            <AlertDialogAction disabled={busy} onClick={(event) => {
              event.preventDefault()
              if (external) void launch({ ...external, confirm_external_stopped: true }).then((failure) => { if (failure) { setExternal(null); setNotice(failure) } })
            }}>I stopped it</AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </section>
  )
}
