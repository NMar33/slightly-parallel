import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import { CalendarTab } from '../features/calendar/CalendarTab'
import { addDays, isoToday, startOfWeek } from '../features/calendar/model'

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/') })

const payload = (from: string, to: string) => ({
  project: 'p', projects: ['p'], from, to, today: isoToday(), days: {}, tasks: [], entries: [], milestones: [], sprints: [], sessions: [],
})

describe('CalendarWeekPage', () => {
  it('moves the picked day with the week, so the pane reads a day the range holds', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => {
      const u = new URL(url, 'http://x')
      const body = u.pathname === '/api/calendar' ? payload(u.searchParams.get('from')!, u.searchParams.get('to')!)
        : u.pathname === '/api/boards' ? { boards: [] } : { projects: [{ code: 'p' }] }
      return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
    }))
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    // The product path: the project's calendar tab, on its week view.
    window.history.replaceState(null, '', '/#view=week')
    render(<QueryClientProvider client={qc}><MemoryRouter><CalendarTab projectCode="p" /></MemoryRouter></QueryClientProvider>)
    await screen.findByLabelText('Picked day', undefined, { timeout: 10000 })
    const today = isoToday()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Previous week' })) })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Previous week' })) })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Previous week' })) })
    const hash = new URLSearchParams(window.location.hash.slice(1))
    expect(hash.get('week')).toBe(addDays(startOfWeek(today), -21))
    expect(hash.get('sel')).toBe(addDays(today, -21))
    // The first render loads the lazy calendar views: under a full parallel
    // run it outlasts the default 5 s, as the 10 s wait above allows for.
  }, 20_000)
})

function renderEmptyCalendar(view = '', project = '', boards: { id: string; name: string; projects: string[]; standalone: boolean }[] = []) {
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = new URL(url, 'http://x')
    const body = u.pathname === '/api/calendar'
      ? { ...payload(u.searchParams.get('from')!, u.searchParams.get('to')!), project: 'all', projects: [] }
      : u.pathname === '/api/boards' ? { boards } : { projects: [] }
    return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
  }))
  const hash = new URLSearchParams()
  if (view) hash.set('view', view)
  if (project) hash.set('project', project)
  window.history.replaceState(null, '', `/calendar#${hash}`)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><MemoryRouter><CalendarTab /></MemoryRouter></QueryClientProvider>)
}

it('offers Setup on the default calendar page before choosing a day', async () => {
  renderEmptyCalendar()
  await screen.findByRole('button', { name: 'Previous month' }, { timeout: 10000 })
  expect(await screen.findByRole('link', { name: /connect a project in setup/i })).toHaveAttribute('href', '/setup')
}, 20000)

it('disables creation in the empty milestones view', async () => {
  renderEmptyCalendar('milestones')
  const create = await screen.findByRole('button', { name: 'New milestone' }, { timeout: 10000 })
  expect(create).toBeDisabled()
  fireEvent.click(create)
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(await screen.findByRole('link', { name: /connect a project in setup/i })).toHaveAttribute('href', '/setup')
}, 20000)

it('ignores a removed project in a saved milestones URL', async () => {
  renderEmptyCalendar('milestones', 'removed')
  expect(await screen.findByRole('link', { name: /connect a project in setup/i })).toHaveAttribute('href', '/setup')
  expect(screen.getByRole('button', { name: 'New milestone' })).toBeDisabled()
})

it('allows the project of a standalone board without a project folder', async () => {
  renderEmptyCalendar('milestones', 'standalone', [{ id: 'bd_example', name: 'Standalone', projects: ['standalone'], standalone: true }])
  const create = await screen.findByRole('button', { name: 'New milestone' })
  await waitFor(() => expect(create).toBeEnabled())
  fireEvent.click(create)
  expect(await screen.findByRole('dialog')).toBeInTheDocument()
})

it('enables quick add immediately after Setup adds the first project', async () => {
  let projects: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    const u = new URL(url, 'http://x')
    const body = u.pathname === '/api/calendar'
      ? { ...payload(u.searchParams.get('from')!, u.searchParams.get('to')!), project: 'all', projects }
      : u.pathname === '/api/boards' ? { boards: [] } : { projects: projects.map((code) => ({ code })) }
    return { ok: true, status: 200, headers: new Headers({ 'content-type': 'application/json' }), json: async () => body, text: async () => JSON.stringify(body) }
  }))
  window.history.replaceState(null, '', '/calendar#view=week')
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const page = <QueryClientProvider client={qc}><MemoryRouter><CalendarTab /></MemoryRouter></QueryClientProvider>
  const beforeSetup = render(page)
  expect(await screen.findByRole('textbox', { name: 'Quick add' }, { timeout: 10000 })).toBeDisabled()
  await screen.findByRole('link', { name: /connect a project in setup/i })
  beforeSetup.unmount()
  projects = ['alpha']
  await qc.invalidateQueries({ queryKey: ['snapshot'] })
  render(page)
  await act(async () => { await qc.refetchQueries({ queryKey: ['snapshot'] }) })
  expect(qc.getQueryData(['snapshot'])).toEqual({ projects: [{ code: 'alpha' }] })
  await waitFor(() => expect(screen.queryByRole('link', { name: /connect a project in setup/i })).not.toBeInTheDocument())
  const calendarQuery = qc.getQueriesData<{ projects: string[] }>({ queryKey: ['calendar'] })
  expect(calendarQuery[0]?.[1]?.projects).toEqual([])
  expect(screen.getByRole('textbox', { name: 'Quick add' })).toBeEnabled()
}, 20000)
