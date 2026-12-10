import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { hoursMinutes } from '../../../../lib/zoneTime'
import { EMPTY_FACTS, type CalSession, type CalTask, type CalendarPayload } from '../../../calendar/model'
import { DashboardRecord } from '../dashboard'
import { closeDetail, settleDetail } from './detailStore'
import ClockPanel from './ClockPanel'

/**
 * Invented data; the clock is injected as a local wall time (15:00 on
 * 6 December wherever the test runs), so the days and the hour here read
 * the same in every zone. A zone's own time is worked out by lib/zoneTime.
 */
const NOW = new Date(2026, 11, 6, 15, 0).getTime()

const task = (id: string, over: Partial<CalTask>): CalTask => ({
  id, title: `task ${id}`, project: 'kiln', status: 'todo', priority: '', assignee: '', created: '2026-11-01', due: '', planned: '',
  resurface: '', done: '', archived: false, sprint_id: '', milestone_id: '', tags: '', ...over,
})
const chat = (id: string, date: string): CalSession => ({
  id, project: 'kiln', agent_id: `cc-${id}`, date, start: '10:00', end: '11:00', minutes: 60, turns: 4, l1: `chat ${id}`,
  git: { commits: 0, files: 0, add: 0, del: 0 },
})
const payload = (from: string, to: string): CalendarPayload => ({
  project: 'all', projects: ['kiln', 'tidepool'], from, to, today: '2026-12-06',
  days: {
    // hours_by_project as the new server sends it; the 3rd as an older server does, without it.
    '2026-12-06': { ...EMPTY_FACTS, sessions: 1, hours_min: 150, hours_by_project: { tidepool: 30, kiln: 120 } },
    '2026-12-03': { ...EMPTY_FACTS, sessions: 2, hours_min: 90 },
  },
  tasks: [
    task('due', { due: '2026-12-06' }),
    task('weekly', { resurface: '2026-12-02', resurface_every_days: 7 }),
    task('planned', { planned: '2026-12-09', project: 'tidepool' }),
  ],
  entries: [{
    id: 'ce_1', project: 'kiln', kind: 'meeting', date: '2026-12-06', time: '10:00', end_date: '', end_time: '', title: 'standup call', body: '',
    task_id: '', milestone_id: '', people: '', link: '', status: 'open', created_at: '', updated_at: '', actor: '', source: 'calendar',
  }],
  milestones: [], sprints: [],
  sessions: [chat('s1', '2026-12-06'), chat('gone', '2026-12-06')],
})

