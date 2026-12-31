# WhatsApp spike: the trial (CV-X2b)

A throwaway program that measures the WhatsApp library. W1 deletes it.

The commands without `-dry` connect to WhatsApp. Run them only for the trial.

## Rules

- Use test accounts for part A.
- For part B, get the agreement of the number's owner.
- Never put message text, a phone number, an account id or a QR code in the report, the repository or a log.
- Keep the state folder outside every repository. It holds the session and the chosen chat (`peer`). Do not copy them.
- Unlink at the end.
- A state folder keeps its `-own` setting. The program refuses the other one. `-unlink` works without `-own`.

## Dry run, without a phone

    go run . -dry -state /tmp/spike-dry -send 3 -every 0
    go run . -dry -state /tmp/spike-dry -send 3 -every 0 -lose-answer 1
    go run . -dry -state /tmp/spike-dry -files -every 0 -download-after 1s
    go run . -dry -state /tmp/spike-dry -send 1 -every 0 -kill before-store
    go run . -dry -state /tmp/spike-dry -files -every 0 -kill during-upload
    go run . -dry -state /tmp/spike-dry-own -own -own-store -send 3 -every 0
    go run . -dry -state /tmp/spike-dry-own -own -own-store -send 1 -every 0 -kill before-clear

With a buffer option, the dry run uses a session file in that folder. A stand-in replaces the decryption, so it proves nothing about a real message.

## Message shapes and the receiver (#3554)

`results.jsonl` records the `shape` of each message, also a dropped one: the kinds, the stated type and size, the marks, and `quoted_ours`. It holds no text, name, key or account.

The receiver stands where the factory will stand. It stores and syncs the id and kind of each accepted message in `received.jsonl`, and refuses a repeat.

| Step | Command or action |
|---|---|
| Kinds | From the phone send a photo, a screenshot, an HD photo, a picture as a document, three pictures with one caption, a GIF and a view-once photo. |
| Replies | Reply to a message of the program, then to a message of your own. Read `quoted_ours`. |
| Changes | Edit a caption. Delete a picture. |
| Lost answer | Needs a buffer: use the commands in "The buffer" below. Send a numbered message, stop, run again without `-lose-answer 1`, and read `receiver`. If it arrives again, it is `refused_repeat`. |

Without a buffer a second delivery cannot be decrypted and does not reach the program. Then `answer_lost` is its only record, and `received.jsonl` has it once.

## Kills, reconnect, warnings and repeats (#3599)

The library does not reconnect by itself and keeps no store of sent messages, as in the product. The program reconnects with the product's waits (1 second to 5 minutes), and records each attempt as `reconnect`. Only the restart that ends a new link has no wait.

| Step | Command or action | What to read |
|---|---|---|
| Kill before the store | `go run . -kill before-store` Send a numbered message. Run again without `-kill`. | Whether it arrives again. `received.jsonl` shows if the receiver has it. Without a buffer the same delivery cannot be decrypted again. |
| Kill during an upload | `go run . -files -kill during-upload`, then `go run .` | The file goes again with the same id. Record how many the phone shows. |
| Cut a send | Cut the network during `go run . -send 50`. | `send_interrupted`, then `sent`: the library repeated it by itself. `library_gave_up`: it did not. |
| Asked again | Send with `go run . -files`, stop the program, start it again. Record what the phone does. | `receipt` with `retry` and the file kind: the other side asks again. `repeat_started`: the library had a copy and begins to repeat. After a restart it has none. |

- A request and `repeat_started` are not delivery. Only a later `receipt` with `delivered` or `read` shows delivery.
- After a repeated request, record on the phone if the file arrives, and only once. The program cannot make a phone ask.
- At `during-upload`, half of the body was handed to the network layer. What the server got is not known.
- `library.json` counts the library's warnings and errors by their fixed format, without arguments.
- In an `-own` run, `another chat,` marks a line written while a message of another chat is handled, from its decryption on. Other lines, also from background work, have no mark.
- The library has two more loggers, and both are counted. Its second logger is counted by its fixed message. The Signal library's lines are counted as `signal` with the file and line, never the message.
- `error: Failed to clear buffered event plaintext` means that message text stays in the session file.

## Files and downloads (#3600)

The program downloads each received file of the chosen chat into an unlinked temporary file. It records only the result, the size and the time.

| Step | Command or action |
|---|---|
| Text files | From the phone send `.pdf`, `.txt`, `.md`, `.csv`, `.json` and `.log` files, with and without a caption. |
| Send | `go run . -files` sends a picture, a PDF and each text file. It sends the PDF twice with one id. Record what the phone shows. |
| Phone off | `go run . -download-after 2m` Send a file, then switch the phone off before the download. |
| One hour later | `go run . -download-after 1h` Send a file and keep the program running. |

A download is a step of its own: `-download-after` is not the two sends of step 6. `-max-download` sets the size limit (16 MiB). It also limits the library's other downloads.
A download that a stop ends is not tried again by the next run.

## Part A: a separate test number

