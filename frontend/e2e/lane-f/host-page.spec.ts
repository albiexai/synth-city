import { expect, test } from '../support/guard'

test.use({ person: 'admin', viewport: { width: 390, height: 844 } })

const GIB = 1024 ** 3
const folder = `/var/tmp/${'long-folder-name-'.repeat(8)}`

test('the Host page shows a hold and opens a disk with the keyboard on a phone @active', async ({ page }) => {
  const at = (hours: number) => new Date(Date.now() - hours * 3600_000).toISOString().slice(0, -1)
  const folders = [['system', folder]]
  const values = (free: number) => ({ free_bytes: free * GIB, total_bytes: 39 * GIB, free_files: 5_000_000, total_files: 6_000_000, read_only: false })
  const problem = { source_key: '8:2', reason: 'free_space' }
  let excepted: object[] = []
  await page.route('**/api/v1/health/host/exceptions**', route => {
    const starts = route.request().method() === 'POST'
    if (starts) expect(route.request().postDataJSON()).toEqual(problem)
    excepted = starts ? [{ ...problem, id: 'one', expires_at: at(-4) }] : []
    return route.fulfill(starts ? { status: 201, json: excepted[0] } : { status: 204 })
  })
  await page.route('**/api/v1/health/host', route => route.fulfill({ headers: { date: new Date().toUTCString() }, json: {
    readings: [48, 24, 1, 0].map(hours => ({ source_key: '8:2', kind: 'disk', observed_at: at(hours), values: { ...values(hours ? 31 : 0.9), main: false, folders } })),
    current_readings: [{ source_key: '8:2', main: false, folders, values: values(0.9) }],
    current_levels: [{ source_key: '8:2', reason: 'free_space', level: 'critical', started_at: at(0.5) }],
    current_holds: { restoring: false, held: excepted.length ? [] : [['8:2', 'free_space']], excepted },
  } }))
  await page.goto('/host')
  await expect(page.getByRole('alert')).toContainText('New work is on hold: the disk for temporary files is almost full')
  const details = page.getByRole('button', { name: 'Details: Temporary files' })
  await details.focus()
  await page.keyboard.press('Enter')
  await expect(details).toHaveAttribute('aria-expanded', 'true')
  await expect(page.getByRole('img', { name: 'Free space of Temporary files, last 48 hours' })).toBeVisible()
  await page.getByRole('button', { name: 'Show as table' }).focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('table', { name: 'Free space of Temporary files' })).toBeVisible()

  // #3705: start new work despite this problem, and end that, with the keyboard at both widths.
  for (const width of [390, 1280]) {
    await page.setViewportSize({ width, height: 844 })
    await page.getByRole('button', { name: /^Start new work anyway/ }).press('Enter')
    await expect(page.getByRole('alertdialog')).toBeInViewport({ ratio: 1 })
    await page.getByRole('button', { name: 'Start new work', exact: true }).press('Enter')
    await expect(page.getByRole('group', { name: 'Problems that hold new work' })).toContainText('New work starts anyway until')
    await expect(page.getByTestId('host-state')).toContainText('An admin lets new work start anyway.')
    const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
    expect(widths.document).toBeLessThanOrEqual(widths.viewport)
    await page.getByRole('button', { name: /^End now/ }).press('Enter')
    await expect(page.getByRole('alert')).toContainText('New work is on hold')
  }
})

