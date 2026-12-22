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
const role = fixture.objects.find(o => o.type === 'Role')!
const failed = fixture.objects.find(o => o.type === 'Item' && o.name === 'Sirius')!
const parameters = { key: 's', name: 'Sirius', cli: 'codex', tier: 'Sol', model: 'Nova', model_source: 'role',
  cli_source: 'direct', workspace: { type: 'worktree', path: 'Sol', branch: 'Sirius' } }
const click = (name: string) => fireEvent.click(screen.getByRole('button', { name }))
const fill = (input: HTMLElement, value: string) => fireEvent.change(input, { target: { value } })

function mount(preview = true, retry = true, patch: Values = {}, settings: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: [...fixture.objects.map(o =>
    o.id === failed.id ? { ...o, parameters, ...patch } : o),
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, ...settings }],
    actions: {
      [team.id]: { allowed: preview ? ['spawn', 'preview_spawn'] : ['spawn'], blocked: {} },
      [failed.id]: { allowed: retry ? ['retry'] : [], blocked: {} },
    } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ preview: body.preview, items: body.items.map((item: Values, i: number) => ({
      ...item, expected: body.preview ? { key: item.key, version: i + 1 } : undefined,
      error: !body.preview && i === 2 ? 'version_conflict' : undefined,
      fields: !body.preview && i === 2 ? ['tier'] : undefined, stage: body.preview ? undefined : i === 2 ? 'failed' : 'ready',
      parameters: { ...body.defaults, ...item, cli_source: 'defaults', model_source: 'role', model: 'Astra' },
      reason: i === 2 ? 'Unavailable tier' : undefined,
    })) })
  })
  render(<QueryClientProvider client={new QueryClient()}>
    <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
  </QueryClientProvider>)
  return calls
}

