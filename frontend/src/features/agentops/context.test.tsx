import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { inspect } from '../../test/agentopsInspector'
import { Catalog } from './Catalog'
import { contextOf, gaugeScale, projectPolicy } from './contextFacts'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { ContextFact, Member, Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const seat = fixture.objects.find(o => o.type === 'Participation')!
const hub = fixture.objects.find(o => o.id === seat.hub_id)!
const fact: ContextFact = { tokens: 520_000, green: 400_000, red: 700_000, zone: 'yellow', cache_cold: false, last_turn_at: '2030-01-01T00:00:00Z' }
const node = () => document.querySelector<HTMLElement>(`[data-direction="${hub.id}"]`)!
const dialog = () => within(screen.getByRole('dialog'))

function mount(context: unknown, change: (rows: Values[]) => Values[] = rows => rows, settings = false, allowed = ['ops_graph'], cli = 'claude-code') {
  const calls: Values[] = []
  const objects = change(fixture.objects.map(o => o.id === seat.id ? { ...o, overview: { context } }
    : o.id === team.id ? { ...o, context_policy: { green: 400_000, red: 700_000 } } : o))
  const view = projectView({ ...fixture, objects, sessions: fixture.sessions.map(s => ({ ...s, cli })), actions: { [team.id]: { allowed, blocked: {} }, project: { allowed: ['ops_config'], blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    calls.push({ path, ...JSON.parse(String(init.body)) })
    return Response.json({})
  })
  render(<QueryClientProvider client={new QueryClient()}>{settings ? <Catalog section="models" view={view} team={view.teams[0]} />
    : <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />}</QueryClientProvider>)
  return { calls, view }
}

it.each([undefined, null, {}, { ...fact, tokens: null }, { ...fact, zone: 'blue' }, { ...fact, green: 700_000 }])(
  'draws nothing for a context nobody reported: %o', context => {
    expect(contextOf({ overview: { context } } as unknown as Member)).toBeUndefined()
    mount(context)
    expect(screen.queryByRole('meter')).toBeNull()
    expect(inspect(hub.id).queryByRole('button', { name: 'Compact context' })).toBeNull()
  })

it('shows the size, the zone and a cold cache on the card and in the table', () => {
  mount({ ...fact, cache_cold: true })
  const meter = within(node()).getByRole('meter')
  expect(meter).toHaveAttribute('aria-valuenow', '520000')
  expect(meter).toHaveAttribute('aria-valuetext', expect.stringMatching(/520,000 · Over the first limit · 400k \/ 700k · The cache is cold/))
  expect(within(screen.getByRole('table')).getByText('520k')).toBeVisible()
})

it('keeps both marks on the scale, also for a context past the second limit', () => {
  for (const tokens of [0, 520_000, 2_000_000]) {
    const { filled, green, red } = gaugeScale({ ...fact, tokens })
    expect(green).toBeLessThan(red)
    expect(red).toBeLessThan(100)
    expect(filled).toBeLessThanOrEqual(100)
  }
})

it('compacts a warm chat with what to keep, and without force', async () => {
  const { calls } = mount(fact)
  fireEvent.click(inspect(hub.id).getByRole('button', { name: 'Compact context' }))
  expect(dialog().queryByRole('alert')).toBeNull()
  fireEvent.change(dialog().getByLabelText('What to keep (optional)'), { target: { value: ' The plan ' } })
  fireEvent.click(dialog().getByRole('button', { name: 'Compact context' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ path: '/api/agentops/team_control', op: 'compact', team_id: team.id, slot: hub.name, participation_id: seat.id, focus: 'The plan' })
  expect(calls[0]).not.toHaveProperty('force')
})

it('warns of a cold cache first, and only then forces', async () => {
  const { calls } = mount({ ...fact, cache_cold: true })
  fireEvent.click(inspect(hub.id).getByRole('button', { name: 'Compact context' }))
  expect(dialog().getByRole('alert')).toHaveTextContent(/reads the whole context again/)
  expect(calls).toHaveLength(0)
  fireEvent.click(dialog().getByRole('button', { name: 'Compact anyway' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ op: 'compact', force: true })
})

it('asks a CLI that takes no words about what to keep for none', () => {
  mount(fact, undefined, false, undefined, 'codex')
  fireEvent.click(inspect(hub.id).getByRole('button', { name: 'Compact context' }))
  expect(dialog().queryByLabelText('What to keep (optional)')).toBeNull()
})

it('forces nothing when the cache goes cold under an open form, until it is confirmed', async () => {
  const calls: Values[] = []
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => { calls.push(JSON.parse(String(init.body))); return Response.json({}) })
  const client = new QueryClient()
  const at = (context: ContextFact) => {
    const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === seat.id ? { ...o, overview: { context } } : o),
      actions: { [team.id]: { allowed: ['ops_graph'], blocked: {} } } } as never)
    return <QueryClientProvider client={client}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>
  }
  const { rerender } = render(at(fact))
  fireEvent.click(inspect(hub.id).getByRole('button', { name: 'Compact context' }))
  rerender(at({ ...fact, cache_cold: true }))
  fireEvent.click(dialog().getByRole('button', { name: 'Compact context' }))
  expect(dialog().getByRole('alert')).toHaveTextContent(/reads the whole context again/)
  expect(calls).toHaveLength(0)
  fireEvent.click(dialog().getByRole('button', { name: 'Compact anyway' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ force: true })
})

it('offers no compact without the right', () => {
  mount(fact, undefined, false, ['ops_request'])
  expect(inspect(hub.id).queryByRole('button', { name: 'Compact context' })).toBeNull()
})

it('compacts the chosen chat of a pool', async () => {
  const other = fixture.objects.filter(o => o.type === 'Participation')[1]!
  const { calls } = mount(fact, rows => rows.map(o => o.id === other.id ? { ...o, hub_id: hub.id, overview: { context: fact } } : o))
  fireEvent.click(inspect(hub.id).getAllByRole('button', { name: 'Compact context' })[1]!)
  fireEvent.click(dialog().getByRole('button', { name: 'Compact context' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ op: 'compact', slot: hub.name, participation_id: other.id })
  // That field names who calls, and a page that fills it is refused.
  expect(calls[0]).not.toHaveProperty('agent_id')
})

it('takes the limits the server sent, and makes none up', () => {
  const read = (rows: Values[]) => projectView({ ...fixture, objects: rows } as never)
  const rest = fixture.objects.filter(o => o.type !== 'ProjectSettings')
  expect(read(rest).teams[0]!.context).toBeUndefined()
  expect(projectPolicy(read(rest))).toBeUndefined()
  const project = { type: 'ProjectSettings', id: 's', version: 1, project: 'app', context_policy: { green: 1000, red: 2000 } }
  const view = read([...rest.map(o => o.id === team.id ? { ...o, context_policy: { green: 3000, red: 4000 } } : o), project])
  expect(projectPolicy(view)).toEqual({ green: 1000, red: 2000 })
  expect(view.teams[0]!.context).toEqual({ green: 3000, red: 4000 })
})

it.each([
  ['asks to force when the server knows of a cold cache first', { reason: 'The prompt cache is cold', detail: 'Use force to compact anyway.' }, true],
  ['does not go on when the participant left', { code: 'version_conflict', reason: 'Participation ended', reason_code: 'participation_ended' }, false],
])('%s', async (_, refusal, force) => {
  const { calls } = mount(fact)
  vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
    calls.push(JSON.parse(String(init.body)))
    return Response.json(refusal, { status: 409 })
  })
  fireEvent.click(inspect(hub.id).getByRole('button', { name: 'Compact context' }))
  fireEvent.click(dialog().getByRole('button', { name: 'Compact context' }))
  if (!force) {
    await dialog().findByRole('alert')
    expect(dialog().queryByRole('button', { name: 'Compact anyway' })).toBeNull()
    expect(dialog().getByRole('button', { name: 'Compact context' })).toBeDisabled()
    return
  }
  fireEvent.click(await dialog().findByRole('button', { name: 'Compact anyway' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ force: true })
  expect(calls[1]!.request_id).not.toBe(calls[0]!.request_id)
})

it('saves the limits of the team from the graph, and refuses them in the wrong order', async () => {
  const { calls } = mount(fact)
  fireEvent.click(screen.getByRole('button', { name: 'Context · 400k / 700k' }))
  const field = (name: RegExp) => dialog().getByLabelText(name)
  expect(field(/^First limit/)).toHaveValue(400)
  fireEvent.change(field(/^First limit/), { target: { value: '800' } })
  expect(dialog().getByRole('alert')).toHaveTextContent('The second limit must be higher than the first.')
  expect(dialog().getByRole('button', { name: 'Save changes' })).toBeDisabled()
  fireEvent.change(field(/^First limit/), { target: { value: '250' } })
  fireEvent.click(dialog().getByRole('button', { name: 'Save changes' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls[0]).toMatchObject({ path: '/api/agentops/team_control', op: 'policy', team_id: team.id, context_green: 250_000, context_red: 700_000 })
})

it('says the limits are unknown when the server sent none, and asks for both', () => {
  mount(undefined, rows => rows.map(o => o.id === team.id ? { ...o, context_policy: undefined } : o))
  fireEvent.click(screen.getByRole('button', { name: 'Context · Unknown' }))
  expect(dialog().getByLabelText(/^First limit/)).toHaveValue(null)
  expect(dialog().getByRole('button', { name: 'Save changes' })).toBeDisabled()
})

it('saves the limits of the project from Settings, naming no team', async () => {
  const { calls } = mount(fact, undefined, true)
  fireEvent.click(screen.getByRole('button', { name: 'Limits · app' }))
  fireEvent.change(dialog().getByLabelText(/^First limit/), { target: { value: '400' } })
  fireEvent.change(dialog().getByLabelText(/^Second limit/), { target: { value: '700' } })
  fireEvent.click(dialog().getByRole('button', { name: 'Save changes' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ op: 'policy', context_green: 400_000, context_red: 700_000 })
  expect(calls[0]).not.toHaveProperty('team_id')
})
