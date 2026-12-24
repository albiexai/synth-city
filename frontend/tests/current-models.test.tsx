import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest'
import { GeneralCard } from '../src/features/config/settings/cards/GeneralCard'
import { getModelColor, shortenModelName } from '../src/features/usage/utils'

// JSDOM lacks the browser methods used by Radix's real Select interaction.
const browserMethods = ['hasPointerCapture', 'scrollIntoView'] as const
const descriptors = browserMethods.map(name => Object.getOwnPropertyDescriptor(HTMLElement.prototype, name))
beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, 'hasPointerCapture', { configurable: true, value: () => false })
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => undefined })
})
afterAll(() => {
  browserMethods.forEach((name, index) => {
    if (descriptors[index]) Object.defineProperty(HTMLElement.prototype, name, descriptors[index]!)
    else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[name]
  })
})
afterEach(cleanup)

function renderSettings(model: string) {
  const getSetting = <T,>(key: string, fallback: T) => (key === 'model' ? model as T : fallback)
  render(<GeneralCard getSetting={getSetting} updateSetting={() => undefined} />)
  return screen.getByRole('combobox', { name: 'Model' })
}

describe('current models', () => {
  it('offers the current models and no retired one in Settings', async () => {
    await userEvent.click(renderSettings(''))
    const offered = screen.getAllByRole('option').map(option => option.textContent)
    expect(offered.slice(0, 4)).toEqual(
      ['Claude Opus 5.6', 'Claude Sonnet 5.6', 'Claude Haiku 5.5', 'Claude Fable 5.2'])
    expect(offered).not.toContain('Claude Sonnet 4.5')
    expect(offered.filter(label => label?.startsWith('Claude 3.5'))).toEqual([])
  })

  it('still shows a saved model that the menu does not list', () => {
    expect(renderSettings('claude-sonnet-4-5-20250929')).toHaveTextContent('claude-sonnet-4-5-20250929')
  })

  it('colours a model by its family and drops its date from the short name', () => {
    expect(getModelColor('claude-opus-5-6')).not.toBe(getModelColor('claude-sonnet-5-6'))
    expect(getModelColor('claude-opus-9-0')).toBe(getModelColor('claude-opus-5-6'))
    const families = ['claude-opus-5-6', 'claude-sonnet-5-6', 'claude-haiku-5-5', 'claude-fable-5-2',
      'gpt-6.3-astra', 'another-model']
    expect(new Set(families.map(getModelColor)).size).toBe(families.length)
    expect(shortenModelName('claude-haiku-4-5-20251001')).toBe('haiku-4-5')
    expect(shortenModelName('claude-sonnet-4-20250514')).toBe('sonnet-4')
    expect(shortenModelName('claude-opus-4-5@20251101')).toBe('opus-4-5')
  })
})
