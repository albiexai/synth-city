import { test as bare, type Page, type Response } from '@playwright/test'
import { expect, test } from '../support/guard'
import { summaryRoute, type FlickerPhase } from '../support/route-fetch'

// #698: a routine background refresh must not change a Factory screen. The
// shared read store polls every 15, 30 or 60 seconds (#1648). With data already shown, nothing
// may appear and then disappear, nothing may shift, and nothing may be
// announced to a screen reader.
// #1648: a window holds two complete polls of every read that the screen polls in the background, and the journey
// counts the successful responses of each: it fails when a read answers fewer than twice, because a window that saw
// no background poll proves nothing. Most screens run the page's own timers with a page clock, so the window needs
// no two-minute wait. The Overview shows server data that expires (team observations carry a validity time that the
// server sets in real time), so a clock that jumps ahead makes the page show its expiry notices, which the next poll
// clears. That is the clock's doing, not a flicker, so the Overview waits in real time.
// The seed has no user input here, so every layout shift counts. The limit is
// 0.001 in total. Only the text of relative times may change between polls.
// Text that changes and then changes back is a flicker too, for example labels
// that briefly read "Previous phase" while a refresh is in flight.

// Each read of a screen that polls in the background, counted by itself (one regular expression for the request
// path and query). A window must see at least two successful answers of the SAME request for each of them.
const READS = {
  // 30 seconds
  overview: /^\/api\/v1\/factory\/overview(\?|$)/,
  workList: /^\/api\/v1\/factory\/work-items(\?|$)/,
  workDetail: /^\/api\/v1\/factory\/work-items\/1(\?|$)/,
  // The results table of the Repositories page: every query except the selector's.
  repositoryTable: /^\/api\/v1\/factory\/repositories(\?(?!limit=100$).*)?$/,
  repositoryDetail: /^\/api\/v1\/factory\/repositories\/1(\?|$)/,
  // 15 seconds
  summary: /^\/api\/v1\/agent-teams\/presets\/\d+\/summary/,
  progress: /\/progress$/,
  // 60 seconds: the repository selector and the teams roster
  selector: /^\/api\/v1\/factory\/repositories\?limit=100$/,
  roster: /^\/api\/v1\/agent-teams\/presets$/,
} as const
type ReadName = keyof typeof READS

