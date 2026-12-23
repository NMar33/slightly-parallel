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

it('keeps a calm row to one line per fact, with nothing to open', () => {
  const calmRow = row(calm)
  expect(calmRow.getByText('Vega')).toBeVisible()
  expect(calmRow.getByText('ccccccc')).toBeVisible()
  expect(calmRow.getByText('5m ago').closest('td')).toHaveTextContent('5m agoCLI data')
  expect(calmRow.getByText('No known stalls')).toBeVisible()
  expect(calmRow.queryByRole('group')).toBeNull()
  expect(calmRow.queryByText(/No new events|Known error|Unknown|Recipient/)).toBeNull()
  expect(screen.queryByText(/Server has not supplied/)).toBeNull()
})

it('names every unknown fact instead of passing it for good news', () => {
  const unknown = { value: null, source: 'server', at: null }
  const cells = row({ last_event: unknown, waiting: [], reviews: [], place: unknown, head: { ...unknown, ref: null },
    delivery: unknown, terminal: { ...unknown, source: 'cli' } })
  expect(cells.getByText('SHA unknown')).toBeVisible()
  expect(cells.getByText('Not checked recently')).toBeVisible()
  expect(cells.getAllByText('Unknown').length).toBe(3)
  expect(cells.queryByText('No known stalls')).toBeNull()
  expect(cells.queryByText('0')).toBeNull()
})

it('opens the details of what a troubled agent waits for', () => {
  const open = vi.fn()
  const cells = row({ ...calm,
    last_event: { value: 'command', source: 'agent', at: ago(45) }, quiet_s: { value: 2700, source: 'timer', at: now },
    waiting: [{ value: { kind: 'hub', id: hub.id }, source: 'agent', at: ago(50), reason: 'Needs a go' }],
    reviews: [{ value: 'started', source: 'agent', at: ago(50), request_id: 'review', round: 2, revision: { sha: 'd'.repeat(40) } }],
    delivery: { value: 2, source: 'server', at: now, oldest_at: ago(12), reason: 'permission' },
    terminal: { value: 'question', source: 'cli', at: now, since: ago(12), question: 'permission', text: 'Run the tests?' },
    error: { value: 'delivery_failed', source: 'server', at: ago(50) } }, open)
  const quiet = cells.getByText('No new events for 45 min')
  expect(quiet.closest('td')).toHaveTextContent('Elapsed time')
  expect(quiet).toHaveAttribute('title', expect.stringContaining('Agent report'))
  expect(cells.getByText('Needs a go')).toBeVisible()
  expect(cells.getByText(hub.name!)).toBeVisible()
  expect(cells.getByText(/Known error/)).toBeVisible()
  expect(cells.getByText(/R2/)).not.toBeVisible()
  expect(cells.getByText('2 waiting · 12 min')).toBeVisible()
  const text = cells.getByText(/Run the tests\?/)
  expect(text).not.toBeVisible()
  fireEvent.click(cells.getByText('question · 12 min'))
  expect(text).toBeVisible()
  expect(text).toHaveTextContent('The agent is waiting for operator permission.')
  expect(cells.queryByRole('textbox')).toBeNull()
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

it('asks for the facts in the one project read, only while the activity layer is open', async () => {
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
  const activity = await screen.findByRole('radio', { name: 'Activity' })
  expect(reads).toEqual([{ project: 'app' }])
  fireEvent.click(activity)
  expect((await screen.findAllByText('No known stalls')).length).toBe(3)
  expect(activity).toHaveAttribute('aria-checked', 'true')
  expect(reads).toEqual([{ project: 'app' }, { project: 'app', overview: true }])
  fireEvent.click(screen.getByRole('radio', { name: 'Structure' }))
  await waitFor(() => expect(screen.queryByText('No known stalls')).toBeNull())
  await waitFor(() => expect(reads.slice(2).every(body => !('overview' in body))).toBe(true))
})
