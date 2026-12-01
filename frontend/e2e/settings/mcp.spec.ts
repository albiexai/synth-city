import { expect, test } from '../support/guard'
import { atDesktopAndPhone } from './support'

test('@active updates a seeded MCP server and shows its failed connection', async ({ page }) => {
  await atDesktopAndPhone(page, 'mcp', async viewport => {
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

    await server.getByRole('button', { name: 'Test', exact: true }).click()
    await expect(page.getByText('Connection failed', { exact: true })).toBeVisible()
    await expect(server.getByRole('alert')).toContainText('project-notes-indexer')
  })
})
