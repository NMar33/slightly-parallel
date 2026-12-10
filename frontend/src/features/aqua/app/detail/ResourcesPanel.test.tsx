import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ResourceMeter } from '../ResourceMeter'
import ResourcesPanel from './ResourcesPanel'

// Invented readings: an hour of three points, in seconds since the epoch (no clock or zone is read).
const T0 = 1_796_000_000
const sample = { ts: T0 + 3600, cpu: 31, load1: 1.25, mem_pct: 62, mem_used: 9e9, mem_total: 16e9, net_rx: 2048, net_tx: 512, temp_c: 55, self_rss: 2e8 }
const now = (enabled = true) => ({ enabled, interval: 5, sample, spark: [sample], open: [], unseen: 0, ping: null, cost: null })
const series = {
  from: T0, to: T0 + 3600, tier: 0, bucket: 5, points: 3, gaps: [], events: [],
  series: { t: [T0, T0 + 1800, T0 + 3600], cpu: [10, 20, 30], mem_pct: [50, 55, 60], self_rss: [1e8, 2e8, 3e8], net_rx: [1, 2, 3], net_tx: [1, 1, 1], temp_c: [50, 52, 54], disk_read: [5, 5, 5], ping_ms: [20, 21, 22] },
}

class NoResize { observe() {} unobserve() {} disconnect() {} }
let requests: string[] = []
let monitorOn = true

beforeEach(() => {
  requests = []
  monitorOn = true
  vi.stubGlobal('ResizeObserver', NoResize)
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    requests.push(url)
    if (url === '/api/settings') return Response.json({ groups: [] })
    if (url === '/api/monitor/now') return Response.json(now(monitorOn))
    if (url.startsWith('/api/monitor/series')) return Response.json(series)
    if (url === '/api/terminal/usage') return Response.json({ sessions: [], measured_at: T0, cpu_measured_at: null, server: null })
    return new Response('', { status: 404 })
  }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount(panel = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(<QueryClientProvider client={client}><ResourceMeter />{panel && <ResourcesPanel openChat={() => {}} hasChat={() => false} openTab={() => {}} front="" />}</QueryClientProvider>)
  return { client, view }
}

describe('the resources panel', () => {
  it('shows the tiles now and the hour of CPU, memory, temperature, network and the server\'s own memory', async () => {
    mount()
    const strips = await screen.findByRole('region', { name: 'Over the last' })
    await waitFor(() => expect(within(strips).getByText('Slightly Parallel memory')).toBeTruthy())
    for (const title of ['CPU', 'Memory', 'Network', 'Temperature']) expect(within(strips).getAllByText(title).length).toBeGreaterThan(0)
    // The Monitor page's other strips stay on its page.
    expect(within(strips).queryByText('Disk traffic')).toBeNull()
    expect(within(strips).queryByText('Connection')).toBeNull()
    expect(screen.getByText('load 1.25')).toBeTruthy()
    expect(within(strips).getByRole('radio', { name: /1h/ })).toHaveAttribute('aria-checked', 'true')
  })

  it('reads the meter\'s own query for the reading now and polls the hour every 10 s only while open', async () => {
    const { client, view } = mount()
    await screen.findByRole('region', { name: 'Over the last' })
    await waitFor(() => expect(requests.filter((url) => url.startsWith('/api/monitor/series'))).toEqual(['/api/monitor/series?range=1h']))
    expect(requests.filter((url) => url === '/api/monitor/now')).toHaveLength(1)
    const hour = client.getQueryCache().find({ queryKey: ['monitor', 'series', '1h'] })!
    expect(hour.observers.map((o) => o.options.refetchInterval)).toEqual([10_000])
    // The panel closed: the meter stays, the hour's read is gone.
    view.rerender(<QueryClientProvider client={client}><ResourceMeter /></QueryClientProvider>)
    expect(hour.getObserversCount()).toBe(0)
    expect(client.getQueryCache().find({ queryKey: ['terminal', 'usage'] })!.getObserversCount()).toBe(0)
    expect(client.getQueryCache().find({ queryKey: ['monitor', 'now'] })!.getObserversCount()).toBe(1)
  })

  it('mounts no read of its own while closed', async () => {
    const { client } = mount(false)
    await screen.findByRole('button', { name: 'System resources' })
    expect(client.getQueryCache().findAll({ queryKey: ['monitor', 'series'] })).toEqual([])
    expect(client.getQueryCache().findAll({ queryKey: ['terminal', 'usage'] })).toEqual([])
  })

  it('says the monitor is off when it is', async () => {
    monitorOn = false
    mount()
    expect(await screen.findByText('The monitor is off.')).toBeTruthy()
  })
})
