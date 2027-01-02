import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { inspect, inspector, inspectPair } from '../../test/agentopsInspector'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const [atlas, vega] = fixture.objects.filter(o => o.type === 'Hub')
const job = fixture.objects.find(o => o.type === 'Assignment')!
const work = fixture.objects.find(o => o.id === job.work_id)!
const rules = { id: 'review', version: 1, purpose: 'Review', sender_instruction: 'Submit', receiver_instruction: '',
  trigger: 'manual', max_rounds: 2, expected_result: 'Report', escalation_hub_id: atlas!.id }
const request = { type: 'Request', id: 'first', version: 4, from_hub: vega!.id, to_hub: atlas!.id,
  revision: { ...work.revision, sha: 'a'.repeat(40) }, author: 'Vega', work_id: work.id,
  assignment_id: job.id, round: 2, status: 'assigned', rules }
const click = async (name: string | RegExp) => fireEvent.click(await screen.findByRole('button', { name }))

function mount(patch: Values, extra: Values[] = [], summary: Values = {}, allowed: string[] = []) {
  const calls: Array<{ path: string; body: Values }> = []
  const objects = fixture.objects.map(o => o.id === work.id ? { ...o, ...summary }
    : o.type === 'Participation' ? { ...o, busy: 1 } : o)
  const view = projectView({ ...fixture, objects: [...objects, { ...request, ...patch }, ...extra],
    actions: {
      [team.id]: { allowed: ['ops_request', 'ops_work'], blocked: {} },
      [request.id]: { allowed, blocked: {} },
    } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push({ path, body })
    return Response.json({ version: 5 })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  inspectPair()
  return calls
}

it('keeps withdrawn attempts, late evidence and the link to their replacement apart from readiness', async () => {
  mount({ status: 'replaced', replacement_id: 'second' }, [
    { ...request, id: 'second', status: 'queued', reason: 'No available participant', round: null },
    { type: 'Attempt', request_id: 'first', id: 'attempt', revision: request.revision,
      round: 2, executor: 'Sol', status: 'closed', outcome: 'withdrawn',
      late_results: [{ outcome: 'pass', evidence: 'Astra' }] },
  ], { checks: { [atlas!.id]: 'unknown', Sol: 'pass' }, ready: false })
  expect(screen.getByText(/Vega · Withdrawn · R2/)).toBeVisible()
  expect(screen.getByText(/Late result, not credited/)).toHaveTextContent('Astra')
  expect(screen.getByText(/Not ready/)).toBeVisible()
  expect(screen.getByText(/Atlas · Unknown/)).toBeVisible()
  expect(screen.queryByText(/^Receiver ·/)).toBeNull()
  await click(/Replacement · second/)
  expect(screen.getByText(/^Vega · queued$/).closest('article')).toHaveFocus()
  inspect(atlas!.id)
  fireEvent.click(screen.getByText(/Queue ·/, { selector: 'summary' }))
  const queued = screen.getByText(/Vega · queued · No available participant/)
  expect(queued.querySelector('code')).toHaveTextContent('second')
})

it.each([
  ['Withdraw request', 'cancel'], ['Replace request', 'replace'], ['Transfer request', 'handover'],
])('executes %s directly in one step against the request version', async (name, action) => {
  const calls = mount({ status: 'handover' }, [], {}, [action])
  expect(screen.queryByText('Required checks')).toBeNull()
  await click(name)
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]?.body).toMatchObject({ request: request.id, action, expected_version: 4 })
  expect(calls[0]?.body).not.toHaveProperty('preview')
  if (action === 'replace') expect(calls[0]?.body.revision).toEqual(work.revision)
})

it('sends the explicitly declared revision directly on resubmission, with the work version', async () => {
  const calls = mount({ status: 'completed', reason: 'changes' }, [], {}, ['resubmit'])
  await click('Submit next round')
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Submit next round' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]?.body).toMatchObject({ action: 'resubmit', request: request.id, work: work.id, assignment: job.id, expected_version: work.version,
    revision: work.revision, type_id: rules.id, trigger: 'manual' })
  expect(calls[0]?.body).not.toHaveProperty('preview')
})

