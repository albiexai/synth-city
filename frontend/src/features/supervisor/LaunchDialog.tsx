import { useState } from 'react'
import { Play } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group'
import { buildEndpoint } from '@/lib/api'
import { DOC_PATHS, MODAL_SIZES, docsUrl } from '@/lib/constants'
import { useObservation } from '@/features/factory/reads'
import type { TeamGithubScopeListResponse } from '@/types/agentTeams'
import type { ErrorText } from './errors'
import { modeLabel, PERMISSION_MODES, PROVIDER_LABELS, type SupervisorLaunchOptions, type SupervisorLaunchRequest, type SupervisorProvider } from './types'

const FIELD = 'mt-1 h-9 w-full rounded-md border bg-card px-2.5 text-sm'
const PROVIDERS = Object.keys(PROVIDER_LABELS) as SupervisorProvider[]

function defaultModelLabel(options: SupervisorLaunchOptions | null, failed: boolean): string {
  if (failed) return 'Harness default (team default unavailable)'
  if (!options) return 'Harness default (reading team default…)'
  if (options.default_model) {
    return `Team default: ${options.default_model}${options.default_effort ? ` (${options.default_effort})` : ''}`
  }
  return options.default_effort ? `Harness default (team effort: ${options.default_effort})` : 'Harness default'
}

/**
 * Launch your Supervisor: one team, one of its repositories, a harness and a model. `onSubmit` answers null when the
 * launch went through, or the fixed text of the refusal, which shows here.
 */
