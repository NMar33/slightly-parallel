import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { readPreferences, useWindowPreferences } from './WindowSettings'

beforeEach(() => localStorage.clear())
afterEach(() => vi.restoreAllMocks())

it('keeps earlier changes in memory when storage refuses them', () => {
  vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('quota', 'QuotaExceededError') })
  const { result } = renderHook(() => useWindowPreferences())
  act(() => result.current.update({ titleScale: 2 }))
  act(() => result.current.update({ clockZones: ['Asia/Tokyo'] }))
  expect(result.current.prefs).toMatchObject({ titleScale: 2, clockZones: ['Asia/Tokyo'] })
  // Another holder in this page reads the same.
  expect(readPreferences()).toMatchObject({ titleScale: 2, clockZones: ['Asia/Tokyo'] })
  const other = renderHook(() => useWindowPreferences())
  expect(other.result.current.prefs.titleScale).toBe(2)
  // Storage back: the next change writes everything kept so far.
  vi.restoreAllMocks()
  act(() => result.current.update({}))
  expect(JSON.parse(localStorage.getItem('sp-aqua-window-layout')!)).toMatchObject({ titleScale: 2, clockZones: ['Asia/Tokyo'] })
})

it('tells the other holders after a change, also when one of them throws', () => {
  const { result } = renderHook(() => useWindowPreferences())
  const other = renderHook(() => useWindowPreferences())
  const thrower = () => { throw new Error('a listener broke') }
  window.addEventListener('storage', thrower)
  const onError = (event: ErrorEvent) => event.preventDefault()
  window.addEventListener('error', onError)
  act(() => result.current.update({ tabsScale: 1.5 }))
  window.removeEventListener('storage', thrower)
  window.removeEventListener('error', onError)
  expect(other.result.current.prefs.tabsScale).toBe(1.5)
  expect(JSON.parse(localStorage.getItem('sp-aqua-window-layout')!).tabsScale).toBe(1.5)
})
