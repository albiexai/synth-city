import { useState } from 'react'
import { failureMessage, previewGithubAccount, refusalCode, type GithubAccount } from './api'

export function useAccountPreview() {
  const [login, setLogin] = useState('')
  const [account, setAccount] = useState<GithubAccount | null>(null)
  const [pending, setPending] = useState<'preview' | 'save' | null>(null)
  const [error, setError] = useState<string | null>(null)

  function changeLogin(value: string) {
    setLogin(value)
    setAccount(null)
    setError(null)
  }

  async function check() {
    if (!login.trim() || pending) return
    setAccount(null)
    setError(null)
    setPending('preview')
    try {
      setAccount(await previewGithubAccount(login.trim()))
    } catch (cause) {
      setError(refusalCode(cause) === 'github_login_not_found'
        ? `GitHub account “${login.trim()}” was not found. Check the login and try again.`
        : failureMessage(cause, 'The GitHub account could not be checked.'))
    } finally {
      setPending(null)
    }
  }

  async function save(confirm: (account: GithubAccount) => Promise<void>) {
    if (!account || pending) return
    setError(null)
    setPending('save')
    try {
      await confirm(account)
    } catch (cause) {
      if (refusalCode(cause) === 'github_identity_changed') {
        setAccount(null)
        setError(`The account behind “${account.login}” changed since you checked it. Nothing was saved. Check the login again.`)
      } else {
        setError(failureMessage(cause, 'The change could not be saved.'))
      }
    } finally {
      setPending(null)
    }
  }

  return { login, account, pending, error, changeLogin, check, save }
}
