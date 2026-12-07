import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Terminal } from 'xterm'
import { attachSmoothLayer, disposeTerminal } from './scrollLayer'

/**
 * xterm 5.3's Viewport asks for an animation frame after a scroll and does
 * not cancel it on dispose: the frame then read the disposed renderer's
 * dimensions and threw (tk_988aeb37). A stand-in with xterm's own shape: a
 * frame queued by `_refresh`, a renderer gone after dispose.
 */
function fakeTerm() {
  const frames: Array<() => void> = []
  vi.stubGlobal('requestAnimationFrame', (f: () => void) => frames.push(f))
  vi.stubGlobal('cancelAnimationFrame', (id: number) => { frames[id - 1] = () => {} })
  const renderer: { value?: { dimensions: { css: { cell: { height: number } } } } } = { value: { dimensions: { css: { cell: { height: 17 } } } } }
  const viewport = {
    _refreshAnimationFrame: null as number | null,
    _innerRefresh() { void renderer.value!.dimensions.css.cell.height; this._refreshAnimationFrame = null },
    syncScrollArea() { if (this._refreshAnimationFrame === null) this._refreshAnimationFrame = requestAnimationFrame(() => this._innerRefresh()) },
  }
  const t = { _core: { viewport }, dispose: vi.fn(() => { renderer.value = undefined }) }
  return { t: t as unknown as Terminal & typeof t, viewport, frames, run: () => { for (const f of frames.splice(0)) f() } }
}

describe('disposeTerminal', () => {
  afterEach(() => vi.unstubAllGlobals())

  it('a frame xterm queued before the dispose finds nothing to do', () => {
    const { t, viewport, run } = fakeTerm()
    viewport.syncScrollArea()                 // a scroll: one frame queued
    t.dispose()
    expect(run).toThrow(/dimensions/)         // what plain dispose left behind

    const b = fakeTerm()
    b.viewport.syncScrollArea()
    const queued = [...b.frames]
    disposeTerminal(b.t)
    expect(b.t.dispose).toHaveBeenCalledOnce()
    expect(() => { for (const f of queued) f() }).not.toThrow()
    expect(() => b.viewport.syncScrollArea()).not.toThrow()
  })

  it('a terminal without those internals is still disposed, once', () => {
    const t = { dispose: vi.fn() }
    disposeTerminal(t as unknown as Terminal)
    expect(t.dispose).toHaveBeenCalledOnce()
  })
})

describe('the layer says whether its view is moving', () => {
  /** As much of an xterm as the layer touches: 10 rows of 20 px, 100 rows of history above. */
  function terminal() {
    const element = document.createElement('div')
    const screen = document.createElement('div')
    screen.className = 'xterm-screen'
    Object.defineProperty(screen, 'clientHeight', { value: 200 })
    Object.defineProperty(screen, 'clientWidth', { value: 400 })
    element.append(screen)
    const buffer = { baseY: 100, viewportY: 100, type: 'normal', getLine: () => undefined }
    const sub = () => ({ dispose() {} })
    const t = {
      element, rows: 10, cols: 40, options: {}, modes: { mouseTrackingMode: 'none' }, buffer: { active: buffer },
      scrollToLine: (line: number) => { buffer.viewportY = line },
      onScroll: sub, onResize: sub, onRender: sub,
    }
    return { element, t: t as unknown as Terminal }
  }

  /** Animation frames 16 ms apart, each told its time, as a browser tells it. */
  function frames() {
    vi.useFakeTimers()
    let now = 0
    vi.stubGlobal('requestAnimationFrame', (frame: FrameRequestCallback) => setTimeout(() => frame(now += 16), 16))
    vi.stubGlobal('cancelAnimationFrame', (id: number) => clearTimeout(id))
  }

  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

  it('rest at first; moving from a notch until its glide has landed; rest again', () => {
    frames()
    const { element, t } = terminal()
    const layer = attachSmoothLayer(t)
    expect(element.dataset.scroll).toBe('rest')

    expect(layer.wheel({ deltaY: -3, deltaMode: 1 })).toBe(true)      // a notch of three lines up: it glides
    expect(element.dataset.scroll).toBe('moving')
    vi.advanceTimersByTime(20)
    expect(element.dataset.scroll).toBe('moving')                    // one frame in, not there yet
    vi.advanceTimersByTime(1000)
    expect(element.dataset.scroll).toBe('rest')
    expect(layer.where().pos).toBe(layer.where().target)

    layer.by(-40, true)                                              // PageUp and the reader's swap glide the same way
    expect(element.dataset.scroll).toBe('moving')
    layer.resync()                                                   // xterm moved by itself: the glide is over
    expect(element.dataset.scroll).toBe('rest')
    layer.dispose()
  })

  it('a finger moves the view at once: never moving', () => {
    frames()
    const { element, t } = terminal()
    const layer = attachSmoothLayer(t)
    expect(layer.wheel({ deltaY: -6, deltaMode: 0 })).toBe(true)
    expect(element.dataset.scroll).toBe('rest')
    layer.by(-12, false)
    expect(element.dataset.scroll).toBe('rest')
    layer.setPos(500)
    expect(element.dataset.scroll).toBe('rest')
    layer.dispose()
  })
})
