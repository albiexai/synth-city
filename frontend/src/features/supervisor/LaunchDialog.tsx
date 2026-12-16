import { useEffect, useState } from 'react'
import { Play } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { apiClient } from '@/lib/api'
import { MODAL_SIZES } from '@/lib/constants'
import { useObservation } from '@/features/factory/reads'
import type { TeamGithubScopeListResponse } from '@/types/agentTeams'
import type { ProviderLaunchOptionsResponse } from '@/types/providers'
import type { ErrorText } from './errors'
import { PROVIDER_LABELS, type SupervisorLaunchRequest, type SupervisorProvider } from './types'

const FIELD = 'mt-1 h-9 w-full rounded-md border bg-card px-2.5 text-sm'
const PROVIDERS = Object.keys(PROVIDER_LABELS) as SupervisorProvider[]

/** The model names a harness offers. A failed read leaves only the harness default. */
function useModels(provider: SupervisorProvider): { value: string; label: string }[] {
  const [loaded, setLoaded] = useState<{ provider: string; options: { value: string; label: string }[] } | null>(null)
  useEffect(() => {
    let live = true
    apiClient<ProviderLaunchOptionsResponse>(`providers/${provider}/launch-options`).then(
      (read) => { if (live) setLoaded({ provider, options: (read.model_options ?? []).map(({ value, label }) => ({ value, label })) }) },
      () => { if (live) setLoaded({ provider, options: [] }) },
    )
    return () => { live = false }
  }, [provider])
  return loaded?.provider === provider ? loaded.options : []
}

/**
 * Launch your Supervisor: one team, one of its repositories, a harness and a model. `onSubmit` answers null when the
 * launch went through, or the fixed text of the refusal, which shows here.
 */
export function LaunchDialog({ teams, loading, busy, onSubmit, onClose }: {
  teams: { id: number; name: string }[]
  /** The teams read has not answered yet. */
  loading: boolean
  busy: boolean
  onSubmit: (request: SupervisorLaunchRequest) => Promise<ErrorText | null>
  onClose: () => void
}) {
  const [chosenTeam, setChosenTeam] = useState<number | null>(null)
  // The teams can arrive after the dialog opens or change while it is open. The team in use is the chosen one while it
  // is still listed, and the first listed one otherwise.
  const presetId = teams.find((team) => team.id === chosenTeam)?.id ?? teams[0]?.id ?? null
  const [scopeId, setScopeId] = useState<number | null>(null)
  const [provider, setProvider] = useState<SupervisorProvider>('claude-code')
  const [model, setModel] = useState('')
  const [refusal, setRefusal] = useState<ErrorText | null>(null)
  const scopes = useObservation<TeamGithubScopeListResponse>(presetId === null ? null : `agent-teams/presets/${presetId}/github-scopes`, false)
  const repositories = scopes.data?.scopes.filter((scope) => scope.preset_id === presetId) ?? []
  const chosenScope = repositories.find((scope) => scope.id === scopeId) ?? repositories[0]
  const models = useModels(provider)
  const ready = presetId !== null && chosenScope !== undefined

  async function submit() {
    if (!ready) return
    setRefusal(null)
    const failure = await onSubmit({ preset_id: presetId, scope_id: chosenScope.id, provider, model: model || null })
    if (failure) setRefusal(failure)
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !busy) onClose() }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Launch your Supervisor</DialogTitle>
          <DialogDescription>It runs on this factory with the harness and model you choose.</DialogDescription>
        </DialogHeader>
        {teams.length === 0 ? <p role="status" className="text-sm text-muted-foreground">{loading ? 'Reading your teams…' : 'You are not a Director of any team yet, so there is nothing to launch for.'}</p> : (
          <div className="space-y-3 text-sm font-medium">
            <label className="block">Team
              <select className={FIELD} value={presetId ?? ''} onChange={(event) => { setChosenTeam(Number(event.target.value)); setScopeId(null) }}>
                {teams.map((team) => <option key={team.id} value={team.id}>{team.name}</option>)}
              </select>
            </label>
            <label className="block">Repository
              <select className={FIELD} value={chosenScope?.id ?? ''} disabled={repositories.length === 0} onChange={(event) => setScopeId(Number(event.target.value))}>
                {repositories.length === 0 && <option value="">{scopes.data ? 'This team has no repository' : 'Reading the repositories…'}</option>}
                {repositories.map((scope) => <option key={scope.id} value={scope.id}>{`${scope.repo_owner}/${scope.repo_name}`}</option>)}
              </select>
            </label>
            <label className="block">Harness
              <select className={FIELD} value={provider} onChange={(event) => { setProvider(event.target.value as SupervisorProvider); setModel('') }}>
                {PROVIDERS.map((id) => <option key={id} value={id}>{PROVIDER_LABELS[id]}</option>)}
              </select>
            </label>
            <label className="block">Model
              <select className={FIELD} value={model} onChange={(event) => setModel(event.target.value)}>
                <option value="">Harness default</option>
                {models.map((option) => <option key={option.value} value={option.value}>{option.label}</option>)}
              </select>
            </label>
          </div>
        )}
        {refusal && (
          <div role="alert" className="rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm">
            <p className="font-semibold text-destructive">{refusal.title}</p>
            {refusal.detail && <p>{refusal.detail}</p>}
          </div>
        )}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>Cancel</Button>
          <Button type="button" disabled={busy || !ready} onClick={() => void submit()}><Play className="mr-2 size-4" />Launch</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
