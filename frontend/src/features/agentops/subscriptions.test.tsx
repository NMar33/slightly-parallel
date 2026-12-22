import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub')!
const subscription = { type: 'Subscription', id: 'aos_1', version: 1, recipient: { kind: 'hub', id: hub.id }, events: ['completed'],
  scope: { projects: ['app'], team_ids: [team.id] }, delivery: 'soft', enabled: true }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))

function mount(rows: object[], allowed = ['ops_graph']) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: [...fixture.objects.filter(o => o.type !== 'Subscription'), ...rows], actions: { [team.id]: { allowed, blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (_path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push(body)
    const [change] = body.changes
    const row = change.op === 'subscribe' ? { id: 'aos_2', reason: 'subscribed', after: { recipient: change.recipient, events: change.events, enabled: true } }
      : { id: change.subscription_id, reason: 'unsubscribed', after: { ...subscription, enabled: false } }
    return Response.json(body.preview ? { preview: true, changes: [{ type: 'Subscription', version: 1, ...row }] } : { version: 2 })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamGraph view={view} team={view.teams[0]!} open={() => {}} /></QueryClientProvider>)
  return calls
}
const section = (count: number) => fireEvent.click(screen.getByText('Subscriptions · ' + count))

it('lists the live subscriptions of this team by name', () => {
  mount([subscription, { ...subscription, id: 'aos_3', enabled: false }, { ...subscription, id: 'aos_4', scope: { team_ids: ['another'] } }], [])
  section(1)
  expect(screen.getByText(`Hub · ${hub.name} · Review completed · Without waking (Soft)`)).toBeVisible()
  expect(screen.queryByRole('button', { name: /subscribe/i })).toBeNull()
})

it('subscribes a hub to the chosen events after a review', async () => {
  const calls = mount([])
  section(0)
  click('Subscribe')
  expect(screen.getByText(/Past reviews are not reported/)).toBeVisible()
  fireEvent.click(within(screen.getByRole('radiogroup', { name: 'Recipient' })).getByRole('radio', { name: 'Hub · ' + hub.name }))
  expect(screen.getByRole('button', { name: 'Review changes' })).toBeDisabled()
  fireEvent.click(screen.getByRole('switch', { name: 'Coordinator decision required' }))
  fireEvent.click(screen.getByRole('switch', { name: 'Review completed' }))
  const delivery = within(screen.getByRole('radiogroup', { name: 'Delivery' }))
  expect(delivery.getByRole('radio', { name: 'Without waking (Soft)' })).toBeChecked()
  expect(delivery.queryByRole('radio', { name: /Hard/ })).toBeNull()
  fireEvent.click(delivery.getByRole('radio', { name: 'Ordinary' }))
  click('Review changes')
  expect(await screen.findByText('Review completed, Coordinator decision required')).toBeVisible()
  click('Save changes')
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ team_id: team.id, expected_version: team.version,
    changes: [{ op: 'subscribe', recipient: { kind: 'hub', id: hub.id }, events: ['completed', 'escalated'], delivery: 'normal' }] })
})

it('unsubscribes one recipient after a review', async () => {
  const calls = mount([subscription])
  section(1)
  click('Unsubscribe')
  click('Review changes')
  fireEvent.click(await screen.findByRole('button', { name: 'Save changes' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).toMatchObject({ changes: [{ op: 'unsubscribe', subscription_id: 'aos_1' }] })
})
