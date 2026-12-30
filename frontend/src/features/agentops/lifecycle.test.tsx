import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { Lifecycle } from './Lifecycle'
import { projectView } from './snapshot'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })
const team = fixture.objects.find(o => o.type === 'Team')!
const seat = fixture.objects.find(o => o.type === 'Participation')!
const nova = fixture.agents[2]!
const dialog = () => within(screen.getByRole('dialog'))
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const confirm = async (name: string) => fireEvent.click(await dialog().findByRole('button', { name }))

function mount(options: { separate?: boolean; blocked?: boolean; wrong?: boolean; occupied?: boolean; vacant?: boolean; place?: Values } = {}) {
  const calls: Values[] = []
  const client = new QueryClient()
  const objects = options.vacant ? fixture.objects.filter(o => o !== seat).map(o => o.id === seat.hub_id
    ? { ...o, vacant_seats: [{ id: seat.id, version: seat.version }] } : o) : fixture.objects
  const make = (cursor: number, allowed = true) => {
    const view = projectView({ ...fixture, objects, cursor, actions: {
      [team.id]: { allowed: allowed ? ['replace', 'pause', 'resume', 'archive'] : [], blocked: {} },
      [seat.hub_id!]: { allowed: ['replace'], blocked: {} },
      [seat.id]: { allowed: [], blocked: options.blocked ? { transfer: { reason: 'Shared folder' } } : {} },
    } })
    return <QueryClientProvider client={client}><Lifecycle view={view} team={view.teams[0]!} /></QueryClientProvider>
  }
  vi.stubGlobal('fetch', async (url: string, init: RequestInit) => {
    const body = JSON.parse(String(init.body))
    calls.push({ url, ...body })
    if (options.occupied) return Response.json({ detail: {
      code: 'occupied', reason: 'Workspace occupied', separate_copy: true,
    } }, { status: 409 })
    if (!body.preview) return Response.json({ awaiting_acceptance: !!body.to })
    const common = { preview: true, team_id: team.id, cursor: 12, assignments: [], requests: ['review'] }
    return Response.json({ ...common, to: options.wrong ? 'Sol' : body.to,
      ended: ['old'], dependent_ids: ['dependent'], stop_required: false, separate_copy: !!options.separate, ...options.place,
      changes: [
        { type: 'Participation', id: seat.id, reason: 'replaced', after: {} },
        { type: 'Participation', id: 'next', reason: 'replacement', after: { agent_id: body.to } },
      ] })
  })
  const page = render(make(12))
  return { calls, refresh: (cursor: number, enabled?: boolean) => page.rerender(make(cursor, enabled)) }
}

it.each([['pause', 'Pause team'], ['resume', 'Resume team']])(
  'executes %s directly in one click without preview modal', async (action, title) => {
    const { calls } = mount()
    click(title)
    await waitFor(() => expect(calls).toHaveLength(1))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(calls[0]).toMatchObject({ url: '/api/agentops/ops_team', action, expected_version: team.version })
    expect(calls[0]).not.toHaveProperty('preview')
  })

