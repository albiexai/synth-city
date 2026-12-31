import type { WebSocketRoute } from '@playwright/test'
import { useTheme } from '../support/contrast'
import { expect, test } from '../support/guard'

const supervisor = {
  id: 21, actor_id: 3, owner_user_id: 1, preset_id: 5, scope_id: 7, provider: 'claude-code', model: 'Sonnet',
  effort: null, created_at: '2026-12-16T07:40:00Z', started_at: '2026-12-16T07:42:00Z', ended_at: null,
  end_reason: null, my_role: 'type', can_restart: true, can_resume: true,
}
const transcript = Buffer.from(
  '\x1b[37mClaude Code · Sonnet · Supervisor for Release team\x1b[0m\r\n\r\n' +
  '\x1b[36m●\x1b[0m Check-in\r\n  Release team   2 active · 1 in review\r\n\r\n' +
  '\x1b[36m●\x1b[0m Mail: 2 new\r\n  Build and verification reports received.\r\n\r\n' +
  '\x1b[36m●\x1b[0m Verified the latest release merge.\r\n\r\n\x1b[31m›\x1b[0m ',
)

const inputRow = 21
const paneRows = Array.from({ length: 24 }, (_, row) => (row === inputRow - 1 ? '> ' : `Pane row ${row + 1}`))
const snapshot = Buffer.from(`\x1b[0m\x1b[H\x1b[2J${paneRows.join('\r\n')}\x1b[0m\x1b[${inputRow};3H`)

