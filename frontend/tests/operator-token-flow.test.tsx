import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { clearOperatorToken, isOperatorTokenRequired, setOperatorToken } from '../src/features/agent-teams/operatorAuth'
import { useOperatorTokenFlow } from '../src/features/agent-teams/useOperatorTokenFlow'

function Consumer({ name }: { name: string }) {
  const { operatorTokenStored } = useOperatorTokenFlow('to test the shared key')
  return <output aria-label={name}>{operatorTokenStored ? 'key stored' : 'no key'}</output>
}

function Asker({ onError }: { onError: (error: unknown) => void }) {
  const { withOperatorToken, tokenDialog } = useOperatorTokenFlow('to test a cancelled prompt')
  return (
    <>
      <button type="button" onClick={() => { void withOperatorToken(async (token) => token).catch(onError) }}>Ask</button>
      {tokenDialog}
    </>
  )
}

describe('useOperatorTokenFlow', () => {
  afterEach(() => clearOperatorToken())

  it('follows a key that another control stores or clears, in every mounted consumer', () => {
    render(<><Consumer name="first" /><Consumer name="second" /></>)
    expect(screen.getByLabelText('first')).toHaveTextContent('no key')
    act(() => setOperatorToken('director-key'))
    expect(screen.getByLabelText('first')).toHaveTextContent('key stored')
    expect(screen.getByLabelText('second')).toHaveTextContent('key stored')
    act(() => clearOperatorToken())
    expect(screen.getByLabelText('first')).toHaveTextContent('no key')
    expect(screen.getByLabelText('second')).toHaveTextContent('no key')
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
})
