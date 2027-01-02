import { fireEvent, screen, within } from '@testing-library/react'

export const inspector = () => within(screen.getByRole('complementary', { name: /^Details · / }))

/** Opens a place of the team graph in the inspector, the way the operator does. */
export function inspect(hub: string | undefined) {
  fireEvent.click(document.querySelector<HTMLElement>(`[data-direction="${hub}"] button[aria-expanded]`)!)
  return inspector()
}

export const pairLabel = () => document.querySelector<HTMLElement>('[data-route]')!

/** Opens the one pair of places that exchange work. */
export function inspectPair() {
  fireEvent.click(pairLabel())
  return inspector()
}
