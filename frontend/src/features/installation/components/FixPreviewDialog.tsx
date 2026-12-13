import { useEffect, useState } from 'react'
import { toast } from 'sonner'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { MODAL_SIZES } from '@/lib/constants'
import { applyFix, previewFix } from '../api'
import type { FixPreview } from '../types'

const message = (error: unknown, fallback: string) => error instanceof Error && error.message ? error.message : fallback

type Props = {
  actionId: string
  /** The fix's own text, as the check printed it. */
  label: string
  onClose: () => void
  /** Called after the fix ran, to read the checks again. */
  onDone: () => Promise<unknown> | void
}

/** #2229 (IH-4b-4): a one-click fix shows what it will do first, and runs only after that preview was read. */
export function FixPreviewDialog({ actionId, label, onClose, onDone }: Props) {
  const [preview, setPreview] = useState<FixPreview | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [running, setRunning] = useState(false)

  useEffect(() => {
    let live = true
    previewFix(actionId).then(
      (read) => { if (live) setPreview(read) },
      (failure) => { if (live) setError(message(failure, 'The fix could not be previewed.')) },
    )
    return () => { live = false }
  }, [actionId])

  async function run() {
    if (!preview) return
    setRunning(true)
    setError(null)
    try {
      await applyFix(actionId)
      toast.success('The fix ran.')
      onClose()
      await onDone()
    } catch (failure) {
      setError(message(failure, 'The fix could not run.'))
    } finally {
      setRunning(false)
    }
  }

  return (
    <Dialog open onOpenChange={(open) => { if (!open && !running) onClose() }}>
      <DialogContent className={MODAL_SIZES.SM}>
        <DialogHeader>
          <DialogTitle>Preview fix</DialogTitle>
          <DialogDescription className="break-words">{label}</DialogDescription>
        </DialogHeader>
        {!preview && !error && <p className="text-sm text-muted-foreground">Reading what this fix will do…</p>}
        {preview && (
          <div className="space-y-1">
            <p className="text-sm font-medium">What will happen</p>
            <p className="break-words text-sm">{preview.description}</p>
          </div>
        )}
        {error && <p role="alert" className="break-words rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm">{error}</p>}
        <DialogFooter>
          <Button variant="outline" onClick={onClose} disabled={running}>Cancel</Button>
          <Button onClick={run} disabled={!preview || running}>{running ? 'Running…' : 'Run fix'}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
