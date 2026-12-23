import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const job = fixture.objects.find(o => o.type === 'Assignment' && o.status === 'waiting')!
const seat = fixture.objects.find(o => o.id === job.participation_id)!
const work = fixture.objects.find(o => o.id === job.work_id)!
const click = (name: string) => fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name }))

/** The card of the participant whose assignment waits for a go. */
function mount(patch: Values = {}, allowed = ['ops_graph', 'ops_work'], message: () => Response = () => Response.json({}),
  offered: { allowed: string[]; blocked: Record<string, { reason: string }> } = { allowed: ['go', 'cancel'], blocked: {} }) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === job.id ? { ...o, status: 'accepted', ...patch } : o),
    actions: { [team.id]: { allowed, blocked: {} }, [job.id]: offered } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push({ path, ...body })
    if (path === '/api/messages') return message()
    const created = body.action === 'create'
    return Response.json({ preview: body.preview, changes: [{ type: 'Assignment', id: created ? 'new' : job.id, version: 1,
      reason: created ? 'assigned' : body.action, after: { ...job, status: body.action === 'cancel' ? 'cancelled' : job.status, participation_id: seat.id, start: body.start ?? 'wait', go_at: created ? null : '2030-01-01T00:00:00Z' } }] })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  return { calls, card: within(document.querySelector<HTMLElement>(`[data-direction="${seat.hub_id}"]`)!) }
}

it('gives an assignment only after a preview, waiting by default', async () => {
  const { calls, card } = mount()
  fireEvent.click(card.getByRole('button', { name: 'Give an assignment' }))
  click('Review changes')
  expect(calls).toHaveLength(0)
  fireEvent.change(screen.getByLabelText('What to do'), { target: { value: '  Fix search ' } })
  expect(screen.getByRole('radio', { name: 'Wait' })).toHaveAttribute('aria-checked', 'true')
  click('Review changes')
  await screen.findByText('Confirm the changes shown above')
  click('Save changes')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  const sent = { path: '/api/agentops/ops_work', action: 'create', participation_id: seat.id, goal: 'Fix search', start: 'wait' }
  expect(calls).toEqual([expect.objectContaining({ ...sent, preview: true }), expect.not.objectContaining({ preview: true })])
  expect(calls[1]).toMatchObject(sent)
})

it('allows a start against the version of the assignment, not of the work', async () => {
  const { calls, card } = mount()
  fireEvent.click(card.getByRole('button', { name: 'Allow start' }))
  await screen.findByText('Confirm the changes shown above')
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ action: 'go', assignment: job.id, expected_version: job.version })
})

it.each([
  [{ go_at: '2030-01-01T00:00:00Z' }, 'accepted · Start allowed', true],
  [{ go_at: '2030-01-01T00:00:00Z', started_at: '2030-01-01T00:00:00Z', status: 'started' }, 'started', false],
  [{ go_at: '2030-01-01T00:00:00Z', started_at: '2030-01-01T00:00:00Z', status: 'waiting' }, 'waiting', false],
])('offers no second go and asks only before the start: %o', (patch, status, asks) => {
  const { card } = mount(patch)
  expect(card.getByText(`${work.goal} · ${status}`)).toBeVisible()
  expect(card.queryByRole('button', { name: 'Allow start' })).toBeNull()
  expect(card.queryAllByRole('button', { name: 'Ask for status' })).toHaveLength(asks ? 1 : 0)
})

it.each([[['ops_graph']], [['ops_work']]])('gives no assignment with only %s', allowed => {
  const { card } = mount({}, allowed)
  expect(card.queryByRole('button', { name: 'Give an assignment' })).toBeNull()
  expect(card.getByRole('button', { name: 'Ask for status' })).toBeVisible()
})

it('takes the go and the cancel from the server, with the reason when one is closed', () => {
  const closed = mount({}, undefined, undefined, { allowed: ['cancel'], blocked: { go: { reason: 'Assign a suitable workspace before go' } } }).card
  expect(closed.getByRole('button', { name: 'Allow start' })).toBeDisabled()
  expect(closed.getByText('Assign a suitable workspace before go')).toBeVisible()
  expect(closed.getByRole('button', { name: 'Cancel assignment' })).toBeEnabled()
  cleanup()
  const none = mount({}, undefined, undefined, { allowed: [], blocked: {} }).card
  expect(none.queryByRole('button', { name: 'Allow start' })).toBeNull()
  expect(none.queryByRole('button', { name: 'Cancel assignment' })).toBeNull()
})

// A paused team does not offer ops_work, yet its work can be stopped.
it.each([[['ops_graph', 'ops_work'], 'Not needed '], [['ops_graph'], '']])('cancels a started assignment with %s after a preview', async (allowed, reason) => {
  const { calls, card } = mount({ status: 'started', started_at: '2030-01-01T00:00:00Z' }, allowed)
  fireEvent.click(card.getByRole('button', { name: 'Cancel assignment' }))
  expect(screen.getByText(/Its terminal and files stay/)).toBeVisible()
  fireEvent.change(screen.getByLabelText('Reason (optional)'), { target: { value: reason } })
  click('Review changes')
  await screen.findByText('Confirm the changes shown above')
  expect(calls).toHaveLength(1)
  click('Save changes')
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls[0]).toMatchObject({ preview: true })
  expect(calls[1]).toMatchObject({ action: 'cancel', assignment: job.id, expected_version: job.version, ...(reason && { reason: 'Not needed' }) })
  if (!reason) expect(calls[1]).not.toHaveProperty('reason')
})

it('sends the edited question once, even when the first answer is lost', async () => {
  let lost = true
  const { calls, card } = mount({}, undefined, () => {
    if (lost) { lost = false; throw new TypeError('Failed to fetch') }
    return Response.json({ delivered_via: '', message: { id: 'msg_1', wait_reason: 'draft' } })
  })
  fireEvent.click(card.getByRole('button', { name: 'Ask for status' }))
  const text = screen.getByLabelText('Message')
  expect(text).toHaveValue(`How is the assignment “${work.goal}” going?`)
  fireEvent.change(text, { target: { value: 'Any news?' } })
  click('Send')
  await screen.findByRole('alert')
  click('Send')
  expect(await screen.findByRole('status')).toHaveTextContent('sent · The input line is not empty. Send or clear the draft.msg_1')
  expect(calls).toHaveLength(2)
  expect(calls[0]).toMatchObject({ path: '/api/messages', to: seat.agent_id, text: 'Any news?' })
  expect(calls[1]).toEqual(calls[0])
  expect(screen.queryByRole('button', { name: 'Send' })).toBeNull()
})
