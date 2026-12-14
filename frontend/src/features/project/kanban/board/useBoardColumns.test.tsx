import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

import { useBoardColumns } from './useBoardColumns'
import { laneKey, type TaskRow } from '../model'

afterEach(() => { localStorage.clear(); vi.unstubAllGlobals() })

const props = (boardKey: string) => ({
  boardKey, tasks: [] as TaskRow[], todayTasks: [] as TaskRow[], today: '2026-10-06', statusSince: {},
  sprintFilter: null, onlyRemembered: false, onlyToday: false,
})

describe('useBoardColumns', () => {
  it("reads the next board's view, sorts and columns when the board changes", () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })))
    localStorage.setItem('sp-kanban-view:beta', 'workflow')
    localStorage.setItem('sp-kanban-view:gamma', 'lanes')
    localStorage.setItem('sp-kanban-sort:beta', JSON.stringify({ todo: 'priority' }))
    localStorage.setItem('sp-kanban-cols:beta', JSON.stringify({ review: true }))
    const qc = new QueryClient()
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    const { result, rerender } = renderHook((p: ReturnType<typeof props>) => useBoardColumns(p), { initialProps: props('alpha'), wrapper })
    expect(result.current.view).toBe('classic')
    expect(result.current.sorts).toEqual({})
    rerender(props('beta'))
    // Retired 5-col `workflow` stored prefs render cleanly as `classic` (Columns).
    expect(result.current.view).toBe('classic')
    expect(result.current.sorts).toEqual({ todo: 'priority' })
    expect(result.current.hiddenCols).toEqual({ review: true })
    act(() => result.current.setSort('done', 'oldest'))
    expect(JSON.parse(localStorage.getItem('sp-kanban-sort:beta')!)).toEqual({ todo: 'priority', done: 'oldest' })
    expect(localStorage.getItem('sp-kanban-sort:alpha')).toBeNull()
    rerender(props('gamma'))
    expect(result.current.view).toBe('lanes')
  })
})

describe('a hidden fallback column', () => {
  it('leaves out unknown-status cards when Unclassified is hidden, while folding legacy backlog/next into To do', () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })))
    localStorage.setItem('sp-kanban-cols:b', JSON.stringify({ unclassified: true }))
    const qc = new QueryClient()
    const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    const tasks = [
      { id: 'tk_unknown', title: 'x', status: 'mystery-stage', project: 'b' } as unknown as TaskRow,
      { id: 'tk_backlog', title: 'b', status: 'backlog', project: 'b' } as unknown as TaskRow,
      { id: 'tk_next', title: 'n', status: 'next', project: 'b' } as unknown as TaskRow,
    ]
    const { result } = renderHook(() => useBoardColumns({ ...props('b'), tasks }), { wrapper })
    expect(result.current.tasksByStatus.todo?.map((t) => t.id)).toEqual(['tk_backlog', 'tk_next'])
    expect(Object.values(result.current.tasksByStatus).flat().map((t) => t.id)).not.toContain('tk_unknown')
  })
})


it('indexes the combined board cells and counts by project and folded lane name', () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })))
  const qc = new QueryClient()
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  const tasks: TaskRow[] = [
    { id: 'a', status: 'todo', project: 'alpha', assignee: 'Audio' },
    { id: 'b', status: 'todo', project: 'beta', assignee: 'audio', lane_kind: 'agent' },
    { id: 'c', status: 'todo', project: 'beta', assignee: 'AUDIO', lane_kind: 'agent' },
  ]
  const { result } = renderHook(() => useBoardColumns({ ...props('combined'), tasks }), { wrapper })
  const { cells, laneN } = result.current.byLaneCol
  expect(cells.get(`${laneKey('alpha', 'audio')}\ntodo`)?.map((task) => task.id)).toEqual(['a'])
  expect(cells.get(`${laneKey('beta', 'audio')}\ntodo`)?.map((task) => task.id)).toEqual(['b', 'c'])
  expect(laneN.get(laneKey('beta', 'audio'))).toBe(2)
})

it('shows Review in the classic view without moving a non-auto handover', () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } })))
  const qc = new QueryClient()
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  const tasks: TaskRow[] = [
    { id: 'review-task', status: 'review', project: 'alpha' },
    { id: 'non-auto', status: 'doing', project: 'alpha', agent_done_by: 'cc-a' },
  ]
  const { result } = renderHook(() => useBoardColumns({ ...props('alpha'), tasks }), { wrapper })
  expect(result.current.tasksByStatus.review?.map((task) => task.id)).toEqual(['review-task'])
  expect(result.current.tasksByStatus.doing?.map((task) => task.id)).toEqual(['non-auto'])
})
