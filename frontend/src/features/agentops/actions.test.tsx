import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router-dom'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Access } from './Access'
import { TeamActions } from './TeamActions'
import AgentOpsPage from './AgentOpsPage'
import { MODE, projectView } from './snapshot'
import { counts } from './projection'
import { useTermScheme } from '../terminal/useScheme'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mount(node: ReactNode, read: unknown = fixture, failures: number[] = []) {
  const commands: Array<{ path: string; body: Record<string, unknown> }> = []
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    const body = JSON.parse(String(options?.body ?? '{}'))
    if (options?.method === 'POST' && !path.endsWith('ops_read')) {
      commands.push({ path, body })
      const status = failures.shift()
      if (status) return Response.json({ detail: status === 409 ? { code: 'request_conflict', reason: 'Use a new request_id' } : 'Unconfirmed' }, { status })
    }
    const data = path === '/api/settings' ? { groups: [{ settings: [{ key: 'agents.multi_agent_development', value: true }] }] }
      : path.endsWith('ops_read') ? read : { projects: [{ code: 'app' }] }
    return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
  })
  render(<QueryClientProvider client={client}><MemoryRouter>{node}</MemoryRouter></QueryClientProvider>)
  return commands
}

const project = { allowed: ['create_team', 'add_current'], blocked: {
  spawn: { code: 'forbidden', reason: 'Coordinator required', next_step: 'Add an agent' },
} }

it('shows all three actions, the server refusal and the next step on an empty project', async () => {
  const commands = mount(<AgentOpsPage />, { ...fixture, objects: [], actions: { project } })
  expect(await screen.findByRole('button', { name: 'Launch' })).toBeDisabled()
  expect(screen.getByText(/Coordinator required · Add an agent/)).toBeVisible()
  expect(screen.getByRole('button', { name: 'Add current agent' })).toBeEnabled()
  fireEvent.click(screen.getByRole('button', { name: 'Create team' }))
  fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  expect(screen.getByRole('alert')).toBeVisible()
  expect(commands).toEqual([])
  fireEvent.change(screen.getByLabelText('Team name'), { target: { value: 'Sol' } })
  fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  await waitFor(() => expect(commands[0]).toMatchObject({
    path: '/api/agentops/ops_graph', body: { project: 'app', name: 'Sol', changes: [], request_id: expect.any(String) },
  }))
})

it('auto-creates a hub without asking for manual Hub name when adding an existing agent', async () => {
  const view = projectView({ ...fixture, actions: { project } })
  const commands = mount(<TeamActions team={view.teams[0]} view={view} pick={() => {}} />)
  fireEvent.click(screen.getByRole('button', { name: 'Add current agent' }))
  expect(screen.queryByLabelText('Hub name')).toBeNull()
  fireEvent.change(screen.getByLabelText('Agent'), { target: { value: fixture.agents[0]!.agent_id } })
  fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  await waitFor(() => expect(commands).toHaveLength(1))
  expect(commands[0]).toMatchObject({
    path: '/api/agentops/ops_graph',
    body: { team_id: view.teams[0]!.id, changes: [
      { op: 'hub', key: 'place', name: fixture.agents[0]!.name, purpose: 'coordinate' },
      { op: 'join', hub_id: 'place', agent_id: fixture.agents[0]!.agent_id },
    ] },
  })
})

it('auto-enables coordinator grant when selecting Coordinator role by id and saves directly', async () => {
  const id = fixture.agents[1]!.agent_id
  const objects = fixture.objects.map(o => o.type === 'Role' && o.name === 'Coordinator' ? { ...o, id: 'coordinator' } : o)
  const view = projectView({ ...fixture, objects, actions: { [id]: { allowed: ['ops_access'], blocked: {} } } })
  const agent = view.agents[1]!
  const commands = mount(<Access agent={agent} view={view} close={() => {}} />)
  fireEvent.click(screen.getByRole('radio', { name: 'Coordinator' }))
  fireEvent.click(screen.getByRole('button', { name: 'Confirm role and permissions' }))
  await waitFor(() => expect(commands[0]).toMatchObject({
    path: '/api/agentops/ops_access',
    body: {
      project: 'app', to: id, role_id: 'coordinator',
      grant: { scope: { projects: ['app'] }, actions: ['graph', 'spawn', 'create_resource', 'transfer', 'catalog', 'delegate', 'hard'] },
    },
  }))
  expect(commands[0]!.body).not.toHaveProperty('preview')
})

it('defaults launch Start to go and retries an unconfirmed launch with the same request ID', async () => {
  const view = projectView({ ...fixture, actions: { project: { allowed: ['spawn'], blocked: {} } } })
  const team = view.teams[0]!
  const commands = mount(<TeamActions team={team} view={view} pick={() => {}} />, fixture, [500])
  fireEvent.click(screen.getByRole('button', { name: 'Launch' }))
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.change(dialog.getByLabelText('Name'), { target: { value: 'Sol' } })
  fireEvent.change(dialog.getByLabelText('Role'), { target: { value: view.roles[0]!.id } })
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(commands[0]).toMatchObject({
    path: '/api/agentops/ops_spawn', body: { team_id: team.id, items: [{ name: 'Sol', mode: 'new', start: 'go' }] },
  }))
  expect(await dialog.findByRole('alert')).toHaveTextContent('Unconfirmed')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(commands).toHaveLength(2))
  expect(commands[0]!.body.request_id).toEqual(expect.any(String))
  expect(commands).toEqual([commands[0], commands[0]])
})

