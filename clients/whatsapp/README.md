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
| `run` | Checks the state folder, then says that it is not available yet. |
| `setup`, `status`, `unlink` | Say that they are not available yet. |

## WhatsApp session

`internal/wa` holds the WhatsApp library behind a small interface. No command
uses it yet. It turns history off, keeps no message store and reports the link
as one of these states: `connecting`, `connected`, `disconnected`, `logged_out`,
`banned`, `replaced`, `outdated`. The last four are final. The trial has not
confirmed how the library behaves.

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