export function LaunchDialog({ teams, unread, initial, loading, busy, onSubmit, onClose }: {
  /** `takenBy`: another Supervisor has the team, so the factory would refuse a launch for it. */
  teams: { id: number; name: string; takenBy?: string }[]
  /** Why it is not known now which teams are taken. While it is set, no team can be chosen. */
  unread?: string | null
  initial?: Pick<SupervisorLaunchRequest, 'preset_id' | 'scope_id' | 'provider' | 'model' | 'permission_mode'>
  /** The teams read has not answered yet. */
  loading: boolean
  busy: boolean
  onSubmit: (request: SupervisorLaunchRequest) => Promise<ErrorText | null>
  onClose: () => void
}) {
  const [chosenTeam, setChosenTeam] = useState<number | null>(initial?.preset_id ?? null)
  // The first free team, and then its first repository, are the defaults. A choice is kept: no later read moves it to
  // another team or repository. When it is not available any more, the person chooses again.
  const free = teams.filter((team) => team.takenBy === undefined)
  if (chosenTeam === null && !unread && free.length > 0) setChosenTeam(free[0].id)
  const presetId = unread ? null : free.find((team) => team.id === chosenTeam)?.id ?? null
  const [scopeId, setScopeId] = useState<number | null>(initial?.scope_id ?? null)
  const [provider, setProvider] = useState<SupervisorProvider>(() => initial && PROVIDERS.includes(initial.provider) ? initial.provider : 'claude-code')
  const [selectedModel, setSelectedModel] = useState<{ endpoint: string | null; value: string; prefilled?: boolean } | null>(() =>
    initial?.model && PROVIDERS.includes(initial.provider) ? {
      endpoint: buildEndpoint('supervisor-sessions/launch-options', { preset_id: initial.preset_id, provider: initial.provider }),
      value: initial.model,
      prefilled: true,
    } : null,
  )
  const [chosenMode, setChosenMode] = useState(initial?.permission_mode)
  const [refusal, setRefusal] = useState<ErrorText | null>(null)
  const scopes = useObservation<TeamGithubScopeListResponse>(presetId === null ? null : `agent-teams/presets/${presetId}/github-scopes`, false)
  const repositories = scopes.data?.scopes.filter((scope) => scope.preset_id === presetId) ?? []
  if (scopeId === null && repositories.length > 0) setScopeId(repositories[0].id)
  const chosenScope = repositories.find((scope) => scope.id === scopeId)
  const modelEndpoint = presetId === null ? null : buildEndpoint('supervisor-sessions/launch-options', { preset_id: presetId, provider })
  const launchOptions = useObservation<SupervisorLaunchOptions>(modelEndpoint, false)
  const options = launchOptions.error ? null : launchOptions.data
  const models = options?.team_models ?? []
  const selection = selectedModel?.endpoint === modelEndpoint ? selectedModel : null
  const listedSelection = models.find((option) => option.model === selection?.value)
  const model = listedSelection?.selectable ? listedSelection.model : ''
  // Keep the stored model visible until the owner deliberately chooses a replacement if it cannot be selected.
  const unavailablePreviousModel = selection?.prefilled && !model ? selection.value : null
  const modes = (options?.permission_modes ?? []).filter((id) => Object.hasOwn(PERMISSION_MODES, id))
  // Without the list, the launch uses the chosen mode or the factory's default, and the factory checks it.
  const mode = modes.length === 0 ? chosenMode : modes.find((id) => id === (chosenMode ?? modes[0]))
  // The factory no longer allows the recorded mode. The owner chooses again: the form never changes it silently.
  const retiredMode = modes.length > 0 && mode === undefined ? chosenMode : undefined
  const ready = presetId !== null && chosenScope !== undefined && unavailablePreviousModel === null && retiredMode === undefined

  // Why there is no form: there is no team to launch for.
  const noTeam = teams.length === 0
    ? loading ? 'Reading your teams…' : 'You are not a Director of any team yet, so there is nothing to launch for.'
    : unread ? unread : free.length === 0
      ? `Each team that you direct has another Supervisor: ${teams.map((team) => `${team.name} (taken: ${team.takenBy})`).join(', ')}. A Director changes that on the team page.`
      : null

  async function submit() {
    if (!ready) return
    setRefusal(null)
    const failure = await onSubmit({ preset_id: presetId, scope_id: chosenScope.id, provider, model: model || null, permission_mode: mode })
    if (failure) setRefusal(failure)
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose() }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Launch your Supervisor</DialogTitle>
          <DialogDescription>It runs on this factory with the harness and model you choose.</DialogDescription>
        </DialogHeader>
        {noTeam ? <p role="status" className="text-sm text-muted-foreground">{noTeam}</p> : (
          <div className="space-y-3 text-sm font-medium">
            <label className="block">Team
              <select className={FIELD} value={presetId ?? ''} onChange={(event) => { setChosenTeam(Number(event.target.value)); setScopeId(null); setSelectedModel(null) }}>
                {presetId === null && <option value="" disabled>Choose a team</option>}
                {teams.map((team) => <option key={team.id} value={team.id} disabled={team.takenBy !== undefined}>{team.takenBy === undefined ? team.name : `${team.name} (taken: ${team.takenBy})`}</option>)}
              </select>
            </label>
            <label className="block">Repository
              <select className={FIELD} value={chosenScope?.id ?? ''} disabled={repositories.length === 0} onChange={(event) => setScopeId(Number(event.target.value))}>
                {!chosenScope && <option value="" disabled>{presetId === null ? 'Choose a team first' : repositories.length > 0 ? 'Choose a repository' : scopes.data ? 'This team has no repository' : 'Reading the repositories…'}</option>}
                {repositories.map((scope) => <option key={scope.id} value={scope.id}>{`${scope.repo_owner}/${scope.repo_name}`}</option>)}
              </select>
            </label>
            <label className="block">Harness
              <select className={FIELD} value={provider} onChange={(event) => { setProvider(event.target.value as SupervisorProvider); setSelectedModel(null) }}>
                {PROVIDERS.map((id) => <option key={id} value={id}>{PROVIDER_LABELS[id]}</option>)}
              </select>
            </label>
            <div>
              <label className="block">Model
                <select className={FIELD} value={unavailablePreviousModel ?? model} aria-describedby="supervisor-model-help" onChange={(event) => setSelectedModel({ endpoint: modelEndpoint, value: event.target.value })}>
                  <option value="">{presetId === null ? 'Harness default' : defaultModelLabel(options, Boolean(launchOptions.error))}</option>
                  {unavailablePreviousModel && !listedSelection && (
                    <option value={unavailablePreviousModel} disabled>{`${unavailablePreviousModel} (previous model, ${options || launchOptions.error ? 'unavailable' : 'checking availability…'})`}</option>
                  )}
                  {models.map((option) => <option key={option.model} value={option.model} disabled={!option.selectable}>{`${option.model} (${option.slot_names.join(', ')})${option.selectable ? '' : ' — different launch configuration'}`}</option>)}
                </select>
              </label>
              <p id="supervisor-model-help" className="mt-1 text-xs font-normal text-muted-foreground">Team default follows the team's settings at launch. An explicit model is saved for Restart.</p>
              {unavailablePreviousModel && <p role="status" className="mt-1 text-xs font-normal text-muted-foreground">Choose an available model or Team default to launch.</p>}
            </div>
            <div>
              <p id="supervisor-mode">When it needs permission</p>
              {modes.length > 0 ? (
                <RadioGroup className="mt-2 gap-3" aria-labelledby="supervisor-mode" value={mode ?? ''} onValueChange={setChosenMode}>
                  {modes.map((id) => (
                    <div key={id} className="flex items-start gap-2">
                      <RadioGroupItem value={id} id={`supervisor-mode-${id}`} aria-describedby={`supervisor-mode-${id}-limits`} className="mt-0.5 shrink-0" />
                      <div className="min-w-0">
                        <label htmlFor={`supervisor-mode-${id}`} className="cursor-pointer">{modeLabel(id)}</label>
                        <p id={`supervisor-mode-${id}-limits`} className="text-xs font-normal text-muted-foreground">{PERMISSION_MODES[id].limits[provider]}</p>
                      </div>
                    </div>
                  ))}
                </RadioGroup>
              ) : (
                <p role="status" className="mt-1 text-xs font-normal text-muted-foreground">
                  {presetId === null ? 'Choose a team first.' : !options && !launchOptions.error ? 'Reading the choices…' : 'The choices could not be read.'}
                  {` A launch uses ${mode ? `“${modeLabel(mode)}”` : "the factory's default"}.`}
                </p>
              )}
              {retiredMode && <p role="status" className="mt-1 text-xs font-normal text-muted-foreground">{`This factory no longer allows “${modeLabel(retiredMode)}”. Choose another mode to launch.`}</p>}
              <a className="mt-1 inline-block text-xs font-normal text-primary underline" href={docsUrl(DOC_PATHS.supervisorLimits)} target="_blank" rel="noreferrer">About these limits</a>
            </div>
          </div>
        )}
        {refusal && (
          <div role="alert" className="rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm">
            <p className="font-semibold text-destructive">{refusal.title}</p>
            {refusal.detail && <p>{refusal.detail}</p>}
          </div>
        )}
        {options?.host_warning && <p role="status" className="rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-sm text-amber-800 dark:text-amber-300">{options.host_warning}</p>}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
          <Button type="button" disabled={busy || !ready} onClick={() => void submit()}><Play className="mr-2 size-4" />Launch</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
