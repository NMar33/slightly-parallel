import { afterEach, expect, it, vi } from 'vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, waitFor } from '@testing-library/react'
import { createElement } from 'react'
import { Screen, type ScreenApi } from '../terminal/Screen'
import { Mirror } from './mirror'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks() })

const small = { cols: 80, rows: 24 }
const wide = { cols: 132, rows: 40 }
const key = { type: 'input' as const, typed: true, data: 'Nova' }

function mount() {
  vi.spyOn(document, 'hasFocus').mockReturnValue(true)
  const count = vi.fn()
  const warn = vi.fn()
  const view = new Mirror(count, vi.fn(), undefined, undefined, warn)
  const sent: unknown[] = []
  const socket = { readyState: WebSocket.OPEN, send: (data: unknown) => { sent.push(JSON.parse(String(data))) } }
  view.open(socket)
  function owner(view_id: string | null, generation: number, view_count = 2) {
    expect(view.receive(JSON.stringify({ type: 'owner', view_id, generation, view_count, ...small }))).toBe(true)
  }
  return { view, owner, sent, count, socket, warn }
}

it('keeps the same window and independent view identities, never claiming focus on a background reconnect', () => {
  const { view, sent, owner, socket, count } = mount()
  const second = mount().view
  expect(new URLSearchParams(view.url()).get('window_id')).toBe(new URLSearchParams(second.url()).get('window_id'))
  expect(view.id).not.toBe(second.id)
  view.resize(false, small)
  owner(second.id, 1)
  view.disconnect()
  view.open(socket)
  view.resize(false, wide)
  owner(second.id, 2, 3)
  expect(count).toHaveBeenLastCalledWith(3)
  expect(view.input(key)).toBe(false)
  expect(sent).toEqual([])
  expect(view.receive(new ArrayBuffer(1))).toBe(false)
  expect(view.receive('Atlas')).toBe(false)
})

it('sends one focus size, stamps input and ignores stale grants after a handoff', () => {
  const { view, owner, sent } = mount()
  view.resize(true, small)
  expect(view.input(key)).toBe(false)
  owner(view.id, 2)
  view.resize(true, small)
  owner(view.id, 2, 3)
  expect(view.input(key)).toBe(true)
  view.resize(true, wide)
  view.resize(true, wide)
  owner('Vega', 3)
  owner(view.id, 2)
  expect(view.input(key)).toBe(false)
  view.resize(true, small)
  expect(sent).toEqual([{ type: 'focus', ...small }, { ...key, generation: 2 },
    { type: 'resize', ...wide, generation: 2 }])
})

it('immediately releases a late focus grant and never sends old input on a new connection', () => {
  const { view, owner, socket, sent } = mount()
  view.resize(true, wide)
  view.blur()
  owner(view.id, 4)
  expect(view.input(key)).toBe(false)
  view.resize(true, small)
  owner(view.id, 5)
  view.blur()
  view.blur()
  view.disconnect()
  view.open(socket)
  expect(view.input(key)).toBe(false)
  expect(sent).toEqual([{ type: 'focus', ...wide }, { type: 'blur', generation: 4 },
    { type: 'focus', ...small }, { type: 'blur', generation: 5 }])
})

it('focuses for a menu paste and never sends a suffix after held input overflow', async () => {
  const { view, sent } = mount()
  vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockReturnValue(600)
  vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockReturnValue(400)
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
  vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
  let socket: WebSocket | undefined
  vi.stubGlobal('WebSocket', class extends EventTarget {
    static OPEN = 1
    readyState = 1
    constructor() { super(); socket = this as unknown as WebSocket }
    send(raw: string) { sent.push(JSON.parse(raw)) }
    close() {}
  })
  let api: ScreenApi | null = null
  const client = new QueryClient()
  render(createElement(QueryClientProvider, { client }, createElement(Screen, {
    sid: 'Atlas', token: 'Vega', project: 'app', backend: 'plain', autoFocus: false,
    mirror: view, bind: value => { api = value },
  })))
  await waitFor(() => expect(socket?.onmessage).toBeTypeOf('function'))
  const message = (data: object) => socket!.onmessage?.(new MessageEvent('message', { data: JSON.stringify(data) }))
  const grant = (generation: number) => message({ type: 'owner', view_id: view.id, generation, view_count: 1, ...small })
  const inputs = () => sent.filter(frame => (frame as { type: string }).type === 'input')
  act(() => {
    socket!.onopen?.(new Event('open'))
    api?.paste?.('Sol'.repeat(2000))
    message({ type: 'terminal-ready' })
    api?.paste?.('Vega\r')
  })
  expect(view.pending).toBe(true)
  expect(inputs()).toEqual([])
  act(() => { grant(1) })
  expect(inputs()).toEqual([])
  act(() => {
    ;(document.activeElement as HTMLElement).blur()
    api?.paste?.('Nova')
    grant(2)
  })
  expect(inputs()).toEqual([{ ...key, generation: 2 }])
  act(() => {
    ;(document.activeElement as HTMLElement).blur()
    api?.paste?.('Sol'.repeat(2000))
    api?.paste?.('Vega\r')
    grant(3)
  })
  expect(inputs()).toHaveLength(1)
})

it('accepts a replacement notice at the same generation without blocking input', () => {
  const { view, owner, sent, warn } = mount()
  view.resize(true, small)
  owner(view.id, 2)
  const notice = (generation: number, replacing: boolean) => view.receive(JSON.stringify({
    type: 'owner', view_id: view.id, view_count: 1, generation, replacing, ...small,
  }))
  notice(2, true)
  notice(1, false)
  expect(warn).toHaveBeenLastCalledWith(true)
  expect(view.input(key)).toBe(true)
  expect(sent).toEqual([{ type: 'focus', ...small }, { ...key, generation: 2 }])
  notice(2, false)
  expect(warn).toHaveBeenLastCalledWith(false)
  notice(2, true)
  view.disconnect()
  expect(warn).toHaveBeenLastCalledWith(false)
})
