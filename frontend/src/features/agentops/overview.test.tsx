import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { WorkTable } from './Activity'
import AgentOpsPage from './AgentOpsPage'
import { MODE, projectView } from './snapshot'
import type { Overview, Values } from './view'

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals() })

const now = '2030-01-01T10:00:00Z'
const ago = (minutes: number) => new Date(Date.parse(now) - minutes * 60_000).toISOString()
const seats = fixture.objects.filter(o => o.type === 'Participation')
const hub = fixture.objects.find(o => o.type === 'Hub' && o.name === 'Nova')!
const calm: Overview = {
  last_event: { value: 'turn', source: 'cli', at: ago(5) }, waiting: [], reviews: [],
  place: { value: 'refs/heads/Vega', source: 'server', directory: 'app/Vega' },
  head: { value: 'c'.repeat(40), source: 'server', at: now, ref: 'refs/heads/Vega' },
  delivery: { value: 0, source: 'server', at: now }, terminal: { value: 'no_known_stall', source: 'cli', at: now },
}

const withFacts = (facts: Overview[]) => fixture.objects.map(o => o.type === 'Participation'
  ? { ...o, overview: facts[seats.findIndex(s => s.id === o.id)] ?? calm } : o)

/** The row of the first agent, with these facts beside calm teammates. */
function row(facts: Overview, open = vi.fn()) {
  vi.useFakeTimers({ now: new Date(now), toFake: ['Date'] })
  render(<WorkTable team={projectView({ ...fixture, objects: withFacts([facts]),
    actions: { [seats[0]!.agent_id!]: { allowed: ['open_terminal'], blocked: {} } } }).teams[0]!} open={open} />)
  return within(screen.getByText(seats[0]!.agent_id!).closest('tr')!)
}

it('keeps a calm row compact without source noise or missing-fields footer', () => {
  const calmRow = row(calm)
  expect(calmRow.getByText('Vega')).toBeVisible()
  expect(calmRow.getByText('ccccccc')).toBeVisible()
  expect(calmRow.queryByText(/Server data|CLI data|Agent report|Elapsed time/)).toBeNull()
  expect(calmRow.queryByText(/No new events|Known error|Unknown|Recipient/)).toBeNull()
  expect(screen.queryByText(/Server has not supplied/)).toBeNull()
})

it('opens the details of what a troubled agent waits for without source clutter', () => {
  const open = vi.fn()
  const cells = row({ ...calm,
    last_event: { value: 'command', source: 'agent', at: ago(45) }, quiet_s: { value: 2700, source: 'timer', at: now },
    waiting: [{ value: { kind: 'hub', id: hub.id }, source: 'agent', at: ago(50), reason: 'Needs a go' }],
    reviews: [{ value: 'started', source: 'agent', at: ago(50), request_id: 'review', round: 2, revision: { sha: 'd'.repeat(40) } }],
    delivery: { value: 2, source: 'server', at: now, oldest_at: ago(12), reason: 'permission' },
    terminal: { value: 'question', source: 'cli', at: now, since: ago(12), question: 'permission', text: 'Run the tests?' },
    error: { value: 'delivery_failed', source: 'server', at: ago(50) } }, open)
  expect(cells.getByText('No new events for 45 min')).toBeVisible()
  expect(cells.queryByText(/Elapsed time|Agent report|Server data|CLI data/)).toBeNull()
  expect(cells.getByText('Needs a go')).toBeVisible()
  expect(cells.getByText(hub.name!)).toBeVisible()
  expect(cells.getByText(/Known error/)).toBeVisible()
  expect(cells.getByText('2 waiting · 12 min')).toBeVisible()
  const text = cells.getByText(/Run the tests\?/)
  expect(text).not.toBeVisible()
  fireEvent.click(cells.getByText('question · 12 min'))
  expect(text).toBeVisible()
  expect(text).toHaveTextContent('The agent is waiting for operator permission.')
  fireEvent.click(cells.getByRole('button', { name: 'Atlas' }))
  expect(open).toHaveBeenCalledWith('terminal-Atlas')
})

it('still says what is awaited when the server withholds both free texts', () => {
  const cells = row({ ...calm, waiting: [{ value: { kind: 'agent', id: null }, source: 'agent', at: ago(3) }],
    terminal: { value: 'question', source: 'cli', at: now, since: ago(3), question: 'permission' } })
  expect(cells.getByText(/Recipient hidden/)).toHaveTextContent('Recipient hidden')
  fireEvent.click(cells.getByText('question · 3 min'))
  expect(cells.getByText(/The agent is waiting for operator permission\./)).toBeVisible()
  expect(cells.getByText(/Answer it in its tab/)).toBeVisible()
})

it('shows the branch on disk and the recorded one only when they differ', () => {
  const cells = row({ ...calm, head: { ...calm.head!, ref: 'refs/heads/Nova' } })
  expect(cells.getByText('Nova')).toBeVisible()
  expect(cells.getByText('Workspace · Branch · Vega')).toBeVisible()
  cleanup()
  expect(row({ ...calm, head: { ...calm.head!, ref: null } }).getByText('HEAD')).toBeVisible()
})

it('enables overview=true immediately on mount without a 4-layer switcher', async () => {
  const reads: Values[] = []
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (path.endsWith('ops_read')) {
      const body = JSON.parse(String(init.body))
      reads.push(body)
      return Response.json({ ...fixture, objects: body.overview ? withFacts([]) : fixture.objects })
    }
    return Response.json(path === '/api/settings' ? { groups: [{ settings: [{ key: MODE, value: true }] }] } : { projects: [{ code: 'app' }] })
  })
  render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  expect(await screen.findByRole('table', { name: 'Who works where' })).toBeVisible()
  expect(screen.queryByRole('radiogroup', { name: 'Layer' })).toBeNull()
  await waitFor(() => expect(reads[0]).toEqual({ project: 'app', overview: true }))
})