it('previews three items, keeps shared values separate and sends a single confirmed packet', async () => {
  const calls = mount()
  click('Launch')
  click('Add agent')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getAllByLabelText('Hub')[0], hub.id)
  fill(dialog.getAllByLabelText('Role')[0], role.id)
  fill(dialog.getAllByLabelText('CLI')[0], 'codex')
  const wait = dialog.getAllByRole('radio', { name: 'Wait' })
  fireEvent.click(wait[0])
  fireEvent.click(wait[2])
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Start now' })[0])
  expect(wait[2]).toHaveAttribute('aria-checked', 'true')
  fireEvent.click(wait[1])
  fireEvent.click(wait[1])
  expect(dialog.getAllByRole('radio', { name: 'Start now' })[1]).toHaveAttribute('aria-checked', 'true')
  dialog.getAllByLabelText('Name').forEach((field, i) => fill(field, ['Vega', 'Nova', 'Sirius'][i]))
  fill(dialog.getAllByLabelText('Tier')[3], 'Sol')
  click('Preview')
  expect(await dialog.findByText('Unavailable tier')).toBeVisible()
  expect(dialog.getAllByText(/CLI · Launch defaults/)).toHaveLength(3)
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatchObject({ preview: true, defaults: { hub_id: hub.id, role_id: role.id, cli: 'codex', start: 'go' },
    items: [{ name: 'Vega' }, { name: 'Nova', start: 'wait' }, { name: 'Sirius', tier: 'Sol' }] })
  expect((calls[0].items as Values[])[0]).not.toHaveProperty('start')
  fireEvent.click(dialog.getByRole('button', { name: 'Launch' }))
  await waitFor(() => expect(calls).toHaveLength(2))
  expect(calls[1]).not.toHaveProperty('preview')
  expect(calls[1]?.request_id).not.toBe(calls[0]?.request_id)
  expect(calls[1]?.items).toEqual((calls[0]?.items as Values[]).map((item, i) =>
    ({ ...item, expected: { key: item.key, version: i + 1 } })))
  expect(await dialog.findByRole('alert')).toHaveTextContent('Settings changed after preview. Review again. tier')
  expect(calls).toHaveLength(2)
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
])('does not infer retry or preview permission from item state', patch => {
  const calls = mount(false, false, patch)
  fireEvent.click(screen.getByText(/Agents 3/))
  expect(screen.queryByText('Retry · Sirius')).toBeNull()
  expect(screen.getByText(/Waiting for a turn|Reconcile Sirius/)).toBeVisible()
  click('Launch')
  expect(screen.queryByRole('button', { name: 'Preview' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Add agent' })).toBeNull()
  expect(screen.getByRole('radio', { name: 'New' })).toHaveAttribute('aria-checked', 'true')
  expect(calls).toHaveLength(0)
})

it('applies changes to the shared base even after entering paths, preserving explicit overrides', () => {
  mount()
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New worktree' })[0])
  const bases = dialog.getAllByLabelText('Base revision')
  fill(bases[0], 'Atlas')
  fill(dialog.getAllByLabelText('Relative path')[0], 'Vega')
  fill(bases[2], 'Sol')
  fill(bases[0], 'Nova')
  expect(bases[1]).toHaveValue('Nova')
  expect(bases[2]).toHaveValue('Sol')
})

it.each([false, true])('requires a verified preview from the current settings (verified %s)', async verified => {
  const client = new QueryClient()
  const fetch = vi.fn(async (path: string) => path.endsWith('ops_spawn') ? Response.json({
    preview: true, items: [{ key: 'new', parameters: { name: 'Nova' }, expected: verified ? { version: 1 } : undefined }],
  }) : Response.json({ groups: [] }))
  vi.stubGlobal('fetch', fetch)
  function app(version: number) {
    const view = projectView({ ...fixture, objects: [...fixture.objects,
      { type: 'ProjectSettings', id: 'settings', project: 'app', version }],
    actions: { [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} } } })
    return <QueryClientProvider client={client}>
      <TeamActions view={view} team={view.teams[0]!} pick={() => {}} />
    </QueryClientProvider>
  }
  const rendered = render(app(1))
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  for (const [label, value] of [['Name', 'Nova'], ['Hub', hub.id], ['Role', role.id]]) {
    fill(dialog.getByLabelText(label), value)
  }
  fireEvent.click(dialog.getByRole('radio', { name: 'Wait' }))
  click('Preview')
  if (verified) {
    await dialog.findByRole('button', { name: 'Launch' })
    rendered.rerender(app(2))
  }
  expect(await dialog.findByRole('alert')).toBeVisible()
  expect(dialog.queryByRole('button', { name: 'Launch' })).toBeNull()
  expect(fetch.mock.calls.filter(([path]) => path.endsWith('ops_spawn'))).toHaveLength(1)
})

const registry = { registry: true, create_roots: ['app/one', 'app/two'] }

it('sends only the root and path of a new folder, taking the root from the launch defaults', async () => {
  const calls = mount(true, true, {}, registry)
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fill(dialog.getAllByLabelText('Hub')[0], hub.id)
  fill(dialog.getAllByLabelText('Role')[0], role.id)
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Wait' })[0])
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New folder' })[0])
  expect(dialog.queryByLabelText('Base revision')).toBeNull()
  expect(dialog.queryByLabelText('Branch')).toBeNull()
  fill(dialog.getAllByLabelText('Creation roots')[0], 'app/two')
  const paths = dialog.getAllByLabelText('Relative path')
  expect(paths).toHaveLength(2)
  paths.forEach((field, i) => fill(field, ['Vega', 'Nova'][i]))
  dialog.getAllByLabelText('Name').forEach((field, i) => fill(field, ['Vega', 'Nova'][i]))
  click('Preview')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0].items as Values[]).map(item => item.workspace)).toEqual([
    { type: 'directory', root: 'app/two', path: 'Vega' }, { type: 'directory', root: 'app/two', path: 'Nova' },
  ])
})

it.each([
  { ...registry, registry: false }, { ...registry, create_roots: [] },
])('offers a new folder but blocks the launch with the reason until Registry can create it', settings => {
  const calls = mount(true, true, {}, settings)
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  const preview = dialog.getByRole('button', { name: 'Preview' })
  expect(preview).toBeEnabled()
  fireEvent.click(dialog.getByRole('radio', { name: 'New folder' }))
  expect(dialog.getByRole('alert')).toHaveTextContent('To create a new folder, turn on Registry and fill in "Creation roots".')
  expect(preview).toBeDisabled()
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Project directory' }).at(-1)!)
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(preview).toBeEnabled()
  expect(calls).toHaveLength(0)
})

