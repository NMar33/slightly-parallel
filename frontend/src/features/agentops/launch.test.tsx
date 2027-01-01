import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import fixture from '../../../../backend/tests/fixtures/agentops.json'
import { projectView } from './snapshot'
import { TeamActions } from './TeamActions'
import type { Values } from './view'

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const team = fixture.objects.find(o => o.type === 'Team')!
const hub = fixture.objects.find(o => o.type === 'Hub' && o.name === 'Vega')!
const workerRole = fixture.objects.find(o => o.type === 'Role' && o.name === 'Worker')!
const role = fixture.objects.find(o => o.type === 'Role')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const parameters = { key: 's', name: 'Sirius', cli: 'codex', tier: 'Sol', model: 'Nova', model_source: 'role',
  cli_source: 'direct', workspace: { type: 'worktree', path: 'Sol', branch: 'Sirius' } }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } })

function mount(retry = true, patch: Values = {}, settings: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: [...fixture.objects.map(o =>
    o.id === failed.id ? { ...o, parameters, ...patch } : o),
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, ...settings }],
    actions: {
      [team.id]: { allowed: ['spawn'], blocked: {} },
      [failed.id]: { allowed: retry ? ['retry'] : [], blocked: {} },
    } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((item: Values, i: number) => ({
      ...item, stage: 'ready', parameters: { ...body.defaults, ...item, cli_source: 'defaults', model_source: 'role', model: 'Astra' },
      version: i + 1,
    })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  return calls
}

it('pre-fills non-coordinator Role, launches with 4 primary fields and defaults Start to go without preview', async () => {
  const calls = mount()
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getByLabelText('Role')).toHaveValue(workerRole.id)
  fill(dialog.getByLabelText('Name'), 'Vega')
  fill(dialog.getByLabelText('First assignment'), 'Build feature')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).not.toHaveProperty('preview')
  expect(calls[0]).toMatchObject({
    team_id: team.id,
    defaults: { start: 'go', mode: 'new', workspace: { type: 'project' } },
    items: [{ name: 'Vega', role_id: workerRole.id, goal: 'Build feature', start: 'go', hub_id: '' }],
  })
})

it('launches New worktree directly without creationBlock even when Registry is off', async () => {
  const calls = mount(true, {}, { registry: false, create_roots: [], base: null })
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getByLabelText('Name'), 'Vega')
  fireEvent.click(dialog.getByRole('radio', { name: 'New worktree' }))
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(dialog.getByRole('button', { name: 'Launch' })).toBeEnabled()
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect((calls[0]!.items as Values[])[0]!.workspace).toEqual({ type: 'worktree' })
})

it('sends empty hub_id for server auto-creation on Day 1 instead of targeting the root coordinator hub', async () => {
  const calls: Values[] = []
  const coordOnly = fixture.objects.filter(o => o.type !== 'Hub' || o.purpose === 'coordinate')
  const view = projectView({ ...fixture, objects: coordOnly, actions: { [team.id]: { allowed: ['spawn'], blocked: {} } } } as never)
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((item: Values) => ({ ...item, stage: 'ready', parameters: item })) })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamActions view={view} team={view.teams[0]!} pick={() => {}} /></QueryClientProvider>)
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getByText('More options'))
  const hubSelect = dialog.getByLabelText('Hub')
  expect(within(hubSelect).getAllByRole('option').map(o => [o.getAttribute('value'), o.textContent])).toEqual([['', 'Auto-create work hub']])
  expect(hubSelect).toHaveValue('')
  fill(dialog.getByLabelText('Name'), 'Nova')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ defaults: { hub_id: '' }, items: [{ name: 'Nova', role_id: workerRole.id, hub_id: '' }] })
})

it('asks for a place of its own for every agent, although the team has work hubs, and joins one only when it is picked', async () => {
  const calls = mount()
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  dialog.getAllByLabelText('Name').forEach((field, i) => fill(field, ['Nova', 'Sol'][i]!))
  // The first field is of the shared defaults.
  const hubs = dialog.getAllByLabelText('Hub')
  for (const field of hubs) expect(field).toHaveValue('')
  fill(hubs[2]!, hub.id)
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ defaults: { hub_id: '' }, items: [{ name: 'Nova', hub_id: '' }, { name: 'Sol', hub_id: hub.id }] })
})

it('still requires Role when the operator clears the pre-filled default', () => {
  const calls = mount()
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getByLabelText('Name'), 'Nova')
  fill(dialog.getByLabelText('Role'), '')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  expect(dialog.getByRole('alert')).toHaveTextContent('Role · Fill in this field.')
  expect(dialog.getByLabelText('Role')).toHaveFocus()
  expect(calls).toHaveLength(0)
})

