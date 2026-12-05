import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { expect, it, vi } from 'vitest'

import { ChatsWorkbench } from './ChatsWorkbench'
import { ZERO } from '../daybook/data'

it('refreshes provisional chat totals and stops polling once Git is ready', async () => {
  vi.useFakeTimers()
  let sessions = 0
  let calendar = 0
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.startsWith('/api/sessions')) {
      sessions += 1
      return Response.json(sessions === 1
        ? { total: 0, sessions: [], git_pending: true }
        : { total: 0, sessions: [] })
    }
    if (path.startsWith('/api/standups/calendar')) {
      calendar += 1
      return Response.json({ days: {} })
    }
    return Response.json({})
  }))

  try {
    const page = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatsWorkbench fixedProject="ALPHA" />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    try {
      await act(() => vi.advanceTimersByTimeAsync(50))
      expect(sessions).toBe(1)
      expect(calendar).toBe(1)

      await act(() => vi.advanceTimersByTimeAsync(2100))
      expect(sessions).toBe(2)
      expect(calendar).toBe(2)

      await act(() => vi.advanceTimersByTimeAsync(6000))
      expect(sessions).toBe(2)
      expect(calendar).toBe(2)
    } finally {
      page.unmount()
    }
  } finally {
    client.clear()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  }
})

it.each([
  { signal: true, recovers: true },
  { signal: false, recovers: false },
])('refreshes open turns only while startup reports pending data ($signal)', async ({ signal, recovers }) => {
  vi.useFakeTimers()
  const id = `startup-session-${signal}-${recovers}`
  let lists = 0
  let turns = 0
  let ready = false
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const row = {
    id, project: 'ALPHA', agent_id: 'cc-aa123456', l1: 'Review',
    created_date: '2612-03', start_time: '10:00', end_time: '11:00',
    duration_min: 60, turns_n: 1, chat_end_line: 4,
  }
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    const headers = ready ? undefined : { 'cache-control': 'no-store' }
    if (path.startsWith('/api/sessions/turns')) {
      turns += 1
      const work = {
        commits: [{
          sha: 'c0ffeec', subject: 'Restored after startup', author: 'worker',
          files: [], files_n: 0, add: 0, del: 0, tasks: [], agent: '',
        }],
        files_n: 0, add: 0, del: 0, exact: true,
      }
      return Response.json({
        turns: { [id]: [{ n: 1, at: '10:02', user: 'Read this', agent: 'Reviewed', ...(ready ? { work } : {}) }] },
      }, { headers })
    }
    if (path.startsWith('/api/sessions')) {
      lists += 1
      return Response.json({
        total: 1,
        sessions: [{ ...row, ...(ready ? { git: { commits: 1, files: 1, add: 2, del: 0 } } : {}) }],
        ...(!ready && signal ? { git_pending: true } : {}),
      }, { headers })
    }
    return Response.json({ days: {} })
  }))

  try {
    const page = render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ChatsWorkbench fixedProject="ALPHA" />
        </MemoryRouter>
      </QueryClientProvider>,
    )
    try {
      await act(() => vi.advanceTimersByTimeAsync(100))
      await act(() => vi.advanceTimersByTimeAsync(100))
      expect(lists).toBe(1)
      expect(turns).toBe(1)
      ready = recovers

      await act(() => vi.advanceTimersByTimeAsync(12_000))
      await act(() => vi.advanceTimersByTimeAsync(100))
      expect(lists).toBe(recovers ? 2 : 1)
      expect(turns).toBe(recovers ? 2 : 1)
      expect(Boolean(page.queryByText('Restored after startup'))).toBe(recovers)

      await act(() => vi.advanceTimersByTimeAsync(20_000))
      expect(lists).toBe(recovers ? 2 : 1)
      expect(turns).toBe(recovers ? 2 : 1)
    } finally {
      page.unmount()
    }
  } finally {
    client.clear()
    vi.unstubAllGlobals()
    vi.useRealTimers()
  }
})

it.each(['other-ready', 'other-timeout', 'long-discovery'])(
  'refreshes the selected calendar when its Git is ready (%s)',
  async (mode) => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2026-12-03T12:00:00'))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    let lists = 0
    let calendar = 0
    let ready = false
    let otherPending = mode === 'other-timeout'
    const alpha = {
      id: `alpha-${mode}`, agent_id: 'cc-aa123456', project: 'ALPHA',
      turns_n: 1, created_date: '2612-03', l1: 'Alpha',
    }
    const beta = { ...alpha, id: `beta-${mode}`, project: 'BETA', projects: 'BETA,ALPHA', l1: 'Beta' }
    const git = { commits: 3, files: 2, add: 7, del: 0 }
    vi.stubGlobal('fetch', vi.fn(async (path: string) => {
      if (path.startsWith('/api/sessions/turns')) return Response.json({ turns: { [alpha.id]: [] } })
      if (path.startsWith('/api/sessions')) {
        lists += 1
        return Response.json({
          total: 2,
          sessions: [{ ...alpha, ...(ready ? { git } : {}) }, {
            ...beta, ...(ready && mode !== 'other-timeout' ? { git } : {}),
          }],
          ...(!ready || otherPending ? { git_pending: true } : {}),
        })
      }
      if (path.startsWith('/api/standups/calendar')) {
        calendar += 1
        return Response.json({ days: { '2612-03': { ...ZERO, commits_n: ready ? 3 : 0 } } })
      }
      return Response.json({})
    }))

    try {
      const view = render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <ChatsWorkbench fixedProject="ALPHA" />
          </MemoryRouter>
        </QueryClientProvider>,
      )
      try {
        await act(() => vi.advanceTimersByTimeAsync(100))
        expect(calendar).toBe(1)
        if (mode === 'long-discovery') {
          await act(() => vi.advanceTimersByTimeAsync(14_000))
          expect(lists).toBeGreaterThan(6)
        }

        ready = true
        await act(() => vi.advanceTimersByTimeAsync(2200))
        await act(() => vi.advanceTimersByTimeAsync(100))
        expect(calendar).toBe(2)
        expect(view.queryByText(/^3 commits$/)).not.toBeNull()

        otherPending = false
        await act(() => vi.advanceTimersByTimeAsync(2200))
        const polls = lists
        await act(() => vi.advanceTimersByTimeAsync(10_000))
        expect(lists).toBe(polls)
      } finally {
        view.unmount()
      }
    } finally {
      client.clear()
      vi.unstubAllGlobals()
      vi.useRealTimers()
    }
  },
)
