# Run a factory on a server and reach it over your private network

You can run Albiex Synth City on a server you control and reach it from your laptop or phone over your private network, with GitHub sign-in turned on.

## When to choose this setup

Run a factory on a server behind your private network when:

- you want the factory to stay on while your laptop sleeps;
- several Directors share one factory with their own GitHub accounts and team assignments;
- you want to use the `synth` terminal client or the Android app away from the host.

## What stays the same

Running on your own server keeps the same trust model as a local install:

- **Self-hosted.** The backend, SQLite database, repositories, agent CLIs and `tmux` sessions run on the server you control.
- **Your own agent subscriptions.** Each harness runs under the logins already configured on that host.
- **No Albiex cloud relay.** Every client — browser, `synth` and Android — talks directly to your controller over your private network. Code, prompts and factory data never leave infrastructure you control.
- **Same host isolation choices.** A single-user install shares one OS UID between the controller and agent panes. A two-user install separates the controller user from the agent user to isolate `backend/.env` and controller state. See [Security model — Deployment boundary](/guide/security#deployment-boundary).

## Set up the server

### 1. Keep the backend bound to loopback

Install Synth City natively on the server where your repositories, agent CLIs and `tmux` sessions live. See [Installation](/guide/installation).

Build the frontend so the backend serves both the web UI (`frontend/dist`) and `/api/v1` from one loopback address:

```bash
./scripts/build.sh
```

Run the backend bound to `127.0.0.1` (default port `8000`):

```bash
cd backend && source venv/bin/activate
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Keep `HOST=127.0.0.1` (the default in `backend/app/config.py`). Keeping the controller on loopback satisfies the `network.loopback_only` installation check and avoids exposing the backend directly on a network interface.

### 2. Put HTTPS in front of it on your private network

Terminate HTTPS in front of `http://127.0.0.1:8000` with a reverse proxy on a private network, using a valid TLS certificate for that private hostname. Configure the proxy to:

- preserve the incoming `Host` header (live terminal WebSockets and attachment endpoints check that the browser `Origin` matches the request `Host` header);
- send the visitor's original address in `X-Forwarded-For`. The link sign-in is only for a [local request](/guide/security#local-requests). A proxy on the factory's computer that adds no such header can make a visitor from elsewhere look local;
- forward WebSocket upgrades for live sessions and Supervisor terminals.

As one example, on a Tailscale tailnet you can expose the local controller over HTTPS inside your tailnet with `tailscale serve`:

```bash
tailscale serve --bg http://127.0.0.1:8000
```

This serves the factory at a private HTTPS address such as `https://factory.example-tailnet.ts.net` with a valid certificate for that hostname, while the backend stays bound to `127.0.0.1:8000`. Any other reverse proxy on a private network works the same way as long as clients trust its TLS certificate.

To check this by hand, look at the forwarding settings of the proxy: it must keep the public `Host` and send the original address in `X-Forwarded-For`. To see that the address arrives, run this on another computer:

```bash
curl https://<your address>/proxy-check
```

The page does not have to exist. Then look for `GET /proxy-check` in the backend's log. With a correct proxy, the line shows the address that the request came from. If it shows `127.0.0.1` or `::1`, the proxy does not send the original address: set `X-Forwarded-For` in the proxy.

The installation check `signin.local_not_public` also looks at the public address. It warns when it sees that visitors look local. **With a correct proxy it still says "unknown". This is expected:** its one request cannot show whether the proxy sends the original address.

### 3. Register a GitHub OAuth App

Create a GitHub OAuth App for the factory:

1. Set the **Homepage URL** to your factory's HTTPS address, for example `https://factory.example-tailnet.ts.net`.
2. Set the **Authorization callback URL** to `<SYNTH_CITY_PUBLIC_URL>/auth/callback`, for example `https://factory.example-tailnet.ts.net/auth/callback`.
3. If you want people to sign in from the `synth` terminal client or the Android app, select **Enable Device Flow** in the OAuth App settings.
4. Copy the Client ID and generate a Client Secret.

### 4. Turn on GitHub sign-in in `backend/.env`

Every person signs in. A person on another computer signs in with GitHub. GitHub sign-in is offered when these three settings are set:

- `GITHUB_OAUTH_CLIENT_ID` — Client ID of your GitHub OAuth App
- `GITHUB_OAUTH_CLIENT_SECRET` — Client secret of your GitHub OAuth App
- `SYNTH_CITY_PUBLIC_URL` — your factory's HTTPS base URL (no query string or fragment)

Add `GITHUB_DEVICE_FLOW_ENABLED=true` as well so `synth` and the Android app can sign in with the GitHub device flow:

```bash
SYNTH_CITY_PUBLIC_URL=https://factory.example-tailnet.ts.net
GITHUB_OAUTH_CLIENT_ID=<oauth-client-id>
GITHUB_OAUTH_CLIENT_SECRET=<oauth-client-secret>
GITHUB_DEVICE_FLOW_ENABLED=true
```

The emergency key (`OPERATOR_TOKEN`) is optional. To have one for a GitHub outage, add a 32-byte secret (`openssl rand -hex 32`).

Lock down the file and restart the controller:

```bash
chmod 600 backend/.env
```

Optionally set `SYNTH_CITY_INSTANCE_NAME` so the header displays a clear name for this server. Set it in the backend process environment (for example the service unit), not in `backend/.env`: the settings loader rejects keys it does not know, and the controller will not start. See [Environment variables and configuration — Instance identity](/reference/environment-variables#instance-identity). For the sign-in settings, see [GitHub sign-in and user sessions](/reference/environment-variables#github-sign-in-and-user-sessions).

### 5. Verify health and claim the first admin

1. Run `bash scripts/synth-city doctor` on the server (or open **Installation** once signed in) and check that:
   - `network.loopback_only` passes;
   - `secrets.env_credentials` passes;
   - `signin.configured` reports that GitHub sign-in is available.
2. [Claim the first admin](/guide/users-and-team-directors#roles-and-the-first-admin): link your GitHub login to the bootstrap admin. To sign in for this, open a [link from the server](/guide/users-and-team-directors#from-the-factory-s-own-computer) through an SSH tunnel, or choose **Use the emergency key** at `https://factory.example-tailnet.ts.net`.
3. Add other users on **Users** and assign them as Directors on the teams they should manage. See [Users and team Directors](/guide/users-and-team-directors).

## Connect your clients

All three clients connect to the same private HTTPS address (`https://factory.example-tailnet.ts.net` in the examples below).

### Web browser

Open `https://factory.example-tailnet.ts.net` and choose **Sign in with GitHub**. Finish the sign-in in the same tab that started it. Synth City keeps the session in that tab's `sessionStorage` without a cookie (12 hours idle and 7 days absolute by default; configurable with `USER_SESSION_IDLE_MINUTES` and `USER_SESSION_MAX_HOURS`).

### Terminal client (`synth`)

Run `synth` against the factory's HTTPS address and sign in with the GitHub device flow:

```bash
synth --server https://factory.example-tailnet.ts.net sign in
```

You can also add the factory inside the TUI and press `I` on the workboard. Open the verification URL in your browser, enter the displayed code and approve with an admitted GitHub account.

`synth` saves one session per factory in `~/.config/synth/sessions.json` (`0600`) and does not send `SYNTH_CITY_OPERATOR_TOKEN` to a v4.7 controller. Device sessions are capped at 24 hours. Use `synth sign out` (or `O`) to sign out. See [Client previews — Go TUI and CLI](/features/clients#go-tui-and-cli-clients-synth).

### Android app

The Android app requires v4.6 or later, HTTPS with a valid certificate, GitHub sign-in, and `GITHUB_DEVICE_FLOW_ENABLED=true`.

1. As an admin in the browser, open **Installation → Settings in force**. When the device flow is on and `SYNTH_CITY_PUBLIC_URL` is a plain HTTPS address, the page shows a **Connect a phone** QR code and matching text. The code holds only the factory URL and factory ID, with no secret.
2. On your phone, open the Synth City app and choose **Factories → Add factory**.
3. Tap **Scan QR code** (or type `https://factory.example-tailnet.ts.net` and tap **Check address**), check the full address on **Add this factory?**, and tap **Add**.
4. Tap **Sign in**, open `https://github.com/login/device`, enter the code shown on your phone and approve with an admitted GitHub account.

The app keeps one mobile session per factory. It is read-only unless you choose **Allow control** at sign-in, which lets it start, stop, restart and type to your own Supervisor. The session is encrypted with the Android Keystore on an unlocked Android 9+ device (30 days absolute and 7 days idle by default; configurable with `MOBILE_SESSION_MAX_HOURS` and `MOBILE_SESSION_IDLE_MINUTES`). See [Security model — Managed Supervisors and phone sessions](/guide/security#managed-supervisors-and-phone-sessions) and [Client previews](/features/clients).

To write to your Supervisor in Slack from your phone, you need no remote access: the factory connects out to Slack. See [Connect Slack](/guide/connect-slack).

## What not to do

- **Never expose the factory on the public internet.** Every person signs in, but keep the controller behind a private network and keep the HTTPS endpoint on that network.
- **Never put tokens in the shell environment of the factory user.** Keep `OPERATOR_TOKEN`, `GITHUB_TOKEN`, `GITHUB_OAUTH_CLIENT_SECRET`, `SLACK_APP_TOKEN` and `SLACK_BOT_TOKEN` in `backend/.env` (`chmod 600`), not exported in shell profiles, service environments or `tmux`. Process environment variables override `backend/.env` (an exported Slack token turns Slack off instead), and the required `secrets.env_credentials` check flags `OPERATOR_TOKEN`, `GITHUB_TOKEN`, `GH_TOKEN`, `GITHUB_OAUTH_CLIENT_SECRET` and the two Slack tokens (or values matching configured secrets) found in the controller or `tmux` environments.
- **Never share `OPERATOR_TOKEN` as a daily login.** It is the emergency key, with bootstrap admin and all-team Director authority. Keep it for claiming or undoing the bootstrap admin and for GitHub outages; every action taken with it is audited as emergency-key use.

## Related guides

- [Installation](/guide/installation)
- [Security model](/guide/security)
- [Users and team Directors](/guide/users-and-team-directors)
- [Installation health](/guide/installation-health)
- [Client previews (TUI and Android)](/features/clients)
- [Environment variables and configuration](/reference/environment-variables)
