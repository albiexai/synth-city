import { ReadOnlyNotice } from './ReadOnlyNotice'
import { useTeamAction } from './teamActionPermissions'
import { useCallback, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { MODAL_SIZES } from '@/lib/constants'
import type { ScopeSettingDefinition, ScopeSettingsHistoryEntry, TeamGithubScope, TeamGithubScopeUpdate } from '@/types/agentTeams'
import { fetchScopeSettings, updateTeamGithubScope } from './api'
import { SettingsChangeHistoryList } from './SettingsHistoryList'
import { useDialogHistoryAndSave } from './useDialogHistoryAndSave'
import { useOperatorTokenFlow } from './useOperatorTokenFlow'

const NAMES: Record<string, string> = {
  review_hold_label: 'Review hold label',
  max_item_effort_minutes: 'Effort ceiling',
  initial_paths_required: 'First-plan paths required',
  max_scope_amendments: 'Approved amendments',
  max_scope_amendment_requests: 'Amendment requests',
  max_amendment_added_paths: 'Named paths added by amendments',
  max_companion_paths: 'Companion paths',
  continuation_allowed_reasons: 'Continuation reasons',
  verifier_roles: 'Verifier roles',
}
const SAFETY_EFFECTS = {
  max_scope_amendments: 'approved amendments per attempt',
  max_scope_amendment_requests: 'amendment requests per attempt',
  max_amendment_added_paths: 'distinct named paths added by amendments per attempt',
  max_companion_paths: 'companion paths per amendment',
}
const SAFETY_KEYS = Object.keys(SAFETY_EFFECTS) as Array<keyof typeof SAFETY_EFFECTS>
const SAFETY_CONFIRMATION = 'safety_bounds'
const eventId = (entry: ScopeSettingsHistoryEntry) => entry.event_id
const show = (name: string, value: unknown) => {
  if (Array.isArray(value)) return value.join(', ') || 'none allowed'
  if (value != null) return String(value)
  return name === 'verifier_roles' || name === 'continuation_allowed_reasons' ? 'scope defaults' : 'none'
}
const addsChoice = (before: string[], after: string[]) => after.some((choice) => !before.includes(choice))
const parseRoles = (input: string) => [...new Set(input.split(',').map((role) =>
  role.replace(/^[ \t\r\n]+|[ \t\r\n]+$/g, '').replace(/[A-Z]/g, (letter) => letter.toLowerCase()),
).filter(Boolean))].sort()

/**
 * Edit the review hold label and the effort ceiling of one repository (#1297 part A). The ranges and the history
 * come from the server. A label is cleared with an explicit null: an empty label is invalid.
 */
type ScopeLimitsDialogProps = {
  scope: TeamGithubScope
  open: boolean
  onOpenChange: (open: boolean) => void
  refresh: () => Promise<void>
  onReturnFocus: () => void
}

export function ScopeLimitsDialog(props: ScopeLimitsDialogProps) {
  return props.open ? <ScopeLimitsBody key={props.scope.id} {...props} /> : null
}

function ScopeLimitsBody({ scope, onOpenChange, refresh, onReturnFocus }: ScopeLimitsDialogProps) {
  const director = useTeamAction('team_director', scope.preset_id)
  const { directorCredential, withOperatorToken, tokenDialog } = useOperatorTokenFlow('to read or change repository limits')
  const readPage = useCallback(async (beforeId?: number) => {
    const page = await withOperatorToken((token) => fetchScopeSettings(scope.id, token, beforeId))
    return { entries: page.history, next: page.next_before_id, definitions: page.definitions }
  }, [scope.id, withOperatorToken])
  const { history, historyState, error, setError, saving, loadHistory, runSave } = useDialogHistoryAndSave({
    readPage, entryId: eventId, readErrorTitle: 'Could not read the settings and history', clearErrorOnRead: true,
  })
  const definitions: Record<string, ScopeSettingDefinition> = history?.page.definitions ?? {}
  const next = history?.page.next ?? null
  // A field the user has not touched is undefined and follows the server, so a background refresh never erases a draft.
  const [draft, setDraft] = useState<{
    label?: string; clear?: boolean; minutes?: string; requirePaths?: boolean; reason: string
    bounds?: Partial<Record<keyof typeof SAFETY_EFFECTS, string>>; confirm?: string
    continuationReasons?: string[]; roles?: string | null
  }>({ reason: '' })
  const label = draft.label ?? scope.review_hold_label ?? ''
  const clear = draft.clear ?? scope.review_hold_label == null
  const minutes = draft.minutes ?? String(scope.max_item_effort_minutes ?? '')
  const pathsRequired = scope.initial_paths_required ?? false
  const requirePaths = draft.requirePaths ?? pathsRequired
  const reason = draft.reason
  const bounds = SAFETY_KEYS.filter((key) => definitions[key]?.type === 'integer').map((key) => {
    const definition = definitions[key]
    const previous = scope[key] ?? Number(definition.default)
    return { key, definition, previous, value: draft.bounds?.[key] ?? String(previous) }
  })
  const increases = bounds.filter(({ definition, previous, value }) => {
    const number = Number(value)
    return Number.isInteger(number) && number > previous && number <= (definition.maximum ?? -1)
  })

  const reasonChoices = definitions.continuation_allowed_reasons?.choices
  const previousReasons = scope.continuation_allowed_reasons ?? reasonChoices ?? []
  const selectedReasons = draft.continuationReasons ?? previousReasons
  const reasonsWiden = addsChoice(previousReasons, selectedReasons)
  const defaultHeadRoles = definitions.verifier_roles?.default_head_roles
  const previousRoles = scope.verifier_roles ?? null
  const roleText = draft.roles === undefined ? previousRoles?.join(', ') ?? null : draft.roles
  const roles = roleText === null ? null : parseRoles(roleText)
  const rolesWiden = roles === null ? previousRoles !== null : addsChoice(previousRoles ?? defaultHeadRoles ?? [], roles)
  const widens = increases.length > 0 || reasonsWiden || rolesWiden

  const range = definitions.max_item_effort_minutes
  const min = range?.minimum, max = range?.maximum
  const submit = async () => {
    if (!director.isAllowed()) return
    const update: TeamGithubScopeUpdate = {}
    const value = Number(minutes)
    setError(null)
    if (minutes.trim() === '' || !Number.isInteger(value) || min === undefined || max === undefined || value < min || value > max) {
      setError(`Enter a whole number of minutes from ${min} to ${max}.`)
      return
    }
    if (!clear && !label.trim()) {
      setError('Enter a label, or choose to clear it.')
      return
    }
    if (value !== scope.max_item_effort_minutes) update.max_item_effort_minutes = value
    if (requirePaths !== pathsRequired) update.initial_paths_required = requirePaths
    if (clear ? scope.review_hold_label != null : label.trim() !== scope.review_hold_label) update.review_hold_label = clear ? null : label.trim()
    for (const { key, definition, previous, value } of bounds) {
      const number = Number(value)
      const { minimum, maximum } = definition
      if (!value.trim() || !Number.isInteger(number) || minimum === undefined || maximum === undefined
        || number < minimum || number > maximum) {
        setError(`${NAMES[key]} must be a whole number from ${minimum} to ${maximum}.`)
        return
      }
      if (number !== previous) update[key] = number
    }
    if (reasonChoices && (reasonsWiden || addsChoice(selectedReasons, previousReasons))) {
      update.continuation_allowed_reasons = selectedReasons.length === reasonChoices.length ? null : selectedReasons
    }
    if (defaultHeadRoles && draft.roles !== undefined && JSON.stringify(roles) !== JSON.stringify(previousRoles)) {
      if (roles && (roles.length > 32 || roles.some((role) => [...role].length > 64))) {
        setError('Enter up to 32 verifier roles with at most 64 characters each.')
        return
      }
      update.verifier_roles = roles
    }
    if (widens) {
      if (draft.confirm !== SAFETY_CONFIRMATION) {
        setError(`Type ${SAFETY_CONFIRMATION} to confirm the increases.`)
        return
      }
      update.confirm = draft.confirm
    }
    if (Object.keys(update).length === 0) {
      setError('No value changed.')
      return
    }
    if (reason.trim()) update.reason = reason.trim()
    await runSave(async (isCurrent) => {
      try {
        await withOperatorToken((token) => {
          director.assertAllowed()
          return updateTeamGithubScope(scope.id, update, token)
        })
        await refresh()
        if (!isCurrent()) return
        setDraft({ reason: '' })
        await loadHistory()
        if (isCurrent()) toast.success('Repository limits saved')
      } catch (failure) {
        if (isCurrent()) setError(failure instanceof Error ? failure.message : 'Failed to save the limits')
      }
    })
  }

  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent className={MODAL_SIZES.SM} onCloseAutoFocus={(event) => { event.preventDefault(); onReturnFocus() }}>
        <DialogHeader>
          <DialogTitle>Review hold and effort limit</DialogTitle>
          <DialogDescription>
            {scope.repo_owner}/{scope.repo_name}.
            {directorCredential?.kind !== 'session' && ' The Director key is needed to read the history and to save.'}
          </DialogDescription>
        </DialogHeader>
        {error && <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive">{error}</div>}
        <div className="grid gap-4">
          <div className="grid gap-2">
            <Label htmlFor="limits-label">Review hold label</Label>
            <Input id="limits-label" value={label} disabled={clear || saving} onChange={(event) => setDraft((current) => ({ ...current, label: event.target.value, clear: false }))} />
            <div className="flex items-center gap-2 text-sm">
              <Checkbox id="limits-clear" checked={clear} disabled={saving || !director.allowed} onCheckedChange={(checked) => setDraft((current) => ({ ...current, clear: checked === true }))} />
              <Label htmlFor="limits-clear" className="font-normal">No hold label (clear it)</Label>
            </div>
          </div>
          <div className="grid gap-2">
            <Label htmlFor="limits-minutes">Effort ceiling (minutes)</Label>
            <Input id="limits-minutes" inputMode="numeric" value={minutes} disabled={saving || !director.allowed} onChange={(event) => setDraft((current) => ({ ...current, minutes: event.target.value }))} />
            {range && <p className="text-xs text-muted-foreground">Whole minutes, {min} to {max} minutes{range.default !== undefined && `, default ${String(range.default)}`}.</p>}
          </div>
          {definitions.initial_paths_required?.type === 'boolean' && (
            <div className="flex items-center gap-2 text-sm">
              <Checkbox id="limits-require-paths" checked={requirePaths} disabled={saving || !director.allowed}
                onCheckedChange={(checked) => setDraft((current) => ({ ...current, requirePaths: checked === true }))} />
              <Label htmlFor="limits-require-paths">Require paths in the first plan</Label>
            </div>
          )}
          {bounds.map(({ key, value, definition }) => (
            <div key={key} className="grid gap-2">
              <Label htmlFor={`limits-${key}`}>{NAMES[key]}</Label>
              <Input id={`limits-${key}`} inputMode="numeric" value={value} disabled={saving || !director.allowed}
                onChange={(event) => setDraft((current) => ({
                  ...current, bounds: { ...current.bounds, [key]: event.target.value }, confirm: '',
                }))} />
              <p className="text-xs text-muted-foreground">{definition.minimum} to {definition.maximum}, default {String(definition.default)}.</p>
            </div>
          ))}
          {reasonChoices && (
            <fieldset className="grid gap-2">
              <legend className="mb-2 text-sm font-medium">Continuation reasons</legend>
              {reasonChoices.map((choice) => (
                <div className="flex items-center gap-2" key={choice}>
                  <Checkbox id={`limits-reason-${choice}`} checked={selectedReasons.includes(choice)} disabled={saving || !director.allowed}
                    onCheckedChange={(checked) => setDraft((current) => ({
                      ...current, confirm: '', continuationReasons: checked === true
                        ? [...selectedReasons, choice] : selectedReasons.filter((reason) => reason !== choice),
                    }))} />
                  <Label htmlFor={`limits-reason-${choice}`} className="font-normal">{choice.replaceAll('_', ' ')}</Label>
                </div>
              ))}
            </fieldset>
          )}
          {defaultHeadRoles && (
            <fieldset className="grid gap-2">
              <legend className="mb-2 text-sm font-medium">Verifier eligibility</legend>
              <div className="flex items-center gap-2">
                <Checkbox id="limits-default-roles" checked={roleText === null} disabled={saving || !director.allowed}
                  onCheckedChange={(checked) => setDraft((current) => ({
                    ...current, confirm: '', roles: checked === true ? null : defaultHeadRoles.join(', '),
                  }))} />
                <Label htmlFor="limits-default-roles">Use default verifier rules</Label>
              </div>
              {roleText === null ? (
                <p className="text-xs text-muted-foreground">Head verdicts require the {defaultHeadRoles.join(', ')} role. Named revision verdicts allow any role on an eligible independent reviewer.</p>
              ) : (
                <div className="grid gap-2">
                  <Label htmlFor="limits-verifier-roles">Verifier roles</Label>
                  <Input id="limits-verifier-roles" value={roleText} disabled={saving || !director.allowed} aria-describedby="limits-role-description"
                    onChange={(event) => setDraft((current) => ({ ...current, roles: event.target.value, confirm: '' }))} />
                  <p id="limits-role-description" className="text-xs text-muted-foreground">Separate roles with commas. Leave blank to disable both verdict paths.</p>
                </div>
              )}
            </fieldset>
          )}
          {widens && (
            <div className="grid gap-2 rounded-md border border-destructive/40 p-3">
              <ul className="list-disc pl-4 text-sm">
                {increases.map(({ key, previous, value }) => (
                  <li key={key}>Allows up to {Number(value)} {SAFETY_EFFECTS[key]}. The current limit is {previous}.</li>
                ))}
                {reasonsWiden && <li>Allows additional escalation reasons for continuations.</li>}
                {rolesWiden && <li>Allows more roles to record verdicts on at least one review path.</li>}
              </ul>
              <Label htmlFor="limits-confirm">Type {SAFETY_CONFIRMATION} to confirm</Label>
              <Input id="limits-confirm" value={draft.confirm ?? ''} disabled={saving || !director.allowed}
                onChange={(event) => setDraft((current) => ({ ...current, confirm: event.target.value }))} />
            </div>
          )}
          <div className="grid gap-2">
            <Label htmlFor="limits-reason">Reason (optional)</Label>
            <Input id="limits-reason" maxLength={1000} value={reason} disabled={saving || !director.allowed} onChange={(event) => setDraft((current) => ({ ...current, reason: event.target.value }))} />
          </div>
          <ReadOnlyNotice {...director} />
          <Button {...director.aria} onClick={() => director.run(() => void submit())} disabled={director.allowed && (saving || !range)}>Save</Button>
        </div>
        <SettingsChangeHistoryList entries={history?.entries ?? []} state={historyState} labels={NAMES} formatValue={show}>
          {historyState === 'ready' && next !== null && <Button variant="outline" size="sm" onClick={() => void loadHistory(next)}>Load more history</Button>}
        </SettingsChangeHistoryList>
        {tokenDialog}
      </DialogContent>
    </Dialog>
  )
}