it('gives the reason under each agent that takes a blocked workspace from the launch defaults', () => {
  mount()
  click('Launch')
  click('Add agent')
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New folder' })[0])
  expect(dialog.getAllByRole('alert')).toHaveLength(2)
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Project directory' })[1])
  expect(dialog.getAllByRole('alert')).toHaveLength(1)
  expect(dialog.getByRole('button', { name: 'Preview' })).toBeDisabled()
  fireEvent.click(dialog.getAllByRole('radio', { name: 'Project directory' })[2])
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(dialog.getByRole('button', { name: 'Preview' })).toBeEnabled()
})

it.each([
  { ...registry, registry: false }, { ...registry, create_roots: [] },
])('blocks a new worktree with the reason until Registry can create it', settings => {
  mount(true, true, {}, { ...settings, base: 'main' })
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getByRole('radio', { name: 'New worktree' }))
  const field = dialog.getByRole('combobox', { name: /Creation roots/ }).closest('label')!.firstChild!.textContent
  expect(dialog.getByRole('alert')).toHaveTextContent(`To create a new worktree, turn on Registry and fill in "${field}".`)
  expect(dialog.getByRole('button', { name: 'Preview' })).toBeDisabled()
})

it('needs a base for a new worktree, from the agent, the launch defaults or the settings', () => {
  mount(true, true, {}, registry)
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  const preview = dialog.getByRole('button', { name: 'Preview' })
  fireEvent.click(dialog.getByRole('radio', { name: 'New worktree' }))
  const base = dialog.getByLabelText('Base revision')
  expect(dialog.getByRole('alert')).toHaveTextContent(`Fill in "${base.closest('label')!.firstChild!.textContent}" here or in "Registry settings".`)
  expect(preview).toBeDisabled()
  fill(base, 'main')
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(preview).toBeEnabled()
  click('Add agent')
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New worktree' })[0])
  expect(dialog.getAllByRole('alert')).toHaveLength(1)
  fill(dialog.getAllByLabelText('Base revision')[0], 'main')
  fireEvent.click(dialog.getAllByRole('radio', { name: 'New worktree' })[2])
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(preview).toBeEnabled()
})

it('takes the base of a new worktree from the settings', () => {
  mount(true, true, {}, { ...registry, base: 'main' })
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  fireEvent.click(dialog.getByRole('radio', { name: 'New worktree' }))
  expect(dialog.queryByRole('alert')).toBeNull()
  expect(dialog.getByRole('button', { name: 'Preview' })).toBeEnabled()
})

it('retries an occupied new folder with another path only', async () => {
  const calls = mount(true, true, { failed_step: 'directory', error: 'occupied',
    parameters: { ...parameters, workspace: { type: 'directory', root: 'app/one', path: 'Sol' } } })
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  fill(screen.getByLabelText('Relative path'), 'Astra')
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0].items as Values[])[0].workspace).toEqual({ type: 'directory', root: 'app/one', path: 'Astra' })
})

const place = { type: 'Resource', id: 'place', project: 'app', version: 4, kind: 'worktree', address: 'app/one/Vega',
  purpose: 'Search', owner: fixture.agents[0]!.agent_id, status: 'active' }

/** One agent with a ready workspace, filled in up to the choice of the folder. */
function ready(settings: Values = registry) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, registry: settings.registry === true, objects: [...fixture.objects, place,
    { ...place, id: 'gone', address: 'app/one/Gone', status: 'released' }, { ...place, id: 'env', kind: 'environment', address: 'Sol' },
    { type: 'ProjectSettings', id: 'settings', project: 'app', version: 1, ...settings }],
  actions: { [team.id]: { allowed: ['spawn', 'preview_spawn'], blocked: {} } } })
  vi.stubGlobal('fetch', async (path: string, init: RequestInit) => {
    if (!path.endsWith('ops_spawn')) return Response.json({ groups: [] })
    const body = JSON.parse(String(init.body))
    calls.push(body)
    return Response.json({ preview: true, items: body.items.map((item: Values) => ({ key: item.key, expected: { version: 1 },
      parameters: { ...body.defaults, ...item }, error: 'occupied', reason: 'Workspace already has a writer',
      owner_id: place.owner, remaining_users: 2 })) })
  })
  render(<QueryClientProvider client={new QueryClient()}><TeamActions view={view} team={view.teams[0]!} pick={() => {}} /></QueryClientProvider>)
  click('Launch')
  const dialog = within(screen.getByRole('dialog'))
  for (const [label, value] of [['Name', 'Nova'], ['Hub', hub.id], ['Role', role.id]]) fill(dialog.getByLabelText(label), value)
  fireEvent.click(dialog.getByRole('radio', { name: 'Wait' }))
  fireEvent.click(dialog.getByRole('radio', { name: 'Ready workspace' }))
  return { calls, dialog }
}

