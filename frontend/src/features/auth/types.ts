// #2088 (S2-d1): the shapes of the step 2 sign-in routes, as backend/app/api/v1/auth_sessions.py and auth_github.py
// return them.
export type AuthStatus = {
  signin_enabled: boolean
  device_flow_enabled: boolean
  // Left out by a controller that does not require sign-in, and by an older one.
  github_signin_available?: boolean
  local_signin_available?: boolean
  remembered_sessions?: boolean
}

export type UserIdentity = {
  user_id: number
  github_login: string | null
  display_name: string
  role: 'admin' | 'member'
  credential: 'emergency_key' | 'session'
  directed_preset_ids: number[] | 'all'
  github_avatar_url: string | null
  // Left out for the emergency key, and by a controller that does not require sign-in.
  sign_in_method?: 'github' | 'local'
}

export type WebStart = { authorize_url: string; state: string }
export type WebSession = { session_token: string; user: UserIdentity }

/** What this tab keeps between "Sign in with GitHub" and the callback (R3): GitHub never sees the verifier or nonce. */
export type PendingSignin = { verifier: string; nonce: string; challenge: string; returnTo: string; remember: boolean }
