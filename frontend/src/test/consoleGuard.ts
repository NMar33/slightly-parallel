import { format } from 'node:util'
import { afterEach, beforeEach, expect, vi } from 'vitest'

let printed: string[] = []
let awaited: string[] = []

/** The running test prints this on purpose: name a part of the message. */
export function expectConsole(text: string) {
  awaited.push(text)
}

/**
 * Fail a test under `folder` that prints a console error or warning it did
 * not name with expectConsole, or that named one and did not print it.
 */
export function guardConsole(folder: string) {
  const guarded = () => !!expect.getState().testPath?.replaceAll('\\', '/').includes(folder)
  beforeEach(() => {
    printed = []
    awaited = []
    if (!guarded()) return
    for (const level of ['error', 'warn'] as const) {
      vi.spyOn(console, level).mockImplementation((...args) => { printed.push(`console.${level}: ${format(...args)}`) })
    }
  })
  afterEach(() => {
    if (!guarded()) return
    vi.mocked(console.error).mockRestore?.()
    vi.mocked(console.warn).mockRestore?.()
    const unexpected = printed.filter(line => !awaited.some(text => line.includes(text)))
    const missing = awaited.filter(text => !printed.some(line => line.includes(text)))
    expect(unexpected, 'printed without expectConsole').toEqual([])
    expect(missing, 'named with expectConsole but not printed').toEqual([])
  })
}
