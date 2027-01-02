import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { MemoryRouter } from 'react-router-dom'
import AgentOpsPage from './AgentOpsPage'
import { GraphEditor } from './GraphEditor'
import { Lifecycle } from './Lifecycle'
import { RequestButtons } from './RequestAction'
import { SettingsEditor } from './SettingsEditor'
import { MODE, projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import { inspect } from '../../test/agentopsInspector'
import { TeamGraph } from './TeamGraph'
import type { ProjectView, Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

type Row = Record<string, unknown>
const all = fixture.objects as Row[]
const team = all.find(o => o.type === 'Team')!
const hubs = all.filter(o => o.type === 'Hub' && o.team_id === team.id)
const [from, to] = [hubs[0]!, hubs[1]!]
const seat = all.find(o => o.type === 'Participation' && o.hub_id === to.id)!
const type = { type: 'ConnectionType', id: 'aoct_1', version: 1, purpose: 'Review', trigger: 'manual' }
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }))
const pick = (group: string, name: string) => fireEvent.click(within(screen.getByRole('radiogroup', { name: group })).getByRole('radio', { name }))

function show(page: (view: ProjectView) => ReactNode, { objects = all, actions = {}, answer = {} }: {
  objects?: Row[]; actions?: Row; answer?: Values | ((body: Values) => Values)
} = {}) {
  const calls: { op: string; body: Values }[] = []
  const view = projectView({ ...fixture, objects, actions: { [String(team.id)]: { allowed: ['ops_graph', 'ops_request', 'replace'], blocked: {} },
    project: { allowed: ['add_current'], blocked: {} }, ...actions } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.includes('/api/agentops/')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push({ op: path.split('/').pop()!, body })
    return Response.json(typeof answer === 'function' ? answer({ ...body, op: path.split('/').pop() }) : answer)
  })
  render(<QueryClientProvider client={new QueryClient()}>{page(view)}</QueryClientProvider>)
  return calls
}
const connect = (view: ProjectView) => <GraphEditor view={view} team={view.teams[0]!} initial={{ from: String(from.id), to: '' }} close={() => {}} />
const graph = (view: ProjectView) => <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
const without = (...types: string[]) => all.filter(o => !types.includes(String(o.type)))

it('prioritizes built-in review/consult types from server, defaults to review, and leads to custom type creation when empty', async () => {
  const consult = { type: 'ConnectionType', id: 'consult', version: 1, purpose: 'Consult', trigger: 'manual' }
  const review = { type: 'ConnectionType', id: 'review', version: 1, purpose: 'Review', trigger: 'manual' }
  const custom = { type: 'ConnectionType', id: 'custom', version: 1, purpose: 'Audit', trigger: 'manual' }
  const calls = show(connect, { objects: [...without('ConnectionType'), custom, consult, review] })
  const purposeGroup = within(screen.getByRole('radiogroup', { name: 'Purpose' }))
  expect(purposeGroup.getAllByRole('radio').map(r => r.textContent)).toEqual(['Review', 'Consult', 'Audit'])
  expect(purposeGroup.getByRole('radio', { name: 'Review' })).toHaveAttribute('aria-checked', 'true')
  pick('Destination', String(to.name))
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.body.changes).toEqual([{ op: 'connect', key: 'route', from_hub: from.id, to_hub: to.id, type_id: 'review' }])
  cleanup()
  show(connect, { objects: without('ConnectionType') })
  expect(screen.getByText(/Create a connection type first\./)).toBeVisible()
  click('Create connection type')
  expect(screen.getByLabelText('Expected result')).toBeVisible()
})

