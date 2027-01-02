import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Toaster, toast } from 'sonner'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { Button } from '@/components/ui/button'

const REASON = 'Only an admin can do this.'
const NOTIFICATIONS = { name: /Notifications/ }

afterEach(async () => {
  await act(async () => { toast.dismiss() })
  cleanup()
})

/** A submit button inside a form, inside a clickable parent, with its reason printed beside it. */
function renderButton(props: React.ComponentProps<typeof Button>) {
  const calls = { click: vi.fn(), submit: vi.fn((event: React.FormEvent) => event.preventDefault()), parent: vi.fn() }
  render(<>
    <Toaster />
    <div onClick={calls.parent}>
      <form onSubmit={calls.submit}>
        <input aria-label="Name" />
        <p id="why">{REASON}</p>
        <Button type="submit" onClick={calls.click} {...props}>Save</Button>
      </form>
    </div>
  </>)
  return { ...calls, button: screen.getByRole('button', { name: 'Save' }) }
}

const shown = () => within(screen.getByRole('region', NOTIFICATIONS)).queryAllByText(REASON)

describe('a button held back with aria-disabled', () => {
  it('stays focusable and described, does nothing, and shows its reason once', async () => {
    const user = userEvent.setup()
    const { button, click, submit, parent } = renderButton({ 'aria-disabled': true, 'aria-describedby': 'why' })

    await user.tab()
    await user.tab()
    expect(button).toHaveFocus()
    expect(button).toHaveAccessibleDescription(REASON)
    await user.keyboard('{Enter}')
    expect(await within(screen.getByRole('region', NOTIFICATIONS)).findByText(REASON)).toBeVisible()
    await user.keyboard(' ')
    fireEvent.click(button)
    // Enter in a field presses the form's submit button, so this is the same refusal.
    await user.type(screen.getByRole('textbox', { name: 'Name' }), 'x{Enter}')
    parent.mockClear() // the click into the field reached the parent, as any field click does
    fireEvent.click(button)

    expect(click).not.toHaveBeenCalled()
    expect(submit).not.toHaveBeenCalled()
    expect(parent).not.toHaveBeenCalled()
    expect(shown()).toHaveLength(1)
  })

  it('shows the reason again after its notice was closed', async () => {
    const { button } = renderButton({ 'aria-disabled': true, 'aria-describedby': 'why' })
    const region = () => within(screen.getByRole('region', NOTIFICATIONS))

    fireEvent.click(button)
    await region().findByText(REASON)
    await act(async () => { toast.dismiss() })
    await vi.waitFor(() => expect(shown()).toHaveLength(0))
    fireEvent.click(button)
    expect(await region().findByText(REASON)).toBeVisible()
  })

  it.each([undefined, false])('with aria-disabled %s it acts, submits and reaches its parent', async (held) => {
    const user = userEvent.setup()
    const { button, click, submit, parent } = renderButton({ 'aria-disabled': held, 'aria-describedby': 'why' })

    await user.click(button)

    expect(click).toHaveBeenCalledTimes(1)
    expect(submit).toHaveBeenCalledTimes(1)
    expect(parent).toHaveBeenCalledTimes(1)
    expect(shown()).toHaveLength(0)
  })

  it.each([
    ['native disabled', { disabled: true, 'aria-describedby': 'why' }, 0],
    ['held back with no description', { 'aria-disabled': true }, 0],
    ['held back with a description that is not on the page', { 'aria-disabled': true, 'aria-describedby': 'gone' }, 0],
  ] as const)('%s: no action and no notice', async (_name, props, calls) => {
    const user = userEvent.setup()
    const { button, click, submit } = renderButton(props)

    await user.click(button)

    expect(click).toHaveBeenCalledTimes(calls)
    expect(submit).toHaveBeenCalledTimes(calls)
    expect(within(screen.getByRole('region', NOTIFICATIONS)).queryByRole('listitem')).toBeNull()
  })

  it('looks disabled and keeps no hover change, from the button or from its caller', () => {
    const { rerender } = render(<Button aria-disabled className="hover:text-destructive dark:hover:bg-accent">Save</Button>)
    const classes = () => screen.getByRole('button').className.split(' ')

    expect(classes()).toEqual(expect.arrayContaining(['aria-disabled:opacity-50', 'aria-disabled:cursor-not-allowed']))
    expect(classes().filter((name) => name.includes('hover:'))).toEqual([])

    rerender(<Button className="hover:text-destructive">Save</Button>)
    expect(classes()).toEqual(expect.arrayContaining(['hover:text-destructive', 'hover:bg-primary/90']))
  })
})
