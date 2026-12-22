import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Catalog } from './Catalog'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const [atlas, vega] = fixture.objects.filter(o => o.type === 'Hub')
const rule = { type: 'ConnectionType', id: 'review', version: 4, purpose: 'Review', trigger: 'ready', max_rounds: 3, escalation_hub_id: null,
  sender_instruction: 'Submit', receiver_instruction: 'Inspect', expected_result: 'Report' }
const route = { type: 'Connection', id: 'route', version: 1, from_hub: atlas!.id, to_hub: vega!.id, type_id: 'review', type_version: 4, enabled: true }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

function mount(section: 'types' | 'graph', allowed = ['ops_graph', 'ops_request']) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: [...fixture.objects, rule, route], actions: { [team.id]: { allowed, blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push(body)
    const [change] = body.changes
    const row = change.op === 'disconnect' ? { type: 'Connection', id: route.id, version: 2, reason: 'disconnected', after: { ...route, enabled: false } }
      : { type: 'ConnectionType', id: rule.id, version: 5, reason: 'rules', after: { ...rule, ...change.rules } }
    return Response.json(body.preview ? { preview: true, changes: [row] } : { version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    {section === 'types' ? <Catalog section="types" view={view} team={view.teams[0]} />
      : <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />}
  </QueryClientProvider>)
  return calls
}

it('edits a connection type from its present rules, and says when a limit is taken away', async () => {
  const calls = mount('types')
  fireEvent.click(screen.getByText('Review · Version 4'))
  click('Edit connection type')
  expect(screen.queryByRole('radiogroup', { name: 'Action' })).toBeNull()
  expect(screen.getByText(/finish under the old ones/)).toBeVisible()
  expect(screen.getByLabelText('Sender instruction')).toHaveValue('Submit')
  expect(screen.getByRole('radio', { name: 'When ready' })).toBeChecked()
  fireEvent.change(screen.getByLabelText('Expected result'), { target: { value: 'Verdict' } })
  fireEvent.change(screen.getByLabelText('Round limit'), { target: { value: '' } })
  click('Review changes')
  fireEvent.click(await screen.findByRole('button', { name: 'Save changes' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]!.changes).toEqual([{ op: 'connection_type', type_id: 'review', expected_version: 4, rules: {
    purpose: 'Review', sender_instruction: 'Submit', receiver_instruction: 'Inspect', expected_result: 'Verdict',
    trigger: 'ready', max_rounds: null, escalation_hub_id: null } }])
})

it('disconnects a route only after a review that names its ends', async () => {
  const calls = mount('graph')
  fireEvent.click(screen.getAllByText('Review')[0]!)
  click('Disconnect route')
  expect(screen.getByText(`${atlas!.name} → ${vega!.name}`, { selector: 'h2 ~ strong' })).toBeVisible()
  expect(screen.getByText(/the history stays/)).toBeVisible()
  expect(calls).toHaveLength(0)
  click('Review changes')
  fireEvent.click(await screen.findByRole('button', { name: 'Save changes' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ team_id: team.id, expected_version: team.version, changes: [{ op: 'disconnect', connection_id: 'route' }] })
})

it('offers neither without the right to edit the graph', () => {
  mount('graph', ['ops_request'])
  expect(screen.queryByRole('button', { name: 'Disconnect route' })).toBeNull()
  cleanup()
  mount('types', [])
  expect(screen.queryByRole('button', { name: 'Edit connection type' })).toBeNull()
})
