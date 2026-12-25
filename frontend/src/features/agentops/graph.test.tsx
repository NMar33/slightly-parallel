import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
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
    if (body.preview) {
      const change = body.changes?.[0]
      const row = change?.op === 'connect' ? { type: 'Connection', id: 'route', after: change }
        : body.work ? { type: 'Request', id: 'first', after: { work_id: body.work, assignment_id: body.assignment,
          from_hub: body.from_hub, to_hub: body.to_hub, revision: body.revision, rules: rule } }
          : { type: 'Hub', id: atlas!.id, after: { name: 'Sol' } }
      const attempts = body.work ? [{ type: 'Attempt', id: 'attempt', version: 1, reason: 'Assigned',
        after: { executor: fixture.agents[0]!.agent_id, round: 1 } }] : []
      return Response.json({ preview: true, changes: [{ ...row, version: 2, reason: 'Checked on server' }, ...attempts] })
    }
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

it('never previews on a server without explicit graph support', () => {
  const calls = mount([])
  expect(screen.queryByRole('button', { name: 'Edit graph' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Connect' })).toBeNull()
  expect(calls).toHaveLength(0)
})

it.each(['graph', 'list'])('previews the same route via %s and cancels without writing', async layout => {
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
  radio('Configure route')
  click('Review changes')
  await screen.findByText(/Checked on server/)
  click('Cancel')
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ path: '/api/agentops/ops_graph', body: { team_id: team.id, preview: true,
    expected_version: team.version, changes: [{ op: 'connect', from_hub: atlas!.id, to_hub: vega!.id, type_id: 'review' }] } })
})

it('shows the server version and changes after a concurrent edit, without resubmitting', async () => {
  const calls = mount(['ops_graph'], true)
  click('Edit')
  fireEvent.change(screen.getByLabelText('Hub name'), { target: { value: 'Sol' } })
  click('Review changes')
  await screen.findByText(/Checked on server/)
  click('Save changes')
  expect(await screen.findByRole('alert')).toHaveTextContent('Version 3 · renamed · Hub · created · aoh_1')
  expect(calls).toHaveLength(2)
  expect(calls[1]!.body).not.toHaveProperty('preview')
  expect(calls[1]!.body).toMatchObject({ expected_version: team.version, changes: [{ op: 'rename', name: 'Sol', hub_id: atlas!.id }] })
  expect(within(screen.getByRole('dialog')).queryByRole('button', { name: 'Save changes' })).toBeNull()
})

it('uses a work version and assignment for a one-time request, without saving a route', async () => {
  const calls = mount()
  click('Connect', 1)
  radio('Atlas', 'Destination')
  radio('Review')
  radio('Request now')
  const job = fixture.objects.find(o => o.type === 'Assignment')!
  const work = fixture.objects.find(o => o.id === job.work_id)!
  radio('Vega · ' + job.id)
  click('Review changes')
  await screen.findByText(/Checked on server/)
  expect(screen.getByText('Executor').nextElementSibling).toHaveTextContent(fixture.agents[0]!.agent_id)
  click('Send request')
  await screen.findByRole('button', { name: 'Edit graph' })
  expect(calls.map(c => c.path)).toEqual(['/api/agentops/ops_request', '/api/agentops/ops_request'])
  expect(calls[1]?.body).toMatchObject({ work: work.id, assignment: job.id,
    expected_version: work.version, revision: work.revision, from_hub: vega!.id, to_hub: atlas!.id, type_id: 'review' })
  expect(calls[1]?.body).not.toHaveProperty('changes')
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
  expect(screen.getByText('Review')).toHaveClass('border-solid')
  fireEvent.click(screen.getByText('Review'))
  expect(screen.getByText(/Inspect/)).toBeVisible()
  expect(screen.getByText(/Vega · assigned · R1/)).toBeVisible()
})

it('keeps an unconfirmed save open and rejects an unrelated preview', async () => {
  let finish!: () => void
  const saving = new Promise<void>(resolve => { finish = resolve })
  const calls = mount(['ops_graph'], true, saving)
  click('Edit')
  const name = () => screen.getByLabelText('Hub name')
  fireEvent.change(name(), { target: { value: 'Nova' } })
  click('Review changes')
  await screen.findByText('No changes to confirm')
  expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull()
  click('Back')
  fireEvent.change(name(), { target: { value: 'Sol' } })
  click('Review changes')
  await screen.findByText(/Checked on server/)
  expect(screen.getByText(atlas!.id + ' · Version 2')).toBeVisible()
  click('Save changes')
  await screen.findByText('Saving')
  expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Close' })).toBeDisabled()
  fireEvent.keyDown(document, { key: 'Escape' })
  expect(screen.getByRole('dialog')).toBeVisible()
  finish()
  await screen.findByRole('alert')
  expect(calls).toHaveLength(3)
})
