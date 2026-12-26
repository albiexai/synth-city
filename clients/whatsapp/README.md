# synth-whatsapp

The WhatsApp connector of Albiex Synth City. It is not ready for use: it does not
connect to WhatsApp or to a factory yet.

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
| `setup`, `status`, `unlink` | Say that they are not available yet. |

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
the cause, then start it again. Without a link the cause is that `setup` has not
run; `setup` is not available yet.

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
