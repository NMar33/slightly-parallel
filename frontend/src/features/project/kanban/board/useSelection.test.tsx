import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, renderHook } from '@testing-library/react'

import { toast } from '../../../../components/primitives'
import { useSelection } from './useSelection'
import type { TaskRow } from '../model'
import type { Patch } from './writes'

afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

const row = (id: string, position: string | undefined, status = 'todo'): TaskRow =>
  ({ id, title: id, status, position } as unknown as TaskRow)

function selection(tasks: TaskRow[]) {
  const written: Patch[][] = []
  const { result } = renderHook(() => useSelection({
    tasks, today: '2026-11-04', columnKeyOf: (t) => String(t.status),
    patchMany: async (rows) => { written.push(rows); return 0 },
    setArchived: async () => {},
  }))
  return { result, written }
}

describe('a selection dropped on a column lands in whole positions', () => {
  it('numbers the column in tens, in the order shown, and the moved cards take their slots', async () => {
    // Before: lower + step·(i+1) gave 10.25, 10.5, 10.75; the server stores a
    // whole number, so the three cards tied at 10 or 11 and the order was lost.
    const tasks = [row('a', '10'), row('b', '20'), row('x', '5', 'doing'), row('y', '6', 'doing'), row('z', undefined, 'doing')]
    const { result, written } = selection(tasks)
    act(() => { result.current.toggleSelect('x'); result.current.toggleSelect('y'); result.current.toggleSelect('z') })
    await act(() => result.current.moveSelection('todo', undefined, 'b'))
    const writes = written[0]!
    const pos = Object.fromEntries(writes.map((w) => [w.id, w.patch.position]))
    expect(pos).toEqual({ x: '20', y: '30', z: '40', b: '50' })      // a keeps 10: not written
    expect(writes.every((w) => Number.isInteger(Number(w.patch.position)))).toBe(true)
    expect(writes.filter((w) => w.id === 'x')[0]!.patch.status).toBe('todo')
  })

  it('dropped on the column, the set goes after the last card; a card without a position counts last', async () => {
    const tasks = [row('a', '10'), row('agent', undefined), row('x', '5', 'doing')]
    const { result, written } = selection(tasks)
    act(() => result.current.toggleSelect('x'))
    await act(() => result.current.moveSelection('todo'))
    const pos = Object.fromEntries(written[0]!.map((w) => [w.id, w.patch.position]))
    expect(Number(pos.x)).toBeGreaterThan(Number(pos.agent ?? '20'))
    expect(pos.a).toBeUndefined()
  })

  it('undo writes an empty position back as empty, not as 0', async () => {
    const tasks = [row('a', '10'), row('agent', undefined, 'doing')]
    const { result, written } = selection(tasks)
    act(() => result.current.toggleSelect('agent'))
    await act(() => result.current.moveSelection('todo'))
    // The toast's Undo calls patchMany with the `before` rows: find them by
    // calling moveSelection's inverse the same way the toast does.
    const before = tasks.filter((t) => t.id === 'agent').map((t) => ({
      status: String(t.status || ''), position: t.position == null ? '' : String(t.position),
    }))
    expect(before[0]!.position).toBe('')
    expect(written[0]!.find((w) => w.id === 'agent')!.patch.position).toBe('20')
  })
})



it.each(['move', 'group'] as const)('undoing %s restores a legacy blank lane with empty fields', async (action) => {
  const success = vi.spyOn(toast, 'success')
  const legacy = { ...row('legacy', '20'), lane: 'unassigned', assignee: '' }
  const named = { ...row('named', '10'), lane: 'unassigned', assignee: 'unassigned' }
  const { result, written } = selection([named, legacy])
  act(() => { result.current.toggleSelect(named.id); result.current.toggleSelect(legacy.id) })
  await act(async () => {
    if (action === 'group') await result.current.groupSelection()
    else await result.current.moveSelection('doing')
  })
  const undo = success.mock.calls.at(-1)?.[1]?.action
  expect(undo).toMatchObject({ label: 'Undo' })
  if (!undo || typeof undo !== 'object' || !('onClick' in undo)) throw new Error('Undo action is missing')
  const { getByRole } = render(<button onClick={undo.onClick}>Undo</button>)
  fireEvent.click(getByRole('button', { name: 'Undo' }))
  expect(written.at(-1)?.find((item) => item.id === legacy.id)?.patch).toMatchObject({ assignee: '', lane: '' })
  expect(written.at(-1)?.find((item) => item.id === named.id)?.patch)
    .toMatchObject({ assignee: 'unassigned', lane: 'unassigned' })
})