it('allows omitting revision on resubmit when sender has a workspace and accepts short SHA or note ID', async () => {
  const calls = mount({ status: 'completed', reason: 'changes' }, [], { revision: null }, ['resubmit'])
  await click('Submit next round')
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getByText(/Leave empty to use current workspace HEAD/)).toBeVisible()
  fireEvent.click(dialog.getByRole('button', { name: 'Submit next round' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]?.body).not.toHaveProperty('revision')
  cleanup()
  const replaceCalls = mount({ status: 'handover' }, [], {}, ['replace'])
  await click('Replace request')
  const rDialog = within(screen.getByRole('dialog'))
  fireEvent.change(rDialog.getByLabelText('Revision'), { target: { value: 'nt_abc123' } })
  fireEvent.click(rDialog.getByRole('button', { name: 'Replace request' }))
  await waitFor(() => expect(replaceCalls).toHaveLength(1))
  expect(replaceCalls[0]?.body.revision).toEqual({ kind: 'note', note_id: 'nt_abc123', version: 1 })
  cleanup()
  const branchCalls = mount({ status: 'handover' }, [], {}, ['replace'])
  await click('Replace request')
  const bDialog = within(screen.getByRole('dialog'))
  fireEvent.change(bDialog.getByLabelText('Revision'), { target: { value: 'nt_feature-branch' } })
  fireEvent.click(bDialog.getByRole('button', { name: 'Replace request' }))
  await waitFor(() => expect(branchCalls).toHaveLength(1))
  expect(branchCalls[0]?.body.revision).toEqual({ kind: 'code', repository: 'app', sha: 'nt_feature-branch' })
})

it('records a decision at the limit directly without crediting a pass', async () => {
  const calls = mount({ status: 'escalated' }, [], {}, ['decide'])
  expect(screen.queryByText('Submit next round')).toBeNull()
  await click('Record decision')
  fireEvent.change(screen.getByLabelText('Decision'), { target: { value: 'Sol' } })
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Record decision' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ path: '/api/agentops/ops_work',
    body: { action: 'decide', request: request.id, reason: 'Sol', expected_version: 4 } })
  expect(calls[0]?.body).not.toHaveProperty('outcome')
  expect(calls[0]?.body).not.toHaveProperty('preview')
})

it('does not offer a historical changes request after another round passed', () => {
  mount({ status: 'completed', reason: 'changes' }, [
    { ...request, id: 'second', status: 'completed', reason: 'pass' },
  ])
  expect(screen.queryByText('Submit next round')).toBeNull()
})

it('uses current route rules and sends Request now directly', async () => {
  const calls = mount({ connection_id: 'route', status: 'completed', reason: 'pass' }, [
    { type: 'Connection', id: 'route', type_id: rules.id, type_version: 1, enabled: true,
      from_hub: request.from_hub, to_hub: request.to_hub },
    { type: 'ConnectionType', ...rules, version: 2, sender_instruction: 'Nova' },
  ])
  expect(screen.getByText('Sender · Nova')).toBeVisible()
  expect(screen.getByText('Sender · Submit')).toBeVisible()
  fireEvent.click(screen.getAllByRole('button', { name: 'Request now' }).at(-1)!)
  fireEvent.click(screen.getByRole('radio', { name: 'Vega · ' + job.id }))
  await click('Send request')
  await waitFor(() => expect(calls[0]?.body).toMatchObject({ connection_id: 'route' }))
  expect(calls[0]?.body).not.toHaveProperty('preview')
})

it('shows a consultation result without a readiness verdict when no checks were required', () => {
  mount({ status: 'completed', reason: 'answer' }, [], { checks: { Sol: 'answer' } })
  expect(screen.getByText('Results')).toBeVisible()
  expect(screen.getByText('Sol · answer')).toBeVisible()
  expect(screen.queryByText(/Required checks|Ready|Not ready/)).toBeNull()
})

it('requires per-request actions and rechecks them while the modal is open', async () => {
  const client = new QueryClient()
  const send = vi.fn(async () => Response.json({ version: 5 }))
  vi.stubGlobal('fetch', send)
  function graph(allowed: string[], blocked = {}) {
    const view = projectView({ ...fixture, objects: [...fixture.objects, request], actions: {
      [team.id]: { allowed: ['ops_request', 'ops_work'], blocked: {} },
      [request.id]: { allowed, blocked },
    } })
    return <QueryClientProvider client={client}>
      <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
    </QueryClientProvider>
  }
  const rendered = render(graph([]))
  inspectPair()
  expect(screen.queryByText('Withdraw request')).toBeNull()
  rendered.rerender(graph(['cancel']))
  await click('Withdraw request')
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getByRole('button', { name: 'Withdraw request' })).toBeEnabled()
  rendered.rerender(graph([], { cancel: { reason: 'Access revoked' } }))
  expect(dialog.getByRole('alert')).toHaveTextContent('Access revoked')
  expect(dialog.getByRole('button', { name: 'Withdraw request' })).toBeDisabled()
  expect(send).not.toHaveBeenCalled()
})

it('follows a replacement inside the inspector, also with the same request in the list behind it', async () => {
  mount({ status: 'replaced', replacement_id: 'second' }, [{ ...request, id: 'second', status: 'queued', round: null }])
  fireEvent.click(screen.getByRole('radio', { name: 'List' }))
  const panel = inspect(vega!.id)
  fireEvent.click(panel.getByRole('button', { name: /^Atlas · Review/ }))
  fireEvent.click(inspector().getByRole('button', { name: /Replacement · second/ }))
  expect(screen.getByRole('complementary')).toContainElement(document.activeElement as HTMLElement)
  expect(document.activeElement).toHaveAttribute('data-request', 'second')
})
