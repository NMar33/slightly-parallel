import { useEffect, useRef, useState } from 'react'

/** How a popover was closed from outside its own controls. */
export type PopoverClose = 'outside' | 'escape'

/**
 * A small popover's open state: a click outside its root closes it, and so
 * does Escape — unless the panel owns Escape itself (a dialog hook mounted
 * with it), then pass `{ escape: false }`. Put `rootRef` on the element
 * that holds both the trigger and the panel. `onClose` hears how it closed
 * and whether the focus was inside, to give the focus back.
 */
export function usePopover<T extends HTMLElement = HTMLSpanElement>({ escape = true, onClose }: {
  escape?: boolean; onClose?: (how: PopoverClose, hadFocus: boolean) => void
} = {}) {
  const [open, setOpen] = useState(false)
  const rootRef = useRef<T>(null)
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  useEffect(() => {
    if (!open) return
    const close = (how: PopoverClose) => {
      const hadFocus = !!rootRef.current?.contains(document.activeElement)
      setOpen(false)
      onCloseRef.current?.(how, hadFocus)
    }
    const onDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) close('outside')
    }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') close('escape') }
    document.addEventListener('mousedown', onDown)
    if (escape) window.addEventListener('keydown', onKey)
    return () => {
      document.removeEventListener('mousedown', onDown)
      if (escape) window.removeEventListener('keydown', onKey)
    }
  }, [open, escape])
  return { open, setOpen, rootRef }
}