it('uses a simple inline confirm for archive without server preview', async () => {
  const { calls } = mount()
  click('Archive team')
  expect(screen.queryByRole('dialog')).toBeNull()
  expect(screen.getByText(/Routes and team subscriptions will stop permanently/)).toBeVisible()
  expect(calls).toHaveLength(0)
  const group = screen.getByRole('group', { name: 'Archive team' })
  fireEvent.click(within(group).getByRole('button', { name: 'Archive team' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ url: '/api/agentops/ops_team', action: 'archive', expected_version: team.version })
  expect(calls[0]).not.toHaveProperty('preview')
})

function selectReplacement() {
  click('Replace participant')
  fireEvent.change(dialog().getByLabelText('Current seat'), { target: { value: seat.id } })
  fireEvent.change(dialog().getByLabelText('New participant'), { target: { value: nova.agent_id } })
}

const running = { session_stopped: false, stop_reason: 'x', stop_reason_code: 'previous_agent_still_running' }
it.each([
  ['still writes in the workspace that changes hands', { stop_required: true, ...running }, false],
  ['runs, but hands nothing over', { stop_required: false, ...running }, true],
  ['has stopped', { stop_required: true, session_stopped: true }, true],
  ['is not known to have stopped, which the server would refuse', { stop_required: true, session_stopped: null, stop_reason: 'x', stop_reason_code: 'stop_unconfirmed' }, false],
])('closes the replacement only for an agent that %s', async (_, place, open) => {
  mount({ place })
  selectReplacement()
  click('Preview')
  await dialog().findByText(/^Previous session stopped/)
  expect(!!dialog().queryByRole('button', { name: 'Replace participant' })).toBe(open)
  expect(!!dialog().queryByText(/turn off workspace transfer, then review again/)).toBe(!open)
  if (place.session_stopped === false) expect(dialog().getByText(/program is still running/)).toBeVisible()
  expect(!!dialog().queryByText(/put the agent to sleep/)).toBe(place.session_stopped === null)
  if (place.session_stopped) expect(dialog().queryByText(/Writer must stop/)).toBeNull()
})

it('names the state of the workspace that changes hands', async () => {
  mount({ place: { workspace: { id: 'place', owned: [], shared: [] },
    workspace_check: { state: 'changed', directory: 'app/one/Vega', ref: 'refs/heads/Vega', reason_code: 'saved_workspace_changed' } } })
  selectReplacement()
  click('Preview')
  expect(await dialog().findByText('Workspace directory, repository or branch changed')).toBeVisible()
  expect(dialog().getByText('app/one/Vega · refs/heads/Vega')).toBeVisible()
  expect(dialog().getByText('Unsaved changes: unknown')).toBeVisible()
})

it('keeps the seat, workspace version and explicit grant on promotion', async () => {
  const { calls } = mount()
  selectReplacement()
  expect(dialog().getByLabelText('Role')).toHaveDisplayValue(/Keep role · [^—]/)
  fireEvent.change(dialog().getByLabelText('Role'), { target: { value: fixture.objects.find(o => o.type === 'Role')!.id } })
  const urgent = dialog().getByRole('switch', { name: 'Send urgent messages' })
  expect(urgent).toHaveAttribute('title', 'hard')
  fireEvent.click(urgent)
  click('Preview')
  await dialog().findByText(/Dependent grants · dependent/)
  await confirm('Replace participant')
  await dialog().findByText('Handover awaiting acceptance')
  expect(calls[1]).toMatchObject({ url: '/api/agentops/ops_replace', expected_cursor: 12, participation_id: seat.id,
    to: nova.agent_id, transfer: true, workspace_version: 1, grant: { actions: ['hard'] } })
})

it('never confirms a separate copy with the transfer switch on', async () => {
  const { calls } = mount({ separate: true })
  selectReplacement()
  click('Preview')
  await dialog().findByText(/Turn off workspace transfer/)
  expect(dialog().queryByRole('button', { name: 'Replace participant' })).toBeNull()
  click('Back')
  fireEvent.click(dialog().getByRole('switch', { name: 'Transfer workspace and resources' }))
  click('Preview')
  await confirm('Replace participant')
  await waitFor(() => expect(calls[2]).toMatchObject({ transfer: false }))
})

it('uses a vacant seat without inferring an identity and respects blocked transfer', async () => {
  const { calls } = mount({ blocked: true, vacant: true })
  selectReplacement()
  expect(dialog().getByText('Shared folder')).toBeVisible()
  expect(dialog().getByRole('switch', { name: 'Transfer workspace and resources' })).toBeDisabled()
  click('Preview')
  await confirm('Replace participant')
  await waitFor(() => expect(calls[1]).toMatchObject({ participation_id: seat.id, transfer: false }))
})

it('rejects a preview for a different target', async () => {
  mount({ wrong: true })
  selectReplacement()
  click('Preview')
  await dialog().findByText('No changes to confirm')
  expect(dialog().queryByRole('button', { name: 'Replace participant' })).toBeNull()
})

it('rechecks permissions and cursor while replacement confirmation is open', async () => {
  const { refresh, calls } = mount()
  selectReplacement()
  click('Preview')
  await dialog().findByRole('button', { name: 'Replace participant' })
  refresh(12, false)
  expect(dialog().queryByRole('button', { name: 'Replace participant' })).toBeNull()
  refresh(13)
  expect(dialog().queryByRole('button', { name: 'Replace participant' })).toBeNull()
  expect(calls).toHaveLength(1)
})

it('explains a blocked workspace separately from a version conflict', async () => {
  mount({ occupied: true })
  selectReplacement()
  click('Preview')
  await dialog().findByText('Workspace occupied')
  expect(dialog().getByText(/Turn off workspace transfer/)).toBeVisible()
  expect(dialog().queryByText(/Team changed/)).toBeNull()
})
