import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { PluginInstallWizard } from './PluginInstallWizard'

// A non-2xx install response must show the server's error, not an empty result.
describe('the plugin install wizard', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('shows the server error when the install request is rejected', async () => {
    vi.stubGlobal('fetch', vi.fn(async () =>
      new Response(JSON.stringify({ detail: 'Plugin store unavailable' }), {
        status: 500, headers: { 'Content-Type': 'application/json' },
      })))
    render(<PluginInstallWizard open plugin={{ name: 'p', install_command: 'x' }} marketplaceName="m"
      onOpenChange={() => {}} onComplete={() => {}} />)
    const user = userEvent.setup()
    await user.click(await screen.findByRole('button', { name: 'Install Plugin' }))
    expect(await screen.findByText('Plugin store unavailable')).toBeTruthy()
  })
})
