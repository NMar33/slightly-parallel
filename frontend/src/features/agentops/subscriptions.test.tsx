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
    return Response.json({ version: 2 })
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

it('subscribes a hub to the chosen events directly in one step', async () => {
  const calls = mount([])
  section(0)
  click('Subscribe')
  expect(screen.getByText(/Past reviews are not reported/)).toBeVisible()
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getByRole('radio', { name: 'Hub · ' + hub.name }))
  expect(dialog.getByRole('button', { name: 'Subscribe' })).toBeDisabled()
  fireEvent.click(dialog.getByRole('switch', { name: 'Coordinator decision required' }))
  fireEvent.click(dialog.getByRole('switch', { name: 'Review completed' }))
  const delivery = within(dialog.getByRole('radiogroup', { name: 'Delivery' }))
  expect(delivery.getByRole('radio', { name: 'Without waking (Soft)' })).toBeChecked()
  expect(delivery.queryByRole('radio', { name: /Hard/ })).toBeNull()
  fireEvent.click(delivery.getByRole('radio', { name: 'Ordinary' }))
  fireEvent.click(dialog.getByRole('button', { name: 'Subscribe' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).not.toHaveProperty('preview')
  expect(calls[0]).toMatchObject({ team_id: team.id, expected_version: team.version,
    changes: [{ op: 'subscribe', recipient: { kind: 'hub', id: hub.id }, events: ['completed', 'escalated'], delivery: 'normal' }] })
})

it('unsubscribes one recipient directly in one step', async () => {
  const calls = mount([subscription])
  section(1)
  click('Unsubscribe')
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Unsubscribe' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).not.toHaveProperty('preview')
  expect(calls[0]).toMatchObject({ changes: [{ op: 'unsubscribe', subscription_id: 'aos_1' }] })
})
