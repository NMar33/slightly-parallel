import type { Terminal } from 'xterm'
import { newRequestId } from '../../lib/getJson'

const windowId = newRequestId()
type Connection = Pick<WebSocket, 'readyState' | 'send'>
interface Size { cols: number; rows: number }
interface Owner extends Size { view_id: string | null; generation: number; view_count: number }
type Input = { type: 'input'; data: string; typed: boolean }

/** One instance per mounted view. Only the server can grant an input generation. */
export class Mirror {
  private socket?: Connection
  private owner?: Owner
  private generation?: number
  private sent?: Size
  private waiting = false
  private focusEpoch = 0
  get stamp() { return this.focusEpoch }
  get ownsInput() { return this.generation != null }
  get pending() { return this.waiting && this.focused }
  private focused = false
  private fit?: () => void
  private discard?: () => void

  constructor(private count: (value: number) => void, readonly close: (code: number) => void,
    readonly id = newRequestId(), private source?: string, private replacing?: (active: boolean) => void) {}

  url() {
    const query = new URLSearchParams({ view_id: this.id, window_id: windowId })
    if (this.source) query.set('source_view_id', this.source)
    return '&' + query
  }

  attach(term: Terminal, el: HTMLElement, fit: () => void, discard: () => void) {
    this.fit = fit
    this.discard = discard
    const focus = () => {
      if (document.hasFocus() && !document.hidden && document.activeElement === term.textarea && el.offsetWidth) fit()
      else this.blur()
    }
    const blur = () => this.blur()
    window.addEventListener('focus', focus)
    window.addEventListener('blur', blur)
    document.addEventListener('visibilitychange', focus)
    term.textarea?.addEventListener('blur', blur)
    return () => {
      window.removeEventListener('focus', focus)
      window.removeEventListener('blur', blur)
      document.removeEventListener('visibilitychange', focus)
      term.textarea?.removeEventListener('blur', blur)
      this.disconnect()
      this.fit = this.discard = undefined
    }
  }

  open(socket: Connection) {
    this.socket = socket
  }

  disconnect() {
    this.replacing?.(false)
    this.count(0)
    this.socket = this.owner = this.sent = this.generation = undefined
    this.waiting = this.focused = false
    this.focusEpoch++
    this.discard?.()
  }

  private send(frame: object) {
    if (this.socket?.readyState === WebSocket.OPEN) this.socket.send(JSON.stringify(frame))
  }

  blur() {
    this.focused = false
    this.focusEpoch++
    this.discard?.()
    if (this.generation != null) this.send({ type: 'blur', generation: this.generation })
    this.generation = undefined
  }

  input(frame: Input) {
    if (this.generation == null || !this.focused || !document.hasFocus()) return false
    this.send({ ...frame, generation: this.generation })
    return true
  }

  resize(focused: boolean, { cols, rows }: Size) {
    if (!focused) {
      if (this.focused) this.blur()
      return
    }
    if (!this.socket) return
    if (!this.focused && !this.waiting) {
      this.waiting = true
      this.sent = { cols, rows }
      this.send({ type: 'focus', cols, rows })
    } else if (this.generation != null && (this.sent?.cols !== cols || this.sent.rows !== rows)) {
      this.sent = { cols, rows }
      this.send({ type: 'resize', cols, rows, generation: this.generation })
    }
    this.focused = true
  }

  receive(raw: unknown) {
    if (typeof raw !== 'string') return false
    let event
    try { event = JSON.parse(raw) } catch { return false }
    if (event?.type !== 'owner') return false
    if (![event.cols, event.rows, event.view_count].every(n => Number.isSafeInteger(n) && n > 0)) return true
    if (!Number.isSafeInteger(event.generation) || event.generation < (this.owner?.generation ?? 0)) return true
    const changed = this.owner?.generation !== event.generation
    this.owner = event
    this.replacing?.(event.replacing === true)
    this.count(event.view_count)
    if (changed && event.view_id === this.id && this.waiting) {
      this.waiting = false
      this.generation = event.generation
      if (!this.focused) this.blur()
    } else if (event.view_id !== this.id && this.generation != null) {
      this.generation = undefined
      this.focusEpoch++
      this.discard?.()
    }
    this.fit?.()
    return true
  }

  /** Scale the observer's grid locally. Never fit the PTY to a background pane. */
  observer(term: Terminal, el: HTMLElement) {
    const focused = document.hasFocus() && !document.hidden && document.activeElement === term.textarea
    if (!focused && this.focused) this.blur()
    if (!this.owner || (focused && (!this.focused || this.waiting || this.generation != null))) {
      el.style.transform = ''
      return false
    }
    const { cols, rows } = this.owner
    if (cols !== term.cols || rows !== term.rows) term.resize(cols, rows)
    const screen = el.querySelector<HTMLElement>('.xterm-screen')
    if (screen) {
      const scale = Math.min(1, el.clientWidth / screen.offsetWidth, el.clientHeight / screen.offsetHeight)
      el.style.transformOrigin = 'top left'
      el.style.transform = scale < 1 ? `scale(${scale})` : ''
    }
    return true
  }
}
