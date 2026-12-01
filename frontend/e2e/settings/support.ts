import type { Page } from '@playwright/test'
import { chooseUnlockEvents, enterDirectorKey } from '../support/director-key'
import { expect, test } from '../support/guard'

const viewports = [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
] as const

type Surface = 'config' | 'permissions' | 'hooks' | 'mcp' | 'statusline'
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
