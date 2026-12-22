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

function mount(preview = true, retry = true, patch: Values = {}) {
  const calls: Values[] = []
  const view = projectView({ ...fixture, objects: fixture.objects.map(o =>
    o.id === failed.id ? { ...o, parameters, ...patch } : o),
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
  expect(screen.getByText(/not enabled Fork/)).toBeVisible()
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
