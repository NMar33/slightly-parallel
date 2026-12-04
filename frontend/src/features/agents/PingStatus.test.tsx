import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { PingStatus } from './PingStatus'

afterEach(() => vi.unstubAllGlobals())

it('uses one status read across cards and distinguishes off, deferred, and unavailable', async () => {
  const fetch = vi.fn(async () => new Response(JSON.stringify({
    'cc-quiet': { state: 'quiet_hours', next_at: '2026-11-30T08:00:00+11:00' },
    'codex-wait': { state: 'waiting_input', next_at: null },
    'cc-draft': { state: 'waiting_draft', next_at: null, terminal_id: 't12345678',
      waiting_since: new Date(Date.now() - 120_000).toISOString() },
    'cc-external': { state: 'unavailable', next_at: null },
  }), { headers: { 'content-type': 'application/json' } }))
  vi.stubGlobal('fetch', fetch)
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <PingStatus agentId="cc-quiet" />
      <PingStatus agentId="codex-wait" />
      <PingStatus agentId="cc-draft" />
      <PingStatus agentId="cc-external" />
      <PingStatus agentId="cc-off" />
    </QueryClientProvider>,
  )
  expect(await screen.findByText(/^Keep-alive · Quiet hours · Earliest check /)).toBeTruthy()
  expect(screen.getByText('Keep-alive · Waiting for input verification')).toBeTruthy()
  expect(screen.getByText('Ping waiting · Your draft is in the input line · 2 min')).toBeTruthy()
  expect(screen.getByText('Keep-alive · Terminal unavailable for keep-alive')).toBeTruthy()
  expect(screen.getByText('Keep-alive · Off')).toBeTruthy()
  expect(fetch).toHaveBeenCalledTimes(1)
})
