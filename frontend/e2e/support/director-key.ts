import type { Page } from '@playwright/test'

// The synthetic Director key of the E2E instance (OPERATOR_TOKEN in
// scripts/e2e-instance.sh). Code and the current UI call it "operator token";
// #518 renames the people-facing text to "Director key". Match both.
export const DIRECTOR_KEY = 'e2e-director-key-0000000000000000'
const DIALOG_NAME = /Operator token|Director key/i
const SUBMIT_NAME = /Use token|Use key|Unlock|Continue/i

/** A refused key is stored while it is checked, so these reads go out with it too. */
export const REFUSED_KEY_READS = /\/api\/v1\/(auth\/me|projects|providers|agent-teams\/presets)$/

/** On the sign-in page, choose the emergency key and submit it. A refused key leaves the dialog open. */
export async function submitKeyOnSignIn(page: Page, key: string = DIRECTOR_KEY): Promise<void> {
  await page.getByRole('button', { name: 'Use the emergency key' }).click()
  const dialog = page.getByRole('dialog', { name: DIALOG_NAME })
  await dialog.locator('input:not([type=checkbox]):not([type=hidden])').first().fill(key)
  await dialog.getByRole('button', { name: SUBMIT_NAME }).click()
}
