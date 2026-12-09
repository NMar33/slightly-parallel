import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AquaSession } from '../model'
import { TerminalUsage } from './TerminalUsage'
import { FIRST_SORT, nextSort, sortUsage, type Usage, type UsageRow } from './usage'

// Invented tabs and readings; times are the server's own seconds, so nothing here reads a clock or a zone.
const T = 1_796_000_000
const use = (id: string, over: Partial<UsageRow>): UsageRow => ({
  id, label: `tab ${id}`, project: 'kiln', agent_id: '', role: 'chat', state: 'idle', memory_bytes: null, cpu_pct: null, procs_n: 1, ...over,
})
const tab = (id: string, state: string): AquaSession => ({
  id, kind: 'shell', label: `tab ${id}`, project: 'kiln', cwd: '/w', command: '', agent_id: '', task_id: '', created: '2026-12-01T10:00',
  backend: 'tmux', state, program: 'bash', last_output: 0,
} as AquaSession)

let answer: Usage
let posts: string[] = []
beforeEach(() => {
  posts = []
  answer = {
    sessions: [
      use('busy', { state: 'working', memory_bytes: 900e6, cpu_pct: 12.5 }),
      use('quiet', { memory_bytes: 300e6, cpu_pct: 40 }),
      use('shell', { project: '', memory_bytes: 2e9, cpu_pct: null }),
    ],
    measured_at: T + 12, cpu_measured_at: T, server: { self_rss: 250e6, self_cpu: 1.5, measured_at: T },
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === 'POST') { posts.push(url); return Response.json({ ok: true }) }
    if (url === '/api/terminal/usage') return Response.json(answer)
    return new Response('', { status: 404 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount(front = '') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  // The window's own list of tabs, as it already holds it: the rows take their state mark from it.
  client.setQueryData(['terminal', 'sessions'], { sessions: [tab('busy', 'working'), tab('quiet', 'idle'), tab('shell', 'idle')] })
  const openTab = vi.fn()
  render(<QueryClientProvider client={client}><TerminalUsage front={front} openTab={openTab} /></QueryClientProvider>)
  return { client, openTab }
}
const order = () => screen.getAllByRole('row').map((r) => r.getAttribute('data-usage-row')).filter(Boolean)

describe('who is eating', () => {
  it('lists the tabs heaviest memory first with their state mark, project, memory and CPU, then the server', async () => {
    mount()
    await screen.findByText('tab busy')
    expect(order()).toEqual(['shell', 'busy', 'quiet'])
    const busy = document.querySelector('[data-usage-row="busy"]')!
    expect(within(busy as HTMLElement).getByRole('img', { name: 'working' })).toBeTruthy()
    expect(busy.textContent).toContain('900 MB')
    expect(busy.textContent).toContain('12.5%')
    expect(document.querySelector('[data-usage-row="shell"]')!.textContent).toContain('No project')
    expect(document.querySelector('[data-usage-row="shell"]')!.textContent).toContain('—')
    const server = document.querySelector('[data-usage-server]')!
    expect(server.textContent).toBe('Slightly Parallel’s own server250 MB1.5%')
    // How old the CPU is: once, on its heading.
    expect(screen.getByRole('columnheader', { name: /CPU/ })).toHaveAttribute('title', expect.stringContaining('12 s'))
  })

  it('sorts by a heading: CPU heaviest first, again the other way, the rows without a number last', async () => {
    mount()
    await screen.findByText('tab busy')
    fireEvent.click(screen.getByRole('button', { name: 'CPU' }))
    expect(order()).toEqual(['quiet', 'busy', 'shell'])
    expect(screen.getByRole('columnheader', { name: /CPU/ })).toHaveAttribute('aria-sort', 'descending')
    fireEvent.click(screen.getByRole('button', { name: /CPU/ }))
    expect(order()).toEqual(['busy', 'quiet', 'shell'])
  })

  it('sorts by name and by project too', async () => {
    mount()
    await screen.findByText('tab busy')
    fireEvent.click(screen.getByRole('button', { name: 'Name' }))
    expect(order()).toEqual(['busy', 'quiet', 'shell'])
    expect(screen.getByRole('columnheader', { name: /Name/ })).toHaveAttribute('aria-sort', 'ascending')
    fireEvent.click(screen.getByRole('button', { name: /Name/ }))
    expect(order()).toEqual(['shell', 'quiet', 'busy'])
    fireEvent.click(screen.getByRole('button', { name: 'Project' }))
    expect(order()).toEqual(['shell', 'busy', 'quiet'])
  })

  it('puts an idle tab to sleep at once, and asks first for one at work, warning when it is the tab in front', async () => {
    mount('busy')
    await screen.findByText('tab busy')
    fireEvent.click(screen.getByRole('button', { name: 'Put tab quiet to sleep' }))
    await waitFor(() => expect(posts).toEqual(['/api/terminal/sessions/quiet/sleep']))
    expect(screen.queryByRole('dialog')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Put tab busy to sleep' }))
    const ask = screen.getByRole('dialog', { name: 'Put tab busy to sleep' })
    expect(ask.querySelector('[data-front-warning]')).toBeTruthy()
    expect(posts).toHaveLength(1)
    fireEvent.click(within(ask).getByRole('button', { name: 'Cancel' }))
    expect(posts).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Put tab busy to sleep' }))
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Sleep' }))
    await waitFor(() => expect(posts).toEqual(['/api/terminal/sessions/quiet/sleep', '/api/terminal/sessions/busy/sleep']))
  })

  it('brings a tab to the front by its name', async () => {
    const { openTab } = mount()
    fireEvent.click(await screen.findByRole('button', { name: /tab quiet$/ }))
    expect(openTab).toHaveBeenCalledWith('quiet')
  })

  it('polls every 10 s while shown and not at all once gone', async () => {
    const { client } = mount()
    await screen.findByText('tab busy')
    const query = client.getQueryCache().find({ queryKey: ['terminal', 'usage'] })!
    expect(query.observers.map((o) => o.options.refetchInterval)).toEqual([10_000])
    act(() => cleanup())
    expect(query.getObserversCount()).toBe(0)
  })

  it('says where CPU is missing', async () => {
    answer = { ...answer, cpu_measured_at: null, server: null }
    mount()
    await screen.findByText('tab busy')
    expect(screen.getByRole('columnheader', { name: /CPU/ })).toHaveAttribute('title', expect.stringContaining('monitor is off'))
    expect(document.querySelector('[data-usage-server]')).toBeNull()
  })
})

describe('the usage order', () => {
  it('turns round on the same heading and starts heaviest first on another', () => {
    expect(nextSort(FIRST_SORT, 'memory')).toEqual({ by: 'memory', descending: false })
    expect(nextSort({ by: 'memory', descending: false }, 'cpu')).toEqual({ by: 'cpu', descending: true })
    // A name starts A to Z, as the limit panel's table.
    expect(nextSort(FIRST_SORT, 'label')).toEqual({ by: 'label', descending: false })
  })

  it('keeps rows without a number last and ties in the server\'s order', () => {
    const rows = [use('a', { memory_bytes: 1 }), use('b', { memory_bytes: null }), use('c', { memory_bytes: 1 }), use('d', { memory_bytes: 5 })]
    expect(sortUsage(rows, FIRST_SORT).map((r) => r.id)).toEqual(['d', 'a', 'c', 'b'])
    expect(sortUsage(rows, { by: 'memory', descending: false }).map((r) => r.id)).toEqual(['a', 'c', 'd', 'b'])
  })
})
