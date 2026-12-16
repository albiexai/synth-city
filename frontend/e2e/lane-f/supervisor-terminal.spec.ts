import type { WebSocketRoute } from '@playwright/test'
import { useTheme } from '../support/contrast'
import { expect, test } from '../support/guard'

const supervisor = {
  id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 7, provider: 'claude-code', model: 'Sonnet',
  effort: null, created_at: '2026-12-16T07:40:00Z', started_at: '2026-12-16T07:42:00Z', ended_at: null,
  end_reason: null, my_role: 'type',
}
const transcript = Buffer.from(
  '\x1b[37mClaude Code · Sonnet · Supervisor for Release team\x1b[0m\r\n\r\n' +
  '\x1b[36m●\x1b[0m Check-in\r\n  Release team   2 active · 1 in review\r\n\r\n' +
  '\x1b[36m●\x1b[0m Mail: 2 new\r\n  Build and verification reports received.\r\n\r\n' +
  '\x1b[36m●\x1b[0m Verified the latest release merge.\r\n\r\n\x1b[31m›\x1b[0m ',
)

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const) {
    test(`@active Supervisor terminal at ${width}px in ${theme}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 960 })
      await useTheme(page, theme)
      await page.addInitScript(() => sessionStorage.setItem('synthCityUserSession', 'synthetic-terminal-fixture-session'))
      let state = 'running'
      let waiting = false
      let busy = false
      let socket: WebSocketRoute | undefined
      await page.route('**/api/v1/auth/status', (route) => route.fulfill({ json: { signin_enabled: true, device_flow_enabled: false } }))
      await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
        user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
        is_bootstrap: false, credential: 'session', directed_preset_ids: [5],
      } }))
      await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [{ id: 5, name: 'Release team' }] } }))
      await page.route('**/api/v1/supervisor-sessions', (route) => route.fulfill({ json: [{ ...supervisor, state }] }))
      await page.route('**/api/v1/supervisor-sessions/21', (route) => route.fulfill({ json: {
        ...supervisor, state, waiting_input: waiting ? { reason: 'needs_reply', since: '2026-12-16T08:17:00Z' } : null,
      } }))
      await page.route('**/api/v1/supervisor-sessions/21/terminal-ticket?purpose=type', (route) =>
        route.fulfill({ json: { token: 'synthetic-supervisor-terminal-ticket' } }))
      await page.routeWebSocket('**/api/v1/supervisor-sessions/21/terminal?purpose=type', (route) => {
        socket = route
        route.send(transcript)
        route.onMessage((data) => {
          if (typeof data !== 'string' || !data.startsWith('{')) return
          const message = JSON.parse(data)
          if (message.type !== 'mode') return
          route.send(JSON.stringify(!message.readOnly && busy
            ? { type: 'writer_busy', holder: "the owner's terminal" }
            : { type: 'mode', readOnly: message.readOnly }))
        })
      })

      async function capture(name: string) {
        if (width === 390 && name !== 'lost') {
          await page.getByRole('region', { name: 'Supervisor terminal' }).scrollIntoViewIfNeeded()
        }
        const viewport = await page.evaluate(() => ({
          width: document.documentElement.clientWidth, content: document.documentElement.scrollWidth,
        }))
        expect(viewport.content).toBeLessThanOrEqual(viewport.width)
        const screenshot = testInfo.outputPath(`supervisor-terminal-${theme}-${width}-${name}.png`)
        await page.screenshot({ path: screenshot, fullPage: true, animations: 'disabled', caret: 'hide' })
      }

      await page.goto('/supervisor')
      const terminal = page.getByRole('region', { name: 'Supervisor terminal' })
      await expect(terminal.getByText('Connected', { exact: true })).toBeVisible()
      await expect(terminal.getByRole('button', { name: 'Watch', exact: true })).toHaveAttribute('aria-pressed', 'true')
      await capture('watching')

      await terminal.getByRole('button', { name: 'Type', exact: true }).click()
      await expect(terminal.getByText('You are typing in this tab.')).toBeVisible()
      await terminal.locator('.xterm-helper-textarea').press('Control+k')
      await expect(page.getByRole('dialog')).toHaveCount(0)
      await capture('typing')

      await terminal.getByRole('button', { name: 'Stop typing' }).click()
      busy = true
      await terminal.getByRole('button', { name: 'Type', exact: true }).click()
      await expect(terminal.getByText('You are typing in another tab.')).toBeVisible()
      await capture('writer-busy')

      await terminal.getByRole('button', { name: 'Watch', exact: true }).click()
      await expect(terminal.getByText('You are typing in another tab.')).toBeHidden()
      waiting = true
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
      await expect(terminal.getByText('Waiting for input', { exact: true })).toBeVisible()
      await capture('waiting-for-input')

      socket?.send(JSON.stringify({ type: 'closed', code: 4404, reason: 'pane_gone' }))
      await socket?.close({ code: 4404, reason: 'pane_gone' })
      await expect(terminal.getByText('The Supervisor’s pane is gone')).toBeVisible()
      state = 'lost'
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
      await expect(page.getByText('The pane was lost; launch again.')).toBeVisible()
      await expect(terminal).toHaveCount(0)
      await capture('lost')
    })
  }
}
