import { expect, it, vi } from 'vitest'

it('leaves the console alone outside the guarded folder', () => {
  expect(vi.isMockFunction(console.error)).toBe(false)
  expect(vi.isMockFunction(console.warn)).toBe(false)
})
