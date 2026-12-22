# The conversation route: talk to your Supervisor from Slack and WhatsApp (v4.7)

Status: **ready for the Director's approval.** Reviewed twice on 2026-12-22. It extends the "Slack bridge (v4.7)" section of [Directors and their Supervisors](2026-12-13-directors-and-their-supervisors-design.md). Items marked *proposed* have not been decided by the Director. Revision 2 answers an independent review of 2026-12-22; the Director settled its open questions the same day (decisions 11 to 14).

## Intent

A Director can hold a text conversation with their own Supervisor from their phone, in the chat app they already use, without opening a terminal. The same route carries voice notes in 4.8 and calls in 4.9, so it is built once.

## Decisions (Director)

1. **One conversation route for every channel** (2026-12-15). An owner's message goes into the Supervisor's session. The Supervisor answers with a "reply to my owner" tool. Nothing is scraped from the terminal.
2. **Slack is built into the factory; WhatsApp comes through a separate connector** (2026-12-15).
3. **Release order** (2026-12-22): 4.7 text, 4.8 voice notes, 4.9 calls, then 5.0. To be replanned after 4.7.
4. **We ship our own WhatsApp connector** (2026-12-22). It is small, optional and open source. The interface is documented, so another program can take its place.
5. **The connector is written in Go on [whatsmeow](https://github.com/tulir/whatsmeow)** (2026-12-22).
6. **Confirmation cards wait for 4.8** (2026-12-22). In 4.7, before an action reserved for the Director, the Supervisor repeats exactly what it will do and the owner types "yes".
7. **A stopped Supervisor is not started from chat** (2026-12-22). The route replies that the Supervisor is stopped and where to start it. The owner starts or resumes it from the Android app, the web app or the terminal client.
8. **Conversations are kept for 30 days and only the owner can read them** (2026-12-22). Admins see that messages were sent and when, not their text.
9. **The connector runs on the factory's host as its own system service** (2026-12-22). The factory shows whether it is connected and warns when it is not; it does not start or stop it.
10. **WhatsApp works with the owner's own number or a separate one** (2026-12-22). The docs recommend a separate number.
11. **One chat is tied to one Supervisor** (2026-12-22). On WhatsApp, the chat is the owner's chat with the factory's number, or their "message yourself" chat. On Slack, it is the owner's direct message with the factory's Slack app, since a user normally has one Supervisor in a factory. This replaces the 2026-12-13 design's one channel per team.
12. **Watching the terminal stays as it is** (2026-12-22). Admins, and Directors of every team a Supervisor serves, may watch its terminal, where the conversation is visible. The web app says so when the owner links a chat.
13. **The Supervisor may write first** (2026-12-22), for example when a release is ready or it needs a decision. It writes to one chat the owner chooses, with a rate limit.
14. **4.7 may ship without WhatsApp** (2026-12-22) if the connector is late or its spike fails; it then follows in a 4.7.x release. The owner's-own-number setup ships only if its part of the spike passes.

## The phone: Supervisor controls (decided 2026-12-22)

Decision 7 needs the Android app to start a Supervisor, which was not planned before: the 2026-12-13 design gives the phone only typing in 4.7. The app gets the controls the terminal client already has for the owner: watch, type, launch, stop, restart (resume the last conversation or start fresh) and reconnect.

- The controller already has these routes (`/api/v1/supervisor-sessions`). The new parts are a Supervisor-session client in the app (its terminal view today uses the bridge ticket, which refuses Supervisor panes), the launch form and the other screens, and the phone session's write exemptions, which today allow only sign-out.
- **Restart after a crash.** Today restart refuses a `failed` or `lost` session, so the owner would have to fill in the whole launch form. 4.7 lets the owner restart an ended session with its recorded settings, once the factory has proved that the old process is gone.
- The exemptions are limited to the signed-in user's own Supervisor. The exemption list matches paths only; ownership stays enforced in the session service. Every other phone write is still refused, which keeps the 2026-12-13 rule that the phone and the terminal client write only to the Supervisor session.
- **Links, not copies.** The app does not show pull request diffs or issue text itself. Its GitHub links open the GitHub app, as they do today. This is a lasting difference from the terminal client, not a gap to close.

## Non-goals for 4.7

- Voice notes, calls, confirmation cards and push notifications.
- Group chats, and messages from anyone but the Supervisor's owner.
- The official WhatsApp Business API.
- A "Take over this team" action, for when a team's Director goes away. It is wanted, but after 4.7 (Director, 2026-12-22). A chat link belongs to the owner's Supervisor and is never handed over, so nothing here stands in its way.

## The route (proposed)

### Who may use it

- **The route requires sign-in.** Without it, a Supervisor has no owner to link.
- **Linking:** the signed-in web app shows a one-time code, and the owner sends it from the chat account. It works once, for 10 minutes, with a limited number of attempts. Senders who are not linked get no reply. A link names one Supervisor. A user normally has one, but the factory does not enforce that; if they own more, they choose one when linking.
- **A link is a new kind of authority.** Today every write to a Supervisor's terminal needs a live user session. A chat message has none, so the link itself is checked, again at the moment of delivery: not revoked, the user not removed, the user owns this Supervisor, and the terminal is still the recorded one.
- **A link does not expire.** The owner or an admin can remove it, and removing the user removes it at once. "Sign out everywhere" does not, and the screen says so.
- Chat text is untrusted input. It gives the Supervisor no authority that it does not already have.

### Messages in

- **Stored first, then delivered in order.** The route keeps a queue per Supervisor. An expired message does not block the next one.
- **Never delivered twice.** A message is identified by its channel, account, chat and message id. If a delivery is interrupted for any reason (the factory stops, or the terminal is lost), the message is marked "may not have arrived" and the owner is told; it is not sent again.
- **Each message records** its channel, its linked account, when it was sent, its content kind and how it was entered (typed, or voice from 4.8).
- **States:** received, waiting, delivered, answered, may not have arrived, failed or expired, with a reason. The owner is told when a message waits, fails or expires.
- **Text only in 4.7.** Images, voice notes, reactions and forwarded messages are not delivered, and the owner is told. Edits and deletions are ignored after delivery. The 2026-12-13 design turned Slack images into attachments; that is postponed.
- **Limits** on message length, queue length and rate protect the Supervisor. The plan sets the numbers.

### When a message is delivered

| The Supervisor is | What happens |
|---|---|
| Showing an empty input line and no prompt | Delivered now, with the time it was sent. A working harness may show this too; it then reads the message when it can, as when the owner types in the terminal. |
| Showing a question, permission, trust or sign-in prompt | Not delivered, because the text could answer the prompt. It waits, and the owner is told to open the terminal. |
| Being typed into | It waits until there has been no keystroke for 60 seconds. The message is then written under the owner's own reservation, as attachment paste does today, and Type mode stays on. |
| Holding unsent text in its input line | It waits, and the owner is told that there is unsent text in the terminal. |
| Held by the emergency key | It waits. |
| Showing any other screen | It waits. |
| Starting or stopping | It waits. |
| Stopped, failed, lost or never started | It waits for the owner to start the Supervisor (decision 7). |
| Started outside the factory | Refused with an explanation: the factory has no terminal to deliver to. |

- **A waiting message expires after 20 minutes** (decided for a stopped Supervisor, *proposed* for the other cases). The time counts from when the owner sent it, so a message held up by a lost connection is not acted on late. It belongs to the owner's Supervisor, not to one session, so it survives a restart.
- **Once delivered, a message cannot be taken back.** That is why it carries its sent time, and the Supervisor's charter says to ask again before acting on an old instruction.
- **The text goes in before Enter.** The factory checks the screen while no other input can be written, pastes the text as one block without Enter, reads the screen again, and presses Enter only if the text is in the input line. Otherwise the message is marked "may not have arrived". A prompt that appears between the last check and Enter could still be answered; that short moment is a known limit.
- **Recognising screens needs work.** The factory recognises some prompts today, but not Claude Code's tool permission prompt, and it cannot tell a working harness from an idle one. The input spike records what each harness shows. If a harness hides its input line while it works, its messages wait.
- Delivery uses the existing confined input path with a new kind of writer reservation. Today a busy reservation is refused at once, so the queue is new work, and so is recording the time of the last keystroke.

### Messages out

- **The Supervisor replies with a factory tool.** It names the message it answers and its kind: progress, final answer or confirmation request. It cannot choose the destination; the route takes that from the link.
- **A message the Supervisor starts itself** (decision 13) answers nothing, so it is marked as unprompted. It goes to the owner's chosen chat; with one linked chat, that is the one.
- Long replies are split. A reply that cannot be sent is retried, then marked failed. The Supervisor sees this in the reply tool's result, never as pasted text.
- If the factory is down, the connector tells a WhatsApp owner with a fixed text. On Slack nothing can answer, because Slack is part of the factory.

### The typed "yes"

- The Supervisor sends a **confirmation request** with the exact action, and the route stores it. A "yes" counts only if it is the owner's next message in that chat, within 10 minutes, and no newer request exists, checked again at delivery. The plan fixes the accepted words. The Supervisor then receives "the owner confirmed request N" with the stored text. Any other "yes" arrives as ordinary text, marked as not a confirmation. Before acting, the Supervisor reads the request's state with the reply tool, because text in its terminal proves nothing by itself.
- The same record becomes the card in 4.8.
- **It is a rule, not a barrier.** The factory already refuses its own Director-only actions, but it cannot stop a Supervisor from using GitHub directly. Anyone holding the owner's unlocked phone can also type "yes". The plan lists the reserved actions.

### Who can read a conversation

Decision 8 covers the copy that the factory stores. The text also exists in places the factory's 30-day limit does not reach, and the docs say so:

- the Supervisor's terminal, which admins, and Directors of every team it serves, may watch;
- the harness's own session files, under the shared agent account;
- backups of the database, until they are deleted;
- Slack or WhatsApp itself.

Message text is never written to logs, the audit trail or Mail. The web app has no conversation view in 4.7; the owner reads the conversation in the chat app.

### Ready for 4.8 and 4.9

The message format is versioned and has room for a media reference and a transcription confidence. Calls are live streams and do not pass through the route; only what was said is recorded in it, as text.

## The WhatsApp connector

- **What it does:** passes text messages between the owner's chat and the route. It has no model, makes no decisions and stores no message text. It does not request history from WhatsApp and never logs message bodies. Its library does store contacts and keys.
- **Why Go and whatsmeow:** the project already builds and releases a Go client; the connector ships as a single binary with no Node.js. [MeowCaller](https://github.com/purpshell/meowcaller), which places and answers WhatsApp calls, is built on whatsmeow, so the same connector may carry calls in 4.9. That is untested and gets a spike before the 4.9 design.
- **Alternatives considered:** Baileys (TypeScript, MIT) does the same job but needs Node.js. OpenClaw's WhatsApp extension (MIT) depends on OpenClaw's plugin SDK throughout, so extracting it costs more than writing a small connector.
- **Licences:** whatsmeow is MPL-2.0. It is used as an unmodified dependency; changes to its own files would have to be published. MeowCaller is MIT.
- **Which number it uses** (decision 10): the connector links to a WhatsApp account as an extra device, by QR code. Both setups are supported:
  - **The owner's own number.** The owner writes in WhatsApp's "message yourself" chat. No extra SIM is needed. The connector reads and writes only that chat, but its session file gives access to the owner's whole account, and a ban would hit the owner's own number. Only one person can use it, and only one factory should be linked to it, because every linked factory would see the same chat. Replies are marked as coming from the Supervisor. Whether the phone shows a notification for them is unknown and is tested in the spike.
  - **A separate number (recommended).** The factory is a normal contact. Several owners can use it, a ban does not touch anyone's own number, and calls in 4.9 are possible; a number cannot call itself.
- **Behaviour** *(proposed, several points learned from OpenClaw)*:
  - links by scanning a QR code;
  - reconnects by itself, waiting longer between attempts;
  - runs one connection per WhatsApp account;
  - passes on messages from linked owners only, and drops groups, broadcasts, its own replies and replayed history. With the owner's own number, it passes on the "message yourself" chat only, and must tell the owner's messages from its own replies, since both come from the same account. It does this with the ids of the messages it sent, kept across restarts; a visible marker is not enough, and a mistake would make it answer itself;
  - authenticates to the factory with its own token, accepted only from the same machine, stored hashed, shown once, and replaceable. **The factory trusts the connector to say who sent a message**, so whoever holds this token can write as any owner linked through it;
  - is set up with a command on the factory's host, which shows the QR code;
  - keeps its WhatsApp session file readable by its own user only, because that file gives full access to the account. The host's administrator can still read it, so the docs advise the owner's own number only for someone who administers the host. They also warn against linking another bot that answers the same chat.
- **Risk, stated in the docs:** this is WhatsApp's unofficial web route. WhatsApp can ban the number or break the connector at any time. It may also unlink the connector when the phone has been offline for a long time (to confirm in the spike). WhatsApp is marked experimental, and Slack is the supported channel.

## Slack

Slack keeps the 2026-12-13 choices: Socket Mode, and a token stored like other factory secrets, never in an environment, log or Mail. Messages from bots are ignored. Two things change: only the owner takes part in the conversation, where the earlier design let other Directors read a channel, and the conversation is a direct message with the factory's Slack app (decision 11). Messages to the app anywhere else are ignored. Two factories in one Slack workspace need two apps with different names.

## Order of work

1. The route and Slack.
2. The phone's Supervisor controls, which do not depend on the route. They need the session routes, the restart of an ended session and the new write exemptions.
3. The WhatsApp connector, after its spike.

## Before building

- **Input spike:** in each supported harness, paste text and press Enter while it is idle, working, and at each kind of prompt. Include a prompt that appears during a delivery. It passes when we can tell the unsafe screens apart and no message answers a prompt, outside the known limit above.
- **WhatsApp spike:** with a test number, link whatsmeow, exchange messages, restart, disconnect and reconnect. It passes when no message is lost or repeated and replayed history is dropped. Repeat it with an owner's own number: no reply is taken as input, also after a restart, and we learn whether replies notify the phone.
