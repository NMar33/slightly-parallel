import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const errors = vi.hoisted(() => vi.fn())
vi.mock('sonner', async (orig) => ({ ...(await orig<typeof import('sonner')>()), toast: Object.assign(vi.fn(), { error: errors, success: vi.fn() }) }))
// The task window itself is not under test: a stand-in names the task it opened.
vi.mock('../../project/kanban/TaskWindow', () => ({
  TaskAddModal: ({ existingTask }: { existingTask: { id: string } }) => <div data-window>editing {existingTask.id}</div>,
}))

import { ServerNoteEnv } from '../page/ServerEnv'
import type { Feed } from '../page/data'
import { NoteText } from './blocks'

const A = 'tk_aaaa1111', B = 'tk_bbbb2222', GHOST = 'tk_deadbeef'
const FEED: Feed = {
  notes: [], marks: { ticks: {}, answers: {}, copied: {} }, projects: ['harbor-app'],
  entities: { [A]: { title: 'First', status: 'todo', project: 'harbor-app' }, [B]: { title: 'Second', status: 'doing', project: 'harbor-app' } },
}

/** Each task read waits until the test lets it answer, so the order of answers is the test's. */
let pending: Record<string, Array<() => void>> = {}
const answer = async (id: string) => { await act(async () => { pending[id]?.shift()?.() }) }

beforeEach(() => {
  pending = {}
  vi.stubGlobal('fetch', vi.fn((url: string) => new Promise((resolve) => {
    const id = decodeURIComponent(String(url).split('/').pop()!)
    const reply = () => resolve(id === GHOST
      ? new Response(JSON.stringify({ detail: 'not found' }), { status: 404 })
      : new Response(JSON.stringify({ metadata: { id, title: id, status: 'todo', project: 'harbor-app' } }), { status: 200, headers: { 'content-type': 'application/json' } }))
    ;(pending[id] ??= []).push(reply)
  })))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); errors.mockReset() })

function surface(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}><ServerNoteEnv feed={FEED}>{children}</ServerNoteEnv></QueryClientProvider>)
}
const chip = (id: string) => document.querySelector(`[data-chip="${id}"]`) as HTMLElement
const click = async (el: HTMLElement) => { await act(async () => { fireEvent.click(el) }) }
const windows = () => [...document.querySelectorAll('[data-window]')].map((w) => w.textContent)

describe('one task window per notes surface, the last chip clicked', () => {
  it('two chips in the same note, answers in reverse order', async () => {
    surface(<NoteText text={`First ${A}, then ${B}.`} />)
    await click(chip(A)); await click(chip(B))
    await answer(B); await answer(A)
    expect(windows()).toEqual([`editing ${B}`])
  })

  it('two chips in different blocks of the same surface', async () => {
    surface(<><NoteText text={`Block one: ${A}.`} /><NoteText text={`Block two: ${B}.`} /></>)
    await click(chip(A)); await click(chip(B))
    await answer(B); await answer(A)
    expect(windows()).toEqual([`editing ${B}`])
  })

  it('the same chip clicked twice opens one window', async () => {
    surface(<NoteText text={`Only ${A}.`} />)
    await click(chip(A)); await click(chip(A))
    await answer(A); await answer(A)
    expect(windows()).toEqual([`editing ${A}`])
  })

  it('an unknown id, then a valid one: the valid one opens, the stale miss says nothing', async () => {
    surface(<NoteText text={`Old ${GHOST}, new ${B}.`} />)
    await click(chip(GHOST)); await click(chip(B))
    await answer(B); await answer(GHOST)
    expect(windows()).toEqual([`editing ${B}`])
    expect(errors).not.toHaveBeenCalled()
  })

  it('a chip with no surface around it still opens its task, with its own opener', async () => {
    render(<NoteText text={`Bare ${A}.`} />)
    await click(chip(A))
    await answer(A)
    expect(windows()).toEqual([`editing ${A}`])
  })
})
