/**
 * One card of the title row open at a time. Each card (Services, the
 * clock's, the total's, the timer modes', the health day card) names
 * itself here when it opens; every other open card hears it and closes.
 */

import { createContext, useEffect, useRef } from 'react'

/**
 * Where the keyboard goes back to after a click outside a title-row card:
 * the window's terminal (TermApp's `refocus`). Nothing outside the window.
 */
export const TitleRowRefocus = createContext<() => void>(() => {})

let current = ''
const listeners = new Set<() => void>()
/** What Escape does for each open card; `false`: not this card's, it goes on its way. */
type Escape = () => void | false
const escapes = new Map<string, Escape>()

/**
 * While a card of the title row (or the detail panel under it) is open,
 * Escape is its: caught on the way down (capture, on document), before the
 * terminal or anything with the focus can see it, and stopped there. The
 * terminal must never get that key: in an agent's chat it stops the agent.
 * A card can pass the key on (a dialog open over the detail panel closes
 * first, by its own Escape). With no card open nothing is caught.
 */
function onEscape(event: KeyboardEvent) {
  // An Escape that ends an IME composition is the input method's (as the window's own keys skip composing).
  if (event.key !== 'Escape' || event.isComposing) return
  const escape = escapes.get(current)
  if (!escape || escape() === false) return
  event.preventDefault()
  event.stopPropagation()
}

/** Is a card of the title row open (its Escape caught)? */
export const titleCardOpen = () => escapes.has(current)

/** The card `id` opens: whichever other card is open closes. */
export function claimTitleCard(id: string) {
  if (current === id) return
  current = id
  listeners.forEach((listener) => listener())
}

/**
 * Join the rule: while `open`, this card holds the title row, Escape
 * (`escape`, else `close`) is its own, and it is closed (`close`) when
 * another card opens.
 */
export function useOneTitleCard(id: string, open: boolean, close: () => void, escape?: Escape) {
  const closeRef = useRef(close)
  closeRef.current = close
  const escapeRef = useRef(escape)
  escapeRef.current = escape
  useEffect(() => {
    if (!open) {
      if (current === id) current = ''
      return
    }
    claimTitleCard(id)
    const listener = () => { if (current !== id) closeRef.current() }
    listeners.add(listener)
    if (!escapes.size) document.addEventListener('keydown', onEscape, true)
    escapes.set(id, () => (escapeRef.current ?? closeRef.current)())
    return () => {
      listeners.delete(listener)
      escapes.delete(id)
      if (!escapes.size) document.removeEventListener('keydown', onEscape, true)
    }
  }, [id, open])
}

/** How close a title-row card may come to the window's sides. */
export const CARD_EDGE = 8

/**
 * How far a title-row card moves sideways to stay inside a window `view` px
 * wide: it hangs from `left` and is `width` wide; it moves in from the right
 * side first, and a card wider than the window keeps to its left side. A card
 * not laid out yet (no width) stays put.
 */
export function cardShift(left: number, width: number, view: number, edge = CARD_EDGE): number {
  if (width <= 0) return 0
  const to = Math.max(edge, Math.min(left, view - edge - width))
  return to - left
}

/** The most a title-row card hanging from `top` may take in a window `view` px tall; under it, it scrolls. */
export const cardHeight = (top: number, view: number, edge = CARD_EDGE): number => Math.max(48, view - top - edge)
