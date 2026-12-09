import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { closeDetail, detailHoldsTitleRow, detailOpen, openDetail, settleDetail, toggleDetail, useDetail, type DetailClose } from './detailStore'

afterEach(() => {
  closeDetail('yield')
  settleDetail(() => {})
})

describe('the detail panel store', () => {
  it('holds one panel at a time: another square switches it, its own square closes it', () => {
    expect(detailOpen()).toBe(false)
    toggleDetail({ kind: 'resources' })
    expect(detailOpen()).toBe(true)
    toggleDetail({ kind: 'clock' })
    const { result } = renderHook(() => useDetail())
    expect(result.current).toEqual({ kind: 'clock' })
    act(() => toggleDetail({ kind: 'clock' }))
    expect(result.current).toBeNull()
    expect(detailOpen()).toBe(false)
  })

  it('tells two records apart by their kind and id', () => {
    openDetail({ kind: 'record', record: { kind: 'task', id: 'tk_00000001' } })
    toggleDetail({ kind: 'record', record: { kind: 'task', id: 'tk_00000002' } })
    expect(detailOpen()).toBe(true)
    toggleDetail({ kind: 'record', record: { kind: 'task', id: 'tk_00000002' } })
    expect(detailOpen()).toBe(false)
  })

  it('re-renders a reader on an open and a close only', () => {
    let renders = 0
    renderHook(() => { renders += 1; return useDetail() })
    expect(renders).toBe(1)
    act(() => openDetail({ kind: 'resources' }))
    act(() => closeDetail())
    act(() => closeDetail())
    expect(renders).toBe(3)
  })

  it('holds the title row from the open until the keyboard is placed after the close, then says how it closed and who opened it', () => {
    const square = document.createElement('button')
    openDetail({ kind: 'clock' }, square)
    expect(detailHoldsTitleRow()).toBe(true)
    closeDetail('escape')
    expect(detailHoldsTitleRow()).toBe(true)
    const placed: Array<[DetailClose, HTMLElement | null]> = []
    settleDetail((how, from) => {
      placed.push([how, from])
      // While the keyboard is placed, the row still holds: a focused square must not open its card.
      expect(detailHoldsTitleRow()).toBe(true)
    })
    expect(placed).toEqual([['escape', square]])
    expect(detailHoldsTitleRow()).toBe(false)
    // Once only.
    settleDetail((how) => placed.push([how, null]))
    expect(placed).toHaveLength(1)
  })

  it('closes nothing when nothing is open', () => {
    closeDetail('escape')
    expect(detailHoldsTitleRow()).toBe(false)
  })
})