it('shows conflicts for edits on retry and starts a fresh request on a new action', async () => {
  const view = projectView({ ...fixture, actions: { project } })
  const commands = mount(<TeamActions view={view} pick={() => {}} />, fixture, [500, 409])
  const create = screen.getByRole('button', { name: 'Create team' })
  const submit = (name: string) => {
    fireEvent.change(screen.getByLabelText('Team name'), { target: { value: name } })
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
  }
  fireEvent.click(create)
  submit('Sol')
  await screen.findByText('Unconfirmed')
  submit('Nova')
  expect(await screen.findByText('Use a new request_id')).toHaveAttribute('role', 'alert')
  expect(commands[1]!.body).toEqual({ ...commands[0]!.body, name: 'Nova' })
  fireEvent.click(create)
  submit('Nova')
  await waitFor(() => expect(commands).toHaveLength(3))
  expect(commands[2]!.body.request_id).not.toEqual(commands[0]!.body.request_id)
})

it('distinguishes a restricted direction from an empty place without filling in hidden details', () => {
  const hub = fixture.objects.find(o => o.type === 'Hub')!
  const data = projectView({ ...fixture, agents: [], sessions: [], objects: [
    ...fixture.objects.filter(o => o.type === 'Team'), hub, { ...hub, id: 'empty' },
  ], actions: { [hub.id]: { allowed: [], blocked: { open_terminal: { reason: 'No membership' } } } } })
  expect(counts(data.teams[0]!)).toEqual({ agents: 0, vacant: 1, failed: 0 })
  expect(data.teams[0]!.hubs[0]!.blocked).toBe('No membership')
})

it('shows the actions and graph of a team without duplicate React keys', async () => {
  mount(<AgentOpsPage />)
  expect(await screen.findByRole('button', { name: 'Launch' })).toBeVisible()
})

it('previews unfinished launches before turning off team mode', async () => {
  const commands = mount(<AgentOpsPage />, { ...fixture, objects: [
    { type: 'Item', id: 'launch', name: 'Sirius', stage: 'starting' },
  ] })
  await screen.findByText('No teams yet')
  fireEvent.click(screen.getByRole('switch', { name: 'Team mode' }))
  expect(await screen.findByText('Sirius · starting')).toBeVisible()
  expect(commands).toHaveLength(0)
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
  expect(commands).toHaveLength(0)
})

it('shows the expiration of a grant for this session, excluding reused short IDs', () => {
  const agent = fixture.agents[0]!
  const grant = { type: 'Grant', id: 'grant', agent_id: agent.agent_id, actions: ['manage'],
    session_ref: agent.session_ref, expires_at: '2030-01-01T05:00:00Z' }
  const view = projectView({ ...fixture, objects: [grant, { ...grant, id: 'old', session_ref: 'old', actions: ['hard'] }] })
  mount(<Access agent={view.agents[0]!} view={view} close={() => {}} />)
  expect(document.querySelector('time')).toHaveAttribute('datetime', grant.expires_at)
  expect(screen.queryByText(/hard/)).toBeNull()
})

it('ends the cross-project preview when another window turns team mode off', async () => {
  vi.useFakeTimers()
  const events = new EventTarget()
  vi.stubGlobal('BroadcastChannel', class {
    addEventListener = events.addEventListener.bind(events)
    removeEventListener = events.removeEventListener.bind(events)
    postMessage() { events.dispatchEvent(new Event('message')) }
    close() {}
  })
  let enabled = true
  const reads: string[] = []
  vi.stubGlobal('fetch', async (path: string, options: RequestInit) => {
    const body = JSON.parse(String(options?.body ?? '{}'))
    if (path === '/api/settings') {
      if (body.values) enabled = body.values[MODE]
      return Response.json({ groups: [{ settings: [{ key: MODE, value: enabled }] }] })
    }
    if (path.startsWith('/api/agentops/')) {
      reads.push(body.project)
      return Response.json({ ...fixture, project: body.project, team_mode: enabled, objects: [] })
    }
    return Response.json({ projects: [{ code: 'app' }, { code: 'site' }] })
  })
  function WindowPage() {
    useTermScheme()
    return <AgentOpsPage />
  }
  const open = () => within(render(<QueryClientProvider client={new QueryClient()}>
    <MemoryRouter><WindowPage /></MemoryRouter>
  </QueryClientProvider>).container)
  const advance = (ms = 100) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })
  const confirm = { name: 'Turn off team mode' }
  try {
    const first = open()
    const second = open()
    await advance()
    for (const page of [first, second]) fireEvent.click(page.getByRole('switch', { name: 'Team mode' }))
    await advance()
    expect(reads).toContain('site')
    expect(first.getByRole('button', confirm)).toBeEnabled()
    fireEvent.click(second.getByRole('button', confirm))
    await advance()
    await advance()
    expect(enabled).toBe(false)
    expect(first.queryByRole('button', confirm)).toBeNull()
    reads.length = 0
    await advance(15000)
    expect(reads).toEqual([])
    fireEvent.click(second.getByRole('switch', { name: 'Team mode' }))
    await advance()
    await advance()
    expect(reads).toContain('app')
    expect(reads).not.toContain('site')
    expect(first.queryByRole('button', confirm)).toBeNull()
  } finally {
    cleanup()
    vi.useRealTimers()
  }
})
