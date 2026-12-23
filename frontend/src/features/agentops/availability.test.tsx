import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamGraph } from './TeamGraph'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const seat = fixture.objects.find(o => o.type === 'Participation')!

/** The first participant's card on the activity layer. */
function card(availability: string, allowed = ['ops_graph'], fail?: () => Response | undefined) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o => o.id === seat.id ? { ...o, availability } : o),
    actions: { [team.id]: { allowed, blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push({ path, ...body })
    const after = { ...seat, availability: body.changes[0].availability }
    return (!body.preview && fail?.()) || Response.json({ preview: body.preview, team_id: team.id,
      changes: [{ type: 'Participation', id: seat.id, version: 3, reason: 'availability', after }] })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamGraph view={view} team={view.teams[0]!} open={() => {}} />
  </QueryClientProvider>)
  const member = () => within(document.querySelector<HTMLElement>(`[data-direction="${seat.hub_id}"]`)!)
  expect(member().queryByText(/Busy slots/)).toBeNull()
  fireEvent.click(screen.getByRole('radio', { name: 'Activity' }))
  return { calls, member }
}

it.each([
  ['unknown', 'Accept requests', 'available'], ['busy', 'Accept requests', 'available'],
  ['exhausted', 'Accept requests', 'available'], ['available', 'Stop accepting', 'busy'],
])('changes %s only after a preview: %s', async (from, name, to) => {
  const { calls, member } = card(from)
  fireEvent.click(member().getByRole('button', { name }))
  const save = await screen.findByRole('button', { name: 'Save changes' })
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ path: '/api/agentops/ops_graph', preview: true, team_id: team.id,
    expected_version: team.version, changes: [{ op: 'availability', participation_id: seat.id, expected_version: seat.version, availability: to }] })
  fireEvent.click(save)
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(2)
  expect(calls[1]).toMatchObject({ changes: calls[0]!.changes as Values[] })
  expect(calls[1]).not.toHaveProperty('preview')
})

it('writes nothing when the preview is cancelled', async () => {
  const { calls, member } = card('unknown')
  fireEvent.click(member().getByRole('button', { name: 'Accept requests' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(calls).toHaveLength(1)
})

it('forgets a refused save once the window is closed', async () => {
  const { member } = card('unknown', ['ops_graph'],
    () => Response.json({ detail: { reason: 'Refresh before editing' }, code: 'version_conflict', version: 5 }, { status: 409 }))
  fireEvent.click(member().getByRole('button', { name: 'Accept requests' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Save changes' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('Refresh before editing')
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  fireEvent.click(member().getByRole('button', { name: 'Accept requests' }))
  expect(await screen.findByRole('button', { name: 'Save changes' })).toBeEnabled()
  expect(screen.queryByRole('alert')).toBeNull()
})

it('keeps the state but offers no switch without the right to edit the graph', () => {
  const { member } = card('unknown', ['ops_request'])
  expect(member().getByText(/unknown · Busy slots/)).toBeVisible()
  expect(member().queryByRole('button', { name: 'Accept requests' })).toBeNull()
})
