import { useEffect, useRef, useState } from 'react'
import { Check, Copy } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { MODAL_SIZES } from '@/lib/constants'
import { parseServerTime } from '@/lib/serverTime'
import { cn } from '@/lib/utils'
import { createChatCode, listChatLinks, supervisorChoices } from './chatApi'
import { supervisorErrorText, type ErrorText } from './errors'
import { channelLabel, type ChatChannel, type SupervisorChoice } from './types'

const FIELD = 'mt-1 h-9 w-full rounded-md border bg-card px-2.5 text-sm'
const CHECK_MS = 3000
const CODE_LIFE_MS = 10 * 60_000
const WHERE: Record<string, string> = { slack: "In Slack, open your direct message with the factory's Slack app." }

/** Chat works only in a conversation that started with the current chat rules. */
export function FreshStart({ busy, onStart }: { busy: boolean; onStart: () => void }) {
  return (
    <div className="space-y-2 rounded-md border border-warning bg-warning/10 p-3 text-sm">
      <p>
        <strong>Chat needs a fresh start.</strong> This Supervisor was started before chat was available, or continues an old conversation.
        {' '}The current Supervisor session stops and a fresh conversation starts.
      </p>
      <Button type="button" size="sm" variant="outline" disabled={busy} onClick={onStart}>Start fresh</Button>
    </div>
  )
}

/**
 * Link a chat: the warning, then a one-time code that the owner sends from that chat. The code is only in this state,
 * so it is gone when the dialog closes.
 */