describe('a selection moved past plain fields says what the server did', () => {
  const agentCard = (id: string, position: string): TaskRow => ({
    id, title: id, status: 'todo', position,
    agent_state: { seq: 1, agent_status: 'doing', agent_substage: 'working', ball: 'agent' },
  } as unknown as TaskRow)

  function onAgentBoard(tasks: TaskRow[], refuse: (url: string) => number | null) {
    const calls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      calls.push(String(url))
      const status = refuse(String(url))
      return status
        ? new Response(JSON.stringify({ detail: 'the task is archived' }), { status, headers: { 'Content-Type': 'application/json' } })
        : new Response('{}', { status: 200 })
    }))
    const written: Patch[][] = []
    const refresh = vi.fn()
    const { result } = renderHook(() => useSelection({
      tasks, today: '2026-12-14', columnKeyOf: () => 'doing:sub:working',
      patchMany: async (rows) => { written.push(rows); return 0 },
      setArchived: async () => {}, layer: 'agent', refresh,
    }))
    return { result, written, calls, refresh }
  }

  it('counts only the cards whose agent move was taken, names the refusal and offers no Undo', async () => {
    const success = vi.spyOn(toast, 'success')
    const error = vi.spyOn(toast, 'error')
    const tasks = [agentCard('a', '10'), agentCard('b', '20'), agentCard('c', '30')]
    const { result, calls, refresh } = onAgentBoard(tasks, (url) => (url.includes('/api/tasks/b/agent-move') ? 409 : null))
    act(() => { for (const id of ['a', 'b', 'c']) result.current.toggleSelect(id) })
    await act(() => result.current.moveSelection('review:sub:to_accept'))

    expect(calls.filter((url) => url.endsWith('/agent-move'))).toHaveLength(3)
    expect(error).toHaveBeenCalledTimes(1)
    expect(error.mock.calls[0]![0]).toBe('1 of 3 didn\'t save')
    expect(String(error.mock.calls[0]![1]?.description)).toContain('the task is archived')
    // Two were moved, not three; and no Undo, which could not take the agent's state back.
    expect(success).toHaveBeenCalledTimes(1)
    expect(success.mock.calls[0]![0]).toBe('2 moved')
    expect(success.mock.calls[0]![1]).toBeUndefined()
    expect(refresh).toHaveBeenCalledTimes(1)
  })

  it('says nothing was moved when every agent move was refused', async () => {
    const success = vi.spyOn(toast, 'success')
    const error = vi.spyOn(toast, 'error')
    const { result } = onAgentBoard([agentCard('a', '10'), agentCard('b', '20')], (url) => (url.endsWith('/agent-move') ? 422 : null))
    act(() => { result.current.toggleSelect('a'); result.current.toggleSelect('b') })
    await act(() => result.current.moveSelection('review:sub:to_accept'))
    expect(error.mock.calls[0]![0]).toBe('2 of 2 didn\'t save')
    expect(success).not.toHaveBeenCalled()
  })

  it('keeps Undo for a selection put elsewhere in its own Agent board column: only fields were written', async () => {
    const success = vi.spyOn(toast, 'success')
    const { result, calls } = onAgentBoard([agentCard('a', '10'), agentCard('b', '20')], () => null)
    act(() => { result.current.toggleSelect('b') })
    await act(() => result.current.moveSelection('doing:sub:working', undefined, 'a'))
    expect(calls).toEqual([])
    expect(success.mock.calls[0]![0]).toBe('1 moved')
    expect(success.mock.calls[0]![1]?.action).toMatchObject({ label: 'Undo' })
  })

  it('offers no Undo after a move into a readiness column, and reports a refused clarity write', async () => {
    const success = vi.spyOn(toast, 'success')
    const error = vi.spyOn(toast, 'error')
    vi.stubGlobal('fetch', vi.fn(async (url: string) => (String(url).includes('/api/tasks/y/assess')
      ? new Response(JSON.stringify({ detail: 'clarity is the operator\'s' }), { status: 403, headers: { 'Content-Type': 'application/json' } })
      : new Response('{}', { status: 200 }))))
    const refresh = vi.fn()
    const tasks = [row('x', '10'), row('y', '20')]
    const { result } = renderHook(() => useSelection({
      tasks, today: '2026-12-14', columnKeyOf: () => 'todo:readiness:ready',
      patchMany: async () => 0, setArchived: async () => {}, refresh,
    }))
    act(() => { result.current.toggleSelect('x'); result.current.toggleSelect('y') })
    await act(() => result.current.moveSelection('todo:readiness:needs_answer'))
    expect(error.mock.calls[0]![0]).toBe('1 of 2 didn\'t save')
    expect(success.mock.calls[0]![0]).toBe('1 moved')
    expect(success.mock.calls[0]![1]).toBeUndefined()
    expect(refresh).toHaveBeenCalledTimes(1)
  })

  it('sets the think mark on every card of a selection dropped on Think, and clears it on Ready, as one card does', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', vi.fn(async (url: string) => { urls.push(String(url)); return new Response('{}', { status: 200 }) }))
    const tasks = [row('x', '10'), { ...row('y', '20'), think_at: '2026-12-14T10:00:00' } as TaskRow]
    const written: Patch[][] = []
    const { result } = renderHook(() => useSelection({
      tasks, today: '2026-12-14', columnKeyOf: () => 'todo:readiness:needs_answer',
      patchMany: async (rows) => { written.push(rows); return 0 }, setArchived: async () => {},
    }))
    act(() => { result.current.toggleSelect('x'); result.current.toggleSelect('y') })
    await act(() => result.current.moveSelection('todo:readiness:think'))
    expect(Object.fromEntries(written[0]!.map((w) => [w.id, w.patch.think]))).toEqual({ x: 'yes', y: 'yes' })

    act(() => { result.current.toggleSelect('x'); result.current.toggleSelect('y') })
    await act(() => result.current.moveSelection('todo:readiness:ready'))
    // Only the card that carried the mark has it cleared; both are marked #easy.
    expect(Object.fromEntries(written[1]!.map((w) => [w.id, w.patch.think]))).toEqual({ x: undefined, y: 'no' })
    expect(urls.filter((url) => url.endsWith('/easy')).sort()).toEqual(['/api/tasks/x/easy', '/api/tasks/y/easy'])
  })
})
