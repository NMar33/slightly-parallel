import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi, type MockInstance } from 'vitest'

vi.mock('sonner', async (orig) => ({ ...(await orig<typeof import('sonner')>()), toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))
// A block stand-in for the task window: inside a <p> React would warn (validateDOMNesting).
vi.mock('../../project/kanban/TaskWindow', () => ({
  TaskAddModal: ({ existingTask }: { existingTask: { id: string } }) => <div role="dialog" data-window>editing {existingTask.id}</div>,
}))

import { ServerNoteEnv } from '../page/ServerEnv'
import type { Feed } from '../page/data'
import { NoteText } from './blocks'
import { BARE_ENV, NoteEnvProvider } from './env'

const A = 'tk_aaaa1111'
const feed = (): Feed => ({
  notes: [], marks: { ticks: {}, answers: {}, copied: {} }, projects: ['harbor-app'],
  entities: { [A]: { title: 'First', status: 'todo', project: 'harbor-app' } },
})
const TEXT = `A paragraph that names ${A} in its middle.`

let pending: Array<() => void> = []
let errors: MockInstance
beforeEach(() => {
  pending = []
  errors = vi.spyOn(console, 'error')
  vi.stubGlobal('fetch', vi.fn(() => new Promise((resolve) => {
    pending.push(() => resolve(new Response(JSON.stringify({ metadata: { id: A, title: A, status: 'todo', project: 'harbor-app' } }), { status: 200, headers: { 'content-type': 'application/json' } })))
  })))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); errors.mockRestore() })

const chip = () => document.querySelector(`[data-chip="${A}"]`) as HTMLElement
const nesting = () => errors.mock.calls.filter((c) => c.some((x) => /validateDOMNesting|cannot (appear as a descendant|be a descendant)/.test(String(x))))

describe('a tk_ chip survives the note redrawing while its task loads', () => {
  it('on a notes surface (the Notes page env): Enter, a feed refresh, then the window, outside the paragraph', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const page = (f: Feed) => <QueryClientProvider client={client}><ServerNoteEnv feed={f}><NoteText text={TEXT} /></ServerNoteEnv></QueryClientProvider>
    const { rerender } = render(page(feed()))
    await act(async () => { fireEvent.keyDown(chip(), { key: 'Enter' }) })
    rerender(page(feed())) // the feed is read again: a new env, the note draws again
    await act(async () => { pending.shift()?.() })
    const win = document.querySelector('[data-window]')
    expect(win?.textContent).toBe(`editing ${A}`)
    expect(win?.closest('p')).toBeNull()
    expect(nesting()).toEqual([])
  })

  it('with no surface around it: a redraw, then the window, outside the paragraph', async () => {
    const bare = () => <NoteEnvProvider value={{ ...BARE_ENV }}><NoteText text={TEXT} /></NoteEnvProvider>
    const { rerender } = render(bare())
    await act(async () => { fireEvent.click(chip()) })
    rerender(bare())
    await act(async () => { pending.shift()?.() })
    const win = document.querySelector('[data-window]')
    expect(win?.textContent).toBe(`editing ${A}`)
    expect(win?.closest('p')).toBeNull()
    expect(nesting()).toEqual([])
  })
})
