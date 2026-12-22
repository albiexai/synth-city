# The conversation route: talk to your Supervisor from Slack and WhatsApp (v4.7)

Status: **draft, not approved.** It extends the "Slack bridge (v4.7)" section of [Directors and their Supervisors](2026-12-13-directors-and-their-supervisors-design.md). Items marked *proposed* have not been decided by the Director.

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

## The phone: Supervisor controls (decided 2026-12-22)

Decision 7 needs the Android app to start a Supervisor, which was not planned before: the 2026-12-13 design gives the phone only typing in 4.7. The app gets the controls the terminal client already has for the owner: watch, type, launch, stop, restart (resume the last conversation or start fresh) and reconnect.

- The controller already has these routes (`/api/v1/supervisor-sessions`). The new parts are the app's screens and the phone session's write exemptions, which today allow only sign-out.
- The exemptions are limited to the signed-in user's own Supervisor. Every other phone write is still refused, which keeps the 2026-12-13 rule that the phone and the terminal client write only to the Supervisor session.
- **Links, not copies.** The app does not show pull request diffs or issue text itself. Its GitHub links open the GitHub app, as they do today. This is a lasting difference from the terminal client, not a gap to close.

## Non-goals for 4.7

- Voice notes, calls, confirmation cards and push notifications.
- Group chats, and messages from anyone but the Supervisor's owner.
- The official WhatsApp Business API.

## The route (proposed)

- **Every message has an id** from its channel. The same message is never delivered twice.
- **Each message has a visible state:** received, waiting, delivered, replied, or failed or expired with a reason. The owner is told when a message waits or fails.
- **Each message records where it came from:** the channel, the linked account, and whether it was forwarded.
- **A reply names the message it answers.** A progress update is marked as different from a final answer.
- **Delivery uses the existing confined input path** and takes the one-writer reservation. If someone is typing in the terminal, the message waits.
- **Old messages expire** instead of being delivered late, so an old "go ahead" is never acted on hours afterwards. For a stopped Supervisor the limit is 20 minutes (decided 2026-12-22): the message is kept and delivered if the owner starts the Supervisor in that time, otherwise it expires and the owner is told to send it again. The same limit for a busy Supervisor is *proposed*. OpenClaw uses 20 minutes for messages it catches up on.
- **Only the owner's linked account gets through.** Linking uses a one-time code from the signed-in web app. Unlinking, or removing the user, cuts it off at once.
- Chat text is untrusted input to the factory. It gives the Supervisor no authority that it does not already have.

## The WhatsApp connector

- **What it does:** passes text messages between the owner's chat and the route. It has no model, makes no decisions and keeps no conversation history.
- **Why Go and whatsmeow:** the project already builds and releases a Go client; the connector ships as a single binary with no Node.js. [MeowCaller](https://github.com/purpshell/meowcaller), which places and answers WhatsApp calls, is built on whatsmeow, so the same connector may carry calls in 4.9. That is untested and gets a spike before the 4.9 design.
- **Alternatives considered:** Baileys (TypeScript, MIT) does the same job but needs Node.js. OpenClaw's WhatsApp extension (MIT) depends on OpenClaw's plugin SDK throughout, so extracting it costs more than writing a small connector.
- **Licences:** whatsmeow is MPL-2.0. It is used as an unmodified dependency; changes to its own files would have to be published. MeowCaller is MIT.
- **Its own number:** the factory uses a separate WhatsApp number, which the owner saves as a contact. The docs recommend this. How setup treats a personal number is open.
- **Behaviour** *(proposed, several points learned from OpenClaw)*:
  - links by scanning a QR code;
  - reconnects by itself, waiting longer between attempts;
  - runs one connection per WhatsApp account;
  - passes on messages from linked owners only, and drops groups, broadcasts, its own echoes and replayed history;
  - authenticates to the factory with its own token, which can do nothing but use the route;
  - keeps its WhatsApp session file readable by its own user only, because that file gives full access to the account.
- **Risk, stated in the docs:** this is WhatsApp's unofficial web route. WhatsApp can ban the number or break the connector at any time. WhatsApp is marked experimental, and Slack is the supported channel.

## Open points, with a proposed answer for each

1. **Which Supervisor gets the message?** One chat is tied to one Supervisor. On WhatsApp, each factory has its own number, so each is its own contact. On Slack, each Supervisor has its own channel. This changes the 2026-12-13 design's one channel per team.
2. **How long is the conversation kept, and who reads it?** The factory keeps it for 30 days, readable by the owner only. Admins see that messages were sent and when, not their text.
3. **Where does the connector run?** On the factory's host, as its own system service. The factory shows whether it is connected and warns when it is not; it does not start or stop it.

## Before building

- **Spike:** with a test number, link whatsmeow, exchange messages, restart, disconnect and reconnect. It passes when no message is lost or repeated and replayed history is dropped.
- An independent review of this document, then the Director's approval.
