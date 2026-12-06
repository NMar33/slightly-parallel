import { beforeAll, describe, expect, it } from 'vitest'
import { DICTS, loadDictionaries } from './index'

/**
 * Every text the code passes to t(), tn() or tc() has a Russian entry in its
 * area's dictionary or in common.json. A file names its area by the scope it
 * imports from (`i18n/scope/<area>`); aliases (`import { t as tr }`) count.
 * Only literal arguments are checked: a t(variable) is the caller's job.
 */
const sources = import.meta.glob<string>(['../**/*.ts', '../**/*.tsx', '!../**/*.test.*', '!../i18n/**'], {
  eager: true, query: '?raw', import: 'default',
})
const files = import.meta.glob<Record<string, unknown>>('./ru/*.json', { eager: true, import: 'default' })
// Use the same area mapping as the app. The release builder runs this
// suite again on the filtered sources, where preview dictionaries are absent.
beforeAll(loadDictionaries)

const IMPORT = /import\s*\{([^}]*)\}\s*from\s*['"](?:\.\.?\/)+i18n(?:\/scope\/(\w+))?['"]/g


function unescape(s: string): string {
  return s.replace(/\\(['"`\\])/g, '$1').replace(/\\n/g, '\n')
}

/** Names this file uses for t, tn and tc. */
function names(spec: string): { t: string[]; tn: string[]; tc: string[] } {
  const out = { t: [] as string[], tn: [] as string[], tc: [] as string[] }
  for (const part of spec.split(',')) {
    const m = part.trim().match(/^(t|tn|tc)(?:\s+as\s+(\w+))?$/)
    if (m) out[m[1] as 't' | 'tn' | 'tc'].push(m[2] ?? m[1])
  }
  return out
}

function keysIn(src: string, spec: string): string[] {
  const n = names(spec)
  const keys: string[] = []
  const lit = String.raw`(['"\x60])((?:\\.|(?!\1).)*?)\1`
  const add = (q: string, raw: string, ctx?: string) => {
    const text = unescape(raw)
    if (q === '`' && text.includes('${')) return   // a template with code inside is not a key
    keys.push(ctx !== undefined ? `${ctx}|${text}` : text)
  }
  for (const fn of n.t) for (const m of src.matchAll(new RegExp(String.raw`(?<![\w.])${fn}\(\s*${lit}`, 'g'))) add(m[1], m[2])
  for (const fn of n.tn) for (const m of src.matchAll(new RegExp(String.raw`(?<![\w.])${fn}\(\s*[^,()]+,\s*${lit}`, 'g'))) add(m[1], m[2])
  for (const fn of n.tc) {
    const re = new RegExp(String.raw`(?<![\w.])${fn}\(\s*['"]([^'"]+)['"]\s*,\s*(['"\x60])((?:\\.|(?!\2).)*?)\2`, 'g')
    for (const m of src.matchAll(re)) add(m[2], m[3], m[1])
  }
  return keys
}

function* scopedKeys(src: string) {
  for (const [, spec, area] of src.matchAll(IMPORT)) {
    for (const key of keysIn(src, spec)) yield { area, key }
  }
}

describe('the Russian dictionary', () => {
  it('has an entry for every t(), tn() and tc() text in the code, in its area or common', () => {
    const common = DICTS.common ?? {}
    const missing: string[] = []
    for (const [file, src] of Object.entries(sources)) {
      for (const { area, key } of scopedKeys(src)) {
        const own = DICTS[area] ?? {}
        const bare = key.includes('|') ? key.slice(key.indexOf('|') + 1) : key
        if (!(key in own) && !(key in common) && !(bare in own) && !(bare in common)) {
          missing.push(`${file.replace('../', 'src/')}: ${key.slice(0, 80)}`)
        }
      }
    }
    expect(missing, `${missing.length} texts without a Russian entry`).toEqual([])
  })

  it('tracks each translation alias in its imported area', () => {
    const src = `
      import { t as shellText } from '../i18n/scope/shell'
      import { t } from '../i18n/scope/system'
      shellText('Shell example')
      t('System example')
    `
    expect([...scopedKeys(src)]).toEqual([
      { area: 'shell', key: 'Shell example' },
      { area: 'system', key: 'System example' },
    ])
  })

  it('gives a plural entry its three forms', () => {
    const bad = Object.values(files).flatMap((d) => Object.entries(d)).filter(([, v]) => v && typeof v === 'object'
      && !['one', 'few', 'many'].every((k) => typeof (v as Record<string, unknown>)[k] === 'string'))
    expect(bad.map(([k]) => k)).toEqual([])
  })

  it('keeps a key in common.json out of the area files, so one word reads one way', () => {
    const twice: string[] = []
    const common = DICTS.common ?? {}
    for (const [path, d] of Object.entries(files)) {
      if (path === './ru/common.json') continue
      for (const k of Object.keys(d)) if (k in common) twice.push(`${path}: ${k}`)
    }
    expect(twice).toEqual([])
  })

  it('sends no toast a bare string: every toast text goes through t() or tn()', () => {
    const bare: string[] = []
    // The first argument a literal, or a literal in a ternary's branch or an option.
    const first = /(?<![\w.])toast(?:\.\w+)?\(\s*(['"\x60])/g
    const branch = /(?<![\w.])toast(?:\.\w+)?\([^()\n]*?[?:]\s*(['"\x60])/g
    for (const [file, src] of Object.entries(sources)) {
      for (const m of [...src.matchAll(first), ...src.matchAll(branch)]) {
        const line = src.slice(0, m.index).split('\n').length
        bare.push(`${file.replace('../', 'src/')}:${line}`)
      }
    }
    expect(bare, `${bare.length} toasts with an untranslated literal`).toEqual([])
  })
})

