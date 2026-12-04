import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

// #510: every text and background token pair meets WCAG AA (4.5:1) in both themes.
const css = readFileSync(resolve(__dirname, '../src/index.css'), 'utf8')

function tokens(selector: string) {
  const block = new RegExp(`${selector}\\s*\\{([^}]*)\\}`).exec(css)
  if (!block) throw new Error(`No ${selector} block in index.css`)
  const result: Record<string, [number, number, number]> = {}
  for (const [, name, h, s, l] of block[1].matchAll(/--([\w-]+):\s*(\d+(?:\.\d+)?)\s+(\d+(?:\.\d+)?)%\s+(\d+(?:\.\d+)?)%;/g))
    result[name] = [Number(h), Number(s), Number(l)]
  return result
}

// Format any thrown value, including a string or null, so a collect-all handler cannot throw itself.
const describeError = (error: unknown) => (error instanceof Error ? error.message : String(error)).split('\n')[0]

function rgb([h, s, l]: [number, number, number]) {
  const saturation = s / 100
  const lightness = l / 100
  const chroma = (1 - Math.abs(2 * lightness - 1)) * saturation
  const x = chroma * (1 - Math.abs(((h / 60) % 2) - 1))
  const m = lightness - chroma / 2
  const [r, g, b] = [[chroma, x, 0], [x, chroma, 0], [0, chroma, x], [0, x, chroma], [x, 0, chroma], [chroma, 0, x]][Math.floor(h / 60) % 6]
  return [r + m, g + m, b + m]
}

function luminance(color: [number, number, number]) {
  const [r, g, b] = rgb(color).map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a: [number, number, number], b: [number, number, number]) {
  const [light, dark] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (light + 0.05) / (dark + 0.05)
}

// [text token, background token]
const pairs: [string, string][] = [
  ['foreground', 'background'],
  ['card-foreground', 'card'],
  ['popover-foreground', 'popover'],
  ['primary-foreground', 'primary'],
  ['secondary-foreground', 'secondary'],
  ['accent-foreground', 'accent'],
  ['destructive-foreground', 'destructive'],
  ['success-foreground', 'success'],
  ['warning-foreground', 'warning'],
  ['info-foreground', 'info'],
  ['muted-foreground', 'background'],
  ['muted-foreground', 'card'],
  ['muted-foreground', 'muted'],
  ['muted-foreground', 'accent'],
  ['primary', 'background'],
  ['primary', 'card'],
  ['primary', 'accent'],
  ['success', 'background'],
  ['success', 'card'],
  ['success', 'accent'],
  ['destructive', 'background'],
  ['destructive', 'card'],
  ['destructive', 'accent'],
]

describe('theme contrast', () => { // invariant
  // One test per theme. Every pair runs, and every failing pair is named, so a failure never hides the pairs after it.
  for (const [theme, selector] of [['light', ':root'], ['dark', '\\.dark']] as const) {
    it(`every ${theme} text and background pair is at least 4.5:1`, () => {
      const failures: string[] = []
      let t: ReturnType<typeof tokens> | undefined
      try {
        t = tokens(selector)
      } catch (error) {
        // A missing theme block fails every pair of that theme, and each pair is named.
        for (const [text, background] of pairs) failures.push(`${text} on ${background}: ${describeError(error)}`)
      }
      if (t) {
        for (const [text, background] of pairs) {
          try {
            if (!t[text] || !t[background]) {
              failures.push(`${text} on ${background}: token missing in the ${theme} theme`)
              continue
            }
            const ratio = contrast(t[text], t[background])
            if (!(ratio >= 4.5)) failures.push(`${text} on ${background}: ${ratio.toFixed(2)}`)
          } catch (error) {
            failures.push(`${text} on ${background}: ${describeError(error)}`)
          }
        }
      }
      expect(failures).toEqual([])
    })
  }

  it('keeps the accent surface calm and distinct from primary and success accents', () => {
    for (const selector of [':root', '\\.dark']) {
      const t = tokens(selector)
      // Accent is a subtle raised surface matching its ground (warm stone / Blue-Hour navy),
      // never a saturated brand or status highlight.
      expect(t.accent[1]).toBeLessThanOrEqual(35)
      expect(t.accent).not.toEqual(t.primary)
      expect(t.accent).not.toEqual(t.success)
    }
  })

  it('decouples brand primary (Signal Orange) from semantic success (AI Teal)', () => {
    for (const selector of [':root', '\\.dark']) {
      const t = tokens(selector)
      expect(t.primary).not.toEqual(t.success)
      expect(Math.abs(t.primary[0] - t.success[0])).toBeGreaterThanOrEqual(60)
    }
  })
})
