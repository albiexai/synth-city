# Spike SI-SP1: local requests in five network set-ups (#2626)

What does the controller see, and can one rule tell a browser on the factory's computer
from any other? `app.py` stands in for the controller on port 8000. It reports the client
address, `Host`, `Origin`, `Referer`, `Sec-Fetch-Site`, the forwarding headers and the
verdict of a draft `is_local_request` (the four clauses of SI-A3). It imports nothing from
the product. `vite.spike.config.ts` is the product's Vite config plus a log of the address
Vite sees and three switches. Throwaway code: A3 and A13a write the real thing.

**Gate: still open.** The SSH tunnel is local, to the controller and to Vite. WSL with a
browser on Windows has not been run.

## Run it

Ports 8000 and 5173 must be free. From the repository root, after `scripts/install.sh`:

```bash
backend/venv/bin/uvicorn app:app --app-dir scripts/spikes/local-request --port 8000 --lifespan off

# second terminal, in frontend/
SPIKE_MARK_REMOTE=1 npx vite --configLoader runner \
  --config ../scripts/spikes/local-request/vite.spike.config.ts
```

Open `/api/spike` in a browser. The page sends a GET, a POST and a WebSocket and shows
what arrived. Both terminals print the same requests. `--configLoader runner` is needed
because the config file is outside `frontend/`.

## Results

| Case | Expected | Controller | Vite's `remoteAddress` |
|---|---|---|---|
| `dev.sh`'s two commands, browser on the same computer | local | local | loopback |
| WSL, browser on Windows, `http://localhost:5173` | local | **not run** | **not run** |
| SSH tunnel, local port differs (to Vite, and straight to 8000) | local | local | loopback |
| Another computer, straight to the port, `--host 0.0.0.0` | not local | not local (simulated) | — |
| A proxy on the same computer that adds `X-Forwarded-For` | not local | not local | — |

How the builder ran them, on one Linux (WSL2) computer:

- Headless Chromium for the browser rows, `curl` and a WebSocket client where a request
  had to be forged.
- `dev.sh` itself was not run: it starts the product, so its `uvicorn` and `vite` commands
  were run with the spike app.
- The tunnel was a real `sshd` and `ssh -L`, both ends on one computer. `sshd` opens the
  forwarded connection on the factory's side, so the controller sees the same thing.
- "Another computer" was a second, non-loopback address inside a private network
  namespace. A real second computer has **not been run**.
- The proxy was Vite with `SPIKE_XFWD=1`.

Versions: uvicorn 0.48.0, websockets 16.0, Vite 8.3.4, OpenSSH 9.6.

## What arrives

Chromium, same computer, through Vite. The client address is loopback and no forwarding
header is present. A tunnel changes only the port in `Host`, `Origin` and `Referer`.

| Request | `Host` | `Origin` | `Referer` | `Sec-Fetch-Site` |
|---|---|---|---|---|
| Page load | `localhost:5173` | — | — | `none` |
| `fetch` GET | `localhost:5173` | — | the page | `same-origin` |
| `fetch` POST | `localhost:5173` | `http://localhost:5173` | the page | `same-origin` |
| WebSocket | `localhost:5173` | `http://localhost:5173` | — | — |

From another computer, straight to the port, the client address and `Host` are not
loopback, and no `Sec-Fetch-Site` is sent over plain HTTP. A forged `Host: localhost:8000`
is still refused, by the client address.

## The four questions

**Vite with `--host 0.0.0.0` and a forged `Host: localhost:5173`.** Confirmed: GET, POST
and WebSocket from a non-loopback peer look **local**. Vite connects from loopback, keeps
`Host` and adds no header. With `SPIKE_MARK_REMOTE=1` (A13a's header) all three are not
local, a browser on the same computer stays local, and a header that such a browser sends
itself is removed.

**A proxy that adds nothing and rewrites `Host`** (`SPIKE_REWRITE_HOST=1`, page opened at a
non-loopback address):

| Request | Verdict | Why |
|---|---|---|
| POST, WebSocket | not local | public `Origin` |
| Browser `fetch` GET | not local | public `Referer` (there is no `Origin`) |
| Page load, or a GET with neither header | **local** | nothing gives it away |

So this proxy hides itself for page loads and for any client or referrer policy that sends
neither header. The one-time code is the protection there, as the spec says.

**What Vite sees.** Loopback on the same computer and through the tunnel, so A13a's header
does not stop either. WSL: not run.

**uvicorn's proxy handling.** Confirmed. When the peer is loopback, uvicorn replaces the
client address with the `X-Forwarded-For` value (the port becomes 0), and the header is
still visible to the app. From a non-loopback peer the address is not replaced. A3 must
therefore refuse on the header itself, not only on the address.

## For A3 and A13a

- No header name to add. The proxy here added `X-Forwarded-For`, `-Port`, `-Proto` and
  `-Host`, which `X-Forwarded-*` covers.
- Chromium's WebSocket has no `Referer` and no `Sec-Fetch-Site`. There the rule rests on
  the client address, `Host`, `Origin` and the forwarding headers.
- Vite's `proxyReq` and `proxyReqWs` hooks both set the header as A13a describes.

## Left for the Lead

Record verdicts and headers here without real host names or addresses.

1. **WSL, browser on Windows.** Run the two commands in WSL and open
   `http://localhost:5173/api/spike` in Windows. Record the three verdicts, Vite's
   `remoteAddress` lines and `wslinfo --networking-mode`. If anything is not local, or
   `remoteAddress` is not loopback, stop: the rule goes back to the Director before A3.
2. **A second computer**, on a trusted network only, because `--host` opens the dev server.
   Add `--host 0.0.0.0` to both commands. From the other computer open
   `http://<factory>:8000/api/spike` and `http://<factory>:5173/api/spike`: every line must
   be not local. Then send the forged request; it must be not local too:

   ```bash
   curl -X POST -H 'Host: localhost:5173' -H 'Origin: http://localhost:5173' \
     http://<factory>:5173/api/spike/post
   ```

| Lead case | Controller | Vite's `remoteAddress` | Networking mode |
|---|---|---|---|
| WSL, browser on Windows | | | |
| Second computer | | | — |
