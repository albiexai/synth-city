import { useCallback, useState } from 'react'
import { MessageSquare } from 'lucide-react'
import { AlertDialog, AlertDialogAction, AlertDialogCancel, AlertDialogContent, AlertDialogDescription, AlertDialogFooter, AlertDialogHeader, AlertDialogTitle } from '@/components/ui/alert-dialog'
import { Button } from '@/components/ui/button'
import { useObservation } from '@/features/factory/reads'
import { formatServerTime } from '@/lib/serverTime'
import { CHAT_CHANNELS, CHAT_LINKS, removeChatLink } from './chatApi'
import { supervisorErrorText, type ErrorText } from './errors'
import { LinkChatDialog } from './LinkChatDialog'
import { channelLabel, type ChatChannel, type ChatLink } from './types'

/** The chats of the signed-in person. An admin also sees that other users have chats, and can remove them. */
export function ChatLinks({ userId, isAdmin, ownerNames, freshStartActor, askingActors, busy, onStartFresh }: {
  userId: number
  isAdmin: boolean
  ownerNames: Map<number, string | null>
  freshStartActor: number | null
  askingActors: number[]
  busy: boolean
  onStartFresh: () => Promise<ErrorText | null>
}) {
  const links = useObservation<ChatLink[]>(CHAT_LINKS)
  const channels = useObservation<ChatChannel[]>(CHAT_CHANNELS)
  const [linking, setLinking] = useState<string | null>(null)
  const [removing, setRemoving] = useState<ChatLink | null>(null)
  const [refusal, setRefusal] = useState<ErrorText | null>(null)
  const setUp = (channels.data ?? []).filter((row) => row.set_up)
  const own = (links.data ?? []).filter((link) => link.owner_user_id === userId)
  const others = isAdmin ? (links.data ?? []).filter((link) => link.owner_user_id !== userId) : []
  const { refresh } = links
  const onLinked = useCallback(() => { void refresh() }, [refresh])

  async function remove(link: ChatLink) {
    setRemoving(null)
    setRefusal(null)
    try { await removeChatLink(link.id) } catch (problem) { setRefusal(supervisorErrorText(problem)) }
    await refresh()
  }

  const rowsOf = (rows: ChatLink[], mine: boolean) => (
    <ul>
      {rows.map((link) => (
        <li key={link.id} className="flex flex-wrap items-center gap-x-3.5 gap-y-2 border-t px-4 py-3 text-sm">
          <div className="min-w-0 flex-1 basis-56">
            <p className="font-semibold">{mine ? channelLabel(link.channel) : ownerNames.get(link.owner_user_id) ?? 'Another user'}</p>
            <p className="text-muted-foreground">{!mine && `${channelLabel(link.channel)} · `}Linked {formatServerTime(link.linked_at, { dateStyle: 'medium' })}</p>
            {!link.serves_team ? <p>This chat's Supervisor no longer serves a team</p>
              : mine && link.receives_unprompted && <p>Messages it starts go here</p>}
          </div>
          {mine && !link.serves_team && setUp.some((row) => row.channel === link.channel) &&
            <Button type="button" size="sm" onClick={() => setLinking(link.channel)}>Get a new code</Button>}
          <Button type="button" size="sm" variant="outline" onClick={() => setRemoving(link)}>Remove</Button>
        </li>
      ))}
    </ul>
  )
  const problem = refusal ?? (links.error || channels.error ? supervisorErrorText(links.error ?? channels.error) : null)
  return <>
    <section aria-label="Chat" className="rounded-lg border bg-card">
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3">
        <div className="space-y-1">
          <h2 className="text-base font-semibold">Chat</h2>
          {links.data && own.length === 0 && <p className="text-sm text-muted-foreground">No chat is linked to your Supervisor.</p>}
          {!links.data && !links.error && <p className="text-sm text-muted-foreground">Reading your chats…</p>}
          {channels.data?.filter((row) => !row.set_up).map((row) =>
            <p key={row.channel} className="text-sm text-muted-foreground">{channelLabel(row.channel)} is not set up on this factory. An admin can set it up.</p>)}
        </div>
        {setUp.length > 0 && <Button type="button" size="sm" variant="outline" onClick={() => setLinking(setUp[0].channel)}><MessageSquare className="mr-2 size-4" />Link a chat</Button>}
      </div>
      {problem && <div role="alert" className="mx-4 mb-3 rounded-md border border-destructive/60 bg-destructive/10 p-3 text-sm">
        <p className="font-semibold text-destructive">{problem.title}</p>
        {problem.detail && <p>{problem.detail}</p>}
      </div>}
      {own.length > 0 && rowsOf(own, true)}
    </section>
    {others.length > 0 && <section aria-label="Chats of other users" className="rounded-lg border bg-card">
      <h2 className="px-4 py-3 text-base font-semibold">Chats of other users</h2>
      {rowsOf(others, false)}
    </section>}
    {linking !== null && <LinkChatDialog channels={setUp} initialChannel={linking} userId={userId} freshStartActor={freshStartActor} askingActors={askingActors} busy={busy}
      onStartFresh={onStartFresh} onLinked={onLinked} onClose={() => setLinking(null)} />}
    <AlertDialog open={removing !== null} onOpenChange={(open) => { if (!open) setRemoving(null) }}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Remove this chat?</AlertDialogTitle>
          <AlertDialogDescription>Waiting messages and open requests of this chat end. The Supervisor keeps running.</AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction onClick={() => { if (removing) void remove(removing) }}>Remove</AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  </>
}
