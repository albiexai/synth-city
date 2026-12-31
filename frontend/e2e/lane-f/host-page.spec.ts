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
