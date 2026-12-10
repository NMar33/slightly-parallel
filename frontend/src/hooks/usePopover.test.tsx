import { act, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { cleanup } from '@testing-library/react'

import { usePopover, type PopoverClose } from './usePopover'

afterEach(cleanup)

function Pop({ onClose }: { onClose: (how: PopoverClose, hadFocus: boolean) => void }) {
  const { open, setOpen, rootRef } = usePopover({ onClose })
  return (
    <div>
      <span ref={rootRef}>
        <button type="button" onClick={() => setOpen(true)}>open</button>
        {open && <input aria-label="inside" />}
      </span>
      <button type="button">elsewhere</button>
    </div>
  )
}

it('closes on Escape and on a click outside, and says how and whether the focus was inside', () => {
  const onClose = vi.fn()
  render(<Pop onClose={onClose} />)
  fireEvent.click(screen.getByText('open'))
  act(() => screen.getByLabelText('inside').focus())
  fireEvent.keyDown(window, { key: 'Escape' })
  expect(screen.queryByLabelText('inside')).toBeNull()
  expect(onClose).toHaveBeenLastCalledWith('escape', true)
  fireEvent.click(screen.getByText('open'))
  fireEvent.mouseDown(screen.getByText('elsewhere'))
  expect(screen.queryByLabelText('inside')).toBeNull()
  expect(onClose).toHaveBeenLastCalledWith('outside', false)
})
