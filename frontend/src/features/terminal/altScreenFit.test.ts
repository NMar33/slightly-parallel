import { afterEach, expect, it, vi } from 'vitest'
import type { Terminal } from 'xterm'

// A stand-in with only what keepAltScreenFit reads.
function fake(type: 'normal' | 'alternate', rows: number, core: unknown): Terminal {
  return { rows, buffer: { active: { type } }, _core: core } as unknown as Terminal
}
async function fresh() {
  vi.resetModules()
  return (await import('./altScreenFit')).keepAltScreenFit
}

afterEach(() => vi.restoreAllMocks())

it('does nothing but log one line, once, when xterm no longer has the field', async () => {
  const keep = await fresh()
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
  for (const core of [undefined, {}, { buffers: {} }, { buffers: { alt: {} } }, { buffers: { alt: { lines: { length: 0 } } } }]) {
    expect(() => keep(fake('normal', 26, core))).not.toThrow()
  }
  expect(warn).toHaveBeenCalledTimes(1)
})

it('gives an empty alternate buffer the screen rows while the normal screen shows', async () => {
  const keep = await fresh()
  const lines = { length: 0, maxLength: 29 }
  keep(fake('normal', 26, { buffers: { alt: { lines } } }))
  expect(lines.maxLength).toBe(26)
})

it('leaves an alternate buffer in use, or one holding lines, alone', async () => {
  const keep = await fresh()
  const inUse = { length: 26, maxLength: 29 }
  keep(fake('alternate', 26, { buffers: { alt: { lines: inUse } } }))
  const filled = { length: 3, maxLength: 29 }
  keep(fake('normal', 26, { buffers: { alt: { lines: filled } } }))
  expect([inUse.maxLength, filled.maxLength]).toEqual([29, 29])
})
