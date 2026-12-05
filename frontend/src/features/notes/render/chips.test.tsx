import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const errors = vi.hoisted(() => vi.fn())
vi.mock('sonner', async (orig) => ({ ...(await orig<typeof import('sonner')>()), toast: Object.assign(vi.fn(), { error: errors, success: vi.fn() }) }))
// The task window itself is not under test: a stand-in names the task it opened.
vi.mock('../../project/kanban/TaskWindow', () => ({
  TaskAddModal: ({ existingTask, projectCode }: { existingTask: { id: string }; projectCode: string }) => <div>editing {existingTask.id} in {projectCode}</div>,
}))

import { NoteText } from './blocks'
import { BARE_ENV, NoteEnvProvider, type Entity } from './env'

const ENTITIES: Record<string, Entity> = {
  tk_11112222: { id: 'tk_11112222', title: 'Ship the harbor app', status: 'doing', project: 'harbor-app' },
  ep_33334444: { id: 'ep_33334444', title: 'The harbor', status: 'active', project: 'harbor-app' },
  dc_55556666: { id: 'dc_55556666', title: 'Use the wave icon', status: 'major', project: 'harbor-app' },
  nt_77778888: { id: 'nt_77778888', title: 'Release steps', status: 'draft', project: 'harbor-app' },
}

function draw(text: string) {
  return render(<NoteEnvProvider value={{ ...BARE_ENV, entity: (id) => ENTITIES[id] }}><NoteText text={text} /></NoteEnvProvider>)
}

const chip = (id: string) => document.querySelector(`[data-chip="${id}"]`) as HTMLElement

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const id = decodeURIComponent(String(url).split('/').pop()!)
    if (!ENTITIES[id]) return new Response(JSON.stringify({ detail: 'not found' }), { status: 404 })
    return new Response(JSON.stringify({ metadata: { id, title: ENTITIES[id].title, status: 'doing', project: 'harbor-app' } }), { status: 200, headers: { 'content-type': 'application/json' } })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); errors.mockReset() })

describe('a tk_ chip in a note', () => {
  it('opens its task window on a click, as the board does', async () => {
    draw('Before the release of tk_11112222.')
    await act(async () => { fireEvent.click(chip('tk_11112222')) })
    expect(await screen.findByText('editing tk_11112222 in harbor-app')).toBeInTheDocument()
    expect(fetch).toHaveBeenCalledWith('/api/tasks/tk_11112222', expect.anything())
  })

  it.each(['Enter', ' '])('opens by keyboard (%j) as a focusable button', async (key) => {
    draw('See tk_11112222.')
    const el = screen.getByRole('button', { name: /tk_11112222/ })
    expect(el).toBe(chip('tk_11112222'))
    expect(el.tabIndex).toBe(0)
    el.focus()
    await act(async () => { fireEvent.keyDown(el, { key }) })
    expect(await screen.findByText('editing tk_11112222 in harbor-app')).toBeInTheDocument()
  })

  it('does not throw for a task that does not exist', async () => {
    draw('An old tk_deadbeef.')
    await act(async () => { fireEvent.click(chip('tk_deadbeef')) })
    await act(async () => { await Promise.resolve() })
    expect(screen.queryByText(/editing/)).not.toBeInTheDocument()
    expect(chip('tk_deadbeef')).toBeInTheDocument()
  })
})

describe('other chips', () => {
  it.each(['ep_33334444', 'dc_55556666', 'nt_77778888'])('%s stays a plain chip with no action', async (id) => {
    draw(`Named: ${id}.`)
    const el = chip(id)
    expect(el.tagName).toBe('SPAN')
    expect(el.getAttribute('role')).toBeNull()
    expect(el.hasAttribute('tabindex')).toBe(false)
    expect(el.className).toBe('inline-flex items-baseline gap-4 max-w-full align-baseline rounded-input border border-border-subtle bg-elevated px-4 text-11 font-mono leading-[18px] whitespace-nowrap')
    await act(async () => { fireEvent.click(el) })
    expect(fetch).not.toHaveBeenCalled()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })
})
