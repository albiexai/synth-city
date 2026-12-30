import type { Locator, Page } from '@playwright/test'
import { expect } from '../support/guard'

// Shared steps for the lane C (Audit) journeys.

/** Open Audit; the events load with the signed-in person's session. */
export async function openUnlockedAudit(page: Page, query = ''): Promise<void> {
  await page.goto(`/insights/audit${query}`)
  await expect(page.getByRole('heading', { name: /Audit/ }).first()).toBeVisible()
  await page.waitForLoadState('networkidle').catch(() => undefined)
}

/** The visible text of a region without its technical disclosures ("Technical detail", "All metrics (technical)"). */
export async function plainText(region: Locator): Promise<string> {
  return region.evaluate(root => {
    const clone = root.cloneNode(true) as Element
    clone.querySelectorAll('details').forEach(details => {
      if (/technical/i.test(details.querySelector('summary')?.textContent ?? '')) details.remove()
    })
    return (clone.textContent ?? '').replace(/\s+/g, ' ')
  })
}