for (const width of [1440, 390]) {
  test(`@active Typed text stands on the input line of the Supervisor terminal at ${width}px (scripted socket)`, async ({ page }, testInfo) => {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 960 })
    // Without WebGL the terminal draws each row as an element, so the test can read the row of the echo.
    await page.addInitScript(() => {
      const real = HTMLCanvasElement.prototype.getContext
      HTMLCanvasElement.prototype.getContext = function (this: HTMLCanvasElement, kind: string, ...rest: unknown[]) {
        return kind.startsWith('webgl') ? null : Reflect.apply(real, this, [kind, ...rest])
      } as typeof real
    })
    await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
      user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
      is_bootstrap: false, credential: 'session', directed_preset_ids: [5],
    } }))
    await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [{ id: 5, name: 'Release team' }] } }))
    await page.route('**/api/v1/supervisor-sessions', (route) => route.fulfill({ json: [{ ...supervisor, state: 'running' }] }))
    await page.route('**/api/v1/supervisor-sessions/21', (route) =>
      route.fulfill({ json: { ...supervisor, state: 'running', waiting_input: null } }))
    await page.route('**/api/v1/supervisor-sessions/21/attachments', (route) => route.fulfill({ json: { attachments: [] } }))
    await page.route('**/api/v1/supervisor-sessions/21/terminal-ticket?purpose=type', (route) =>
      route.fulfill({ json: { token: 'synthetic-supervisor-terminal-ticket' } }))
    const controls: string[] = []
    const asked: { cols: number; rows: number }[] = []
    let takesSize = false
    let typed = 0
    await page.routeWebSocket('**/api/v1/supervisor-sessions/21/terminal?purpose=type&sizes=1', (route) => {
      route.send(JSON.stringify({ type: 'size', cols: 80, rows: 24 }))
      route.send(snapshot)
      route.onMessage((data) => {
        const text = data.toString()
        if (text.startsWith('{')) {
          const message = JSON.parse(text)
          controls.push(message.type)
          if (message.type === 'resize' && takesSize) {
            asked.push(message)
            // The limits of the controller.
            const cols = Math.min(Math.max(message.cols, 80), 200), rows = Math.min(Math.max(message.rows, 24), 60)
            route.send(JSON.stringify({ type: 'size', cols, rows }))
            route.send(Buffer.from(`\x1b[0m\x1b[H\x1b[2J${Array.from({ length: rows }, () => '='.repeat(cols)).join('\r\n')}`))
          }
          if (controls.at(-1) === 'mode') route.send(JSON.stringify({ type: 'mode', readOnly: false }))
          return
        }
        // As a harness does: put each key at its place on the pane's own screen.
        route.send(Buffer.from(`\x1b[${inputRow};${3 + typed}H${text}`))
        typed += text.length
      })
    })

    await page.goto('/supervisor')
    const terminal = page.getByRole('region', { name: 'Supervisor terminal' })
    const rows = terminal.locator('.xterm-rows > div')
    await terminal.getByRole('button', { name: 'Type', exact: true }).click()
    await expect(terminal.getByText('You are typing in this tab.')).toBeVisible()
    await terminal.locator('.xterm-helper-textarea').pressSequentially('hello')
    const expected = paneRows.with(inputRow - 1, '> hello')
    const shown = () => rows.evaluateAll((all) => all.map((row) => (row.textContent ?? '').trimEnd()))
    await expect.poll(shown).toEqual(expected)

    async function expectAllRowsInTheBox() {
      const box = await terminal.locator('.xterm-screen').evaluate((screen) => {
        let scroller = screen.parentElement
        while (scroller && getComputedStyle(scroller).overflowX !== 'auto') scroller = scroller.parentElement
        return scroller && {
          rows: screen.getBoundingClientRect(), box: scroller.getBoundingClientRect(),
          hidden: scroller.scrollHeight - scroller.clientHeight, sideways: scroller.scrollWidth > scroller.clientWidth,
          page: document.documentElement.scrollWidth - document.documentElement.clientWidth,
        }
      })
      expect(box).not.toBeNull()
      expect(box!.rows.top).toBeGreaterThanOrEqual(box!.box.top)
      expect(box!.rows.bottom).toBeLessThanOrEqual(box!.box.bottom)
      expect(box!.hidden).toBe(0)
      expect(box!.page).toBeLessThanOrEqual(0)
      return box!.sideways
    }
    expect(await expectAllRowsInTheBox()).toBe(width === 390)
    await terminal.scrollIntoViewIfNeeded()
    await page.screenshot({ path: testInfo.outputPath(`supervisor-terminal-echo-${width}.png`), fullPage: true, animations: 'disabled' })

    // Another window size or a rotation changes the box, not the terminal.
    await page.setViewportSize(width === 390 ? { width: 844, height: 390 } : { width: 1024, height: 600 })
    await terminal.locator('.xterm-helper-textarea').pressSequentially(' again')
    await expect.poll(shown).toEqual(paneRows.with(inputRow - 1, '> hello again'))
    await expectAllRowsInTheBox()
    // So far the controller kept 80 by 24. The page asked when typing started and after the change of the window.
    await expect.poll(() => controls).toEqual(['mode', 'resize', 'resize'])

    // #3563: now the pane takes the size of the window. A drag has many sizes and causes one message.
    takesSize = true
    for (const step of [60, 40, 20, 0]) await page.setViewportSize({ width: width + step, height: 960 + step })
    await expect.poll(() => asked.length).toBe(1)
    await expect.poll(() => rows.count()).toBe(Math.min(asked[0].rows, 60))
    expect(asked[0].rows).toBeGreaterThan(30)
    // 390 pixels hold fewer than 80 columns: 80 stay, and the box scrolls sideways.
    expect(asked[0].cols > 100).toBe(width === 1440)
    expect(await expectAllRowsInTheBox()).toBe(width === 390)
    expect(await terminal.evaluate((section) => section.getBoundingClientRect().height <= section.closest('main')!.clientHeight)).toBe(true)
    await terminal.scrollIntoViewIfNeeded()
    await page.screenshot({ path: testInfo.outputPath(`supervisor-terminal-window-size-${width}.png`), animations: 'disabled' })
    await page.waitForTimeout(700)
    expect(asked).toHaveLength(1)
  })

  for (const theme of ['light', 'dark'] as const) {
    test(`@active Supervisor terminal at ${width}px in ${theme}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 960 })
      await useTheme(page, theme)
      let state = 'running'
      let waiting = false
      let busy = false
      let socket: WebSocketRoute | undefined
      await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
        user_id: 1, github_login: 'fixture-director', display_name: 'Fixture Director', role: 'member',
        is_bootstrap: false, credential: 'session', directed_preset_ids: [5],
      } }))
      await page.route('**/api/v1/agent-teams/presets', (route) => route.fulfill({ json: { presets: [{ id: 5, name: 'Release team' }] } }))
      await page.route('**/api/v1/supervisor-sessions', (route) => route.fulfill({ json: [{ ...supervisor, state }] }))
      await page.route('**/api/v1/supervisor-sessions/21', (route) => route.fulfill({ json: {
        ...supervisor, state, waiting_input: waiting ? { reason: 'needs_reply', since: '2026-12-16T08:17:00Z' } : null,
      } }))
      await page.route('**/api/v1/supervisor-sessions/21/attachments', (route) => route.fulfill({ json: { attachments: [] } }))
      await page.route('**/api/v1/supervisor-sessions/21/terminal-ticket?purpose=type', (route) =>
        route.fulfill({ json: { token: 'synthetic-supervisor-terminal-ticket' } }))
      await page.routeWebSocket('**/api/v1/supervisor-sessions/21/terminal?purpose=type&sizes=1', (route) => {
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

      socket?.send(JSON.stringify({ type: 'writer_lost' }))
      await expect(terminal.getByText('Someone else took over typing')).toBeVisible()
      await expect(terminal.getByText('Connected', { exact: true })).toBeVisible()
      await expect(terminal.getByRole('button', { name: 'Watch', exact: true })).toHaveAttribute('aria-pressed', 'true')
      await expect(terminal.getByRole('button', { name: 'Paste screenshot' })).toBeDisabled()
      await terminal.getByRole('button', { name: 'Type again', exact: true }).click()
      await expect(terminal.getByText('You are typing in this tab.')).toBeVisible()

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
      await expect(page.getByText('The pane was lost. Restart it with the same settings.')).toBeVisible()
      await expect(terminal).toHaveCount(0)
      await capture('lost')
    })

    test(`@active Supervisor screenshots and admin ownership at ${width}px in ${theme}`, async ({ page }, testInfo) => {
      await page.setViewportSize({ width, height: width === 390 ? 844 : 960 })
      await useTheme(page, theme)
      const ownerSession = { ...supervisor, state: 'running' }
      const otherSession = { ...ownerSession, id: 22, owner_user_id: 2, preset_id: 6, my_role: 'watch' }
      const attachment = { id: 8, original_filename: 'release-board.png' }
      const connectionId = 'a'.repeat(64)
      let screenshots: typeof attachment[] = []
      let admin = false
      let assigned = false
      const ticketPurposes: (string | null)[] = []

      await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: {
        user_id: 1, github_login: 'fixture-director', display_name: 'Mina Patel', role: admin ? 'admin' : 'member',
        is_bootstrap: false, credential: 'session', directed_preset_ids: [5],
      } }))
      await page.route('**/api/v1/agent-teams/presets', (route) =>
        route.fulfill({ json: { presets: [{ id: 5, name: 'Release' }, { id: 6, name: 'Clients' }] } }))
      await page.route('**/api/v1/supervisor-sessions', (route) =>
        route.fulfill({ json: admin ? [ownerSession, otherSession] : [ownerSession] }))
      await page.route(/\/api\/v1\/supervisor-sessions\/2[12]$/, (route) =>
        route.fulfill({ json: {
          ...(route.request().url().endsWith('/22') ? otherSession : ownerSession), waiting_input: null,
        } }))
      await page.route('**/supervisor-sessions/*/terminal-ticket?purpose=*', (route) => {
        const purpose = new URL(route.request().url()).searchParams.get('purpose')
        ticketPurposes.push(purpose)
        return route.fulfill({ json: { token: 'synthetic-s6d-terminal', ...(purpose === 'type' ? { connection_id: connectionId } : {}) } })
      })
      await page.routeWebSocket('**/supervisor-sessions/*/terminal?purpose=*&sizes=1', (route) => {
        route.send(transcript)
        route.onMessage((data) => {
          if (typeof data !== 'string' || !data.startsWith('{')) return
          const message = JSON.parse(data)
          if (message.type === 'mode') route.send(JSON.stringify({ type: 'mode', readOnly: message.readOnly }))
        })
      })
      await page.route('**/supervisor-sessions/21/attachments', (route) => {
        if (route.request().method() === 'GET') return route.fulfill({ json: { attachments: screenshots } })
        expect(route.request().headers()['content-type']).toMatch(/^multipart\/form-data; boundary=/)
        screenshots = [attachment]
        return route.fulfill({ json: attachment })
      })
      await page.route('**/supervisor-sessions/21/attachments/8/paste', (route) => {
        expect(route.request().postDataJSON()).toEqual({ connection_id: connectionId, submit: true })
        return route.fulfill({ json: { pasted: true, submitted: true } })
      })
      await page.route('**/supervisor-sessions/21/attachments/8', (route) => {
        expect(route.request().method()).toBe('DELETE')
        screenshots = []
        return route.fulfill({ json: { deleted: true } })
      })
      await page.route('**/api/v1/users', (route) => route.fulfill({ json: [
        { id: 1, display_name: 'Mina Patel' }, { id: 2, display_name: 'Kai Chen' },
      ] }))
      await page.route('**/external/agent-mail/actors/unowned-supervisors', (route) =>
        route.fulfill({ json: assigned ? [] : [{ id: 34, display_name: 'Release helper', last_used_at: '2026-12-16T07:42:00Z' }] }))
      await page.route('**/external/agent-mail/actors/34/owner', (route) => {
        expect(route.request().method()).toBe('PUT')
        expect(route.request().postDataJSON()).toEqual({ user_id: 2 })
        assigned = true
        return route.fulfill({ status: 204 })
      })

      async function capture(name: string) {
        await expect.poll(() => page.evaluate(() =>
          document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
        const path = testInfo.outputPath(`supervisor-${name}-${theme}-${width}.png`)
        await page.screenshot({ path, fullPage: true, animations: 'disabled', caret: 'hide' })
      }

      await page.goto('/supervisor')
      const terminal = page.getByRole('region', { name: 'Supervisor terminal' })
      const pasteButton = terminal.getByRole('button', { name: 'Paste screenshot' })
      const card = page.getByRole('region', { name: 'Screenshots' })
      await expect(card.getByText('No screenshots attached.')).toBeVisible()
      await expect(pasteButton).toBeDisabled()
      await card.getByLabel('Add an image').setInputFiles({
        name: attachment.original_filename, mimeType: 'image/png',
        buffer: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACklEQVR4nGNgAAAAAgABSK+kcQAAAABJRU5ErkJggg==', 'base64'),
      })
      await expect(card.getByText(attachment.original_filename)).toBeVisible()
      await terminal.getByRole('button', { name: 'Type', exact: true }).click()
      await expect(pasteButton).toBeEnabled()
      await card.scrollIntoViewIfNeeded()
      await capture('screenshots')
      await pasteButton.click()
      const dialog = page.getByRole('dialog', { name: 'Paste screenshot' })
      await dialog.getByRole('button', { name: 'Paste and submit' }).click()
      await expect(dialog).toHaveCount(0)
      await card.getByRole('button', { name: 'Delete release-board.png' }).click()
      await expect(card.getByText('No screenshots attached.')).toBeVisible()

      admin = true
      await page.reload()
      const inventory = page.getByRole('region', { name: 'Every Supervisor' })
      await expect(inventory.getByText(/Kai Chen/)).toBeVisible()
      expect(ticketPurposes).toEqual(['type'])
      await inventory.getByRole('button', { name: 'Watch Clients Supervisor' }).click()
      await expect(terminal.getByText('Watch only', { exact: true })).toBeVisible()
      await expect(terminal.getByText('Connected', { exact: true })).toBeVisible()
      await expect(card).toHaveCount(0)
      expect(ticketPurposes).toEqual(['type', 'watch'])
      const unowned = page.getByRole('region', { name: 'Supervisors with no owner' })
      await terminal.getByText('Watch only', { exact: true }).scrollIntoViewIfNeeded()
      await capture('admin')
      await unowned.getByRole('combobox', { name: 'Owner for Release helper' }).selectOption('2')
      await unowned.scrollIntoViewIfNeeded()
      await capture('unowned')
      await unowned.getByRole('button', { name: 'Assign' }).click()
      await expect(unowned.getByText('Every Supervisor has an owner.')).toBeVisible()
    })
  }
}
