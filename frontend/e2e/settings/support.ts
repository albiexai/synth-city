import type { Locator, Page, Route } from '@playwright/test'
import { chooseUnlockEvents, enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'

const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
] as const

type Surface = 'config' | 'permissions' | 'hooks' | 'mcp' | 'statusline'
  | 'commands' | 'memory' | 'skills' | 'agents' | 'output-styles'
  | 'plugins' | 'backup' | 'usage' | 'context' | 'plans'
type Viewport = (typeof viewports)[number]['name']

export async function atDesktopAndPhone(
  page: Page,
  surface: Surface,
  exercise: (viewport: Viewport) => Promise<void>,
) {
  await page.goto('/insights/audit')
  await chooseUnlockEvents(page)
  await enterDirectorKey(page)

  for (const { name, width, height } of viewports) {
    await test.step(`${name} (${width}px)`, async () => {
      await page.setViewportSize({ width, height })
      await page.goto(`/${surface}`)
      await expect(page).toHaveURL(new RegExp(`/harnesses/claude-code/${surface}$`))
      await exercise(name)
    })
  }
}

export async function expectRejectedSave(
  page: Page,
  endpoint: RegExp,
  save: Locator,
  detail: string,
  message = detail,
) {
  await withFailedRequest(page, 'PUT', endpoint, detail, async () => {
    await save.click()
    await expect(page.getByText(message, { exact: true })).toBeVisible()
  })
}

export async function withFailedRequest(
  page: Page,
  method: string,
  endpoint: RegExp,
  detail: string,
  exercise: () => Promise<void>,
) {
  const reject = (route: Route) => {
    if (route.request().method() !== method) return route.fallback()
    return route.fulfill({ status: 500, json: { detail } })
  }

  await page.route(endpoint, reject)
  try {
    await exercise()
  } finally {
    await page.unroute(endpoint, reject)
  }
}
