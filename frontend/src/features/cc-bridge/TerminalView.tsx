import { useCallback, useEffect, useMemo, useRef, useState, type MouseEvent } from 'react'
import { Keyboard, Monitor, Maximize2, Minimize2, X } from 'lucide-react'
import { toast } from 'sonner'
import { useTerminal } from './useTerminal'
import { ImageAttachmentDialog } from './ImageAttachmentDialog'
import { pasteBridgeAttachment, uploadBridgeAttachment } from './api'
import { ApiHttpError, keyWasRefused } from '@/lib/api'
import { credentialFor, storedCredential } from '@/lib/authHeaders'
import { clearOperatorToken, setOperatorToken } from '@/features/agent-teams/operatorAuth'
import { ReadOnlyNotice } from '@/features/agent-teams/ReadOnlyNotice'
import { useTeamAction } from '@/features/agent-teams/teamActionPermissions'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { getTeamSlotColorClasses, getTeamSlotTerminalTheme } from '@/lib/agentTeamColors'
import { getInstanceAccentClasses } from '@/lib/instanceAccent'
import { cn } from '@/lib/utils'
import { LEADER_PREFIX_LABEL, LEADER_SHORTCUTS } from './leaderShortcuts'
import type { BridgeAttachment, CCSession, LeaderNavigationDirection } from './types'
import type { InstanceIdentity } from '@/types/status'

interface TerminalViewProps {
  forceReadOnly?: boolean
  target: string | null
  fullscreen?: boolean
  focused?: boolean
  onToggleFullscreen?: () => void
  onClose?: () => void
  onDetach?: () => void
  onLeaderNavigate?: (sourceTarget: string, direction: LeaderNavigationDirection) => void
  onLeaderStateChange?: (sourceTarget: string, active: boolean) => void
  instance?: InstanceIdentity | null
  session?: CCSession | null
}

interface ImageAttachmentState {
  fileName: string
  fileSize: number
  previewUrl: string
  attachment: BridgeAttachment | null
  uploading: boolean
  pasting: boolean
  error: string | null
}

function firstImageFile(files: FileList | File[] | null | undefined): File | null {
  if (!files) return null
  return Array.from(files).find((file) => file.type.startsWith('image/')) ?? null
}

function hasDraggedImage(dataTransfer: DataTransfer): boolean {
  const items = Array.from(dataTransfer.items)
  if (items.length > 0) {
    return items.some((item) => item.kind === 'file' && item.type.startsWith('image/'))
  }
  return Boolean(firstImageFile(dataTransfer.files))
}

function imageFromClipboard(event: React.ClipboardEvent<HTMLDivElement>): File | null {
  const items = Array.from(event.clipboardData.items)
  for (const item of items) {
    if (item.kind === 'file' && item.type.startsWith('image/')) {
      return item.getAsFile()
    }
  }
  return null
}

