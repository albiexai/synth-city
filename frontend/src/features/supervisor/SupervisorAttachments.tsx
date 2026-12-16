import { useEffect, useId, useRef, useState } from 'react'
import { Image, ImagePlus } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import {
  deleteSupervisorAttachment, listSupervisorAttachments, pasteSupervisorAttachment, uploadSupervisorAttachment, type SupervisorAttachment,
} from './api'
import { supervisorErrorText } from './errors'

function filename(item: SupervisorAttachment) {
  return item.original_filename?.split(/[\\/]/).at(-1)?.trim() || 'Screenshot'
}

export function SupervisorAttachments({ sessionId, writerId, pasteOpen, onPasteOpenChange }: {
  sessionId: number
  writerId: string | null
  pasteOpen: boolean
  onPasteOpenChange: (open: boolean) => void
}) {
  const [items, setItems] = useState<SupervisorAttachment[] | null>(null)
  const [selectedId, setSelectedId] = useState<number | null>(null)
  const [error, setError] = useState<ReturnType<typeof supervisorErrorText> | null>(null)
  const [busy, setBusy] = useState(false)
  const running = useRef(false)
  const uploadId = useId()
  const selected = items?.find((item) => item.id === selectedId) ?? items?.[0]

  useEffect(() => {
    const request = new AbortController()
    void listSupervisorAttachments(sessionId, request.signal).then((attachments) => {
      if (!request.signal.aborted) setItems(attachments)
    }).catch((failure) => {
      if (!request.signal.aborted) setError(supervisorErrorText(failure))
    })
    return () => request.abort()
  }, [sessionId])

  async function act(work: () => Promise<void>) {
    if (running.current) return
    running.current = true
    setBusy(true)
    setError(null)
    try { await work() } catch (failure) {
      setError(supervisorErrorText(failure))
    } finally {
      running.current = false
      setBusy(false)
    }
  }

  function paste(submit: boolean) {
    if (writerId === null || !selected) return
    void act(async () => {
      await pasteSupervisorAttachment(sessionId, selected.id, writerId, submit)
      onPasteOpenChange(false)
    })
  }

  const refusal = error && (
    <div role="alert" className="space-y-1 rounded-md border border-destructive/50 bg-destructive/10 p-3 text-sm">
      <p className="font-semibold text-destructive">{error.title}</p>
      {error.detail && <p>{error.detail}</p>}
    </div>
  )

  return (
    <section aria-label="Screenshots" className="min-w-0 space-y-3 rounded-lg border bg-card p-4">
      <h2 className="text-base font-semibold">Screenshots</h2>
      {!pasteOpen && refusal}
      {items?.length === 0 && <p className="text-sm text-muted-foreground">No screenshots attached.</p>}
      {items === null && !error && <p className="text-sm text-muted-foreground">Reading screenshots…</p>}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-[repeat(auto-fill,minmax(9rem,10rem))]">
        {items?.map((item) => (
          <div className="min-w-0 overflow-hidden rounded-md border bg-background" key={item.id}>
            <div className="grid h-16 place-items-center border-b bg-muted/60">
              <Image aria-hidden="true" className="size-5 text-muted-foreground" />
            </div>
            <div className="flex min-w-0 items-center gap-1 px-2 py-1">
              <span className="min-w-0 flex-1 truncate font-mono text-xs" title={filename(item)}>{filename(item)}</span>
              <Button type="button" size="sm" variant="ghost" aria-label={`Delete ${filename(item)}`}
                disabled={busy} onClick={() => void act(async () => {
                  await deleteSupervisorAttachment(sessionId, item.id)
                  setItems((previous) => previous?.filter((row) => row.id !== item.id) ?? [])
                })}>Delete</Button>
            </div>
          </div>
        ))}
        <div className="relative min-w-0">
          <input id={uploadId} type="file" accept="image/png,image/jpeg,image/gif,image/webp" disabled={busy || (items === null && !error)}
            className="peer sr-only" onChange={(event) => {
              const file = event.currentTarget.files?.[0]
              event.currentTarget.value = ''
              if (!file) return
              void act(async () => {
                const added = await uploadSupervisorAttachment(sessionId, file)
                setItems((previous) => [added, ...(previous ?? []).filter((row) => row.id !== added.id)])
              })
            }} />
          <label htmlFor={uploadId} className="flex min-h-26 h-full cursor-pointer flex-col items-center justify-center gap-2 rounded-md border border-dashed p-3 text-center text-sm text-muted-foreground hover:bg-muted peer-disabled:pointer-events-none peer-disabled:opacity-50 peer-focus-visible:ring-2 peer-focus-visible:ring-ring">
            <ImagePlus aria-hidden="true" className="size-4" />Add an image
          </label>
        </div>
      </div>
      <Dialog open={pasteOpen} onOpenChange={onPasteOpenChange}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Paste screenshot</DialogTitle>
            <DialogDescription>Choose an attached screenshot to send to your Supervisor.</DialogDescription>
          </DialogHeader>
          {refusal}
          <label className="grid gap-2 text-sm font-medium">
            Screenshot
            <select className="min-w-0 rounded-md border bg-background p-2" disabled={!selected || busy}
              value={selected?.id ?? ''} onChange={(event) => setSelectedId(Number(event.target.value))}>
              {!selected && <option value="">No screenshots attached</option>}
              {items?.map((item) => <option value={item.id} key={item.id}>{filename(item)}</option>)}
            </select>
          </label>
          {writerId === null && <p className="text-sm text-muted-foreground">Switch to Type in this tab to paste.</p>}
          <DialogFooter>
            <Button type="button" variant="outline" disabled={!writerId || !selected || busy} onClick={() => paste(false)}>Paste</Button>
            <Button type="button" disabled={!writerId || !selected || busy} onClick={() => paste(true)}>Paste and submit</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </section>
  )
}
