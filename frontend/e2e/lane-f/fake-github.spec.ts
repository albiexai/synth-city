import { createHash } from 'node:crypto'
import { expect, test } from '../support/guard'

test.skip(process.env.E2E_SIGNIN !== '1', 'Run with E2E_SIGNIN=1 to start the fake GitHub provider')

test('isolated GitHub web flow checks PKCE and signs in the claimed admin', async ({ request, baseURL }) => {
  const verifier = 'fake-e2e-verifier-'.repeat(3)
  const challenge = createHash('sha256').update(verifier).digest('base64url')
  const start = await request.post('/api/v1/auth/github/web/start', {
    data: { nonce: 'e2e-fixture-nonce', code_challenge: challenge },
  })
  expect(start.status()).toBe(200)
  const { authorize_url: url, state } = await start.json()
  const authorize = new URL(url)
  expect(authorize.origin).toBe(baseURL)
  expect(authorize.pathname).toBe('/_e2e_github/login/oauth/authorize')
  authorize.searchParams.set('login', 'e2e-admin')
  const approve = async () => {
    const response = await request.get(authorize.toString(), { maxRedirects: 0 })
    expect(response.status()).toBe(303)
    const callback = new URL(response.headers().location)
    expect(callback.origin).toBe(authorize.origin)
    expect(callback.pathname).toBe('/auth/callback')
    return callback.searchParams.get('code')
  }

  const wrongVerifier = await request.post('/_e2e_github/login/oauth/access_token', {
    form: {
      client_id: 'e2e-github-client', client_secret: 'e2e-github-secret', code: String(await approve()),
      code_verifier: 'wrong', redirect_uri: `${authorize.origin}/auth/callback`,
    },
  })
  expect(await wrongVerifier.json()).toEqual({ error: 'bad_verification_code' })

  const response = await request.post('/api/v1/auth/github/web/complete', {
    data: { code: await approve(), state, code_verifier: verifier },
  })
  expect(response.status()).toBe(200)
  expect((await response.json()).user).toMatchObject({ github_login: 'e2e-admin', role: 'admin' })
})

test('isolated GitHub device flow signs in the seeded member', async ({ request, baseURL }) => {
  const start = await request.post('/api/v1/auth/github/device/start')
  expect(start.status()).toBe(200)
  const { handle, user_code: code, verification_uri: uri } = await start.json()
  const verification = new URL(uri)
  expect(verification.origin).toBe(baseURL)
  expect(verification.pathname).toBe('/_e2e_github/login/device')
  verification.searchParams.set('user_code', code)
  verification.searchParams.set('login', 'e2e-member')
  expect((await request.get(verification.toString())).status()).toBe(200)

  const response = await request.post('/api/v1/auth/github/device/poll', { data: { handle } })
  expect(response.status()).toBe(200)
  expect((await response.json()).user).toMatchObject({ github_login: 'e2e-member', role: 'member' })
})