// `polled` names the reads of a screen that poll in the background. `clock` is false where the page shows data that
// expires in real time (see above).
const SCREENS = [
  { name: 'Overview', route: '/', heading: 'Overview', clock: false, polled: ['overview', 'summary', 'selector', 'roster'] },
  { name: 'Work', route: '/work', heading: 'Work', clock: true, polled: ['workList', 'selector', 'roster'] },
  // Item 1 is #101: a dispatched item, so the page shows the progress panel.
  { name: 'Work item', route: '/work/1', heading: /#101/, clock: true, polled: ['workDetail', 'progress'] },
  { name: 'Repositories', route: '/repositories', heading: 'Repositories', clock: true, polled: ['repositoryTable', 'selector'] },
  { name: 'Repository', route: '/repositories/1', heading: /example-org\/sample-app/, clock: true, polled: ['repositoryDetail'] },
] as const satisfies readonly { name: string; route: string; heading: string | RegExp; clock: boolean; polled: readonly ReadName[] }[]

/**
 * The most answers that one request of a read got in a window. Counting per request, not over all of them, means
 * that one answer from each of two teams is not two answers of a summary.
 */
function pollAnswers(counts: ReadonlyMap<string, number>, pattern: RegExp): number {
  let most = 0
  for (const [key, count] of counts) if (pattern.test(key)) most = Math.max(most, count)
  return most
}

/** The polled reads that answered fewer than twice. */
function missingPolls(counts: ReadonlyMap<string, number>, polled: readonly ReadName[]): { read: ReadName; answers: number }[] {
  return polled.map(read => ({ read, answers: pollAnswers(counts, READS[read]) })).filter(({ answers }) => answers < 2)
}

const SHIFT_LIMIT = 0.001
// Two full polls of the slowest read on these screens (60 seconds: the repositories and the teams list), and a margin.
const WATCH_VIRTUAL_MS = 2 * 60_000 + 2_000
// The Overview waits in real time. A cycle that only compares data (stabilization) needs two polls of its 30-second
// read; the measured window needs two polls of its 60-second reads as well.
const SETTLE_REAL_MS = 2 * 30_000 + 2_000
const MEASURE_REAL_MS = 2 * 60_000 + 2_000
// The clock moves in small steps with a real pause after each: a poll sets its next timer only when its answer
// arrives, so one long jump would fire a single poll.
const STEP_MS = 5_000
const STEP_PAUSE_MS = 200

/** One watch window: page time with a page clock, real time without one. */
async function advanceWindow(page: Page, screen: { clock: boolean }, kind: 'settle' | 'measure'): Promise<void> {
  if (screen.clock) await advance(page, WATCH_VIRTUAL_MS)
  else await page.waitForTimeout(kind === 'measure' ? MEASURE_REAL_MS : SETTLE_REAL_MS)
}

/** Run the page's timers for `ms` of page time and let the answers arrive and render. */
async function advance(page: Page, ms: number): Promise<void> {
  for (let elapsed = 0; elapsed < ms; elapsed += STEP_MS) {
    await page.clock.runFor(STEP_MS)
    await page.waitForTimeout(STEP_PAUSE_MS)
  }
  await page.waitForLoadState('networkidle')
}

type Watched = { shift: number; transient: string[]; announced: string[] }

/** Start the observers in the page. Call `read()` later to get the result. */
async function watch(page: Page): Promise<void> {
  await page.evaluate(() => {
    const previous = window as unknown as { __flickerStop?: () => void }
    previous.__flickerStop?.()
    const state = { shift: 0, transient: [] as string[], announced: [] as string[] }
    const added = new WeakSet<Node>()
    // Each text node's values in this window. Digits are masked, so clocks and
    // relative times that tick are one value.
    const texts = new WeakMap<Node, string[]>()
    const mask = (value: string | null) => (value ?? '').replace(/\d/g, '#').trim()
    const noteText = (node: Node, before: string | null) => {
      const seen = texts.get(node) ?? [mask(before)]
      const now = mask(node.textContent)
      if (now === seen[seen.length - 1]) return
      if (seen.includes(now)) state.transient.push(`text "${seen[seen.length - 1].slice(0, 60)}"`)
      seen.push(now)
      texts.set(node, seen)
    }
    const describe = (element: Element) => {
      const text = (element.textContent ?? '').replace(/\s+/g, ' ').trim().slice(0, 60)
      return `<${element.tagName.toLowerCase()}> "${text}"`
    }
    const each = (node: Node, visit: (element: Element) => void) => {
      if (node.nodeType !== Node.ELEMENT_NODE) return
      visit(node as Element)
      ;(node as Element).querySelectorAll('*').forEach(visit)
    }
    const shifts = new PerformanceObserver(list => {
      for (const entry of list.getEntries() as unknown as { value: number; hadRecentInput: boolean }[]) {
        if (!entry.hadRecentInput) state.shift += entry.value
      }
    })
    shifts.observe({ type: 'layout-shift', buffered: false })
    const mutations = new MutationObserver(records => {
      for (const record of records) {
        if (record.type === 'characterData') { noteText(record.target, record.oldValue); continue }
        record.addedNodes.forEach(node => {
          each(node, element => {
            added.add(element)
            // A polite live region announces the text that appears in it.
            const live = element.closest('[aria-live]:not([aria-live="off"]), [role="status"], [role="alert"]')
            const role = live?.getAttribute('role')
            if (live && role !== 'alert') state.announced.push(describe(element))
          })
          if (node.nodeType === Node.TEXT_NODE && node.parentElement) {
            const live = node.parentElement.closest('[aria-live]:not([aria-live="off"]), [role="status"]')
            if (live) state.announced.push(`text "${(node.textContent ?? '').trim().slice(0, 60)}"`)
          }
        })
        record.removedNodes.forEach(node => {
          each(node, element => {
            if (added.has(element)) state.transient.push(describe(element))
          })
        })
      }
    })
    mutations.observe(document.body, { childList: true, subtree: true, characterData: true, characterDataOldValue: true })
    previous.__flickerStop = () => { shifts.disconnect(); mutations.disconnect() }
    ;(window as unknown as { __flicker: typeof state }).__flicker = state
  })
}

/** Record every label and disabled state of the "Refresh progress" button. */
async function watchProgressButton(page: Page): Promise<void> {
  await page.evaluate(() => {
    const button = [...document.querySelectorAll('main button')]
      .find(element => /^Refresh(ing)?/.test(element.textContent ?? ''))
    if (!button) throw new Error('The Refresh progress button is missing')
    const stop = window as unknown as { __buttonStop?: () => void }
    stop.__buttonStop?.()
    const seen = new Set<string>()
    const note = () => seen.add(`${(button.textContent ?? '').trim()}|${(button as HTMLButtonElement).disabled ? 'disabled' : 'enabled'}`)
    note()
    const mutations = new MutationObserver(note)
    mutations.observe(button, { childList: true, subtree: true, characterData: true, attributes: true })
    stop.__buttonStop = () => mutations.disconnect()
    ;(window as unknown as { __button: Set<string> }).__button = seen
  })
}

async function readProgressButton(page: Page): Promise<string[]> {
  return page.evaluate(() => [...(window as unknown as { __button: Set<string> }).__button])
}

async function read(page: Page): Promise<Watched> {
  return page.evaluate(() => (window as unknown as { __flicker: Watched }).__flicker)
}

// A flicker is a visible change that a refresh causes when the data is the same.
// If a polled answer itself changed during the window (for example a slow host
// made one summary report itself incomplete), the page shows the new data and
// that is correct. Such a window proves nothing, so the journey watches again.
const ATTEMPTS = 3
// Timestamps and the seconds counter of a relative time change by themselves.
const TIME = /\d{4}-\d\d-\d\d[T ][\d:.]+(?:Z|[+-]\d\d:\d\d)?|"elapsed_seconds":\s*\d+/g

/** The last masked body seen for each API read on one page. */
type BodyBaseline = Map<string, string>

/**
 * Collect the masked body of every API read until `stop()` is called. The
 * collection starts from `baseline`, the last body seen for each read before
 * this window, and keeps it updated: a read whose body differs from what the
 * previous window rendered is therefore reported as changed data, even when
 * it only arrives once, on the first poll of this window.
 */
function trackBodies(page: Page, baseline: BodyBaseline) {
  const bodies = new Map([...baseline].map(([key, body]) => [key, new Set([body])]))
  // Successful GET answers in this window, by path and query: the background polls that it saw.
  const counts = new Map<string, number>()
  const onResponse = async (response: Response) => {
    const request = response.request()
    if (request.method() !== 'GET' || !response.url().includes('/api/v1/') || response.status() !== 200) return
    const body = await response.text().catch(() => null)
    if (body === null) return
    const key = new URL(response.url()).pathname + new URL(response.url()).search
    counts.set(key, (counts.get(key) ?? 0) + 1)
    const masked = body.replace(TIME, 'T')
    baseline.set(key, masked)
    bodies.set(key, (bodies.get(key) ?? new Set()).add(masked))
  }
  page.on('response', onResponse)
  return { bodies, counts, stop: () => page.off('response', onResponse) }
}

/** One unmeasured poll cycle, as a comparable snapshot of its masked bodies. */
async function pollCycleSnapshot(page: Page, screen: { clock: boolean }, baseline: BodyBaseline): Promise<string> {
  const { bodies, stop } = trackBodies(page, baseline)
  await advanceWindow(page, screen, 'settle')
  stop()
  return [...bodies]
    .map(([key, set]) => `${key}\n${[...set].sort().join('\n')}`)
    .sort()
    .join('\n---\n')
}

// Measuring from the first render is not enough: a slow first read can still
// complete at the first background poll, and that new data correctly grows the
// page and shifts what is below it (#847). So first wait for a stable state:
// fonts settled, then unmeasured poll cycles until two consecutive cycles
// produce identical masked body sets. Masking can only hide timestamp/elapsed
// fields, so a change in any other field breaks the equality and keeps the
// cycles running. If the cycles never agree, stop anyway: the measured window
// then runs and its changed-data assertion reports the changing data instead
// of passing quietly. The baseline of last-seen bodies is kept across
// stabilization and every measured window, so a body that only completes on
// the first measured poll still counts as changed data and that window is
// re-watched instead of blaming its shift on the poll.
async function stabilize(page: Page, screen: { clock: boolean }, baseline: BodyBaseline): Promise<void> {
  await page.evaluate(() => document.fonts.ready.then(() => undefined))
  let previous: string | null = null
  for (let cycle = 0; cycle < ATTEMPTS; cycle++) {
    const current = await pollCycleSnapshot(page, screen, baseline)
    if (current === previous) break
    previous = current
  }
  // Let the last cycle's answers render before the observers start.
  await page.waitForLoadState('networkidle')
}

async function watchWindow(page: Page, screen: (typeof SCREENS)[number], baseline: BodyBaseline) {
  const { bodies, counts, stop } = trackBodies(page, baseline)
  await watch(page)
  if (screen.name === 'Work item') await watchProgressButton(page)
  // The Work item page reads its progress every 15 seconds. Wait for one.
  const progress = screen.name === 'Work item'
    ? page.waitForResponse(response => /\/progress$/.test(response.url()), { timeout: 20_000 })
    : Promise.resolve(null)
  await advanceWindow(page, screen, 'measure')
  // Read after the page has rendered the progress answer, not the moment it arrives.
  if (await progress) await page.waitForTimeout(1_000)
  const result = await read(page)
  const buttons = screen.name === 'Work item' ? await readProgressButton(page) : null
  stop()
  const changed = [...bodies].filter(([, set]) => set.size > 1).map(([key]) => key)
  // The polled reads of this screen that did not answer twice in this window (none, when the window proves its point).
  const missing = missingPolls(counts, screen.polled)
  return { result, buttons, changed, missing, counts }
}

async function expectNoFlicker(page: Page, screen: (typeof SCREENS)[number], beforeMeasured?: () => void) {
  if (screen.clock) await page.clock.install()
  await page.goto(screen.route)
  await expect(page.getByRole('heading', { name: screen.heading, exact: typeof screen.heading === 'string' }).first()).toBeVisible()
  // Settled: no loading text, and the first reads are done.
  await expect(page.locator('main').getByText(/^Loading/)).toHaveCount(0)
  await page.waitForLoadState('networkidle')
  await page.waitForTimeout(1_500)
  // Stable: the same masked data has rendered through two whole poll cycles.
  // The baseline starts empty for this page and is carried into every window.
  const baseline: BodyBaseline = new Map()
  await stabilize(page, screen, baseline)
  beforeMeasured?.()

  let watched = await watchWindow(page, screen, baseline)
  for (let attempt = 1; attempt < ATTEMPTS && watched.changed.length; attempt++) watched = await watchWindow(page, screen, baseline)
  const { result, buttons, changed, missing } = watched

  // The window saw at least two completed background polls of every polled read of this screen.
  expect.soft(missing, `polled reads of ${screen.route} that answered fewer than twice in the measured window`).toEqual([])
  expect.soft(changed, `the polled data kept changing in ${ATTEMPTS} windows on ${screen.route}`).toEqual([])
  expect.soft(result.transient, `elements that appeared and then disappeared on ${screen.route}`).toEqual([])
  expect.soft(result.announced, `text added to a live region on ${screen.route}`).toEqual([])
  expect.soft(result.shift, `layout shift on ${screen.route}`).toBeLessThanOrEqual(SHIFT_LIMIT)
  // An automatic poll leaves the button label and state alone.
  if (buttons) expect.soft(buttons, 'labels and states of the Refresh progress button').toEqual(['Refresh progress|enabled'])
}

for (const screen of SCREENS) {
  test(`@active ${screen.name} shows no flicker during two background polls`, async ({ page }) => {
    // Stabilization adds up to ATTEMPTS unmeasured poll cycles before the
    // measured windows, so the journey needs a larger time budget than before.
    test.setTimeout(screen.clock ? 240_000 : 600_000)
    await expectNoFlicker(page, screen)
  })
}

// Regression for #847 F1: a summary that only completes on the first measured
// poll changes the data, so that window proves nothing and must be re-watched
// instead of reporting its legitimate data-driven shift as flicker. The route
// below serves emptied summaries until the measured windows start, then serves
// the real summaries, so the completion lands exactly on the first measured poll.
test('@active Overview re-watches when a summary completes on the first measured poll', async ({ page }) => {
  test.setTimeout(600_000)
  // One reset of the summary read is retried before the measured windows only
  // (#916). In the measured windows a reset fails the journey.
  const phase: FlickerPhase = { measured: false }
  await page.route('**/api/v1/agent-teams/presets/*/summary', summaryRoute(phase))
  await expectNoFlicker(page, SCREENS[0], () => { phase.measured = true })
})

// The counter must be able to fail. These cases need no browser: they feed it answer counts, keyed by request.
bare('@active the poll counter reports a read that answered only once, and does not pool the requests of a read', () => {
  const key = (path: string, count: number): [string, number] => [path, count]
  // Two answers of the results table and none of the selector: the table must not stand in for the selector.
  const tableOnly = new Map([key('/api/v1/factory/repositories?category=open', 2)])
  expect(missingPolls(tableOnly, ['repositoryTable', 'selector']).map(({ read }) => read)).toEqual(['selector'])
  // One answer of the selector only: still missing.
  const oneSelector = new Map([key('/api/v1/factory/repositories?limit=100', 1), key('/api/v1/factory/repositories?category=open', 3)])
  expect(missingPolls(oneSelector, ['repositoryTable', 'selector'])).toEqual([{ read: 'selector', answers: 1 }])
  // One summary answer from each of two teams is not two answers of a summary.
  const twoTeams = new Map([key('/api/v1/agent-teams/presets/1/summary', 1), key('/api/v1/agent-teams/presets/4/summary', 1)])
  expect(missingPolls(twoTeams, ['summary'])).toEqual([{ read: 'summary', answers: 1 }])
  // Two answers of one summary, and two of each of the others, pass.
  const complete = new Map([
    key('/api/v1/agent-teams/presets/1/summary', 2), key('/api/v1/agent-teams/presets/4/summary', 1),
    key('/api/v1/factory/repositories?limit=100', 2), key('/api/v1/agent-teams/presets', 2), key('/api/v1/factory/overview', 2),
  ])
  expect(missingPolls(complete, ['overview', 'summary', 'selector', 'roster'])).toEqual([])
})

// The same control in a browser: the Work screen with its repository selector answering once, then failing. The
// window must report the selector as missing and nothing else.
test('@active a window that is denied the selector\'s second answer reports it as missing', async ({ page, guard }) => {
  test.setTimeout(240_000)
  const screen = SCREENS[1]
  let selectorRequests = 0
  // The guard matches the whole URL, the counter only its path and query.
  guard.expectStatus('GET', /\/api\/v1\/factory\/repositories\?limit=100$/, 503)
  await page.route('**/api/v1/factory/repositories?limit=100', route => {
    selectorRequests += 1
    // The first request is the page's own read. The second is the first background poll: answered. Later ones fail.
    return selectorRequests <= 2 ? route.continue() : route.fulfill({ status: 503, json: { detail: 'Unavailable' } })
  })
  await page.clock.install()
  await page.goto(screen.route)
  await expect(page.getByRole('heading', { name: screen.heading, exact: true }).first()).toBeVisible()
  await expect(page.locator('main').getByText(/^Loading/)).toHaveCount(0)
  await page.waitForLoadState('networkidle')
  const { missing } = await watchWindow(page, screen, new Map())
  expect(missing.map(({ read }) => read), 'only the selector is missing').toEqual(['selector'])
  expect(missing[0].answers).toBe(1)
})
