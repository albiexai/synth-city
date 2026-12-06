import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { INSTANCE_ACCENT_CLASSES } from '@/lib/instanceAccent'

// #2099: the header host badge meets WCAG AA (4.5:1) for every instance accent in both
// themes, so the result never depends on the instance name. The badge text sits on
// bg-<accent>-500/10 composited over the page background.
type Rgb = [number, number, number]

const palette = readFileSync(resolve(__dirname, '../node_modules/tailwindcss/theme.css'), 'utf8')
const css = readFileSync(resolve(__dirname, '../src/index.css'), 'utf8')

const encode = (v: number) => Math.min(1, Math.max(0, v <= 0.0031308 ? 12.92 * v : 1.055 * v ** (1 / 2.4) - 0.055))

function swatch(accent: string, shade: string): Rgb {
  const match = new RegExp(`--color-${accent}-${shade}:\\s*oklch\\(([\\d.]+)%\\s+([\\d.]+)\\s+([\\d.]+)\\)`).exec(palette)
  if (!match) throw new Error(`No ${accent}-${shade} colour in the Tailwind theme`)
  const [L, C, H] = [Number(match[1]) / 100, Number(match[2]), (Number(match[3]) * Math.PI) / 180]
  const [a, b] = [C * Math.cos(H), C * Math.sin(H)]
  const [l, m, s] = [L + 0.3963377774 * a + 0.2158037573 * b, L - 0.1055613458 * a - 0.0638541728 * b, L - 0.0894841775 * a - 1.291485548 * b].map(v => v ** 3)
  return [
    4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s,
  ].map(encode) as Rgb
}

function pageBackground(selector: string): Rgb {
  const block = new RegExp(`${selector}\\s*\\{([^}]*)\\}`).exec(css)
  const token = block && /--background:\s*([\d.]+)\s+([\d.]+)%\s+([\d.]+)%;/.exec(block[1])
  if (!token) throw new Error(`No --background token in ${selector}`)
  const [h, s, l] = [Number(token[1]), Number(token[2]) / 100, Number(token[3]) / 100]
  const f = (n: number) => {
    const k = (n + h / 30) % 12
    return l - s * Math.min(l, 1 - l) * Math.max(-1, Math.min(k - 3, 9 - k, 1))
  }
  return [f(0), f(8), f(4)]
}

function luminance(color: Rgb) {
  const [r, g, b] = color.map(v => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function contrast(a: Rgb, b: Rgb) {
  const [light, dark] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (light + 0.05) / (dark + 0.05)
}

const themes = [
  { theme: 'light', selector: ':root', prefix: '' },
  { theme: 'dark', selector: '\\.dark', prefix: 'dark:' },
]

// Text size and alignment utilities share the `text-` prefix but set no colour.
const NOT_A_COLOUR = /^text-(?:xs|sm|base|lg|\d*xl|left|center|right|justify|start|end|wrap|nowrap|balance|pretty|ellipsis|clip)$/

/**
 * The colour utility for this theme, such as `bg-green-500/10`, with its accent, shade and opacity
 * (1 when none is given). It is null only when the badge sets none. A class this test cannot
 * evaluate, such as `dark:bg-[var(--color-green-300)]`, or a second class for the same property,
 * fails by name, so it never passes as the base colour.
 */
function utility(badge: string, prefix: string, property: string) {
  const classes = badge.split(/\s+/).filter(name => name.startsWith(`${prefix}${property}-`) && !NOT_A_COLOUR.test(name.slice(prefix.length)))
  if (classes.length > 1) throw new Error(`The badge sets ${property} colour twice for this theme: ${classes.join(' ')}`)
  if (classes.length === 0) return null
  const match = new RegExp(`^${prefix}${property}-([a-z]+)-(\\d+)(?:/(\\d+))?$`).exec(classes[0])
  if (!match) throw new Error(`This test cannot evaluate the class ${classes[0]}`)
  return { accent: match[1], shade: match[2], opacity: match[3] === undefined ? 1 : Number(match[3]) / 100 }
}

describe('instance accent badge contrast', () => { // invariant
  const cases = Object.entries(INSTANCE_ACCENT_CLASSES).flatMap(([accent, classes]) => themes.map(t => ({ accent, badge: classes.badge, ...t })))
  it.each(cases)('$accent badge text is at least 4.5:1 in the $theme theme', ({ accent, badge, selector, prefix }) => {
    const text = utility(badge, prefix, 'text')
    // The dark theme uses the base background unless the badge sets a dark one.
    const fill = utility(badge, prefix, 'bg') ?? utility(badge, '', 'bg')
    if (!text) throw new Error(`The ${accent} badge has no text colour for this theme`)
    if (!fill) throw new Error(`The ${accent} badge has no background colour for this theme`)
    const ground = pageBackground(selector)
    const tint = swatch(fill.accent, fill.shade).map((v, i) => v * fill.opacity + ground[i] * (1 - fill.opacity)) as Rgb
    expect(contrast(swatch(text.accent, text.shade), tint)).toBeGreaterThanOrEqual(4.5)
  })
})