The steps are those of the CV-X2b issue (#2724). The results go to `~/.local/state/synth-whatsapp-spike/results.jsonl`.
A run stays connected until Ctrl-C.

| Step | Command or action |
|---|---|
| 1. Link | `go run .` Scan the QR code. Record what the library downloads. Search the session file for the text of an old message. |
| 2. Exchange | `go run . -send 50` The other phone sends `spike-1` first. That chooses its chat. Then it sends `spike-2` to `spike-50`. |
| 3. Restarts | Stop and start during traffic, 10 times. Then run `go run . -send 1 -kill before-send`, then `go run .`, 5 times. Do the same with `-kill after-send`. |
| 4. Network | Cut the network for 5 seconds, 2 minutes and 30 minutes. Send messages meanwhile. |
| 5. Receipt | `go run . -kill in-handler` Send a numbered message from the phone. Run again without `-kill`. See if it arrives again. |
| 6. One id | `go run . -twice` Record whether the phone shows one message or two. |
| 7. Kinds | Send an image, a voice note, a reaction, a forwarded text, an edit and a deletion. Read `kind` in the results. |
| 8. Id forms | Read `id_form` in the results. The `peer` file holds both ids: look, but do not copy them. |
| 9. Unlink | Unlink the device on the phone. Record the event `LoggedOut`. Check that the state folder has no `peer` and no `peer.tmp`. |

After each kill, run once without `-kill`, with the same folder. That run sends each unfinished message again with the same id.

## Part B: an owner's own number

Use a second folder, so that the two links stay apart:

    go run . -own -state ~/.local/state/synth-whatsapp-spike-own -send 50

1. Repeat steps 2, 3 and 6 in the "message yourself" chat. Add `-own` and this `-state` folder to each command.
   Count the program's own messages that it reads as `input`. The number must be 0.
2. Write in five other chats and one group. The `not_accepted` numbers in `counts` must grow, and the results must not change.
3. With the phone locked, record whether a reply shows a notification.
4. Keep the phone offline for 3 days, or longer. Record whether the link ends.

## Unlink

`-unlink` needs a linked session. It is refused in a folder without one.

    go run . -unlink
    go run . -unlink -state ~/.local/state/synth-whatsapp-spike-own
    go run . -unlink -state ~/.local/state/synth-whatsapp-spike-buffer

## The buffer: three ways (#3598)

| Way | Option | For |
|---|---|---|
| Off | none | every account |
| Our own store | `-own -own-store` | an owner's own number |
| The library's buffer | `-event-buffer` | a test account only |

With a buffer, the session file holds decrypted message text until the handler succeeds. Our store holds only a message of the own account to itself. The library's buffer holds every message.

The library's buffer needs a folder that was marked before anything else was in it. The command asks you to type a fixed sentence:

    go run . -new-test-folder -state ~/.local/state/synth-whatsapp-spike-buffer
    go run . -event-buffer -state ~/.local/state/synth-whatsapp-spike-buffer -lose-answer 1

Use it only with numbered messages. For an own number, use `-own -own-store` and the folder of that number instead. In a second run of each, replace `-lose-answer 1` with `-kill in-handler`, and run again without it.

The mark does not prove that the account is a test account. The person who runs the trial is responsible for that. The program refuses `-event-buffer` with `-own`, and in a folder without the mark.

### Kill points

Each needs a buffer and fires at a numbered message that gets a row. Run the same command again without `-kill`. A message of protocol 3 reaches none of them.

| Option | The kill comes | After the restart, look for |
|---|---|---|
| `-kill before-commit` | before the decryption is committed | whether it arrives again and is `stored` |
| `-kill after-commit` | after the commit, before the receiver | `stored` |
| `-kill before-clear` | after the receiver, before the buffer is emptied | `refused_repeat` |

## Own number: what is accepted and stored

This applies to every `-own` run, with and without a buffer.

- Only a message that WhatsApp marks as sent by the own account to itself is accepted.
- Every other message is only counted. Nothing else is recorded about it. This includes each message in a group or a broadcast list, also one that names you as destination.
- The file `counts` has the deliveries by buffer mode and protocol version: `accepted`, `not_accepted`, and `no_destination`, which is the part without a destination.
- A message of protocol 3 is not accepted, also with our own store: the program cannot prove its destination to the filter. The trial must show if protocol 3 occurs for notes to yourself at all (`v3`).
- Contact names and chat settings are not stored. Message keys are stored for the own chat only.
- Ids and encryption state stay. Thus private and group messages of other chats can still be read with the session file.
- A run does not delete what an earlier version stored. Use a new folder.

## Dependencies

| Module | Version | Licence |
|---|---|---|
| `go.mau.fi/whatsmeow` | `v0.0.0-20261222190848-64f7de68a738` | MPL-2.0 |
| `go.mau.fi/libsignal` | `v0.2.3` | **GPL-3.0** |
| `modernc.org/sqlite` | `v1.64.0` | BSD-3-Clause |
| `github.com/mdp/qrterminal/v3` | `v3.2.1` | MIT |

`whatsmeow` requires `libsignal`. `go.sum` pins every module. This spike is its own Go module, and it is not released.
