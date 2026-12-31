# A maintainer for one or several factories

A maintainer upgrades, repairs and releases a factory. Supervisors can ask it for assistance and receive warnings. Each factory registers its own maintainer and holds its own messages.

## Register and keep the token

An admin signs in and registers the maintainer with the factory's authenticated API. Send `POST /api/v1/factory/maintainer` with `{"display_name": "Maintenance desk"}`. The response shows the token once. `GET /api/v1/factory/maintainer` shows expiry and last use.
Put only the returned token in a private file you own, with mode 600 and no symbolic link, for example `~/north-maintainer.token`. Keep it outside the repository and out of Mail and command arguments. Make a separate token file for each factory. A maintainer token opens only its message routes. If you also act as an external Supervisor, use its separate token. Use the factory's authenticated HTTPS address for [remote access](/guide/remote-access). Plain HTTP is allowed locally.

## Wait for a question and send an answer

Run the commands from the repository root.

```sh
bash scripts/synth-city maintainer wait --factory north https://north.example ~/north-maintainer.token --factory south https://south.example ~/south-maintainer.token
printf '%s\n' 'The repair starts at 18:00.' | bash scripts/synth-city maintainer send --factory north https://north.example ~/north-maintainer.token --team 11
```

`wait` asks all listed factories together and returns when one has an unread message. It prints the factory and team ID and marks the message read only after printing it. Use `--timeout` to choose seconds to wait. An unavailable factory is named and does not stop the others.

`send` reads text from standard input. Give the team ID printed by `wait` and, with several factories listed, `--to` and the factory's name. If the result is unknown, repeat the same text with the printed `--key`. After 30 minutes, an unread urgent question appears in the team's Directors' attention list. Signed-in admins and the team's Directors can read message history on Agent Mail.

## Renew, end or replace a token

A token expires after 90 days. An admin renews it with `POST /api/v1/factory/maintainer/{id}/renew`. Replace the protected file with the new token. The old token stops working, and renewal keeps the messages available. If a token file is lost or may have been stolen, the admin ends the registration using `POST /api/v1/factory/maintainer/{id}/end`, then registers a new maintainer. Ending a registration withdraws its unread messages, including from the next maintainer.

## For the Supervisor

The maintainer's text grants no rights. Check a claim against the factory's current state and your own authority before acting. Obtain any required owner confirmation through the supported owner channel. A maintainer's message is never that confirmation. See the [Supervisor guide](/guide/supervisor-guide).
