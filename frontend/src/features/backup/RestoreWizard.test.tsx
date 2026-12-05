import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { RestoreWizard } from './RestoreWizard'

// #1739 review: the restore goes to the selected registered project, and a refused restore stops the wizard: no
// dependency install, no completion callback.
const backup = { id: 7, name: 'b', scope: 'project', created_at: '2026-12-01T00:00:00Z', size_bytes: 1 }
const plan = {
  backup_id: 7, backup_name: 'b', created_at: '2026-12-01T00:00:00Z', scope: 'project',
  platform_current: 'linux', platform_backup: 'linux', platform_compatible: true, files_to_restore: ['CLAUDE.md'],
  skills_to_restore: [], plugins_to_restore: [], mcp_servers_to_restore: [], dependencies: [{ kind: 'npm', name: 'x', source: 'skill:s' }],
  has_dependencies: true, warnings: [], manual_steps: [],
}

function stubApi(restore: Record<string, unknown>) {
  const calls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    calls.push(url)
    const body = url.includes('/plan') ? plan : url.includes('/restore') ? restore : { success: true, installed: [], failed: [] }
    return new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
  }))
  return calls
}

async function restoreThroughWizard(onRestoreComplete: () => void) {
  render(<RestoreWizard open backup={backup as never} onOpenChange={() => {}} onRestoreComplete={onRestoreComplete}
    projectPath="/srv/app" />)
  const user = userEvent.setup()
  for (let i = 0; i < 4; i++) {
    await user.click(await screen.findByRole('button', { name: 'Next' }))
  }
  await user.click(await screen.findByRole('button', { name: 'Restore Backup' }))
}

describe('the restore wizard', () => {
  afterEach(() => vi.unstubAllGlobals())

  it.each([
    ['restores into the selected project and then installs dependencies', true],
    ['stops after a refused restore', false],
  ])('%s', async (_name, success) => {
    const calls = stubApi({ success, message: success ? 'Restored 1 files' : 'project_path_required', files_restored: success ? 1 : 0,
      files_skipped: 0, dry_run: false, manual_steps: [], dependency_results: [] })
    const done = vi.fn()
    await restoreThroughWizard(done)

    await waitFor(() => expect(calls.some((url) => url.includes('/restore'))).toBe(true))
    expect(calls.find((url) => url.includes('/restore'))).toBe('/api/v1/backup/7/restore?project_path=%2Fsrv%2Fapp')
    await waitFor(() => expect(done).toHaveBeenCalledTimes(success ? 1 : 0))
    expect(calls.some((url) => url.includes('install-dependencies'))).toBe(success)
    if (!success) expect(await screen.findByText('Restore Refused')).toBeTruthy()
  })
})
