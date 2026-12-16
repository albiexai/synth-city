import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { clearOperatorToken, isOperatorTokenRequired, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { useOperatorTokenFlow } from '../src/features/agent-teams/useOperatorTokenFlow'
import { refreshCredentials } from '../src/features/auth/useSession'
import { clearUserSession, setUserSession, type DirectorCredential } from '../src/lib/authHeaders'
import { ApiHttpError } from '../src/lib/api'

function Consumer({ name }: { name: string }) {
  const { directorCredential } = useOperatorTokenFlow('to test the shared key')
  return <output aria-label={name}>{directorCredential?.kind ?? 'none'}</output>
}

function Asker({ onError, action = async (credential) => credential }: {
  onError: (error: unknown) => void
  action?: (credential: DirectorCredential) => Promise<unknown>
}) {
  const { withOperatorToken, tokenDialog } = useOperatorTokenFlow('to test a cancelled prompt')
  return (
    <>
      <button type="button" onClick={() => { void withOperatorToken(action).catch(onError) }}>Ask</button>
      {tokenDialog}
    </>
  )
}

describe('useOperatorTokenFlow', () => {
  afterEach(() => { clearUserSession(); clearOperatorToken() })

  it('follows a key that another control stores or clears, in every mounted consumer', () => {
    render(<><Consumer name="first" /><Consumer name="second" /></>)
    expect(screen.getByLabelText('first')).toHaveTextContent('none')
    act(() => setOperatorToken('director-key'))
    expect(screen.getByLabelText('first')).toHaveTextContent('key')
    expect(screen.getByLabelText('second')).toHaveTextContent('key')
    act(() => clearOperatorToken())
    expect(screen.getByLabelText('first')).toHaveTextContent('none')
    expect(screen.getByLabelText('second')).toHaveTextContent('none')
  })

  it('shows a session in existing consumers even while a key remains stored', () => {
    setOperatorToken('director-key')
    render(<Consumer name="credential" />)
    expect(screen.getByLabelText('credential')).toHaveTextContent('key')
    act(() => { setUserSession('session-fixture'); refreshCredentials() })
    expect(screen.getByLabelText('credential')).toHaveTextContent('session')
    act(() => { clearUserSession(); refreshCredentials() })
    expect(screen.getByLabelText('credential')).toHaveTextContent('key')
  })

  it('rejects a cancelled prompt with the typed error that callers can test for', async () => {
    const errors: unknown[] = []
    render(<Asker onError={(error) => errors.push(error)} />)
    fireEvent.click(screen.getByRole('button', { name: 'Ask' }))
    await act(async () => { fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Cancel' })) })
    expect(errors).toHaveLength(1)
    expect(isOperatorTokenRequired(errors[0])).toBe(true)
    expect(errors[0]).toMatchObject({ message: 'The Director key is required for this action.' })
    expect(isOperatorTokenRequired(new Error('The Director key is required for this action.'))).toBe(false)
  })

  it('settles a delayed key refusal after the requesting editor has unmounted', async () => {
    let reject!: (error: Error) => void
    const pending = new Promise((_, fail) => { reject = fail })
    const errors: unknown[] = []
    setOperatorToken('director-key')
    const view = render(<Asker action={() => pending} onError={(error) => errors.push(error)} />)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Ask' })) })
    view.unmount()
    await act(async () => reject(new ApiHttpError('operator_token_invalid', 401)))
    expect(errors).toHaveLength(1)
    expect(isOperatorTokenRequired(errors[0])).toBe(true)
  })
})