it('asks for a route before a custom request, allows built-in review/consult within the same team without a route, and takes inbound requests', async () => {
  const objects = [...without('ConnectionType', 'Connection'), type]
  show(connect, { objects })
  pick('Destination', String(to.name))
  pick('Purpose', 'Review')
  pick('Connection', 'Request now')
  expect(screen.getByRole('alert')).toHaveTextContent('Set up a route between these hubs first.')
  expect(screen.getByRole('button', { name: 'Send request' })).toBeDisabled()
  click('Configure route')
  expect(screen.queryByRole('alert')).toBeNull()
  expect(screen.getByRole('button', { name: 'Save changes' })).toBeEnabled()
  cleanup()
  show(connect, { objects: objects.map(o => o.id === to.id ? { ...o, inbound: ['aoct_1'] } : o) })
  pick('Destination', String(to.name))
  pick('Purpose', 'Review')
  pick('Connection', 'Request now')
  expect(screen.queryByText(/Set up a route/)).toBeNull()
  cleanup()
  const builtinReview = { type: 'ConnectionType', id: 'review', version: 1, purpose: 'Review', trigger: 'manual' }
  const builtinCalls = show(view => <GraphEditor view={view} team={view.teams[0]!} initial={{ from: String(to.id), to: '' }} close={() => {}} />,
    { objects: [...without('ConnectionType', 'Connection'), builtinReview] })
  pick('Destination', String(from.name))
  pick('Connection', 'Request now')
  expect(screen.queryByText(/Set up a route/)).toBeNull()
  expect(screen.getByRole('button', { name: 'Send request' })).toBeEnabled()
  click('Send request')
  await waitFor(() => expect(builtinCalls).toHaveLength(1))
  expect(builtinCalls[0]!.body).toMatchObject({ from_hub: to.id, to_hub: from.id, type_id: 'review' })
})