let reads: string[] = []
// The panel's width, as the window lays it out (jsdom has no layout).
let sheetWidth = 900
class NoResize { observe() {} unobserve() {} disconnect() {} }
beforeEach(() => {
  reads = []
  sheetWidth = 900
  vi.stubGlobal('ResizeObserver', NoResize)
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockImplementation(() => sheetWidth)
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    reads.push(url)
    const range = new URL(url, 'http://x').searchParams
    if (url.startsWith('/api/calendar')) return Response.json(payload(range.get('from')!, range.get('to')!))
    return new Response('', { status: 404 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); localStorage.clear() })

function mount(zones: string[] = [], openRecord: ((id: string) => boolean) | null = null, hasChat: (agent: string) => boolean = (agent) => agent === 'cc-s1') {
  localStorage.setItem('sp-aqua-window-layout', JSON.stringify({ clockZones: zones }))
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const openChat = vi.fn()
  // By default only s1's agent has a terminal tab in the window.
  render(<QueryClientProvider client={client}><MemoryRouter><DashboardRecord.Provider value={openRecord}>
    <ClockPanel openChat={openChat} hasChat={hasChat} nowMs={NOW} />
  </DashboardRecord.Provider></MemoryRouter></QueryClientProvider>)
  return { client, openChat }
}

describe('the clock panel', () => {
  it('reads the month of every project once, with no polling', async () => {
    const { client } = mount()
    await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    // The window's own reads (its tab list) are the window's; the panel's one is the month.
    expect(reads.filter((url) => url.startsWith('/api/calendar'))).toEqual(['/api/calendar?project=all&from=2026-11-30&to=2027-01-03'])
    const month = client.getQueryCache().find({ queryKey: ['calendar', 'all', '2026-11-30', '2027-01-03'] })!
    expect(month.observers.map((o) => o.options.refetchInterval)).toEqual([undefined])
  })

  it('shows today picked: its tasks, its time by project and its chats, read only; a chat goes to the window', async () => {
    const { openChat } = mount()
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    expect(within(day).getByText('task due')).toBeTruthy()
    const time = within(day).getByRole('list', { name: 'time by project' })
    expect(within(time).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['kiln2h 00m', 'tidepool30m'])
    // Nothing to add or edit here.
    expect(within(day).queryByLabelText('Quick add')).toBeNull()
    expect(within(day).queryByTitle('A task due this day')).toBeNull()
    expect(within(day).getByRole('button', { name: 'Close the day' })).not.toHaveAttribute('title')
    fireEvent.click(within(day).getByRole('button', { name: /chat s1/ }))
    expect(openChat).toHaveBeenCalledWith('cc-s1')
  })

  it('draws a repeating task ahead on each return of the month, and a day from an older server without its split', async () => {
    mount()
    await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    for (const day of ['2026-12-02', '2026-12-09', '2026-12-16', '2026-12-23', '2026-12-30']) {
      expect(within(screen.getByRole('button', { name: new RegExp(`^${day}`) })).getByText('task weekly'), day).toBeTruthy()
    }
    fireEvent.click(screen.getByRole('button', { name: /^2026-12-03/ }))
    const day = screen.getByRole('complementary', { name: 'Day 2026-12-03' })
    expect(within(day).queryByRole('list', { name: 'time by project' })).toBeNull()
    expect(within(day).getByText(/2 chats/)).toBeTruthy()
  })

  it('shows another day by a click on it, and by the arrows and Enter from today', async () => {
    mount()
    await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    fireEvent.click(screen.getByRole('button', { name: /^2026-12-09/ }))
    const ninth = screen.getByRole('complementary', { name: 'Day 2026-12-09' })
    expect(within(ninth).getByText('task planned')).toBeTruthy()
    expect(screen.queryByRole('complementary', { name: 'Day 2026-12-06' })).toBeNull()
    const ninthCell = screen.getByRole('button', { name: /^2026-12-09/ })
    expect(ninthCell).toHaveAttribute('aria-pressed', 'true')
    act(() => ninthCell.focus())
    fireEvent.keyDown(ninthCell, { key: 'ArrowUp' })
    fireEvent.keyDown(document.activeElement!, { key: 'Enter' })
    expect(screen.getByRole('complementary', { name: 'Day 2026-12-02' })).toBeTruthy()
  })

  it('keeps the day beside a wide month at its own width, with item lines and no count', async () => {
    mount()
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    expect(day).toHaveClass('w-[320px]')
    expect(document.querySelector('[data-day-count]')).toBeNull()
  })

  it('draws as text what opens nothing here: entries, tasks without the dashboard view, a chat with no tab', async () => {
    mount()
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    expect(within(day).getByText('standup call').closest('button')).toBeNull()
    expect(within(day).getByText('task due').closest('button')).toBeNull()
    expect(within(day).getByRole('button', { name: /chat s1/ })).toBeTruthy()
    expect(within(day).getByText('chat gone').closest('button, a')).toBeNull()
    // A pill drawn as text is part of its day: a click on it picks the day.
    fireEvent.click(screen.getAllByText('task weekly').find((el) => el.closest('[data-day="2026-12-09"]'))!)
    expect(screen.getByRole('complementary', { name: 'Day 2026-12-09' })).toBeTruthy()
  })

  it('turns a chat into a button when its tab opens while the panel is open', async () => {
    const tabs = new Set(['cc-s1'])
    const { client } = mount([], null, (agent) => tabs.has(agent))
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    expect(within(day).getByText('chat gone').closest('button')).toBeNull()
    // The window's tab list changes: the panel hears it through the query the window holds.
    tabs.add('cc-gone')
    act(() => { client.setQueryData(['terminal', 'sessions'], { sessions: [{ id: 'gone-tab', agent_id: 'cc-gone' }] }) })
    await waitFor(() => expect(within(day).getByText('chat gone').closest('button')).toBeTruthy())
  })

  it('opens a task in the window\'s dashboard view where there is one, closing the panel', async () => {
    const openRecord = vi.fn(() => true)
    mount([], openRecord)
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    fireEvent.click(within(day).getByRole('button', { name: /task due/ }))
    expect(openRecord).toHaveBeenCalledWith('due')
    act(() => closeDetail('yield'))
    settleDetail(() => {})
  })

  it('shows a narrow month as density only, the picked day under it, still picked by a click', async () => {
    sheetWidth = 500
    mount()
    const day = await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    // No item lines in the cells: the day's list says what is on it.
    expect(screen.queryAllByText('task weekly').filter((el) => el.closest('[data-day]'))).toEqual([])
    expect(within(day).getByText('task due')).toBeTruthy()
    // A day with only planned items still says so: its count, where the lines would be.
    expect(document.querySelector('[data-day="2026-12-09"] [data-day-count]')!.textContent).toBe('2 items')
    expect(document.querySelector('[data-day="2026-12-08"] [data-day-count]')).toBeNull()
    // The day's pane takes the section's whole width under the month.
    expect(day).toHaveClass('w-full')
    fireEvent.click(screen.getByRole('button', { name: /^2026-12-09/ }))
    expect(screen.getByRole('complementary', { name: 'Day 2026-12-09' })).toBeTruthy()
  })

  it('steps to the next month and reads its range', async () => {
    mount()
    await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    fireEvent.click(screen.getByRole('button', { name: 'Next month' }))
    await waitFor(() => expect(reads).toContain('/api/calendar?project=all&from=2026-12-28&to=2027-01-31'))
    expect(screen.getByRole('button', { name: /January 2027/ })).toBeTruthy()
  })

  it('shows each kept zone at the hour slid to here, and back to now', async () => {
    mount(['Asia/Tokyo', 'UTC'])
    await screen.findByRole('complementary', { name: 'Day 2026-12-06' })
    const here = () => document.querySelector('[data-zone-here]')!.textContent
    const cell = (zone: string) => document.querySelector(`[data-clock-zone="${zone}"]`)!.textContent
    expect(here()).toBe('When it is 15:00 here')
    expect(cell('Asia/Tokyo')).toContain(hoursMinutes(NOW, 'Asia/Tokyo'))
    expect(screen.queryByRole('button', { name: 'Back to now' })).toBeNull()
    const slider = screen.getByRole('slider')
    fireEvent.change(slider, { target: { value: '90' } })
    expect(here()).toBe('When it is 16:30 here')
    expect(cell('UTC')).toContain(hoursMinutes(NOW + 90 * 60_000, 'UTC'))
    expect(slider).toHaveAttribute('aria-valuetext', '16:30, 6 Dec')
    fireEvent.change(slider, { target: { value: '-720' } })
    expect(here()).toBe('When it is 03:00 here')
    fireEvent.click(screen.getByRole('button', { name: 'Back to now' }))
    expect(here()).toBe('When it is 15:00 here')
  })

  it('says where zones are added when the window keeps none, with no slider to move', async () => {
    mount()
    expect(await screen.findByText('No other time zones: the clock’s card adds them.')).toBeTruthy()
    expect(screen.queryByRole('slider')).toBeNull()
  })
})
