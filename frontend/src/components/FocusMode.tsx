import { useCallback, useLayoutEffect, useRef, useState, type CSSProperties, type KeyboardEvent, type ReactNode, type RefObject } from 'react'
import { Maximize2, Minimize2 } from 'lucide-react'

import { t } from '../i18n/scope/shell'

/**
 * Focus mode for a long text field: its icon opens the field over the whole
 * window it stands in (the dialog around it), Escape or the same icon puts
 * it back. A field that stands in no window (a comment in the Control
 * Center's grid) has no window to fill and gets no icon. The field is the same element in both states, so its text, its
 * caret and its undo history stay.
 *
 *   const focus = useFocusMode(ref, 'Description')
 *   <label>… {focus.button}</label>
 *   {focus.frame(<textarea ref={ref} onKeyDown={(e) => { if (focus.keyDown(e)) return; … }} />)}
 *
 * `keyDown` takes Escape while the mode is on (and keeps it from the window
 * behind, which would close on it) and Tab, which then moves between the
 * field and the icon only; a field without a key handler of its
 * own needs nothing — the frame listens too.
 */
export function useFocusMode(field: RefObject<HTMLTextAreaElement | null>, name: string): {
  on: boolean
  button: ReactNode
  frame: (field: ReactNode) => ReactNode
  keyDown: (event: KeyboardEvent) => boolean
} {
  const [on, setOn] = useState(false)
  const [box, setBox] = useState<CSSProperties | null>(null)
  // Whether there is a window around the field: read when the field's frame is drawn (a comment's field arrives late).
  const [framed, setFramed] = useState(false)
  const seat = useCallback((el: HTMLDivElement | null) => { if (el) setFramed(Boolean(el.closest('[role="dialog"]'))) }, [])
  const caret = useRef<[number, number] | null>(null)

  const set = useCallback((next: boolean) => {
    const el = field.current
    if (el) caret.current = [el.selectionStart, el.selectionEnd]
    setOn(next)
  }, [field])

  // The window around the field, measured when the mode opens and when the page is resized.
  useLayoutEffect(() => {
    const el = field.current
    if (!on) { setBox(null); return }
    const measure = () => {
      const rect = el?.closest<HTMLElement>('[role="dialog"]')?.getBoundingClientRect()
      setBox(rect && rect.width > 0 ? { top: rect.top, left: rect.left, width: rect.width, height: rect.height } : { inset: 0 })
    }
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [on, field])

  // The caret stays where it was: a click on the icon, or the mode itself, must not move it.
  useLayoutEffect(() => {
    const el = field.current
    if (!el || !caret.current) return
    el.focus()
    el.setSelectionRange(caret.current[0], caret.current[1])
    caret.current = null
  }, [on, field])

  const leave = useRef<HTMLButtonElement>(null)
  const keyDown = (event: KeyboardEvent): boolean => {
    if (!on) return false
    // Tab walks the two things the mode shows, never the window covered by it.
    if (event.key === 'Tab') {
      event.preventDefault()
      event.stopPropagation()
      if (document.activeElement === field.current) leave.current?.focus()
      else field.current?.focus()
      return true
    }
    if (event.key !== 'Escape') return false
    event.stopPropagation()
    set(false)
    return true
  }

  // One short name for every field's icon (a field is still found by its own label); the tooltip says which field.
  const label = on ? t('Leave focus mode (Esc)') : t('Focus mode')
  const title = on ? label : t('Focus mode: {field} over the whole window', { field: name })
  const toggle = (
    <button ref={leave} type="button" data-focus-toggle aria-pressed={on} aria-label={label} title={title}
      className="shrink-0 inline-flex items-center justify-center h-20 w-20 rounded-input text-tertiary hover:text-primary hover:bg-hover"
      onMouseDown={(event) => event.preventDefault()} onClick={() => set(!on)}>
      {on ? <Minimize2 size={12} /> : <Maximize2 size={12} />}
    </button>
  )

  const frame = (child: ReactNode) => (
    <div ref={seat} data-focus-mode={on ? 'on' : undefined} className={on ? 'focus-mode' : 'contents'} style={on ? box ?? { inset: 0 } : undefined}
      onKeyDown={(event) => { keyDown(event) }}>
      {on && (
        <div className="flex items-center gap-8 shrink-0">
          <span className="flex-1 min-w-0 truncate text-11 font-mono uppercase tracking-wide text-tertiary">{name}</span>
          <span className="text-10 font-mono text-tertiary">Esc</span>
          {toggle}
        </div>
      )}
      {child}
    </div>
  )

  // In the mode the icon stands in the frame's own top row.
  return { on, button: on || !framed ? null : toggle, frame, keyDown }
}