it('allows omitting revision when sender has a workspace, and requires explicit revision when it has none', async () => {
  const baseObjects: Row[] = [...without('ConnectionType', 'Connection'), type,
    { type: 'Connection', id: 'c1', from_hub: to.id, to_hub: from.id, type_id: type.id, enabled: true }]
    .map(o => o.type === 'Work' ? { ...o, revision: null } : o)
  const calls = show(view => <GraphEditor view={view} team={view.teams[0]!} initial={{ from: String(to.id), to: String(from.id), requestType: type.id, route: 'c1' }} close={() => {}} />, { objects: baseObjects })
  expect(screen.getByText(/Leave empty to use current workspace HEAD/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Send request' })).toBeEnabled()
  click('Send request')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.body).not.toHaveProperty('revision')
  cleanup()
  const noWorkspace = baseObjects.map(o => o.type === 'Participation' && o.hub_id === to.id ? { ...o, workspace_id: null } : o)
  const manualCalls = show(view => <GraphEditor view={view} team={view.teams[0]!} initial={{ from: String(to.id), to: String(from.id), requestType: type.id, route: 'c1' }} close={() => {}} />, { objects: noWorkspace })
  expect(screen.getByRole('alert')).toHaveTextContent(/no bound workspace/)
  expect(screen.getByRole('button', { name: 'Send request' })).toBeDisabled()
  fireEvent.change(screen.getByLabelText('Revision'), { target: { value: 'abc1234' } })
  expect(screen.getByRole('button', { name: 'Send request' })).toBeEnabled()
  click('Send request')
  await waitFor(() => expect(manualCalls).toHaveLength(1))
  expect(manualCalls[0]!.body.revision).toEqual({ kind: 'code', repository: 'app', sha: 'abc1234' })
})

const waiting = { type: 'Request', id: 'aoq_1', version: 1, author: 'operator', status: 'queued', from_hub: from.id, to_hub: to.id,
  reason: 'No available participant', reason_code: 'no_available_participant' }
const taking = (availability: string, blocked = {}) => ({ objects: [...without('Request', 'Attempt'), waiting]
  .map(o => o.type === 'Participation' ? { ...o, availability } : o), ...blocked })
const queue = () => inspect(String(to.id))

it('offers to accept requests right where a request waits because nobody does', async () => {
  const calls = show(graph, taking('unknown'))
  const card = queue()
  expect(card.getByText('Nobody in this hub takes requests.')).toBeVisible()
  fireEvent.click(card.getByRole('button', { name: /^Accept requests · / }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]!.body.changes).toMatchObject([{ op: 'availability', participation_id: seat.id, availability: 'available' }])
  expect(calls[0]!.body).not.toHaveProperty('preview')
})

it('offers nothing when the critic is only busy, and no button without the right to it', () => {
  show(graph, taking('available'))
  expect(queue().queryByText('Nobody in this hub takes requests.')).toBeNull()
  cleanup()
  show(graph, taking('unknown', { actions: { [String(team.id)]: { allowed: ['ops_request'], blocked: {} } } }))
  const card = queue()
  expect(card.getByText('Nobody in this hub takes requests.')).toBeVisible()
  expect(card.queryByRole('button', { name: /^Accept requests/ })).toBeNull()
})

it('starts an empty team with the form that adds an agent', () => {
  const add = vi.fn()
  show(view => <TeamGraph view={view} team={{ ...view.teams[0]!, hubs: [] }} open={() => {}} add={add} />)
  click('Add current agent')
  expect(add).toHaveBeenCalledOnce()
  cleanup()
  const page = (adding: number) => (view: ProjectView) => <TeamActions view={view} team={view.teams[0]!} pick={() => {}} adding={adding} />
  const view = projectView({ ...fixture, actions: { project: { allowed: ['add_current'], blocked: {} } } } as never)
  const client = new QueryClient()
  const at = (adding: number) => <QueryClientProvider client={client}>{page(adding)(view)}</QueryClientProvider>
  const { rerender } = render(at(0))
  expect(screen.queryByLabelText('Agent')).toBeNull()
  rerender(at(1))
  expect(screen.getByLabelText('Agent')).toHaveFocus()
})

it('hides a failed launch whose place was launched later', () => {
  const objects = all.map(o => o.type === 'Item' && o.stage === 'failed' ? { ...o, later_ready: 'aoi_later' } : o)
  show(graph)
  expect(screen.getByText(/Launch failed/)).toBeVisible()
  cleanup()
  show(graph, { objects })
  expect(screen.queryByText(/Launch failed/)).toBeNull()
})

it('shows only what a team can do now, and one line for an archived one', () => {
  const at = (status: string) => ({ objects: all.map(o => o === team ? { ...o, status } : o), actions: { [String(team.id)]: {
    allowed: status === 'archived' ? [] : [status === 'paused' ? 'resume' : 'pause', 'archive'],
    blocked: Object.fromEntries((status === 'archived' ? ['pause', 'resume', 'archive', 'replace'] : [status === 'paused' ? 'pause' : 'resume', 'replace'])
      .map(key => [key, { reason: 'Team is archived', code: 'team_is_archived' }])) } } })
  const page = (view: ProjectView) => <Lifecycle view={view} team={view.teams[0]!} />
  show(page, at('active'))
  expect(screen.queryByRole('button', { name: 'Resume team' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Pause team' })).toBeEnabled()
  cleanup()
  show(page, at('paused'))
  expect(screen.queryByRole('button', { name: 'Pause team' })).toBeNull()
  cleanup()
  show(page, at('archived'))
  expect(screen.queryByRole('button')).toBeNull()
  expect(screen.getAllByText('Team is archived')).toHaveLength(1)
})

it('says nothing of work going on in an archived team', () => {
  const agent = String(seat.agent_id)
  const page = (status: string) => (view: ProjectView) => <TeamGraph view={view} team={{ ...view.teams.find(row => row.id === team.id)!, status }} open={() => {}} />
  const state = { [agent]: { status: 'started', source: 'agent', at: '2030-01-01T00:00:00Z' } }
  const at = (status: string) => {
    const view = projectView({ ...fixture, states: state } as never)
    render(<QueryClientProvider client={new QueryClient()}>{page(status)(view)}</QueryClientProvider>)
    const card = document.querySelector<HTMLElement>(`[data-direction="${to.id}"]`)!
    return [within(card).queryAllByText('Working').length, inspect(String(to.id)).queryAllByText(/started/).length > 0]
  }
  expect(at('active')).toEqual([1, true])
  cleanup()
  expect(at('archived')).toEqual([0, false])
})

it('folds a team away once it is archived and opens it when it is asked for', async () => {
  let status = 'active'
  const second = { ...team, id: 'aot_second', name: 'Second' }
  vi.stubGlobal('fetch', async (path: string) => path === '/api/settings'
    ? Response.json({ groups: [{ settings: [{ key: MODE, value: true }] }] })
    : Response.json(path.includes('/api/agentops/') ? { ...fixture, objects: [second, ...all].map(o => o === second ? { ...o, status } : o === team ? { ...o, status: 'archived' } : o) }
      : { projects: [{ code: 'app' }] }))
  const client = new QueryClient()
  render(<QueryClientProvider client={client}><MemoryRouter><AgentOpsPage /></MemoryRouter></QueryClientProvider>)
  fireEvent.change(await screen.findByLabelText('Team'), { target: { value: 'aot_second' } })
  expect(screen.getByRole('region', { name: 'Second' })).toBeVisible()
  status = 'archived'
  await client.invalidateQueries()
  expect(await screen.findByText('Archive · 2')).toBeVisible()
  expect(screen.getByText('No teams yet')).toBeVisible()
  expect(screen.queryByRole('region', { name: 'Second' })).toBeNull()
  fireEvent.click(screen.getByText('Archive · 2'))
  click('Second')
  expect(screen.getByRole('region', { name: 'Second' })).toBeVisible()
})

it('leaves a finished request only what can still be done', () => {
  const blocked = Object.fromEntries(['cancel', 'replace', 'handover'].map(key => [key, { reason: 'Request is no longer active' }]))
  const page = (status: string) => (view: ProjectView) => <RequestButtons view={view} request={{ ...view.graph.requests[0]!, status }} />
  const options = { objects: [...all, waiting], actions: { aoq_1: { allowed: ['resubmit'], blocked } } }
  show(page('completed'), options)
  expect(screen.getAllByRole('button').map(b => b.textContent)).toEqual(['Submit next round'])
  cleanup()
  show(page('queued'), options)
  expect(screen.getAllByRole('button')).toHaveLength(4)
})

it('explains the folder of the copies and what they are made from', () => {
  show(view => <SettingsEditor view={view} target="registry" close={() => {}} />)
  expect(screen.getByText(/The folder where copies of the project appear\./)).toBeVisible()
  expect(screen.getByText(/The branch or commit copies are made from\./)).toBeVisible()
})

it('stops the previous agent from the replacement and looks again', async () => {
  const other = fixture.agents.find(a => a.agent_id !== seat.agent_id)!.agent_id
  let stopped = false
  const answer = (body: Values): Values => {
    if (body.op === 'ops_stop') { stopped = true; return { stopped } }
    return { preview: true, team_id: team.id, cursor: fixture.cursor, assignments: [], requests: [], ended: [], dependent_ids: [], to: body.to,
      separate_copy: false, stop_required: true, session_stopped: stopped || null, stop_agent: stopped ? null : { participation_id: seat.id, version: 7 },
      changes: [{ type: 'Participation', id: seat.id, version: 2, reason: 'replaced', after: {} },
        { type: 'Participation', id: 'aop_new', version: 1, reason: 'replacement', after: { agent_id: body.to } }] }
  }
  const calls = show(view => <Lifecycle view={view} team={view.teams[0]!} />, { answer, actions: { [String(to.id)]: { allowed: ['replace'], blocked: {} } } })
  click('Replace participant')
  fireEvent.change(screen.getByLabelText('Current seat'), { target: { value: seat.id } })
  fireEvent.change(screen.getByLabelText('New participant'), { target: { value: other } })
  click('Preview')
  fireEvent.click(await screen.findByRole('button', { name: 'Stop the agent' }))
  expect(within(screen.getByRole('dialog')).queryByRole('button', { name: 'Replace participant' })).toBeNull()
  expect(screen.getByText(/Unsaved work in the terminal is lost\./)).toBeVisible()
  expect(calls.map(c => c.op)).toEqual(['ops_replace'])
  click('Stop the agent')
  await waitFor(() => expect(calls.map(c => c.op)).toEqual(['ops_replace', 'ops_stop', 'ops_replace']))
  expect(calls[1]!.body).toMatchObject({ participation_id: seat.id, expected_version: 7 })
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Stop the agent' })).toBeNull())
})

it('shows failed item results inline when launch returns item errors', async () => {
  const calls = show(view => <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />, {
    actions: { [String(team.id)]: { allowed: ['spawn'], blocked: {} } },
    answer: body => ({ items: (body.items as Values[] ?? []).map(item => ({ ...item, parameters: item,
      error: 'cli_unavailable', reason: 'CLI unavailable' })) }) })
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  const role = all.find(o => o.type === 'Role')!
  fireEvent.change(dialog.getByLabelText('Name'), { target: { value: 'Vega' } })
  fireEvent.change(dialog.getByLabelText('Role'), { target: { value: String(role.id) } })
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  expect(await dialog.findByText(/CLI unavailable$/)).toBeVisible()
  expect(calls).toHaveLength(1)
  expect(calls[0]!.body).not.toHaveProperty('preview')
})
