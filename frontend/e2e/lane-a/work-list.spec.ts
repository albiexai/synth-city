import type { DependencyBlocker, WorkListResponse, WorkNotStartedIssue } from '../../src/types/factory'
import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'
import { expectKeyboardReachable } from '../support/keyboard'
import { AS_ADMIN } from '../support/person'

// #511: compact the Work list and default it to active work. At 1440 × 900,
// at least 12 rows are visible; no finished row shows a waiting message.
// "Active work" means every item that is not finished: the backend `open`
// category, the default chip "Active".
// The seed has 5 items, so the journey measures the row height: the rows that
// fit below the list top must be at least 12.
// Design reference: screen 03 (Work list).
// @active: these journeys must pass (#511).

test.use({ viewport: { width: 1440, height: 900 } })

const ROW = 'main table tbody tr, main [role="row"]:not(:has([role="columnheader"]))'

test('@active at 1440 × 900 the list has room for at least 12 rows', async ({ page }) => {
  await page.goto('/work')
  await expect(page.getByRole('heading', { name: 'Work', exact: true })).toBeVisible()
  const first = await page.locator(ROW).first().boundingBox()
  expect(first, 'a first row').not.toBeNull()
  const rowsThatFit = Math.floor((900 - (first?.y ?? 0)) / (first?.height ?? 900))
  expect(rowsThatFit, `row height ${first?.height}px at y=${first?.y}`).toBeGreaterThanOrEqual(12)
})

test('@active the list defaults to active work, chosen by the "Active" chip', async ({ page }) => {
  test.setTimeout(60_000)
  await page.goto('/work')
  const active = page.locator('main').getByRole('button', { name: /^Active\b/ }).or(page.locator('main').getByRole('tab', { name: /^Active\b/ }))
  await expect(active.first()).toBeVisible()
  const chosen = await active.first().evaluate(element =>
    element.getAttribute('aria-pressed') === 'true' || element.getAttribute('aria-selected') === 'true')
  expect(chosen, 'the "Active" chip is chosen by default').toBe(true)
  // Every unfinished item is listed; the merged item #104 is not.
  for (const title of ['Add the CSV export button', 'Fix the settings page layout', 'Document the import format', 'Add keyboard shortcuts']) {
    await expect(page.locator(ROW).filter({ hasText: title })).toHaveCount(1)
  }
  await expect(page.locator(ROW).filter({ hasText: 'Rename the sync command' })).toHaveCount(0)

  const response = await page.request.get('/api/v1/factory/work-items?category=all', AS_ADMIN)
  expect(response.ok()).toBe(true)
  const baseline: WorkListResponse = await response.json()
  const team = baseline.items[0].team
  const campaign = { id: 51, team, status: 'active', selector: 'milestone:release-demo' }
  await page.route(url => url.pathname.endsWith('/factory/campaigns') &&
    url.searchParams.get('team_id') === String(team.id), route => route.fulfill({ json: { campaigns: [campaign] } }))
  await page.route(url => url.pathname.endsWith('/factory/work-items') &&
    url.searchParams.get('team_id') === String(team.id), route => {
    const scoped = new URL(route.request().url()).searchParams.get('campaign_id') === String(campaign.id)
    const total = scoped ? 3 : 13
    return route.fulfill({ json: {
      ...baseline, total, has_more: false, next_cursor: null,
      campaign: scoped ? { id: campaign.id, selector: campaign.selector, in_scope: total, done: 2 } : undefined,
      items: Array.from({ length: total }, (_, i) => {
        const row = baseline.items[i % baseline.items.length]
        return { ...row, item: { ...row.item, id: 2500 + i, issue_number: 500 + i, issue_title: 'Work sample ' + i } }
      }),
    } })
  })

  await page.addInitScript(() => {
    const theme = new URLSearchParams(location.search).get('work_test_theme')
    if (theme) localStorage.setItem('theme', theme)
  })
  for (const width of [1440, 390]) {
    for (const theme of ['light', 'dark'] as Theme[]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/work?team_id=' + team.id + '&work_test_theme=' + theme)
      await expect(page.locator('html')).toHaveClass(new RegExp('(^|\\s)' + theme + '(\\s|$)'))
      const scope = page.getByRole('combobox', { name: 'Work scope' })
      await expect(scope).toHaveValue(String(campaign.id))
      await expect(page.getByText('3 items in milestone:release-demo')).toBeVisible()
      await expect(page.locator(ROW)).toHaveCount(3)
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(page.locator('main'))).toEqual([])

      await scope.selectOption('all')
      await expect(page.getByText('13 items, all time')).toBeVisible()
      await expect(page.locator(ROW)).toHaveCount(13)
      await page.goto('/work')
      await expect(scope).toHaveValue('all')
      await expect(page.getByText('13 items, all time')).toBeVisible()
    }
  }
})

