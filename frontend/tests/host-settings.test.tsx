import { fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { HostSettingsPage } from '@/features/host/HostSettingsPage'
import { flattenNav } from '@/components/layout/navTable'
import { fixtureFetch, jsonResponse, renderRoute } from './helpers/factory'

const auth = vi.hoisted(() => ({ role: 'admin' as 'admin' | 'member' | null, rolePending: false }))
vi.mock('@/features/auth/usePermissions', () => ({ usePermissions: () => auth }))

const limits = {
  free_warning_gib: 20, free_critical_gib: 5, free_warning_percent: 10, free_critical_percent: 3,
  growth_gib_per_day: 50, growth_warning_hours: 12, growth_critical_hours: 1,
  memory_min_mb: 3456, swap_warning_percent: 80,
  hold_free_space: true, hold_free_files: true, hold_read_only: true, hold_growth: true, hold_memory: true, hold_windows: true,
}
const policy = { ...limits, free_warning_gib: 30, hold_memory: false, default_limits: limits,
  added_folders: ['/data/builds'], automatic_folders: [{ role: 'data', path: '/factory/data' }],
  policy_revision: '"first"', stored_policy_in_use: true, repair_guidance: null, sign_of_life_configured: false }
const endpoint = 'health/host/settings'
const save = () => fireEvent.click(screen.getByRole('button', { name: 'Save' }))
const field = (name: string) => screen.getByRole('spinbutton', { name })

beforeEach(() => { auth.role = 'admin'; auth.rolePending = false })
afterEach(() => vi.unstubAllGlobals())

describe('Host limits', () => {
  it('refuses members and unresolved identities before fetching or offering settings', () => {
    const { requests } = fixtureFetch(() => jsonResponse(policy))
    auth.role = 'member'
    const view = renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    expect(screen.getByText(/Only an admin/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Save' })).toBeNull()
    expect(requests).toEqual([])
    expect(flattenNav({ role: 'member' }).some(link => link.href === '/host/settings')).toBe(false)
    expect(flattenNav({ role: 'admin' }).some(link => link.href === '/host/settings')).toBe(true)
    view.unmount()
    auth.role = null; auth.rolePending = true
    renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    expect(requests).toEqual([])
  })

  it('stages configured defaults, preserves folders, and submits just changed fields conditionally', async () => {
    const writes: unknown[] = []
    fixtureFetch((path, _query, options) => {
      expect(path).toBe(endpoint)
      if (options?.method === 'PATCH') {
        expect(new Headers(options.headers).get('If-Match')).toBe(policy.policy_revision)
        const patch = JSON.parse(String(options.body)); writes.push(patch)
        return jsonResponse({ ...policy, ...patch, policy_revision: '"second"' })
      }
      return jsonResponse(policy)
    })
    renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    await screen.findByText('/factory/data')
    expect(field('Free space warning (GiB)')).toHaveValue(30)
    expect(screen.queryByRole('checkbox', { name: 'Windows drive: hold new work at critical' })).toBeNull()
    expect(screen.queryByRole('combobox', { name: 'Drive that holds the Linux disk' })).toBeNull()
    expect(screen.getByText('Sign of life')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Use the default limits' }))
    expect(field('Free space warning (GiB)')).toHaveValue(20)
    expect(screen.getByRole('checkbox', { name: 'Free memory: hold new work at critical' })).toBeChecked()
    expect(screen.getByText('/data/builds')).toBeInTheDocument()
    expect(writes).toEqual([])
    save()
    await waitFor(() => expect(writes).toEqual([{ free_warning_gib: 20, hold_memory: true }]))
    expect(await screen.findByText('Settings saved.')).toBeInTheDocument()
  })

  it('lets an admin below WSL choose the drive letter, or go back to asking Windows', async () => {
    let stored = { ...policy, windows_drive: null as string | null,
      automatic_folders: [{ role: 'windows_drive', path: null as string | null }] }
    const writes: unknown[] = []
    fixtureFetch((_path, _query, options) => {
      if (options?.method === 'PATCH') {
        const patch = JSON.parse(String(options.body)); writes.push(patch)
        stored = { ...stored, ...patch }
      }
      return jsonResponse(stored)
    })
    renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    const drive = await screen.findByRole('combobox', { name: 'Drive that holds the Linux disk' })
    expect(drive).toHaveDisplayValue('Ask Windows')
    fireEvent.change(drive, { target: { value: 'D' } })
    fireEvent.click(screen.getByRole('button', { name: 'Use the default limits' }))
    expect(drive).toHaveDisplayValue('D:') // the drive is not a limit
    save()
    await screen.findByText('Settings saved.')
    fireEvent.change(drive, { target: { value: '' } })
    save()
    await waitFor(() => expect(writes).toEqual([
      { free_warning_gib: 20, hold_memory: true, windows_drive: 'D' }, { windows_drive: '' },
    ]))
  })

  it('shows invalid limits and a server-refused folder without storing an invalid draft', async () => {
    const writes: unknown[] = []
    fixtureFetch((_path, _query, options) => {
      if (options?.method === 'PATCH') { writes.push(JSON.parse(String(options.body))); return jsonResponse({ detail: 'cannot be read' }, 422) }
      return jsonResponse(policy)
    })
    renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    await screen.findByRole('spinbutton', { name: 'Free space warning (GiB)' })
    fireEvent.change(field('Free space warning (GiB)'), { target: { value: '3' } })
    save()
    expect(screen.getByRole('alert')).toHaveTextContent(/warning.*above.*critical/i)
    expect(writes).toEqual([])
    fireEvent.change(field('Free space warning (GiB)'), { target: { value: '30' } })
    fireEvent.change(screen.getByLabelText('Also watch this folder'), { target: { value: '/not-readable' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add folder' }))
    save()
    expect(await screen.findByRole('alert')).toHaveTextContent('cannot be read')
    expect(writes).toEqual([{ added_folders: ['/data/builds', '/not-readable'] }])
    expect(screen.getByText('/not-readable')).toBeInTheDocument()
  })

  it('requires a fresh read after another admin changes the policy', async () => {
    let read = 0
    const writes: unknown[] = []
    fixtureFetch((_path, _query, options) => {
      if (options?.method === 'PATCH') { writes.push(JSON.parse(String(options.body))); return jsonResponse({ detail: 'Host settings changed. Reload current settings before saving.' }, 409) }
      return jsonResponse(++read === 1 ? policy : { ...policy, memory_min_mb: 5000, policy_revision: '"new"' })
    })
    renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
    await screen.findByRole('spinbutton', { name: 'Free space warning (GiB)' })
    fireEvent.change(field('Free space warning (GiB)'), { target: { value: '35' } })
    save()
    expect(await screen.findByRole('alert')).toHaveTextContent(/changed.*reload/i)
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
    expect(writes).toEqual([{ free_warning_gib: 35 }])
    fireEvent.click(screen.getByRole('button', { name: 'Reload settings' }))
    await waitFor(() => expect(field('Free memory critical (MiB)')).toHaveValue(5000))
    expect(field('Free space warning (GiB)')).toHaveValue(30)
  })
})

it('saves a write-only sign-of-life address, tests the saved setting and clears it', async () => {
  const writes: unknown[] = []
  const synthetic = 'https://monitor.example/synthetic-token'
  let configured = false
  fixtureFetch((path, _query, options) => {
    if (path === 'health/host/sign-of-life/test') return jsonResponse({ ok: true })
    expect(path).toBe(endpoint)
    if (options?.method === 'PATCH') {
      const patch = JSON.parse(String(options.body))
      writes.push(patch)
      configured = Boolean(patch.sign_of_life_url)
    }
    return jsonResponse({ ...policy, sign_of_life_configured: configured })
  })
  renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
  const address = await screen.findByLabelText('Secret HTTPS address')
  expect(address).toHaveAttribute('type', 'password')
  fireEvent.change(address, { target: { value: synthetic } })
  expect(screen.getByRole('button', { name: 'Test saved address' })).toBeDisabled()
  save()
  await screen.findByText('Settings saved.')
  expect(writes).toEqual([{ sign_of_life_url: synthetic }])
  expect(address).toHaveValue('')
  fireEvent.click(screen.getByRole('button', { name: 'Test saved address' }))
  expect(await screen.findByText('Test succeeded.')).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Clear saved address' }))
  save()
  await waitFor(() => expect(writes).toEqual([{ sign_of_life_url: synthetic }, { sign_of_life_url: null }]))
})

it('uses a fixed error if a secret address save is refused', async () => {
  const synthetic = 'https://monitor.example/synthetic-token'
  fixtureFetch((_path, _query, options) => options?.method === 'PATCH'
    ? jsonResponse({ detail: synthetic }, 422) : jsonResponse(policy))
  renderRoute(<HostSettingsPage />, '/host/settings', '/host/settings')
  fireEvent.change(await screen.findByLabelText('Secret HTTPS address'), { target: { value: synthetic } })
  save()
  expect(await screen.findByRole('alert')).toHaveTextContent('Host settings could not be saved.')
  expect(screen.getByRole('alert')).not.toHaveTextContent(synthetic)
})
