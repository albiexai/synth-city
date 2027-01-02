# Spike SI-SP2: agents with sign-in on and nobody signed in

Question: when sign-in is on, do relaunched agents of each harness get Agent Mail? And does the Mail process of
Copilot CLI get the team context (#2583)?

Date: 2026-12-24. Controller: `release/v4.7` at `fbeef4ac`, with no product change.

## Short answer

- **Six of the seven harnesses registered** in the first trial, after the relaunch with sign-in on: HTTP 200, with the correct team slot.
  They are Claude Code, Copilot CLI, OpenCode 2, Pi, Muse Code and oh-my-pi (trial only).
- **Codex registered too**, in the second trial of 2026-12-26 with its own login. In the first trial it stopped at its
  sign-in screen, and only a stand-in with its settings registered.
- **Copilot CLI 1.0.129 needs no change.** Its Mail process inherits the environment of the pane, with
  `SYNTH_CITY_TEAM_PRESET_ID` and `SYNTH_CITY_TEAM_SLOT_ID`. SI-A17 is not necessary for this version.
- No harness answered 401, `bind_pending` or `bind_unverifiable` at its start in a team slot.
- **One item from dispatch to merge passed with Codex and with Claude Code**, on v4.7 with required sign-in and nobody
  signed in. Claude Code ran without an operator key and needed one wake by hand (#3192). For Codex, the key was in the
  settings for less than a minute during the item. Its pull request, review and merge came after the removal.
  See "The full cycle".

## Results

All rows are for the relaunch with sign-in **on**. The words have these meanings:

- **harness**: the harness itself did it. The request log of the controller shows it.
- **direct**: the harness started the Mail process, and the trial sent the tool call to that same process on its stdio.
  For a hook, the trial ran the installed command below the pane, with the environment of the harness.
- **stand-in**: a small program ran in place of the harness.

| Harness | Version | Registration | Send and inbox read | Hooks | Result |
| --- | --- | --- | --- | --- | --- |
| Claude Code | 2.1.358 | 200, team slot (harness) | OK (direct) | SessionStart, UserPromptSubmit, SessionEnd (harness); PreToolUse, PostToolUse (direct) | **Pass**, with real turns in the second trial |
| Codex | 0.180.0 | 200, team slot (harness, second trial) | OK (harness, second trial) | SessionStart, UserPromptSubmit installed; not checked one by one | **Pass** |
| Copilot CLI | 1.0.129 | 200, team slot (harness) | OK (direct) | All five (direct). None seen from the harness before a login | **Pass**. A real turn needs a login |
| OpenCode 2 | 2.6.7 | 200, team slot (harness) | OK (harness, stub model) | `session.context`, `tool.execute.after` (harness). Others: see below | **Pass** |
| Pi | 0.87.1 | 200, team slot (harness) | OK (direct) | It has no Mail hooks. Its extension called `whoami` and closed the session: 200 (harness) | **Pass**. A real turn needs a login |
| Pi | 1.11.0 | Launch blocked: `agent_mail_not_configured` | - | - | **Blocked by our version check**, with sign-in on or off |
| Muse Code | 1.5.4 | 200, team slot (harness) | OK (direct) | SessionStart, UserPromptSubmit (direct) | **Pass**. A real turn needs a login |
| oh-my-pi | 19.4.4 | 200, team slot (harness) | OK (harness, stub model) | It has no Mail hooks. Session close: 200 (harness) | **Trial only: pass** |

The versions installed on the computer were the same, with two exceptions. Pi was 1.11.0 and oh-my-pi was 19.8.12.
The product accepts only Pi 0.87.1 and oh-my-pi 19.4.4, so the trial used private copies of those.

With sign-in off, each harness gave the same registration result as in the table.

We also ran Claude Code and Copilot CLI with `SIGNIN_REQUIRED=true` in place of the five settings. The results were
the same.

## Copilot CLI and #2583

The Mail entry of Copilot sets only `SYNTH_CITY_URL` and `SYNTH_CITY_PROVIDER`, as the issue says.
`spawn_session` adds nothing for Copilot. The Mail process has the team context for a different reason: Copilot gives
its full environment to a local MCP server.

| Copilot started in | `SYNTH_CITY_TEAM_PRESET_ID` | `SYNTH_CITY_TEAM_SLOT_ID` | Registration, sign-in on |
| --- | --- | --- | --- |
| A team slot | `1` | `1` | 200, team slot 1 |
| A pane outside the team | missing | missing | 409 `bind_unverifiable` |

The second row is the control. It shows that the 200 depends on these two variables, and that an agent outside a team
is still refused.

How Copilot 1.0.129 expands a value in the `env` part of an MCP entry:

| Written value | Variable is set | Variable is empty | Variable is missing |
| --- | --- | --- | --- |
| `${NAME:-}` | its value | empty | empty |
| `${NAME:-word}` | not tested | empty | `word` |
| `${NAME}` | its value | empty | the text `${NAME}` stays as it is |
| `$NAME` | its value | not tested | not tested |

- A shell gives `word` for an empty variable. Copilot gives an empty value.
- An entry `NAME=${NAME:-}` with the same name on both sides works. It keeps the value, and a missing one becomes empty.
  The shim ignores an empty value. If a later Copilot version stops the inheritance, SI-A17 can use this form.
- Do not use `${NAME}` without `:-`. Outside a team, the shim would get the text and not a number.

**Conclusion:** close #2583 with this evidence and skip SI-A17. The inheritance was measured in one version, and we
did not find a promise of it. Do the check again when the Copilot version changes. `env_probe.py` is for that check.

## The same question for the other harnesses

| Harness | How the Mail process gets the team context | Evidence |
| --- | --- | --- |
| Claude Code, OpenCode 2 | It inherits the environment | Measured |
| Pi, oh-my-pi | The Synth City extension passes it | Measured |
| Muse Code | From `SYNTH_CITY_MAIL_TEAM_*`. Empty with sign-in off, set with sign-in on | Measured |
| Codex | From `env_vars`, which `spawn_session` adds only with sign-in on | The real CLI reads the setting. In the second trial it registered with its team slot. Nobody read the variables of the process |

With sign-in off, Muse and the Codex stand-in registered without team context. The controller found the slot from the
pane. With sign-in on this is not sufficient, so a team that started before the switch needs the relaunch.

## Hooks

- With sign-in on, a hook gets Mail content only after the Mail process of that pane is registered. Before that, the
  answer is only "Check your Albiex Synth City inbox." The first SessionStart of Claude Code always came too early, so
  it got the reminder. Later calls got the real content. With sign-in off, these hooks got only the reminder.
- A wake also worked: after the direct send, the controller typed its text in the Claude Code pane, and the prompt
  hook of Claude Code answered with the unread count.
- The Copilot hooks answer correctly when they are called. We did not see Copilot call one. Its folder-trust question
  was answered in one run, and it then refused the prompt because there was no login. The question did not stop the
  Mail process.
- OpenCode: we saw no request from `session.created` or `session.execution.succeeded`, with sign-in on or off. This is
  not a sign-in problem, but someone must look at it. Questions and permission requests were not triggered.
- Not tested: a refusal from the PreToolUse guard for an unread stop message. We saw only `allow`.

## Differences from the issue text

- The issue says that the shim retries `bind_pending`. In the source, only Pi and oh-my-pi do this. The other shims
  try once. They try again at the next Mail tool call, or after 300 seconds (`_ensure_registered`, `_heartbeat_once`).
  We read this in the source. We did not see a `bind_pending` answer in a run.
- In one OpenCode run, the last registration got 401 `session_token_stale`. A tool call ran while the trial closed the
  pane. A second run with more time did not show it. We think that the closed pane was the cause, but did not prove it.

## How the trial ran

One run took about one minute. Some harnesses had more than one run. Each run did this:

1. Start the controller with sign-in off. Install Mail with the normal install route. Create a team with one slot.
2. Launch through the normal launch route. Send, read the inbox, run the hooks. Close the pane.
3. Start the controller again on the same database and HOME, with sign-in on and nobody signed in.
4. Launch the same team again and repeat the checks. Then stop everything.

Isolation:

- Each run had its own user, PID, mount and network namespaces, and only a loopback network. It could not reach the
  internet, another controller, another tmux server, or a process outside.
- The real home folder was not visible, except for the harness programs, read-only. No login could be read.
- HOME, database, tmux socket, Python environment and package caches were private.
- `TEST_INSTANCE=1` was set. It turns off dispatch, GitHub and `cleanup_orphaned_relays()`. The PID namespace also
  prevents that function from reaching another process.
- Sign-in used invented values: `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET`, `OPERATOR_TOKEN` and
  `SYNTH_CITY_PUBLIC_URL`, with `MAIL_CAPABILITY_TOKENS_REQUIRED=true`. `/auth/status` answered
  `signin_enabled: true`.

Limits of the method:

- **The launch used the placeholder Director key**, because the launch route needs an authority. The agents did not
  have this key. A launch without a key was not tested.
- A wrapper wrote Mail requests to a log, without tokens. A small start-up file in the Python environment recorded
  the variables of the shim and let the trial send calls on its stdio. The product files were not changed.
- In the direct checks the agent sent the message to itself. A message between two agents was not tested.
- Claude Code got "first run finished" and a theme in its private settings. Without them it stops at the first-run
  screens. This is not a login.
- OpenCode and oh-my-pi used the loopback stub model of `scripts/runtime-kit`. The stub chose the tool calls, not a real
  model. For OpenCode, the trial also pressed Enter, because in one run the first prompt stayed in the input line.
- Muse Code ran from its program file and not from its launcher script, because the launcher updates itself. Muse
  tried to start its own device sign-in. The closed network stopped it.
- The Codex stand-in asked the real `codex mcp get` for the entry, with the `--config` arguments of the real launch.
  It then started the shim with a short base environment, `env` and `env_vars`. That base list is our assumption about
  Codex.

## The full cycle

Second trial, 2026-12-26. Controller: `release/v4.7` at `bd841a5a`. It ran as a new OS user, with its own home, port and
tmux server, on a harmless copy of a v4.6.1 database. Its GitHub credential could reach only a sandbox repository.
The team had a Leader, two builders and a reviewer. Merging was automatic, after the reviewer's acceptance and green checks.

1. On v4.6.1 with sign-in off, each builder took one small issue from dispatch to merge.
2. The team was stopped, `upgrade-check` gave exit code 0, and v4.7 started with `SIGNIN_REQUIRED=true`.
3. The agents were launched again with the operator key. Then the key was removed from the settings and the controller
   was restarted, with the agents still running. The database had no live user session.
4. Each builder got a new issue.

| Harness | Version | Dispatch to merge | Result |
| --- | --- | --- | --- |
| Codex | 0.180.0 | Under 4 minutes | **Pass** |
| Claude Code | 2.1.358 | About 15 minutes, 12 of them lost to #3192 | **Pass, with one wake by hand** |

Limits, so that nobody reads more into this:

- **Claude Code needed one wake by hand.** The Leader approved the plan 17 seconds after the builder's last wake. A wake
  inside the 30-second cooldown is dropped (#3192). v4.6.1 has the same rule, so sign-in is not the cause.
- **Codex:** the agents were launched a second time during its item, because the trial set-up had removed their temporary
  folder. The key was in the settings for less than a minute for that launch. The pull request, the review and the merge
  came after its removal. The whole Claude Code item ran without a key.
- An earlier Claude Code item stopped because of that set-up fault. A new issue replaced it.
- The Leader and the reviewer ran in Claude Code. Copilot CLI, OpenCode 2, Pi and Muse Code did no full item: each needs
  its own account. For them the registration above is the result. The Director accepted this for the upgrade trial (#2650).

Also found: a slot whose first start stops at a question of the harness is later resumed with a session that does not
exist (#3187).

## Check Copilot again

`env_probe.py` is a very small MCP server. It writes the variables that it gets to a file. In a private HOME, add it
to `mcp-config.json` of Copilot:

```json
{"type": "local", "tools": ["*"], "command": "python3", "args": ["env_probe.py", "/path/to/result.json"],
 "env": {"P_SET": "${SP2_SET:-}", "P_EMPTY": "${SP2_EMPTY:-}", "P_MISSING": "${SP2_MISSING:-}"}}
```

Start Copilot with `SP2_SET=yes`, an empty `SP2_EMPTY`, and any `SYNTH_CITY_TEAM_SLOT_ID`. No login is necessary.
If the result file has `SYNTH_CITY_TEAM_SLOT_ID`, the inheritance is still there. If not, do SI-A17.