test('@active no finished row shows a waiting message', async ({ page }) => {
  await page.goto('/work?category=finished')
  const finished = page.locator(ROW).filter({ hasText: 'Rename the sync command' })
  await expect(finished).toHaveCount(1)
  await expect(finished).not.toContainText(/waiting/i)
})

test('@active scoped Work shows untracked issues and counts in All and Active', async ({ page }) => {
  const response = await page.request.get('/api/v1/factory/work-items?category=all', AS_ADMIN)
  expect(response.ok()).toBe(true)
  const baseline: WorkListResponse = await response.json()
  const { team, repository } = baseline.items[0]
  const camp = { id: 51, team, status: 'active', selector: 'label:release-demo' }
  const notStarted: WorkNotStartedIssue[] = [
    { issue_number: 309, title: 'Needs a dispatch label', reason: 'dispatch_label_missing',
      labels: ['release-demo'], lanes: [], repository: repository.github },
    { issue_number: 310, title: 'Waiting on a data builder', reason: 'waiting_for_builder',
      labels: ['lane:data', 'synth-city-ready'], lanes: ['lane:data'], repository: repository.github },
    { issue_number: 311, title: 'Design work', reason: 'design_label',
      labels: ['synth-city-design'], lanes: [], repository: repository.github },
    { issue_number: 312, title: 'Ready issue', reason: 'ready',
      labels: ['synth-city-ready'], lanes: [], repository: repository.github },
    { issue_number: 313, title: 'Routed to another scope', reason: 'scope_filtered',
      labels: ['synth-city-ready'], lanes: [], repository: repository.github },
  ]
  await page.route(url => url.pathname.endsWith('/factory/campaigns') &&
    url.searchParams.get('team_id') === String(team.id), route => route.fulfill({ json: { campaigns: [camp] } }))
  await page.route(url => url.pathname.endsWith('/factory/work-items') &&
    url.searchParams.get('team_id') === String(team.id), route => {
    const params = new URL(route.request().url()).searchParams
    const scoped = params.get('campaign_id') === String(camp.id)
    const category = params.get('category')
    const total = category === 'all' ? 2 : 1
    return route.fulfill({ json: {
      ...baseline, total, has_more: false, next_cursor: null, items: baseline.items.slice(0, total),
      campaign: scoped ? {
        id: camp.id, selector: camp.selector, in_scope: 7, done: 1,
        not_started: category === 'finished' ? undefined : notStarted,
      } : undefined,
    } })
  })

  await page.goto('/work?team_id=' + team.id)
  const group = page.getByRole('region', { name: 'Not started' })
  await expect(group.getByRole('listitem')).toHaveCount(5)
  const builder = group.getByRole('listitem').filter({ hasText: 'Waiting on a data builder' })
  await expect(builder.getByRole('link', { name: '#310 Waiting on a data builder' })).toHaveAttribute(
    'href', `https://github.com/${repository.github.owner}/${repository.github.name}/issues/310`,
  )
  await expect(builder.getByText('lane:data', { exact: true })).toBeVisible()
  for (const reason of [
    'Ready, waiting for a free builder (lane:data)', 'Not ready (missing dispatch label)',
    'Design label', 'Ready for intake', 'Filtered out by the scope’s rules',
  ]) {
    await expect(group.getByText(reason, { exact: true })).toBeVisible()
  }
  await expect(page.getByText('7 in label:release-demo · 2 work items · 5 not started')).toBeVisible()
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('button', { name: 'Active', exact: true }).click()
  await expect(group.getByRole('listitem')).toHaveCount(5)
  await expect(page.getByText('6 in label:release-demo · 1 work item · 5 not started')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.getByRole('button', { name: 'Finished', exact: true }).click()
  await expect(group).toHaveCount(0)
  await page.getByRole('button', { name: 'All', exact: true }).click()
  await expect(group).toBeVisible()
  await page.getByRole('combobox', { name: 'Work scope' }).selectOption('all')
  await expect(page.getByText('2 items, all time')).toBeVisible()
  await expect(group).toHaveCount(0)
})

// #2710 on the seed's "Chain crew" (seed_chain): #139 waits for two issues. There are two problems: #159 and #160
// wait for each other, and the merge of #116, for which #121 waits, cannot be read.
test('@active the reasons of the real controller lead from the Overview to the filtered Work page', async ({ page }) => {
  const github = 'https://github.com/example-org/chain-shop/issues/'
  const issue = (number: number) =>
    page.getByRole('region', { name: 'Not started' }).getByRole('listitem')
      .filter({ has: page.getByRole('link', { name: new RegExp(`^#${number} `) }) }) // its title
  await page.goto('/?team_id=6')
  const needs = page.getByRole('heading', { name: /^Needs you/ }).locator('xpath=ancestor::section[1]').getByRole('listitem')
  await expect(needs).toContainText(['#159 and #160 wait for each other', 'The merge of #116 cannot be proven'])
  await expect(needs.first().getByRole('link')).toHaveAttribute('href', github + 159)

  await page.goto('/work?team_id=6')
  await expect(issue(139)).toContainText('Waiting for #134 and #91')
  await expect(issue(139).getByRole('link', { name: '#91', exact: true })).toHaveAttribute('href', github + 91)
  await expect(issue(139)).not.toContainText('Ready for intake')

  // The only prepared answer: a list that is shorter than its count. The link leads to the real page with all of them.
  const summaryRead = await page.request.get('/api/v1/agent-teams/presets/6/summary', AS_ADMIN)
  expect(summaryRead.ok()).toBe(true)
  const summary = await summaryRead.json()
  await page.route(url => url.pathname.endsWith('/agent-teams/presets/6/summary'),
    route => route.fulfill({ json: { ...summary, dependency_problems: summary.dependency_problems.slice(0, 1) } }))
  await page.goto('/?team_id=6')
  await expect(needs).toContainText(['#159 and #160 wait for each other', 'And 1 more'])
  await needs.last().getByRole('link').click()
  await expect(issue(159)).toContainText('#159 and #160 wait for each other')
  await expect(issue(160)).toHaveCount(1)
  await expect(issue(121)).toContainText('The merge of #116 cannot be proven')
  await expect(page.getByRole('region', { name: 'Not started' }).getByRole('listitem')).toHaveCount(3) // open work is no problem
})

// #2710: a not-started issue has no details page, so its other blockers open in place.
for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the blockers of waiting work open by keyboard and fit at 1440 and 390 px in ${theme}`, async ({ page }) => {
    await useTheme(page, theme)
    const response = await page.request.get('/api/v1/factory/work-items?category=all', AS_ADMIN)
    expect(response.ok()).toBe(true)
    const baseline: WorkListResponse = await response.json()
    const { team, repository } = baseline.items[0]
    const name = `${repository.github.owner}/${repository.github.name}`
    const blockers: DependencyBlocker[] = [
      ...[12, 14, 15].map(number => ({ repository: name, number, title: `Blocker ${number}`, hidden: false,
        url: `https://github.com/${name}/issues/${number}`, reason: 'blocked', text: `Waiting for #${number}` })),
      { reason: 'blocked', text: 'Waiting for an issue in another repository', hidden: true },
    ]
    const dependencies = { state: 'held' as const, reason: 'blocked', text: blockers[0].text, blockers, read_at: null }
    const issue: WorkNotStartedIssue = { issue_number: 310, title: 'Waits for others', reason: 'ready', labels: [], lanes: [],
      repository: repository.github, dependencies }
    await page.route(url => url.pathname.endsWith('/factory/campaigns') && url.searchParams.get('team_id') === String(team.id),
      route => route.fulfill({ json: { campaigns: [{ id: 51, team, status: 'active', selector: 'label:release-demo' }] } }))
    await page.route(url => url.pathname.endsWith('/factory/work-items') && url.searchParams.get('team_id') === String(team.id),
      route => route.fulfill({ json: { ...baseline, total: 1, has_more: false, next_cursor: null,
        items: [{ ...baseline.items[0], category: 'queued', waiting: null, dependencies }],
        campaign: { id: 51, selector: 'label:release-demo', in_scope: 2, done: 0, not_started: [issue] } } }))
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 844 })
      await page.goto('/work?team_id=' + team.id)
      await expect(page.locator(ROW)).toContainText('Waiting for #12, #14 and 2 more')
      const row = page.getByRole('region', { name: 'Not started' }).getByRole('listitem').first()
      const more = row.getByRole('button', { name: '2 more' })
      await row.getByRole('link', { name: '#14' }).focus()
      await page.keyboard.press('Tab')
      await expect(more).toBeFocused()
      await page.keyboard.press('Enter')
      const rest = row.getByRole('list', { name: 'Other blockers' }).getByRole('listitem')
      await expect(rest).toHaveText(['Waiting for #15 Blocker 15', 'Waiting for an issue in another repository'])
      await expect(rest.getByRole('link')).toHaveCount(1)
      await page.keyboard.press('Tab')
      await expect(rest.getByRole('link')).toBeFocused()
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(page.locator('main'))).toEqual([])
    }
  })
}

