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

## Message shapes and the receiver (#3554)

`results.jsonl` records the `shape` of each message, also a dropped one: the kinds, the stated type and size, the marks, and `quoted_ours`. It holds no text, name, key or account.

The receiver stands where the factory will stand. It stores and syncs the id and kind of each accepted message in `received.jsonl`, and refuses a repeat.

| Step | Command or action |
|---|---|
| Kinds | From the phone send a photo, a screenshot, an HD photo, a picture as a document, three pictures with one caption, a GIF and a view-once photo. |
| Replies | Reply to a message of the program, then to a message of your own. Read `quoted_ours`. |
| Changes | Edit a caption. Delete a picture. |
| Lost answer | `go run . -lose-answer 1` Send a numbered message. See if it arrives again and is `refused_repeat`. |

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
2. Write in five other chats and one group. Each must be `dropped` in the results.
3. With the phone locked, record whether a reply shows a notification.
4. Keep the phone offline for 3 days, or longer. Record whether the link ends.

## Unlink

`-unlink` needs a linked session. It is refused in a folder without one.

    go run . -unlink
    go run . -unlink -state ~/.local/state/synth-whatsapp-spike-own
    go run . -unlink -state ~/.local/state/synth-whatsapp-spike-buffer

## The event buffer: a separate experiment

The buffer is off by default. When it is on, the session file holds decrypted message text until the handler succeeds.

Turn it on only with test accounts and numbered messages. Use its own folder:

    go run . -event-buffer -state ~/.local/state/synth-whatsapp-spike-buffer -kill in-handler

Send a numbered message from the phone. Then run the same command without `-kill`.

The program refuses `-event-buffer` with `-own`.

## Dependencies

| Module | Version | Licence |
|---|---|---|
| `go.mau.fi/whatsmeow` | `v0.0.0-20261222190848-64f7de68a738` | MPL-2.0 |
| `go.mau.fi/libsignal` | `v0.2.3` | **GPL-3.0** |
| `modernc.org/sqlite` | `v1.64.0` | BSD-3-Clause |
| `github.com/mdp/qrterminal/v3` | `v3.2.1` | MIT |

`whatsmeow` requires `libsignal`. `go.sum` pins every module. This spike is its own Go module, and it is not released.
