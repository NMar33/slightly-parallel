import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { Terminal } from 'xterm'
import { Screen } from './Screen'

class Socket extends EventTarget {
  static OPEN = 1
  readyState = 0
  frames: Array<{ type: string, data?: string }> = []
  onopen?: () => void
  onmessage?: (event: { data: string | ArrayBuffer }) => void
  onclose?: (event: { code: number }) => void

  send(data: string) { this.frames.push(JSON.parse(data)) }
  open() { this.readyState = Socket.OPEN; this.onopen?.() }
  message(data: string | ArrayBuffer) { this.onmessage?.({ data }) }
  close(code = 1006) { this.readyState = 3; this.onclose?.({ code }) }
  input() { return this.frames.filter((frame) => frame.type === 'input').map((frame) => frame.data) }
}

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

async function view() {
  const sockets: Socket[] = []
  vi.stubGlobal('WebSocket', class extends Socket {
    constructor(readonly url: string) { super(); sockets.push(this) }
  })
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  const onInput = vi.fn()
  let terminal!: Terminal
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}>
    <Screen sid="s1" token="tok" backend="plain" autoFocus={false}
      hooks={{ terminal: (term) => { terminal = term } }} onInput={onInput} />
  </QueryClientProvider>)
  await waitFor(() => expect(sockets).toHaveLength(1))
  return { sockets, terminal, onInput }
}

const ready = JSON.stringify({ type: 'terminal-ready' })

it('allows input immediately when a quiet terminal confirms attachment, before any PTY output', async () => {
  const { sockets, terminal, onInput } = await view()
  const s = sockets[0]!
  act(() => { s.open(); s.message(ready); terminal.paste('now') })
  expect(s.input()).toEqual(['now'])
  expect(onInput.mock.calls).toEqual([['now']])
  expect(screen.queryByText(/input is stopped/i)).toBeNull()
  expect(terminal.buffer.active.getLine(0)?.translateToString(true)).not.toContain('terminal-ready')
})

it('holds what is typed before attach and sends it in order when the view attaches (tk_6eb39d88)', async () => {
  const { sockets, terminal, onInput } = await view()
  const s = sockets[0]!
  // Typed while the socket is still connecting, and again after it opened: no view yet.
  act(() => { terminal.paste('ec'); s.open(); terminal.paste('ho '); terminal.paste('hi\r') })
  expect(s.input()).toEqual([])
  expect(onInput).not.toHaveBeenCalled()
  expect(screen.queryByText(/input is stopped/i)).toBeNull()
  act(() => { s.message(ready); terminal.paste('next') })
  expect(s.input()).toEqual(['ec', 'ho ', 'hi\r', 'next'])
  expect(onInput.mock.calls).toEqual([['ec'], ['ho '], ['hi\r'], ['next']])
  expect(s.frames.filter((frame) => frame.type === 'input').every((frame) => (frame as { typed?: boolean }).typed === true)).toBe(true)
  expect(screen.queryByText(/input is stopped/i)).toBeNull()
})

it('holds a paste typed during a short reconnect, ignores the old socket, and sends it to the new one', async () => {
  const { sockets, terminal, onInput } = await view()
  const first = sockets[0]!
  act(() => { first.open(); first.message(ready); terminal.paste('before'); first.close() })
  await waitFor(() => expect(sockets).toHaveLength(2), { timeout: 3000 })
  const next = sockets[1]!
  // The old socket's late confirmation attaches nothing: what is typed now waits for the new one.
  act(() => { next.open(); first.message(ready); terminal.paste('during') })
  expect(next.input()).toEqual([])
  expect(first.input()).toEqual(['before'])
  expect(onInput.mock.calls).toEqual([['before']])
  act(() => { next.message(ready); terminal.paste('after') })
  expect(first.input()).toEqual(['before'])
  expect(next.input()).toEqual(['during', 'after'])
  expect(onInput.mock.calls).toEqual([['before'], ['during'], ['after']])
  expect(screen.queryByText(/input is stopped/i)).toBeNull()
})