it('supports multi-agent launch defaults and per-item overrides directly', async () => {
  const calls = mount()
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getAllByLabelText('Hub')[0]!, hub.id)
  fill(dialog.getAllByLabelText('Role')[0]!, role.id)
  fill(dialog.getAllByLabelText('CLI')[0]!, 'codex')
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Wait' })[1]!)
  dialog.getAllByLabelText('Name').forEach((field, i) => fill(field, ['Vega', 'Nova'][i]!))
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(calls).toHaveLength(1)
  expect(calls[0]).not.toHaveProperty('preview')
  expect(calls[0]).toMatchObject({ defaults: { hub_id: hub.id, role_id: role.id, cli: 'codex', start: 'go' },
    items: [{ name: 'Vega', start: 'wait' }, { name: 'Nova', start: 'go' }] })
})

it('only retries Sirius with the failed version, original tier and corrected path', async () => {
  const calls = mount()
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  fill(screen.getByLabelText('Relative path'), 'Sirius')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect(calls[0]).toMatchObject({ retry: failed.id, expected_version: failed.version,
    items: [{ key: 's', name: 'Sirius', tier: 'Sol', workspace: { path: 'Sirius', branch: 'Sirius' } }] })
  expect(calls[0]).not.toHaveProperty('items.0.model')
  expect(calls[0]).not.toHaveProperty('items.0.cli_source')
  expect(calls[0]).not.toHaveProperty('preview')
})

it.each([
  { stage: 'planned', reason: 'Waiting for a turn in this batch' },
  { error: 'reconciliation_required', reconciliation: 'Reconcile Sirius' },
])('does not infer retry permission from item state', patch => {
  const calls = mount(false, patch)
  fireEvent.click(screen.getByText(/Agents 3/))
  expect(screen.queryByText('Retry · Sirius')).toBeNull()
  expect(screen.getByText(/Waiting for a turn|Reconcile Sirius/)).toBeVisible()
  expect(calls).toHaveLength(0)
})

it('retries an occupied new folder with another path only', async () => {
  const calls = mount(true, { failed_step: 'directory', error: 'occupied',
    parameters: { ...parameters, workspace: { type: 'directory', root: 'app/one', path: 'Sol' } } })
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  fill(screen.getByLabelText('Relative path'), 'Astra')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0]!.items as Values[])[0]!.workspace).toEqual({ type: 'directory', root: 'app/one', path: 'Astra' })
})

const registry = { registry: true, create_roots: ['app/one', 'app/two'] }
const place = { type: 'Resource', id: 'place', project: 'app', version: 4, kind: 'worktree', address: 'app/one/Vega',
  purpose: 'Search', owner: fixture.agents[0]!.agent_id, status: 'active' }

function ready(settings: Values = registry) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, registry: settings.registry === true, objects: [...fixture.objects, place,
    { ...place, id: 'gone', address: 'app/one/Gone', status: 'released' }, { ...place, id: 'env', kind: 'environment', address: 'Sol' },
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, ...settings }],
  actions: { [team.id]: { allowed: ['spawn'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ items: body.items.map((item: Values) => ({ key: item.key,
      parameters: { ...body.defaults, ...item }, error: 'occupied', reason: 'Workspace already has a writer',
      owner_id: place.owner, remaining_users: 2 })) })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamActions view={view} team={view.teams[0]!} pick={() => {}} /></QueryClientProvider>)
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getByLabelText('Name'), 'Nova')
  fill(dialog.getByLabelText('Role'), role.id)
  fireEvent.click(dialog.getByText('More options'))
  fireEvent.click(dialog.getByRole('radio', { name: 'Ready workspace' }))
  return { calls, dialog }
}

it('sends a registered workspace by its current version and shows occupancy errors inline', async () => {
  const { calls, dialog } = ready()
  const folder = dialog.getByLabelText('Working folder')
  expect(within(folder).getAllByRole('option').map(o => o.textContent)).toEqual(['Choose', 'app/Vega · work', 'app/Nova · work',
    'app/one/Vega · Search', 'Another folder'])
  fill(folder, 'place')
  expect(dialog.getByText('app/one/Vega')).toBeVisible()
  fill(dialog.getByLabelText('Access'), 'writer')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0]!.items as Values[])[0]!.workspace).toEqual({ type: 'existing', access: 'writer', resource_id: 'place', resource_version: 4 })
  expect(await dialog.findByText('app/one/Vega · Responsible agent · Atlas · Users · 2')).toBeVisible()
  expect(dialog.getByText(/Workspace already has a writer/)).toBeVisible()
})

it('blocks a ready workspace without Registry', () => {
  const { dialog } = ready({ registry: false })
  expect(dialog.getByRole('alert')).toHaveTextContent('To use a ready workspace, turn on Registry.')
  expect(dialog.getByRole('button', { name: 'Launch' })).toBeDisabled()
})

it('retries a ready workspace without offering another path', async () => {
  const workspace = { type: 'existing', access: 'reader', resource_id: 'place', resource_version: 4 }
  const calls = mount(true, { failed_step: 'workspace', parameters: { ...parameters, workspace } })
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  expect(screen.queryByLabelText('Relative path')).toBeNull()
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0]!.items as Values[])[0]!.workspace).toEqual(workspace)
})
