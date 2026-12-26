# synth-whatsapp

The WhatsApp connector of Albiex Synth City. It is not ready for use: it passes
no message yet, and no trial has confirmed it with WhatsApp.

## Licence

This folder is a separate program under the GNU General Public License 3.0; see
[LICENSE](LICENSE). The rest of the repository is under the MIT License. The
connector talks to the factory only through the HTTP API. No other part of Albiex
Synth City imports, links or bundles it.

## Commands

| Command | Today |
|---|---|
| `version` | Prints the version. |
| `run` | Holds the WhatsApp session connected until SIGINT or SIGTERM. It passes no message yet. |
| `setup` | Links the connector to Synth City and to WhatsApp by QR code. |
| `token` | Saves a new connector token and keeps the WhatsApp link. |
| `unlink` | Removes the device at WhatsApp, then deletes the files. |
| `status` | Says that it is not available yet. |

## Setup

Stop the service first: `setup` and `run` cannot use the state folder together.
Run `setup` in a terminal. It asks for the address of Synth City and for the
connector token, which it does not show. When Synth City is set to your own
number, read the warning and type `yes`. Then scan the QR code in WhatsApp under
Linked devices.

`setup` saves the address and the number mode in `config.json`, the token in
`token` and the link in `session.db`. It does nothing when a link exists.

## New token

When an admin replaces the token in Synth City, the old one stops at once. Stop
the service, run `token` in a terminal, type the new token at the hidden prompt
and start the service. The link and the number mode stay. `token` does not ask
Synth City about the new token.

## Unlink

Stop the service first. `unlink` connects to WhatsApp and removes this device.
It deletes the files only after WhatsApp has confirmed that in the same run.
Every other result keeps them and says what to do.

`unlink --local-only` does not ask WhatsApp. It deletes the files, and the phone
can still show the linked device. If it is under "Linked devices", remove it
there.

`unlink` deletes `config.json`, `token`, `token.new`, `session.db`,
`connector.db` and their journal files. Other files and the lock file stay.

## WhatsApp session

`internal/wa` holds the WhatsApp library behind a small interface. `run` uses
it. It turns history off, keeps no message store and reports the link
as one of these states: `connecting`, `connected`, `disconnected`, `logged_out`,
`banned`, `replaced`, `outdated`. The last four are final. The trial has not
confirmed how the library behaves.

`run` takes the lock of the state folder, so a second `run` is refused. After a
lost connection it tries again after 1, 2, 5, 15, 30, 60 and then 300 seconds,
with up to a fifth more. A connection that lasts 60 seconds starts the waits
again. A sign-in that is not finished 60 seconds after its attempt began is
closed. The dial is part of those 60 seconds, and a dial that gets no answer
ends after 30 seconds.

In a final state, and without a link, `run` stays up without a connection. So
the service manager does not start it again and again. Stop the service, correct
the cause, then start it again. Without a link, run `setup`.

## State folder

The folder is `$STATE_DIRECTORY`, else `$XDG_STATE_HOME/synth-whatsapp`, else
`~/.local/state/synth-whatsapp`. It must have mode 0700, and its files mode 0600
or narrower. The connector refuses a folder or a file that is open to other
users, belongs to another user or is a symbolic link.

## Build and test

```bash
make build   # dist/synth-whatsapp
make test
```
