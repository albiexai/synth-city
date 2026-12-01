import { expect, test } from '../support/guard'
import { atDesktopAndPhone, withFailedRequest } from './support'

test('@active updates a seeded MCP server and scopes its connection actions', async ({ page, guard }) => {
  const listEndpoint = /\/api\/v1\/mcp\/servers(?:\?|$)/
  const readFailure = 'Could not load servers for the selected project'
  guard.expectStatus('GET', listEndpoint, 500)

  await atDesktopAndPhone(page, 'mcp', async viewport => {
    const project = page.getByLabel('Project', { exact: true })
    const folders = project.locator('optgroup[label="Team members\' folders"] option')
    await expect(folders.nth(1)).toBeAttached()
    const folder = await folders.first().getAttribute('value')
    const otherFolder = await folders.nth(1).getAttribute('value')
    expect(folder, 'a seeded team folder').toBeTruthy()
    expect(otherFolder, 'a second seeded team folder').toBeTruthy()
    await project.selectOption(folder!)
    await expect(project).toHaveValue(folder!)

    const server = page.getByRole('button', { name: 'View details for project-notes' })
    const edit = page.getByRole('dialog', { name: 'Edit MCP Server' })
    const args = edit.getByLabel('Arguments', { exact: true })
    const before = viewport === 'desktop' ? './docs' : './handbook'
    const after = viewport === 'desktop' ? './handbook' : './guides'
    const openEdit = async () => {
      await server.click()
      await page.getByRole('dialog').getByRole('button', { name: 'Edit', exact: true }).click()
      await expect(edit.getByLabel('Command *', { exact: true })).toHaveValue(/\/project-notes-indexer$/)
    }

    await expect(server).toBeVisible()
    await openEdit()
    await expect(args).toHaveValue(`--index ${before}`)
    await args.fill(`--index ${after}`)
    await edit.getByRole('button', { name: 'Save Changes', exact: true }).click()
    await expect(edit).toBeHidden()
    await page.reload()
    await openEdit()
    await expect(args).toHaveValue(`--index ${after}`)
    await edit.getByRole('button', { name: 'Cancel' }).click()

    const expectScopedTest = async (click: () => Promise<void>, expectedPath = folder) => {
      const [request] = await Promise.all([
        page.waitForRequest(request => request.method() === 'POST' &&
          new URL(request.url()).pathname === '/api/v1/mcp/servers/project-notes/test'),
        click(),
      ])
      expect(new URL(request.url()).searchParams.get('project_path')).toBe(expectedPath)
    }

    await expectScopedTest(() => server.getByRole('button', { name: 'Test', exact: true }).click())
    await expect(page.getByText('Connection failed', { exact: true })).toBeVisible()
    await expect(server.getByRole('alert')).toContainText('project-notes-indexer')

    await server.press('Enter')
    const detail = page.getByRole('dialog', { name: 'project-notes' })
    await expectScopedTest(() => detail.getByRole('button', { name: 'Test Connection', exact: true }).click())
    await expect(detail.getByRole('alert')).toContainText('project-notes-indexer')

    await page.keyboard.press('Escape')
    await expect(detail).toBeHidden()
    await withFailedRequest(page, 'GET', listEndpoint, readFailure, async () => {
      await project.selectOption(otherFolder!)
      await expect(project).toHaveValue(otherFolder!)
      await expect(page.getByText(readFailure, { exact: true }).first()).toBeVisible()
      await expect(server).toHaveCount(0)
    })
    await page.getByRole('button', { name: 'Refresh', exact: true }).click()
    await expect(server).toBeVisible()
    await expectScopedTest(() => server.getByRole('button', { name: 'Test', exact: true }).click(), otherFolder)

    if (viewport === 'phone') {
      await server.press('Enter')
      page.once('dialog', dialog => dialog.accept())
      const [removed] = await Promise.all([
        page.waitForResponse(response => response.request().method() === 'DELETE' &&
          new URL(response.url()).pathname === '/api/v1/mcp/servers/project-notes'),
        detail.getByRole('button', { name: 'Delete', exact: true }).click(),
      ])
      const params = new URL(removed.url()).searchParams
      expect(params.get('scope')).toBe('user')
      expect(params.get('config_origin')).toBe('global')
      expect(params.get('project_path')).toBe(otherFolder)
      expect(removed.status()).toBe(204)
      await expect(server).toHaveCount(0)
    }
  })
})