for (const theme of ['light', 'dark'] as Theme[]) {
  test(`@active the Work list meets AA contrast and is keyboard reachable in the ${theme} theme`, async ({ page }) => {
    await useTheme(page, theme)
    await page.goto('/work')
    await expect(page.locator(ROW).first()).toBeVisible()
    const failures = await contrastFailures(page.locator('main'))
    expect(failures, JSON.stringify(failures)).toEqual([])
    await expectKeyboardReachable(page, page.locator('main'), 3)
  })
}


for (const width of [1280, 390]) {
  for (const theme of ['light', 'dark'] as Theme[]) {
    test('@active the owner queue persists and fits at ' + width + ' px in ' + theme, async ({ page }) => {
      await page.setViewportSize({ width, height: 900 })
      await useTheme(page, theme)
      const response = await page.request.get('/api/v1/factory/work-items?category=open', AS_ADMIN)
      expect(response.ok()).toBe(true)
      const current: WorkListResponse = await response.json()
      const sample = current.items.find(item => item.owner)
      expect(sample?.owner).toBeTruthy()
      const owner = String(sample!.owner!.slot_id)
      await page.route(url => url.pathname.endsWith('/factory/work-items') &&
        url.searchParams.get('category') === 'queued' && url.searchParams.get('owner_slot_id') === owner,
      route => route.fulfill({ json: {
        ...current, total: 2, next_cursor: null, has_more: false,
        items: [1, 2].map(position => ({
          ...sample!, owner_queue_position: position, category: 'queued',
          item: { ...sample!.item, id: 900 + position, dispatch_status: 'pending' },
        })),
      } }))
      await page.goto('/work')
      await page.getByRole('button', { name: 'Filter', exact: true }).click()
      const select = page.getByRole('combobox', { name: 'Owner', exact: true })
      await select.selectOption(owner)
      await page.getByRole('button', { name: 'Queued', exact: true }).click()
      await expect(page).toHaveURL(/owner_slot_id=\d+/)
      await page.reload()
      await page.getByRole('button', { name: 'Filter', exact: true }).click()
      await expect(select).toHaveValue(owner)
      const rows = page.locator(ROW)
      await expect(rows).toHaveCount(2)
      for (const [index, label] of ['next', '2nd'].entries()) {
        const ordinal = rows.nth(index).getByText(new RegExp('^' + label + '\\b'))
        const { clientWidth, scrollWidth } = await ordinal.evaluate(element => ({
          clientWidth: element.clientWidth,
          scrollWidth: element.scrollWidth,
        }))
        expect(clientWidth, `${label} has room in its row`).toBeGreaterThan(0)
        expect(scrollWidth, `${label} fits without clipping`).toBeLessThanOrEqual(clientWidth)
        await expect(ordinal).toHaveText(label)
      }
      await expect(page.getByText(/^Expected order, recomputed on each poll/)).toBeVisible()
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
      expect(await contrastFailures(page.locator('main'))).toEqual([])
    })
  }
}
