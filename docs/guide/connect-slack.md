# Connect Slack

Connect Slack once for the factory. Then each person links their own chat with their Supervisor. To learn what chat does, read [Chat with your Supervisor](/features/supervisor-chat).

## Before you start

You need:

- an admin of the factory, for the two Slack tokens;
- a Slack workspace in which you may install an app;
- **tmux 3.7 or newer** on the factory's computer. `tmux -V` shows the installed version. Only chat needs this version. The terminal, Mail and everything else work with older versions;
- a Supervisor that you started on the **Supervisor** page, with Claude Code or Codex CLI. See the [Supervisor Guide](/guide/supervisor-guide). A Supervisor that runs outside the factory cannot use chat.

The factory connects out to Slack. You do not have to open a port, and Slack does not need the address of your factory.

## Create the Slack app (admin)

Each factory needs its own Slack app. With two factories in one workspace, give the two apps different names.

1. Copy [`docs/guide/slack-app-manifest.yaml`](https://github.com/albiexai/synth-city/blob/master/docs/guide/slack-app-manifest.yaml). Change the two names in it. The same file is `docs/guide/slack-app-manifest.yaml` in your checkout. Use that one while the release is not yet on `master`.
2. Open [api.slack.com/apps](https://api.slack.com/apps). Choose **Create New App**, then **From a manifest**. Choose the workspace. Select the **YAML** tab first, then paste the file. The page opens on the JSON tab, and it cannot switch YAML that you pasted there.
3. The manifest asks for `files:read` and `files:write`, for [images and files](/features/supervisor-chat#images-and-files). Under **Install App**, install the app to the workspace. Copy the **bot token**. It starts with `xoxb-`. You also find it under **OAuth & Permissions**, as **Bot User OAuth Token**.
4. Under **Basic Information**, in **App-Level Tokens**, generate a token with the scope `connections:write`. Copy it. It starts with `xapp-`. A manifest cannot ask for this scope.
5. On the factory's computer, add both tokens to `backend/.env`:

   ```text
   SLACK_APP_TOKEN=xapp-...
   SLACK_BOT_TOKEN=xoxb-...
   ```

   Keep them only in this file, and keep the file at mode `600`. Never `export` them in a shell or set them in a service unit. With one of them exported, Slack stays off.
6. Restart the controller.

Both tokens must come from the same app.

### If your app has no file permissions

An app that you installed without `files:read` and `files:write` must be installed again. Text works without them.

1. Open your app on [api.slack.com/apps](https://api.slack.com/apps). Under **App Manifest**, add the two lines `files:read` and `files:write` below `bot`. Save.
2. Under **Install App**, install the app to the workspace again.
3. Compare the bot token with `SLACK_BOT_TOKEN` in `backend/.env`. If it changed, put the new one there and restart the controller.

Your chat links stay.

### If your app cannot show the eyes

An app that you installed without `reactions:write` shows no [eyes on your messages](#the-eyes-on-your-message). Everything else works without it.

1. Open your app on [api.slack.com/apps](https://api.slack.com/apps). Under **App Manifest**, add the line `reactions:write` below `bot`. Save.
2. Under **Install App**, install the app to the workspace again.
3. Open **OAuth & Permissions**. Check that `reactions:write` is in the list of the bot token's scopes. Then compare the bot token on this page with `SLACK_BOT_TOKEN` in `backend/.env`. If they differ, put the one from this page there.
4. Restart the controller, also when the token is the same. After Slack refuses the eyes once, the factory does not try again until the next start.

Your chat links stay.

## Check the connection

Open **Installation → Checks** and look at the **Channels** card. The [Slack check](/guide/installation-health#chat-channel-checks-card-channels) says `Slack is connected`.

- The check can show the code `app_not_confirmed` until your first message. This is not an error.
- With tokens of two different apps, messages can fail without a clear reason at first. After the first message of an owner, the check says that the two tokens belong to different apps. Put the two tokens of one app in `backend/.env`, and restart the controller.

## Link your chat

Each person does this for their own chat.

1. Open **Supervisor** in the factory. In the **Chat** section, select **Link a chat**.
2. Choose the **Chat app**.
3. Read the warnings in the dialog. Then select **Show the code**. If you have more than one Supervisor, the dialog now asks you to choose one. Each choice shows the teams that it serves. Choose the Supervisor for this chat, and select **Show the code** again. The code starts with `link-`. It works once, for 10 minutes.
4. The code goes into Slack, not into the factory's page. Open your workspace in Slack. Find the factory's app under **Apps** on the left, or search for the name that you gave it. Open its **Messages** tab.
5. Send the code alone, as a new message. A forwarded or edited message does not work.
6. Slack confirms with `This chat is linked to your Supervisor.` The factory page also shows that the chat is linked.

Never send a code in a channel, and do not give it to another person. The person who sends it can write to your Supervisor.

If nothing happens, make a new code. A code works only while Slack is connected. You can make 10 codes in an hour.

If the page says **Chat needs a fresh start**, select **Start fresh**. A Supervisor that was started before chat was available has no chat until you do this.

## Send the first message

Write an ordinary message in the same Slack chat, for example `What is the team doing?` The Supervisor answers there.
Codex can read new messages while it works, so it may answer a short question before an earlier, longer one.

- Send typed text, [images, PDF and plain text files](/features/supervisor-chat#images-and-files), alone or together. Other files, voice messages and reactions are not delivered. You get a notice.
- A plain answer in a thread is delivered as text. The Supervisor's reply comes in the main chat. If you also select **Also send to …**, you get a notice instead. A "yes" in a thread confirms a request only in the thread of that request.
- Slack runs a message that starts with `/` as a command of Slack. The Supervisor does not get it. A `/me` message gets a notice.

### The eyes on your message

The factory's app puts the reaction 👀 on your message when your Supervisor has it. It takes the eyes away when the first answer to that message has been sent to Slack. An answer can also be a report on the progress or a request to confirm something.

- The eyes say that the message was delivered. They do not say that the Supervisor works on it at this moment.
- When the eyes stay and no answer comes, the Supervisor may wait for a permission in its terminal. After about 30 seconds a [notice](/features/supervisor-chat#how-it-works) tells you.
- They are only a sign. If Slack does not accept them, your message and the answer arrive as always, and you get no notice.
- A message that waits or was not delivered gets no eyes. In most cases a notice says why, but some short waits are silent, for example while its files load. See [Message states](/features/supervisor-chat#message-states).
- The eyes can stay on an answered message, for example when the controller stops right after the answer was sent.

## Remove a chat

On the **Supervisor** page, select **Remove** next to the chat. Waiting messages and open requests of that chat end. The Supervisor keeps running.

**If you lose your phone,** sign in to the web app on another device and remove the chat. Also end the Slack session of the lost phone in your Slack account settings. A link does not expire, and signing out everywhere does not remove it. An admin can remove the chats of other users.

After you remove a chat, you can link it again with a new code.

## When it does not work

| What you see | What to do |
|---|---|
| The page says `Slack is not set up on this factory` | An admin adds the two tokens and restarts the controller |
| The page says that Slack is not connected right now | Look at the **Channels** card. Then make a new code |
| Your code gets no answer | Check that you sent it in the direct message of the right app, alone and as a new message. Make a new code |
| A notice says that chat needs tmux 3.7 or newer | Install it on the factory. Then stop the Supervisors, restart their tmux server, and start them again. A running tmux server keeps the old version |
| A notice says that the Slack app may not read or send files | [Add the permissions](#if-your-app-has-no-file-permissions) |
| Your messages get answers, but never the eyes | [Add the permission](#if-your-app-cannot-show-the-eyes) |
| A notice says to start the Supervisor fresh | Select **Start fresh** on the Supervisor page, then send your message again |

The [chat page](/features/supervisor-chat#message-states) tells you what each state and notice means.
