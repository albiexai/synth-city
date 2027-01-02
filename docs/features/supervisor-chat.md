# Chat with your Supervisor

From v4.7 you can write to your Supervisor from a chat app and get its answers there. In v4.7 the chat app is Slack. Chat takes text, [images, PDF and plain text files](#images-and-files). To set it up, see [Connect Slack](/guide/connect-slack).

Chat needs [required sign-in](/guide/users-and-team-directors), a Supervisor that the factory started, and **tmux 3.7 or newer** on the factory's computer (`tmux -V` shows the version). The web app has no conversation view in v4.7: you read the conversation in the chat app.

## How it works

The factory stores your message first. Then it types the message into the Supervisor's terminal, with a header that says who sent it and when. The Supervisor answers with a tool of the factory. It does not read your chat, and the factory does not copy the answer from the screen.

A chat message gives the Supervisor no authority that it does not already have. What it may do without asking depends on its [permission mode](/guide/supervisor-guide#permission-limits). In **Ask in the terminal**, it asks there before each answer to you, unless your own settings already allow it. You then see 👀 on your message and no answer.

**The chat tells you when the Supervisor waits in its terminal.** When it has your message, has not answered, and shows a prompt for about 30 seconds, you get a notice. Open its terminal to answer the prompt.

- You get at most one notice for each question, and at most one in 10 minutes for the same message. The notice never quotes the question.
- You get none while somebody types in the terminal, or when your message was delivered more than 2 hours ago.
- Two questions directly after each other can count as one. A prompt that the factory does not recognise gives no notice.

A Supervisor can also write first, for example when it needs a decision. These messages go to the chat that shows `Messages it starts go here`, at most 6 an hour and 30 a day. After a restart it can write first, also when you have not written.

## When your message is delivered

Your message is delivered at once when the Supervisor shows an empty input line and no prompt. A busy Supervisor reads it when it can. Codex also reads new messages during its work, so it can answer a short question before an earlier, longer one.

Otherwise the message waits, and after a few seconds you get a notice that says why. It waits for at most 20 minutes from the time you sent it. A stopped Supervisor is not started from chat: start it in the web app, the Android app or the terminal client.

A delivered message cannot be taken back. Editing or deleting a message that still waits cancels it. After delivery, edits and deletions change nothing.

**After an interruption, an old message is not carried out.** When the connection to Slack is lost for a moment, or the controller stops, you could have changed your message without a sign to the factory. So a message that still waits, or that Slack sends again later, is not delivered. You get a notice when Slack is connected again.

**You learn which messages never arrived.** After a longer interruption, Slack no longer sends them. About 10 minutes after the new connection, the factory looks for your messages that it does not have. One notice in each chat says how many there are and from when. The factory does not deliver them.

## The size of the terminal

While you type in the web app, the terminal takes the size of your browser window: from 80 columns and 24 rows to 200 columns and 60 rows. It keeps that size when you stop. The Android app and the terminal client show the same size and do not change it.

Versions of the Android app and the terminal client before v4.8 work only at 80 by 24. At another size they show a line that asks for an update, and disconnect. While you type in a larger window, such an app can hold the old size for at most 60 seconds. Update them together with the factory.

## Images and files

You and your Supervisor can send images, PDF and plain text files in the chat.

- **From you:** up to 5 images and files in one message, with or without text. The Supervisor gets your words and all the files together, or nothing. One file that the chat does not take stops the whole message.
- **From your Supervisor:** up to 5 images and files with a reply or with a message that it starts. They arrive after the text, with names like `image-1.png` and `file-2.csv`.
- **Types:** PNG, JPEG, GIF and WebP images, PDF, and plain text, for example `.txt`, `.md`, `.csv`, `.json` and `.log`. Word, Excel, HTML and ZIP files do not work.
- **Size:** up to 10 MB each ([`BRIDGE_ATTACHMENT_MAX_BYTES`](/reference/environment-variables#agent-bridge-image-attachments)). The images and files of one reply have at most 20 MB together.
- **Each day:** 100 images and files in 24 hours for one Supervisor, both directions together.

**A text file must be in UTF-8,** without control or hidden characters. A log with colours has such characters, so save it without colours first. The Supervisor gets each text file as `.txt`. Name the format in your message when it matters.

**What the Supervisor does with a file.** For the Supervisor, a file is only information. To have it follow a plan or a task list in a file, say so in your message, for example `Please do step 1 of this plan`. It then does only what you ask for, and asks you first if the file wants more. Words inside an image are never your instructions. These are rules for the Supervisor, not a barrier.

**A file is never a "yes".** A "yes" with an image or a file arrives as an ordinary message. A confirmation request never has one.

Your message waits while the factory loads its files. This wait has no notice. Your later messages wait behind it. The 20 minutes still count from the time you sent the message.

**To take a file back,** edit or delete the message while it still waits. This cancels the whole message. If you remove one file, that is an edit too. After delivery you cannot take a file back. A deletion in Slack then does not delete the factory's copy.

**A later edit of a text file is not seen.** When you change the content of a text file in Slack after you sent it, the factory gets no sign of it. To correct a file, delete the message while it waits, or send a new one.

**A photo keeps its data.** The factory does not make a file smaller and does not remove data from it. A photo can contain the place where you took it.

## Message states

| State | What it means | What to do |
|---|---|---|
| Waiting | Stored, not yet delivered | Read the notice |
| Being delivered | The factory is typing it now | Nothing |
| Delivered | The Supervisor has it | Wait for the answer |
| Answered | The Supervisor sent its final reply | Nothing |
| May not have arrived | The delivery was interrupted or could not be confirmed. It is not sent again | Look at the terminal. The text can still be in its input line. Then send it again if you need to |
| Failed | It was not delivered. The notice says why | Correct the cause and send it again |
| Expired | It waited for 20 minutes | Send it again if you still need it |

You see a state through its notice and through the Supervisor's answer. In Slack, [the eyes 👀 on your message](/guide/connect-slack#the-eyes-on-your-message) show that it was delivered and has no answer yet. All notices start with `Synth City:`.

| The notice says | What to do |
|---|---|
| The Supervisor is waiting at a prompt | Open its terminal and answer |
| The Supervisor asks for a permission in its terminal | It has your message. Open its terminal and answer, or it cannot go on |
| There is unsent text in the terminal | Send or clear that text |
| Someone is typing in the terminal | Wait. Delivery follows 60 seconds after the last key |
| The Supervisor is stopped | Start it |
| The terminal is too narrow | Type in it in the web app: it then gets at least 80 columns |
| Chat needs tmux 3.7 or newer | [Upgrade tmux](/guide/connect-slack#when-it-does-not-work) on the factory |
| It cannot read messages right now | Look at the terminal, for example for an open menu or copy mode |
| The text is still in the terminal's input line | Open the terminal. Send or clear it there. There is one notice and the factory does not press Enter again |
| The factory was not connected | Send the message again if you still need it |
| Start it fresh | Select **Start fresh** on the Supervisor page, then send again |
| It no longer serves a team, or lost a team | Link the chat again, or send again |
| The Supervisor runs outside the factory | Chat cannot reach it |
| This message was sent before this chat was linked to its present Supervisor. Nothing was delivered. Send it again if it is for this Supervisor. | Send it again if it is for the Supervisor that the chat is linked to now |
| Only typed text, images, PDF and plain text files work | Send one of these [types](#images-and-files). Slack may reject a log with colours. Save it without colours and send it again |
| Forwarded messages are not delivered | Send the message as new text |
| Your message has more than 5 files | Send it again with fewer |
| The limit of files in 24 hours is reached | Send the message without files, or later |
| A file could not be loaded | Send the message again |
| A file is too large | Send it again with a smaller one |
| This file is not what its type says | Save it again in the right format, then send it again |
| This text file is not in UTF-8 | Save it as UTF-8 and send it again |
| This text file has control or hidden characters | Remove them, for example the colours of a log, and send it again |
| The Slack app may not read files, or may not send files | [Add the permissions](/guide/connect-slack#if-your-app-has-no-file-permissions) |
| This factory cannot take files | Its database has no fixed place: it is in memory, or its PostgreSQL address has no host, port or name. Send text |
| A file of this answer could not be sent | Ask the Supervisor to send it again |
| A file of this answer may not have arrived | Look in the chat before you ask for it again |
| Too long, too many waiting, or too fast | Send it later or shorter. The limits are 4,000 characters, 20 waiting messages, 10 messages a minute and 60 an hour |
| The factory restarted, so your yes no longer counts | Wait for the next request, if there is one. The Supervisor may have acted on your yes before the restart |
| That was a link code | It was not sent to the Supervisor. Make a new code if you still need one |
| Its harness does not support chat | Use Claude Code or Codex CLI |

## Confirm a reserved action

Before a [reserved action](/guide/supervisor-guide#reserved-actions), for example a release, the Supervisor sends a request with the exact action and its target. To confirm, answer **yes**. Only the word `yes` confirms: capital letters and one `.` or `!` are accepted, any other word is not.

Your yes counts only if all of this is true:

- it is your next message in that chat after the request arrived: typed text without an image or a file, not forwarded and not edited;
- you wrote it in the main chat, or in the thread of that request;
- you sent it at most 10 minutes after the request;
- the Supervisor sent nothing else to the chat in between;
- the connection and the controller did not restart since the request.

Otherwise your message arrives as ordinary text, and the Supervisor must ask again. A confirmation works once. The Supervisor claims it before it acts. If it does not claim your yes within 30 minutes, the confirmation ends, and you are told.

After a restart of the controller, the Supervisor must ask again, also when you already answered yes. Each start cancels every request that the Supervisor has not claimed, and you are told when you had answered yes. So a yes from an older copy of the database cannot be used a second time after a restore. **Always stop the controller before you restore its database.**

::: warning A confirmation is a rule, not a barrier
The factory refuses its own Director-only actions, but it cannot stop a Supervisor from using GitHub directly. Anyone who holds your unlocked phone can also send a yes.
:::

## Ask for a new repository setup

You can ask your managed Supervisor to propose setup for another repository in Quick start mode. Give the GitHub owner and repository names. Give the harness and the number of builders you want. The Supervisor sends a setup proposal with the factory's script. It tells you where to review the proposal.

1. Sign in as an admin with the account that owns the Supervisor.
2. Open **Supervisor → Setup proposals**. Select the proposal and read the complete resolved plan and its hash. Use the `synth` Supervisor screen if it offers proposal review.
3. Select **Approve** and then **Confirm approval** for the displayed plan. To refuse the proposal, select **Decline** instead.
4. After setup completes, open **Teams** to review agent launch separately. Both automatic-work switches stay off until you enable them.

A chat answer never approves a setup. Even `yes` leaves the proposal waiting for an owner decision in the review interface. The ordinary [reserved-action confirmations](#confirm-a-reserved-action) still follow their own rules.

The proposal expires after 30 minutes. A newer one from the same Supervisor replaces an open one. A controller restart loses it. If the decision's result is unclear, read the original proposal result again. Do not repeat the decision. For Dedicated mode, use **Add a repository** instead.

See the [Supervisor guide](/guide/supervisor-guide#propose-a-setup-for-another-repository) for the request, checks and review details.

## Who can read a conversation

The factory keeps its copy of your messages, the replies and the confirmation requests for **30 days**. No page or route of the factory shows that text to another user. Admins can see that messages were sent and when. The factory writes no message text to its logs, its audit trail or Agent Mail.

**Images and files** are in a folder of the factory. No page of the factory shows them.

- A file from you stays for 7 days from the receipt of your message, if the Supervisor got it or may have got it. When you remove the chat link, this ends sooner.
- A file from your Supervisor stays until the factory sent it or could not send it.
- The factory deletes unneeded files each hour. It never deletes a file in its first hour.
- Every agent that runs as the Supervisor's user can read the files. When the agents and the controller are one user, such an agent can also replace them. Root on the host can read them.

The text also exists in places that the 30 days do not reach. A file that the Supervisor opened can exist there too:

- **The Supervisor's terminal and its scrollback.** Admins, and Directors of every team the Supervisor serves, can watch it.
- **The harness's own session files**, under the shared agent account. The web app's Sessions pages leave Supervisor sessions out. Root on the host can still read the files. Codex also keeps its own history files.
- **The company that runs the Supervisor's model.**
- **Backups of the database**, until you delete them.
- **Freed pages of the database file.** SQLite does not overwrite deleted text at once.
- **Slack.**

A Supervisor can still quote you in Mail or on GitHub. Its charter tells it not to. Never send a secret by chat, also not in an image or a file.

## Links

A link connects one chat to one Supervisor. It does not expire, and **signing out everywhere does not remove it**. Remove it on the Supervisor page. An admin can remove it too. When an admin removes a user, that user's links end too. See [remove a chat](/guide/connect-slack#remove-a-chat), also for a lost phone.

## Known limits

- Chat has no voice messages, and no files other than images, PDF and plain text. The web app does not show the files of the chat.
- When the team's repository is inside a hidden folder (a name that starts with a dot), the Supervisor can send images, but no PDF or text files. Keep the repository in a folder that is not hidden.
- A yes is refused after a lost connection or a restart of the controller since the request. A yes that the Supervisor has not claimed before a restart ends too. Answer the next request.
- A message that you send in the first 10 seconds after a connection to Slack begins is not delivered, because the clocks of Slack and the factory can differ. You get the notice that the factory was not connected.
- Slack can lose an event without a sign. If you get no answer and no notice, look at the terminal before you send the message again.
- The search for messages that never arrived runs only after a new connection. It does not look more than 24 hours back, in a thread that began before that time, or past 500 messages and 20 threads of a chat. When Slack refuses a part of a chat, or a limit stays, the notice says "At least". If the controller stops during the search, the notice can come after the next connection. After a restore of the database, the notice can also count messages that did arrive.
- With **Delayed Events** on in your Slack app, Slack can send a message hours later. The factory does not deliver it.
- A forwarded message that Slack does not mark looks typed.
- If you remove a chat in the last moment of a delivery, that message still arrives.
- A prompt that appears right after the last screen check could receive the text.
- A Supervisor that was started before v4.7, or a resumed conversation from before v4.7, has no chat until you start it fresh.