it('sends a registered workspace by its current version and shows who else uses it', async () => {
  const { calls, dialog } = ready()
  const folder = dialog.getByLabelText('Working folder')
  expect(within(folder).getAllByRole('option').map(o => o.textContent)).toEqual(['Choose', 'app/Vega · work', 'app/Nova · work',
    'app/one/Vega · Search', 'Another folder'])
  fill(folder, 'place')
  expect(dialog.getByText('app/one/Vega')).toBeVisible()
  click('Preview')
  expect(calls).toHaveLength(0)
  fill(dialog.getByLabelText('Access'), 'writer')
  expect(dialog.queryByText(/SP does not block writes/)).toBeNull()
  click('Preview')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0].items as Values[])[0].workspace).toEqual({ type: 'existing', access: 'writer', resource_id: 'place', resource_version: 4 })
  expect(await dialog.findByText('app/one/Vega · Responsible agent · Atlas · Users · 2')).toBeVisible()
  expect(dialog.getByText(/Workspace already has a writer/)).toBeVisible()
})

it('sends another folder under an allowed root with its purpose, and says what read access means', async () => {
  const { calls, dialog } = ready({ ...registry, scan_roots: ['app/two', 'app/three'] })
  fill(dialog.getByLabelText('Working folder'), 'folder')
  fill(dialog.getByLabelText('Access'), 'reader')
  expect(dialog.getByText(/SP does not block writes/)).toBeVisible()
  const roots = dialog.getByLabelText('Allowed roots')
  expect(within(roots).getAllByRole('option').map(o => o.textContent)).toEqual(['app/one', 'app/two', 'app/three'])
  fill(roots, 'app/three')
  fill(dialog.getByLabelText('Relative path'), 'Sol')
  click('Preview')
  expect(calls).toHaveLength(0)
  fill(dialog.getByLabelText('Purpose'), 'Notes')
  click('Preview')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0].items as Values[])[0].workspace)
    .toEqual({ type: 'existing', access: 'reader', root: 'app/three', path: 'Sol', purpose: 'Notes' })
})

it('blocks a ready workspace without Registry and keeps it out of the launch defaults', () => {
  const { dialog } = ready({ registry: false })
  expect(dialog.getByRole('alert')).toHaveTextContent('To use a ready workspace, turn on Registry.')
  expect(dialog.getByRole('button', { name: 'Preview' })).toBeDisabled()
  click('Add agent')
  expect(dialog.getAllByRole('radio', { name: 'Project directory' })).toHaveLength(3)
  expect(dialog.getAllByRole('radio', { name: 'Ready workspace' })).toHaveLength(2)
})

it('offers only registered workspaces when no root is allowed', () => {
  const { dialog } = ready({ registry: true })
  expect(within(dialog.getByLabelText('Working folder')).queryByRole('option', { name: 'Another folder' })).toBeNull()
})

it('retries a ready workspace without offering another path', async () => {
  const workspace = { type: 'existing', access: 'reader', resource_id: 'place', resource_version: 4 }
  const calls = mount(true, true, { failed_step: 'workspace', parameters: { ...parameters, workspace } })
  fireEvent.click(screen.getByText(/Agents 3/))
  click('Retry · Sirius')
  expect(screen.queryByLabelText('Relative path')).toBeNull()
  click('Retry')
  await waitFor(() => expect(calls).toHaveLength(1))
  expect((calls[0].items as Values[])[0].workspace).toEqual(workspace)
})
