import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import { CalendarTab } from '../features/calendar/CalendarTab'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/') })

const task = {
  id: 'tk_a', title: 'Ship the month', project: 'p', status: 'todo', priority: '', assignee: '', created: '', due: '2026-09-15',
  planned: '', resurface: '', done: '', archived: false, sprint_id: '', milestone_id: '', tags: '',
}
const payload = (from: string, to: string) => ({
  project: 'p', projects: ['p'], from, to, today: '2026-09-10', days: {}, tasks: [task], entries: [], milestones: [], sprints: [],
  sessions: [{ id: 's1', project: 'p', agent_id: 'cc-s1', date: '2026-09-15', start: '10:00', end: '10:20', minutes: 20, turns: 3, l1: 'chat s1', git: { commits: 0, files: 0, add: 0, del: 0 } }],
})

describe('CalendarMonthPage', () => {
  it('picks a day from the grid into the hash, opens it, and closes it again', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const u = new URL(url, 'http://x')
      const body = u.pathname === '/api/calendar' ? payload(u.searchParams.get('from')!, u.searchParams.get('to')!)
        : u.pathname === '/api/boards' ? { boards: [] } : { projects: [{ code: 'p' }] }
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    window.history.replaceState(null, '', '/#month=2026-09')
    render(<QueryClientProvider client={qc}><MemoryRouter><CalendarTab projectCode="p" /></MemoryRouter></QueryClientProvider>)
    // The first render loads the lazy calendar views: under a full parallel run it outlasts the default 5 s.
    const cell = await screen.findByRole('button', { name: '2026-09-15, 1 item' }, { timeout: 10000 })
    expect(within(cell).getByText('Ship the month')).toBeInTheDocument()

    await act(async () => { fireEvent.click(cell) })
    expect(new URLSearchParams(window.location.hash.slice(1)).get('sel')).toBe('2026-09-15')
    const day = await screen.findByRole('complementary', { name: 'Day 2026-09-15' })
    // The page leaves the chats as links to their page.
    expect(within(day).getByRole('link', { name: /chat s1/ })).toHaveAttribute('href', '/sessions#sel=s1')
    expect(screen.getByRole('button', { name: '2026-09-15, 1 item' })).toHaveAttribute('aria-pressed', 'true')

    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '2026-09-15, 1 item' })) })
    expect(new URLSearchParams(window.location.hash.slice(1)).get('sel') ?? '').toBe('')
    expect(screen.queryByRole('complementary', { name: 'Day 2026-09-15' })).toBeNull()
  }, 20_000)
})
