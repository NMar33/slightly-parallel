import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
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

it('blocks a paste before attach and ignores an old socket after reconnect', async () => {
  const { sockets, terminal, onInput } = await view()
  const first = sockets[0]!
  act(() => { first.open(); first.message(ready); terminal.paste('before'); first.close() })
  await waitFor(() => expect(sockets).toHaveLength(2), { timeout: 3000 })
  const next = sockets[1]!
  act(() => { next.open(); first.message(ready); terminal.paste('during') })
  expect(next.input()).toEqual([])
  expect(onInput.mock.calls).toEqual([['before']])
  expect(screen.getByText(/input is stopped/i)).toBeVisible()
  act(() => { next.message(ready); terminal.paste('after') })
  expect(first.input()).toEqual(['before'])
  expect(next.input()).toEqual(['after'])
  expect(onInput.mock.calls).toEqual([['before'], ['after']])
  expect(screen.queryByText(/input is stopped/i)).toBeNull()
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
