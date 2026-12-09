import { act, renderHook } from '@testing-library/react'
import { useState } from 'react'
import { expect, it } from 'vitest'

import { cardHeight, cardShift, useOneTitleCard } from './titleCard'

function useCard(id: string) {
  const [open, setOpen] = useState(false)
  useOneTitleCard(id, open, () => setOpen(false))
  return { open, setOpen }
}

it('keeps one title-row card open: opening one closes the one open before', () => {
  const a = renderHook(() => useCard('a'))
  const b = renderHook(() => useCard('b'))
  const c = renderHook(() => useCard('c'))
  act(() => a.result.current.setOpen(true))
  expect(a.result.current.open).toBe(true)
  act(() => b.result.current.setOpen(true))
  expect([a.result.current.open, b.result.current.open, c.result.current.open]).toEqual([false, true, false])
  act(() => b.result.current.setOpen(false))
  act(() => a.result.current.setOpen(true))
  act(() => c.result.current.setOpen(true))
  expect([a.result.current.open, b.result.current.open, c.result.current.open]).toEqual([false, false, true])
})

it('takes Escape for the open card before the focused element sees it, and leaves Escape alone with no card open', () => {
  const terminal = document.createElement('textarea')
  document.body.append(terminal)
  const seen: string[] = []
  terminal.addEventListener('keydown', (event) => seen.push(event.key))
  terminal.focus()
  const card = renderHook(() => useCard('esc'))
  act(() => card.result.current.setOpen(true))
  // The focus never moved into the card: it is still in the "terminal".
  expect(document.activeElement).toBe(terminal)
  act(() => { terminal.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })) })
  expect(card.result.current.open).toBe(false)
  expect(seen).toEqual([])
  terminal.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }))
  expect(seen).toEqual(['Escape'])
  terminal.remove()
})

it('moves a title-row card inside a narrow window, 8 px from its sides, and leaves one that fits', () => {
  // The timer square's card in a 420 px window: 280 px from x 300 ends at 132 px.
  expect(cardShift(300, 280, 420)).toBe(132 - 300)
  // From the left side: moved right to 8 px.
  expect(cardShift(-20, 190, 420)).toBe(28)
  // It fits: stays.
  expect(cardShift(40, 280, 1000)).toBe(0)
  // Wider than the window: keeps to the left side.
  expect(cardShift(100, 500, 420)).toBe(-92)
  // Not laid out yet.
  expect(cardShift(300, 0, 420)).toBe(0)
})

it('keeps a title-row card above the window\'s bottom, 8 px from it, and never shorter than three lines', () => {
  // The timer square's card under the row of a 420×240 window.
  expect(cardHeight(30, 240)).toBe(202)
  expect(cardHeight(30, 70)).toBe(48)
})

it('leaves an Escape that ends an IME composition to the input method', () => {
  const card = renderHook(() => useCard('ime'))
  act(() => card.result.current.setOpen(true))
  act(() => { document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', isComposing: true, bubbles: true, cancelable: true })) })
  expect(card.result.current.open).toBe(true)
  act(() => { document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true })) })
  expect(card.result.current.open).toBe(false)
})