test('the Host page fills the available width with readable disk rows @active', async ({ page }, testInfo) => {
  const at = (hours: number) => new Date(Date.now() - hours * 3600_000).toISOString().slice(0, -1)
  const values = { free_bytes: 31 * GIB, total_bytes: 39 * GIB, free_files: 5_000_000, total_files: 6_000_000, read_only: false }
  const disks = [
    { source_key: '8:1', main: true, folders: [['system', '/']], values },
    { source_key: '8:2', main: false, folders: [['system', folder]], values },
  ]
  await page.route('**/api/v1/health/host', route => route.fulfill({ headers: { date: new Date().toUTCString() }, json: {
    current_readings: disks, current_levels: [], current_holds: { restoring: false, held: [] }, step_seconds: 1800,
    readings: Array.from({ length: 97 }, (_, index) => 48 - index / 2).flatMap(hours => [
      ...disks.map(disk => ({ source_key: disk.source_key, kind: 'disk', observed_at: at(hours), values: { ...disk.values, free_bytes: (31 + hours / 24) * GIB } })),
      { source_key: 'memory', kind: 'memory', observed_at: at(hours), values: { free_bytes: 9 * GIB, total_bytes: 15 * GIB } },
      { source_key: 'response', kind: 'response', observed_at: at(hours), values: { requests: 4, max_minute_p95_ms: 800, max_ms: 900, loop_delay_max_ms: 50 } },
    ]), gaps: [], gap_teams: [], sign_of_life: { set: false, sent_at: null },
  } }))
  for (const width of [390, 1280, 1920, 2560]) {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/host')
    const section = page.getByRole('region', { name: 'Disk space' })
    const row = section.getByRole('group', { name: 'Main disk', exact: true })
    const small = row.getByRole('img', { name: 'Main disk, free space, last 48 hours' })
    await expect(small).toBeVisible()
    await expect(section.getByRole('img', { name: 'Temporary files, free space, last 48 hours' })).toBeVisible()
    await row.getByRole('button', { name: 'Details: Main disk' }).click()
    const large = row.getByRole('img', { name: 'Free space of Main disk, last 48 hours' })
    await expect(large).toBeVisible()
    const main = await page.locator('#main-content').evaluate(el => {
      const style = getComputedStyle(el)
      return { width: el.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight), overflow: el.scrollWidth - el.clientWidth }
    })
    expect(main.overflow, `${width}: main horizontal overflow`).toBeLessThanOrEqual(1)
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1)
    expect(Math.abs((await section.boundingBox())!.width - main.width), `${width}: disk section fills main`).toBeLessThanOrEqual(2)
    const name = (await row.getByText('Main disk', { exact: true }).boundingBox())!
    const value = (await row.getByText('31 GiB free of 39 GiB', { exact: true }).boundingBox())!
    expect((await small.boundingBox())!.width).toBeGreaterThan(100)
    expect((await large.boundingBox())!.width).toBeGreaterThanOrEqual((await row.boundingBox())!.width - 100)
    const regions = await Promise.all(['Memory', 'Response', 'Time away', 'Sign of life'].map(title => page.getByRole('region', { name: title, exact: true }).boundingBox()))
    const [memory, response, away, sign] = regions.map(box => box!)
    if (width === 390) {
      expect(value.y).toBeGreaterThan(name.y)
      expect(response.y).toBeGreaterThan(memory.y + memory.height)
      expect(sign.y).toBeGreaterThan(away.y + away.height)
      expect(Math.abs(memory.width - main.width)).toBeLessThanOrEqual(2)
      await section.getByRole('group', { name: 'Temporary files', exact: true }).screenshot({ path: testInfo.outputPath('disk-secondary-390.png') })
      for (const title of ['Memory', 'Response', 'Time away', 'Sign of life']) {
        await page.getByRole('region', { name: title, exact: true }).screenshot({ path: testInfo.outputPath(`${title}-390.png`) })
      }
    } else {
      expect(value.x - name.x, `${width}: name and value distance`).toBeLessThanOrEqual(320)
      expect(value.x).toBeGreaterThan(name.x)
      expect(Math.abs(memory.y - response.y)).toBeLessThanOrEqual(2)
      expect(Math.abs(away.y - sign.y)).toBeLessThanOrEqual(2)
      expect(response.x).toBeGreaterThan(memory.x + memory.width)
      expect(Math.abs(response.x + response.width - memory.x - main.width)).toBeLessThanOrEqual(2)
    }
    await section.screenshot({ path: testInfo.outputPath(`disks-${width}.png`) })
    await page.getByRole('region', { name: 'Memory', exact: true }).locator('..').screenshot({ path: testInfo.outputPath(`sections-${width}.png`) })
  }
})

// #3723: memory, response, time away and the sign of life, with the states of the mockup.
for (const [width, theme] of [[390, 'light'], [390, 'dark'], [1280, 'light'], [1280, 'dark']] as const) {
  test(`the Host page shows the other sections after an outage at ${width} px, ${theme} @active`, async ({ page }) => {
    const at = (hours: number) => new Date(Date.now() - hours * 3600_000).toISOString().slice(0, -1)
    const reading = (kind: string, hours: number, values: object) => ({ source_key: kind, kind, observed_at: at(hours), values })
    await page.route('**/api/v1/health/host', route => route.fulfill({ headers: { date: new Date().toUTCString() }, json: {
      step_seconds: 1800, current_readings: [], current_levels: [], current_holds: { restoring: false, held: [] },
      readings: [24, 1, 0].flatMap(hours => [reading('memory', hours, { free_bytes: 9 * GIB, total_bytes: 15 * GIB }),
        reading('response', hours, { requests: 4, max_minute_p95_ms: 800, max_ms: 900, loop_delay_max_ms: 50 })]),
      gaps: [{ id: 1, kind: 'computer', started_at: at(15), ended_at: at(2) }],
      gap_teams: [{ gap_id: 1, preset_id: 1, needs_start: true, reminder: null }],
      sign_of_life: { set: false, sent_at: null },
    } }))
    await page.setViewportSize({ width, height: 844 })
    await page.addInitScript(value => localStorage.setItem('theme', value), theme)
    await page.goto('/host')
    await expect(page.getByTestId('host-state')).toContainText('The factory was away for 13 hours')
    await expect(page.getByRole('region', { name: 'Time away' }).getByRole('listitem')).toContainText('the computer restarted')
    await expect(page.getByRole('region', { name: 'Sign of life' })).toContainText('Not set up')
    const details = page.getByRole('button', { name: 'Details: Memory' })
    await details.press('Enter')
    await expect(details).toHaveAttribute('aria-expanded', 'true')
    await page.getByRole('button', { name: 'Show as table' }).press('Enter')
    await expect(page.getByRole('table', { name: 'Memory' })).toContainText('9 GiB')
    const widths = await page.evaluate(() => ({ document: document.documentElement.scrollWidth, viewport: document.documentElement.clientWidth }))
    expect(widths.document).toBeLessThanOrEqual(widths.viewport)
    await page.waitForLoadState('networkidle')
  })
}
