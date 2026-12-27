import { contrastFailures, useTheme, type Theme } from '../support/contrast'
import { expect, test } from '../support/guard'

const admin = {
  id: 21, github_login: 'fixture-admin', github_user_id: 61, display_name: 'Fixture Admin', role: 'admin',
  github_avatar_url: null, is_bootstrap: true, directed_preset_ids: [7], last_signed_in_at: null,
}
const candidate = {
  github_user_id: 48213907, login: 'kchen-dev', name: 'Kai Chen', avatar_url: null, created_at: '2019-01-02T03:04:05Z',
}

for (const width of [1440, 390]) {
  for (const theme of ['light', 'dark'] as const satisfies readonly Theme[]) {
    test(`@active Users fits ${width} px in ${theme} and opens a verified duplicate`, async ({ page, guard }) => {
      await page.setViewportSize({ width, height: 900 })
      await useTheme(page, theme)
      // The instance has no GitHub sign-in, and without it nobody can be added.
      await page.route('**/api/v1/auth/status', async (route) => {
        const response = await route.fetch()
        await route.fulfill({ response, json: { ...await response.json(), github_signin_available: true } })
      })
      await page.route('**/api/v1/auth/me', (route) => route.fulfill({ json: { ...admin, user_id: admin.id, credential: 'session' } }))
      await page.route('**/api/v1/users/github/kchen-dev', (route) => route.fulfill({ json: candidate }))
      await page.route('**/api/v1/users/history', (route) => route.fulfill({ json: {
        removed: [{ id: 18, github_login: 'former-user', display_name: 'Former User', role: 'member',
          removed_at: '2026-12-03T10:00:00Z', removed_by: 'fixture-admin' }],
        next_page: null,
        bootstrap_claim: { github_login: admin.github_login, github_user_id: admin.github_user_id,
          claimed_at: '2026-12-01T10:00:00Z' },
      } }))
      const users = [admin]
      const writes: unknown[] = []
      guard.expectStatus('POST', /\/api\/v1\/users$/, 409)
      await page.route('**/api/v1/users', async (route) => {
        if (route.request().method() === 'POST') {
          writes.push(route.request().postDataJSON())
          if (users.length > 1) {
            await route.fulfill({ status: 409, json: { detail: { code: 'user_exists' } } })
            return
          }
          users.push({
            ...admin, id: 22, github_login: candidate.login, github_user_id: candidate.github_user_id,
            display_name: candidate.name, is_bootstrap: false, role: 'member', directed_preset_ids: [],
          })
          await route.fulfill({ status: 201, json: users[1] })
        } else {
          await route.fulfill({ json: users })
        }
      })

      await page.goto('/users')
      await expect(page.getByRole('heading', { name: 'Users', exact: true })).toBeVisible()
      await expect(page.getByRole('link', { name: 'Users', exact: true })).toBeVisible()
      const directory = width === 390 ? page.getByRole('list', { name: 'Users' }) : page.getByRole('table')
      await expect(directory.getByText('fixture-admin', { exact: true })).toBeVisible()
      if (width !== 390) await expect(directory.getByRole('columnheader', { name: 'Last sign-in (admins only)' })).toBeVisible()
      const history = page.getByRole('region', { name: 'Removed users' })
      await expect(history.getByText('former-user')).toBeVisible()
      await expect(history.getByText(/by fixture-admin/)).toBeVisible()
      const claim = page.getByRole('region', { name: 'Bootstrap claim' })
      await expect(claim.locator('time')).toHaveAttribute('datetime', '2026-12-01T10:00:00Z')
      await expect(claim.getByRole('button', { name: 'Undo claim' })).toHaveCount(0)
      expect(await contrastFailures(history)).toEqual([])
      expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)

      await page.getByRole('button', { name: 'Add user' }).click()
      const dialog = page.getByRole('dialog', { name: 'Add user' })
      await dialog.getByRole('textbox', { name: 'GitHub login' }).fill(candidate.login)
      await dialog.getByRole('button', { name: 'Check account' }).click()
      await expect(dialog.getByText(/GitHub account 48213907/)).toBeVisible()
      expect(writes).toEqual([])
      const bounds = await dialog.boundingBox()
      expect(bounds?.width).toBeLessThanOrEqual(width)
      await dialog.getByRole('button', { name: 'Add kchen-dev' }).click()
      await expect(dialog).toBeHidden()
      await expect(directory.getByText('kchen-dev', { exact: true })).toBeVisible()
      expect(writes).toEqual([{ github_login: candidate.login, github_user_id: candidate.github_user_id, role: 'member' }])

      await page.getByRole('button', { name: 'Add user' }).click()
      await dialog.getByRole('textbox', { name: 'GitHub login' }).fill(candidate.login)
      await dialog.getByRole('button', { name: 'Check account' }).click()
      await expect(dialog.getByText(/GitHub account 48213907/)).toBeVisible()
      expect(writes).toHaveLength(1)
      await dialog.getByRole('button', { name: 'Add kchen-dev' }).click()
      // #2240: the refusal describes the login field, and the refusal with its Open link meets AA contrast.
      const refusal = dialog.getByRole('alert')
      await expect(dialog.getByRole('textbox', { name: 'GitHub login' })).toHaveAccessibleDescription('kchen-dev is already a user. Open kchen-dev')
      await expect(dialog.getByRole('textbox', { name: 'GitHub login' })).toHaveAttribute('aria-invalid', 'true')
      expect((await contrastFailures(refusal)).map(f => `"${f.text}" ${f.ratio}:1`)).toEqual([])
      await refusal.getByRole('button', { name: 'Open kchen-dev' }).click()
      await expect(page.getByRole('dialog', { name: 'Edit kchen-dev' })).toBeVisible()
      await expect(dialog).toBeHidden()
      expect(writes).toHaveLength(2)
    })
  }
}
