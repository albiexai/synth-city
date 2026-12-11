// #2221: the app-wide reads (projects, presets, providers) wait for the first /auth/status when no credential is held,
// so a suite that renders those providers over a faked fetch must answer it. Wrap the suite's fetch with this.
type Fetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>

/** `next`, with GET auth/status answered here (sign-in off unless `signinEnabled`); every other request goes to `next`. */
export function answeringAuthStatus(next: Fetch, signinEnabled = false): Fetch {
  return async (input, init) => {
    const path = new URL(String(input instanceof Request ? input.url : input), 'http://fixture.test').pathname
    if (!path.endsWith('/auth/status')) return next(input, init)
    return new Response(JSON.stringify({ signin_enabled: signinEnabled, device_flow_enabled: false }), {
      status: 200, headers: { 'Content-Type': 'application/json' },
    })
  }
}
