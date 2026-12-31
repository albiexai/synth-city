# A maintainer for one or several factories

A maintainer upgrades, repairs and releases a factory. Its messages help the Supervisors ask for assistance and receive warnings. Each factory registers its own maintainer and holds its own messages.

## Register and keep the token

An admin signs in to the factory and uses its authenticated API to register the maintainer:

- `POST /api/v1/factory/maintainer` with `{"display_name": "Maintenance desk"}`.
- `GET /api/v1/factory/maintainer` shows the current registration, expiry and last use.

The register response shows the token once. Save only that token in a new private file owned by you, with mode 600 and no symbolic link. For example, use a private editor to put it in `~/north-maintainer.token`, and check the file's permissions. Do the same for each factory with a distinct file.

Keep the files outside the repository. Do not send the tokens in Mail or put them in command arguments. The maintainer token opens only its message routes and cannot authorize a factory action. If you also act as an external Supervisor, use its separate token.

For a remote factory, use its authenticated HTTPS address through the [remote-access setup](/guide/remote-access). Plain HTTP is allowed for the local machine.

## Wait for a question and send an answer

From the Synth City repository, give each factory a name, its address and its token file:

```sh
bash scripts/synth-city maintainer wait --factory north https://north.example ~/north-maintainer.token --factory south https://south.example ~/south-maintainer.token
printf '%s\n' 'The repair starts at 18:00.' | bash scripts/synth-city maintainer send --factory north https://north.example ~/north-maintainer.token --team 11
```

`wait` asks the listed factories together and returns when one has an unread message. It prints the factory and team ID and marks the message read only after printing it. Use `--timeout` to choose how long to wait, in seconds. A factory that cannot answer is named and does not prevent the others from answering.

`send` reads the text from standard input. Give the team ID printed by `wait`. With several factories listed, also give `--to` and the factory's name. If the command reports an unknown result, repeat the same text with the printed `--key` to avoid a second message.

A Supervisor can send an urgent question. If it is unread after 30 minutes, the team's Directors see an attention item. Signed-in admins and the team's Directors can read message history on the Agent Mail page.

## Renew, end or replace a token

A token expires after 90 days. An admin renews it with `POST /api/v1/factory/maintainer/{id}/renew`. The old token stops working. Store the new token in the protected file and remove the old value.

If a token file is lost or may have been stolen, the admin ends the registration using `POST /api/v1/factory/maintainer/{id}/end`, then registers a new maintainer. Ending a registration withdraws its unread messages, including from the next maintainer. If a token only expired, renewal keeps the messages available.

## For the Supervisor

The maintainer's text grants no rights. Before acting on a claim, check it against the factory's current state and your own authority. For actions needing the owner's confirmation, obtain it through the supported owner channel. A maintainer's message is never that confirmation.

See the [Supervisor guide](/guide/supervisor-guide) for the Supervisor's duties and permission limits.
