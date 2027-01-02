import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { inspect, inspector } from '../../test/agentopsInspector'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const [seat, other] = fixture.objects.filter(o => o.type === 'Participation')
const hub = fixture.objects.find(o => o.id === seat!.hub_id)!
const click = (name: string) => fireEvent.click(inspector().getByRole('button', { name }))

function mount(answers: Response[] = [], allowed = ['replace'], change = (o: Values): Values => o) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: (fixture.objects as Values[]).map(change), actions: {
    [team.id]: { allowed, blocked: {} }, [hub.id]: { allowed, blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    calls.push({ path, ...JSON.parse(String(init.body)) })
    return answers.shift() ?? Response.json({ status: 'stopped' })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>)
  inspect(hub.id)
  return calls
}

it('stops the agent of a place only after the consequences were confirmed', async () => {
  const calls = mount()
  click('Stop the agent')
  expect(inspector().getByText(/open assignments and review requests are cancelled/)).toBeVisible()
  expect(calls).toHaveLength(0)
  click('Cancel')
  click('Stop the agent')
  click('Stop the agent')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ path: '/api/agentops/team_control', op: 'stop', team_id: team.id, slot: hub.name, participation_id: seat!.id })
  expect(calls[0]).not.toHaveProperty('agent_id')
  expect(calls[0]).not.toHaveProperty('force')
})

it('forces a stop only after the server refused it over unfinished work', async () => {
  const calls = mount([Response.json({ detail: 'This agent is working now. Wait, or use force to end its turn' }, { status: 409 })])
  click('Stop the agent')
  click('Stop the agent')
  expect(await inspector().findByRole('alert')).toHaveTextContent(/working now/)
  click('Stop anyway')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ op: 'stop', force: true })
  expect(calls[1]!.request_id).not.toBe(calls[0]!.request_id)
})

it.each([
  ['the participant left', { code: 'version_conflict', reason: 'Participation ended', reason_code: 'participation_ended' }, false],
  ['another holds the place', { detail: { code: 'version_conflict', reason: 'Use force' } }, false],
  ['it is the caller itself', { detail: 'Choose another participant' }, true],
])('offers no force when %s', async (_, body, asks) => {
  const calls = mount([Response.json(body, { status: 409 })])
  click('Stop the agent')
  click('Stop the agent')
  expect(await inspector().findByRole('alert')).toBeVisible()
  expect(inspector().queryByRole('button', { name: 'Stop anyway' })).toBeNull()
  // A question about somebody who left is over. The agent can be asked about again.
  expect(!!inspector().queryByText(/open assignments and review/)).toBe(asks)
  expect(inspector().getByRole('button', { name: 'Stop the agent' })).toBeEnabled()
  expect(calls).toHaveLength(1)
})

it('drops the question, and the force with it, when another agent takes the place', async () => {
  const calls: Values[] = []
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    calls.push(JSON.parse(String(init.body)))
    return Response.json({ detail: 'This agent is working now. Wait, or use force to end its turn' }, { status: 409 })
  })
  const client = new QueryClient()
  const at = (agent: string, id: string) => {
    const view = projectView({ ...fixture, objects: (fixture.objects as Values[]).filter(o => o.id !== other!.id)
      .map(o => o.id === seat!.id ? { ...o, id, agent_id: agent, session_ref: fixture.agents.find(a => a.agent_id === agent)!.session_ref } : o),
      actions: { [team.id]: { allowed: ['replace'], blocked: {} }, [hub.id]: { allowed: ['replace'], blocked: {} } } } as never)
    return <QueryClientProvider client={client}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>
  }
  const { rerender } = render(at(seat!.agent_id!, seat!.id))
  inspect(hub.id)
  click('Stop the agent')
  expect(inspector().getByText(/open assignments/)).toHaveTextContent(seat!.agent_id!)
  click('Stop the agent')
  await inspector().findByRole('button', { name: 'Stop anyway' })
  rerender(at(other!.agent_id!, 'aop_next'))
  expect(inspector().queryByRole('button', { name: 'Stop anyway' })).toBeNull()
  expect(inspector().queryByRole('alert')).toBeNull()
  click('Stop the agent')
  expect(inspector().getByText(/open assignments/)).toHaveTextContent(other!.agent_id!)
  expect(calls).toHaveLength(1)
})

it('says when the terminal stayed open', async () => {
  mount([Response.json({ status: 'stopped', terminal: 'still open' })])
  click('Stop the agent')
  click('Stop the agent')
  expect(await inspector().findByText(/its terminal is still open/)).toBeVisible()
})

it('offers no stop without the right', () => {
  mount([], [])
  expect(inspector().queryByRole('button', { name: /^Stop the agent/ })).toBeNull()
})

it('stops the chosen agent of a pool and no other', async () => {
  const name = fixture.agents.find(a => a.agent_id === other!.agent_id)!.name!
  const calls = mount([], undefined, o => o.id === other!.id ? { ...o, hub_id: hub.id } : o)
  expect(inspector().getAllByRole('button', { name: /^Stop the agent · / })).toHaveLength(2)
  click('Stop the agent · ' + name)
  expect(inspector().getByText(/open assignments/)).toHaveTextContent(other!.agent_id!)
  click('Stop the agent')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ op: 'stop', slot: hub.name, participation_id: other!.id })
})

it('shows the intake of requests in a pool and not for a single participant', () => {
  const busy = (o: Values) => o.type === 'Participation' ? { ...o, availability: 'available', busy: 0, capacity: 1 } : o
  mount([], ['ops_graph'], busy)
  expect(inspector().queryByText(/Busy slots/)).toBeNull()
  expect(inspector().queryByRole('button', { name: 'Stop accepting' })).toBeNull()
  cleanup()
  mount([], ['ops_graph'], o => { const row = busy(o); return o.id === other!.id ? { ...row, hub_id: hub.id } : row })
  expect(inspector().getAllByText(/Busy slots/)).toHaveLength(2)
  expect(inspector().getAllByRole('button', { name: 'Stop accepting' })).toHaveLength(2)
})