export function LinkChatDialog({ channels, initialChannel, userId, freshStartActor, askingActors, busy, onStartFresh, onLinked, onClose }: {
  channels: ChatChannel[]
  initialChannel: string
  userId: number
  /** The owner's running Supervisor that cannot chat yet, or null. */
  freshStartActor: number | null
  /** The owner's running Supervisors in the mode "Ask in the terminal". */
  askingActors: number[]
  busy: boolean
  onStartFresh: () => Promise<ErrorText | null>
  onLinked: () => void
  onClose: () => void
}) {
  const [channel, setChannel] = useState(initialChannel)
  const [choices, setChoices] = useState<SupervisorChoice[] | null>(null)
  const [actorId, setActorId] = useState<number | null>(null)
  const [code, setCode] = useState<{ text: string; endsAt: number; left: number } | null>(null)
  const [phase, setPhase] = useState<'before' | 'code' | 'expired' | 'linked'>('before')
  const [asking, setAsking] = useState(false)
  const [copied, setCopied] = useState(false)
  const [refusal, setRefusal] = useState<ErrorText | null>(null)
  // The links from before the first code of this choice. Only another one is the new chat.
  const known = useRef<Set<number> | null>(null)
  const open = useRef(true)
  useEffect(() => { open.current = true; return () => { open.current = false } }, [])

  /** Another choice waits for another chat, so the links are read again before its code. */
  const choiceChanged = () => { known.current = null; setPhase('before') }

  async function showCode() {
    setAsking(true)
    setRefusal(null)
    try {
      known.current ??= new Set((await listChatLinks()).map((link) => link.id))
      if (!open.current) return
      const answer = await createChatCode(channel, actorId)
      const now = Date.now()
      const life = parseServerTime(answer.expires_at).getTime() - now
      // This computer's clock can be wrong. A code that was just made lives for its full time.
      const left = life > 0 && life <= CODE_LIFE_MS ? life : CODE_LIFE_MS
      setCode({ text: answer.code, endsAt: now + left, left })
      setCopied(false)
      setPhase('code')
    } catch (problem) {
      const offered = supervisorChoices(problem)
      if (offered) { setChoices(offered); setActorId(offered[0]?.actor_id ?? null); choiceChanged() } else setRefusal(supervisorErrorText(problem))
    } finally { setAsking(false) }
  }

  const endsAt = code?.endsAt
  useEffect(() => {
    if (endsAt === undefined) return undefined
    const timer = window.setInterval(() => {
      const left = endsAt - Date.now()
      if (left > 0) setCode((shown) => shown && { ...shown, left })
      else { setCode(null); setPhase('expired') }
    }, 1000)
    return () => window.clearInterval(timer)
  }, [endsAt])

  // Also after expiry: the chat can have been linked in the last seconds of the code.
  const waiting = phase === 'code' || phase === 'expired'
  useEffect(() => {
    if (!waiting) return undefined
    let stopped = false
    const timer = window.setInterval(() => {
      listChatLinks().then((links) => {
        const linked = links.some((link) => link.owner_user_id === userId && link.channel === channel
          && (actorId === null || link.actor_id === actorId) && !known.current?.has(link.id))
        if (stopped || !linked) return
        setCode(null)
        setPhase('linked')
        onLinked()
      }, () => undefined)  // the next check asks again
    }, CHECK_MS)
    return () => { stopped = true; window.clearInterval(timer) }
  }, [waiting, channel, actorId, userId, onLinked])

  const copy = () => code && navigator.clipboard.writeText(code.text).then(() => setCopied(true), () => setCopied(false))
  const seconds = Math.ceil((code?.left ?? 0) / 1000)
  const label = channelLabel(channel)
  const needsFreshStart = freshStartActor !== null && (actorId === null || actorId === freshStartActor)
  const asks = actorId === null ? askingActors.length > 0 : askingActors.includes(actorId)
  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose() }}>
      <DialogContent className={cn(MODAL_SIZES.MD, 'overflow-y-auto')}>
        <DialogHeader>
          <DialogTitle>Link a chat</DialogTitle>
          <DialogDescription>Write to your Supervisor from your phone or computer, and get its answers there.</DialogDescription>
        </DialogHeader>
        {phase === 'linked' ? <p role="status" className="font-semibold">Your {label} chat is linked.</p> : <>
          {phase !== 'code' && <div className="space-y-3 text-sm font-medium">
            <label className="block">Chat app
              <select className={FIELD} value={channel} disabled={asking} onChange={(event) => { setChannel(event.target.value); choiceChanged() }}>
                {channels.map((row) => <option key={row.channel} value={row.channel}>{channelLabel(row.channel)}</option>)}
              </select>
            </label>
            {choices && <p role="status" className="font-normal">You have more than one Supervisor. Choose the one for this chat.</p>}
            {choices && <label className="block">Supervisor
              <select className={FIELD} value={actorId ?? ''} disabled={asking} onChange={(event) => { setActorId(Number(event.target.value)); choiceChanged() }}>
                {choices.map((choice) => <option key={choice.actor_id} value={choice.actor_id}>Serves {choice.teams.map((team) => team.name).join(', ')}</option>)}
              </select>
            </label>}
          </div>}
          <div className="space-y-2 text-sm">
            <p>Admins, and Directors of every team this Supervisor serves, can watch its terminal. Your conversation is visible there.</p>
            <p>Every agent on this factory’s shared system account, including other people’s Supervisors, can open this chat’s files.</p>
            {asks && <p>Each chat answer needs a permission in the Supervisor’s terminal, unless your own settings already allow it.</p>}
            <p>This link does not expire. Signing out everywhere does not remove it.</p>
          </div>
          {needsFreshStart && <FreshStart busy={busy} onStart={() => { setRefusal(null); void onStartFresh().then(setRefusal) }} />}
          {channels.some((row) => row.channel === channel && !row.connected) && <p className="text-sm">{label} is not connected right now. A code works only while it is connected.</p>}
          {phase === 'expired' && <p role="status" className="text-sm font-semibold">That code has expired.</p>}
          {code && <div className="space-y-3 rounded-md border bg-muted/40 p-4 text-sm">
            <div className="flex flex-wrap items-center gap-3">
              <code className="select-all break-all text-xl font-semibold tracking-wider">{code.text}</code>
              <Button type="button" size="sm" variant="outline" onClick={copy}>{copied ? <Check className="mr-2 size-4" /> : <Copy className="mr-2 size-4" />}{copied ? 'Copied' : 'Copy'}</Button>
              <span role="timer" className="text-muted-foreground">{Math.floor(seconds / 60)}:{String(seconds % 60).padStart(2, '0')} left</span>
            </div>
            <ol className="list-decimal space-y-1 pl-5">
              <li>{WHERE[channel] ?? `In ${label}, open the chat that you want to link.`}</li>
              <li>Send the code alone, as a new message. A forwarded or edited message does not work.</li>
              <li>Wait here. This page says when the chat is linked.</li>
            </ol>
          </div>}
        </>}
        {refusal && <div role="alert" className="rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm">
          <p className="font-semibold text-destructive">{refusal.title}</p>
          {refusal.detail && <p>{refusal.detail}</p>}
        </div>}
        <DialogFooter className="gap-2 sm:gap-0">
          <Button type="button" variant="outline" onClick={onClose}>{phase === 'linked' ? 'Done' : 'Cancel'}</Button>
          {(phase === 'before' || phase === 'expired') && <Button type="button" disabled={asking} onClick={() => void showCode()}>
            {phase === 'expired' ? 'Show a new code' : 'Show the code'}
          </Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