it('forgets what was held once «Input is stopped» is shown, and takes no keys until the view attaches', async () => {
  const { sockets, terminal, onInput } = await view()
  const s = sockets[0]!
  vi.useFakeTimers()
  try {
    act(() => { s.open(); terminal.paste('rm -rf ') })
    act(() => vi.advanceTimersByTime(2000))               // no attach: the notice is up
    expect(screen.getByText(/input is stopped/i)).toBeVisible()
    act(() => terminal.paste('build\r'))                  // typed under the notice: not taken
    act(() => { s.message(ready) })
    expect(s.input()).toEqual([])                         // neither the held half nor the later one
    expect(onInput).not.toHaveBeenCalled()
    expect(screen.queryByText(/input is stopped/i)).toBeNull()
    act(() => terminal.paste('ls\r'))
    expect(s.input()).toEqual(['ls\r'])
  } finally {
    vi.useRealTimers()
  }
})

it('writes nothing held after the screen is gone', async () => {
  const { sockets, terminal } = await view()
  const s = sockets[0]!
  act(() => { s.open(); terminal.paste('typed into a tab that is then closed') })
  cleanup()
  s.message(ready)
  expect(s.input()).toEqual([])
})

it('does not hold a report or an answer of the terminal itself', async () => {
  const { sockets, terminal } = await view()
  const s = sockets[0]!
  // xterm's own data, as it sends a focus report and an answer to «who are you»: not through a key or a paste.
  const own = (terminal as unknown as { _core: { coreService: { triggerDataEvent(data: string): void } } })._core.coreService
  act(() => { s.open(); own.triggerDataEvent('\x1b[I'); own.triggerDataEvent('\x1b[?1;2c'); terminal.paste('x') })
  act(() => { s.message(ready) })
  expect(s.input()).toEqual(['x'])
})

it('does not flash on a quick reattachment or defer input after it', async () => {
  const { sockets, terminal, onInput } = await view()
  const first = sockets[0]!
  act(() => { first.open(); first.message(ready) })
  vi.useFakeTimers()
  try {
    act(() => first.close())
    expect(screen.queryByText(/input is stopped/i)).toBeNull()
    act(() => vi.advanceTimersByTime(800))
    const next = sockets[1]!
    act(() => { next.open(); next.message(ready); terminal.paste('connected') })
    expect(next.input()).toEqual(['connected'])
    expect(onInput.mock.calls).toEqual([['connected']])
    act(() => vi.advanceTimersByTime(2000))
    expect(screen.queryByText(/input is stopped/i)).toBeNull()
  } finally {
    vi.useRealTimers()
  }
})

it('never sends clipboard text read for a socket after that socket is replaced', async () => {
  const { sockets, terminal, onInput } = await view()
  const previous = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
  let finishRead!: (text: string) => void
  const readText = vi.fn(() => new Promise<string>((resolve) => { finishRead = resolve }))
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { readText } })
  const menuPaste = () => {
    fireEvent.contextMenu(terminal.element!)
    fireEvent.click(screen.getByRole('menuitem', { name: /^paste/i }))
  }
  try {
    const first = sockets[0]!
    act(() => first.open())
    menuPaste()
    expect(readText).not.toHaveBeenCalled()
    act(() => first.message(ready))
    menuPaste()
    expect(readText).toHaveBeenCalledTimes(1)
    act(() => first.close())
    await waitFor(() => expect(sockets).toHaveLength(2), { timeout: 3000 })
    const next = sockets[1]!
    act(() => { next.open(); next.message(ready) })
    await act(async () => finishRead('stale clipboard'))
    expect(next.input()).toEqual([])
    expect(onInput).not.toHaveBeenCalled()
  } finally {
    if (previous) Object.defineProperty(navigator, 'clipboard', previous)
    else Reflect.deleteProperty(navigator, 'clipboard')
  }
})

it('waits for real output on a legacy server and shows a restart hint while it is quiet', async () => {
  const { sockets, terminal, onInput } = await view()
  const s = sockets[0]!
  act(() => { s.open(); terminal.paste('early') })
  expect(s.input()).toEqual([])
  expect(onInput).not.toHaveBeenCalled()
  expect(await screen.findByText(/restart SP/i, {}, { timeout: 3000 })).toBeVisible()
  act(() => { s.message(new Uint8Array([36]).buffer); terminal.paste('legacy') })
  expect(s.input()).toEqual(['legacy'])
  expect(onInput.mock.calls).toEqual([['legacy']])
})
