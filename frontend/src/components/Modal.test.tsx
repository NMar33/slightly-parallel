import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { Modal } from './Modal'

describe('Modal', () => {
  it('closes on a click on the backdrop, not on a press inside released outside', () => {
    const onClose = vi.fn()
    render(<Modal label="Edit" onClose={onClose}><textarea aria-label="text" defaultValue="some words" /></Modal>)
    const scrim = screen.getByRole('presentation')
    // A text selection that starts in the dialog and ends on the backdrop.
    fireEvent.mouseDown(screen.getByLabelText('text'))
    fireEvent.click(scrim)
    expect(onClose).not.toHaveBeenCalled()
    // A plain click on the backdrop.
    fireEvent.mouseDown(scrim)
    fireEvent.click(scrim)
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('from the top is no taller than the page under its top offset; centred keeps its height', () => {
    const { unmount } = render(<Modal label="Top" tone="window" top onClose={() => undefined}>x</Modal>)
    // 48 px above and 16 below a window, 24 below a dialog.
    expect(screen.getByRole('dialog').className).toContain('max-h-[min(92vh,calc(100vh-64px))]')
    unmount()
    const dialog = render(<Modal label="Top" top onClose={() => undefined}>x</Modal>)
    expect(screen.getByRole('dialog').className).toContain('max-h-[min(90vh,calc(100vh-72px))]')
    dialog.unmount()
    render(<Modal label="Centred" tone="window" onClose={() => undefined}>x</Modal>)
    expect(screen.getByRole('dialog').className).toContain('max-h-[92vh]')
    expect(screen.getByRole('dialog').className).not.toContain('calc')
  })
})
