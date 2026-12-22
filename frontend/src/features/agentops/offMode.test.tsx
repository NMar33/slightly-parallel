import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { SETTINGS_QUERY_KEY } from '../../lib/settings'
import './ViewMenu'
import './MirrorScreen'
import { TermApp } from '../aqua/app/TermApp'

vi.mock('../aqua/app/ResourceMeter', () => ({ ResourceMeter: () => null }))
vi.mock('../aqua/app/UsageSquare', () => ({ UsageSquare: () => null }))
vi.mock('../aqua/app/Clock', () => ({ TitleClock: () => null }))
vi.mock('../aqua/app/sidebars', () => ({ LeftSidebar: () => null, RightSidebar: () => null }))
vi.mock('../terminal/Screen', () => ({ Screen: () => null }))

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); localStorage.clear() })

const tab = {
  id: 'Atlas', label: 'Atlas', agent_id: 'Nova', project: 'app', state: 'working', kind: 'start',
  command: '', program: '', backend: 'plain', created: '', task_id: '', cwd: '', last_output: 0,
}

// The enabled case proves that the counter sees the requests it must not find when the mode is off.
it.each([false, true])('the terminal asks for team data only while team mode is on (%s)', async on => {
  vi.useFakeTimers()
  const calls: string[] = []
  const data: Record<string, unknown> = {
    '/api/terminal/state': { enabled: true, supported: true, projects: { app: 'app' }, tmux: true },
    '/api/terminal/sessions': { sessions: [tab], counts: {} },
    '/api/terminal/groups': { groups: [] },
    '/api/settings': { groups: [{ settings: [{ key: 'agents.multi_agent_development', value: on }] }] },
    '/api/agentops/ops_read': fixture,
  }
  vi.stubGlobal('fetch', async (url: string) => {
    calls.push(url)
    return Response.json(data[url] ?? {}, { status: url in data ? 200 : 404 })
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  client.setQueryData(['terminal', 'state'], data['/api/terminal/state'])
  client.setQueryData(SETTINGS_QUERY_KEY, data['/api/settings'])
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={['/term']}>
    <TermApp />
  </MemoryRouter></QueryClientProvider>)
  for (let step = 0; step < 12; step++) await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
  expect(calls).toContain('/api/terminal/sessions')
  const team = calls.filter(url => url.includes('/agentops/'))
  if (on) expect(team.length).toBeGreaterThan(0)
  else expect(team).toEqual([])
})
