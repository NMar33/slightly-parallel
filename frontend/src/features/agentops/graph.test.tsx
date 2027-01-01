import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const [atlas, vega] = fixture.objects.filter(o => o.type === 'Hub')
const rule = { type: 'ConnectionType', id: 'review', version: 1, purpose: 'Review', trigger: 'manual',
  sender_instruction: 'Submit', receiver_instruction: 'Inspect', expected_result: 'Report' }

function mount(allowed = ['ops_graph', 'ops_request'], conflict = false, saving?: Promise<void>) {
  const calls: Array<{ path: string; body: Record<string, unknown> }> = []
  const objects = [...fixture.objects.map(o => o.id === atlas!.id ? { ...o, inbound: ['review'] } : o), rule]
  const view = projectView({ ...fixture, objects, actions: { [team.id]: { allowed, blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push({ path, body })
    await saving
    if (conflict) return Response.json({ code: 'version_conflict', version: 3, changed: ['renamed', 'created Hub aoh_1'], detail: 'Refresh before editing' }, { status: 409 })
    return Response.json({ version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  return calls
}

const click = (name: string, index = 0) => fireEvent.click(screen.getAllByRole('button', { name })[index]!)
const radio = (name: string, group?: string) => {
  const controls = group ? within(screen.getByRole('radiogroup', { name: group })) : screen
  fireEvent.click(controls.getByRole('radio', { name }))
}

it('hides graph edit controls without permission', () => {
  const calls = mount([])
  expect(screen.queryByRole('button', { name: 'Edit graph' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
  expect(calls).toHaveLength(0)
})

it.each(['graph', 'list'])('connects hubs directly via %s without preview', async layout => {
  const calls = mount()
  if (layout === 'list') {
    radio('List')
    click('Connect')
    radio('Vega', 'Destination')
  } else {
    const buttons = screen.getAllByRole('button', { name: 'Connect' })
    const dataTransfer = { setData: vi.fn(), getData: () => atlas!.id }
    fireEvent.dragStart(buttons[0]!, { dataTransfer })
    expect(dataTransfer.setData).toHaveBeenCalledWith('application/x-agentops-hub', atlas!.id)
    fireEvent.drop(buttons[1]!, { dataTransfer })
  }
  radio('Review')
  click('Save changes')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ path: '/api/agentops/ops_graph', body: { team_id: team.id,
    expected_version: team.version, changes: [{ op: 'connect', from_hub: atlas!.id, to_hub: vega!.id, type_id: 'review' }] } })
  expect(calls[0]!.body).not.toHaveProperty('preview')
})

it('shows the server version and changes after a concurrent edit', async () => {
  const calls = mount(['ops_graph'], true)
  click('Edit')
  fireEvent.change(screen.getByLabelText('Hub name'), { target: { value: 'Sol' } })
  click('Save changes')
  expect(await screen.findByRole('alert')).toHaveTextContent('Version 3 · renamed · Hub · created · aoh_1')
  expect(calls).toHaveLength(1)
  expect(calls[0]!.body).not.toHaveProperty('preview')
  expect(calls[0]!.body).toMatchObject({ expected_version: team.version, changes: [{ op: 'rename', name: 'Sol', hub_id: atlas!.id }] })
})

it('sends a one-time request directly without preview or saving a route', async () => {
  const calls = mount()
  click('Connect', 1)
  radio('Atlas', 'Destination')
  radio('Review')
  radio('Request now')
  const job = fixture.objects.find(o => o.type === 'Assignment')!
  const work = fixture.objects.find(o => o.id === job.work_id)!
  radio('Vega · ' + job.id)
  click('Send request')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls.map(c => c.path)).toEqual(['/api/agentops/ops_request'])
  expect(calls[0]?.body).toMatchObject({ work: work.id, assignment: job.id,
    expected_version: work.version, revision: work.revision, from_hub: vega!.id, to_hub: atlas!.id, type_id: 'review' })
  expect(calls[0]?.body).not.toHaveProperty('preview')
  expect(calls[0]?.body).not.toHaveProperty('changes')
})

it('shows route instructions and uses a solid line only after a request', () => {
  const connection = { type: 'Connection', type_id: rule.id, type_version: 1, from_hub: vega!.id,
    to_hub: atlas!.id, id: 'route', enabled: true }
  const request = { type: 'Request', id: 'first', author: 'Vega', connection_id: 'route', round: 1, status: 'assigned' }
  const show = (rows: Record<string, unknown>[]) => {
    const view = projectView({ ...fixture, objects: [...fixture.objects, rule, connection, ...rows] })
    return <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  }
  const client = new QueryClient()
  const { rerender } = render(show([]), { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> })
  expect(screen.getByText('Review')).toHaveClass('border-dashed')
  rerender(show([request]))
  expect(screen.getByText('Review · R1')).toHaveClass('border-solid')
  fireEvent.click(screen.getByText('Review · R1'))
  expect(screen.getByText(/Inspect/)).toBeVisible()
  expect(screen.getByText(/Vega · assigned · R1/)).toBeVisible()
})

it('keeps the modal open while saving and blocks Escape', async () => {
  let finish!: () => void
  const saving = new Promise<void>(resolve => { finish = resolve })
  const calls = mount(['ops_graph'], true, saving)
  click('Edit')
  fireEvent.change(screen.getByLabelText('Hub name'), { target: { value: 'Sol' } })
  click('Save changes')
  await waitFor(() => expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled())
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(screen.getByRole('dialog')).toBeVisible()
  finish()
  await screen.findByRole('alert')
  expect(calls).toHaveLength(1)
})

it('shows server detail and fields alongside the translated reason in CommandError', async () => {
  const view = projectView({ ...fixture, actions: { [team.id]: { allowed: ['ops_graph'], blocked: {} } } })
  vi.stubGlobal('fetch', async () => Response.json({
    reason: 'Object unavailable', reason_code: 'object_unavailable',
    detail: 'Object unavailable: Hub aoh_missing not found', fields: ['hub_id', 'manager_id'],
  }, { status: 404 }))
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  click('Edit')
  fireEvent.change(screen.getByLabelText('Hub name'), { target: { value: 'Sol' } })
  click('Save changes')
  const alert = await screen.findByRole('alert')
  expect(alert).toHaveTextContent('Object unavailable · Hub aoh_missing not found · hub_id, manager_id')
})

const nova = fixture.objects.find(o => o.type === 'Hub' && o.name === 'Nova')!
const seatIn = (hub: string) => fixture.objects.find(o => o.type === 'Participation' && o.hub_id === hub)!
const everything = { [team.id]: { allowed: ['ops_graph', 'replace'], blocked: {} },
  [vega!.id]: { allowed: ['replace'], blocked: {} } }

function cards(change: (row: Record<string, unknown>) => Record<string, unknown> = row => row, actions: Record<string, unknown> = everything) {
  const calls: Record<string, unknown>[] = []
  const open = vi.fn()
  const view = projectView({ ...fixture, objects: fixture.objects.map(change), actions: { ...fixture.actions, ...actions } } as never)
  vi.stubGlobal('fetch', async (_: string, init: RequestInit) => {
    calls.push(JSON.parse(String(init.body)))
    return Response.json({ version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={open} /></QueryClientProvider>)
  const card = (hub: string) => within(document.querySelector<HTMLElement>(`[data-direction="${hub}"]`)!)
  return { calls, open, card }
}

it('shows a place with one participant as one card that names it once', () => {
  // In the fixture a work has the name of its agent.
  const { card, open } = cards(row => row.id === vega!.id ? { ...row, name: 'Backend' } : row.type === 'Work' ? { ...row, goal: 'Build' } : row)
  const flat = card(vega!.id)
  fireEvent.click(flat.getByRole('button', { name: 'Backend' }))
  expect(open).toHaveBeenCalledWith('terminal-Vega')
  // The agent has a name of its own: it is said once and is no second heading.
  expect(flat.getAllByText('Vega')).toHaveLength(1)
  expect(flat.queryByRole('button', { name: 'Vega' })).toBeNull()
  expect(flat.getByText(seatIn(vega!.id).agent_id!)).toBeVisible()
  expect(flat.getByText('Worker · Work · codex · dev')).toBeVisible()
  const same = card(nova.id)
  expect(same.getAllByText('Nova')).toHaveLength(1)
})

it('leaves the purpose out when the built-in role says the same, and keeps it when it does not', () => {
  const roles = (id: string) => (row: Record<string, unknown>) =>
    row.type === 'AgentRole' && row.agent_id === seatIn(vega!.id).agent_id ? { ...row, role_id: id, role_name: 'Vega role' } : row
  expect(cards(roles('worker')).card(vega!.id).getByText('Vega role · codex · dev')).toBeVisible()
  cleanup()
  expect(cards(roles('critic')).card(vega!.id).getByText('Vega role · Work · codex · dev')).toBeVisible()
})

it('replaces the participant of a card without asking for the seat again', () => {
  const { card } = cards()
  // The server allows it for this place only.
  expect(card(nova.id).queryByRole('button', { name: 'Replace participant' })).toBeNull()
  fireEvent.click(card(vega!.id).getByRole('button', { name: 'Replace participant' }))
  const dialog = within(screen.getByRole('dialog', { name: 'Replace participant' }))
  expect(dialog.getByLabelText('Current seat')).toHaveValue(seatIn(vega!.id).id)
  expect(within(dialog.getByLabelText('New participant')).queryByRole('option', { name: /Vega/ })).toBeNull()
  fireEvent.click(dialog.getByRole('button', { name: 'Close' }))
  expect(screen.queryByRole('dialog')).toBeNull()
})

it('adds a second participant to a place from its card', async () => {
  const { card, calls } = cards()
  fireEvent.click(card(vega!.id).getByRole('button', { name: 'Add participant' }))
  radio('Nova · ' + seatIn(nova.id).agent_id, 'Agent')
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ changes: [{ op: 'join', hub_id: vega!.id, to: seatIn(nova.id).agent_id }] })
})

it('offers neither without the rights', () => {
  cards(undefined, { [team.id]: { allowed: ['ops_request'], blocked: {} } })
  expect(screen.getAllByRole('button', { name: 'Connect' }).length).toBeGreaterThan(0)
  expect(screen.queryByRole('button', { name: 'Add participant' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Replace participant' })).toBeNull()
})

it('lists every participant of a pool under its name, each with its own replacement', () => {
  const second = seatIn(nova.id)
  const { card } = cards(row => row.id === second.id ? { ...row, hub_id: vega!.id } : row.id === vega!.id ? { ...row, name: 'Backend' } : row)
  const pool = card(vega!.id)
  expect(pool.queryByRole('button', { name: 'Backend' })).toBeNull()
  expect(pool.getByText('Backend')).toBeVisible()
  expect(pool.getByText('Work')).toBeVisible()
  expect(pool.getByRole('button', { name: 'Vega' })).toBeVisible()
  expect(pool.getByRole('button', { name: 'Nova' })).toBeVisible()
  fireEvent.click(pool.getAllByRole('button', { name: 'Replace participant' })[1]!)
  expect(screen.getByLabelText('Current seat')).toHaveValue(second.id)
  expect(card(nova.id).getByText('Vacant')).toBeVisible()
})

it('keeps the heading and the purpose of a place whose launch failed', () => {
  const failed = fixture.objects.find(o => o.type === 'Item' && o.stage === 'failed')!
  const { card } = cards(row => row.id === failed.id ? { ...row, hub_id: vega!.id } : row)
  expect(card(vega!.id).getByText('Work')).toBeVisible()
  expect(card(vega!.id).getByText(/Launch failed/)).toBeVisible()
  expect(card(vega!.id).getByRole('button', { name: 'Vega' })).toBeVisible()
})
