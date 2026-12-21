import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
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
    const reason = body.action === 'replace' ? 'replacement' : body.action === 'decide' ? 'decision'
      : body.action === 'handover' ? 'transfer' : body.action === 'cancel' ? 'withdrawn' : 'submitted'
    const status = body.action === 'cancel' ? 'cancelled' : body.action === 'decide' ? 'completed' : 'queued'
    const id = body.action === 'replace' || !body.action ? 'second' : request.id
    const after = { ...request, id, status, revision: body.revision ?? request.revision,
      reason: body.action === 'decide' ? 'Decision: ' + body.reason : null }
    return Response.json({ preview: body.preview, changes: [{ type: 'Request', id, version: 5, reason, after }] })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  fireEvent.click(screen.getByText(/^Review( · One-time requests)?$/))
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
  fireEvent.click(screen.getByRole('radio', { name: 'Activity' }))
  fireEvent.click(screen.getByText(/Queue ·/))
  const queued = screen.getByText(/Vega · queued · No available participant/)
  expect(queued.querySelector('code')).toHaveTextContent('second')
  expect(screen.getAllByText(/Busy slots · 1/)[0]).toBeVisible()
})

it.each([
  ['Withdraw request', 'cancel'], ['Replace request', 'replace'], ['Transfer request', 'handover'],
])('previews %s against the request version and cancels without a write', async (name, action) => {
  const calls = mount({ status: 'handover' }, [], {}, [action])
  expect(screen.queryByText('Required checks')).toBeNull()
  await click(name)
  await click('Review changes')
  await click('Cancel')
  expect(calls).toHaveLength(1)
  expect(calls[0]?.body).toMatchObject({ request: request.id, preview: true, action, expected_version: 4 })
  if (action === 'replace') expect(calls[0]?.body.revision).toEqual(work.revision)
})

it('sends the explicitly declared revision only on resubmission, with the work version', async () => {
  const calls = mount({ status: 'completed', reason: 'changes' }, [], {}, ['resubmit'])
  await click('Submit next round')
  await click('Review changes')
  await click('Send request')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]?.body).toMatchObject({ action: 'resubmit', request: request.id, work: work.id, assignment: job.id, expected_version: work.version,
    revision: work.revision, type_id: rules.id, trigger: 'manual' })
  expect(calls[1]?.body).not.toHaveProperty('preview')
})

it('records a decision at the limit without crediting a pass', async () => {
  const calls = mount({ status: 'escalated' }, [], {}, ['decide'])
  expect(screen.queryByText('Submit next round')).toBeNull()
  await click('Record decision')
  fireEvent.change(screen.getByLabelText('Decision'), { target: { value: 'Sol' } })
  await click('Review changes')
  await click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ path: '/api/agentops/ops_work',
    body: { action: 'decide', request: request.id, reason: 'Sol', expected_version: 4 } })
  expect(calls[1]?.body).not.toHaveProperty('outcome')
})

it('does not offer a historical changes request after another round passed', () => {
  mount({ status: 'completed', reason: 'changes' }, [
    { ...request, id: 'second', status: 'completed', reason: 'pass' },
  ])
  expect(screen.queryByText('Submit next round')).toBeNull()
})

it('uses current route rules and preserves the version named in the attempt history', async () => {
  const calls = mount({ connection_id: 'route', status: 'completed', reason: 'pass' }, [
    { type: 'Connection', id: 'route', type_id: rules.id, type_version: 1, enabled: true,
      from_hub: request.from_hub, to_hub: request.to_hub },
    { type: 'ConnectionType', ...rules, version: 2, sender_instruction: 'Nova' },
  ])
  expect(screen.getByText('Sender · Nova')).toBeVisible()
  expect(screen.getByText('Sender · Submit')).toBeVisible()
  fireEvent.click(screen.getAllByRole('button', { name: 'Request now' }).at(-1)!)
  fireEvent.click(screen.getByRole('radio', { name: 'Vega · ' + job.id }))
  await click('Review changes')
  await waitFor(() => expect(calls[0]?.body).toMatchObject({ connection_id: 'route', preview: true }))
})

it('shows a consultation result without a readiness verdict when no checks were required', () => {
  mount({ status: 'completed', reason: 'answer' }, [], { checks: { Sol: 'answer' } })
  expect(screen.getByText('Results')).toBeVisible()
  expect(screen.getByText('Sol · answer')).toBeVisible()
  expect(screen.queryByText(/Required checks|Ready|Not ready/)).toBeNull()
})

it('requires per-request actions and rechecks them in an open confirmation', async () => {
  const client = new QueryClient()
  const send = vi.fn(async () => Response.json({ preview: true, changes: [{
    id: request.id, type: 'Request', reason: 'withdrawn', after: { ...request, status: 'cancelled' },
  }] }))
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
  fireEvent.click(screen.getByText(/Review · One-time requests/))
  expect(screen.queryByText('Withdraw request')).toBeNull()
  rendered.rerender(graph(['cancel']))
  await click('Withdraw request')
  await click('Review changes')
  expect(await screen.findByRole('button', { name: 'Save changes' })).toBeEnabled()
  rendered.rerender(graph([], { cancel: { reason: 'Access revoked' } }))
  expect(screen.getByRole('alert')).toHaveTextContent('Access revoked')
  expect(screen.queryByRole('button', { name: 'Save changes' })).toBeNull()
  expect(screen.getByRole('button', { name: 'Withdraw request' })).toBeDisabled()
  expect(send).toHaveBeenCalledTimes(1)
})
