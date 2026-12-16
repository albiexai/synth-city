import type { ReactNode } from 'react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import type { TeamGithubScope } from '@/types/agentTeams'
import { MAX_REASON } from './deliveryPolicyFields'
import { DeliveryPolicyHistory } from './DeliveryPolicyHistory'
import { ReadOnlyNotice } from './ReadOnlyNotice'
import type { DeliveryRevisions, useDeliveryPolicy } from './useDeliveryPolicy'

export type DeliveryPolicyDialogProps = {
  scope: TeamGithubScope
  revisions: DeliveryRevisions
  open: boolean
  onOpenChange: (open: boolean) => void
  refresh: () => Promise<void>
  onReturnFocus: () => void
}

export function DeliveryPolicyEditorDialog({
  dialog, editor, title, description, className, subject, draftBase, onDiscard, onSave, children,
}: {
  dialog: Pick<DeliveryPolicyDialogProps, 'scope' | 'onOpenChange' | 'onReturnFocus'>
  editor: ReturnType<typeof useDeliveryPolicy>
  title: string
  description: string
  className: string
  subject: 'form' | 'list'
  draftBase?: number
  onDiscard: () => void
  onSave: () => void
  children: ReactNode
}) {
  const { scope, onOpenChange, onReturnFocus } = dialog
  const {
    director, admin, directorCredential, policy, revision, locked, obsolete, isStale, reason, setReason,
    reasonTooLong, events, historyState, error, saving, readAgain, tokenDialog,
  } = editor
  const stale = isStale(draftBase)
  const disabled = saving || locked || !policy
  const reasonId = subject === 'list' ? 'checks-reason' : 'policy-reason'
  return (
    <Dialog open onOpenChange={onOpenChange}>
      <DialogContent className={className} onCloseAutoFocus={(event) => { event.preventDefault(); onReturnFocus() }}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {scope.repo_owner}/{scope.repo_name}. {description}
            {directorCredential?.kind !== 'session' && ' The Director key is needed to read the history and to save.'}
          </DialogDescription>
        </DialogHeader>
        {error && <div role="alert" className="rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive">{error}</div>}
        {!policy && <p role="alert" className="text-sm text-destructive">This server did not send the delivery policy, so {subject === 'list' ? 'the checks' : 'it'} cannot be edited.</p>}
        {stale && (
          <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm">
            <span>{draftBase !== revision ? `The policy changed on the server (revision ${draftBase} to ${revision}). ` : 'The server refused the save because the policy changed. '}Your changes are not saved.</span>
            <Button variant="outline" size="sm" onClick={onDiscard}>Discard my changes</Button>
          </div>
        )}
        {locked && (
          <div role="alert" className="flex flex-wrap items-center gap-2 rounded-lg border border-destructive/40 bg-destructive/10 p-3 text-sm">
            <span>The policy changed on the server (revision {obsolete} is out of date). The current policy is not available yet, so the {subject} is read-only.</span>
            <Button variant="outline" size="sm" onClick={readAgain}>Read again</Button>
          </div>
        )}
        {children && (
          <div className="grid gap-4">
            {children}
            <div className="grid gap-2">
              <Label htmlFor={reasonId}>Reason</Label>
              <Input id={reasonId} aria-invalid={reasonTooLong} value={reason} disabled={disabled} onChange={(event) => setReason(event.target.value)} />
              <p className={reasonTooLong ? 'text-xs text-destructive' : 'text-xs text-muted-foreground'}>
                {reasonTooLong ? `The reason has at most ${MAX_REASON} characters.` : `The reason is required. It is kept in the history with the new ${subject === 'list' ? 'list' : 'values'}.`}
              </p>
            </div>
            <ReadOnlyNotice {...director} />
            <Button {...director.aria} onClick={() => director.run(onSave)} disabled={director.allowed && (saving || !policy || draftBase === undefined || stale)}>Save</Button>
          </div>
        )}
        {admin.allowed ? <DeliveryPolicyHistory events={events} state={historyState} /> : <ReadOnlyNotice {...admin} />}
        {tokenDialog}
      </DialogContent>
    </Dialog>
  )
}
