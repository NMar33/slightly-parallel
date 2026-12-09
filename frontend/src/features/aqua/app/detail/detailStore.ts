/**
 * The detail window over the terminal: which panel is open, if any. A
 * title-row square shows its small card on hover; a click opens its panel,
 * a sheet hanging from the title row with more (DetailHost draws it). One
 * panel at a time: a click on its own square closes it, on another square
 * switches to that one's.
 *
 * Kept outside React state so the squares, the host and the window read it
 * without passing it down; the window re-renders on an open or a close only.
 */

import { useSyncExternalStore } from 'react'

/** The panels a square can open; `record` is a task or note opened by its id. */
export type Detail =
  | { kind: 'resources' | 'clock' | 'time' | 'timer' | 'services' | 'usage' }
  | { kind: 'record'; record: { kind: string; id: string } }

export type DetailKind = Detail['kind']

/**
 * How a panel closed, which says where the keyboard goes: Escape gives it
 * back to what opened the panel, the close button, a click on the scrim or
 * on the square give it to the terminal, and a title-row card that opened
 * over it keeps it.
 */
export type DetailClose = 'escape' | 'dismiss' | 'yield'

let shown: Detail | null = null
let opener: HTMLElement | null = null
let closedBy: DetailClose | null = null
const listeners = new Set<() => void>()

const subscribe = (listener: () => void) => {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}
const emit = () => listeners.forEach((listener) => listener())

const same = (a: Detail, b: Detail) => a.kind === b.kind
  && (a.kind !== 'record' || (b.kind === 'record' && a.record.kind === b.record.kind && a.record.id === b.record.id))

/** Open `detail`, closing any other panel; `from` gets the keyboard back on Escape. */
export function openDetail(detail: Detail, from: HTMLElement | null = null) {
  shown = detail
  opener = from
  closedBy = null
  emit()
}

/** Close the open panel, if any. */
export function closeDetail(how: DetailClose = 'dismiss') {
  if (!shown) return
  shown = null
  closedBy = how
  emit()
}

/** A square's click: its own panel closes, any other opens in its place. */
export function toggleDetail(detail: Detail, from: HTMLElement | null = null) {
  if (shown && same(shown, detail)) closeDetail('dismiss')
  else openDetail(detail, from)
}

/** Is a panel open? */
export const detailOpen = () => shown !== null

/** The open panel, read by a component: it re-renders when a panel opens or closes, never otherwise. */
export const useDetail = () => useSyncExternalStore(subscribe, () => shown, () => null)

/**
 * The title row's hover cards wait while a panel is open, and while the
 * host is still placing the keyboard after a close (giving the focus back
 * to a square must not open its card).
 */
export const detailHoldsTitleRow = () => shown !== null || closedBy !== null

/**
 * After a close, once: `place` puts the keyboard where the close says, with
 * the square that opened the panel; then the title row's cards are free again.
 */
export function settleDetail(place: (how: DetailClose, from: HTMLElement | null) => void) {
  if (!closedBy) return
  try { place(closedBy, opener) } finally {
    closedBy = null
    opener = null
  }
}