export function TerminalView({
  forceReadOnly = false,
  target,
  fullscreen,
  focused,
  onToggleFullscreen,
  onClose,
  onDetach,
  onLeaderNavigate,
  onLeaderStateChange,
  instance,
  session,
}: TerminalViewProps) {
  const interact = useTeamAction('admin')
  const upload = useTeamAction('any_user')
  const { isAllowed: mayInteract } = interact
  const { isAllowed: mayUpload } = upload
  const canInteract = useCallback(() => !forceReadOnly && mayInteract(), [forceReadOnly, mayInteract])
  const wrapperRef = useRef<HTMLDivElement>(null)
  const containerRef = useRef<HTMLDivElement>(null)
  const [draggingImage, setDraggingImage] = useState(false)
  const [shortcutsOpen, setShortcutsOpen] = useState(false)
  const [imageAttachment, setImageAttachment] = useState<ImageAttachmentState | null>(null)
  const [interactiveTokenOpen, setInteractiveTokenOpen] = useState(false)
  const [interactiveTokenInput, setInteractiveTokenInput] = useState('')
  const [interactiveTokenError, setInteractiveTokenError] = useState<string | null>(null)
  const slotColor = session?.team_slot_color
  const terminalTheme = useMemo(() => getTeamSlotTerminalTheme(slotColor), [slotColor])
  const { connected, readOnly, setReadOnly, attach, detach, focusTerminal } = useTerminal(
    containerRef,
    wrapperRef,
    terminalTheme,
    {
      target,
      canInteract,
      onLeaderNavigate,
      onLeaderStateChange,
      onRequestModeChange: () => {
        if (forceReadOnly) return
        if (readOnly) void enableInteractive()
        else handleReadOnly()
      },
    }
  )
  const accentClasses = getInstanceAccentClasses(instance?.accent)
  const colorClasses = getTeamSlotColorClasses(slotColor)
  const modeLabel = readOnly ? 'Read-only' : 'Interactive'
  const sessionLabel = session?.team_slot_name || session?.session_name || target

  useEffect(() => {
    if (target) {
      void attach(target).catch((error) => {
        toast.error(error instanceof Error ? error.message : 'Failed to attach terminal')
      })
    } else {
      detach()
    }
  }, [target, attach, detach])

  useEffect(() => {
    if (!focused || !target) return
    focusTerminal()
  }, [focused, focusTerminal, target])

  useEffect(() => {
    if (readOnly || (!forceReadOnly && interact.allowed)) return
    void setReadOnly(true).catch(detach)
  }, [detach, forceReadOnly, interact.allowed, readOnly, setReadOnly])

  useEffect(() => {
    const previewUrl = imageAttachment?.previewUrl
    return () => {
      if (previewUrl) URL.revokeObjectURL(previewUrl)
    }
  }, [imageAttachment?.previewUrl])

  const closeImageAttachment = useCallback(() => {
    setImageAttachment(null)
  }, [])

  const stopShortcutButtonPropagation = useCallback((event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation()
  }, [])

  async function enableInteractive(candidate?: string) {
    if (!canInteract()) return
    if (candidate !== undefined && !candidate.trim()) {
      setInteractiveTokenError('Enter the Director key to continue.')
      return
    }
    const credential = candidate === undefined ? storedCredential() : credentialFor(candidate.trim())
    if (!credential) {
      setInteractiveTokenOpen(true)
      return
    }
    // The ticket API reads the held session when no key is passed.
    try {
      await setReadOnly(false, credential.kind === 'key' ? credential.token : undefined)
      if (!canInteract()) return
      if (candidate && credential.kind === 'key') setOperatorToken(credential.token)
      setInteractiveTokenInput('')
      setInteractiveTokenError(null)
      setInteractiveTokenOpen(false)
    } catch (error) {
      if (keyWasRefused(error, credential)) {
        clearOperatorToken()
        setInteractiveTokenInput('')
        setInteractiveTokenError('The Director key was rejected. Enter a valid key.')
        setInteractiveTokenOpen(true)
      } else if (credential.kind === 'session') {
        toast.error(error instanceof ApiHttpError && error.status === 401
          ? 'Your sign-in session was refused. Sign in again.'
          : error instanceof Error ? error.message : 'Failed to enable interactive mode')
        setInteractiveTokenOpen(false)
      } else {
        setInteractiveTokenError(error instanceof Error ? error.message : 'Failed to enable interactive mode')
        setInteractiveTokenOpen(true)
      }
    }
  }

  function handleReadOnly() {
    void setReadOnly(true).catch((error) => {
      detach()
      toast.error(error instanceof Error ? error.message : 'Failed to switch to read-only mode')
    })
  }

  const openShortcuts = useCallback((event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation()
    setShortcutsOpen(true)
  }, [])

  const attachImageFile = useCallback(async (file: File) => {
    if (!target || !mayUpload()) return
    const previewUrl = URL.createObjectURL(file)
    setImageAttachment({
      fileName: file.name || 'clipboard-image.png',
      fileSize: file.size,
      previewUrl,
      attachment: null,
      uploading: true,
      pasting: false,
      error: null,
    })

    try {
      const attachment = await uploadBridgeAttachment(target, file)
      setImageAttachment((current) => current?.previewUrl === previewUrl
        ? { ...current, attachment, uploading: false }
        : current)
    } catch (error) {
      setImageAttachment((current) => current?.previewUrl === previewUrl
        ? {
          ...current,
          uploading: false,
          error: error instanceof Error ? error.message : 'Failed to upload image',
        }
        : current)
    }
  }, [target, mayUpload])

  const handlePaste = useCallback((event: React.ClipboardEvent<HTMLDivElement>) => {
    if (!target || !mayUpload()) return
    const file = imageFromClipboard(event)
    if (!file) return
    event.preventDefault()
    void attachImageFile(file)
  }, [attachImageFile, target, mayUpload])

  const handleDragOver = useCallback((event: React.DragEvent<HTMLDivElement>) => {
    if (!target || !mayUpload() || !hasDraggedImage(event.dataTransfer)) return
    event.preventDefault()
    setDraggingImage(true)
  }, [target, mayUpload])

  const handleDragLeave = useCallback((event: React.DragEvent<HTMLDivElement>) => {
    const related = event.relatedTarget
    if (related instanceof Node && event.currentTarget.contains(related)) return
    setDraggingImage(false)
  }, [])

  const handleDrop = useCallback((event: React.DragEvent<HTMLDivElement>) => {
    if (!target || !mayUpload()) return
    const file = firstImageFile(event.dataTransfer.files)
    if (!file) return
    event.preventDefault()
    setDraggingImage(false)
    void attachImageFile(file)
  }, [attachImageFile, target, mayUpload])

  const handleAttachmentPaste = useCallback(async (submit: boolean) => {
    if (!target || !imageAttachment?.attachment || readOnly || !canInteract()) return
    const attachment = imageAttachment.attachment
    setImageAttachment((current) => current ? { ...current, pasting: true, error: null } : current)
    // #2089 (R1): the paste carries its terminal ticket and the Director credential this tab holds (the session first).
    // The stored key is cleared only when that key itself was refused, not on a refused ticket or session.
    const sent = storedCredential()
    try {
      await pasteBridgeAttachment(target, attachment.id, { submit, require_interactive_relay: true })
      toast.success(submit ? 'Image prompt pasted and submitted' : 'Image prompt pasted')
      closeImageAttachment()
    } catch (error) {
      if (keyWasRefused(error, sent)) {
        clearOperatorToken()
        setInteractiveTokenError('The Director key was rejected. Enter a valid key.')
        setInteractiveTokenOpen(true)
      } else if (!sent) {
        setInteractiveTokenError('Enter the Director key to paste into this session.')
        setInteractiveTokenOpen(true)
      }
      setImageAttachment((current) => current
        ? {
          ...current,
          pasting: false,
          error: error instanceof Error ? error.message : 'Failed to paste image prompt',
        }
        : current)
    }
  }, [canInteract, closeImageAttachment, imageAttachment?.attachment, readOnly, target])

  return (
    <div className="flex flex-col h-full">
      <div
        ref={wrapperRef}
        className={cn('relative flex-1 overflow-hidden', colorClasses.terminalWrapper)}
        onPaste={handlePaste}
        onDragOver={handleDragOver}
        onDragLeave={handleDragLeave}
        onDrop={handleDrop}
      >
        {!target && (
          <div className="absolute inset-0 flex flex-col items-center justify-center text-muted-foreground bg-background">
            <Monitor className="h-12 w-12 mb-3" />
            <p className="text-sm">Select a session to attach</p>
          </div>
        )}
        <div
          ref={containerRef}
          className={cn(
            'absolute inset-0',
            !target && 'invisible'
          )}
        />
        {draggingImage && (
          <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center border-2 border-dashed border-primary bg-background/80 text-sm font-medium text-foreground">
            Drop image to attach to this session
          </div>
        )}
      </div>

      {target && (
        <div className={cn("flex items-center justify-between gap-3 px-3 py-2 border-t bg-background", accentClasses.terminal, colorClasses.terminalBar)}>
          <div className="flex items-center gap-3 min-w-0">
            <div className="flex items-center gap-2 text-sm">
              <button
                className={cn(
                  'px-2 py-0.5 rounded text-xs font-medium transition-colors',
                  readOnly
                    ? 'bg-success text-success-foreground'
                    : 'text-foreground/80 hover:bg-muted hover:text-foreground'
                )}
                onClick={handleReadOnly}
              >
                Read-only
              </button>
              <button
                className={cn(
                  'px-2 py-0.5 rounded text-xs font-medium transition-colors',
                  !readOnly
                    ? 'bg-primary text-primary-foreground'
                    : 'text-foreground/80 hover:bg-muted hover:text-foreground'
                )}
                disabled={forceReadOnly}
                {...interact.aria}
                onClick={() => { void enableInteractive() }}
              >
                Interactive
              </button>
            </div>
            <span className={cn(
              'text-xs shrink-0',
              connected ? 'text-success' : 'text-muted-foreground'
            )}>
              {connected ? 'Connected' : 'Disconnected'}
            </span>
            <button
              type="button"
              className="inline-flex h-6 shrink-0 items-center gap-1 rounded border bg-background px-1.5 text-[11px] text-foreground/80 transition-colors hover:bg-muted hover:text-foreground focus:outline-hidden focus:ring-2 focus:ring-ring focus:ring-offset-1"
              aria-label="Keyboard shortcuts"
              title={`Keyboard shortcuts (${LEADER_PREFIX_LABEL})`}
              onMouseDown={stopShortcutButtonPropagation}
              onClick={openShortcuts}
            >
              <Keyboard className="h-3.5 w-3.5" />
              <span className="hidden lg:inline">{LEADER_PREFIX_LABEL}</span>
            </button>
            <span
              className="text-xs text-foreground truncate"
              title={instance ? `${modeLabel} on ${instance.name} (${instance.hostname}) · ${target}` : target}
            >
              {instance ? `${modeLabel} on ${instance.name}` : sessionLabel}
            </span>
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {onToggleFullscreen && (
              <Button variant="ghost" size="icon" className="h-7 w-7" onClick={onToggleFullscreen} title={fullscreen ? 'Exit fullscreen' : 'Fullscreen'}>
                {fullscreen ? <Minimize2 className="h-3.5 w-3.5" /> : <Maximize2 className="h-3.5 w-3.5" />}
              </Button>
            )}
            {onClose && (
              <Button variant="ghost" size="icon" className="h-7 w-7" onClick={onClose} title="Close pane">
                <X className="h-3.5 w-3.5" />
              </Button>
            )}
            {connected ? (
              <Button variant="outline" size="sm" onClick={() => {
                detach()
                onDetach?.()
              }}>
                Detach
              </Button>
            ) : (
              <Button variant="outline" size="sm" onClick={() => {
                void attach(target).catch((error) => {
                  toast.error(error instanceof Error ? error.message : 'Failed to attach terminal')
                })
              }}>
                Attach
              </Button>
            )}
          </div>
        </div>
      )}
      {target && <ReadOnlyNotice id={interact.id} reason={interact.reason} />}
      {imageAttachment && upload.allowed && (
        <ImageAttachmentDialog
          open
          fileName={imageAttachment.fileName}
          fileSize={imageAttachment.fileSize}
          previewUrl={imageAttachment.previewUrl}
          targetLabel={sessionLabel || target || 'this session'}
          uploading={imageAttachment.uploading}
          pasting={imageAttachment.pasting}
          readOnly={readOnly || !interact.allowed}
          error={imageAttachment.error}
          attachment={imageAttachment.attachment}
          onOpenChange={(open) => {
            if (!open) closeImageAttachment()
          }}
          onPaste={(submit) => {
            void handleAttachmentPaste(submit)
          }}
          onSwitchInteractive={() => { void enableInteractive() }}
        />
      )}
      <Dialog open={interactiveTokenOpen && interact.allowed && !forceReadOnly} onOpenChange={(open) => {
        setInteractiveTokenOpen(open)
        if (!open) {
          setInteractiveTokenInput('')
          setInteractiveTokenError(null)
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Enable interactive terminal</DialogTitle>
            <DialogDescription>
              Enter the Director key to send input to this session. Agent session tokens cannot enable interactive mode.
            </DialogDescription>
          </DialogHeader>
          <Label htmlFor="interactive-terminal-token">Director key</Label>
          <Input
            id="interactive-terminal-token"
            type="password"
            autoComplete="off"
            value={interactiveTokenInput}
            onChange={(event) => setInteractiveTokenInput(event.target.value)}
          />
          {interactiveTokenError && <p className="text-sm text-destructive">{interactiveTokenError}</p>}
          <Button onClick={() => { void enableInteractive(interactiveTokenInput) }}>Enable interactive</Button>
        </DialogContent>
      </Dialog>
      <Dialog open={shortcutsOpen} onOpenChange={setShortcutsOpen}>
        <DialogContent className="sm:max-w-[440px]">
          <DialogHeader>
            <DialogTitle>Keyboard shortcuts</DialogTitle>
            <DialogDescription>
              Press <kbd className="rounded border bg-muted px-1.5 py-0.5 font-mono text-xs text-foreground">{LEADER_PREFIX_LABEL}</kbd> while a bridge terminal is focused, then press a follow-up key.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-2">
            {LEADER_SHORTCUTS.map((shortcut) => (
              <div key={shortcut.keys} className="flex items-center justify-between gap-4 rounded-md border bg-muted/20 px-3 py-2">
                <kbd className="shrink-0 rounded border bg-background px-2 py-1 font-mono text-xs text-foreground">
                  {shortcut.keys}
                </kbd>
                <span className="text-sm text-muted-foreground">{shortcut.label}</span>
              </div>
            ))}
          </div>
        </DialogContent>
      </Dialog>
    </div>
  )
}
