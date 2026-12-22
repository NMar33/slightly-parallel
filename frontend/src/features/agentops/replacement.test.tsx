import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { AgentsPage } from '../aqua/app/pages/AgentsPage'
import { TermApp } from '../aqua/app/TermApp'
import { RestoreCard } from '../aqua/app/parts'
import { replacementLabel } from './Display'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'

vi.mock('../terminal/Screen', () => ({ Screen: () => null }))
afterEach(() => { cleanup(); vi.unstubAllGlobals(); localStorage.clear() })

const replacement = { successor_id: 'Sol', successor_name: 'Vega', at: '2026-01-02T00:00:00Z' }
const rows = [
  { id: 'Atlas', label: 'Atlas', replacement, active_member: false },
  { id: 'Nova', label: 'Nova', active_member: false },
  { id: 'Astra', label: 'Astra', replacement, active_member: true },
]
const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })

function mount(mode: boolean) {
  const posts: unknown[] = []
  const routes: Record<string, unknown> = {
    '/api/terminal/state': { enabled: true, supported: true, projects: { app: 'app' }, tmux: true },
    '/api/terminal/sessions': { sessions: [{ id: 'Sirius', label: 'Sirius', agent_id: 'Sirius', state: 'asleep', asleep: true, project: 'app', replacement }] },
    '/api/terminal/groups': { groups: [] },
    '/api/settings': { groups: [{ settings: [{ key: 'agents.multi_agent_development', value: mode }] }] },
    '/api/agentops/ops_read': fixture,
    '/api/terminal/restore': { needed: rows.length, sessions: rows },
  }
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/restore') && init?.method === 'POST') {
      posts.push(JSON.parse(String(init.body)))
      return Response.json({ results: rows.map(({ id, label, active_member, replacement }) => ({
        id, label, ok: active_member, status: active_member ? 'restored' : 'skipped', reason: replacement ? 'replaced' : 'not_member',
      })) })
    }
    return Response.json(routes[url] ?? {}, { status: url in routes ? 200 : 404 })
  })
  render(<QueryClientProvider client={client()}><MemoryRouter initialEntries={['/term']}><TermApp /></MemoryRouter></QueryClientProvider>)
  return posts
}

it('uses server membership even after a replacement and separates skips from failures', async () => {
  const posts = mount(true)
  const run = await screen.findByText('Restore only active team members · 1')
  expect(screen.getByText('Restore all · 3')).toBeVisible()
  expect(screen.getByRole('tab', { name: /Sirius · replaced → Vega/ })).toBeVisible()
  fireEvent.click(screen.getByText(/Skipped when restoring active members only · 2/))
  expect(screen.getByText('Atlas · replaced → Vega')).toBeVisible()
  expect(screen.getByText('Nova · Not an active team member')).toBeVisible()
  fireEvent.click(run)
  expect(await screen.findByText('skipped: replaced → Vega')).toBeVisible()
  expect(screen.getByText('skipped: Not an active team member')).toBeVisible()
  expect(screen.queryByText('Restore needs attention')).toBeNull()
  expect(posts).toEqual([{ actor: 'operator', active_only: true }])
  fireEvent.click(screen.getByText('Restore all · 3'))
  expect(posts[1]).toEqual({ actor: 'operator' })
})

it('keeps the original restore action when mode is off even with cached facts', async () => {
  const posts = mount(false)
  const run = await screen.findByText('Restore all')
  expect(screen.queryByText(/active team members|replaced →/)).toBeNull()
  fireEvent.click(run)
  expect(posts).toEqual([{ actor: 'operator' }])
})

it('does not guess missing membership or reveal a hidden successor', () => {
  expect(replacementLabel({ ...replacement, successor_id: null })).toBe('replaced')
  expect(replacementLabel({ ...replacement, successor_name: null })).toBe('replaced → Sol')
  render(<RestoreCard rows={[{ id: 'Sol', label: 'Sol' }]} results={null} failedRequest={false}
    running={false} onRun={vi.fn()} onActive={vi.fn()} onClose={vi.fn()} />)
  expect(screen.getByText('Could not verify team membership')).toBeVisible()
  expect(screen.queryByText(/Restore only/)).toBeNull()
})

it('labels the same participant on the graph and in the work table', () => {
  const view = projectView({ ...fixture, agents: fixture.agents.map(a => a.name === 'Atlas' ? { ...a, replacement } : a) })
  render(<QueryClientProvider client={client()}><TeamGraph team={view.teams[0]} view={view} open={vi.fn()} /></QueryClientProvider>)
  expect(screen.getByText('replaced → Vega')).toBeVisible()
  fireEvent.click(screen.getByText('Activity'))
  expect(within(screen.getByRole('table', { name: 'Who works where' })).getByText('replaced → Vega')).toBeVisible()
})

it('shows an authorized successor on Agents', async () => {
  vi.stubGlobal('fetch', async () => Response.json({ agents: [{ name: 'Atlas', agent_id: 'Sol', times: [], replacement }] }))
  render(<QueryClientProvider client={client()}><AgentsPage teamMode project="app" now={0}
    liveOf={() => null} onGo={vi.fn()} onResume={vi.fn()} onWake={vi.fn()} /></QueryClientProvider>)
  expect(await screen.findByText('replaced → Vega')).toBeVisible()
})

it('reports a failed membership check after the preview without claiming success', () => {
  const props = { rows, results: [{ id: 'Astra', label: 'Astra', ok: false, status: 'skipped' as const, reason: 'membership_unavailable' as const }],
    failedRequest: false, running: false, onRun: vi.fn(), onClose: vi.fn() }
  const { rerender } = render(<RestoreCard {...props} onActive={vi.fn()} />)
  expect(screen.getByText('All terminals skipped')).toBeVisible()
  expect(screen.getByText('skipped: Could not verify team membership')).toBeVisible()
  rerender(<RestoreCard {...props} />)
  expect(screen.getByText('Skipped')).toBeVisible()
  expect(screen.queryByText(/membership|replaced →/)).toBeNull()
})
