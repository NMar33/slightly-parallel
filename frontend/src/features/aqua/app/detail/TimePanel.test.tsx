import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { TimeEntry } from '../../../project/timeEntry'
import TimePanel from './TimePanel'

/**
 * Invented entries in local wall time, and now injected as Sunday
 * 6 December 2026, 15:00 wherever the test runs: the days, the weekdays
 * and the clock times read the same in every zone.
 */
const NOW = new Date(2026, 11, 6, 15, 0).getTime()
const at = (day: number, h: number, m = 0) => new Date(2026, 11, day, h, m).toISOString()
const entry = (id: string, project: string, from: string, to?: string, over: Partial<TimeEntry> = {}): TimeEntry =>
  ({ id, project, started_at: from, ended_at: to, ...over })

let entries: TimeEntry[]
let reads: string[]
beforeEach(() => {
  reads = []
  entries = [
    entry('a', 'kiln', at(6, 9), at(6, 11)),
    entry('b', 'tidepool', at(6, 11, 30), at(6, 12)),
    entry('c', 'kiln', at(6, 14), undefined),
    // Started last night, ended this morning: in today's list, said as yesterday's start.
    entry('n', 'tidepool', at(5, 23), at(6, 0, 30)),
    entry('d', 'kiln', at(4, 10), at(4, 14)),
    // Sundays before: 1 h and 3 h, two without time, and the first entry five weeks back.
    entry('e', 'kiln', new Date(2026, 10, 29, 10).toISOString(), new Date(2026, 10, 29, 11).toISOString()),
    entry('f', 'kiln', new Date(2026, 10, 22, 10).toISOString(), new Date(2026, 10, 22, 13).toISOString()),
    entry('g', 'kiln', new Date(2026, 10, 1, 10).toISOString(), new Date(2026, 10, 1, 10, 30).toISOString()),
  ]
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    reads.push(url)
    if (url.startsWith('/api/time-entries')) return Response.json({ time_entries: entries })
    if (url.startsWith('/api/time/summary')) return Response.json({ today_min: 210, week_min: 450, per_project_min: { kiln: { today: 180, week: 420 }, tidepool: { today: 30, week: 30 } } })
    return new Response('', { status: 404 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={client}><TimePanel nowMs={NOW} /></QueryClientProvider>)
  return { client }
}

describe('the time panel', () => {
  it('shows the time by project on top, as the card does', async () => {
    mount()
    const table = await screen.findByRole('region', { name: 'Time by project' })
    expect(await within(table).findByText('kiln')).toBeTruthy()
    expect([...table.querySelectorAll('[data-timer-card-row]')].map((r) => r.textContent)).toEqual(['kiln3:007:00', 'tidepool0:300:30'])
  })

  it('draws the last seven days, oldest first, each bar split by project with its total', async () => {
    mount()
    await screen.findAllByText('tidepool', { selector: '[data-entry] span' })
    const week = [...document.querySelectorAll('[data-week-day]')]
    expect(week.map((d) => d.getAttribute('data-week-day'))).toEqual(['2026-11-30', '2026-12-01', '2026-12-02', '2026-12-03', '2026-12-04', '2026-12-05', '2026-12-06'])
    const today = document.querySelector('[data-week-day="2026-12-06"]')!
    // 2 h + 30 min + the open hour since 14:00.
    expect(today.textContent).toContain('3:30')
    expect(within(today as HTMLElement).getByRole('img').getAttribute('aria-label')).toBe('kiln 3:00, tidepool 0:30')
    expect(document.querySelector('[data-week-day="2026-12-02"]')!.querySelector('[role="img"]')).toBeNull()
  })

  it('sets today against the usual Sunday of the last four', async () => {
    mount()
    const usual = await screen.findByText(/usually on/)
    // 29 Nov 1 h, 22 Nov 3 h, 15 and 8 Nov none: 4 h over 4 Sundays.
    expect(usual.textContent).toBe('Today 3:30 · usually on Sundays 1:00')
    expect(usual).toHaveAttribute('title', 'The mean of the 4 same weekdays before today.')
  })

  it('lists today\'s entries read only, the open one marked running', async () => {
    mount()
    const list = await screen.findByRole('region', { name: 'Today’s entries' })
    await within(list).findAllByText('tidepool')
    const rows = [...list.querySelectorAll('[data-entry]')]
    expect(rows.map((r) => r.getAttribute('data-entry'))).toEqual(['n', 'a', 'b', 'c'])
    expect(rows[0]!.textContent).toBe('tidepoolyesterday 23:00–00:301:30')
    expect(rows[1]!.textContent).toBe('kiln09:00–11:002:00')
    expect(rows[3]!.textContent).toContain('14:00–now1:00')
    expect(rows[3]!.textContent).toContain('Running')
    expect(within(list).queryByRole('button')).toBeNull()
    expect(screen.getByRole('button', { name: 'Open the Timer page' })).toBeTruthy()
  })

  it('reads the Timer page\'s entries once, under its key, with no poll', async () => {
    const { client } = mount()
    await screen.findAllByText('tidepool', { selector: '[data-entry] span' })
    expect(reads.filter((u) => u.startsWith('/api/time-entries'))).toEqual(['/api/time-entries?limit=5000'])
    const q = client.getQueryCache().find({ queryKey: ['time-entries-all'] })!
    expect(q.observers.map((o) => o.options.refetchInterval)).toEqual([undefined])
  })
})

describe('the time panel when the entries cannot be read', () => {
  it('says so with the Timer page\'s error line, not «no entries»', async () => {
    vi.stubGlobal('fetch', vi.fn(async (url: string) => url.startsWith('/api/time-entries')
      ? new Response('down', { status: 500 }) : Response.json({ today_min: 0, per_project_min: {} })))
    mount()
    expect(await screen.findByText('The time entries could not be read')).toBeTruthy()
    expect(screen.queryByText('No time entries today.')).toBeNull()
  })
})
